# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""Tests for an async replication set on a container target: deploy with
replicas, the status, switchover, failover, rebuild and scaling, through
the topology tools against the engine of :mod:`..fake_docker` and the
servers of :mod:`..fake_server`."""

# cSpell:ignore mysqlsh MariaDB

import contextlib

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments
from dba_plugin.dba_core.lib.cluster import async_set, async_topology, engine as engine_lib, server
from dba_plugin.dba_core.lib.container.provider import ContainerProvider
from dba_plugin.dba_core.lib.general import DbaError, NotOffered
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests.fake_cloud import FakeTask
from dba_plugin.dba_core.tests.fake_docker import docker, packages  # noqa: F401 - the fixtures
from dba_plugin.dba_core.tests.fake_server import serve
from dba_plugin.dba_core.tests.fixtures import task_ended as ended
from dba_plugin.dba_core.tests.unit.test_container_deployments import (  # noqa: F401 - the fixtures
    engine, files, node_containers, the_record)
from dba_plugin.vendor_container.vendor import ContainerEngine

DB = [f"shop-local-db-{i}" for i in (1, 2, 3)]
SECRET = async_topology.SECRET_FILE


@pytest.fixture
def topology(tmp_path):
    """An async topology of three database nodes on the local engine."""
    folder = tmp_path / "shop"
    folder.mkdir()
    path = str(folder / "shop.topology.json")
    document = doc_lib.new_document("shop", "11.8", kind="async", nodes=3)
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    doc_lib.save(path, document)
    return path


def run(action, topology, files, **kwargs) -> dict:
    snapshot = ended(deployments.change_deployment(action, topology, "local", store=files, **kwargs))
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    return snapshot["result"]


def failed(action, topology, files, **kwargs) -> str:
    snapshot = ended(deployments.change_deployment(action, topology, "local", store=files, **kwargs))
    assert snapshot["status"] != task_manager.COMPLETED, snapshot
    return str(snapshot.get("error") or snapshot)


def status(topology, files) -> dict:
    return deployments.get_deployment(topology, "local", store=files)


def address(docker, node) -> str:
    [network] = node_containers(docker)[node]["NetworkSettings"]["Networks"].values()
    return network["IPAddress"]


def roles(answer) -> dict:
    return {m["node"]: (m["role"], m["state"]) for m in answer["sets"]["main"]["members"]}


def kill(docker, node) -> None:
    docker.by_name(f"{node}-mariadb")["State"].update(Status="exited", Running=False, ExitCode=137)


def start(docker, node) -> None:
    state = docker.by_name(f"{node}-mariadb")["State"]
    state.update(Status="running", Running=True, ExitCode=0, Starts=state.get("Starts", 0) + 1)


@pytest.fixture
def deployed(engine, topology, files):
    servers = serve(engine)
    result = run("deploy", topology, files)
    return servers, result


def test_deploy_sets_up_a_primary_and_two_replicas(engine, topology, files, deployed):
    servers, result = deployed
    assert result["state"] == "ok", result["sets"]
    main = result["sets"]["main"]
    assert main["writer"] == DB[0] and main["tolerates"] == 2
    assert roles(result) == {DB[0]: ("writer", "online"), DB[1]: ("reader", "online"), DB[2]: ("reader", "online")}
    assert {"switchover", "failover", "rebuild"} <= set(main["actions"])
    primary = servers[DB[0]]
    assert primary.variables["read_only"] == "0" and primary.variables["rpl_semi_sync_master_enabled"] == "1"
    assert (async_topology.REPLICATION_USER, "%") in primary.users
    for name in DB[1:]:
        replica = servers[name]
        assert replica.master["host"] == address(engine, DB[0]) and replica.replicating
        assert replica.variables["read_only"] == "1" and replica.variables["rpl_semi_sync_master_enabled"] == "0"
        assert replica.variables["gtid_current_pos"] == primary.variables["gtid_binlog_pos"]
    secrets = {engine.files(name)[SECRET]["data"] for name in DB}
    assert len(secrets) == 1 and all(engine.files(name)[SECRET]["mode"] == 0o600 for name in DB)
    config = engine.by_name(f"{DB[1]}-mariadb")["files"]["/etc/my.cnf"]["data"].decode()
    assert "rpl_semi_sync_master_wait_point=AFTER_SYNC" in config and "log_slave_updates=ON" in config
    assert "read_only=ON" in config, "every member boots read-only"
    assert the_record(files)["server_ids"] == {"main": {DB[0]: 10, DB[1]: 11, DB[2]: 12}}
    stages = [s["name"] for s in result["stages"]]
    assert f"Point {DB[1]} at {DB[0]}" in stages and f"Arm semi-sync on {DB[0]}" in stages


def test_deploying_again_changes_nothing(engine, topology, files, deployed):
    again = run("deploy", topology, files)
    assert {s["status"] for s in again["stages"]} == {"skipped"}, [s for s in again["stages"]
                                                                   if s["status"] != "skipped"]
    plan = deployments.get_deployment(topology, "local", detail="plan", store=files)
    assert plan["in_sync"] is True


def test_a_failover_promotes_a_replica_and_deploy_takes_the_old_primary_back(engine, topology, files, deployed):
    servers, _ = deployed
    kill(engine, DB[0])
    down = status(topology, files)
    assert down["sets"]["main"]["writer"] is None and down["state"] == "down"
    assert f"`{DB[0]}` does not answer" in failed("switchover", topology, files)

    result = run("failover", topology, files)
    assert result["summary"] == f"{DB[1]} is the writer of `main`. {DB[0]} is left out: deploy points it at {DB[1]} once back, or rebuild it."
    assert result["sets"]["main"]["writer"] == DB[1]
    assert servers[DB[2]].master["host"] == address(engine, DB[1])
    assert servers[DB[1]].master is None and servers[DB[1]].variables["rpl_semi_sync_master_enabled"] == "1"

    start(engine, DB[0])  # it comes back read-only, replicating from no one
    assert roles(status(topology, files))[DB[0]] == ("reader", "error")
    redeployed = run("deploy", topology, files)
    assert redeployed["state"] == "ok"
    assert servers[DB[0]].master["host"] == address(engine, DB[1]) and servers[DB[0]].variables["read_only"] == "1"
    history = deployments.get_deployment(topology, "local", detail="history", store=files)["records"]
    assert [(r["action"], r["status"]) for r in history] == [
        ("deploy", "succeeded"), ("failover", "succeeded"), ("switchover", "failed"), ("deploy", "succeeded")]


def test_a_failover_is_refused_while_the_writer_answers(engine, topology, files, deployed):
    message = failed("failover", topology, files)
    assert f"`{DB[0]}` is the writer of `main` and answers" in message


def test_a_failover_to_a_replica_that_is_no_candidate_needs_a_confirmation(engine, topology, files, deployed):
    servers, _ = deployed
    kill(engine, DB[0])
    servers[DB[2]].replicating = False  # its threads stopped
    message = failed("failover", topology, files, options={"to": DB[2]})
    assert f"`{DB[2]}` is no failover candidate" in message and f'pass `confirm`: "{DB[2]}"' in message
    result = run("failover", topology, files, options={"to": DB[2]}, confirm=DB[2])
    assert result["sets"]["main"]["writer"] == DB[2]


def test_a_switchover_moves_the_writer_and_back(engine, topology, files, deployed):
    servers, _ = deployed
    result = run("switchover", topology, files, options={"to": DB[2]})
    assert result["summary"] == f"The writer of `main` moved from {DB[0]} to {DB[2]}."
    assert result["state"] == "ok" and result["sets"]["main"]["writer"] == DB[2]
    assert servers[DB[0]].master["host"] == address(engine, DB[2])
    assert servers[DB[0]].variables["read_only"] == "1"
    assert servers[DB[0]].variables["rpl_semi_sync_master_enabled"] == "0"
    names = [s["name"] for s in result["stages"]]
    assert names[:2] == [f"Stop the writes on {DB[0]}", "Wait until the replicas applied every transaction"]
    back = run("switchover", topology, files, options={"to": DB[0]})
    assert back["sets"]["main"]["writer"] == DB[0] and back["state"] == "ok"


def test_a_switchover_that_cannot_wait_gives_the_writes_back(engine, topology, files, deployed):
    servers, _ = deployed
    servers[DB[1]].replicating = False
    servers[DB[1]].master = None  # it replicates from no one
    message = failed("switchover", topology, files)
    assert f"`{DB[1]}` does not replicate from `{DB[0]}`" in message
    assert servers[DB[0]].variables["read_only"] == "0"


def test_rebuild_seeds_a_replica_from_another(engine, topology, files, deployed):
    servers, _ = deployed
    result = run("rebuild", topology, files, node=DB[2], confirm=DB[2])
    assert result["summary"].startswith(f"`{DB[2]}` is rebuilt")
    assert f"Copy the data of {DB[1]} to {DB[2]} over TLS" in [s["name"] for s in result["stages"]]
    rebuilt = servers[DB[2]]
    assert rebuilt.master["host"] == address(engine, DB[0]) and rebuilt.replicating
    assert engine.files(DB[2])[SECRET]["data"] == engine.files(DB[0])[SECRET]["data"]
    assert "/var/lib/mysql/.dba-initialized" in engine.files(DB[2])
    assert result["state"] == "ok"
    assert f"`{DB[0]}` is the writer of `main`" in failed("rebuild", topology, files, node=DB[0], confirm=DB[0])


def _count(path, count) -> None:
    document = doc_lib.load(path)
    document["design"]["groups"]["db"]["count"] = count
    doc_lib.save(path, document)


def test_a_new_member_replicates_from_the_start_while_the_binary_logs_reach_back(engine, topology, files, deployed):
    servers, _ = deployed
    _count(topology, 4)
    plan = deployments.get_deployment(topology, "local", detail="plan", store=files)
    assert ("join", "member", "shop-local-db-4/mariadb") in [(c["op"], c["what"], c["name"]) for c in plan["changes"]]
    result = run("deploy", topology, files)
    assert result["state"] == "ok" and result["sets"]["main"]["tolerates"] == 3
    new = servers["shop-local-db-4"]
    assert new.master["host"] == address(engine, DB[0]) and new.master["use_gtid"] == "Current_Pos"
    assert not any(s["name"].startswith("Copy the data") for s in result["stages"])


def test_a_new_member_is_seeded_where_the_binary_logs_do_not_reach_back(engine, topology, files, deployed):
    servers, _ = deployed
    servers[DB[0]].binlog_start = "0-10-1"
    _count(topology, 4)
    result = run("deploy", topology, files)
    assert result["state"] == "ok"
    assert f"Copy the data of {DB[0]} to shop-local-db-4 over TLS" in [s["name"] for s in result["stages"]]
    assert servers["shop-local-db-4"].variables["gtid_slave_pos"] == servers[DB[0]].variables["gtid_binlog_pos"]


def test_a_second_member_turns_semi_sync_on_without_restarting_the_primary(engine, topology, files):
    servers = serve(engine)
    _count(topology, 1)
    assert run("deploy", topology, files)["state"] == "ok"
    primary = servers[DB[0]]
    starts = engine.by_name(f"{DB[0]}-mariadb")["State"].get("Starts", 0)
    _count(topology, 2)
    plan = deployments.get_deployment(topology, "local", detail="plan", store=files)
    [change] = [c for c in plan["changes"] if c["name"] == f"{DB[0]}/mariadb"]
    assert change["reason"].endswith("deploy sets them on the running server and writes the file, without a restart.")
    result = run("deploy", topology, files)
    assert result["state"] == "ok" and result["sets"]["main"]["tolerates"] == 1
    stages = [s["name"] for s in result["stages"] if s["status"] == "succeeded"]
    assert f"Set the changed options on the running server of {DB[0]}" in stages
    assert not [s for s in stages if s.startswith(f"Restart the server of {DB[0]}")]
    assert engine.by_name(f"{DB[0]}-mariadb")["State"].get("Starts", 0) == starts, "the primary ran on"
    assert primary.variables["rpl_semi_sync_slave_enabled"] == "1"
    assert primary.variables["rpl_semi_sync_master_wait_point"] == "AFTER_SYNC"
    assert primary.variables["rpl_semi_sync_master_enabled"] == "1" and primary.variables["read_only"] == "0"

    _count(topology, 1)
    result = run("deploy", topology, files, options={"remove_nodes": [DB[1]]})
    assert result["state"] == "ok"
    assert not [s["name"] for s in result["stages"] if s["name"].startswith(f"Restart the server of {DB[0]}")]
    assert primary.variables["rpl_semi_sync_master_enabled"] == "0", "no one is left to acknowledge"
    assert primary.variables["rpl_semi_sync_slave_enabled"] == "DEFAULT"
    assert {s["status"] for s in run("deploy", topology, files)["stages"]} == {"skipped"}


def test_scaling_down_never_removes_the_writer(engine, topology, files, deployed):
    _count(topology, 2)
    plan = deployments.get_deployment(topology, "local", detail="plan", store=files)
    assert ("leave", "member", f"{DB[2]}/mariadb") in [(c["op"], c["what"], c["name"]) for c in plan["changes"]]
    with pytest.raises(DbaError, match=f"`{DB[0]}` is, or may be, the writer of `main`"):
        deployments.change_deployment("deploy", topology, "local", options={"remove_nodes": [DB[0]]}, store=files)
    result = run("deploy", topology, files, options={"remove_nodes": [DB[1]]})
    assert result["state"] == "ok" and sorted(m["node"] for m in result["sets"]["main"]["members"]) == [DB[0], DB[2]]
    assert the_record(files)["server_ids"] == {"main": {DB[0]: 10, DB[2]: 12}}


def test_an_action_the_kind_does_not_have_is_not_offered(engine, topology, files, deployed):
    with pytest.raises(NotOffered, match="`upgrade` is not offered for `shop/local`"):
        deployments.change_deployment("upgrade", topology, "local", store=files)


def _failing(monkeypatch, module, name, when):
    """Makes ``module.name`` raise once ``when(*args)`` holds."""
    real = getattr(module, name)

    def step(*args, **kwargs):
        if when(*args):
            raise DbaError("injected failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, step)


def test_a_switchover_failing_after_the_new_primary_was_configured_is_undone(engine, topology, files, deployed,
                                                                             monkeypatch):
    servers, _ = deployed
    new_host = address(engine, DB[1])
    with monkeypatch.context() as patched:
        _failing(patched, async_topology, "configure_replica",
                 lambda access, host, *_: access.node["name"] == DB[2] and host == new_host)
        assert "injected failure" in failed("switchover", topology, files, options={"to": DB[1]})
    assert servers[DB[0]].variables["read_only"] == "0" and servers[DB[0]].master is None
    assert servers[DB[1]].master["host"] == address(engine, DB[0]) and servers[DB[1]].variables["read_only"] == "1"
    assert status(topology, files)["state"] == "ok"


def test_a_failover_run_again_finishes_with_the_member_it_promoted(engine, topology, files, deployed, monkeypatch):
    servers, _ = deployed
    kill(engine, DB[0])
    with monkeypatch.context() as patched:
        _failing(patched, async_topology, "configure_replica", lambda access, *_: access.node["name"] == DB[2])
        assert "injected failure" in failed("failover", topology, files, options={"to": DB[1]})
    assert servers[DB[1]].master is None and servers[DB[1]].variables["read_only"] == "1"
    result = run("failover", topology, files)
    assert result["sets"]["main"]["writer"] == DB[1]
    assert servers[DB[2]].master["host"] == address(engine, DB[1])


def test_a_failover_is_refused_while_the_old_primary_answers_again(engine, topology, files, deployed):
    kill(engine, DB[0])
    start(engine, DB[0])  # back, read-only
    message = failed("failover", topology, files)
    assert f"`{DB[0]}`, the primary the replicas replicate from, answers again" in message
    assert run("deploy", topology, files)["sets"]["main"]["writer"] == DB[0]


def test_a_new_member_is_seeded_where_the_primary_was_seeded_itself(engine, topology, files, deployed):
    servers, _ = deployed
    run("rebuild", topology, files, node=DB[2], confirm=DB[2])
    run("switchover", topology, files, options={"to": DB[2]})
    _count(topology, 4)
    result = run("deploy", topology, files)
    assert f"Copy the data of {DB[2]} to shop-local-db-4 over TLS" in [s["name"] for s in result["stages"]]
    assert result["state"] == "ok"
    assert servers[DB[0]].replicating and servers[DB[1]].replicating, "they replicate from the seeded primary"


def test_a_member_that_fails_leaves_the_writer_armed(engine, topology, files, deployed, monkeypatch):
    servers, _ = deployed
    document = doc_lib.load(topology)
    document["design"]["sets"]["main"]["options"]["max_connections"] = 50  # every server restarts
    doc_lib.save(topology, document)
    with monkeypatch.context() as patched:
        _failing(patched, server, "wait_ready", lambda access, *_: access.node["name"] == DB[2])
        message = failed("deploy", topology, files)
    assert f"`{DB[2]}` of `main`: injected failure" in message and f"The writer of `main` is {DB[0]}" in message
    assert servers[DB[0]].variables["read_only"] == "0"
    assert run("deploy", topology, files)["state"] == "ok"


def test_a_renewed_password_logs_a_stopped_replica_in_again(engine, topology, files, deployed):
    servers, _ = deployed
    for name in DB:
        del engine.files(name)[SECRET]
    servers[DB[2]].replicating = False
    run("deploy", topology, files)
    password = engine.files(DB[0])[SECRET]["data"].decode().strip()
    assert servers[DB[2]].master["password"] == password and servers[DB[2]].replicating


@contextlib.contextmanager
def _nodes(files):
    vendor = ContainerEngine()
    try:
        provider = ContainerProvider(vendor, the_record(files)["deployment_id"])
        with engine_lib.Nodes(provider.nodes(), provider.access) as nodes:
            yield nodes
    finally:
        vendor.close()


def test_the_hooks_remove_and_rebuild_a_member(engine, topology, files, deployed):
    servers, _ = deployed
    with _nodes(files) as nodes:
        stages = engine_lib.Stages(FakeTask())
        async_set.rebuild_member(stages, "main", {}, nodes.node(DB[1]), nodes, DB[2])
        assert f"Copy the data of {DB[2]} to {DB[1]} over TLS" in [r["name"] for r in stages.records]
        async_set.remove_member(stages, "main", {}, nodes.node(DB[2]), nodes)
    assert servers[DB[2]].master is None and servers[DB[1]].replicating
