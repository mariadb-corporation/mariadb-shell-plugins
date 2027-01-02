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

"""Tests for what each action and detail needs (:mod:`...lib.topology.needs`)
and for the node commands: start, stop, restart, kill and rebuild of a node
or a component, and removing a member by name - on scripted nodes and on a
container target of the fake engine."""

# cSpell:ignore mysqlsh MariaDB

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments
from dba_plugin.dba_core.lib.access.base import Result
from dba_plugin.dba_core.lib.access.fake import FakeNodes, fake_node
from dba_plugin.dba_core.lib.cluster import async_set, commands, engine as engine_lib, server
from dba_plugin.dba_core.lib.general import DbaError, NotOffered
from dba_plugin.dba_core.lib.policy import ALLOW, Decision, Policy, PolicyRefusal
from dba_plugin.dba_core.lib.provider import (CAP_CLIENT, CAP_FIREWALLS, CAP_HOST_SPREADING, CAP_NODE_ACCESS, CAP_OS,
                                              CAP_VOLUMES)
from dba_plugin.dba_core.lib.topology import document as doc_lib, needs, options
from dba_plugin.dba_core.tests.fake_cloud import FakeTask
from dba_plugin.dba_core.tests.fake_docker import docker, packages  # noqa: F401 - the fixtures
from dba_plugin.dba_core.tests.fake_server import FakeServer, serve
from dba_plugin.dba_core.tests.fixtures import AN_AGENT, task_ended as ended
from dba_plugin.dba_core.tests.unit.test_container_deployments import (  # noqa: F401 - the fixtures
    SOLO, deploy, engine, files, node_containers, single, the_record)

VM = frozenset({CAP_FIREWALLS, CAP_HOST_SPREADING, CAP_VOLUMES})
CONTAINERS = frozenset({CAP_VOLUMES, CAP_NODE_ACCESS, CAP_CLIENT})
NODE_COMMANDS = ["start", "stop", "restart", "kill"]
SET_ACTIONS = ["switchover", "failover"]
LATER = ["recover"]


# --- The table -------------------------------------------------------------------------


def test_every_action_and_detail_has_its_row():
    assert {name for what, name in needs.NEEDS if what == needs.ACTION} == set(options.ACTIONS)
    assert {name for what, name in needs.NEEDS if what == needs.DETAIL} == set(deployments.DETAILS_DEPLOYMENT)
    for (what, name), row in needs.NEEDS.items():
        if what == needs.ACTION:
            assert set(row.scopes) <= set(options.ACTIONS[name]["scopes"]), name


def test_the_policy_classes_follow_the_contract():
    classes = {name: needs.need(name).policy for name in options.ACTIONS}
    assert classes == {"deploy": "change", "switchover": "operate", "failover": "operate", "recover": "operate",
                       "start": "operate", "stop": "operate", "restart": "operate", "kill": "operate",
                       "rebuild": "destroy", "upgrade": "change", "benchmark": "change", "backup": "operate", "restore": "change",
                       "set_collection": "operate", "update_os": "operate", "delete": "destroy"}
    assert needs.need("rebuild").confirm == needs.CONFIRM_NODE
    assert needs.need("delete").confirm == needs.CONFIRM_DEPLOYMENT


def _kinds(vendor, capabilities, kind, names, what=needs.ACTION) -> dict:
    found = {}
    for name in names:
        refused = needs.refusal(name, what, vendor=vendor, kind=kind, capabilities=capabilities)
        found[name] = refused and refused.kind
    return found


NOT_YET, NOT_SUPPORTED = needs.NOT_YET, needs.NOT_SUPPORTED


@pytest.mark.parametrize("kind", ["async", "galera"])
def test_a_vm_target_without_node_access_offers_deploy_and_the_reads(kind):
    actions = _kinds("hetzner", VM, kind, options.ACTIONS)
    assert actions == {"deploy": None, "delete": None, **{name: NOT_YET for name in [
        *SET_ACTIONS, *NODE_COMMANDS, "rebuild", "upgrade", "benchmark", "backup", "restore", "set_collection",
        "update_os", *LATER]}}
    details = _kinds("hetzner", VM, kind, deployments.DETAILS_DEPLOYMENT, needs.DETAIL)
    assert details == {"status": None, "plan": None, "resources": None, "history": None, "logs": NOT_YET}
    refused = needs.refusal("stop", vendor="hetzner", capabilities=VM)
    assert refused.text == ("it is not available in this version yet: it needs node access to the nodes, which a "
                            "later version brings to this target")


