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

"""Tests for the management node that drives its own deployment: the deploy's
side (:mod:`dba_core.lib.cluster.management`), the service
(:mod:`dba_core.lib.manager_service`) and its client, over a real socket."""

# cSpell:ignore MariaDB

import json
import select
import shutil
import socket
import subprocess
import tempfile
import threading
from types import SimpleNamespace

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments, manager_client, manager_service as service_lib, store as store_lib
from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.access.fake import FakeAccess, fake_node
from dba_plugin.dba_core.lib.cluster import engine as engine_lib, management
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.policy import AGENT, PERSON, Caller
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests.fake_cloud import FakeTask, ssh_key
from dba_plugin.dba_core.tests.fixtures import task_ended

DB, MGMT = "shop-lab-db-1", "shop-lab-mgmt-1"
KEY = "ssh-ed25519 AAAAnode dba-manager"


# --- The deploy's side -------------------------------------------------------------------


class Vm(FakeAccess):
    """A VM as a set of files, the keys it lets in, and its service."""

    is_container = False

    def __init__(self, name, group, components, able=True):
        super().__init__(fake_node(name, group=group, index=1, set="main" if group == "db" else None,
                                   components=components, private_address="10.0.0.9"))
        self.able, self.files, self.let_in, self.state, self.command = able, {}, "", "missing", None
        self.gone = self.stale = False
        self.stub("run", answer=self._ran)
        self.stub("put_file", answer=lambda call: self.files.update({call["path"]: call}))
        self.stub("service", answer=self._serviced)
        self.stub("define_service", answer=self._defined)

    def connected(self):
        if self.gone:
            raise NodeUnreachable("gone")

    def _ran(self, call):
        self.connected()
        argv = call["argv"]
        assert call["as_root"]
        if argv == management._LOOK:
            listing = self.files.get(service_lib.NODES)
            unit = {"missing": "LoadState=not-found", "running": "ActiveState=active", "failed": "ActiveState=failed",
                    "stopped": "ActiveState=inactive"}[self.state]
            return "---\n".join(["able\n" if self.able else "", self.files.get("key", ""),
                                 listing["data"].decode() if listing else "", self.let_in, "stale\n" if self.stale else "", unit])
        if argv == management._MAKE_KEY:
            self.files["key"] = KEY + "\n"
            return self.files["key"]
        if argv[:2] == ["rm", "-rf"]:
            self.files.clear()
            return ""
        assert argv[2] == management._AUTHORIZE
        self.let_in = argv[-2]
        return ""

    def _serviced(self, call):
        self.connected()
        assert call["component"] == management.SERVICE
        if call["action"] != "status":
            self.state, self.stale = "running", False
        return self.state

    def _defined(self, call):
        changed, self.command = self.command != call["argv"], call["argv"]
        self.state = "stopped" if self.state == "missing" else self.state
        return changed

    def _remove_service(self, component):
        self.state = "missing"
        return True


class Lab:
    """A database node and a management node, and the file they come from."""

    def __init__(self, able=True):
        self.db = Vm(DB, "db", ["mariadb"])
        self.mgmt = Vm(MGMT, "mgmt", ["monitoring", "workbench"], able)
        self.document = {
            "name": "shop", "design": {
                "sets": {"main": {"kind": "async"}}, "groups": {"mgmt": {"components": ["monitoring", "workbench"]}},
                "components": {"workbench": {"users": ["alice", "bob"], "managers": ["alice"]}}},
            "targets": {"lab": {"vendor": "proxmox"}, "live": {"vendor": "hetzner"}},
            "deployments": {"lab": {"deployment_id": "d1"}, "live": {"deployment_id": "d2"}}}
        self.host_keys = {DB: "SHA256:a", MGMT: "SHA256:b"}

    @property
    def wanted(self):
        return management.Wanted(self.document, "lab", "d1", {
            "topology": "shop", "target": "lab", "vendor": "proxmox", "topology_path": "/home/anna/shop.topology.json",
            "jump_host": "root@pve", "endpoint": {"url": "https://pve"}}, self.host_keys)

    def run(self) -> tuple:
        """Plans and deploys; the plan's changes, the stages that did something and the ``not_applied``."""
        stages, vms = engine_lib.Stages(FakeTask()), {DB: self.db, MGMT: self.mgmt}
        with engine_lib.Nodes([vm.node for vm in vms.values()], lambda node: vms[node["name"]]) as handles:
            changes, _ = management.plan(self.document["design"], handles, self.wanted)
            skipped = management.deploy(stages, self.document["design"], handles, self.wanted)
            if not self.db.gone and not self.mgmt.gone:
                assert management.plan(self.document["design"], handles, self.wanted)[0] == []
        done = [s["name"] for s in stages.records if s["status"] != "skipped"]
        assert bool(changes) == bool(done), (changes, done)
        return [(c["op"], c["name"]) for c in changes], done, [e["message"] for e in skipped]


