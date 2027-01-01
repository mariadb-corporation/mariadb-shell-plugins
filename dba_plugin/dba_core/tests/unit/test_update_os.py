# Copyright (c) 2027, MariaDB plc.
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

"""Tests for the update_os action (:mod:`dba_core.lib.cluster.update_os`): what
it takes in which order, the wait for a node's reboot, and the management
node's own, which its service ends after its next start."""

# cSpell:ignore MariaDB garbd

import json
import os
from datetime import datetime
from types import SimpleNamespace

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments, manager_service as service_lib, store as store_lib
from dba_plugin.dba_core.lib.access import node_lock
from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.access.fake import FakeNodes, fake_node
from dba_plugin.dba_core.lib.cluster import engine as engine_lib, update_os
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.policy import PERSON, Caller
from dba_plugin.dba_core.tests.fake_cloud import FakeTask, ssh_key
from dba_plugin.dba_core.tests.fixtures import task_ended

DB, ARB, MGMT = [f"shop-lab-db-{i}" for i in (1, 2)], "shop-lab-arb-1", "shop-lab-mgmt-1"


def due(*restart, reboot=False) -> dict:
    return {"result": "ok", "restart": list(restart), "reboot": reboot, "overdue": False}


@pytest.fixture
def lab(monkeypatch):
    """Two members, an arbitrator and a management node; ``found`` is what is
    due by name, ``down`` the nodes that do not answer, ``did`` what was
    done, in order. The set's hooks are stood in for."""
    nodes = FakeNodes([
        *[fake_node(name, group="db", index=i, set="main") for i, name in enumerate(DB, 1)],
        fake_node(ARB, group="arb", index=1, set="main", components=["garbd"]),
        fake_node(MGMT, group="mgmt", index=1, components=["monitoring", "workbench"])])
    lab = SimpleNamespace(nodes=nodes, found={}, down=set(), did=[], states={}, marked=set(), sets={"main": {"kind": "galera"}})
    for node in nodes.nodes:
        name, access = node["name"], nodes[node["name"]]

        def connect(name=name):
            if name in lab.down:
                raise NodeUnreachable("gone")

        def service(call, name=name):
            if call["action"] != "status":
                lab.did.append((call["action"], name, call["component"]))
                lab.states[name] = "stopped" if call["action"] == "stop" else "running"
            return lab.states.get(name, "running")
        access.connect = connect
        access.stub("service", answer=service)
        for command, answer in {  # the mark of a server taken down
                "test": lambda call, name=name: 0 if name in lab.marked else 1,
                "touch": lambda call, name=name: lab.marked.add(name) or 0,
                "rm": lambda call, name=name: lab.marked.discard(name) or 0}.items():
            access.stub("run", argv=lambda argv, command=command: argv[0] == command, answer=answer)
    monkeypatch.setattr(update_os.os_updates, "read", lambda access: lab.found.get(access.node["name"]))
    monkeypatch.setattr(update_os.os_updates, "installing", lambda access: False)

    def reboot(access, task):
        lab.did.append(("reboot", access.node["name"]))
        return True

    def upgrade_set(stages, name, spec, handles, members):
        for node in handles.members(name):
            if members.pending(node["name"]):
                access = handles.access(node)
                members.member(stages, access, lambda access=access: access.service("mariadb", "start"))

    def arbiter(stages, name, node, handles, take_out):
        lab.did.append(("arbiter", node["name"]))
        take_out()
    monkeypatch.setattr(update_os, "reboot", reboot)
    monkeypatch.setattr(update_os.server, "after_start", lambda access, component: None)
    monkeypatch.setattr(update_os.engine_lib, "component_state", lambda access, c: "running")
    monkeypatch.setattr(update_os.commands, "check_sets", lambda *args: None)
    monkeypatch.setattr(update_os.commands, "hook", lambda kind, name: {
        "upgrade_set": upgrade_set, "take_out_arbiter": arbiter}.get(name) if kind else None)

    def plan(whole=True, own=None):
        handles = engine_lib.Nodes(nodes.nodes, nodes.access)
        return update_os.plan(["main"], lab.sets, handles, whole=whole, own=own), handles
    lab.plan = plan
    lab.run = lambda **kwargs: (lambda found, handles: (
        update_os.run(engine_lib.Stages(FakeTask()), found, lab.sets, handles), found)[1])(*plan(**kwargs))
    return lab


