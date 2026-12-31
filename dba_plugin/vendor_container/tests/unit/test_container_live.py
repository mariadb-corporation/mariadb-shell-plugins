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

"""Tests against the container engine of this machine, found as the Docker
CLI finds it: a container target planned, deployed, reached through node
access and deleted, with the node image built from the published server
package.

Marked ``containers``: skipped unless the runner is given ``--containers``.
Everything the tests create carries the label ``dba_test`` with the run's
id, and is removed by it at the end, also when a test fails - containers,
volumes, networks and the node images built. The base image a build pulls
(debian:13-slim) carries no label and is left on the engine.
"""

# cSpell:ignore mysqlsh MariaDB mariadbd

import hashlib
import json
import os
import re
import secrets
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments, operations, server_packages, store as store_lib
from dba_plugin.dba_core.lib.access.base import FileExists
from dba_plugin.dba_core.lib.access.container import ContainerAccess
from dba_plugin.dba_core.lib.cluster import dashboards, galera_arbiter, node_sql, server
from dba_plugin.dba_core.lib.container import engine as engine_lib, images, layout
from dba_plugin.dba_core.lib.container.provider import ContainerProvider
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout as package_layout, settings as package_settings
from dba_plugin.dba_core.lib.packages.repository import Repository
from dba_plugin.dba_core.lib.packages.storage import FolderStorage
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests.fake_cloud import FakeTask
from dba_plugin.dba_core.tests.fixtures import task_ended as ended
from dba_plugin.vendor_container.vendor import ContainerEngine

pytestmark = pytest.mark.containers

# The longest a deploy may take: the first one fetches the server package
# and builds the node image.
DEPLOY_TIMEOUT = 1800


def _remove_labelled(labels: dict) -> list:
    """Removes every container, volume, network and image carrying the
    labels; what could not be removed, as text."""
    left = []
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        for container in engine.containers(labels):
            try:
                engine.remove_container(container["Id"], force=True)
            except engine_lib.EngineError as e:
                left.append(f"container {container['Names']}: {e}")
        for volume in engine.volumes(labels):
            try:
                engine.remove_volume(volume["Name"])
            except engine_lib.EngineError as e:
                left.append(f"volume {volume['Name']}: {e}")
        for network in engine.networks(labels):
            try:
                engine.remove_network(network["Id"])
            except engine_lib.EngineError as e:
                left.append(f"network {network['Name']}: {e}")
        for image in engine.images(labels):
            try:
                engine.remove_image(image["Id"], force=True)
            except engine_lib.EngineError as e:
                left.append(f"image {image.get('RepoTags')}: {e}")
    return left


@pytest.fixture(scope="module")
def run():
    """The run's label, on everything created; all of it removed at the end."""
    labels = {"dba_test": f"run-{secrets.token_hex(4)}"}
    yield labels
    operations.close_vendors()
    assert _remove_labelled(labels) == []


@pytest.fixture
def opened(run, monkeypatch):
    """The container vendors the tools open, each labelling what it creates
    with the run's label; closed at the end."""
    vendors = []

    def open_vendor(name, project=None, context=None, endpoint=None):
        assert name == "container"
        vendor = ContainerEngine(None, project, None, endpoint=endpoint, labels=run)
        vendors.append(vendor)
        return vendor

    monkeypatch.setattr(operations, "open_vendor", open_vendor)
    monkeypatch.setattr(operations, "shared_vendor", open_vendor)
    monkeypatch.setattr(operations, "POLL_INTERVAL", 0.5)
    task_manager.clear()
    yield vendors
    for vendor in vendors:
        vendor.close()
    task_manager.clear()


def test_the_engine_is_found_and_answers(run):
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        assert engine.ping()
        info = engine.info()
        assert info["OSType"] == "linux"


def test_commands_stream_and_files_copy_into_a_container(run, tmp_path):
    """Streaming on the engine itself: output as it comes, input written
    later, a cancel that kills what the command started, and a local file
    streamed into place."""
    name = f"t{secrets.token_hex(3)}-stream"
    with engine_lib.EngineClient(engine_lib.discover(), labels=run) as engine:
        engine.create_container(name, {"Image": "debian:13-slim", "Cmd": ["sleep", "infinity"],
                                       "Labels": dict(run), "HostConfig": {"Init": True}})
        engine.start(name)
        node = ContainerAccess({"name": name, "labels": {}}, engine, run)

        seen = []
        command = node.start(["sh", "-c", "echo one; sleep 0.3; echo two >&2; exit 3"],
                             on_output=lambda stream, data: seen.append((stream, data)))
        state = command.wait(30)
        assert (state["exit_code"], state["cancelled"]) == (3, False)
        assert seen == [("stdout", b"one\n"), ("stderr", b"two\n")]

        typed = node.start(["sh", "-c", "read line; echo got:$line"])
        typed.write(b"secret\n")
        typed.close_stdin()
        assert typed.wait(30)["exit_code"] == 0 and typed.read_new()["stdout"] == b"got:secret\n"

        hanging = node.start(["sh", "-c", "sleep 300 & sleep 300; echo never"])
        assert hanging.wait(0.5) is None
        hanging.cancel()
        state = hanging.wait(30)
        assert (state["cancelled"], state["exit_signal"]) == (True, "KILL")
        left = node.run(["sh", "-c", "for f in /proc/[0-9]*/cmdline; do tr '\\0' ' ' < $f; echo; done "
                                     "| grep -c '^sleep 300' || true"])
        assert left.stdout.strip() == b"0", "the cancel killed the command's children too"

        local = tmp_path / "package"
        local.write_bytes(secrets.token_bytes(3 * 1024 * 1024 + 7))
        progress = []
        state = node.put_local_file(str(local), "/opt/package", mode=0o640, owner="nobody",
                                    on_progress=lambda done, total: progress.append(done)).wait(120)
        assert (state["state"], state["bytes_done"]) == ("done", local.stat().st_size)
        assert progress[-1] == local.stat().st_size
        assert node.get_file("/opt/package") == local.read_bytes()
        listing = node.run(["sh", "-c", "stat -c '%a %U' /opt/package; ls -A /opt"]).stdout.decode()
        assert listing == "640 nobody\npackage\n", "nothing is left aside"
        with pytest.raises(FileExists):
            node.put_local_file(str(local), "/opt/package", exclusive=True).wait(120)


def test_a_container_target_is_deployed_reached_and_deleted(opened, run, tmp_path):
    name = f"t{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    # a series of its own, so that the run builds - and removes - its node image
    document = doc_lib.new_document(name, "12.3", kind="async", nodes=2)
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    nodes = [f"{name}-local-db-1", f"{name}-local-db-2"]

    plan = deployments.get_deployment(path, "local", detail="plan", store=files)
    assert plan["blocked"] == [], plan["blocked"]
    assert [c["what"] for c in plan["changes"]].count("container") == 2
    assert [c["op"] for c in plan["changes"] if c["what"] == "member"] == ["join", "join"]

    snapshot = ended(deployments.run_action("deploy", path, "local", store=files), timeout=DEPLOY_TIMEOUT)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert [n["name"] for n in snapshot["result"]["nodes"]] == nodes
    [record] = files.list_records()
    deployment_id = record["deployment_id"]

    status = deployments.get_deployment(path, "local", store=files)
    assert [(n["name"], n["state"]) for n in status["nodes"]] == [(n, "ready") for n in nodes]
    assert all(n["private_address"] for n in status["nodes"])
    plan = deployments.get_deployment(path, "local", detail="plan", store=files)
    assert plan["changes"] == [] and plan["in_sync"] is True

    vendor = opened[-1]
    provider = ContainerProvider(vendor, deployment_id)
    node = provider.nodes()[0]
    access = provider.access(node)

    # the server package is in the node image, and commands take stdin
    version = access.run(["mariadbd", "--version"])
    assert version.exit_code == 0 and "12.3" in version.stdout.decode()
    echoed = access.run(["cat"], stdin=b"through stdin")
    assert echoed.stdout == b"through stdin"

    # files: exclusive create, read back, refused the second time
    access.put_file("/tmp/dba-live.txt", b"first", mode=0o640, exclusive=True)
    assert access.get_file("/tmp/dba-live.txt") == b"first"
    with pytest.raises(FileExists):
        access.put_file("/tmp/dba-live.txt", b"second", exclusive=True)
    access.put_file("/tmp/dba-live.txt", b"second")
    assert access.get_file("/tmp/dba-live.txt") == b"second"
    access.put_file("/var/lib/mysql/marker", b"on the data volume", owner="mysql")

    # the engine's component container in the node's network namespace: the
    # service actions, its logs, and a one-off container on its data
    assert access.service("mariadb", "status") == "running"
    assert "ready for connections" in access.logs("mariadb", lines=200)
    assert access.service("mariadb", "stop") == "stopped"
    offline = access.run_offline("mariadb", ["cat", "/var/lib/mysql/marker"])
    assert offline.exit_code == 0 and offline.stdout == b"on the data volume"
    assert access.service("mariadb", "start") == "started"
    assert access.service("mariadb", "status") == "running"
    assert access.run(["hostname"], component="mariadb").stdout.decode().strip() == node["name"]

    # delete with the data: nothing of the deployment is left
    snapshot = ended(deployments.run_action("delete", path, "local", confirm=f"{name}/local", store=files,
                                            options={"delete_data": True, "confirm_delete_data": f"{name}/local"}),
                     timeout=300)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        left = {"dba_deployment": deployment_id}
        assert engine.containers(left) == [] and engine.volumes(left) == [] and engine.networks(left) == []
    assert files.list_records() == []