@pytest.mark.parametrize("vendor", ["hetzner", "upcloud", "proxmox"])
def test_a_vm_target_with_node_access_runs_what_a_container_target_runs(vendor):
    with_access = VM | {CAP_NODE_ACCESS, CAP_OS}
    for kind in ("async", "galera"):
        # but the benchmark and the backup, whose client a VM target lacks yet
        assert _kinds(vendor, with_access, kind, options.ACTIONS) == {
            **_kinds("container", CONTAINERS, kind, options.ACTIONS), "benchmark": NOT_YET, "backup": NOT_YET,
            "restore": NOT_YET, "update_os": None}
        assert _kinds(vendor, with_access, kind, deployments.DETAILS_DEPLOYMENT, needs.DETAIL) == {
            "status": None, "plan": None, "resources": None, "history": None, "logs": None}


def test_a_container_target_runs_the_actions_of_an_async_set():
    actions = _kinds("container", CONTAINERS, "async", options.ACTIONS)
    assert actions == {"deploy": None, "delete": None, **{name: None for name in [
        *SET_ACTIONS, *NODE_COMMANDS, "rebuild", "upgrade", "benchmark", "backup", "restore", "set_collection"]},
                       **{name: NOT_YET for name in LATER}, "update_os": NOT_SUPPORTED}
    assert _kinds("container", CONTAINERS, "async", deployments.DETAILS_DEPLOYMENT, needs.DETAIL) == {
        "status": None, "plan": None, "resources": None, "history": None, "logs": None}


def test_a_container_target_runs_the_node_and_set_commands_of_a_galera_set():
    actions = _kinds("container", CONTAINERS, "galera", options.ACTIONS)
    assert actions == {**{name: None for name in options.ACTIONS}, "update_os": NOT_SUPPORTED}
    assert "an operating system of their own" in needs.refusal("update_os", vendor="container", kind="galera",
                                                               capabilities=CONTAINERS).text
    assert needs.refusal("recover", vendor="container", kind="async").reason == \
        "the engine does not do it for `async` sets yet"


@pytest.mark.parametrize("kind", ["async", "galera"])
def test_a_managed_target_supports_none_of_it(kind):
    actions = _kinds("mariadb_cloud", None, kind, options.ACTIONS)
    assert actions == {name: NOT_SUPPORTED for name in options.ACTIONS}
    details = _kinds("mariadb_cloud", None, kind, deployments.DETAILS_DEPLOYMENT, needs.DETAIL)
    assert details == {"status": NOT_SUPPORTED, "plan": NOT_SUPPORTED, "resources": NOT_SUPPORTED,
                       "history": None, "logs": NOT_SUPPORTED}


def test_a_scope_this_version_does_not_carry_out_yet():
    refused = needs.refusal("kill", vendor="container", kind="async", capabilities=CONTAINERS, scope="set")
    assert (refused.kind, refused.reason) == (
        NOT_YET, "this version carries it out for a node or a component, not for a set")
    assert needs.refusal("kill", vendor="container", kind="async", capabilities=CONTAINERS, scope="node") is None


@pytest.mark.parametrize("action", ["start", "stop", "restart"])
def test_start_stop_and_restart_are_carried_out_for_every_scope(action):
    for scope in ("deployment", "set", "node", "component"):
        assert needs.refusal(action, vendor="container", kind="async", capabilities=CONTAINERS, scope=scope) is None
    assert options.options()["actions"][action]["available_scopes"] == ["deployment", "set", "node", "component"]