def test_a_deploy_sets_it_up_once():
    lab = Lab()
    changes, done, skipped = lab.run()
    assert changes == [("create", f"{MGMT}/manager")] and len(done) == 3 and not skipped
    assert lab.db.let_in == lab.mgmt.let_in == KEY and lab.mgmt.state == "running"
    assert lab.db.state == "missing" and not lab.db.files, "the other nodes get the key's public half only"
    files = {path: call for path, call in lab.mgmt.files.items() if path != "key"}
    assert {(call["mode"], call["owner"]) for call in files.values()} == {(0o600, "root:root")}
    document = json.loads(files[f"{service_lib.HOME}/shop.topology.json"]["data"])
    assert list(document["targets"]) == list(document["deployments"]) == ["lab"]
    assert doc_lib.design_revision(document, "lab") == doc_lib.design_revision(lab.document, "lab")
    [record] = json.loads(files[service_lib.RECORDS]["data"])["records"].values()
    assert record["topology_path"] == f"{service_lib.HOME}/shop.topology.json"
    assert not {"jump_host", "endpoint"} & set(record) and record["host_keys"] == lab.host_keys
    before = len(lab.db.calls)
    assert lab.run() == ([], [], [])
    assert len(lab.db.calls) == before + 3, "two plans and a deploy, a round trip each"


def test_it_follows_what_changed():
    lab = Lab()
    lab.run()
    lab.host_keys[DB] = "SHA256:c"   # made again
    lab.db.let_in = ""
    changes, done, _ = lab.run()
    assert changes == [("configure", f"{MGMT}/manager")] and lab.db.let_in == KEY and len(done) == 2
    lab.db.let_in = "ssh-ed25519 AAAAearlier dba-manager"
    assert lab.run()[0] == [("configure", f"{DB}/manager")] and lab.db.let_in == KEY
    lab.mgmt.state = "failed"
    assert lab.run()[0] == [("configure", f"{MGMT}/manager")] and lab.mgmt.state == "running"


@pytest.mark.parametrize("drop", ["managers", "component"])
def test_without_managers_or_workbench_nothing_is_left(drop):
    lab = Lab()
    lab.run()
    if drop == "managers":
        lab.document["design"]["components"]["workbench"]["managers"] = []
    else:
        lab.document["design"]["groups"]["mgmt"]["components"] = ["monitoring"]
    changes, done, _ = lab.run()
    assert changes == [("delete", f"{MGMT}/manager")] and len(done) == 2
    assert lab.db.let_in == lab.mgmt.let_in == "" and lab.mgmt.state == "missing" and not lab.mgmt.files


def test_a_node_with_an_older_shell_says_so():
    lab = Lab(able=False)
    changes, done, [message] = lab.run()
    assert not changes and not done and "too old" in message and lab.db.let_in == ""


