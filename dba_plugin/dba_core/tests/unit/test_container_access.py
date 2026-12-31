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

"""Tests for node access to a container node, against the engine of
:mod:`..fake_docker`."""

# cSpell:ignore mysqlsh MariaDB wsrep

import threading

import pytest

from dba_plugin.dba_core.lib.access.base import (
    COMMAND_STATE_KEYS, TRANSFER_STATE_KEYS, FileExists, FileMissing, NodeTimeout, NodeUnreachable, Result)
from dba_plugin.dba_core.lib.access.container import ContainerAccess, component_state
from dba_plugin.dba_core.lib.cluster import server
from dba_plugin.dba_core.lib.container import engine as engine_lib
from dba_plugin.dba_core.lib.container.engine import Endpoint, EngineClient
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.tests.fake_docker import FAKE_SOCKET, docker, frame  # noqa: F401 - the fixture

NODE = {"name": "shop-local-db-1", "labels": {}}
LABELS = {"dba_deployment": "dp-1", "dba_node": "shop-local-db-1"}


@pytest.fixture
def node(docker):
    docker.add_image("mariadb-dba-node:11.8.10-abc")
    docker.add_container("shop-local-db-1", image="mariadb-dba-node:11.8.10-abc")
    return ContainerAccess(NODE, EngineClient(Endpoint(f"unix://{FAKE_SOCKET}", "default")), LABELS)


def test_a_command_runs_in_the_node_container_or_a_components(docker, node):
    docker.add_container("shop-local-db-1-mariadb", image="mariadb-dba-node:11.8.10-abc")
    seen = []

    def commands(container, argv, stdin, user):
        seen.append((container["Name"], argv, stdin, user))
        return 0, b"<resultset/>", b""

    docker.commands = commands
    result = node.run(["mariadb", "--batch", "--xml"], stdin=b"SELECT 1", component="mariadb", as_root=True)
    assert (result.exit_code, result.stdout) == (0, b"<resultset/>") and result.seconds >= 0
    node.run(["hostname"])
    assert seen == [("/shop-local-db-1-mariadb", ["mariadb", "--batch", "--xml"], b"SELECT 1", "0"),
                    ("/shop-local-db-1", ["hostname"], None, None)]


def test_a_failed_command_is_a_result(node):
    failed = node.run(["false"])
    assert isinstance(failed, Result) and failed.exit_code == 1 and not failed.ok


def test_a_container_that_does_not_run_or_is_gone_is_unreachable(docker, node):
    with pytest.raises(NodeUnreachable, match="The container `shop-local-db-1-mariadb` of the node "
                                              "`shop-local-db-1` is gone"):
        node.run(["true"], component="mariadb")
    docker.by_name("shop-local-db-1")["State"]["Status"] = "exited"
    with pytest.raises(NodeUnreachable, match="does not run"):
        node.run(["true"])


def test_an_engine_that_does_not_answer_is_an_unreachable_node(node, monkeypatch):
    def refuse(*args, **kwargs):
        raise engine_lib.EngineUnreachable("The container engine at unix:///x cannot be reached.")

    monkeypatch.setattr(node.engine, "exec", refuse)
    with pytest.raises(NodeUnreachable, match="cannot be reached"):
        node.run(["true"])

    def slow(*args, **kwargs):
        raise engine_lib.EngineTimeout("The command did not end within 5 seconds.")

    monkeypatch.setattr(node.engine, "exec", slow)
    with pytest.raises(NodeTimeout, match="within 5 seconds"):
        node.run(["sleep", "60"], timeout=5)


def test_a_file_is_put_aside_then_moved_into_place(docker, node):
    node.put_file("/etc/mysql/dba.cnf", b"[mariadb]\n", mode=0o644, owner="mysql:mysql")
    files = docker.files("shop-local-db-1")
    assert list(files) == ["/etc/mysql/dba.cnf"], "nothing is left aside"
    assert files["/etc/mysql/dba.cnf"]["data"] == b"[mariadb]\n" and files["/etc/mysql/dba.cnf"]["mode"] == 0o644
    assert files["/etc/mysql/dba.cnf"]["owner"] == "mysql:mysql"
    node.put_file("/etc/mysql/dba.cnf", b"[mariadb]\nport=3306\n")
    assert files["/etc/mysql/dba.cnf"]["data"].endswith(b"port=3306\n")
    assert node.get_file("/etc/mysql/dba.cnf") == b"[mariadb]\nport=3306\n"