def test_the_offered_actions_read_the_table():
    assert options.offered_actions("async", "container", CONTAINERS) == [
        "deploy", *SET_ACTIONS, *NODE_COMMANDS, "rebuild", "upgrade", "benchmark", "backup", "restore", "set_collection",
        "delete"]
    assert options.offered_actions("async", "container", CONTAINERS, file=False) == [
        *SET_ACTIONS, *NODE_COMMANDS, "rebuild", "benchmark", "backup", "restore", "set_collection", "delete"]
    assert options.offered_actions("galera", "hetzner", VM) == ["deploy", "delete"]
    assert options.offered_actions("async", "mariadb_cloud") == []
    answer = options.options()
    assert answer["kinds"]["async"]["actions"] == ["deploy", *SET_ACTIONS, *NODE_COMMANDS, "rebuild", "upgrade",
                                                   "benchmark", "backup", "restore", "set_collection", "update_os",
                                                   "delete"]
    assert answer["kinds"]["galera"]["actions"] == ["deploy", *SET_ACTIONS, "recover", *NODE_COMMANDS, "rebuild",
                                                    "upgrade", "benchmark", "backup", "restore", "set_collection",
                                                    "update_os", "delete"]
    assert answer["actions"]["kill"]["available_scopes"] == ["node", "component"]
    assert answer["actions"]["rebuild"]["class"] == "destroy"
    assert answer["actions"]["rebuild"]["available"] and answer["actions"]["switchover"]["available"]
    assert answer["actions"]["recover"]["available"] and answer["actions"]["set_collection"]["available"]
    assert answer["actions"]["upgrade"]["available_scopes"] == ["deployment", "set", "component"]


def test_a_kind_with_the_hook_is_offered_rebuild(monkeypatch):
    monkeypatch.setattr(async_set, "rebuild_member", lambda *args: None, raising=False)
    assert "rebuild" in options.offered_actions("async", "container", CONTAINERS)


# --- The node commands on scripted nodes ------------------------------------------------


def two_members() -> FakeNodes:
    return FakeNodes([fake_node("shop-local-db-1", group="db", index=1, set="main"),
                      fake_node("shop-local-db-2", group="db", index=2, set="main")])


def test_stopping_the_writer_of_a_set_with_other_members_is_refused():
    nodes = two_members()
    FakeServer().stub_on(nodes["shop-local-db-1"])
    FakeServer(read_only="1").stub_on(nodes["shop-local-db-2"])
    handles = engine_lib.Nodes(nodes.nodes, nodes.access)
    sets = {"main": {"kind": "async"}}
    with pytest.raises(DbaError, match="`shop-local-db-1` is, or may be, the writer of `main`: switch the writer over"):
        commands.check("stop", handles.node("shop-local-db-1"), None, sets, handles)
    with pytest.raises(DbaError, match="then restart it"):
        commands.check("restart", handles.node("shop-local-db-1"), "mariadb", sets, handles)
    commands.check("kill", handles.node("shop-local-db-1"), None, sets, handles)  # a failure, simulated
    commands.check("stop", handles.node("shop-local-db-2"), None, sets, handles)


def test_a_kinds_own_check_replaces_the_default(monkeypatch):
    nodes = two_members()
    seen = []
    monkeypatch.setattr(async_set, "check_node_command", lambda *args: seen.append(args[:2]) or "no", raising=False)
    handles = engine_lib.Nodes(nodes.nodes, nodes.access)
    with pytest.raises(DbaError, match="^no$"):
        commands.check("start", handles.node("shop-local-db-2"), None, {"main": {"kind": "async"}}, handles)
    assert seen == [("start", "main")]


def test_a_node_command_runs_the_server_first_up_and_last_down():
    node = fake_node("shop-local-db-1", set="main", components=["agent", "mariadb"])
    assert commands.components(node, "start") == ["mariadb", "agent"]
    assert commands.components(node, "stop") == ["agent", "mariadb"]
    assert commands.components(node, "kill", "agent") == ["agent"]
    with pytest.raises(DbaError, match="hosts no `nginx`. It hosts: `agent`, `mariadb`."):
        commands.components(node, "stop", "nginx")


def test_starting_a_server_waits_until_it_answers_and_takes_its_restart_mark_off():
    nodes = FakeNodes([fake_node("shop-local-db-1", set="main")])
    access = nodes["shop-local-db-1"]
    access.expect("service", component="mariadb", action="status", answer="stopped")
    access.expect("service", component="mariadb", action="start", answer="started")
    access.expect("get_file", path=server.RESTART_PENDING, answer="pending\n")   # it read its new files
    access.expect("put_file", path=server.RESTART_PENDING, data=b"")
    FakeServer().stub_on(access)
    stages = engine_lib.Stages(FakeTask())
    with engine_lib.Nodes(nodes.nodes, nodes.access) as handles:
        assert commands.run(stages, "start", handles.node("shop-local-db-1"), None, handles, {}) == ["mariadb"]
    assert [(s["name"], s["status"]) for s in stages.records] == [
        ("Start mariadb on shop-local-db-1", "succeeded"),
        ("Wait until the server of shop-local-db-1 answers", "skipped")]
    nodes.assert_done()