def test_members_first_then_the_arbitrator_and_the_management_node_last(lab):
    lab.found = {MGMT: due(reboot=True), ARB: due("garbd"), DB[0]: due("mariadb", "agent", reboot=True),
                 DB[1]: due("mariadb", "agent")}
    assert lab.plan()[0].text() == (f"reboots `{DB[0]}`, `{MGMT}`, restarts `{ARB}/garbd`, `{DB[1]}/agent`, "
                                    f"`{DB[1]}/mariadb`")
    lab.run()
    assert lab.did == [
        ("stop", DB[0], "mariadb"), ("reboot", DB[0]), ("start", DB[0], "mariadb"),
        ("stop", DB[1], "mariadb"), ("start", DB[1], "mariadb"), ("restart", DB[1], "agent"),
        ("arbiter", ARB), ("restart", ARB, "garbd"), ("reboot", MGMT)]


def test_what_has_nothing_due_is_left_alone(lab):
    with pytest.raises(DbaError, match="No installed update needs a restart"):
        lab.plan()
    lab.found = {DB[1]: due("agent"), MGMT: due("prometheus")}
    found, _ = lab.plan(whole=False)
    assert not found.sets and [node["name"] for node in found.nodes] == [DB[1]], "a set is not the management node"
    lab.run()
    assert lab.did == [("restart", DB[1], "agent"), ("restart", MGMT, "prometheus")]


def test_a_member_an_earlier_run_left_stopped_is_started(lab):
    lab.states[DB[0]], lab.marked = "stopped", {DB[0]}
    found = lab.run()
    assert found.text() == "" and lab.did == [("start", DB[0], "mariadb")] and not lab.marked


def test_a_server_someone_stopped_stays_so_and_its_set_as_it_is(lab):
    lab.states[DB[0]] = "stopped"
    with pytest.raises(update_os.NothingDue):
        lab.plan()
    lab.found = {DB[0]: due(reboot=True), DB[1]: due("mariadb")}
    with pytest.raises(DbaError, match=f"`main` was left as it is, since the server of `{DB[0]}` is down"):
        lab.plan()
    lab.found = {DB[0]: due(reboot=True), DB[1]: due("mariadb"), MGMT: due(reboot=True)}
    found, handles = lab.plan()
    [note] = update_os.run(engine_lib.Stages(FakeTask()), found, lab.sets, handles)
    assert lab.did == [("reboot", MGMT)] and "start it and run `update_os` again" in note


def test_a_node_that_does_not_answer_is_told(lab):
    lab.down.add(ARB)
    with pytest.raises(DbaError, match=f"`{ARB}` does not answer"):
        lab.plan()
    lab.found = {MGMT: due(reboot=True)}
    found, handles = lab.plan()
    [note] = update_os.run(engine_lib.Stages(FakeTask()), found, lab.sets, handles)
    assert ARB in note and "left as it is" in note


def test_the_gateway_is_last_whatever_it_hosts(lab, monkeypatch):
    """The target may name another group than the monitoring one as its gateway."""
    lab.nodes.nodes.insert(0, fake_node("gw", group="gw", index=1, components=["nginx"]))
    lab.nodes.nodes[1]["labels"]["dba_gateway"] = "gw"
    found = update_os.Due({name: due(reboot=True) for name in ("gw", MGMT, ARB)}, [], set(), set())
    monkeypatch.setattr(update_os, "read", lambda nodes, wanted: found)
    planned, _ = lab.plan()
    assert [node["name"] for node in planned.nodes] == [ARB, MGMT, "gw"]


def test_the_node_it_runs_on_is_left_for_its_service(lab):
    lab.found = {MGMT: due(reboot=True)}
    found = lab.run(own=MGMT)
    assert found.own["name"] == MGMT and not lab.did
    lab.found = {MGMT: due("manager", "grafana")}
    assert lab.run(own=MGMT).own and not lab.did
    lab.found = {MGMT: due("grafana")}   # which does not end the service
    assert lab.run(own=MGMT).own is None and lab.did == [("restart", MGMT, "grafana")]