def test_a_node_that_does_not_answer_is_passed_over():
    lab = Lab()
    lab.run()
    lab.mgmt.gone = True
    _, done, [message] = lab.run()
    assert not done and "does not answer" in message and lab.db.let_in == KEY, "its key stays"
    lab.mgmt.gone, lab.db.gone, lab.db.let_in = False, True, ""
    assert lab.run() == ([], [], [])
    lab.db.gone = False
    assert lab.run()[0] == [("configure", f"{DB}/manager")]


def test_a_key_of_the_designs_with_that_comment_stays(tmp_path):
    lab = Lab()
    lab.document["design"]["ssh_keys"] = {"anna": "ssh-ed25519 AAAAanna dba-manager"}
    del lab.document["design"]["components"]["workbench"]["managers"]
    lab.db.let_in = "ssh-ed25519 AAAAanna dba-manager"
    assert lab.run() == ([], [], [])
    # the script's own choice of lines
    [program] = [line for line in management._AUTHORIZE.splitlines() if line.startswith("awk")]
    file, new = tmp_path / "keys", tmp_path / "new"
    file.write_text("# mine\n\nssh-ed25519 AAAAanna dba-manager\nssh-ed25519 AAAAold dba-manager\nssh-rsa AAAAbob bob\n")
    subprocess.run(["sh", "-c", f'file=$5 new=$6\n{program}', "sh", "dba", "dba-manager", "", " AAAAanna ",
                    str(file), str(new)], check=True)
    assert new.read_text() == "# mine\n\nssh-ed25519 AAAAanna dba-manager\nssh-rsa AAAAbob bob\n"


def test_a_stopped_node_keeps_the_address_it_had():
    """The vendor tells no address of a node that does not run."""
    lab = Lab()
    lab.run()
    lab.db.gone, lab.db.node["private_address"] = True, None
    assert lab.run() == ([], [], [])
    lab.document["design"]["components"]["workbench"]["users"].append("carol")
    assert lab.run()[0] == [("configure", f"{MGMT}/manager")]
    listed = json.loads(lab.mgmt.files[service_lib.NODES]["data"])["nodes"]
    assert [n["private_address"] for n in listed] == ["10.0.0.9"] * 2


def test_the_project_file_may_be_gone_by_then(monkeypatch, tmp_path):
    """What the service gets is what was deployed, with the host keys the record holds."""
    lab, given = Lab(), []
    store = store_lib.FileStore(str(tmp_path / "deployments.json"))
    store.put_record("d1", {"design_revision": "r1", "made_host_keys": {DB: "ssh-ed25519 AAAAhost"}})
    provider = SimpleNamespace(deployment_id="d1", login=SimpleNamespace(host_keys=lab.host_keys), nodes=lambda: [],
                               access=None)
    monkeypatch.setattr(management, "deploy", lambda stages, design, nodes, wanted: given.append(wanted) or [])
    deployment = deployments._Deployment(lab.document, "lab", None, str(tmp_path / "gone.topology.json"))
    assert deployments._deploy_management(FakeTask(), store, deployment, provider) == []
    [wanted] = given
    assert wanted.document["deployments"] == {"lab": {
        "deployment_id": "d1", "vendor": "proxmox", "project": None, "design_revision": "r1",
        "host_keys": {DB: "ssh-ed25519 AAAAhost"}}}


# --- The service and its client ----------------------------------------------------------


class Node:
    """A running service with a deployment, and who is at the other end."""

    def __init__(self, folder):
        self.path, self.user, self.managers, self.broken = f"{folder}/m.sock", "alice", ["alice"], False
        records = f"{folder}/deployments.json"
        store_lib.FileStore(records).put_record("d1", {
            "topology": "shop", "target": "lab", "vendor": "proxmox", "topology_path": f"{folder}/shop.topology.json",
            "host_keys": {DB: "x"}})
        self.service = service_lib.Service(records, self._is_manager, lambda sock: self.user)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen()
        threading.Thread(target=self.service.serve, args=(self.listener,), daemon=True).start()

    def _is_manager(self, user):
        if self.broken:
            raise DbaError("the login does not answer")
        return user in self.managers


