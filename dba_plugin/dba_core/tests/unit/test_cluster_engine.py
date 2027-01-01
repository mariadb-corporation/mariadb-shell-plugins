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

"""Tests for the engine on scripted nodes: a set of one member set up stage
by stage and again, its server ids, its plan and its status readings."""

# cSpell:ignore MariaDB mariadbd

import pytest

from dba_plugin.dba_core.lib.access.base import NodeUnreachable, Result
from dba_plugin.dba_core.lib.access.fake import FakeNodes, fake_node
from dba_plugin.dba_core.lib.access.ssh import host_key_changed
from dba_plugin.dba_core.lib.cluster import async_set, commands, engine, server
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import status
from dba_plugin.dba_core.tests.fake_cloud import FakeTask
from dba_plugin.dba_core.tests.fake_server import FakeServer

NODE = "shop-local-db-1"
SPEC = {"kind": "async", "version": "11.8", "tls": "off", "options": {"innodb_buffer_pool_size": "64M"}}
SETS = {"main": SPEC}
CONFIG = "/etc/my.cnf"


@pytest.fixture(autouse=True)
def no_os_updates(monkeypatch):
    """Nodes that do not update themselves (test_os_updates.py reads some that do)."""
    monkeypatch.setattr("dba_plugin.dba_core.lib.os_updates.read", lambda access: None)


def one_node(**kwargs) -> FakeNodes:
    return FakeNodes([fake_node(NODE, group="db", index=1, set="main", private_address="10.89.0.2", **kwargs)])


def wanted(server_id: int = 10) -> str:
    return async_set.member_config(SPEC, "10.89.0.2", server_id, 1)


def no_file(access, times: int = 1) -> None:
    for _ in range(times):
        access.expect("get_file", path=CONFIG, component="mariadb", raises=DbaError(f"There is no file {CONFIG}."))


# --- The configuration ---------------------------------------------------------------


def test_a_members_option_file():
    content = wanted()
    assert content.startswith("# Written by the dba plugin's topology engine")
    assert "[client-server]\nsocket=/run/mysqld/mysqld.sock\nport=3306\n" in content
    for line in ("basedir=/opt/mariadb", "datadir=/var/lib/mysql", "bind_address=10.89.0.2", "log_bin",
                 "log_basename=mariadb", "gtid_strict_mode", "server_id=10", "innodb_buffer_pool_size=64M"):
        assert f"\n{line}\n" in content, line
    assert "rpl_semi_sync" not in content and "read_only" not in content, "one member: no semi-sync, writable"
    assert server.server_id_of(content) == 10


def test_a_set_of_several_members_boots_read_only_with_semi_sync_after_sync():
    content = async_set.member_config(SPEC, "10.89.0.2", 11, 3)
    for line in ("read_only=ON", "rpl_semi_sync_master_enabled=OFF", "rpl_semi_sync_slave_enabled=ON",
                 "rpl_semi_sync_master_wait_point=AFTER_SYNC", "server_id=11"):
        assert f"\n{line}\n" in content, line


@pytest.mark.parametrize("options, message", [
    ({"bad name": 1}, "no server option name"), ({"init_connect": "a\nb"}, "line break")])
def test_options_that_would_break_the_file_are_refused(options, message):
    with pytest.raises(DbaError, match=message):
        server.options_section(options)


def test_boolean_options_are_on_and_off():
    assert server.options_section({"b": False, "a": True}) == "[mariadb]\na=ON\nb=OFF\n"


# --- Options a running server takes ---------------------------------------------------


def test_semi_sync_for_a_second_member_is_set_at_run_time():
    one, two = wanted(), async_set.member_config(SPEC, "10.89.0.2", 10, 2)
    assert server.online_options(one, two, async_set.BOOT_ONLY) == {
        "rpl_semi_sync_master_wait_point": "AFTER_SYNC", "rpl_semi_sync_slave_enabled": "ON"}, \
        "read_only and the primary side are start values the engine keeps itself"
    assert server.online_options(two, one, async_set.BOOT_ONLY) == {
        "rpl_semi_sync_master_wait_point": None, "rpl_semi_sync_slave_enabled": None}, "back to the defaults"
    assert server.online_options(one, one) == {}