@pytest.mark.parametrize("action, state, calls", [
    ("stop", "stopped", []), ("start", "running", []), ("kill", "stopped", []), ("kill", "failed", []),
    ("stop", "running", ["stop"]), ("kill", "running", ["kill"]), ("restart", "stopped", ["restart"])])
def test_a_service_already_where_the_command_leaves_it_is_skipped(action, state, calls):
    nodes = FakeNodes([fake_node("shop-local-db-1", group="db", components=["nginx"])])
    access = nodes["shop-local-db-1"]
    if state != "running":
        access.not_at_boot.add("nginx")   # the command left it so; one that ended by itself: test_cluster_engine
    access.expect("service", component="nginx", action="status", answer=state)
    for call in calls:
        access.expect("service", component="nginx", action=call)
    stages = engine_lib.Stages(FakeTask())
    with engine_lib.Nodes(nodes.nodes, nodes.access) as handles:
        commands.run(stages, action, handles.node("shop-local-db-1"), None, handles, {})
    assert stages.records[0]["status"] == ("succeeded" if calls else "skipped")
    nodes.assert_done()


def test_a_component_not_set_up_is_refused():
    nodes = FakeNodes([fake_node("shop-local-db-1", set="main")])
    nodes["shop-local-db-1"].expect("service", component="mariadb", action="status", answer="missing")
    with engine_lib.Nodes(nodes.nodes, nodes.access) as handles, \
            pytest.raises(DbaError, match="`mariadb` is not set up on `shop-local-db-1`: deploy sets it up."):
        commands.run(engine_lib.Stages(FakeTask()), "stop", handles.node("shop-local-db-1"), None, handles, {})


# --- Sets and the deployment on scripted nodes -------------------------------------------


def test_a_set_stops_its_writer_last():
    nodes = two_members()
    FakeServer().stub_on(nodes["shop-local-db-1"])
    FakeServer(read_only="1").stub_on(nodes["shop-local-db-2"])
    for name in ("shop-local-db-2", "shop-local-db-1"):
        nodes[name].stub("service", component="mariadb", action="status", answer="running")
        nodes[name].expect("service", component="mariadb", action="stop")
    stages = engine_lib.Stages(FakeTask())
    with engine_lib.Nodes(nodes.nodes, nodes.access) as handles:
        assert commands.run_sets(stages, "stop", ["main"], {"main": {"kind": "async"}}, handles) == []
    assert [s["name"] for s in stages.records] == ["Stop mariadb on shop-local-db-2", "Stop mariadb on shop-local-db-1"]


def test_the_deployment_stops_its_other_components_first_and_starts_them_last(monkeypatch):
    nodes = FakeNodes([fake_node("shop-local-db-1", group="db", index=1, set="main", components=["mariadb", "agent"]),
                       fake_node("shop-local-proxy-1", group="proxy", index=1, components=["nginx"])])
    for access in (nodes["shop-local-db-1"], nodes["shop-local-proxy-1"]):
        access.stub("service", action="status", answer=lambda call: "stopped" if ran else "running")
        access.stub("service", action="stop", answer="stopped")
        access.stub("service", action="start", answer="started")
    ran = []
    nodes["shop-local-db-1"].stub("end_run", answer=False)
    FakeServer().stub_on(nodes["shop-local-db-1"])
    monkeypatch.setattr(async_set, "start_set", lambda stages, set_name, spec, nodes: stages.run(
        f"Start the set {set_name}", lambda: True) and "Started.")
    sets = {"main": {"kind": "async"}}
    with engine_lib.Nodes(nodes.nodes, nodes.access) as handles:
        stopping = engine_lib.Stages(FakeTask())
        commands.run_sets(stopping, "stop", ["main"], sets, handles, others=True)
        ran.append("stopped")
        starting = engine_lib.Stages(FakeTask())
        assert commands.run_sets(starting, "start", ["main"], sets, handles, others=True) == ["Started."]
    assert [s["name"] for s in stopping.records] == [
        "Stop agent on shop-local-db-1", "Stop nginx on shop-local-proxy-1", "Stop mariadb on shop-local-db-1"]
    assert [s["name"] for s in starting.records] == [
        "Start the set main", "Start agent on shop-local-db-1", "Start nginx on shop-local-proxy-1"]