def test_an_exclusive_file_is_created_once(docker, node):
    node.put_file("/var/lib/mariadb-dba/lock", b"holder: anna", exclusive=True)
    with pytest.raises(FileExists, match="/var/lib/mariadb-dba/lock exists on `shop-local-db-1`"):
        node.put_file("/var/lib/mariadb-dba/lock", b"holder: ben", exclusive=True)
    files = docker.files("shop-local-db-1")
    assert list(files) == ["/var/lib/mariadb-dba/lock"] and files["/var/lib/mariadb-dba/lock"]["data"] == \
        b"holder: anna", "the second writer leaves nothing"


def test_an_owner_the_node_does_not_know_is_refused(docker, node):
    with pytest.raises(DbaError, match="cannot be given to nobody-here on `shop-local-db-1`: chown: invalid user"):
        node.put_file("/etc/x.cnf", b"x", owner="nobody-here")
    assert docker.files("shop-local-db-1") == {}


def test_a_file_goes_into_a_stopped_container_as_it_is(docker, node):
    docker.by_name("shop-local-db-1")["State"]["Status"] = "exited"
    node.put_file("/etc/x.cnf", b"x", mode=0o640, owner="999:999")
    assert docker.files("shop-local-db-1")["/etc/x.cnf"] == {"data": b"x", "mode": 0o640, "uid": 999, "gid": 999}
    with pytest.raises(FileExists):
        node.put_file("/etc/x.cnf", b"y", exclusive=True)
    with pytest.raises(DbaError, match="the owner of /etc/y.cnf must be given by number"):
        node.put_file("/etc/y.cnf", b"y", owner="mysql")


def test_a_missing_folder_or_file_is_said_so(node):
    with pytest.raises(DbaError, match="The folder /missing does not exist in `shop-local-db-1`"):
        node.put_file("/missing/x", b"x")
    with pytest.raises(FileMissing, match="There is no file /etc/none in `shop-local-db-1`"):
        node.get_file("/etc/none")


def test_a_components_service_is_its_container(docker, node):
    assert node.service("mariadb", "status") == "missing"
    with pytest.raises(DbaError, match="`mariadb` has no container on `shop-local-db-1`; deploy creates it"):
        node.service("mariadb", "start")
    docker.add_container("shop-local-db-1-mariadb", state="created")
    assert node.service("mariadb", "status") == "stopped"
    assert node.service("mariadb", "start") == "started"
    assert node.service("mariadb", "status") == "running"
    assert node.service("mariadb", "kill") == "killed"
    assert node.service("mariadb", "status") == "failed", "killed is an exit with an error"
    assert node.service("mariadb", "restart") == "restarted"
    assert node.service("mariadb", "stop") == "stopped"
    assert node.service("mariadb", "status") == "stopped"


@pytest.mark.parametrize("state, exit_code, expected", [
    ("running", 0, "running"), ("created", 0, "stopped"), ("paused", 0, "stopped"), ("exited", 0, "stopped"),
    ("exited", 143, "stopped"),
    ("exited", 1, "failed"), ("dead", 0, "failed"), ("restarting", 0, "failed"), ("removing", 0, "unknown"),
])
def test_component_states(state, exit_code, expected):
    assert component_state({"State": {"Status": state, "ExitCode": exit_code}}) == expected


def test_the_logs_are_the_containers_output(docker, node):
    docker.by_name("shop-local-db-1")["logs"] = [(1, b"out\n"), (2, b"[Note] mariadbd: ready\n")]
    assert node.logs(None, lines=10) == "out\n[Note] mariadbd: ready\n"
    assert [r["params"].get("tail") for r in docker.requests if r["path"].endswith("/logs")] == ["10"]


def test_an_offline_command_runs_beside_the_stopped_component_on_its_volumes(docker, node):
    docker.add_container("shop-local-db-1-mariadb", image="mariadb-dba-node:11.8.10-abc", state="exited")
    seen = []

    def commands(container, argv, stdin, user):
        seen.append(dict(container))
        return 0, b"WSREP: Recovered position: 4c1f:1042\n", b""

    docker.commands = commands
    result = node.run_offline("mariadb", ["mariadbd", "--wsrep-recover"], as_root=True)
    assert result.ok and b"Recovered position" in result.stdout
    [one_off] = seen
    assert one_off["Name"].startswith("/shop-local-db-1-mariadb-offline-")
    assert one_off["Config"]["Image"] == "mariadb-dba-node:11.8.10-abc" and one_off["Config"]["User"] == "0"
    assert one_off["HostConfig"]["VolumesFrom"] == ["shop-local-db-1-mariadb"]
    assert one_off["HostConfig"]["NetworkMode"] == "none"
    assert one_off["Config"]["Labels"] == {**LABELS, "dba_component": "mariadb", "dba_offline": "true"}
    assert [c["Name"] for c in docker.containers.values()] == ["/shop-local-db-1", "/shop-local-db-1-mariadb"], \
        "the one-off container is gone"