def test_the_engine_deploys_a_single_node(opened, run, tmp_path):
    name = f"s{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="async", nodes=1)
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    node = f"{name}-local-db-1"

    snapshot = ended(deployments.run_action("deploy", path, "local", store=files), timeout=DEPLOY_TIMEOUT)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    result = snapshot["result"]
    assert result["state"] == "ok", result
    assert result["sets"]["main"]["writer"] == node and result["sets"]["main"]["state"] == "ok"
    [record] = files.list_records()
    deployment_id = record["deployment_id"]
    assert record["server_ids"] == {"main": {node: 10}}
    assert doc_lib.deployment_label(deployment_id) == deployment_id and len(deployment_id) == 15, \
        "a container deployment's id is random, in the form of its label"
    assert doc_lib.load(path)["deployments"] == {}, "and only this machine's record holds it"

    # MariaDB is published from 3310 on, or from the next port a program of this machine does not hold
    vendor = opened[-1]
    container = vendor.engine.container(node)
    port = int(container["HostConfig"]["PortBindings"]["3306/tcp"][0]["HostPort"])
    assert port >= 3310

    status = deployments.get_deployment(deployment_id=deployment_id, store=files)
    assert status["state"] == "ok" and status["sets"]["main"]["version"].startswith("11.8.")
    assert status["nodes"][0]["components"][0]["state"] == "running"

    # the client reaches the server through the published port on this machine
    provider = ContainerProvider(vendor, deployment_id)
    access = provider.access(provider.nodes()[0])
    assert node_sql.read_only(access) is False
    # what a real mariadb-install-db left would be wiped, without the marker
    listed = access.run(["find", server.DATA_DIR, "-mindepth", "1", "-maxdepth", "2", "-printf", "%P\\n"],
                        as_root=True)
    entries = [e for e in listed.stdout.decode().splitlines() if e != server.INIT_MARKER.rsplit("/", 1)[-1]]
    assert server._left_by_install_db(entries) is None, entries
    assert server.initialized(access)
    assert node_sql.global_variables(access, ["innodb_buffer_pool_size"])["innodb_buffer_pool_size"] == str(64 << 20)
    password = secrets.token_urlsafe(18)
    node_sql.ensure_account(access, "dba_live", "%", ["SELECT"], password=password)
    from mysqlsh import mysql

    session = mysql.get_session({"host": "127.0.0.1", "port": port, "user": "dba_live", "password": password})
    try:
        row = session.run_sql("SELECT @@server_id, @@hostname, CURRENT_USER()").fetch_one()
        assert (row[0], row[1]) == (10, node) and row[2].startswith("dba_live@")
    finally:
        session.close()

    # deploying again finds everything done
    plan = deployments.get_deployment(path, "local", detail="plan", store=files)
    assert plan["changes"] == [] and plan["in_sync"] is True, plan
    snapshot = ended(deployments.run_action("deploy", path, "local", store=files), timeout=600)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert {s["status"] for s in snapshot["result"]["stages"]} == {"skipped"}

    snapshot = ended(deployments.run_action("delete", path, "local", confirm=f"{name}/local", store=files,
                                            options={"delete_data": True, "confirm_delete_data": f"{name}/local"}),
                     timeout=300)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        left = {"dba_deployment": deployment_id}
        assert engine.containers(left) == [] and engine.volumes(left) == [] and engine.networks(left) == []
    assert files.list_records() == []


def _action(action, path, files, timeout=900, on_timeout=None, **kwargs) -> dict:
    answer = deployments.run_action(action, path, "local", store=files, **kwargs)
    try:
        snapshot = ended(answer, timeout=timeout)
    except AssertionError:
        if on_timeout is not None:
            on_timeout()
        # Cancelled, so the lock is let go for the delete; its messages say where it stood.
        task = task_manager.get(answer["task_id"])
        task.cancel()
        raise AssertionError(f"`{action}` still runs after {timeout} s: {task.snapshot()['messages'][-20:]}") from None
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    return snapshot["result"]


def _status(files, deployment_id) -> dict:
    return deployments.get_deployment(deployment_id=deployment_id, store=files)


def _deploy(path, files) -> dict:
    return _action("deploy", path, files, timeout=DEPLOY_TIMEOUT)


def _roles(answer) -> dict:
    return {m["node"]: (m["role"], m["state"], m.get("detail")) for m in answer["sets"]["main"]["members"]}


def _count(path, count) -> None:
    document = doc_lib.load(path)
    document["design"]["groups"]["db"]["count"] = count
    doc_lib.save(path, document)


def test_the_engine_runs_an_async_set(opened, run, tmp_path):
    """Deploy a primary and two replicas, lose the primary and fail over,
    take it back, switch over, rebuild a replica, scale up (seeded) and
    down, and delete: in one go, as on a shared machine."""
    name = f"a{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="async", nodes=3)
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    # away from 3310 on, which other deployments of a shared machine take
    document["targets"]["local"]["publish"] = {"mariadb": 3340}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    db = [f"{name}-local-db-{i}" for i in (1, 2, 3, 4)]

    result = _action("deploy", path, files, timeout=DEPLOY_TIMEOUT)
    assert result["state"] == "ok", result
    assert result["sets"]["main"]["writer"] == db[0] and result["sets"]["main"]["tolerates"] == 2
    [record] = files.list_records()
    deployment_id = record["deployment_id"]
    provider = ContainerProvider(opened[-1], deployment_id)
    access = {n["name"]: provider.access(n) for n in provider.nodes()}

    # a write on the primary reaches the replicas
    node_sql.execute(access[db[0]], ["CREATE DATABASE shop", "CREATE TABLE shop.t (id INT PRIMARY KEY)",
                                     "INSERT INTO shop.t VALUES (1)"])
    position = node_sql.gtid_positions(access[db[0]])["binlog_pos"]
    for replica in db[1:3]:
        assert node_sql.wait_for_gtid(access[replica], position, 30), replica
        assert node_sql.query(access[replica], "SELECT COUNT(*) AS n FROM shop.t") == [{"n": "1"}]
        assert node_sql.read_only(access[replica]) is True
    assert node_sql.semi_sync_master_enabled(access[db[0]]) is True
    again = _action("deploy", path, files)
    assert {s["status"] for s in again["stages"]} == {"skipped"}, again["stages"]

    # the primary dies: failover promotes the furthest replica
    access[db[0]].service("mariadb", "kill")
    status = deployments.get_deployment(path, "local", store=files)
    assert status["sets"]["main"]["writer"] is None, status["sets"]["main"]
    result = _action("failover", path, files)
    new = result["sets"]["main"]["writer"]
    assert new in db[1:3], result
    node_sql.execute(access[new], "INSERT INTO shop.t VALUES (2)")

    # the old primary comes back read-only; deploy makes it a replica of the new one
    access[db[0]].service("mariadb", "start")
    server.wait_ready(access[db[0]], FakeTask())
    assert node_sql.read_only(access[db[0]]) is True
    result = _action("deploy", path, files)
    assert result["state"] == "ok", _roles(result)
    position = node_sql.gtid_positions(access[new])["binlog_pos"]
    assert node_sql.wait_for_gtid(access[db[0]], position, 30)
    assert node_sql.query(access[db[0]], "SELECT COUNT(*) AS n FROM shop.t") == [{"n": "2"}]

    # switch back to the first node
    result = _action("switchover", path, files, options={"to": db[0]})
    assert result["sets"]["main"]["writer"] == db[0] and result["state"] == "ok", _roles(result)
    node_sql.execute(access[db[0]], "INSERT INTO shop.t VALUES (3)")

    # rebuild a replica from another
    result = _action("rebuild", path, files, node=db[2], confirm=db[2])
    assert result["state"] == "ok", _roles(result)
    assert node_sql.query(access[db[2]], "SELECT COUNT(*) AS n FROM shop.t") == [{"n": "3"}]

    # the seeded replica serves the others from their positions once it is the primary
    result = _action("switchover", path, files, options={"to": db[2]})
    assert result["sets"]["main"]["writer"] == db[2] and result["state"] == "ok", _roles(result)
    node_sql.execute(access[db[2]], "INSERT INTO shop.t VALUES (4)")
    position = node_sql.gtid_positions(access[db[2]])["binlog_pos"]
    for replica in db[:2]:
        assert node_sql.wait_for_gtid(access[replica], position, 30), replica
    result = _action("switchover", path, files, options={"to": db[0]})
    assert result["sets"]["main"]["writer"] == db[0] and result["state"] == "ok", _roles(result)

    # a fourth node joins; the primary's binary logs no longer reach back, so it is seeded
    node_sql.execute(access[db[0]], ["FLUSH BINARY LOGS"])
    newest = node_sql.query(access[db[0]], "SHOW BINARY LOGS")[-1]["Log_name"]
    node_sql.execute(access[db[0]], f"PURGE BINARY LOGS TO '{newest}'")
    assert node_sql.binary_logs_complete(access[db[0]]) is False
    _count(path, 4)
    result = _action("deploy", path, files, timeout=DEPLOY_TIMEOUT)
    assert result["state"] == "ok" and result["sets"]["main"]["tolerates"] == 3, _roles(result)
    assert any(s["name"].startswith(f"Copy the data of {db[0]}") for s in result["stages"])
    fourth = provider.access(next(n for n in provider.nodes() if n["name"] == db[3]))
    assert node_sql.query(fourth, "SELECT COUNT(*) AS n FROM shop.t") == [{"n": "4"}]

    # and leaves again
    _count(path, 3)
    result = _action("deploy", path, files, options={"remove_nodes": [db[3]]})
    assert result["state"] == "ok" and len(result["sets"]["main"]["members"]) == 3, _roles(result)

    snapshot = ended(deployments.run_action("delete", path, "local", confirm=f"{name}/local", store=files,
                                            options={"delete_data": True, "confirm_delete_data": f"{name}/local"}),
                     timeout=300)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        left = {"dba_deployment": deployment_id}
        assert engine.containers(left) == [] and engine.volumes(left) == [] and engine.networks(left) == []
    assert files.list_records() == []


