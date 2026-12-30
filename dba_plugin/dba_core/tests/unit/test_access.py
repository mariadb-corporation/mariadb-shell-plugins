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

"""Tests for node access: the checks every implementation shares, and the
scripted FakeAccess the engine's tests run on."""

# cSpell:ignore MariaDB

import pytest

from dba_plugin.dba_core.lib.access.base import (CAP_SERVICE, COMMAND_STATE_KEYS, TRANSFER_STATE_KEYS, NodeAccess,
                                                 NodeUnreachable, Result)
from dba_plugin.dba_core.lib.access.fake import FakeAccess, FakeCommand, FakeNodes, UnexpectedCall, fake_node
from dba_plugin.dba_core.lib.general import DbaError, NotOffered


def test_scripted_calls_answer_in_order():
    access = (
        FakeAccess()
        .expect("run", argv=["systemctl", "is-active", "mariadb"], answer=Result(0, b"active\n"))
        .expect("run", answer=3)
        .expect("run", answer="hello")
        .expect("put_file", path="/etc/mysql/conf.d/dba.cnf", data=b"[mariadb]\n", mode=0o644, owner="root")
        .expect("get_file", path="/etc/hostname", answer="db-1\n")
        .expect("service", component="mariadb", action="status", answer="running")
        .expect("logs", component="mariadb", lines=50, answer="started")
    )
    assert access.run(["systemctl", "is-active", "mariadb"]) == Result(0, b"active\n")
    failed = access.run(["false"])
    assert failed.exit_code == 3 and not failed.ok, "a failed command is a result, not an error"
    assert access.run(["echo", "hello"]).stdout == b"hello"
    access.put_file("/etc/mysql/conf.d/dba.cnf", b"[mariadb]\n", mode=0o644, owner="root")
    assert access.get_file("/etc/hostname") == b"db-1\n"
    assert access.service("mariadb", "status") == "running"
    assert access.logs("mariadb", lines=50) == "started"
    access.assert_done()
    assert [method for method, _ in access.calls] == [
        "run", "run", "run", "put_file", "get_file", "service", "logs"]


def test_only_the_named_arguments_are_compared_and_predicates_decide_theirs():
    access = FakeAccess().expect("run", argv=lambda argv: argv[0] == "mariadb", stdin=b"SELECT 1",
                                 answer=lambda call: Result(0, b"<resultset/>" if call["as_root"] else b""))
    assert access.run(["mariadb", "--batch", "--xml"], stdin=b"SELECT 1", as_root=True,
                      component="mariadb").stdout == b"<resultset/>"
    access.assert_done()


def test_a_call_not_scripted_fails_even_where_it_was_caught():
    access = FakeAccess().expect("run", argv=["true"])
    with pytest.raises(UnexpectedCall, match=r"expected run\(argv=\['true'\]\), but argv is \['false'\]"):
        access.run(["false"])
    try:
        access.get_file("/etc/hostname")
    except Exception:  # noqa: BLE001 - as code under test might
        pass
    with pytest.raises(AssertionError, match=r"argv is \['false'\].*the method is get_file.*not called: run"):
        access.assert_done()


def test_a_call_after_the_script_ran_out_fails():
    access = FakeAccess()
    with pytest.raises(UnexpectedCall, match=r"unexpected run\(argv=\['ls'\], as_root=False\): nothing more"):
        access.run(["ls"])


def test_a_stub_answers_a_polling_loop_however_often_it_asks():
    access = FakeAccess().stub("service", action="status", answer="stopped")
    access.expect("service", action="start")
    states = []
    for _ in range(3):
        states.append(access.service("mariadb", "status"))
    access.service("mariadb", "start")
    access.stub("service", action="status", answer="running")
    states.append(access.service("mariadb", "status"))
    assert states == ["stopped", "stopped", "stopped", "running"], "the later stub is tried first"
    access.assert_done()


def test_a_scripted_call_is_taken_before_a_stub():
    access = FakeAccess().stub("run", answer=1).expect("run", argv=["true"], answer=0)
    assert access.run(["true"]).ok
    assert access.run(["true"]).exit_code == 1
    access.assert_done()