def test_a_set_command_its_kind_does_not_carry_out_is_not_offered(monkeypatch):
    nodes = two_members()
    handles = engine_lib.Nodes(nodes.nodes, nodes.access)
    with pytest.raises(NotOffered, match="`stop` of a `raft` set is not available in this version yet"):
        commands.check_sets("stop", ["main"], {"main": {"kind": "raft"}}, handles)
    monkeypatch.delattr(async_set, "restart_set")
    with pytest.raises(NotOffered, match="`restart` of a `async` set is not available in this version yet"):
        commands.check_sets("restart", ["main"], {"main": {"kind": "async"}}, handles)
    monkeypatch.setattr(async_set, "check_set_command", lambda *args: "no", raising=False)
    with pytest.raises(DbaError, match="^no$"):
        commands.check_sets("stop", ["main"], {"main": {"kind": "async"}}, handles)


# --- Removing and rebuilding members ----------------------------------------------------


def test_the_only_member_is_never_removed():
    nodes = FakeNodes([fake_node("shop-local-db-1", group="db", index=1, set="main")])
    handles = engine_lib.Nodes(nodes.nodes, nodes.access)
    changes, blocked = commands.plan_removal({"main": {"kind": "async"}}, handles, ["shop-local-db-1"])
    assert changes == [] and blocked == [{"what": "member", "name": "shop-local-db-1/mariadb", "message": (
        "Removing `shop-local-db-1` would leave `main` without members, and so without a writer. Add a member and "
        "switch over first, or delete the deployment.")}]


def test_removing_a_member_needs_its_kinds_hook(monkeypatch):
    monkeypatch.delattr(async_set, "remove_member")
    nodes = two_members()
    FakeServer(read_only="1").stub_on(nodes["shop-local-db-2"])
    handles = engine_lib.Nodes(nodes.nodes, nodes.access)
    sets = {"main": {"kind": "async"}}
    changes, blocked = commands.plan_removal(sets, handles, ["shop-local-db-2"])
    assert changes == [] and blocked[0]["message"] == (
        "Removing a member of a `async` set is not available in this version yet: `shop-local-db-2` stays in `main`.")
    assert commands.plan_removal({"main": {"kind": "raft"}}, handles, ["shop-local-db-2"]) == ([], []), \
        "nothing runs on the members of a kind the engine does not run"

    left = []
    monkeypatch.setattr(async_set, "remove_member",
                        lambda stages, set_name, spec, node, nodes: left.append((set_name, node["name"])),
                        raising=False)
    changes, blocked = commands.plan_removal(sets, handles, ["shop-local-db-2"])
    assert blocked == [] and changes == [{"op": "leave", "what": "member", "name": "shop-local-db-2/mariadb",
                                          "billed": False, "set": "main",
                                          "reason": "Its node is removed: the member leaves the set first."}]
    commands.remove_members(engine_lib.Stages(FakeTask()), sets, handles, ["shop-local-db-2"])
    assert left == [("main", "shop-local-db-2")]

    FakeServer().stub_on(nodes["shop-local-db-1"])
    _, blocked = commands.plan_removal(sets, handles, ["shop-local-db-1"])
    assert blocked[0]["message"].startswith("`shop-local-db-1` is, or may be, the writer of `main`: switch")
    _, blocked = commands.plan_removal(sets, handles, ["shop-local-db-1", "shop-local-db-2"])
    assert all("would leave `main` without members" in b["message"] for b in blocked) and len(blocked) == 2


def test_a_writer_that_cannot_be_read_is_taken_for_one():
    nodes = two_members()
    access = nodes["shop-local-db-1"]
    access.stub("run", answer=Result(1, b"", b"ERROR 1045 (28000): denied\n"))
    access.stub("service", component="mariadb", action="status", answer="running")
    handles = engine_lib.Nodes(nodes.nodes, nodes.access)
    with pytest.raises(DbaError, match="is, or may be, the writer"):
        commands.check("stop", handles.node("shop-local-db-1"), None, {"main": {"kind": "async"}}, handles)
    access.stub("service", component="mariadb", action="status", answer="stopped")
    commands.check("stop", handles.node("shop-local-db-1"), None, {"main": {"kind": "async"}}, handles)