@pytest.mark.parametrize("change", [
    ("innodb_buffer_pool_size=64M", "innodb_buffer_pool_size=32M"),   # not in the list
    ("server_id=10", "server_id=11"),
    ("port=3306\n\n", "port=3307\n\n"),                                # [client-server], the client's too
    ("log_bin\n", "log_bin\n!include /etc/other.cnf\n")])
def test_any_other_difference_needs_a_restart(change):
    assert change[0] in wanted()
    assert server.online_options(wanted().replace(*change), wanted(), async_set.BOOT_ONLY) is None
    assert server.online_options(None, wanted()) is None, "no file: what the server runs is unknown"


def test_option_names_and_flags_are_read_as_the_server_reads_them():
    values = server.option_values('[client]\nuser=x\n[mysqld]\nsync-binlog = 1\nGTID_STRICT_MODE\n# c\n'
                                  '[galera]\nwsrep_cluster_address="gcomm://a"\n[mariadb]\nsync_binlog=0\n')
    assert values == {("client", "user=x"): True, "sync_binlog": "0", "gtid_strict_mode": "ON",
                      "wsrep_cluster_address": "gcomm://a"}


def test_options_are_set_in_one_client_call():
    access = one_node()[NODE]
    db = FakeServer().stub_on(access)
    assert server.set_online(access, {"sync_binlog": "1", "rpl_semi_sync_master_wait_point": "AFTER_SYNC",
                                      "rpl_semi_sync_slave_enabled": None}) is True
    assert db.variables["sync_binlog"] == "1" and db.variables["rpl_semi_sync_master_wait_point"] == "AFTER_SYNC"
    assert db.variables["rpl_semi_sync_slave_enabled"] == "DEFAULT", "SET GLOBAL ... = DEFAULT"
    assert server.set_online(access, {}) is False


# --- Deploy --------------------------------------------------------------------------

MARKED = ["test", "-e", server.INIT_MARKER]
LISTED = ["find", server.DATA_DIR, "-mindepth", "1", "-maxdepth", "2", "-printf", "%P\\n"]
WIPED = ["find", server.DATA_DIR, "-mindepth", "1", "-not", "-name", "lost+found", "-delete"]
INSTALL = [server.INSTALL_DB, "--user=mysql", "--auth-root-authentication-method=socket", "--skip-test-db"]


def expect_marked_restart(access):
    """A server found marked: restarted, which takes the mark off."""
    access.expect("get_file", path=server.RESTART_PENDING, answer="pending\n")
    access.expect("service", action="restart", answer="restarted")
    access.expect("get_file", path=server.RESTART_PENDING, answer="pending\n")
    access.expect("put_file", path=server.RESTART_PENDING, data=b"")


def expect_initialize(access, *, listed=b"", wiped=False):
    """The calls that initialize a data directory without the marker."""
    access.expect("run", argv=MARKED, as_root=True, component=None, answer=1)
    access.expect("service", component="mariadb", action="status", answer="stopped")
    access.expect("run", argv=LISTED, component=None, as_root=True, answer=listed or Result(0))
    if wiped:
        access.expect("run", argv=["rm", "-f", server.INIT_MARKER], component=None, as_root=True, answer=0)
        access.expect("run", argv=WIPED, component=None, as_root=True, answer=0)
    access.expect("run_offline", component="mariadb", as_root=True, answer=0, argv=INSTALL)
    access.expect("put_file", path=server.INIT_MARKER, component=None, owner="mysql")


def test_a_single_member_is_set_up_stage_by_stage():
    nodes = one_node()
    access = nodes[NODE]
    db = FakeServer(read_only=1).stub_on(access)
    no_file(access)  # its server id: none yet
    access.expect("service", component="mariadb", action="status", answer="missing")
    access.expect("define_service", component="mariadb", argv=server.SERVICE_COMMAND, user="mysql", answer=True)
    no_file(access)
    access.expect("put_file", path=CONFIG, component="mariadb", mode=0o644, data=wanted().encode())
    expect_initialize(access)
    access.expect("service", component="mariadb", action="status", answer="stopped")
    access.expect("service", component="mariadb", action="start", answer="started")
    access.expect("get_file", path=server.RESTART_PENDING, component="mariadb", raises=DbaError("no file"))
    remembered = []
    outcome = engine.deploy(FakeTask(), SETS, engine.Nodes(nodes.nodes, nodes.access), remember=remembered.append)
    nodes.assert_done()
    assert outcome.server_ids == {"main": {NODE: 10}} and remembered == [{"main": {NODE: 10}}]
    assert outcome.not_applied == []
    assert [(s["name"], s["status"]) for s in outcome.stages] == [
        (f"Define the server of {NODE}", "succeeded"), (f"Write the configuration of {NODE}", "succeeded"),
        (f"Initialize the data directory of {NODE}", "succeeded"), (f"Start the server of {NODE}", "succeeded"),
        (f"Wait until the server of {NODE} answers", "skipped"),
        (f"Make {NODE} the writer of `main`", "succeeded")]
    assert db.variables["read_only"] == "0"