def test_the_own_node_with_the_arbitrator_leaves_only_while_its_set_can_do_without(lab):
    mgmt = next(node for node in lab.nodes.nodes if node["name"] == MGMT)
    mgmt["set"], mgmt["components"] = "main", ["workbench", "garbd"]
    lab.found = {MGMT: due(reboot=True)}
    assert lab.run(own=MGMT).own["name"] == MGMT
    assert lab.did == [("arbiter", MGMT)], "checked, and left for its service"


def test_a_node_installing_updates_is_rebooted_once_it_is_done(lab, monkeypatch):
    lab.found, at_work = {DB[0]: due(reboot=True)}, [True, True, False]
    monkeypatch.setattr(update_os.os_updates, "installing",
                        lambda access: lab.did.append("asked") or at_work.pop(0))
    lab.run()
    assert lab.did == ["asked"] * 3 + [("stop", DB[0], "mariadb"), ("reboot", DB[0]), ("start", DB[0], "mariadb")]


# --- A reboot ------------------------------------------------------------------------------


def _rebooting(monkeypatch, boots) -> tuple:
    """A node whose boot is the next of ``boots`` at every look; None: it does not answer."""
    nodes, boots = FakeNodes([fake_node("n")]), iter(boots)

    def look(call):
        found = next(boots)
        if found is None:
            raise NodeUnreachable("down")
        return found
    nodes["n"].stub("run", answer=look)
    nodes["n"].stub("run", argv=lambda argv: argv[0] == "systemd-run", answer=0)
    clock = [0.0]
    monkeypatch.setattr(update_os.time, "monotonic", lambda: clock[0])
    task = FakeTask()
    task.sleep = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    return nodes["n"], task


def test_a_reboot_is_over_when_the_node_says_so(monkeypatch):
    access, task = _rebooting(monkeypatch, ["a", "a", None, None, "b"])   # it still answers at first
    assert update_os.reboot(access, task) and access.closed
    access, task = _rebooting(monkeypatch, ["a"] + [None] * 1000)
    with pytest.raises(DbaError, match="did not come back within 10 minutes"):
        update_os.reboot(access, task)


def test_a_lock_is_released_after_its_node_rebooted(monkeypatch):
    """The first call finds the session gone, the next opens another."""
    lock, tries = node_lock.NodeLock(FakeNodes([fake_node("n")])["n"]), []

    def release(token):
        tries.append(token)
        if len(tries) == 1:
            raise NodeUnreachable("the session is lost")
    monkeypatch.setattr(lock, "_lock", lambda deployment_id: SimpleNamespace(release=release))
    lock.release_lock("d1", "t")
    assert tries == ["t", "t"]


# --- The management node's own ---------------------------------------------------------------


@pytest.fixture
def own(monkeypatch, tmp_path):
    """The service's side on a management node that runs the action itself."""
    node = fake_node(MGMT, group="mgmt", index=1, components=["workbench"], private_address="10.0.0.9")
    for name, text in {"PUBLIC_KEY": ssh_key("dba-manager"), "LEFT": None,
                       "NODES": json.dumps({"nodes": service_lib.listed([node])})}.items():
        path = tmp_path / name
        if text:
            path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(service_lib, name, str(path))
    topology = tmp_path / "shop.topology.json"
    topology.write_text(json.dumps({
        "format": 1, "name": "shop", "design": {"ssh_keys": {"anna": ssh_key("anna")}},
        "targets": {"lab": {"vendor": "proxmox"}}, "deployments": {"lab": {"deployment_id": "d1"}}}), encoding="utf-8")
    store = store_lib.FileStore(str(tmp_path / "records.json"))
    store.put_record("d1", {"deployment_id": "d1", "topology": "shop", "target": "lab", "vendor": "proxmox",
                            "topology_path": str(topology)})
    own = SimpleNamespace(store=store, found=due(reboot=True), left=[], context=service_lib.NodeContext())
    nodes = FakeNodes([node])
    nodes[MGMT].connect = lambda: None
    monkeypatch.setattr(service_lib.ListedProvider, "own_node", lambda self: MGMT)
    monkeypatch.setattr(service_lib.ListedProvider, "access", lambda self, node, **kwargs: nodes[MGMT])
    monkeypatch.setattr(service_lib.ListedProvider, "node_lock", lambda *args: None)   # the store's, then
    monkeypatch.setattr(deployments, "_status", lambda *args, **kwargs: {"state": "ok"})
    monkeypatch.setattr(update_os.os_updates, "read", lambda access: own.found)
    monkeypatch.setattr(update_os.os_updates, "installing", lambda access: False)
    monkeypatch.setattr(update_os.engine_lib, "component_state", lambda access, c: "running")
    monkeypatch.setattr(update_os, "leave", lambda access, entry: own.left.append(entry))

    def start():
        answer = deployments.run_action("update_os", str(topology), "lab", caller=Caller(PERSON), store=store,
                                        context=own.context, ask=lambda message: True)
        return task_ended(answer)
    own.start = start
    own.history = lambda: store.list_history("d1")[0]
    task_manager.clear()
    yield own
    task_manager.clear()