def test_run_offline_and_exclusive_files_reach_the_implementation():
    access = (
        FakeAccess()
        .expect("run_offline", component="mariadb", argv=["chown", "-R", "mysql", "/var/lib/mysql"],
                as_root=True, stdin=None)
        .expect("put_file", path="/var/lib/mariadb-dba/lock", exclusive=True)
    )
    access.run_offline("mariadb", ["chown", "-R", "mysql", "/var/lib/mysql"], as_root=True)
    access.put_file("/var/lib/mariadb-dba/lock", b"{}", exclusive=True)
    access.assert_done()


def test_an_owner_may_be_named_by_number():
    access = FakeAccess().expect("put_file", owner="999:999")
    access.put_file("/var/lib/mysql/my.cnf", b"", owner="999:999")
    access.assert_done()


def test_a_scripted_error_is_raised():
    access = FakeAccess().expect("run", raises=NodeUnreachable("the node is gone"))
    with pytest.raises(NodeUnreachable, match="gone"):
        access.run(["true"])
    access.assert_done()


def test_unknown_methods_are_refused_when_scripted():
    with pytest.raises(ValueError, match="'copy' is not one of"):
        FakeAccess().expect("copy")


@pytest.mark.parametrize("call, message", [
    (lambda a: a.run("systemctl restart mariadb"), "never one string for a shell"),
    (lambda a: a.run([]), "non-empty list of strings"),
    (lambda a: a.run(["cat"], stdin="text"), "`stdin` is bytes"),
    (lambda a: a.run(["env"], env={"A": 1}), "string values"),
    (lambda a: a.run(["sleep", "9"], timeout=0), "positive number of seconds"),
    (lambda a: a.run(["sleep", "9"], timeout=True), "positive number of seconds"),
    (lambda a: a.run_offline("mariadb", ["cat"], stdin="text"), "`stdin` is bytes"),
    (lambda a: a.put_file("etc/my.cnf", b""), "absolute path"),
    (lambda a: a.put_file("/etc/my.cnf", "text"), "content is bytes"),
    (lambda a: a.put_file("/etc/my.cnf", b"", mode=0o10000), "no file mode"),
    (lambda a: a.put_file("/etc/my.cnf", b"", mode=True), "no file mode"),
    (lambda a: a.put_file("/etc/my.cnf", b"", owner="mysql:"), "`user` or `user:group`"),
    (lambda a: a.put_file("/etc/my.cnf", b"", owner="root; rm"), "`user` or `user:group`"),
    (lambda a: a.service("mariadb", "reload"), "one of start, stop, restart, kill, status"),
    (lambda a: a.logs("mariadb", lines=0), "positive number"),
    (lambda a: a.logs("mariadb", lines=True), "positive number"),
    (lambda a: a.define_service("MariaDB", ["mariadbd"]), "lowercase letters"),
    (lambda a: a.define_service("mariadb", "mariadbd --user=mysql"), "never one string for a shell"),
    (lambda a: a.define_service("mariadb", ["mariadbd"], user="mysql:mysql"), "a user name or number"),
])
def test_what_every_implementation_is_given_is_checked_before_it_runs(call, message):
    with pytest.raises(DbaError, match=message):
        call(FakeAccess())


def test_a_status_that_is_no_component_state_is_refused():
    access = FakeAccess().expect("service", action="status", answer="active")
    with pytest.raises(DbaError, match="answered as 'active', which is no component state"):
        access.service("mariadb", "status")


def test_what_an_implementation_does_not_offer_is_refused():
    access = FakeAccess(capabilities={CAP_SERVICE})
    with pytest.raises(NotOffered, match="`put_file` is not offered on the node `node-1`"):
        access.put_file("/etc/my.cnf", b"")
    with pytest.raises(NotOffered, match="`run_offline`"):
        access.run_offline("mariadb", ["ls"])

    class RunOnly(NodeAccess):
        def _run(self, argv, **kwargs):
            return Result(0, " ".join(argv).encode())

    plain = RunOnly({"name": "db-1"})
    with pytest.raises(NotOffered, match="`service`"):
        plain.start_at_boot("mariadb")
    assert plain.run(["echo", "hi"]).stdout == b"echo hi"
    with pytest.raises(NotOffered, match="`get_file` is not offered on the node `db-1`"):
        plain.get_file("/etc/hostname")