@pytest.fixture
def node(monkeypatch, tmp_path):
    folder = tempfile.mkdtemp(prefix="dbam", dir="/tmp")   # a socket's path is short
    node = Node(folder)
    monkeypatch.setattr(manager_client, "SOCKET", node.path)
    monkeypatch.setattr(manager_client, "available", lambda: True)
    node.mine = store_lib.FileStore(str(tmp_path / "mine" / "deployments.json"))
    task_manager.clear()
    yield node
    for task in task_manager.list_tasks():
        task.cancel()
    task_manager.clear()
    node.listener.close()
    shutil.rmtree(folder)


@pytest.fixture
def calls(monkeypatch, node):
    """What the service has the library do: the calls that name the project file."""
    made, real = [], {name: getattr(deployments, name) for name in ("get_deployment", "run_action")}

    def get(topology_path=None, target=None, deployment_id=None, **kwargs):
        if topology_path is None:
            return real["get_deployment"](topology_path, target, deployment_id, **kwargs)
        made.append(("get", topology_path, target, kwargs))
        return {"state": "ok", "sets": {"main": {"actions": ["switchover", "upgrade"]}}}

    def run(action, topology_path=None, target=None, deployment_id=None, **kwargs):
        if topology_path is None:
            return real["run_action"](action, topology_path, target, deployment_id, **kwargs)
        made.append(("run", topology_path, target, kwargs))
        if action == "rebuild" and not kwargs["ask"]("Wipe it?"):
            raise DbaError("not confirmed")
        task = task_manager.create("dba", f"{action}_deployment", f"Do {action}", kwargs["owner"], 16, {})
        task.start(made.work)
        return {"task_id": task.id, "status": task.status}

    class Made(list):
        work = staticmethod(lambda task: {"state": "ok", "sets": {}})
    made = Made()
    monkeypatch.setattr(deployments, "get_deployment", get)
    monkeypatch.setattr(deployments, "run_action", run)
    return made


def test_a_manager_reads_the_deployment(node, calls):
    [listed] = deployments.get_deployment(store=node.mine)["deployments"]
    assert listed["name"] == "shop/lab" and "host_keys" not in listed and "topology_path" not in listed
    status = deployments.get_deployment(deployment_id="d1", store=node.mine, caller=Caller(AGENT, "someone else"))
    assert status["sets"]["main"]["actions"] == ["switchover"], "an upgrade is not for this node"
    [(_, path, target, kwargs)] = calls
    assert path.endswith("shop.topology.json") and target == "lab"
    assert kwargs["caller"] == Caller(AGENT, "alice"), "who asks is what the socket says"


def test_nobody_else_does(node, calls):
    node.managers = ["bob"]
    assert deployments.get_deployment(store=node.mine) == {"deployments": []}
    for call in (lambda: deployments.get_deployment(deployment_id="d1", store=node.mine),
                 lambda: deployments.run_action("restart", deployment_id="d1", node=DB, store=node.mine)):
        with pytest.raises(DbaError, match="none of this deployment's managers"):
            call()
    node.managers, node.broken = ["alice"], True
    with pytest.raises(DbaError, match="the login does not answer"):
        deployments.get_deployment(deployment_id="d1", store=node.mine)
    assert not calls


def test_a_users_own_deployments_are_listed_without_the_service(node, calls):
    node.mine.put_record("d9", {"topology": "own", "target": "box"})
    node.broken = True
    answer = deployments.get_deployment(store=node.mine)
    assert [d["name"] for d in answer["deployments"]] == ["own/box"]
    assert answer["notes"] == ["the login does not answer"]


def test_only_whom_the_socket_lets_in_asks_the_service(monkeypatch, tmp_path):
    path = tmp_path / "m.sock"
    path.touch(mode=0o600)
    monkeypatch.setattr(manager_client, "SOCKET", str(path))
    monkeypatch.setattr(manager_client.os, "geteuid", lambda: 1000)
    assert manager_client.available()
    path.chmod(0)
    assert not manager_client.available()


