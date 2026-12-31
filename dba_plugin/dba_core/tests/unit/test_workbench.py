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


"""Tests for the Workbench on the management node
(:mod:`dba_core.lib.cluster.workbench`), on simulated VMs."""

# cSpell:ignore MariaDB nginx

import json

import pytest

from dba_plugin.dba_core.lib.access.base import NodeUnreachable, Result
from dba_plugin.dba_core.lib.access.fake import FakeAccess, fake_node
from dba_plugin.dba_core.lib.cluster import commands, engine as engine_lib, workbench
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import document as doc_lib, validation
from dba_plugin.dba_core.tests.fake_cloud import FakeTask, ssh_key

MGMT = "shop-lab-mgmt-1"


class Vm(FakeAccess):
    """A management node whose Workbench is a set of files and what was run."""

    is_container = False

    def __init__(self, installed=True):
        super().__init__(fake_node(MGMT, group="mgmt", index=1, components=["monitoring", "workbench"],
                                   private_address="10.0.0.9"))
        self.installed, self.kept, self.active, self.ran, self.fails = installed, {}, False, [], None
        self.looks, self.mixed = 0, None
        self.stub("put_file", answer=lambda call: self.kept.update({call["path"]: call["data"]}))
        self.stub("run", answer=self._ran)

    def _ran(self, call):
        argv, script = call["argv"], call["argv"][-1]
        assert call["as_root"]
        if argv == workbench._LOOK:
            self.looks += 1
            shown = f"LoadState=loaded\nActiveState={'active' if self.active else 'inactive'}\n"
            kept = self.kept.get(workbench.RECORD)
            return "---\n".join(["installed\n" if self.installed else "", f"kept\n{kept.decode()}" if kept else "",
                                 self.mixed or "\n".join([shown] * len(workbench.UNITS))])
        self.ran.append((argv, call["env"]))
        if self.fails:
            return Result(1, b"", self.fails, 0)
        if argv[0] == "sh":
            self.active = "systemctl start" in script
        return ""

    @property
    def record(self) -> dict:
        return json.loads(self.kept[workbench.RECORD])


@pytest.fixture
def design():
    return {"groups": {"mgmt": {"components": ["monitoring", "workbench"]}},
            "components": {"workbench": {"users": ["alice"], "host": "wb.example.lan"}}}


def run(vm, design) -> tuple:
    """Plans and deploys; the plan's changes, the stages that did something and the ``not_applied``."""
    stages = engine_lib.Stages(FakeTask())
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        changes, _ = workbench.plan(design, handles, [])
        skipped = workbench.deploy(stages, design, handles)
        assert workbench.plan(design, handles, [])[0] == []
    done = [s["name"] for s in stages.records if s["status"] != "skipped"]
    assert bool(changes) == bool(done), "the plan says what the deploy does"
    return [c["op"] for c in changes], done, [e["message"] for e in skipped]


def test_a_deploy_configures_it_once(design):
    vm = Vm()
    assert workbench.state(vm) == "missing"
    assert run(vm, design) == (["create"], [f"Configure the Workbench on {MGMT}"], [])
    assert vm.ran[1] == ([workbench._CONFIGURE, "wb.example.lan", "alice"], {"CERTIFICATE": "own"})
    assert vm.record == {"host": "wb.example.lan", "users": ["alice"]} and workbench.state(vm) == "running"
    vm.looks = 0
    assert run(vm, design) == ([], [], []) and vm.looks == 3, "a plan or deploy with nothing to do reads a node once"


def test_a_record_cut_short_is_configured_again(design):
    vm = Vm()
    run(vm, design)
    vm.kept[workbench.RECORD] = b'{"host": "wb.ex'
    assert workbench.state(vm) == "missing" and run(vm, design)[0] == ["configure"]


def test_the_name_is_the_nodes_where_the_target_names_none(design):
    del design["components"]["workbench"]["host"]
    vm = Vm()
    run(vm, design)
    assert vm.record["host"] == f"{MGMT}.internal"