def test_a_second_async_member_turns_semi_sync_on_without_a_restart(opened, run, tmp_path):
    """One member, then two: the primary takes semi-sync at run time and
    runs on; then one again, semi-sync's primary side off, still running."""
    name = f"s{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="async", nodes=1)
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    document["targets"]["local"]["publish"] = {"mariadb": 3350}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    db = [f"{name}-local-db-{i}" for i in (1, 2)]
    deployment_id = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        primary = provider.access(next(n for n in provider.nodes() if n["name"] == db[0]))

        def ran_on() -> bool:
            """Whether the primary's server ran all along since ``since``."""
            uptime = int(node_sql.global_status(primary, ["Uptime"])["uptime"])
            return uptime >= before + int(time.monotonic() - since) - 2

        since, before = time.monotonic(), int(node_sql.global_status(primary, ["Uptime"])["uptime"])
        _count(path, 2)
        result = _deploy(path, files)
        assert result["state"] == "ok" and result["sets"]["main"]["tolerates"] == 1, _roles(result)
        names = [s["name"] for s in result["stages"] if s["status"] == "succeeded"]
        assert f"Set the changed options on the running server of {db[0]}" in names, names
        assert ran_on(), "the primary was not restarted"
        variables = node_sql.global_variables(primary, ["rpl_semi_sync_master_enabled", "rpl_semi_sync_slave_enabled",
                                                        "rpl_semi_sync_master_wait_point", "read_only"])
        assert variables == {"rpl_semi_sync_master_enabled": "ON", "rpl_semi_sync_slave_enabled": "ON",
                             "rpl_semi_sync_master_wait_point": "AFTER_SYNC", "read_only": "OFF"}, variables
        node_sql.execute(primary, ["CREATE DATABASE shop", "CREATE TABLE shop.t (id INT PRIMARY KEY)",
                                   "INSERT INTO shop.t VALUES (1)"])
        assert node_sql.global_status(primary, ["Rpl_semi_sync_master_yes_tx"])["rpl_semi_sync_master_yes_tx"] != "0"

        _count(path, 1)
        result = _action("deploy", path, files, options={"remove_nodes": [db[1]]})
        assert result["state"] == "ok", _roles(result)
        assert ran_on(), "the primary was not restarted"
        assert node_sql.semi_sync_master_enabled(primary) is False
        again = _deploy(path, files)
        assert {s["status"] for s in again["stages"]} == {"skipped"}, again["stages"]
    finally:
        if deployment_id is not None:
            snapshot = ended(deployments.run_action("delete", path, "local", confirm=f"{name}/local", store=files,
                                                    options={"delete_data": True, "confirm_delete_data": f"{name}/local"}),
                             timeout=300)
            assert snapshot["status"] == task_manager.COMPLETED, snapshot


def test_the_engine_deploys_and_repairs_a_galera_set(opened, run, tmp_path):
    name = f"g{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="galera", nodes=3)
    document["design"]["sets"]["main"].update(tls="off", options={"innodb_buffer_pool_size": "64M"})
    # away from 3310 and 3340 on, which other live tests of a shared machine take
    document["targets"]["local"]["publish"] = {"mariadb": 3350}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    names = [f"{name}-local-db-{i}" for i in (1, 2, 3)]

    # deploy: bootstrapped from the first member, the others joined by a state transfer
    result = _deploy(path, files)
    assert result["state"] == "ok", result
    main = result["sets"]["main"]
    assert (main["state"], main["writer"], main["tolerates"]) == ("ok", names[0], 1), main
    assert [(m["role"], m["state"], m["view"]) for m in main["members"]] == [
        ("writer", "online", "primary"), ("reader", "online", "primary"), ("reader", "online", "primary")]
    [record] = files.list_records()
    deployment_id = record["deployment_id"]

    provider = ContainerProvider(opened[-1], deployment_id)
    access = {node["name"]: provider.access(node) for node in provider.nodes()}
    assert node_sql.global_status(access[names[1]], ["wsrep_cluster_size"]) == {"wsrep_cluster_size": "3"}
    node_sql.execute(access[names[0]], ["CREATE DATABASE live", "CREATE TABLE live.t (id INT PRIMARY KEY)",
                                        "INSERT INTO live.t VALUES (1)"])

    def rows(member):
        return [r["id"] for r in node_sql.query(access[member], "SELECT id FROM live.t ORDER BY id")]

    assert rows(names[2]) == ["1"], "replicated to every member"
    plan = deployments.get_deployment(path, "local", detail="plan", store=files)
    assert plan["changes"] == [] and plan["in_sync"] is True, plan

    # a member killed: the set goes on without tolerance; deploy rejoins it
    access[names[1]].service("mariadb", "kill")
    status = _status(files, deployment_id)
    assert status["state"] == "degraded" and status["sets"]["main"]["state"] in ("no_tolerance", "partial"), status
    node_sql.execute(access[names[0]], "INSERT INTO live.t VALUES (2)")
    result = _deploy(path, files)
    assert result["state"] == "ok", result
    assert rows(names[1]) == ["1", "2"]
    print("rejoin stages:", [s["name"] for s in result["stages"] if s["status"] == "succeeded"])

    # a member's server crashes: Docker starts it again with no deploy, and its start
    # recovers the position, so that it rejoins by an incremental state transfer
    crashed = names[2]
    access[crashed].run(["sh", "-c", 'for p in /proc/[0-9]*; do [ "$(cat "$p/comm" 2>/dev/null)" = mariadbd ] '
                                     '&& kill -SEGV "${p#/proc/}"; done'], component="mariadb")
    node_sql.execute(access[names[0]], "INSERT INTO live.t VALUES (20)")
    for _ in range(120):
        try:
            synced = node_sql.global_status(access[crashed], ["wsrep_local_state_comment"])
            if synced == {"wsrep_local_state_comment": "Synced"} and rows(crashed) == ["1", "2", "20"]:
                break
        except Exception:  # noqa: BLE001 - not up yet
            pass
        time.sleep(1)
    else:
        pytest.fail(f"{crashed} did not rejoin after its crash")
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        out, err = engine.logs(access[crashed].container("mariadb"), 5000)
    log = (out + err).decode("utf-8", "replace").splitlines()
    after = log[max(i for i, line in enumerate(log) if "got signal 11" in line):]
    print("after the crash:", *[line for line in after if re.search(r"IST|SST", line)], sep="\n  ")
    asked = [line for line in after if "####### IST uuid:" in line]
    assert asked and "uuid:00000000-0000-0000-0000-000000000000" not in asked[0], \
        "the restart asked for the writesets after its recovered position, not for all of them"
    assert any("Running IST" in line for line in after), "the member rejoined by an incremental state transfer"
    assert not any("Cleaning the existing datadir" in line for line in after), "its data was not copied again"
    node_sql.execute(access[names[0]], "DELETE FROM live.t WHERE id = 20")

    # a changed service command: the running member runs on, its restart makes it again
    member, component = access[names[1]], access[names[1]].container("mariadb")
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        before = engine.container(component)["Id"]
        assert member.define_service("mariadb", [*server.SERVICE_COMMAND, "--log-warnings=3"], user="mysql")
        assert engine.container(component)["Id"] == before and member.service("mariadb", "status") == "running"
        member.service("mariadb", "restart")
        made = engine.container(component)
        assert made["Id"] != before and made["Config"]["Cmd"][-1] == "--log-warnings=3"
    server.wait_ready(member, FakeTask())
    for _ in range(60):
        if node_sql.global_status(member, ["wsrep_local_state_comment"]) == {"wsrep_local_state_comment": "Synced"}:
            break
        time.sleep(1)
    assert rows(names[1]) == ["1", "2"], "made again with its configuration, it rejoined"

    # every member stopped: deploy bootstraps from the furthest and keeps the data
    for member in names:
        access[member].service("mariadb", "stop")
    assert _status(files, deployment_id)["sets"]["main"]["state"] == "unavailable"
    result = _deploy(path, files)
    assert result["state"] == "ok", result
    print("recovery stages:", [s["name"] for s in result["stages"] if s["status"] == "succeeded"])
    assert rows(names[0]) == ["1", "2"] and rows(names[2]) == ["1", "2"]

    # two members killed: the survivor has no quorum; deploy re-forms it there
    writer = result["sets"]["main"]["writer"]
    node_sql.execute(access[writer], "INSERT INTO live.t VALUES (3)")
    survivor = names[1]
    for member in names:
        if member != survivor:
            access[member].service("mariadb", "kill")
    # the survivor drops out of the primary component once it gives the others up (evs.inactive_timeout)
    for _ in range(90):
        status = _status(files, deployment_id)
        if status["sets"]["main"]["state"] != "no_tolerance":
            break
        time.sleep(1)
    assert status["state"] == "down" and status["sets"]["main"]["state"] == "no_quorum", status
    assert [m["view"] for m in status["sets"]["main"]["members"] if m["node"] == survivor] == ["non_primary"]
    result = _deploy(path, files)
    assert result["state"] == "ok", result
    stages = [s["name"] for s in result["stages"] if s["status"] == "succeeded"]
    print("quorum stages:", stages)
    assert f"Re-form the quorum of `main` on {survivor}" in stages
    assert all(rows(member) == ["1", "2", "3"] for member in names)

    snapshot = ended(deployments.run_action("delete", path, "local", confirm=f"{name}/local", store=files,
                                            options={"delete_data": True, "confirm_delete_data": f"{name}/local"}),
                     timeout=300)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        left = {"dba_deployment": deployment_id}
        assert engine.containers(left) == [] and engine.volumes(left) == [] and engine.networks(left) == []