def test_rebuild_needs_its_kinds_hook_and_another_member(monkeypatch):
    nodes = two_members()
    handles = engine_lib.Nodes(nodes.nodes, nodes.access)
    sets = {"main": {"kind": "async"}}
    monkeypatch.delattr(async_set, "rebuild_member")
    with pytest.raises(NotOffered, match="Rebuilding a member of a `async` set is not available"):
        commands.rebuild_check(sets, handles.node("shop-local-db-2"), handles, None)
    rebuilt = []
    monkeypatch.setattr(async_set, "rebuild_member", lambda *args: rebuilt.append(args[3]["name"], ) or None,
                        raising=False)
    with pytest.raises(DbaError, match="`donor` names another member of `main`: `shop-local-db-1`"):
        commands.rebuild_check(sets, handles.node("shop-local-db-2"), handles, "shop-local-db-2")
    commands.rebuild(engine_lib.Stages(FakeTask()), sets, handles.node("shop-local-db-2"), handles, None)
    assert rebuilt == ["shop-local-db-2"]


# --- On a container target ------------------------------------------------------------------


def act(action, single, files, **kwargs) -> dict:
    snapshot = ended(deployments.run_action(action, single, "local", store=files, **kwargs))
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    return snapshot["result"]


def test_stop_start_restart_and_kill_a_single_node(engine, single, files):
    serve(engine)
    deploy(single, files)
    component = f"{SOLO}-mariadb"

    stopped = act("stop", single, files, node=SOLO)
    assert node_containers(engine)[component]["State"]["Status"] == "exited"
    assert stopped["nodes"][0]["components"][0]["state"] == "stopped"
    assert stopped["sets"]["main"]["members"][0]["state"] == "offline" and stopped["state"] == "down"
    assert stopped["summary"] == f"`{SOLO}` is stopped; `solo/local` is down."
    assert [(s["name"], s["status"]) for s in stopped["stages"]] == [(f"Stop mariadb on {SOLO}", "succeeded")]

    started = act("start", single, files, node=SOLO)
    assert started["state"] == "ok" and started["sets"]["main"]["writer"] == SOLO
    assert [s["name"] for s in started["stages"]] == [f"Start mariadb on {SOLO}",
                                                      f"Wait until the server of {SOLO} answers"]

    restarted = act("restart", single, files, component=f"{SOLO}/mariadb")
    assert restarted["state"] == "ok" and restarted["summary"] == f"`{SOLO}/mariadb` is restarted; `solo/local` is ok."

    killed = act("kill", single, files, node=SOLO)
    assert node_containers(engine)[component]["State"]["ExitCode"] == 137
    assert killed["nodes"][0]["components"][0]["state"] == "failed" and killed["state"] == "down"

    status = deployments.get_deployment(single, "local", store=files)
    offered = [*SET_ACTIONS, *NODE_COMMANDS, "rebuild"]
    assert status["state"] == "down"
    assert status["sets"]["main"]["actions"] == ["deploy", *offered, "upgrade", "benchmark", "backup", "restore", "set_collection",
                                                 "delete"]
    by_id = deployments.get_deployment(deployment_id=the_record(files)["deployment_id"], store=files)
    assert by_id["sets"]["main"]["actions"] == [*offered, "benchmark", "backup", "restore", "set_collection", "delete"], "deploy and upgrade need the file"

    assert deploy(single, files)["state"] == "ok", "deploy starts what was killed"
    history = deployments.get_deployment(single, "local", detail="history", store=files)["records"]
    assert [(r["action"], r["scope"]) for r in history] == [
        ("deploy", {}), ("kill", {"set": "main", "node": SOLO}),
        ("restart", {"set": "main", "node": SOLO, "component": f"{SOLO}/mariadb"}),
        ("start", {"set": "main", "node": SOLO}), ("stop", {"set": "main", "node": SOLO}), ("deploy", {})]
    assert all(r["status"] == "succeeded" for r in history)


def test_node_commands_are_refused_where_this_version_does_not_carry_them_out(engine, single, files, monkeypatch):
    serve(engine)
    deploy(single, files)
    monkeypatch.delattr(async_set, "rebuild_member")
    with pytest.raises(NotOffered, match="`rebuild` is not offered for `solo/local`: it is not available in this "
                                         "version yet: the engine does not do it for `async` sets yet. Offered: "
                                         "`deploy`, `switchover`, `failover`, `start`, `stop`, `restart`, `kill`"):
        deployments.run_action("rebuild", single, "local", node=SOLO, confirm=SOLO, store=files)
    with pytest.raises(DbaError, match="The deployment has no node `solo-local-db-7`"):
        deployments.run_action("stop", single, "local", node="solo-local-db-7", store=files)
    with pytest.raises(DbaError, match="hosts no `nginx`"):
        deployments.run_action("stop", single, "local", component=f"{SOLO}/nginx", store=files)
    with pytest.raises(DbaError, match="`node` and `component` name different nodes"):
        deployments.run_action("stop", single, "local", node="solo-local-db-2", component=f"{SOLO}/mariadb",
                               store=files)