def test_deploying_again_finds_everything_done():
    nodes = one_node()
    access = nodes[NODE]
    FakeServer().stub_on(access)
    access.expect("get_file", path=CONFIG, component="mariadb", answer=wanted())
    access.expect("service", action="status", answer="running")
    access.expect("define_service", answer=False)
    access.expect("get_file", path=CONFIG, component="mariadb", answer=wanted())
    access.expect("get_file", path=CONFIG, component="mariadb", answer=wanted())
    access.expect("run", argv=MARKED, as_root=True, answer=0)
    access.expect("service", action="status", answer="running")
    access.expect("get_file", path=server.RESTART_PENDING, component="mariadb", raises=DbaError("no file"))
    outcome = engine.deploy(FakeTask(), SETS, engine.Nodes(nodes.nodes, nodes.access))
    nodes.assert_done()
    assert {s["status"] for s in outcome.stages} == {"skipped"}


def test_a_changed_service_restarts_a_running_server_into_it():
    nodes = one_node()
    access = nodes[NODE]
    FakeServer().stub_on(access)
    access.expect("get_file", path=CONFIG, component="mariadb", answer=wanted())
    access.expect("service", action="status", answer="running")
    access.expect("define_service", answer=True)   # e.g. a new image: the running server keeps the old one
    access.expect("put_file", path=server.RESTART_PENDING, data=b"pending\n")   # right away: see below
    access.expect("get_file", path=CONFIG, component="mariadb", answer=wanted())
    access.expect("get_file", path=CONFIG, component="mariadb", answer=wanted())
    access.expect("run", argv=MARKED, as_root=True, answer=0)
    access.expect("service", action="status", answer="running")
    expect_marked_restart(access)
    outcome = engine.deploy(FakeTask(), SETS, engine.Nodes(nodes.nodes, nodes.access))
    nodes.assert_done()
    assert [s["name"] for s in outcome.stages if s["status"] == "succeeded"] == [
        f"Define the server of {NODE}", f"Restart the server of {NODE} with its new configuration"]


def test_a_new_configuration_restarts_a_running_server():
    nodes = one_node()
    access = nodes[NODE]
    FakeServer().stub_on(access)
    old = wanted().replace("innodb_buffer_pool_size=64M", "innodb_buffer_pool_size=32M")
    access.expect("get_file", path=CONFIG, answer=old)
    access.expect("service", action="status", answer="running")
    access.expect("define_service", answer=False)
    access.expect("get_file", path=CONFIG, answer=old)
    access.expect("put_file", path=server.RESTART_PENDING, data=b"pending\n")   # before the file
    access.expect("get_file", path=CONFIG, answer=old)
    access.expect("put_file", path=CONFIG, data=wanted().encode())
    access.expect("run", argv=MARKED, as_root=True, answer=0)
    access.expect("service", action="status", answer="running")
    expect_marked_restart(access)
    outcome = engine.deploy(FakeTask(), SETS, engine.Nodes(nodes.nodes, nodes.access))
    nodes.assert_done()
    assert f"Restart the server of {NODE} with its new configuration" in [s["name"] for s in outcome.stages]


def test_a_restart_a_failed_deploy_left_marked_is_done_by_the_next():
    # the configuration was written, then the deploy failed before the restart: the file is as wanted now
    nodes = one_node()
    access = nodes[NODE]
    FakeServer().stub_on(access)
    access.expect("get_file", path=CONFIG, answer=wanted())
    access.expect("service", action="status", answer="running")
    access.expect("define_service", answer=False)
    access.expect("get_file", path=CONFIG, answer=wanted())
    access.expect("get_file", path=CONFIG, answer=wanted())
    access.expect("run", argv=MARKED, as_root=True, answer=0)
    access.expect("service", action="status", answer="running")
    expect_marked_restart(access)
    outcome = engine.deploy(FakeTask(), SETS, engine.Nodes(nodes.nodes, nodes.access))
    nodes.assert_done()
    assert [s["name"] for s in outcome.stages if s["status"] == "succeeded"] == [
        f"Restart the server of {NODE} with its new configuration"]