def _delete(path, name, files, deployment_id) -> None:
    snapshot = ended(deployments.run_action("delete", path, "local", confirm=f"{name}/local", store=files,
                                            options={"delete_data": True, "confirm_delete_data": f"{name}/local"}),
                     timeout=300)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        left = {"dba_deployment": deployment_id}
        assert engine.containers(left) == [] and engine.volumes(left) == [] and engine.networks(left) == []


def test_an_async_set_with_tls_required(opened, run, tmp_path):
    """Two members with ``tls: required``: a client reaches the primary only
    over TLS, checking it with the authority the status names; the replica
    replicates over TLS; a third member is seeded over TLS."""
    from mysqlsh import mysql

    name = f"t{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="async", nodes=2)
    document["design"]["sets"]["main"].update(tls="required", options={"innodb_buffer_pool_size": "64M"})
    # away from the ports of the other live tests of a shared machine
    document["targets"]["local"]["publish"] = {"mariadb": 3360}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    db = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = None
    try:
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        [endpoint] = [e for e in result["endpoints"] if e.get("purpose") == "ca_certificate"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}

        # a client: over TLS, checking the server's certificate and name; never in the clear
        password = secrets.token_urlsafe(18)
        node_sql.ensure_account(access[db[0]], "dba_live", "%", ["SELECT"], password=password)
        port = int(opened[-1].engine.container(db[0])["HostConfig"]["PortBindings"]["3306/tcp"][0]["HostPort"])
        login = {"host": "127.0.0.1", "port": port, "user": "dba_live", "password": password}
        session = mysql.get_session({**login, "ssl-mode": "VERIFY_IDENTITY", "ssl-ca": endpoint["path"]})
        try:
            cipher = session.run_sql("SHOW SESSION STATUS LIKE 'Ssl_cipher'").fetch_one()[1]
            assert cipher, "the session is encrypted"
        finally:
            session.close()
        with pytest.raises(Exception, match="insecure transport|3159"):
            mysql.get_session({**login, "ssl-mode": "DISABLED"}).close()

        # replication over TLS, its account refusing anything else
        replica = node_sql.replica_status(access[db[1]])
        fields = replica.fields
        assert (fields["Master_SSL_Allowed"], fields["Master_SSL_Verify_Server_Cert"], replica.io_state) == (
            "Yes", "Yes", "Yes"), fields
        assert node_sql.account_requires_ssl(access[db[0]], "dba_replication", "%") is True
        node_sql.execute(access[db[0]], ["CREATE DATABASE shop", "CREATE TABLE shop.t (id INT PRIMARY KEY)",
                                         "INSERT INTO shop.t VALUES (1)"])
        position = node_sql.gtid_positions(access[db[0]])["binlog_pos"]
        assert node_sql.wait_for_gtid(access[db[1]], position, 30)

        # a third member, seeded over TLS: the primary's binary logs no longer reach back
        # (a log the replica still reads is kept: try until it moved on)
        for _ in range(20):
            node_sql.execute(access[db[0]], ["FLUSH BINARY LOGS"])
            newest = node_sql.query(access[db[0]], "SHOW BINARY LOGS")[-1]["Log_name"]
            node_sql.execute(access[db[0]], f"PURGE BINARY LOGS TO '{newest}'")
            if not node_sql.binary_logs_complete(access[db[0]]):
                break
            time.sleep(1)
        assert node_sql.binary_logs_complete(access[db[0]]) is False
        _count(path, 3)
        result = _deploy(path, files)
        assert result["state"] == "ok", _roles(result)
        assert any(s["name"].startswith("Copy the data of ") and s["name"].endswith(f"to {db[2]} over TLS")
                   for s in result["stages"]), [s["name"] for s in result["stages"]]
        third = provider.access(next(n for n in provider.nodes() if n["name"] == db[2]))
        assert node_sql.query(third, "SELECT COUNT(*) AS n FROM shop.t") == [{"n": "1"}]
        assert node_sql.replica_status(third).fields["Master_SSL_Allowed"] == "Yes"
        again = _action("deploy", path, files)
        assert {s["status"] for s in again["stages"]} == {"skipped"}, [
            s["name"] for s in again["stages"] if s["status"] != "skipped"]
    finally:
        if deployment_id:
            _delete(path, name, files, deployment_id)


def test_a_node_container_made_again_keeps_its_tls_files(opened, run, tmp_path):
    """A new published port makes the node container again: the deployment's
    authority and the node's key stay on its TLS volume, so nothing is
    issued again and a client still checks the server with the same
    authority."""
    from mysqlsh import mysql

    name = f"k{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="async", nodes=1)
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    document["targets"]["local"]["publish"] = {"mariadb": 3370}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    node = f"{name}-local-db-1"
    deployment_id = None
    key = ["openssl", "pkey", "-in", "/etc/mariadb-dba/tls/server-key.pem", "-pubout"]
    try:
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        authority = record["ca_certificates"]
        provider = ContainerProvider(opened[-1], deployment_id)
        before = provider.access(provider.nodes()[0]).run(key, as_root=True).stdout
        assert b"PUBLIC KEY" in before

        document = doc_lib.load(path)
        document["targets"]["local"]["publish"] = {"mariadb": 3371}
        doc_lib.save(path, document)
        plan = deployments.get_deployment(path, "local", detail="plan", store=files)
        assert ("replace", node) in [(c["op"], c["name"]) for c in plan["changes"]]
        assert not [c for c in plan["changes"] if c["what"] == "certificate"], plan["changes"]
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        ran = [s["name"] for s in result["stages"] if s["status"] == "succeeded"]
        assert not [s for s in ran if "authority" in s or "certificate" in s], ran
        [record] = files.list_records()
        assert record["ca_certificates"] == authority, "the same authority"
        provider = ContainerProvider(opened[-1], deployment_id)
        access = provider.access(provider.nodes()[0])
        assert access.run(key, as_root=True).stdout == before, "the same key"

        [endpoint] = [e for e in result["endpoints"] if e.get("purpose") == "ca_certificate"]
        password = secrets.token_urlsafe(18)
        node_sql.ensure_account(access, "dba_live", "%", ["SELECT"], password=password)
        port = int(opened[-1].engine.container(node)["HostConfig"]["PortBindings"]["3306/tcp"][0]["HostPort"])
        assert port >= 3371
        session = mysql.get_session({"host": "127.0.0.1", "port": port, "user": "dba_live", "password": password,
                                     "ssl-mode": "VERIFY_IDENTITY", "ssl-ca": endpoint["path"]})
        try:
            assert session.run_sql("SHOW SESSION STATUS LIKE 'Ssl_cipher'").fetch_one()[1]
        finally:
            session.close()
    finally:
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def test_a_galera_set_with_tls_on(opened, run, tmp_path):
    """Three Galera members with ``tls: on``: group communication over TLS,
    the joiners' state transfers encrypted with the nodes' certificates."""
    name = f"u{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="galera", nodes=3)
    document["design"]["sets"]["main"].update(tls="on", options={"innodb_buffer_pool_size": "64M"})
    document["targets"]["local"]["publish"] = {"mariadb": 3370}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    names = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = None
    try:
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {node["name"]: provider.access(node) for node in provider.nodes()}
        for member in names:
            variables = node_sql.global_variables(access[member], ["wsrep_provider_socket_ssl", "have_ssl"])
            assert variables == {"wsrep_provider_socket_ssl": "ON", "have_ssl": "YES"}, variables
        assert node_sql.global_status(access[names[2]], ["wsrep_cluster_size"]) == {"wsrep_cluster_size": "3"}
        log = access[names[1]].logs("mariadb", lines=2000)
        assert "OpenSSL-Encrypted" in log or "with cert=" in log, "the joiner's state transfer was encrypted"
        node_sql.execute(access[names[0]], ["CREATE DATABASE live", "CREATE TABLE live.t (id INT PRIMARY KEY)",
                                            "INSERT INTO live.t VALUES (1)"])
        assert node_sql.query(access[names[2]], "SELECT COUNT(*) AS n FROM live.t") == [{"n": "1"}]

        # a member rebuilt: a full state transfer over TLS from a donor
        result = _action("rebuild", path, files, node=names[2], confirm=names[2])
        assert result["state"] == "ok", result
        assert node_sql.query(access[names[2]], "SELECT COUNT(*) AS n FROM live.t") == [{"n": "1"}]
        again = _action("deploy", path, files)
        assert again["state"] == "ok"
    finally:
        if deployment_id:
            _delete(path, name, files, deployment_id)


