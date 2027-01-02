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
from dba_plugin.dba_core.lib.cluster import commands, engine as engine_lib, monitoring, workbench
from dba_plugin.dba_core.lib import vm_install
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout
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
            version = f"{self.installed}\n" if isinstance(self.installed, str) else ""
            return "---\n".join([f"installed\n{version}" if self.installed else "", f"kept\n{kept.decode()}" if kept else "",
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


@pytest.fixture(autouse=True)
def newest(monkeypatch):
    """The newest version there is a package of, by platform; none."""
    there = {}
    monkeypatch.setattr(workbench.server_packages, "available_version",
                        lambda product, platform, newest=False: there.get(platform) if newest else None)
    monkeypatch.setattr(workbench.vm_install, "node_platform", lambda access: "linux-x64")
    return there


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


def set_users(disabled, managers, *users) -> list:
    return [workbench._SET_USERS, "--disable", " ".join(disabled), "--managers", " ".join(managers), *users]


def record(*users, managers=()) -> dict:
    return {"host": "wb.example.lan", "users": list(users), "managers": list(managers)}


def test_a_deploy_configures_it_once(design):
    vm = Vm()
    assert workbench.state(vm) == "missing"
    assert run(vm, design) == (["create"], [f"Configure the Workbench on {MGMT}"], [])
    assert vm.ran[1] == ([workbench._CONFIGURE, "wb.example.lan"], {"CERTIFICATE": "own"})
    assert vm.ran[2][0] == set_users([], [], "alice")
    assert vm.record == record("alice") and workbench.state(vm) == "running"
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


def test_new_users_are_added_and_one_gone_from_the_file_is_kept_out(design):
    vm = Vm()
    run(vm, design)
    vm.ran.clear()
    design["components"]["workbench"]["users"] = ["bob"]
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        [change] = workbench.plan(design, handles, [])[0]
    assert "`bob` may sign in now. `alice` may not sign in any more" in change["reason"]
    assert run(vm, design)[0] == ["configure"] and [argv for argv, _ in vm.ran] == [
        set_users(["alice"], [], "bob")]
    assert vm.record == record("bob") and run(vm, design) == ([], [], [])
    vm.ran.clear()
    design["components"]["workbench"]["users"] = ["bob", "alice"]
    assert run(vm, design)[0] == ["configure"] and vm.ran[-1][0] == set_users([], [], "bob", "alice")
    assert vm.record == record("bob", "alice")


def test_space_around_a_name_is_not_part_of_it(design):
    vm = Vm()
    design["components"]["workbench"].update(users=["alice ", " bob"], managers=["alice"])
    run(vm, design)
    assert vm.ran[2][0] == set_users([], ["alice"], "alice", "bob")
    assert vm.record == record("alice", "bob", managers=["alice"])


def test_the_managers_are_those_the_file_names(design):
    vm, settings = Vm(), design["components"]["workbench"]
    settings.update(users=["alice", "bob"], managers=["alice"])
    run(vm, design)
    assert vm.ran[2][0] == set_users([], ["alice"], "alice", "bob") and vm.record["managers"] == ["alice"]
    vm.ran.clear()
    del settings["managers"]
    assert run(vm, design)[0] == ["configure"] and [argv for argv, _ in vm.ran] == [set_users([], [], "alice", "bob")]


def test_users_a_failed_deploy_did_not_keep_out_are_by_the_next(design):
    vm = Vm()
    run(vm, design)
    design["components"]["workbench"].update(users=["bob"], host="other.example.lan")
    wanted = set_users(["alice"], [], "bob")
    vm.stub("run", argv=wanted, answer=Result(1, b"", b"no\n", 0))
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        with pytest.raises(DbaError):
            workbench.deploy(engine_lib.Stages(FakeTask()), design, handles)
    assert vm.record["unfinished"] and "alice" in vm.record["users"]
    vm.stub("run", argv=wanted, answer="")
    run(vm, design)
    assert vm.record["users"] == ["bob"]
    assert [call.get("argv") for _, call in vm.calls].count(wanted) == 2


def test_a_user_a_failed_change_may_have_let_in_is_kept_out_once_the_file_drops_them(design):
    vm = Vm()
    run(vm, design)
    design["components"]["workbench"]["users"] = ["alice", "bob"]
    vm.stub("run", argv=set_users([], [], "alice", "bob"), answer=Result(1, b"", b"no\n", 0))
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        with pytest.raises(DbaError):
            workbench.deploy(engine_lib.Stages(FakeTask()), design, handles)
    design["components"]["workbench"]["users"] = ["alice"]
    vm.ran.clear()
    assert run(vm, design)[0] == ["configure"]
    assert set_users(["bob"], [], "alice") in [argv for argv, _ in vm.ran] and vm.record == record("alice")


def test_the_plan_of_another_host_name_tells_who_is_kept_out(design):
    vm = Vm()
    run(vm, design)
    design["components"]["workbench"].update(users=["bob"], host="other.example.lan")
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        [change] = workbench.plan(design, handles, [])[0]
    assert "host name" in change["reason"] and "`alice` may not sign in any more" in change["reason"]


def test_another_host_name_configures_it_again(design):
    vm = Vm()
    run(vm, design)
    vm.ran.clear()
    design["components"]["workbench"]["host"] = "other.example.lan"
    assert run(vm, design)[0] == ["configure"]
    assert [workbench._CONFIGURE, "other.example.lan"] in [argv for argv, _ in vm.ran]


def test_one_the_design_drops_is_stopped_and_comes_back(design):
    vm = Vm()
    run(vm, design)
    design["groups"]["mgmt"]["components"] = ["monitoring"]
    assert run(vm, design)[0] == ["delete"] and not vm.active
    assert vm.record == {"users": ["alice"]}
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
    vm.stub("run", argv=[workbench._CONFIGURE, "wb.example.lan"], answer=Result(1, b"", b"no\n", 0))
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
    assert changes == done == [] and "was not made from the Workbench's present template" in told[0]


def test_the_actions_work_on_all_its_units_and_only_where_needed(design):
    vm = Vm()
    run(vm, design)

    def act(action):
        vm.ran.clear()
        return commands._service_step(vm, action, "workbench")(), len(vm.ran)

    assert act("start") == (False, 0)
    assert act("stop") == (True, 1) and workbench.state(vm) == "stopped" and act("kill") == (False, 0)
    assert act("start") == (True, 1) and act("restart") == (True, 1)
    # systemd would start one killed again, right into the stop
    assert act("kill") == (True, 1)
    script = vm.ran[0][0][-1]
    assert script.index("mask --quiet") < script.index("signal=KILL") < script.index("systemctl stop") < script.index(
        "podman rm")
    act("start")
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
    vm.stub("run", argv=[workbench._CONFIGURE, "other.example.lan"], answer=Result(1, b"", b"no\n", 0))
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        with pytest.raises(DbaError):
            workbench.deploy(engine_lib.Stages(FakeTask()), design, handles)
    design["components"]["workbench"]["host"] = "wb.example.lan"
    assert run(vm, design)[0] == ["configure"] and vm.record == record("alice")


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
    assert [argv[0] for argv, _ in vm.ran] == ["sh", workbench._AWAIT_KEYCLOAK, workbench._SET_USERS]


def test_a_vendor_without_the_template_is_promised_nothing(design):
    vm = Vm(installed=False)
    design["components"]["workbench"]["offered"] = False
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        for planned in ([], [{"name": MGMT, "group": "mgmt"}]):
            changes, [told] = workbench.plan(design, handles, planned)
            assert changes == [] and "runs on VMs only" in told["message"]
    container = FakeAccess(vm.node)
    container.is_container = True
    with pytest.raises(DbaError, match="not set up"):
        workbench.logs(container, "workbench", 5)


@pytest.fixture
def packaged(design, newest, monkeypatch):
    """A target whose nodes get the Workbench from its package, of which there is one for x64."""
    design["components"]["workbench"]["package"] = layout.WORKBENCH
    there, newer = {"linux-x64": "26.12.2"}, newest
    monkeypatch.setattr(workbench.server_packages, "available_version",
                        lambda product, platform, newest=False: (newer if newest else there).get(platform))

    def install(access, product, version, task=None, before=None):
        if before is not None:
            before()
        access.installed = version
        return True
    monkeypatch.setattr(workbench.vm_install, "install_workbench", install)
    return there


def test_a_node_gets_the_workbench_from_its_package_and_is_configured(design, packaged):
    vm = Vm(installed=False)
    changes, done, told = run(vm, design)
    assert changes == ["create"] and told == [] and vm.installed == "26.12.2"
    assert done == [f"Install the Workbench on {MGMT}", f"Configure the Workbench on {MGMT}"]
    assert workbench._CONFIGURE in [argv[0] for argv, _ in vm.ran]
    assert vm.record["users"] == ["alice"]
    vm.installed = "26.12.1"
    assert run(vm, design)[:2] == ([], []), "a deploy keeps the version a node has"


def test_without_a_package_the_workbench_is_left_out_and_later_installed(design, packaged):
    packaged.clear()
    vm = Vm(installed=False)
    changes, done, [told] = run(vm, design)
    assert changes == done == [] and "`fetch_packages` downloads `mariadb-shell-workbench`" in told
    with engine_lib.Nodes([], lambda node: vm) as handles:
        new = [{"name": MGMT, "group": "mgmt"}]
        changes, [told] = workbench.plan(design, handles, new)
        assert changes == [] and "no package" in told["message"], "nothing is promised for a new node"
        packaged["linux-arm64"] = "26.12.2"
        assert [c["op"] for c in workbench.plan(design, handles, new)[0]] == ["create"]
    packaged["linux-x64"] = "26.12.2"
    assert run(vm, design)[0] == ["create"]


def test_a_publisher_that_does_not_answer_keeps_nothing_else_from_being_deployed(design, packaged, monkeypatch):
    asked = []

    def silent(product, platform):
        asked.append(platform)
        raise DbaError("GitHub did not list its releases (HTTP 403).")
    monkeypatch.setattr(workbench.server_packages, "available_version", silent)
    vm = Vm(installed=False)
    changes, done, [told] = run(vm, design)
    assert changes == done == [] and "HTTP 403" in told
    new = [{"name": MGMT, "group": "mgmt"}]
    with engine_lib.Nodes([], lambda node: vm) as handles:
        changes, [told] = workbench.plan(design, handles, new)
        assert changes == [] and "HTTP 403" in told["message"]
        asked.clear()
        design["groups"]["mgmt"]["components"].remove("workbench")
        assert workbench.plan(design, handles, new) == ([], [])
    assert asked == [], "nobody is asked for a design without the Workbench"


def test_the_install_step_runs_the_packages_own_script_and_leaves_no_copy(monkeypatch):
    vm, ran = FakeAccess(fake_node(MGMT, group="mgmt", index=1, components=["workbench"])), []
    monkeypatch.setattr(vm_install, "node_platform", lambda access: "linux-x64")
    monkeypatch.setattr(vm_install.server_packages, "published_package", lambda *args, **kw: ("/repo/wb.tar.gz", "ab" * 32))
    monkeypatch.setattr(vm_install, "upload_package", lambda *args, **kw: "/staged/wb.tar.gz")
    monkeypatch.setattr(vm_install, "_root", lambda access, argv, what, **kw: ran.append(argv))
    monkeypatch.setattr(vm_install, "_run_stage", lambda access, argv, stage, task: ran.append(argv))
    assert vm_install.install_workbench(vm, layout.WORKBENCH, "26.12.2")
    unpack, install, tidy = ran
    folder = vm_install.server_dir("26.12.2", "ab" * 32, vm_install.WORKBENCH_STAGING)
    assert unpack[4:] == ["/staged/wb.tar.gz", folder, "ab" * 32, "install.sh"]
    assert install == [f"{folder}/install.sh"]
    assert tidy[-2:] == [vm_install.WORKBENCH_STAGING, "/staged/wb.tar.gz"]
    ran.clear()
    vm_install.install_workbench(vm, layout.WORKBENCH, "26.12.2", before=lambda: ran.append("before"))
    assert ran == [unpack, "before", install, tidy]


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
    lab["restart_window"] = "Sun 03:00"
    assert ("target_setting", "error", "lab") in found(), "nobody may manage, so no service runs there"
    document["design"]["components"]["workbench"]["managers"] = ["alice"]
    assert found() == {("not_available", "warning", "local")}
    for window in ("Sunday 03:00", "Sun 24:00", "Sun 3:00", "03:00"):
        lab["restart_window"] = window
        assert ("target_setting", "error", "lab") in found(), window
    del lab["restart_window"], document["design"]["components"]["workbench"]["managers"]
    for host in ("wb", "WB.example.lan", "10.0.0.9", "a b.lan", "-a.lan"):
        lab["workbench_host"] = host
        assert ("target_setting", "error", "lab") in found(), host
    del lab["workbench_host"]
    for user in ("root", "dba", "workbench", " root "):
        document["design"]["components"]["workbench"]["users"] = ["alice", user]
        assert ("component_needs", "error", "lab") in found(), user
    document["design"]["components"]["workbench"].update(users=["alice"], managers=["alice"])
    assert found() == {("not_available", "warning", "local")}
    document["design"]["components"]["workbench"]["managers"] = ["bob"]
    assert ("component_needs", "error", "lab") in found(), "a manager has to be a user"
    del document["design"]["components"]["workbench"]["managers"]
    document["design"]["components"]["workbench"]["users"] = ["al"]
    assert any(f["code"] == "format" and f["severity"] == "error" for f in validation.validate(document))
    document["design"]["components"]["workbench"]["users"] = ["al ice; rm"]
    assert any(f["code"] == "format" and f["severity"] == "error" for f in validation.validate(document))


def test_the_workbenchs_package_is_not_installed_over_a_database_server():
    document = doc_lib.new_document("shop", "11.8")
    document["design"]["groups"]["db"]["components"] = ["mariadb", "monitoring", "workbench"]
    document["design"]["components"] = {"workbench": {"users": ["alice"]}}
    document["targets"]["lab"] = {"vendor": "hetzner"}

    def refused() -> list:
        return [f["targets"] for f in validation.validate(document) if "needs a node without `mariadb`" in f["message"]]

    assert refused() == [["lab"]]
    document["design"]["groups"]["db"]["components"] = ["mariadb"]
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring", "workbench"], "count": 1}
    assert refused() == []


def test_grafana_is_behind_the_workbench_where_that_runs(design):
    vm = Vm()
    run(vm, design)
    vm.tunnel = lambda local, port: f"ssh -L {local}:127.0.0.1:{port} node"
    reached = workbench.endpoint(vm, vm.node, "10.0.0.9")
    found = monitoring.vm_endpoint(vm, reached)
    assert found["url"] == "https://wb.example.lan/grafana/" and found["names"] == ["wb.example.lan"]
    assert found["address"] == "10.0.0.9" and "tunnel" not in found and "initial_passwords" not in found
    found = monitoring.vm_endpoint(vm, None)
    assert found["url"] == "http://127.0.0.1:3300/grafana/" and found["tunnel"].endswith("3300:127.0.0.1:845 node")
    vm.tunnel = lambda local, port: None
    assert monitoring.vm_endpoint(vm, None) is None


@pytest.fixture
def old(design, packaged, newest):
    """A Workbench set up at 26.12.2, with a newer one there."""
    vm = Vm(installed="26.12.2")
    design["components"]["workbench"]["managers"] = ["alice"]
    run(vm, design)
    vm.ran.clear()
    newest["linux-x64"] = "26.12.10"
    return vm


def upgrade(vm, design) -> tuple:
    """Assesses and upgrades; the versions, and what was told."""
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        upgrades, told = workbench.assess(design, handles)
        for one in upgrades:
            workbench.upgrade(engine_lib.Stages(FakeTask()), handles, one)
    return [one.version for one in upgrades], told


def test_the_plan_names_a_newer_version_and_the_upgrade_brings_it(design, old, newest):
    with engine_lib.Nodes([old.node], lambda node: old) as handles:
        changes, [told] = workbench.plan(design, handles, [])
    assert changes == [] and told["what"] == "version" and told["name"] == f"{MGMT}/workbench"
    assert "26.12.10 is available" in told["message"] and "runs 26.12.2. Apply it with the upgrade" in told["message"]
    before = old.record
    assert upgrade(old, design) == (["26.12.10"], [])
    assert old.installed == "26.12.10" and old.record == before and old.active
    dump, prepare, configure, start = [argv for argv, _ in old.ran]
    assert dump[-1] == workbench.LOGINS_BEFORE and "mariadb-dump" in dump[2] and "umask 077" in dump[2]
    assert prepare[-1] == workbench._PREPARE and configure == [workbench._CONFIGURE, "wb.example.lan"]
    assert start[-1] == workbench._START
    assert run(old, design) == ([], [], [])
    versions, [told] = upgrade(old, design)
    assert versions == [] and "runs 26.12.10" in told and "no newer one" in told
    newest["linux-x64"] = "26.12.9"
    assert upgrade(old, design)[0] == [], "never a downgrade"


def test_an_upgrade_leaves_what_the_file_changed_to_the_deploy(design, old):
    design["components"]["workbench"].update(users=["bob"], managers=["bob"], host="other.example.lan")
    upgrade(old, design)
    assert old.record == record("alice", managers=["alice"])
    assert not any(argv[0] == workbench._SET_USERS for argv, _ in old.ran)
    assert run(old, design)[0] == ["configure"] and old.record["users"] == ["bob"]


def test_an_upgrade_that_failed_is_completed_by_another_or_by_a_deploy(design, old):
    for complete in (lambda: upgrade(old, design)[0] == ["26.12.10"], lambda: run(old, design)[0] == ["configure"]):
        old.installed = "26.12.2"
        broken = old.stub("run", argv=[workbench._CONFIGURE, "wb.example.lan"], answer=Result(1, b"", b"no\n", 0))
        with pytest.raises(DbaError):
            upgrade(old, design)
        assert old.record["unfinished"] == "upgrade" and old.record["managers"] == ["alice"]
        broken.stub("run", argv=[workbench._CONFIGURE, "wb.example.lan"], answer=old._ran)
        old.ran.clear()
        assert complete() and "unfinished" not in old.record
        assert not any("mariadb-dump" in argv[-2] for argv, _ in old.ran if len(argv) > 1), (
            "the login's database may be the new version's by now")


def test_the_logins_kept_are_those_before_the_first_upgrade_that_failed(design, old, newest):
    old.stub("run", argv=[workbench._CONFIGURE, "wb.example.lan"], answer=Result(1, b"", b"no\n", 0))
    with pytest.raises(DbaError):
        upgrade(old, design)
    old.stub("run", argv=[workbench._CONFIGURE, "wb.example.lan"], answer=old._ran)
    old.ran.clear()
    newest["linux-x64"] = "26.12.11"
    assert upgrade(old, design)[0] == ["26.12.11"] and "unfinished" not in old.record
    assert not any(workbench._KEEP_LOGINS in argv for argv, _ in old.ran)


def test_an_upgrade_whose_package_does_not_arrive_changes_nothing(design, old, monkeypatch):
    def refuse(*args, **kwargs):
        raise DbaError("The download broke off.")
    monkeypatch.setattr(workbench.vm_install, "install_workbench", refuse)
    before = old.record
    with pytest.raises(DbaError, match="broke off"):
        upgrade(old, design)
    assert old.record == before and old.ran == [] and run(old, design) == ([], [], [])


def test_an_upgrade_keeps_the_kind_of_certificate_the_node_has(design, old):
    upgrade(old, design)
    assert [env for argv, env in old.ran if argv[0] == workbench._CONFIGURE] == [None]


def test_an_upgrade_cut_short_does_not_have_the_node_made_again(design, old):
    design["components"]["workbench"]["package"] = None   # as on Proxmox
    old.kept[workbench.RECORD] = json.dumps({**old.record, "unfinished": "upgrade"}).encode()
    old.installed = False
    changes, _, [told] = run(old, design)
    assert changes == [] and "upgrade action run again" in told and "size" not in told
    assert upgrade(old, design)[0] == ["26.12.10"] and "unfinished" not in old.record


def test_an_upgrade_is_for_a_workbench_that_is_set_up(design, packaged, newest):
    newest["linux-x64"] = "26.12.10"
    vm = Vm(installed="26.12.2")
    versions, [told] = upgrade(vm, design)
    assert versions == [] and "deploy sets it up" in told
    with engine_lib.Nodes([vm.node], lambda node: vm) as handles:
        design["groups"]["mgmt"]["components"] = ["monitoring"]
        assert workbench.assess(design, handles) == ([], [])
        assert "has no Workbench" in workbench.assess(design, handles, MGMT)[1][0]


def test_the_repositorys_version_is_installed_where_the_publisher_does_not_answer(design, old, monkeypatch):
    def available(product, platform, newest=False):
        if newest:
            raise DbaError("GitHub did not list its releases (HTTP 403).")
        return "26.12.9"
    monkeypatch.setattr(workbench.server_packages, "available_version", available)
    assert upgrade(old, design) == (["26.12.9"], [])
    versions, [told] = upgrade(old, design)
    assert versions == [] and "HTTP 403" in told, "there may be a newer one"


def test_a_publisher_that_does_not_answer_is_told_by_the_upgrade_and_not_by_the_plan(design, old, monkeypatch):
    def silent(product, platform, newest=False):
        raise DbaError("GitHub did not list its releases (HTTP 403).")
    monkeypatch.setattr(workbench.server_packages, "available_version", silent)
    assert run(old, design) == ([], [], [])
    versions, [told] = upgrade(old, design)
    assert versions == [] and "HTTP 403" in told


def test_a_version_that_cannot_be_configured_gives_way_to_a_newer_one(design, old, newest):
    old.stub("run", argv=[workbench._CONFIGURE, "wb.example.lan"], answer=Result(1, b"", b"no\n", 0))
    with pytest.raises(DbaError):
        upgrade(old, design)
    with engine_lib.Nodes([old.node], lambda node: old) as handles, pytest.raises(DbaError):
        workbench.deploy(engine_lib.Stages(FakeTask()), design, handles)
    assert old.record["unfinished"] == "upgrade"
    old.stub("run", argv=[workbench._CONFIGURE, "wb.example.lan"], answer=old._ran)
    newest["linux-x64"] = "26.12.11"
    old.ran.clear()
    assert upgrade(old, design)[0] == ["26.12.11"] and old.installed == "26.12.11"
    assert not any("mariadb-dump" in argv[-2] for argv, _ in old.ran if len(argv) > 1)
    run(old, design)
    assert old.record == record("alice", managers=["alice"])