def test_access_closes_as_a_context_manager():
    with FakeAccess() as access:
        assert not access.closed
    assert access.closed


def test_start_streams_the_output_and_is_cancelled(tmp_path):
    seen = []
    access = (FakeAccess()
              .expect("start", argv=["apt-get", "install"], as_root=True,
                      answer=FakeCommand(chunks=[("stdout", b"a\n"), ("stderr", b"b\n")]))
              .expect("start", answer=FakeCommand(hang=True))
              .expect("start", answer=Result(2, b"out"))
              .expect("put_local_file", path="/var/lib/x", owner="root"))
    command = access.start(["apt-get", "install"], as_root=True, on_output=lambda s, d: seen.append((s, d)))
    state = command.wait()
    assert seen == [("stdout", b"a\n"), ("stderr", b"b\n")]
    assert set(state) == set(COMMAND_STATE_KEYS) and state["exit_code"] == 0 and state["stdout_bytes"] == 2
    hanging = access.start(["sleep", "60"], stdin=b"in")
    assert hanging.written == b"in" and hanging.stdin_closed
    assert hanging.wait(0.01) is None and hanging.poll()["running"]
    hanging.cancel()
    assert hanging.wait()["cancelled"]
    kept = access.start(["true"])
    assert kept.wait()["exit_code"] == 2 and kept.read_new()["stdout"] == b"out"
    local = tmp_path / "package.tar.gz"
    local.write_bytes(b"x" * 10)
    progress = []
    transfer = access.put_local_file(str(local), "/var/lib/x", owner="root",
                                     on_progress=lambda done, total: progress.append((done, total)))
    assert set(transfer.wait()) == set(TRANSFER_STATE_KEYS) and progress == [(10, 10)]
    access.assert_done()


@pytest.mark.parametrize("call, message", [
    (lambda a: a.start("ls -l"), "never one string"),
    (lambda a: a.start(["ls"], env={"A B": "1"}), "variable names"),
    (lambda a: a.start(["ls"], on_output="print"), "`on_output` is a function"),
    (lambda a: a.put_local_file("/no/such/file", "/tmp/x"), "is no file on this machine"),
    (lambda a: a.put_local_file(__file__, "tmp/x"), "absolute path"),
    (lambda a: a.put_local_file(__file__, "/tmp/x", owner="a b"), "An owner is"),
])
def test_the_streaming_calls_are_checked_for_every_implementation(call, message):
    with pytest.raises(DbaError, match=message):
        call(FakeAccess())


def test_streaming_not_offered_is_refused():
    access = FakeAccess(capabilities=())
    with pytest.raises(NotOffered, match="`start` is not offered"):
        access.start(["ls"])
    with pytest.raises(NotOffered, match="`put_local_file` is not offered"):
        access.put_local_file(__file__, "/tmp/x")
def test_a_service_is_defined_from_its_command():
    access = FakeAccess().expect("define_service", component="mariadb", argv=["/opt/mariadb/bin/mariadbd"],
                                 user="mysql", answer=True)
    assert access.define_service("mariadb", ["/opt/mariadb/bin/mariadbd"], user="mysql") is True
    access.assert_done()


def test_fake_nodes_hand_out_one_access_per_node_and_check_them_all():
    nodes = FakeNodes([fake_node("shop-local-db-1", group="db", index=1, set="main"), "shop-local-db-2"])
    assert nodes.nodes[0]["components"] == ["mariadb"] and nodes.nodes[1]["components"] == []
    first = nodes.access(nodes.nodes[0])
    assert first is nodes["shop-local-db-1"] and first.node is nodes.nodes[0]
    first.expect("service", component="mariadb", action="status", answer="running")
    nodes.stub("run", answer=0)
    assert nodes["shop-local-db-2"].run(["true"]).ok
    with pytest.raises(AssertionError, match="shop-local-db-1: not called: service"):
        nodes.assert_done()
    assert first.service("mariadb", "status") == "running"
    nodes.assert_done()


def test_a_server_listens_on_the_nodes_private_address():
    assert FakeAccess(fake_node("db-1", private_address="10.0.0.5")).listen_address() == "10.0.0.5"