def test_new_users_are_added_and_one_gone_from_the_file_is_told(design):
    vm = Vm()
    run(vm, design)
    vm.ran.clear()
    design["components"]["workbench"]["users"] = ["bob"]
    changes, _, told = run(vm, design)
    assert changes == ["configure"] and [argv for argv, _ in vm.ran] == [
        [workbench._ADD_USERS, "wb.example.lan", "bob"]]
    assert "`alice`, who can still sign in" in told[0]
    assert "`alice`" in run(vm, design)[2][0], "it is told until the user is named again"


def test_another_host_name_configures_it_again(design):
    vm = Vm()
    run(vm, design)
    vm.ran.clear()
    design["components"]["workbench"]["host"] = "other.example.lan"
    assert run(vm, design)[0] == ["configure"]
    assert [workbench._CONFIGURE, "other.example.lan", "alice"] in [argv for argv, _ in vm.ran]


def test_one_the_design_drops_is_stopped_and_comes_back(design):
    vm = Vm()
    run(vm, design)
    design["groups"]["mgmt"]["components"] = ["monitoring"]
    assert run(vm, design)[0] == ["delete"] and not vm.active and vm.record == {"users": ["alice"]}
    assert workbench.state(vm) == "missing"
    assert run(vm, design) == ([], [], [])
    design["groups"]["mgmt"]["components"] = ["monitoring", "workbench"]
    assert run(vm, design)[0] == ["configure"] and vm.active


def test_a_failed_configuration_is_not_taken_for_done(design):
    vm = Vm()
    vm.fails = b"nginx: no such certificate\n"
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        with pytest.raises(DbaError, match="no such certificate"):
            workbench.deploy(engine_lib.Stages(FakeTask()), design, handles)
    vm.fails = None
    assert run(vm, design)[0] == ["create"]


def test_one_whose_first_configuration_failed_is_stopped_when_the_design_drops_it(design):
    vm = Vm()
    vm.stub("run", argv=[workbench._CONFIGURE, "wb.example.lan", "alice"], answer=Result(1, b"", b"no\n", 0))
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        with pytest.raises(DbaError):
            workbench.deploy(engine_lib.Stages(FakeTask()), design, handles)
    assert vm.record == {"host": "wb.example.lan", "users": ["alice"], "unfinished": "create"}
    vm.mixed = "\n".join(f"LoadState={s}\nActiveState=inactive\n" for s in ("loaded", "not-found"))
    design["groups"]["mgmt"]["components"] = ["monitoring"]
    assert run(vm, design)[0] == ["delete"] and vm.record == {"users": ["alice"]}
    assert vm.ran[-1][0][-1] == workbench._STOP_ANY and "set -e" not in workbench._STOP_ANY


def test_a_node_made_from_another_template_is_left_out(design):
    vm = Vm(installed=False)
    changes, done, told = run(vm, design)
    assert changes == done == [] and "was not made from the Workbench's template" in told[0]


def test_the_actions_work_on_all_its_units_and_only_where_needed(design):
    vm = Vm()
    run(vm, design)

    def act(action):
        vm.ran.clear()
        return commands._service_step(vm, action, "workbench")(), len(vm.ran)

    assert act("start") == (False, 0)
    assert act("stop") == (True, 1) and workbench.state(vm) == "stopped" and act("kill") == (False, 0)
    assert act("start") == (True, 1) and act("restart") == (True, 1)
    with pytest.raises(DbaError, match="deploy sets it up"):
        workbench.act(Vm(), "workbench", "start")


def test_one_partly_stopped_is_stopped(design):
    vm = Vm()
    run(vm, design)
    vm.ran.clear()
    vm.mixed = "\n".join(f"LoadState=loaded\nActiveState={s}\n" for s in ("active", "active", "active", "inactive"))
    assert workbench.state(vm) == "stopped" and workbench.act(vm, "workbench", "stop")
    assert [argv[-1] for argv, _ in vm.ran] == [workbench._STOP] and "reset-failed" in workbench._STOP


def test_a_failed_change_of_the_host_name_is_completed_also_for_the_name_before(design):
    vm = Vm()
    run(vm, design)
    design["components"]["workbench"]["host"] = "other.example.lan"
    vm.stub("run", argv=[workbench._CONFIGURE, "other.example.lan", "alice"], answer=Result(1, b"", b"no\n", 0))
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        with pytest.raises(DbaError):
            workbench.deploy(engine_lib.Stages(FakeTask()), design, handles)
    design["components"]["workbench"]["host"] = "wb.example.lan"
    assert run(vm, design)[0] == ["configure"] and vm.record == {"host": "wb.example.lan", "users": ["alice"]}