def test_a_running_server_set_up_before_servers_started_at_boot_does_after_a_deploy_without_a_restart():
    nodes = one_node()
    access = nodes[NODE]
    FakeServer().stub_on(access)
    access.not_at_boot.add("mariadb")
    access.stub("get_file", path=server.RESTART_PENDING, answer="")
    access.expect("get_file", path=CONFIG, answer=wanted())
    access.expect("service", action="status", answer="running")
    access.expect("define_service", answer=False)
    access.expect("get_file", path=CONFIG, answer=wanted())
    access.expect("get_file", path=CONFIG, answer=wanted())
    access.expect("run", argv=MARKED, as_root=True, answer=0)
    access.expect("service", action="status", answer="running")   # and no start or restart
    outcome = engine.deploy(FakeTask(), SETS, engine.Nodes(nodes.nodes, nodes.access))
    nodes.assert_done()
    assert [s["name"] for s in outcome.stages if s["status"] == "succeeded"] == [
        f"Have the server of {NODE} start with its node"]
    assert access.not_at_boot == set()


def test_a_start_or_restart_has_the_server_start_at_boot_and_a_start_can_leave_that_to_its_caller():
    access = one_node()[NODE]
    access.stub("get_file", path=server.RESTART_PENDING, answer="")
    access.stub("service", action="status", answer="stopped")
    for action in ("start", "stop", "restart", "kill"):
        access.stub("service", action=action, answer="done")
    access.service("mariadb", "stop")
    assert not access.starts_at_boot("mariadb")
    server.start(access, at_boot=False)
    assert not access.starts_at_boot("mariadb")
    server.start(access)
    assert access.starts_at_boot("mariadb")
    access.service("mariadb", "kill")
    assert not access.starts_at_boot("mariadb")
    server.restart(access)
    assert access.starts_at_boot("mariadb") and not access.start_at_boot("mariadb"), "nothing to change"


@pytest.mark.parametrize("action, state, before, after", [
    ("stop", "stopped", True, False),    # it ended by itself
    ("kill", "failed", True, False),
    ("start", "running", False, True),   # its stop failed after it was disabled
])
def test_a_command_with_nothing_to_do_now_still_decides_what_a_boot_does(action, state, before, after):
    access = one_node()[NODE]
    access.stub("service", action="status", answer=state)
    if not before:
        access.not_at_boot.add("mariadb")
    step = commands._service_step(access, action, "mariadb")
    assert step() is True and access.starts_at_boot("mariadb") is after
    assert step() is False


def test_a_server_id_a_member_holds_or_was_given_is_kept():
    nodes = one_node()
    access = nodes[NODE]
    access.expect("get_file", path=CONFIG, answer=wanted(17))
    assert async_set.server_ids([NODE], engine.Nodes(nodes.nodes, nodes.access), {NODE: 12}) == {NODE: 17}
    access.expect("get_file", path=CONFIG, raises=NodeUnreachable("gone"))
    assert async_set.server_ids([NODE], engine.Nodes(nodes.nodes, nodes.access), {NODE: 12}) == {NODE: 12}
    nodes.assert_done()


def test_the_ids_are_remembered_before_a_stage_fails():
    nodes = one_node()
    access = nodes[NODE]
    access.expect("get_file", path=CONFIG, raises=NodeUnreachable("gone"))
    access.expect("service", raises=NodeUnreachable("gone"))
    remembered = []
    with pytest.raises(NodeUnreachable):
        engine.deploy(FakeTask(), SETS, engine.Nodes(nodes.nodes, nodes.access), remembered={"main": {NODE: 12}},
                      remember=remembered.append)
    assert remembered == [{"main": {NODE: 12}}]