def test_a_file_of_the_services_own_is_not_offered():
    workbench = {"component": "workbench", "url": "https://w/"}
    status = {"endpoints": [{"component": "mariadb", "purpose": "ca_certificate", "path": "/x/ca.pem"}, workbench]}
    assert service_lib._offered(status)["endpoints"] == [workbench]


def test_one_user_cannot_keep_the_others_out(node, calls, monkeypatch):
    monkeypatch.setattr(service_lib, "_MOST_OF_A_USER", 2)
    node.user = "bob"
    held = []
    try:
        for _ in range(3):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            held.append(sock)
            sock.settimeout(10)
            sock.connect(node.path)
        # which of them came last is up to the threads: one is ended
        ready, _, _ = select.select(held, [], [], 10)
        assert len(ready) == 1 and ready[0].recv(1) == b""
        node.user = "alice"
        assert deployments.get_deployment(deployment_id="d1", store=node.mine)["state"] == "ok"
    finally:
        for sock in held:
            sock.close()


def test_one_task_too_many_starts_nothing(node, calls, monkeypatch):
    from dba_plugin.dba_core.lib import operations

    monkeypatch.setattr(operations, "MAX_RUNNING_TASKS", 0)
    with pytest.raises(DbaError, match="tasks are running"):
        deployments.run_action("restart", deployment_id="d1", node=DB, store=node.mine)
    assert not calls


@pytest.mark.parametrize("action", ["deploy", "delete", "upgrade"])
def test_what_takes_the_vendors_key_is_refused(node, calls, action):
    with pytest.raises(DbaError, match="where the project file is kept"):
        deployments.run_action(action, deployment_id="d1", store=node.mine)
    assert not calls


def test_only_what_a_user_may_say_is_taken(node, calls):
    for request in ({"call": "get_deployment", "args": {"deployment_id": "d1", "topology_path": "/etc/x"}},
                    {"call": "get_deployment", "args": {"deployment_id": "d1", "detail": "plan"}},
                    {"call": "get_deployment", "args": {"deployment_id": "d2"}},
                    {"call": "run_action", "args": {"action": "stop", "deployment_id": "d1", "caller": {}}},
                    {"call": ["list"], "args": {}}, {"call": "edit_topology", "args": {}}, {}):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(node.path)
            line = manager_client.Line(sock)
            line.send(request)
            assert "error" in line.receive(), request
            line.close()
    assert not calls
    assert deployments.get_deployment(deployment_id="d1", store=node.mine)["state"] == "ok", "it still answers"


def test_an_action_is_followed_as_a_task_here(node, calls):
    def work(task):
        task.message("Working.")
        task.stage_started("One")
        task.stage_finished("One", 1.5)
        task.stage_started("Two")
        task.stage_finished("Two", 0, "skipped")
        return {"state": "ok", "summary": "done", "sets": {"main": {"actions": ["delete", "restart"]}}}
    calls.work = work
    started = deployments.run_action("restart", deployment_id="d1", node=DB, options={"break_lock": True}, store=node.mine,
                                     caller=Caller(PERSON), owner="me")
    task = task_manager.get(started["task_id"], "me")
    state = task_ended(started, owner="me")
    assert task.title == "Do restart" and state["status"] == "completed"
    assert [(s["name"], s["status"]) for s in state["stages"]] == [("One", "completed"), ("Two", "skipped")]
    assert [m["text"] for m in state["messages"]] == ["Working."]
    assert state["result"]["summary"] == "done" and state["result"]["sets"]["main"]["actions"] == ["restart"]
    [(_, _, _, kwargs)] = calls
    assert kwargs["node"] == DB and kwargs["options"] == {"break_lock": True} and kwargs["owner"] == ("manager", "alice")


def test_a_failure_is_told_once(node, calls):
    def work(task):
        raise DbaError("the node is gone")
    calls.work = work
    state = task_ended(deployments.run_action("restart", deployment_id="d1", node=DB, store=node.mine))
    assert state["status"] == "failed" and state["error"] == "the node is gone"
    assert [m["text"] for m in state["messages"]] == ["the node is gone"]