def test_the_operation_goes_on_after_its_own_nodes_reboot(own):
    state = own.start()
    assert state["status"] == "completed" and "itself restarts" in state["result"]["summary"]
    assert not [key for key in state["result"] if key.startswith("_")]
    assert own.left == [own.found] and own.history()["status"] == "running" and own.history()["finished"] is None
    assert own.store.get_lock("d1") and not store_lib.lock_released(own.store.get_lock("d1")), "nobody else starts"
    assert os.stat(service_lib.LEFT).st_mode & 0o777 == 0o600
    own.found = due()
    service_lib.finish_restart(own.store, own.context)
    assert own.history()["status"] == "succeeded" and own.history()["finished"]
    lock = own.store.get_lock("d1")
    assert lock is None or store_lib.lock_released(lock)
    assert not os.path.exists(service_lib.LEFT)
    service_lib.finish_restart(own.store, own.context)   # the next start has nothing to do


def test_what_is_wrong_after_it_is_in_the_history(own):
    own.start()
    service_lib.finish_restart(own.store, own.context)   # it still asks for a reboot
    assert own.history()["status"] == "failed" and "still needs" in own.history()["summary"]
    lock = own.store.get_lock("d1")
    assert lock is None or store_lib.lock_released(lock)


def test_a_restart_window_begins_once_a_week(own, monkeypatch, tmp_path):
    begun = service_lib.Window.begun
    sunday = datetime(2027, 1, 3, 3, 0, 20)
    assert begun("Sun 03:00", sunday) == "2027-01-03T03:00:00"
    assert begun("Sun 03:00", sunday.replace(hour=2, minute=59)) is None
    assert begun("Sun 03:00", sunday.replace(hour=4)) is None and begun("Mon 03:00", sunday) is None
    assert begun("Sat 23:30", sunday.replace(hour=0, minute=10)) == "2027-01-02T23:30:00", "past midnight"
    assert begun(None, sunday) is None

    monkeypatch.setattr(service_lib, "WINDOW", str(tmp_path / "window"))
    path = tmp_path / "shop.topology.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["targets"]["lab"]["restart_window"] = "Sun 03:00"
    path.write_text(json.dumps(document), encoding="utf-8")
    window = service_lib.Window(own.store, own.context)
    started, run_action = [], deployments.run_action
    monkeypatch.setattr(deployments, "run_action", lambda *args, **kwargs: started.append(
        run_action(*args, **kwargs)) or started[-1])
    window.turn(sunday.replace(hour=1))
    assert not own.store.list_history("d1")
    window.turn(sunday)
    task_ended(started[0], ("manager", "restart_window"))
    assert own.left == [own.found] and "restart_window" in str(own.history()["caller"])
    service_lib.finish_restart(own.store, own.context)
    service_lib.Window(own.store, own.context).turn(sunday.replace(minute=5))   # the service started again meanwhile
    assert len(own.store.list_history("d1")) == 1, "once, though the node still asks for a reboot"
    own.found = due()
    window.turn(sunday.replace(day=10))
    assert len(own.store.list_history("d1")) == 1 and "01-10" in (tmp_path / "window").read_text(encoding="utf-8")


def test_a_restart_that_cannot_be_asked_for_fails_at_once(own, monkeypatch):
    def leave(access, entry):
        raise DbaError("no systemd")
    monkeypatch.setattr(update_os, "leave", leave)
    state = own.start()
    assert state["status"] == "failed" and own.history()["status"] == "failed"
    lock = own.store.get_lock("d1")
    assert lock is None or store_lib.lock_released(lock)
    assert not os.path.exists(service_lib.LEFT)