def test_a_server_that_fails_to_start_is_reported_with_its_log():
    nodes = one_node()
    access = nodes[NODE]
    db = FakeServer().stub_on(access)
    db.up = False
    access.stub("service", component="mariadb", action="status", answer="failed")
    access.stub("logs", component="mariadb", answer="[ERROR] mariadbd: Can't create/write to file\n")
    with pytest.raises(DbaError, match=f"`{NODE}` is not ready: its server is failed. Its log ends: "
                                       r"\[ERROR\] mariadbd: Can't create"):
        server.wait_ready(access, FakeTask())


def test_a_server_that_does_not_answer_in_time_is_reported():
    nodes = one_node()
    access = nodes[NODE]
    db = FakeServer().stub_on(access)
    db.up = False
    access.stub("service", action="status", answer="running")
    access.stub("logs", answer="")
    task = FakeTask()
    with pytest.raises(DbaError, match="did not answer within 3 seconds"):
        server.wait_ready(access, task, seconds=3)
    assert task.slept == 3


def test_sets_this_version_does_not_set_up_are_left_alone():
    nodes = FakeNodes([fake_node(f"shop-local-db-{i}", group="db", index=i, set="other") for i in (1, 2)])
    outcome = engine.deploy(FakeTask(), {"main": SPEC, "other": {"kind": "raft"}},
                            engine.Nodes(nodes.nodes, nodes.access))
    nodes.assert_done()
    assert [entry["message"].split(":")[0] for entry in outcome.not_applied] == [
        "Sets of the kind `raft` are not configured by this version yet"]


# --- The plan ------------------------------------------------------------------------


def test_the_plan_of_a_new_member_installs_its_server():
    nodes = FakeNodes([])
    changes, not_applied = engine.plan(SETS, engine.Nodes(nodes.nodes, nodes.access), [
        {"name": NODE, "group": "db", "set": "main", "components": ["mariadb"]}])
    assert changes == [{"op": "install", "what": "component", "name": f"{NODE}/mariadb", "billed": False,
                        "set": "main", "reason": "A new member: deploy sets up its server."}]
    assert not_applied == []


@pytest.mark.parametrize("state, config, mark, expected", [
    ("running", wanted(), False, []),
    ("running", wanted(), True, [("configure", "Its server runs an older configuration or service, which an earlier "
                                               "deploy wrote: deploy restarts it.")]),
    ("stopped", wanted(), False, [("configure", "Its server is stopped: deploy starts it.")]),
    ("running", wanted().replace("64M", "32M"), False, [
        ("configure", "Its configuration differs from what the file asks for: deploy writes it and restarts the "
                      "server.")]),
    ("missing", None, False, [("install", "Its server is not set up yet.")]),
])
def test_the_plan_of_a_member_compares_its_server(state, config, mark, expected):
    nodes = one_node()
    access = nodes[NODE]
    access.stub("get_file", path=CONFIG, **({"answer": config} if config else {"raises": DbaError("no file")}))
    access.stub("get_file", path=server.RESTART_PENDING, answer="pending\n" if mark else "")
    access.expect("service", action="status", answer=state)
    changes, _ = engine.plan(SETS, engine.Nodes(nodes.nodes, nodes.access), [])
    nodes.assert_done()
    assert [(c["op"], c["reason"]) for c in changes] == expected


def test_the_plan_says_that_a_running_server_does_not_start_at_boot_yet():
    nodes = one_node()
    access = nodes[NODE]
    access.stub("get_file", path=CONFIG, answer=wanted())
    access.stub("get_file", path=server.RESTART_PENDING, answer="")
    access.stub("service", action="status", answer="running")
    access.not_at_boot.add("mariadb")
    changes, _ = engine.plan(SETS, engine.Nodes(nodes.nodes, nodes.access), [])
    assert [(c["op"], c["reason"]) for c in changes] == [("configure", engine.NOT_AT_BOOT)]


def test_the_plan_says_a_set_of_another_kind_is_not_set_up():
    nodes = FakeNodes([])
    _, not_applied = engine.plan({"main": {"kind": "raft"}}, engine.Nodes([], nodes.access), [])
    assert not_applied == [engine.not_configured("main", "raft")]


# --- Reading the status ----------------------------------------------------------------