def _set_topology(tmp_path, prefix, kind, **set_options) -> tuple:
    """A three-member topology of ``kind`` that publishes nothing, so that it
    meets no other run on a host port: its path, name and store."""
    name = f"{prefix}{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind=kind, nodes=3)
    document["design"]["sets"]["main"].update(options={"innodb_buffer_pool_size": "64M"}, **set_options)
    document["targets"]["local"]["publish"] = {}
    doc_lib.save(path, document)
    return path, name, store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))


def test_set_commands_on_an_async_set(opened, run, tmp_path):
    """A rolling restart of a primary and two replicas moves the writer and
    loses nothing; the deployment stopped and started again gives the
    writes back to the same primary, its replicas connected at once."""
    path, name, files = _set_topology(tmp_path, "r", "async")
    db = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}
        node_sql.execute(access[db[0]], ["CREATE DATABASE shop", "CREATE TABLE shop.t (id INT PRIMARY KEY)",
                                         "INSERT INTO shop.t VALUES (1)"])

        def replicated(writer, count):
            position = node_sql.gtid_positions(access[writer])["binlog_pos"]
            for member in db:
                # MASTER_GTID_WAIT on the writer waits for a replica's position, which its own writes do not move
                assert member == writer or node_sql.wait_for_gtid(access[member], position, 30), member
                assert node_sql.query(access[member], "SELECT COUNT(*) AS n FROM shop.t") == [{"n": str(count)}]

        result = _action("restart", path, files, set_name="main")
        new = result["sets"]["main"]["writer"]
        assert result["state"] == "ok" and new in db[1:], _roles(result)
        print("restart stages:", [s["name"] for s in result["stages"] if s["status"] == "succeeded"])
        assert node_sql.read_only(access[db[0]]) is True and node_sql.semi_sync_master_enabled(access[new]) is True
        node_sql.execute(access[new], "INSERT INTO shop.t VALUES (2)")
        replicated(new, 2)

        stopped = _action("stop", path, files)
        assert stopped["state"] == "down" and all(m["state"] == "offline" for m in stopped["sets"]["main"]["members"])
        since = time.monotonic()
        started = _action("start", path, files)
        took = time.monotonic() - since
        assert started["state"] == "ok" and started["sets"]["main"]["writer"] == new, _roles(started)
        print(f"start took {took:.1f} s:", [s["name"] for s in started["stages"] if s["status"] == "succeeded"])
        assert took < 60, "the replicas connected without waiting for MASTER_CONNECT_RETRY"
        assert all(node_sql.replica_status(access[m]).io_state == "Yes" for m in db if m != new)
        node_sql.execute(access[new], "INSERT INTO shop.t VALUES (3)")
        replicated(new, 3)

        # the writer killed and started by a node command: it takes the writes again, its replicas connect at once
        _action("kill", path, files, node=new)
        since = time.monotonic()
        started = _action("start", path, files, node=new)
        took = time.monotonic() - since
        assert started["state"] == "ok" and started["sets"]["main"]["writer"] == new, _roles(started)
        print(f"node start took {took:.1f} s:", [s["name"] for s in started["stages"] if s["status"] == "succeeded"])
        assert took < 60 and node_sql.read_only(access[new]) is False
        assert all(node_sql.replica_status(access[m]).io_state == "Yes" for m in db if m != new)
        node_sql.execute(access[new], "INSERT INTO shop.t VALUES (4)")
        replicated(new, 4)
    finally:
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def test_set_commands_on_a_galera_set(opened, run, tmp_path):
    """A rolling restart of three Galera members keeps the set up and moves
    the writes; the set stopped and started again is bootstrapped from its
    last position and keeps its data."""
    path, name, files = _set_topology(tmp_path, "w", "galera", tls="off")
    names = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}
        node_sql.execute(access[names[0]], ["CREATE DATABASE live", "CREATE TABLE live.t (id INT PRIMARY KEY)",
                                            "INSERT INTO live.t VALUES (1)"])

        def rows(member):
            return [r["id"] for r in node_sql.query(access[member], "SELECT id FROM live.t ORDER BY id")]

        result = _action("restart", path, files, set_name="main")
        assert result["state"] == "ok" and result["sets"]["main"]["writer"] == names[1], _roles(result)
        print("restart stages:", [s["name"] for s in result["stages"] if s["status"] == "succeeded"])
        assert result["summary"].endswith(f"The writes of `main` moved from {names[0]} to {names[1]}.")
        node_sql.execute(access[names[1]], "INSERT INTO live.t VALUES (2)")
        assert all(rows(member) == ["1", "2"] for member in names)

        stopped = _action("stop", path, files, set_name="main")
        assert stopped["sets"]["main"]["state"] == "unavailable", stopped["sets"]["main"]
        started = _action("start", path, files, set_name="main")
        assert started["state"] == "ok", _roles(started)
        print("start stages:", [s["name"] for s in started["stages"] if s["status"] == "succeeded"])
        assert all(rows(member) == ["1", "2"] for member in names)
    finally:
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def test_the_writer_of_a_galera_set_moves_and_fails_over(opened, run, tmp_path):
    """A switchover moves the writes; the writer killed leaves none until a
    failover names one, right after the kill; the killed one comes back as a
    reader; a failover needs a majority."""
    path, name, files = _set_topology(tmp_path, "s", "galera", tls="off")
    names = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}

        def writers(among):
            return [n for n in among if node_sql.read_only(access[n]) is False]

        moved = _action("switchover", path, files, set_name="main", options={"to": names[2]})
        print("switchover:", moved["summary"], moved["stages"])
        assert moved["state"] == "ok" and moved["sets"]["main"]["writer"] == names[2] and writers(names) == [names[2]]
        node_sql.execute(access[names[2]], ["CREATE DATABASE live", "CREATE TABLE live.t (id INT PRIMARY KEY)",
                                            "INSERT INTO live.t VALUES (1)"])

        killed = _action("kill", path, files, node=names[2])
        assert killed["sets"]["main"]["writer"] is None and not writers(names[:2])
        named = _action("failover", path, files, set_name="main")
        print("failover:", named["summary"], named["stages"])
        assert named["sets"]["main"]["writer"] == names[0] and writers(names[:2]) == [names[0]]
        node_sql.execute(access[names[0]], "INSERT INTO live.t VALUES (2)")
        back = _action("start", path, files, node=names[2])
        assert back["state"] == "ok" and writers(names) == [names[0]], _roles(back)
        assert all([r["id"] for r in node_sql.query(access[n], "SELECT id FROM live.t ORDER BY id")] == ["1", "2"]
                   for n in names)

        for member in names[:2]:
            _action("kill", path, files, node=member)
        refused = ended(deployments.run_action("failover", path, "local", store=files, set_name="main"), timeout=300)
        assert refused["status"] == task_manager.FAILED and "is synced in a primary component" in refused["error"]
    finally:
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def test_recover_and_rebuild_on_a_galera_set(opened, run, tmp_path):
    """Two of three Galera members killed: recover re-forms the quorum on
    the survivor and brings them back; a member rebuilt from a donor named;
    the set stopped and recovered from a member chosen and confirmed. The
    data stays through all of it."""
    path, name, files = _set_topology(tmp_path, "g", "galera", tls="off")
    names = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}
        node_sql.execute(access[names[0]], ["CREATE DATABASE live", "CREATE TABLE live.t (id INT PRIMARY KEY)",
                                            "INSERT INTO live.t VALUES (1)"])

        def rows(member):
            return [r["id"] for r in node_sql.query(access[member], "SELECT id FROM live.t ORDER BY id")]

        for member in names[1:]:
            _action("kill", path, files, node=member)
        deadline = time.monotonic() + 60   # the survivor leaves the primary component after evs.inactive_timeout
        while _status(files, deployment_id)["sets"]["main"]["state"] != "no_quorum":
            assert time.monotonic() < deadline, _status(files, deployment_id)["sets"]["main"]
            time.sleep(2)
        recovered = _action("recover", path, files, set_name="main")
        print("recover stages:", [s["name"] for s in recovered["stages"] if s["status"] == "succeeded"])
        assert recovered["state"] == "ok", _roles(recovered)
        assert recovered["summary"].endswith(f"The quorum of `main` was re-formed on {names[0]}."), recovered["summary"]
        assert all(rows(member) == ["1"] for member in names)

        rebuilt = _action("rebuild", path, files, node=names[2], confirm=names[2], options={"donor": names[1]})
        assert rebuilt["state"] == "ok", _roles(rebuilt)
        assert "by a full state transfer from " + names[1] in " ".join(s["name"] for s in rebuilt["stages"])
        assert rows(names[2]) == ["1"]

        node_sql.execute(access[names[0]], "INSERT INTO live.t VALUES (2)")
        assert _action("stop", path, files, set_name="main")["sets"]["main"]["state"] == "unavailable"
        chosen = _action("recover", path, files, set_name="main", options={"from": names[1], "method": "full"},
                         confirm=names[1])
        print("forced recover stages:", [s["name"] for s in chosen["stages"] if s["status"] == "succeeded"])
        assert chosen["state"] == "ok", _roles(chosen)
        assert chosen["summary"].endswith(f"`main` was bootstrapped from {names[1]}."), chosen["summary"]
        assert all(rows(member) == ["1", "2"] for member in names), "all stopped at the same position"
    finally:
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def test_a_galera_set_with_an_arbitrator_node(opened, run, tmp_path, garbd_packages):
    """Two Galera members and a node for `garbd`, with TLS: the members
    count the arbitrator in their cluster address, and one of them goes on
    alone with its vote when the other is killed."""
    path, name, files = _set_topology(tmp_path, "a", "galera", tls="on")
    document = doc_lib.load(path)
    document["design"]["groups"]["db"]["count"] = 2
    document["design"]["groups"]["arb"] = {"components": ["garbd"], "count": 1, "set": "main"}
    doc_lib.save(path, document)
    names = [f"{name}-local-db-{i}" for i in (1, 2)]
    deployment_id = None
    try:
        snapshot = ended(deployments.run_action("deploy", path, "local", store=files), timeout=DEPLOY_TIMEOUT)
        assert snapshot["status"] == task_manager.COMPLETED, snapshot
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}
        arbiter = f"{name}-local-arb-1"
        assert images.is_arbiter(access[arbiter].image("garbd")) and access[arbiter].service("garbd", "status") == "running"
        for member in names:
            assert node_sql.global_status(access[member], ["wsrep_local_state_comment"]) == {
                "wsrep_local_state_comment": "Synced"}
            assert f",{access[arbiter].node['private_address']}\"" in server.read_config(access[member]), \
                "the arbitrator ends the cluster address"
        assert node_sql.global_status(access[names[0]], ["wsrep_cluster_size"]) == {"wsrep_cluster_size": "3"}
        assert snapshot["result"]["state"] == "ok", snapshot
        plan = deployments.get_deployment(path, "local", detail="plan", store=files)
        assert plan["changes"] == [], "and a second deploy has nothing to do"

        killed = _action("kill", path, files, node=names[1])
        assert killed["state"] == "degraded", killed
        time.sleep(15)   # the others give the killed one up
        node_sql.execute(access[names[0]], "CREATE DATABASE alone")
        assert node_sql.global_status(access[names[0]], ["wsrep_cluster_size", "wsrep_cluster_status"]) == {
            "wsrep_cluster_size": "2", "wsrep_cluster_status": "Primary"}
        repaired = _deploy(path, files)
        assert repaired["state"] == "ok", repaired
    finally:
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def _grafana(status, path, body=None) -> tuple:
    """A call of a deployment's Grafana, as anyone reaching its port makes it: the status code and the answer."""
    [url] = [e["url"] for e in status["endpoints"] if e["component"] == "monitoring"]
    request = urllib.request.Request(url.rstrip("/") + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            return answer.status, json.loads(answer.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None


def _metric(status, query, until=lambda found: found, seconds=90) -> dict:
    """What a query answers through Grafana, by node, once ``until`` says it is there."""
    path = f"/api/datasources/proxy/uid/{dashboards.DATASOURCE}/api/v1/query?" + urllib.parse.urlencode({"query": query})
    deadline = time.monotonic() + seconds
    while True:
        code, answer = _grafana(status, path)
        found = {} if code != 200 else {r["metric"].get("instance"): float(r["value"][1])
                                        for r in answer["data"]["result"]}
        if until(found) or time.monotonic() > deadline:
            return found
        time.sleep(2)


def _unanswered(status, names) -> list:
    """The panels' queries of some dashboards that find nothing."""
    return [(name, title) for name, title, query in dashboards.queries() if name in names
            and not _metric(status, query.replace("$node", ".*").replace("$__rate_interval", "1m"), seconds=30)]


@pytest.mark.parametrize("kind, options, expected", [
    ("async", {"tls": "required"}, ("servers", "hosts", "replication")),
    ("galera", {}, ("servers", "hosts", "galera"))])
def test_the_management_node_monitors_a_set(opened, run, tmp_path, kind, options, expected):
    """A set deployed without monitoring gets it, its servers running on;
    the figures of every node reach Grafana, which lets anyone look and no
    one change; a stopped server shows; and it goes again."""
    path, name, files = _set_topology(tmp_path, "m", kind, **options)
    document = doc_lib.load(path)
    db = [f"{name}-local-db-{i}" for i in range(1, document["design"]["groups"]["db"]["count"] + 1)]
    deployment_id = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        engine = provider.engine
        before = {n: engine.container(f"{n}-mariadb")["State"]["StartedAt"] for n in db}

        document = doc_lib.load(path)
        document["design"]["groups"]["db"]["components"] = ["mariadb", "agent"]
        document["design"]["components"] = {"agent": {"interval": 5}}
        document["design"]["groups"]["mgmt"] = {"components": ["monitoring"], "count": 1}
        document["targets"]["local"]["publish"] = {"monitoring": 3300 if kind == "async" else 3320}
        doc_lib.save(path, document)
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        assert {n: engine.container(f"{n}-mariadb")["State"]["StartedAt"] for n in db} == before
        plan = deployments.get_deployment(path, "local", detail="plan", store=files)
        assert plan["in_sync"] is True, plan["changes"]
        assert {s["status"] for s in _deploy(path, files)["stages"]} == {"skipped"}

        up = _metric(result, "mysql_up", lambda found: len(found) == len(db) and all(found.values()))
        assert up == dict.fromkeys(db, 1.0), up
        assert set(_metric(result, "node_load1", lambda found: len(found) == len(db))) == set(db)
        writer = result["sets"]["main"]["writer"]
        read_only = _metric(result, "mysql_global_variables_read_only")
        assert [n for n, value in read_only.items() if not value] == [writer], read_only
        time.sleep(15)   # rates need a few samples
        assert _unanswered(result, expected) == []
        code, found = _grafana(result, "/api/search?type=dash-db")
        assert code == 200 and {d["uid"] for d in found} == {f"dba-{n}" for n in dashboards.build(5)}
        assert _grafana(result, "/api/dashboards/db", {"dashboard": {"title": "x"}})[0] in (401, 403)
        assert _grafana(result, "/api/admin/settings")[0] in (401, 403)

        # one node a sample a second for a time: it ends by itself, the agent running on
        agent = engine.container(f"{writer}-agent")["State"]["StartedAt"]
        fast = _action("set_collection", path, files, node=writer, options={"interval": 1, "duration": 25})
        assert fast["collection"]["nodes"] == [writer]
        deadline = time.monotonic() + 22
        samples = _metric(result, "count_over_time(mysql_up[12s])", lambda found: found.get(writer, 0) >= 9, seconds=22)
        assert samples.get(writer, 0) >= 9 and max(samples.get(n, 0) for n in db if n != writer) <= 4, samples
        while engine.container(f"{writer}-agent_fast") and time.monotonic() < deadline + 20:
            time.sleep(1)
        assert engine.container(f"{writer}-agent_fast") is None and engine.container(f"{writer}-agent_fast_timer") is None
        assert engine.container(f"{writer}-agent")["State"]["StartedAt"] == agent

        other = next(n for n in db if n != writer)
        _action("stop", path, files, component=f"{other}/mariadb")
        assert _metric(result, "mysql_up", lambda found: found.get(other) == 0)[other] == 0
        _action("start", path, files, component=f"{other}/mariadb")

        document = doc_lib.load(path)
        document["design"]["groups"]["db"]["components"] = ["mariadb"]
        del document["design"]["groups"]["mgmt"], document["design"]["components"]
        document["targets"]["local"]["publish"] = {}
        doc_lib.save(path, document)
        result = _deploy(path, files)
        assert result["state"] == "ok" and not [c for n in result["nodes"] for c in n["components"]
                                                if c["component"] != "mariadb"], result
    finally:
        if deployment_id is None:
            deployment_id = next((r["deployment_id"] for r in files.list_records()), None)
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def test_node_commands_on_a_single_node(opened, run, tmp_path):
    """Stop, start, restart and kill of a single node's server, each
    reflected by the status, then a deploy completing what was killed.
    Publishes nothing, so that it meets no other run on a host port."""
    name = f"n{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="async", nodes=1)
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    document["targets"]["local"]["publish"] = {}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    node = f"{name}-local-db-1"

    def act(action, **scope):
        snapshot = ended(deployments.run_action(action, path, "local", store=files, **scope), timeout=600)
        assert snapshot["status"] == task_manager.COMPLETED, snapshot
        return snapshot["result"]

    try:
        result = act("deploy")
        assert result["state"] == "ok", result

        stopped = act("stop", node=node)
        assert stopped["nodes"][0]["components"][0]["state"] == "stopped", stopped
        assert stopped["sets"]["main"]["members"][0]["state"] == "offline" and stopped["state"] == "down"

        started = act("start", node=node)
        assert started["state"] == "ok" and started["sets"]["main"]["writer"] == node, started

        restarted = act("restart", component=f"{node}/mariadb")
        assert restarted["state"] == "ok", restarted

        killed = act("kill", node=node)
        assert killed["nodes"][0]["components"][0]["state"] == "failed", killed
        assert killed["state"] == "down"
        status = deployments.get_deployment(path, "local", store=files)
        assert status["nodes"][0]["components"][0]["state"] == "failed", "a killed server is not started again"
        logs = deployments.get_deployment(path, "local", detail="logs", component=f"{node}/mariadb", lines=20,
                                          store=files)
        assert logs["lines"], logs

        again = act("deploy")
        assert again["state"] == "ok", again
        history = deployments.get_deployment(path, "local", detail="history", store=files)["records"]
        assert [(r["action"], r["status"]) for r in history] == [
            (action, "succeeded") for action in ("deploy", "kill", "restart", "start", "stop", "deploy")]
    finally:
        if files.list_records():
            snapshot = ended(deployments.run_action("delete", path, "local", confirm=f"{name}/local", store=files,
                                                    options={"delete_data": True, "confirm_delete_data": f"{name}/local"}),
                             timeout=300)
            assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert files.list_records() == []


# No older 11.8 release is published with the client and Galera: the 11.8.9
# packages of the shell's v26.10.0 hold the server alone. So the release an
# upgrade starts from here is a stand-in: 11.8.10's package published again as
# 11.8.9, from a file. Its servers say 11.8.10 and mariadb-upgrade has nothing
# to do, but each member's switch from one node image to another, its start
# and rejoin, and the order of the members are the real ones.
STAND_IN = "11.8.9"


@pytest.fixture
def older_release(monkeypatch, tmp_path):
    """The index with the stand-in 11.8.9 published beside 11.8.10."""
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        platform = images.platform_of(engine.info()["Architecture"])
    copy = tmp_path / f"mariadb-{STAND_IN}-stand-in-{platform}.tar.gz"
    shutil.copyfile(server_packages.fetch_package("11.8.10", platform), copy)
    sha = hashlib.sha256(copy.read_bytes()).hexdigest()
    # published for both platforms; only the engine's is fetched
    entry = {"9": [{"os": key, "url": copy.as_uri(), "sha256sum": sha} for key in server_packages.LINUX_PLATFORMS]}
    real = server_packages.load_index

    def load_index():
        index = real()
        for found in index["serverVersions"]:
            if (found.get("major"), found.get("minor")) == (11, 8):
                found["patches"] = [entry, *found["patches"]]
        return index

    monkeypatch.setattr(server_packages, "load_index", load_index)


def _version(path, version) -> None:
    document = doc_lib.load(path)
    document["design"]["sets"]["main"]["version"] = version
    doc_lib.save(path, document)


def _upgraded(path, files, access, names) -> dict:
    """The file moved from the stand-in to the series, its plan offering
    11.8.10, and the upgrade run; answers its result."""
    _version(path, "11.8")
    plan = deployments.get_deployment(path, "local", detail="plan", store=files)
    notes = [e["message"] for e in plan["not_applied"] if e["what"] == "version"]
    assert len(notes) == 1 and notes[0].startswith("MariaDB 11.8.10 is available;"), plan["not_applied"]
    since = time.monotonic()
    result = _action("upgrade", path, files, timeout=DEPLOY_TIMEOUT)
    print(f"upgrade took {time.monotonic() - since:.1f} s:",
          [s["name"] for s in result["stages"] if s["status"] == "succeeded"])
    assert {n: images.release_of(access[n].image("mariadb")) for n in names} == {n: "11.8.10" for n in names}
    assert result["state"] == "ok", result
    with pytest.raises(DbaError, match="runs MariaDB 11.8.10 already"):
        deployments.run_action("upgrade", path, "local", store=files)
    return result


def test_a_rolling_upgrade_of_an_async_set(opened, run, tmp_path, older_release):
    """A primary and two replicas from the stand-in 11.8.9 to 11.8.10: the replicas
    first, then a switchover, then the old primary, nothing lost; the node
    containers and their addresses kept."""
    path, name, files = _set_topology(tmp_path, "u", "async")
    _version(path, STAND_IN)
    db = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        nodes = provider.nodes()
        before = {n["name"]: (n["id"], n["private_address"]) for n in nodes}
        access = {n["name"]: provider.access(n) for n in nodes}
        node_sql.execute(access[db[0]], ["CREATE DATABASE shop", "CREATE TABLE shop.t (id INT PRIMARY KEY)",
                                         "INSERT INTO shop.t VALUES (1)"])

        result = _upgraded(path, files, access, db)
        new = result["sets"]["main"]["writer"]
        assert new in db[1:] and f"moved from {db[0]} to {new}" in result["summary"], result["summary"]
        assert {n["name"]: (n["id"], n["private_address"]) for n in provider.nodes()} == before
        node_sql.execute(access[new], "INSERT INTO shop.t VALUES (2)")
        position = node_sql.gtid_positions(access[new])["binlog_pos"]
        for member in db:
            assert member == new or node_sql.wait_for_gtid(access[member], position, 30), member
            assert node_sql.query(access[member], "SELECT COUNT(*) AS n FROM shop.t") == [{"n": "2"}], member
        assert deployments.get_deployment(path, "local", detail="plan", store=files)["changes"] == []
    finally:
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def test_a_rolling_upgrade_of_a_galera_set(opened, run, tmp_path, older_release):
    """Three members from the stand-in 11.8.9 to 11.8.10, one at a time, each joining by
    IST; the writes moved before the old writer goes, nothing lost."""
    path, name, files = _set_topology(tmp_path, "v", "galera", tls="off")
    _version(path, STAND_IN)
    db = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}
        node_sql.execute(access[db[0]], ["CREATE DATABASE shop", "CREATE TABLE shop.t (id INT PRIMARY KEY)",
                                         "INSERT INTO shop.t VALUES (1)"])
        committed = {m: node_sql.global_status(access[m], ["wsrep_last_committed"]) for m in db}
        print("committed before:", committed)

        result = _upgraded(path, files, access, db)
        assert f"moved from {db[0]} to " in result["summary"], result["summary"]
        print("committed after:", {m: node_sql.global_status(access[m], ["wsrep_last_committed"]) for m in db})
        writer = result["sets"]["main"]["writer"]
        node_sql.execute(access[writer], "INSERT INTO shop.t VALUES (2)")
        for member in db:
            assert node_sql.query(access[member], "SELECT COUNT(*) AS n FROM shop.t") == [{"n": "2"}], member
        with engine_lib.EngineClient(engine_lib.discover()) as engine:
            out, err = engine.logs(access[db[2]].container("mariadb"), 5000)
        print("db-3 after its upgrade:", *[line for line in (out + err).decode("utf-8", "replace").splitlines()
                                            if re.search(r"IST|SST|State transfer", line)][-6:], sep="\n  ")
    finally:
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def _benchmarked(path, files, access, names, **kwargs) -> dict:
    """A short benchmark of every workload: its results, checked, and the
    schema and account gone from every member afterwards."""
    result = _action("benchmark", path, files, options={"seconds": 10, **kwargs.pop("options", {})}, **kwargs)
    found = result["benchmark"]
    print("benchmark:", result["summary"])
    print("stages:", [(s["name"], s["seconds"]) for s in result["stages"]])
    assert result["state"] == "ok", _roles(result)
    for workload, figures in found["workloads"].items():
        assert figures["transactions_per_second"] > 0 and figures["latency_p95_ms"] > 0, (workload, figures)
    for name in names:
        assert node_sql.query(access[name], "SELECT COUNT(*) AS n FROM information_schema.schemata "
                                            "WHERE schema_name = 'dba_benchmark'") == [{"n": "0"}], name
    return result


def test_a_benchmark_of_an_async_set_with_tls_required(opened, run, tmp_path):
    """sysbench from a client container over TLS: writes on the writer,
    reads on every member; a set holding data runs only with allow_data
    and a yes."""
    path, name, files = _set_topology(tmp_path, "b", "async", tls="required")
    db = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}

        result = _benchmarked(path, files, access, db)
        writer = result["sets"]["main"]["writer"]
        assert result["benchmark"]["workloads"]["read_only"]["targets"] == db
        assert result["benchmark"]["workloads"]["write_only"]["targets"] == [writer]

        node_sql.execute(access[writer], ["CREATE DATABASE shop", "CREATE TABLE shop.t (id INT PRIMARY KEY)"])
        with pytest.raises(DbaError, match="holds data in `shop`"):
            deployments.run_action("benchmark", path, "local", store=files)
        _benchmarked(path, files, access, db, options={"allow_data": True, "workloads": ["read_write"]},
                     ask=lambda question: True)
        assert node_sql.query(access[writer], "SELECT COUNT(*) AS n FROM shop.t") == [{"n": "0"}], "kept"
    finally:
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def test_a_benchmark_of_a_galera_set(opened, run, tmp_path):
    path, name, files = _set_topology(tmp_path, "c", "galera")
    db = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}
        result = _benchmarked(path, files, access, db)
        assert result["benchmark"]["workloads"]["read_only"]["targets"] == db
    finally:
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