def test_an_offline_command_needs_the_component_stopped(docker, node):
    docker.add_container("shop-local-db-1-mariadb", image="mariadb-dba-node:11.8.10-abc")
    with pytest.raises(DbaError, match="`mariadb` runs on `shop-local-db-1`: stop it before"):
        node.run_offline("mariadb", ["mariadbd", "--wsrep-recover"])


def test_an_offline_command_is_given_the_components_configuration(docker, node):
    component = docker.add_container("shop-local-db-1-mariadb", image="mariadb-dba-node:11.8.10-abc", state="exited")
    component["files"]["/etc/my.cnf"] = {"data": b"[mariadb]\nserver_id=10\n", "mode": 0o644, "uid": 0, "gid": 0}
    seen = []
    docker.commands = lambda container, argv, stdin, user: seen.append(dict(container["files"])) or (0, b"", b"")
    node.run_offline("mariadb", ["mariadbd", "--wsrep-recover"])
    assert seen[0]["/etc/my.cnf"]["data"] == b"[mariadb]\nserver_id=10\n"


def test_a_service_is_the_components_container_in_the_nodes_namespace(docker, node):
    assert node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd"], user="mysql") is True
    component = docker.by_name("shop-local-db-1-mariadb")
    node_id = docker.by_name("shop-local-db-1")["Id"]
    assert component["State"]["Status"] == "created", "defined, not started"
    assert component["Config"]["Image"] == "mariadb-dba-node:11.8.10-abc"
    assert component["Config"]["Cmd"] == ["/opt/mariadb/bin/mariadbd"] and component["Config"]["User"] == "mysql"
    assert component["Config"]["Labels"] == {**LABELS, "dba_component": "mariadb"}
    assert component["HostConfig"]["NetworkMode"] == f"container:{node_id}"
    assert component["HostConfig"]["VolumesFrom"] == ["shop-local-db-1"]
    assert component["HostConfig"]["RestartPolicy"] == {"Name": "unless-stopped"}

    assert node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd"], user="mysql") is False, "as defined"
    assert docker.by_name("shop-local-db-1-mariadb")["Id"] == component["Id"]
    node.service("mariadb", "stop")
    assert node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd", "--verbose"], user="mysql") is True
    again = docker.by_name("shop-local-db-1-mariadb")
    assert again["Id"] != component["Id"] and again["Config"]["Cmd"][-1] == "--verbose", "stopped: made again"


@pytest.mark.parametrize("action", ["restart", "stop then start"])
def test_a_running_service_defined_otherwise_runs_on_until_its_next_start(docker, node, action):
    node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd"], user="mysql")
    node.service("mariadb", "start")
    before = docker.by_name("shop-local-db-1-mariadb")
    assert node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd", "--verbose"], user="mysql") is True
    kept = docker.by_name("shop-local-db-1-mariadb")
    assert kept["Id"] == before["Id"] and kept["State"]["Status"] == "running", "a running member is not stopped"
    assert kept["Config"]["Cmd"] == ["/opt/mariadb/bin/mariadbd"]
    node.put_file(server.CONFIG_FILE, b"[mariadbd]\nport=3306\n", component="mariadb")

    if action == "restart":
        node.service("mariadb", "restart")
    else:
        node.service("mariadb", "stop")
        node.service("mariadb", "start")
    made = docker.by_name("shop-local-db-1-mariadb")
    assert made["Id"] != before["Id"] and made["Config"]["Cmd"][-1] == "--verbose", "made at its next start"
    assert made["State"]["Status"] == "running"
    assert node.get_file(server.CONFIG_FILE, component="mariadb") == b"[mariadbd]\nport=3306\n", "carried over"
    node.service("mariadb", "restart")
    assert docker.by_name("shop-local-db-1-mariadb")["Id"] == made["Id"], "nothing waits any more"


def test_a_running_service_defined_back_as_it_runs_is_kept(docker, node):
    node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd"], user="mysql")
    node.service("mariadb", "start")
    before = docker.by_name("shop-local-db-1-mariadb")["Id"]
    assert node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd", "--verbose"], user="mysql") is True
    assert node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd"], user="mysql") is False
    node.service("mariadb", "restart")
    assert docker.by_name("shop-local-db-1-mariadb")["Id"] == before