def test_a_running_single_member_reads_ok():
    nodes = one_node()
    access = nodes[NODE]
    FakeServer(gtid_current_pos="0-10-5").stub_on(access)
    access.expect("service", component="mariadb", action="status", answer="running")
    readings = engine.read({"main": {"kind": "async"}}, engine.Nodes(nodes.nodes, nodes.access))
    nodes.assert_done()
    assert readings["components"] == {f"{NODE}/mariadb": "running"}
    reading = readings["sets"]["main"]
    assert reading["kind"] == "async" and reading["version"] == "11.8.10" and reading["failover_candidates"] == 0
    [member] = reading["members"]
    assert (member["role"], member["state"], member["position"]) == ("writer", "online", "0-10-5")
    built = status.build(deployment_id="dp-1", name="shop/local", vendor="container", vendor_name="Containers",
                         deployed_revision="r", file_revision="r", read_at="now", operation=None,
                         nodes=nodes.nodes, sets=SETS, readings=readings)
    assert built["state"] == "ok" and built["sets"]["main"]["state"] == "ok"
    assert built["sets"]["main"]["writer"] == NODE and built["sets"]["main"]["tolerates"] == 0


@pytest.mark.parametrize("answer, expected", [
    ({"answer": "stopped"}, ("offline", "Its server is stopped.")),
    ({"answer": "missing"}, ("offline", "Its server is not set up.")),
    ({"raises": NodeUnreachable("gone")}, ("unknown", "Its server's state could not be read.")),
])
def test_a_member_whose_server_does_not_run_is_read_without_asking_it(answer, expected):
    nodes = one_node()
    nodes[NODE].expect("service", component="mariadb", action="status", **answer)
    readings = engine.read({"main": {"kind": "async"}}, engine.Nodes(nodes.nodes, nodes.access))
    nodes.assert_done()
    [member] = readings["sets"]["main"]["members"]
    assert (member["state"], member["detail"]) == expected


def test_a_node_with_another_host_key_is_a_finding_that_says_how_to_forget_it():
    nodes = one_node()
    nodes[NODE].expect("service", component="mariadb", action="status",
                       raises=host_key_changed(f"`{NODE}` (10.0.0.5:22):"))
    readings = engine.read({"main": {"kind": "async"}}, engine.Nodes(nodes.nodes, nodes.access))
    nodes.assert_done()
    assert readings["components"] == {f"{NODE}/mariadb": "unknown"}
    [finding] = readings["findings"]
    assert finding["severity"] == "error" and finding["node"] == NODE
    assert "forget_host_keys" in finding["message"]
    built = status.build(deployment_id="dp-1", name="shop/local", vendor="container", vendor_name="Containers",
                         deployed_revision="r", file_revision="r", read_at="now", operation=None,
                         nodes=nodes.nodes, sets=SETS, readings=readings)
    assert built["findings"] == [finding] and built["state"] != "ok"


def test_a_member_whose_server_is_down_while_its_service_runs_is_offline():
    nodes = one_node()
    access = nodes[NODE]
    FakeServer().stub_on(access).up = False
    access.expect("service", action="status", answer="running")
    readings = engine.read({"main": {"kind": "async"}}, engine.Nodes(nodes.nodes, nodes.access))
    assert readings["sets"]["main"]["members"][0]["state"] == "offline"


def test_a_single_member_set_states():
    online = [{"node": NODE, "role": "writer", "state": "online"}]
    assert status.set_state("async", online, 0)[:2] == ("ok", 0)
    assert status.set_state("async", [{"node": NODE, "role": "reader", "state": "offline"}], 0)[0] == "unavailable"
    two = online + [{"node": "b", "role": "reader", "state": "online"}]
    assert status.set_state("async", two, 0)[:2] == ("no_tolerance", 0)


def test_a_new_member_of_a_set_with_tls_gets_a_certificate():
    nodes = FakeNodes([])
    changes, not_applied = engine.plan({"main": {**SPEC, "tls": "on"}}, engine.Nodes([], nodes.access), [
        {"name": NODE, "group": "db", "set": "main", "components": ["mariadb"]}])
    assert ("issue", "certificate", NODE) in [(c["op"], c["what"], c["name"]) for c in changes]
    assert not_applied == []


# --- The data directory ------------------------------------------------------------------


def test_an_unfinished_data_directory_is_wiped_and_initialized_again():
    nodes = one_node()
    access = nodes[NODE]
    expect_initialize(access, wiped=True,
                      listed=b"ibdata1\nib_logfile0\naria_log_control\nmysql\nmysql/db.MAD\n"
                             b"mysql/gtid_slave_pos.ibd\nsys\nsys/sys_config.ibd\nmariadb.pid\nlost+found\n")
    assert server.initialize(access) is True
    nodes.assert_done()