# An S3 service on the engine for the backup's tests: Versity's gateway onto
# a folder, whose buckets are its folders.
S3_GATEWAY_IMAGE = "versity/versitygw"


def _s3_gateway(engine, near: str, labels: dict) -> dict:
    """An S3 gateway on the network of the node container ``near``, with a
    bucket; the S3 target that writes to it, its secret included."""
    node = engine.container(near)
    [network] = node["NetworkSettings"]["Networks"]
    if engine.image(S3_GATEWAY_IMAGE) is None:
        engine.pull(S3_GATEWAY_IMAGE)
    access_key, secret = "dba" + secrets.token_hex(4), secrets.token_hex(16)
    name = f"{near}-s3"
    engine.create_container(name, {
        "Image": S3_GATEWAY_IMAGE, "Entrypoint": ["sh", "-c"],
        "Cmd": [f"mkdir -p /data/backups && exec versitygw --access {access_key} --secret {secret} posix /data"],
        "Labels": labels, "HostConfig": {"NetworkMode": network}})
    engine.start(name)
    address = engine.container(name)["NetworkSettings"]["Networks"][network]["IPAddress"]
    return {"name": name, "bucket": "backups", "endpoint": f"http://{address}:7070", "access_key_id": access_key,
            "secret_access_key": secret}