@pytest.mark.parametrize("running", [False, True], ids=["stopped", "running: it lost its network"])
def test_a_service_joined_to_a_replaced_node_container_is_made_again(docker, node, running):
    node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd"], user="mysql")
    if running:
        node.service("mariadb", "start")
    before = docker.by_name("shop-local-db-1-mariadb")["Id"]
    del docker.containers[docker.by_name("shop-local-db-1")["Id"]]
    docker.add_container("shop-local-db-1", image="mariadb-dba-node:11.8.10-abc")
    assert node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd"], user="mysql") is True
    assert docker.by_name("shop-local-db-1-mariadb")["Id"] != before


def test_a_service_needs_its_node_container(docker, node):
    del docker.containers[docker.by_name("shop-local-db-1")["Id"]]
    with pytest.raises(NodeUnreachable, match="has no container"):
        node.define_service("mariadb", ["/opt/mariadb/bin/mariadbd"])


def test_without_a_components_container_the_offline_command_takes_the_node_containers_volumes(docker, node):
    # the node container runs - it always does - and holds no server
    seen = []
    docker.commands = lambda container, argv, stdin, user: seen.append(container["HostConfig"]) or (0, b"", b"")
    node.run_offline("mariadb", ["true"])
    assert seen[0]["VolumesFrom"] == ["shop-local-db-1"]


def test_a_container_nodes_server_listens_on_every_address_of_its_namespace(node):
    assert node.listen_address() == "0.0.0.0"
# --- Streaming --------------------------------------------------------------------------


def test_a_started_command_streams_its_output_without_the_process_number(docker, node):
    docker.commands = lambda container, argv, stdin, user: (0, [b"one\n", b"two\n"], b"warn\n") \
        if argv == ["mariadb-backup", "--backup"] else None
    seen = []
    command = node.start(["mariadb-backup", "--backup"], as_root=True,
                         on_output=lambda stream, data: seen.append((stream, data)))
    state = command.wait(5)
    assert sorted(seen) == [("stderr", b"warn\n"), ("stdout", b"one\n"), ("stdout", b"two\n")]
    assert tuple(state) == COMMAND_STATE_KEYS
    assert (state["running"], state["exit_code"], state["exit_signal"], state["cancelled"]) == (False, 0, None, False)
    assert (state["stdout_bytes"], state["stderr_bytes"]) == (8, 5) and state["last_output_at"] >= 0
    [started] = [r for r in docker.requests if r["path"].endswith("/exec")]
    assert started["json"]["Cmd"][:6] == ["setsid", "-w", "sh", "-c", 'echo "dba-pid:$$" >&2; exec "$@"', "sh"]
    assert started["json"]["User"] == "0"


def test_without_on_output_the_output_is_read_as_it_comes(docker, node):
    command = node.start(["cat"])
    assert command.read_new(0.05) == {"stdout": b"", "stderr": b"", "eof": False}
    assert command.poll()["running"]
    command.write(b"password\n")
    command.close_stdin()
    assert command.wait(5)["exit_code"] == 0
    assert command.read_new() == {"stdout": b"password\n", "stderr": b"", "eof": True}


def test_input_given_up_front_is_written_and_closed(docker, node):
    command = node.start(["cat"], stdin=b"secret")
    assert command.wait(5)["exit_code"] == 0
    assert command.read_new()["stdout"] == b"secret"


def test_a_failing_command_ends_with_its_code(node):
    command = node.start(["no-such-program"])
    state = command.wait(5)
    assert state["exit_code"] == 127 and command.read_new()["stderr"] == b"no-such-program: not found\n"


def test_wait_returns_none_when_the_time_passed(node):
    command = node.start(["sleep", "infinity"])
    assert command.wait(0.1) is None
    command.cancel()
    assert command.wait(5)["running"] is False


def test_cancel_kills_the_process_group_and_the_waiting_thread_returns(docker, node):
    command = node.start(["sleep", "infinity"])
    states = []
    waiting = threading.Thread(target=lambda: states.append(command.wait()))
    waiting.start()
    command.cancel()
    waiting.join(5)
    assert not waiting.is_alive()
    [state] = states
    assert (state["running"], state["cancelled"], state["exit_signal"], state["exit_code"]) == (False, True, "KILL",
                                                                                                 None)
    [process] = docker.processes.values()
    assert process["argv"] == ["sleep", "infinity"] and process["killed"]