def test_one_stopped_has_nginx_run_before_it_is_configured_again(design):
    vm = Vm()
    run(vm, design)
    workbench.act(vm, "workbench", "stop")
    vm.ran.clear()
    design["components"]["workbench"]["host"] = "other.example.lan"
    run(vm, design)
    assert vm.ran[1][0][-1] == workbench._PREPARE and "start nginx" in workbench._PREPARE


def test_users_are_added_to_one_stopped_once_keycloak_is_ready(design):
    vm = Vm()
    run(vm, design)
    workbench.act(vm, "workbench", "stop")
    vm.ran.clear()
    design["components"]["workbench"]["users"] = ["alice", "bob"]
    run(vm, design)
    assert [argv[0] for argv, _ in vm.ran] == ["sh", workbench._AWAIT_KEYCLOAK, workbench._ADD_USERS]


def test_a_vendor_without_the_template_is_promised_nothing(design):
    vm = Vm(installed=False)
    design["components"]["workbench"]["offered"] = False
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        for planned in ([], [{"name": MGMT, "group": "mgmt"}]):
            changes, [told] = workbench.plan(design, handles, planned)
            assert changes == [] and "only a `proxmox` target" in told["message"]
    container = FakeAccess(vm.node)
    container.is_container = True
    with pytest.raises(DbaError, match="not set up"):
        workbench.logs(container, "workbench", 5)


def test_the_endpoint_says_what_a_user_needs_and_no_password(design):
    vm = Vm()
    assert workbench.endpoint(vm, vm.node, "10.0.0.9") is None
    run(vm, design)
    found = workbench.endpoint(vm, vm.node, "10.0.0.9")
    assert found["url"] == "https://wb.example.lan/" and found["address"] == "10.0.0.9"
    assert found["names"] == ["wb.example.lan", "webview.wb.example.lan"]
    assert not any(call.get("path") == workbench.INITIAL_PASSWORDS for _, call in vm.calls)
    down = FakeAccess(vm.node).stub("run", raises=NodeUnreachable("down"))
    down.is_container = False
    assert workbench.endpoint(down, vm.node, "10.0.0.9") is None


def test_what_a_topology_with_the_workbench_needs():
    document = doc_lib.new_document("shop", "11.8", nodes=3)
    document["design"]["ssh_keys"] = {"anna": ssh_key()}
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring", "workbench"], "count": 1}
    lab = {"vendor": "proxmox", "groups": {"db": {"size": "1c-1g"}, "mgmt": {"size": "1c-2g", "disk_gb": 8}}}
    document["targets"]["lab"] = lab

    def found() -> set:
        return {(f["code"], f["severity"], *f["targets"]) for f in validation.validate(document)}

    assert found() == {("not_available", "warning", "local"), ("component_needs", "error", "lab"),
                       ("workbench_size", "warning", "lab")}
    document["design"]["components"] = {"workbench": {"users": ["alice"]}}
    lab["groups"]["mgmt"] = {"size": "2c-4g", "disk_gb": 16}
    lab["workbench_host"] = "wb.example.lan"
    assert found() == {("not_available", "warning", "local")}
    for host in ("wb", "WB.example.lan", "10.0.0.9", "a b.lan", "-a.lan"):
        lab["workbench_host"] = host
        assert ("target_setting", "error", "lab") in found(), host
    del lab["workbench_host"]
    for user in ("root", "dba", "workbench"):
        document["design"]["components"]["workbench"]["users"] = ["alice", user]
        assert ("component_needs", "error", "lab") in found(), user
    document["design"]["components"]["workbench"]["users"] = ["al"]
    assert any(f["code"] == "format" and f["severity"] == "error" for f in validation.validate(document))
    document["design"]["components"]["workbench"]["users"] = ["al ice; rm"]
    assert any(f["code"] == "format" and f["severity"] == "error" for f in validation.validate(document))