def test_a_cancel_reaches_the_service(node, calls):
    ended = threading.Event()

    def work(task):
        try:
            task.sleep(30)
        finally:
            ended.set()
    calls.work = work
    started = deployments.run_action("restart", deployment_id="d1", node=DB, store=node.mine)
    task_manager.get(started["task_id"]).cancel()
    assert ended.wait(10) and task_ended(started)["status"] == "cancelled"


def test_a_question_reaches_the_user(node, calls):
    asked = []

    def ask(message):
        asked.append(message)
        return len(asked) > 1
    with pytest.raises(DbaError, match="not confirmed"):
        deployments.run_action("rebuild", deployment_id="d1", node=DB, confirm=DB, store=node.mine, ask=ask)
    started = deployments.run_action("rebuild", deployment_id="d1", node=DB, confirm=DB, store=node.mine, ask=ask)
    assert task_ended(started)["status"] == "completed" and asked == ["Wipe it?"] * 2
    with pytest.raises(DbaError, match="not confirmed"):   # nobody to ask
        deployments.run_action("rebuild", deployment_id="d1", node=DB, confirm=DB, store=node.mine)


def test_a_client_that_goes_away_leaves_the_action_running(node, calls):
    go_on, done = threading.Event(), threading.Event()

    def work(task):
        go_on.wait(10)
        task.check_cancelled()
        done.set()
        return {}
    calls.work = work
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(node.path)
        line = manager_client.Line(sock)
        line.send({"call": "run_action", "args": {"action": "restart", "deployment_id": "d1", "node": DB}})
        assert "started" in line.receive()
        line.close()
    go_on.set()
    assert done.wait(10)


def test_the_nodes_are_those_the_deploy_listed(monkeypatch, tmp_path):
    """This node's key, straight to the private addresses, and no vendor."""
    key = ssh_key("dba-manager")
    for name, text in {"PUBLIC_KEY": key, "NODES": json.dumps({"nodes": service_lib.listed([
            {**fake_node(DB, group="db", index=1, set="main", private_address="10.0.0.1"),
             "public_address": "192.0.2.1", "labels": {"gateway": MGMT}}])})}.items():
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(service_lib, name, str(path))
    deployment = deployments._Deployment({
        "name": "shop", "design": {"ssh_keys": {"anna": ssh_key("anna")}},
        "targets": {"lab": {"vendor": "proxmox", "jump_host": "root@pve"}}}, "lab",
        {"deployment_id": "d1", "vendor": "proxmox", "host_keys": {DB: "SHA256:a"}})
    vendor = deployments._open_vendor(deployment, service_lib.NodeContext())
    provider = deployments._provider(vendor, "d1", deployment, store_lib.FileStore(str(tmp_path / "r.json")))
    [found] = provider.nodes()
    assert found["public_address"] == "192.0.2.1" and found["state"] == "ready" and found["labels"] == {}
    access = provider.access(found)
    assert access.node["public_address"] is None and access.node["private_address"] == "10.0.0.1"
    assert provider.login.public_keys == (key,) and provider.login.jump is None


def test_the_service_runs_the_shell_installed_last_by_the_upgrade_or_the_next_deploy():
    lab = Lab()
    lab.run()

    def again() -> int:
        return sum(method == "service" and call["action"] == "restart" for method, call in lab.mgmt.calls)

    before = again()
    with engine_lib.Nodes([lab.mgmt.node], lambda node: lab.mgmt) as handles:
        management.restart(engine_lib.Stages(FakeTask()), handles, lab.mgmt.node)
        assert again() == before, "the shell did not change"
        lab.mgmt.stale = True
        management.restart(engine_lib.Stages(FakeTask()), handles, lab.mgmt.node)
    assert again() == before + 1
    lab.mgmt.stale = True
    lab.run()
    assert again() == before + 2 and not lab.mgmt.stale