def test_cancelling_an_ended_command_changes_nothing(node):
    command = node.start(["true"])
    command.wait(5)
    command.cancel()
    assert command.poll()["cancelled"] is False


def test_a_command_in_a_container_that_does_not_run_is_unreachable(docker, node):
    docker.by_name("shop-local-db-1")["State"]["Status"] = "exited"
    with pytest.raises(NodeUnreachable, match="does not run"):
        node.start(["true"])


def test_a_local_file_is_streamed_aside_then_moved_into_place(docker, node, tmp_path):
    local = tmp_path / "server.tar.gz"
    local.write_bytes(b"x" * 3000)
    progress = []
    transfer = node.put_local_file(str(local), "/opt/mariadb-dba/server.tar.gz", mode=0o640, owner="mysql:mysql",
                                   on_progress=lambda done, total: progress.append((done, total)))
    state = transfer.wait(5)
    assert tuple(state) == TRANSFER_STATE_KEYS
    assert (state["state"], state["bytes_done"], state["bytes_total"], state["error"]) == ("done", 3000, 3000, None)
    assert progress[-1] == (3000, 3000)
    files = docker.files("shop-local-db-1")
    assert list(files) == ["/opt/mariadb-dba/server.tar.gz"], "nothing is left aside"
    placed = files["/opt/mariadb-dba/server.tar.gz"]
    assert (placed["data"], placed["mode"], placed["owner"]) == (b"x" * 3000, 0o640, "mysql:mysql")


def test_an_exclusive_local_file_is_created_once(docker, node, tmp_path):
    local = tmp_path / "lock"
    local.write_bytes(b"holder: anna")
    assert node.put_local_file(str(local), "/var/lib/mariadb-dba/lock", exclusive=True).wait(5)["state"] == "done"
    local.write_bytes(b"holder: ben")
    with pytest.raises(FileExists, match="exists on `shop-local-db-1`"):
        node.put_local_file(str(local), "/var/lib/mariadb-dba/lock", exclusive=True).wait(5)
    assert docker.files("shop-local-db-1") == {"/var/lib/mariadb-dba/lock": {
        "data": b"holder: anna", "mode": 0o600, "uid": 0, "gid": 0}}


def test_a_cancelled_copy_leaves_nothing(docker, node, tmp_path, monkeypatch):
    local = tmp_path / "big"
    local.write_bytes(b"y" * 5000)
    streamed, midway, cancelled = engine_lib.streamed_file_tar, threading.Event(), threading.Event()

    def held(name, path, mode, on_chunk):
        # held where the file is read: the mock transport reads all of a request before the fake engine sees it
        def chunk_read(done):
            if done == 2000:
                midway.set()
                cancelled.wait(10)
            on_chunk(done)
        return streamed(name, path, mode, chunk_read, chunk_size=1000)

    monkeypatch.setattr(engine_lib, "streamed_file_tar", held)
    transfer = node.put_local_file(str(local), "/opt/big")
    assert midway.wait(5)
    transfer.cancel()
    cancelled.set()
    state = transfer.wait(5)
    assert state["state"] == "cancelled" and state["bytes_done"] == 1000
    assert docker.files("shop-local-db-1") == {}


def test_a_failed_copy_says_why_and_leaves_nothing(docker, node, tmp_path):
    local = tmp_path / "x"
    local.write_bytes(b"x")
    transfer = node.put_local_file(str(local), "/missing/x")
    with pytest.raises(DbaError, match="The folder /missing does not exist"):
        transfer.wait(5)
    assert transfer.poll()["state"] == "failed" and "/missing" in transfer.poll()["error"]


def test_a_local_file_needs_the_container_running(docker, node, tmp_path):
    local = tmp_path / "x"
    local.write_bytes(b"x")
    docker.by_name("shop-local-db-1")["State"]["Status"] = "exited"
    with pytest.raises(DbaError, match="does not run on `shop-local-db-1`: start it"):
        node.put_local_file(str(local), "/etc/x")


def test_a_cancel_that_cannot_kill_says_so(node, monkeypatch):
    command = node.start(["sleep", "infinity"])
    real = node._exec
    monkeypatch.setattr(node, "_exec", lambda container, argv, **kw: Result(1, b"", b"kill: not permitted\n", 0)
                        if argv[:2] == ["sh", "-c"] else real(container, argv, **kw))
    with pytest.raises(DbaError, match="cannot be cancelled: kill: not permitted"):
        command.cancel()
    monkeypatch.undo()
    command.cancel()
    assert command.wait(5)["cancelled"]