def _dumped(engine, gateway: dict, prefix: str) -> list:
    """The files of a dump in the gateway's bucket."""
    code, out, _ = engine.exec(gateway["name"], ["find", f"/data/{gateway['bucket']}/{prefix}", "-type", "f"])
    return sorted(line.rsplit("/", 1)[-1] for line in out.decode().splitlines()) if code == 0 else []


def _backed_up(path, files, engine, gateway, target_name, access=None, **options) -> dict:
    def where():
        for c in engine.containers({layout.LABEL_CLIENT: "shell"}):
            name = c["Names"][0].lstrip("/")
            print("client:", name, c["State"], [part[-3000:] for part in engine.logs(name)])
        for member, a in (access or {}).items():
            print("processlist:", member, node_sql.query(a, "SHOW FULL PROCESSLIST"))

    result = _action("backup", path, files, timeout=420, on_timeout=where,
                     options={"s3_target": target_name, **options})
    found = result["backup"]
    print("backup:", result["summary"])
    print("stages:", [(s["name"], s["seconds"]) for s in result["stages"]])
    dumped = _dumped(engine, gateway, found["prefix"])
    print("files:", dumped)
    assert {"@.json", "@.done.json", "@.users.sql", "shop.sql", "shop@t.sql"} <= set(dumped), dumped
    assert gateway["secret_access_key"] not in str(result)
    return result