def test_stop_start_and_restart_a_set_and_the_deployment(engine, single, files):
    serve(engine)
    deploy(single, files)
    component = f"{SOLO}-mariadb"

    stopped = act("stop", single, files)
    assert node_containers(engine)[component]["State"]["Status"] == "exited" and stopped["state"] == "down"
    assert stopped["summary"] == "`solo/local` is stopped; it is down."
    assert [s["name"] for s in stopped["stages"]] == [f"Stop mariadb on {SOLO}"]

    started = act("start", single, files, set_name="main")
    assert started["state"] == "ok" and started["summary"] == "`main` is started; `solo/local` is ok."
    assert [s["name"] for s in started["stages"]] == [f"Start mariadb on {SOLO}",
                                                      f"Wait until the server of {SOLO} answers"]

    restarted = act("restart", single, files)
    assert restarted["state"] == "ok" and [s["name"] for s in restarted["stages"]] == [
        f"Restart mariadb on {SOLO}", f"Wait until the server of {SOLO} answers"]

    by_id = ended(deployments.run_action("stop", deployment_id=the_record(files)["deployment_id"],
                                         set_name="main", store=files))
    assert by_id["status"] == task_manager.COMPLETED and by_id["result"]["state"] == "down"
    assert act("start", single, files)["state"] == "ok", "a set and a deployment already started are started"

    history = deployments.get_deployment(single, "local", detail="history", store=files)["records"]
    assert [(r["action"], r["scope"]) for r in history] == [   # the latest first
        ("start", {}), ("stop", {"set": "main"}), ("restart", {}), ("start", {"set": "main"}), ("stop", {}),
        ("deploy", {})]


def test_a_set_the_topology_lacks_is_refused_before_anything_runs(engine, single, files):
    serve(engine)
    deploy(single, files)
    with pytest.raises(DbaError, match="The topology has no database set `other`. It has: `main`."):
        deployments.run_action("stop", single, "local", set_name="other", store=files)
    with pytest.raises(DbaError, match="`solo/local` has no database set `other`. It has: `main`."):
        deployments.run_action("stop", deployment_id=the_record(files)["deployment_id"], set_name="other",
                               store=files)
    with pytest.raises(DbaError, match="`kill` applies to a node or a component, not to a set."):
        deployments.run_action("kill", single, "local", set_name="main", store=files)
    history = deployments.get_deployment(single, "local", detail="history", store=files)["records"]
    assert [r["action"] for r in history] == ["deploy"]


def test_the_policy_sees_the_set_of_a_set_command_and_none_of_the_deployments(engine, single, files):
    serve(engine)
    deploy(single, files)
    seen = []

    class Recording(Policy):
        def check(self, request):
            seen.append((request.action, request.action_class, request.labels.get("dba_set"), request.subject))
            return Decision(ALLOW)

    for kwargs in ({"set_name": "main"}, {}):
        snapshot = ended(deployments.run_action("restart", single, "local", store=files, policy=Recording(),
                                                **kwargs))
        assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert seen == [("restart", "operate", "main", "`restart` of `main` in `solo/local`"),
                    ("restart", "operate", None, "`restart` of `solo/local`")]


def test_an_agent_may_stop_and_kill_without_being_asked(engine, single, files):
    serve(engine)
    deploy(single, files)
    act("stop", single, files, node=SOLO, caller=AN_AGENT, ask=lambda message: pytest.fail(message))
    act("kill", single, files, node=SOLO, caller=AN_AGENT, ask=lambda message: pytest.fail(message))
    act("start", single, files, caller=AN_AGENT, ask=lambda message: pytest.fail(message))
    act("stop", single, files, set_name="main", caller=AN_AGENT, ask=lambda message: pytest.fail(message))