def test_an_unfinished_seed_is_wiped_and_initialized_again():
    nodes = one_node()
    access = nodes[NODE]
    expect_initialize(access, wiped=True,
                      listed=b"ibdata1\nmysql\nmysql/db.MAD\nshop\nshop/orders.ibd\nbackup-my.cnf\n"
                             b"mariadb_backup_checkpoints\n")
    assert server.initialize(access) is True
    nodes.assert_done()


@pytest.mark.parametrize("foreign", [b"shop\n", b"mysql\nmysql/orders.ibd\n", b"sys\nsys/t.ibd\n",
                                     b"backup.xb\n"])
def test_a_data_directory_with_other_data_and_no_marker_is_refused(foreign):
    nodes = one_node()
    access = nodes[NODE]
    access.expect("run", argv=MARKED, as_root=True, answer=1)
    access.expect("service", action="status", answer="stopped")
    access.expect("run", argv=LISTED, answer=b"ibdata1\nmysql\n" + foreign)
    with pytest.raises(DbaError, match="which no setup by the engine left"):
        server.initialize(access)
    nodes.assert_done()


def test_a_table_kept_in_the_system_tablespace_is_refused_but_views_are_not():
    # with innodb_file_per_table off a table in mysql/ or sys/ leaves only its .frm: its rows are in ibdata1
    nodes = one_node()
    access = nodes[NODE]
    access.expect("run", argv=MARKED, as_root=True, answer=1)
    access.expect("service", action="status", answer="stopped")
    access.expect("run", argv=LISTED, answer=b"ibdata1\nmysql\nmysql/db.MAD\nmysql/db.MAI\nmysql/db.frm\n"
                                              b"mysql/user.frm\nsys\nsys/version.frm\nsys/orders.frm\n")
    access.expect("run", argv=["grep", "-L", "-e", "^TYPE=VIEW", "--", f"{server.DATA_DIR}/mysql/user.frm",
                               f"{server.DATA_DIR}/sys/orders.frm", f"{server.DATA_DIR}/sys/version.frm"],
                  as_root=True, answer=f"{server.DATA_DIR}/sys/orders.frm\n".encode())
    with pytest.raises(DbaError, match="holds `sys/orders.frm`, which no setup by the engine left"):
        server.initialize(access)
    nodes.assert_done()


def test_an_unfinished_init_with_only_views_beside_it_is_wiped():
    nodes = one_node()
    access = nodes[NODE]
    access.expect("run", argv=MARKED, as_root=True, component=None, answer=1)
    access.expect("service", component="mariadb", action="status", answer="stopped")
    access.expect("run", argv=LISTED, component=None, as_root=True,
                  answer=b"ibdata1\nmysql\nmysql/user.frm\nmysql/gtid_slave_pos.frm\n")   # its .ibd never made
    access.expect("run", argv=["grep", "-L", "-e", "^TYPE=VIEW", "--", f"{server.DATA_DIR}/mysql/user.frm"],
                  component=None, as_root=True, answer=Result(1))
    access.expect("run", argv=["rm", "-f", server.INIT_MARKER], component=None, as_root=True, answer=0)
    access.expect("run", argv=WIPED, component=None, as_root=True, answer=0)
    access.expect("run_offline", component="mariadb", as_root=True, answer=0, argv=INSTALL)
    access.expect("put_file", path=server.INIT_MARKER, component=None, owner="mysql")
    assert server.initialize(access) is True
    nodes.assert_done()


def test_a_running_server_without_the_marker_gets_it():
    nodes = one_node()
    access = nodes[NODE]
    FakeServer().stub_on(access)
    access.expect("run", argv=MARKED, as_root=True, answer=1)
    access.expect("service", action="status", answer="running")
    access.expect("put_file", path=server.INIT_MARKER, owner="mysql")
    assert server.initialize(access) is True
    nodes.assert_done()


def test_a_marked_data_directory_is_left_alone():
    nodes = one_node()
    access = nodes[NODE]
    access.expect("run", argv=MARKED, as_root=True, answer=0)
    assert server.initialize(access) is False
    nodes.assert_done()