def _rows(access, members) -> dict:
    return {member: node_sql.query(access[member], "SELECT COUNT(*) AS n FROM shop.t")[0]["n"] for member in members}


def _restored(path, files, access, members, gateway, **options) -> dict:
    """A restore of the newest backup; every member holds what it loaded,
    and none the account."""
    result = _action("restore", path, files, timeout=420, options=options,
                     ask=lambda question: print("asked:", question) or True)
    print("restore:", result["summary"])
    print("stages:", [(s["name"], s["seconds"]) for s in result["stages"]])
    assert result["state"] == "ok", _roles(result)
    assert gateway["secret_access_key"] not in str(result)
    assert {str(n) for n in _rows(access, members).values()} == {"2"}, _rows(access, members)
    for member in members:
        assert not node_sql.user_exists(access[member], "dba_restore"), member
    return result


def _restores(path, files, access, members, writer, gateway) -> None:
    """What a set's restores do with the newest backup: refused while the
    set holds its schema; loaded into the writer, with the accounts where
    asked for, once the schema is gone; and with replace, the rows written
    since dropped again."""
    with pytest.raises(DbaError, match="holds tables in `shop` already"):
        deployments.run_action("restore", path, "local", store=files)
    node_sql.execute(access[writer], ["DROP DATABASE shop", "DROP USER 'shop_app'@'%'"])
    result = _restored(path, files, access, members, gateway, users=True)
    assert result["restore"]["tables"] == 1 and result["restore"]["accounts"] >= 1, result["restore"]
    for member in members:
        assert node_sql.user_exists(access[member], "shop_app"), member
    node_sql.execute(access[writer], ["INSERT INTO shop.t VALUES (3, 'c')"])
    result = _restored(path, files, access, members, gateway, replace=True)
    assert result["restore"]["replace"] is True


@pytest.fixture
def s3_target():
    """Stores S3 targets of the run; deletes them at the end."""
    from dba_plugin.dba_core.lib import s3_targets

    stored = []

    def store(gateway) -> str:
        name = f"dba-live-{secrets.token_hex(3)}"
        s3_targets.store_target(name, gateway["bucket"], gateway["access_key_id"], gateway["secret_access_key"],
                                endpoint=gateway["endpoint"])
        stored.append(name)
        return name

    yield store
    for name in stored:
        s3_targets.delete_target(name)


@pytest.fixture
def client_shell(monkeypatch, own_packages):
    """The shell the backup and restore clients run: with
    ``DBA_TEST_SHELL_VERSION`` that version, such as a build of our own
    (``26.12.2-dev.20261230``), which is never picked by itself; else the
    one the actions pick. It is taken from the user's package repository in
    its default folder and copied to the tests' own."""
    version = os.environ.get("DBA_TEST_SHELL_VERSION")
    if not version:
        return
    users = Repository(FolderStorage(own_packages.removesuffix("-tests")))

    def named(platform):
        unit = users.find(package_layout.SHELL, version, platform)
        if unit is None:
            raise DbaError(f"{users.location} has no mariadb-shell {version} for {platform}.")
        package_settings.own_repository().add(package_layout.SHELL, version, platform, [users.file(unit, unit.package)],
                                              replace=True)
        print("client shell:", version, platform)
        return server_packages.ShellPackage(version, unit.package, "", "")

    monkeypatch.setattr(server_packages, "shell_package", named)


def test_a_backup_of_an_async_set_with_tls_required(opened, run, tmp_path, s3_target, client_shell):
    """The shell's dump from a replica, over TLS checked against the
    deployment's authority, to an S3 bucket; the account gone afterwards."""
    path, name, files = _set_topology(tmp_path, "s", "async", tls="required")
    db = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = gateway = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}
        writer = _status(files, deployment_id)["sets"]["main"]["writer"]
        node_sql.execute(access[writer], ["CREATE DATABASE shop", "CREATE TABLE shop.t (id INT PRIMARY KEY, v TEXT)",
                                          "INSERT INTO shop.t VALUES (1, 'a'), (2, 'b')",
                                          f"CREATE USER 'shop_app'@'%' IDENTIFIED BY '{secrets.token_hex(8)}'",
                                          "GRANT SELECT ON shop.* TO 'shop_app'@'%'"])
        gateway = _s3_gateway(provider.engine, writer, run)
        target = s3_target(gateway)

        result = _backed_up(path, files, provider.engine, gateway, target, prefix="shop/first")
        found = result["backup"]
        assert found["source"] != writer and not found["from_writer"] and found["tls"] is True
        assert found["schemas"] == 1 and found["tables"] == 1 and found["rows"] == 2, found
        assert result["state"] == "ok", _roles(result)
        for member in db:
            assert not node_sql.user_exists(access[member], "dba_backup"), member
        [kept] = [r for r in deployments.get_deployment(path, "local", detail="history", store=files)["records"]
                  if r["action"] == "backup"]
        assert kept["backup"]["url"] == "s3://backups/shop/first" and kept["backup"]["schema_names"] == ["shop"]
        _restores(path, files, access, db, writer, gateway)
    finally:
        if gateway is not None:
            provider.engine.remove_container(gateway["name"], force=True)
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)


def test_a_backup_of_a_galera_set(opened, run, tmp_path, s3_target, client_shell):
    """The backup from a member that takes no writes, then the restores,
    loaded into the writer and spread by the cluster."""
    path, name, files = _set_topology(tmp_path, "t", "galera")
    db = [f"{name}-local-db-{i}" for i in (1, 2, 3)]
    deployment_id = gateway = None
    try:
        assert _deploy(path, files)["state"] == "ok"
        [record] = files.list_records()
        deployment_id = record["deployment_id"]
        provider = ContainerProvider(opened[-1], deployment_id)
        access = {n["name"]: provider.access(n) for n in provider.nodes()}
        writer = _status(files, deployment_id)["sets"]["main"]["writer"]
        node_sql.execute(access[writer], ["CREATE DATABASE shop", "CREATE TABLE shop.t (id INT PRIMARY KEY, v TEXT)",
                                          "INSERT INTO shop.t VALUES (1, 'a'), (2, 'b')",
                                          f"CREATE USER 'shop_app'@'%' IDENTIFIED BY '{secrets.token_hex(8)}'"])
        gateway = _s3_gateway(provider.engine, writer, run)
        result = _backed_up(path, files, provider.engine, gateway, s3_target(gateway), access=access)
        assert result["backup"]["source"] != writer and result["backup"]["rows"] == 2
        assert result["state"] == "ok", _roles(result)
        _restores(path, files, access, db, writer, gateway)
    finally:
        if gateway is not None:
            provider.engine.remove_container(gateway["name"], force=True)
        if deployment_id is not None:
            _delete(path, name, files, deployment_id)