def test_an_agents_rebuild_needs_the_confirmation_and_is_asked(engine, single, files, monkeypatch):
    serve(engine)
    deploy(single, files)
    monkeypatch.setattr(async_set, "rebuild_member", lambda *args: None, raising=False)
    with pytest.raises(DbaError, match=f'To rebuild `{SOLO}`, pass `confirm`: "{SOLO}". Its data is wiped'):
        deployments.run_action("rebuild", single, "local", node=SOLO, caller=AN_AGENT, store=files)
    with pytest.raises(DbaError, match=f"`{SOLO}` is the only member of `main`: there is no member to seed it from"):
        deployments.run_action("rebuild", single, "local", node=SOLO, confirm=SOLO, caller=AN_AGENT,
                               ask=lambda message: pytest.fail("refused before asking"), store=files)

    _members(single, 2)
    deploy(single, files)
    asked = []
    with pytest.raises(PolicyRefusal, match="did not confirm it"):
        deployments.run_action("rebuild", single, "local", node=SOLO, confirm=SOLO, caller=AN_AGENT,
                               ask=lambda message: asked.append(message) and False, store=files)
    assert asked == [f"An agent asks for the `rebuild` of `{SOLO}` in `solo/local`, which wipes its data. Allow it?"]
    history = deployments.get_deployment(single, "local", detail="history", store=files)["records"]
    assert [r["action"] for r in history] == ["deploy", "deploy"], "nothing ran"


def test_the_logs_of_a_component(engine, single, files):
    serve(engine)
    deploy(single, files)
    engine.by_name(f"{SOLO}-mariadb")["logs"] = [(2, b"one\n"), (2, b"two\n"), (2, b"three\n")]
    logs = deployments.get_deployment(single, "local", detail="logs", component=f"{SOLO}/mariadb", lines=2,
                                      store=files)
    assert logs == {"deployment_id": the_record(files)["deployment_id"], "name": "solo/local",
                    "component": f"{SOLO}/mariadb", "lines": ["two", "three"]}


def _members(single, count) -> None:
    document = doc_lib.load(single)
    document["design"]["groups"]["db"]["count"] = count
    doc_lib.save(single, document)


def test_removing_a_member_by_name_goes_through_its_kind(engine, single, files, monkeypatch):
    monkeypatch.delattr(async_set, "remove_member")
    serve(engine)
    _members(single, 2)
    deploy(single, files)
    _members(single, 1)
    plan = deployments.get_deployment(single, "local", detail="plan", store=files)
    assert [b["message"] for b in plan["blocked"]] == [
        "Removing a member of a `async` set is not available in this version yet: `solo-local-db-2` stays in `main`."]
    with pytest.raises(DbaError, match="`solo/local` cannot be deployed: Removing a member"):
        deployments.run_action("deploy", single, "local", store=files)

    left = []
    monkeypatch.setattr(async_set, "remove_member", lambda stages, set_name, spec, node, nodes: stages.run(
        f"Take {node['name']} out of {set_name}", lambda: left.append(node["name"]) or True), raising=False)
    plan = deployments.get_deployment(single, "local", detail="plan", store=files)
    assert plan["blocked"] == [] and ("leave", "member", "solo-local-db-2/mariadb") in [
        (c["op"], c["what"], c["name"]) for c in plan["changes"]]
    result = deploy(single, files)
    assert left == ["solo-local-db-2"] and result["stages"][0]["name"] == "Take solo-local-db-2 out of main"
    assert "solo-local-db-2" not in node_containers(engine)


def test_the_policy_sees_the_nodes_set_and_group_also_by_id(engine, single, files):
    serve(engine)
    deploy(single, files)
    seen = []

    class Recording(Policy):
        def check(self, request):
            seen.append((request.action, request.action_class, request.labels.get("dba_set"),
                         request.labels.get("dba_group")))
            return Decision(ALLOW)

    deployment_id = the_record(files)["deployment_id"]
    snapshot = ended(deployments.run_action("stop", deployment_id=deployment_id, node=SOLO, store=files,
                                            policy=Recording()))
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert seen == [("stop", "operate", "main", "db")]
    with pytest.raises(DbaError, match="`set` and `node` name different sets"):
        deployments.run_action("stop", single, "local", set_name="other", node=SOLO, store=files)
    with pytest.raises(DbaError, match="`lines` must be a whole number from 1 to 10000"):
        deployments.get_deployment(single, "local", detail="logs", component=f"{SOLO}/mariadb", lines=10 ** 6,
                                   store=files)
