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

"""Tests for SshAccess, the node lock over SFTP and the VM install step,
against a fake of the shell's SSH session (tests/fake_ssh.py) and FakeAccess."""

# cSpell:ignore MariaDB sudoers mysqlsh

import hashlib
import os
import subprocess
import threading

import pytest

from dba_plugin.dba_core.lib import lock_file, vm_install
from dba_plugin.dba_core.lib.access import node_lock
from dba_plugin.dba_core.lib.access.base import FileExists, FileMissing, NodeTimeout, NodeUnreachable, Result
from dba_plugin.dba_core.lib.access import host_keys
from dba_plugin.dba_core.lib.cluster import server
from dba_plugin.dba_core.lib.access.fake import FakeAccess, FakeCommand, FakeTransfer
from dba_plugin.dba_core.lib.access.ssh import (_KILL, _START, _STOP, STAGING_DIR, AuthenticationFailed, HostKeyChanged,
                                                SshAccess,
                                                find_key_file, jump_name, service_state)
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.tests.fixtures import add_garbd
from dba_plugin.dba_core.tests.fake_ssh import FakeShell, ShellError

NODE = {"name": "shop-test-db-1", "public_address": "203.0.113.7", "private_address": "10.0.0.2"}


def _commands(answers=None):
    """Answers commands by their first word that is not sudo's; records nothing itself."""
    answers = answers or {}

    def answer(argv, options):
        words = argv[3:] if argv[:3] == ["sudo", "-n", "--"] else argv
        if words[:2] == ["env", "--"]:
            words = [word for word in words[2:] if "=" not in word]
        for key, value in answers.items():
            if " ".join(words).startswith(key):
                return value(argv, options) if callable(value) else value
        return (0, b"", b"")
    return answer


def _access(tmp_path, answers=None, **kwargs):
    shell = FakeShell(str(tmp_path), _commands(answers))
    return SshAccess(NODE, user="dba", open_session=shell, **kwargs), shell


# --- The session ------------------------------------------------------------------------


def test_the_first_contact_accepts_the_host_key_and_later_sessions_require_it(tmp_path):
    access, shell = _access(tmp_path, jump={"host": "bastion.example", "user": "jump"})
    assert access.connect() == "SHA256:node" and access.host_key_is_new
    options = shell.sessions[0].options
    assert options["acceptNewHostKey"] and "hostKey" not in options and "keyFile" not in options, \
        "without a key file the agent's keys log in"
    assert (options["host"], options["user"]) == ("203.0.113.7", "dba")
    assert options["jump"] == {"host": "bastion.example", "port": 22, "user": "jump", "acceptNewHostKey": True}
    assert access.jump_host_key == "SHA256:jump"
    shell.sessions[0].close()  # the connection is gone: the next call opens another
    with pytest.raises(NodeUnreachable):
        access.run(["true"])
    access.run(["true"])
    assert shell.sessions[1].options["hostKey"] == "SHA256:node"
    assert shell.sessions[1].options["jump"]["hostKey"] == "SHA256:jump"
    access.close()
    assert shell.sessions[1].closed


def test_a_kept_host_key_is_required(tmp_path):
    access, shell = _access(tmp_path, host_key="SHA256:kept", key_file="/home/anna/.ssh/id_ed25519")
    access.connect()
    assert not access.host_key_is_new
    assert shell.sessions[0].options["hostKey"] == "SHA256:kept"
    assert "acceptNewHostKey" not in shell.sessions[0].options
    assert shell.sessions[0].options["keyFile"] == "/home/anna/.ssh/id_ed25519"


@pytest.mark.parametrize("code, error", [
    (54600, NodeUnreachable), (54601, NodeUnreachable), (54602, AuthenticationFailed),
    (54603, HostKeyChanged),
])
def test_connect_errors_are_node_access_errors(tmp_path, code, error):
    access, shell = _access(tmp_path, host_key="SHA256:kept")
    shell.refuse("dba", code)
    with pytest.raises(error, match="shop-test-db-1"):
        access.run(["true"])


def test_without_the_admin_user_the_login_user_creates_it(tmp_path):
    keys = ["ssh-ed25519 AAAA anna@example.com", "ssh-ed25519 BBBB ben@example.com"]
    access, shell = _access(tmp_path, bootstrap_user="root", public_keys=keys)
    shell.refuse("dba", 54602)
    access.run(["true"])
    root, dba = shell.sessions
    assert root.options["user"] == "root" and root.closed
    argv, options = root.ran[0]
    assert argv[:2] == ["sh", "-c"] and argv[-1] == "dba" and "NOPASSWD" in argv[2] and "visudo" in argv[2]
    assert options["stdin"] == "\n".join(keys).encode(), "the keys go on stdin"
    assert dba.options["user"] == "dba" and dba.options["hostKey"] == "SHA256:node", \
        "the admin user's session requires the key the first one accepted"


def test_the_bootstrap_gives_the_node_a_host_key_made_here(tmp_path):
    made, met = [], []
    access, shell = _access(tmp_path, bootstrap_user="root", public_keys=["ssh-ed25519 AAAA anna@example.com"],
                            on_host_key=lambda host, key: met.append(key), on_host_key_made=made.append)
    shell.refuse("dba", 54602)
    access.run(["true"])
    root, dba = shell.sessions
    assert root.options["acceptNewHostKey"] and met == [], "the new node's own key is taken this once, never kept"
    [public] = made
    (_, _), (argv, options) = root.ran[:2]
    assert argv[:2] == ["sh", "-c"] and "ssh_host_ed25519_key" in argv[2] and argv[-1] == public
    assert options["stdin"].startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----"), "the private key goes on stdin"
    assert options["stdin"].decode() not in " ".join(argv)
    assert dba.options["hostKey"] == host_keys.fingerprint(public) and "acceptNewHostKey" not in dba.options, \
        "the admin user's session requires the key made"


def test_a_failed_host_key_install_says_why(tmp_path):
    shell = FakeShell(str(tmp_path), _commands({"sh -c set -eu\numask": (1, b"", b"read-only file system")}))
    shell.refuse("dba", 54602)
    access = SshAccess(NODE, user="dba", open_session=shell, bootstrap_user="root", public_keys=["k"],
                       on_host_key_made=lambda key: None)
    made = []
    access._on_host_key_made = made.append
    with pytest.raises(DbaError, match="host key of `shop-test-db-1` could not be installed: read-only"):
        access.connect()
    assert shell.sessions[0].closed and made == [], "a key the node may not serve is not kept"


def test_a_host_key_the_user_data_carried_is_replaced_over_the_checked_session(tmp_path):
    made = []
    access, shell = _access(tmp_path, {"sh -c set -eu\ndata=": (0, b"exposed\n", b"")}, host_key="SHA256:made",
                            on_host_key_made=made.append)
    assert access.replace_exposed_host_key() is True
    [session] = shell.sessions
    assert session.options["hostKey"] == "SHA256:made", "the session the made key checked"
    (check, _), (install, options) = session.ran
    assert check[:3] == ["sudo", "-n", "--"] and "user-data.txt" in check[-1]
    [public] = made
    assert "ssh_host_ed25519_key" in install[5] and install[-1] == public
    assert options["stdin"].startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----") and b"PRIVATE" not in " ".join(
        install).encode(), "the private key goes on stdin only"
    assert access.host_key == host_keys.fingerprint(public), "the new key is required from now on"


@pytest.mark.parametrize("answers, kwargs", [
    ({"sh -c set -eu\ndata=": (0, b"own\n", b"")}, {"host_key": "SHA256:own"}),
    ({}, {"host_key": "SHA256:made", "on_host_key_made": None}),
    ({}, {"host_key": None}),
], ids=["its own key", "nothing keeps a new one", "no key kept for it"])
def test_a_host_key_is_replaced_only_where_the_user_data_carried_it(tmp_path, answers, kwargs):
    made = []
    kwargs = {"on_host_key_made": made.append, **kwargs}
    access, shell = _access(tmp_path, answers, **kwargs)
    access.connect()
    assert access.replace_exposed_host_key() is False and made == []
    assert all("ssh_host_ed25519_key.dba" not in " ".join(argv) for argv, _ in shell.sessions[0].ran)


def test_a_failed_host_key_replacement_keeps_nothing(tmp_path):
    made = []
    access, _ = _access(tmp_path, {"sh -c set -eu\ndata=": (0, b"exposed", b""),
                                   "sh -c set -eu\numask": (1, b"", b"read-only file system")},
                        host_key="SHA256:made", on_host_key_made=made.append)
    with pytest.raises(DbaError, match="Replacing the host key failed on `shop-test-db-1`: read-only"):
        access.replace_exposed_host_key()
    assert made == [] and access.host_key == "SHA256:made", "the key the node still serves stays required"


@pytest.mark.parametrize("user_data, expected", [
    ("#cloud-config\n{{\"ssh_keys\": {{\"ed25519_public\": \"{public}\"}}}}\n", b"exposed"),
    ("#cloud-config\n{{\"users\": []}}\n", b"own"),
    (None, b"own"),
], ids=["the user data's key", "a key of its own", "no user data"])
def test_the_check_finds_the_key_the_user_data_carried(tmp_path, user_data, expected):
    from dba_plugin.dba_core.lib.access import ssh

    pair = host_keys.new_pair()
    (tmp_path / "key.pub").write_text(pair.public + "\n")
    if user_data is not None:
        (tmp_path / "user-data.txt").write_text(user_data.format(public=pair.public))
    script = (ssh._EXPOSED_HOST_KEY.replace("/var/lib/cloud/instance/user-data.txt", str(tmp_path / "user-data.txt"))
              .replace("/etc/ssh/ssh_host_ed25519_key.pub", str(tmp_path / "key.pub")))
    assert script.count(str(tmp_path)) == 2
    assert subprocess.run(["sh", "-c", script], capture_output=True, check=True).stdout.strip() == expected


def test_host_keys_met_first_are_handed_to_the_caller(tmp_path):
    kept = []
    access, shell = _access(tmp_path, jump={"host": "bastion.example", "port": 2222, "user": "jump"},
                            on_host_key=lambda host, key: kept.append((host, key)))
    access.connect()
    assert kept == [("bastion.example:2222", "SHA256:jump"), (None, "SHA256:node")]
    shell.sessions[0].close()
    with pytest.raises(NodeUnreachable):
        access.run(["true"])
    access.run(["true"])
    assert len(kept) == 2, "a key is handed over once, and required since"
    known, _ = _access(tmp_path, host_key="SHA256:kept", jump={"host": "b", "host_key": "SHA256:j"},
                       on_host_key=lambda host, key: kept.append((host, key)))
    known.connect()
    assert len(kept) == 2, "kept keys are not handed over again"


def test_a_key_the_caller_refuses_closes_the_session_unused(tmp_path):
    def refuse(host, key):
        raise HostKeyChanged("another key is kept")
    access, shell = _access(tmp_path, on_host_key=refuse)
    with pytest.raises(HostKeyChanged):
        access.connect()
    assert shell.sessions[0].closed and not shell.sessions[0].ran and access.host_key is None


def test_a_changed_host_key_says_how_to_forget_it(tmp_path):
    access, shell = _access(tmp_path, host_key="SHA256:kept")
    shell.refuse("dba", 54603)
    with pytest.raises(HostKeyChanged, match="nothing was sent to it.*`forget_host_keys`"):
        access.connect()


def test_a_failed_admin_user_creation_says_why(tmp_path):
    shell = FakeShell(str(tmp_path), _commands({"sh -c": (1, b"", b"apt-get: no network")}))
    shell.refuse("dba", 54602)
    access = SshAccess(NODE, user="dba", open_session=shell, bootstrap_user="root", public_keys=["k"])
    with pytest.raises(DbaError, match="could not be created on `shop-test-db-1`: apt-get: no network"):
        access.connect()


# --- Commands ---------------------------------------------------------------------------


def test_commands_as_root_go_through_sudo_with_their_environment_behind_it(tmp_path):
    access, shell = _access(tmp_path, {"mariadb": (3, b"out", b"err")})
    result = access.run(["mariadb", "--batch"], stdin=b"SELECT 1", env={"A": "1"}, timeout=5, as_root=True)
    assert (result.exit_code, result.stdout, result.stderr) == (3, b"out", b"err")
    argv, options = shell.sessions[0].ran[-1]
    assert argv == ["sudo", "-n", "--", "env", "--", "A=1", "mariadb", "--batch"]
    assert options == {"stdin": b"SELECT 1", "timeout": 5}
    access.run(["ls"], env={"A": "1"})
    assert shell.sessions[0].ran[-1] == (["ls"], {"env": {"A": "1"}})


def test_root_needs_no_sudo(tmp_path):
    shell = FakeShell(str(tmp_path))
    access = SshAccess(NODE, user="root", open_session=shell)
    access.run(["id"], as_root=True)
    assert shell.sessions[0].ran[-1][0] == ["id"]


def test_command_errors(tmp_path):
    def fail(code):
        def raises(argv, options):
            raise ShellError(code, "boom")
        return raises
    access, _ = _access(tmp_path, {"slow": fail(54605), "gone": fail(54604)})
    with pytest.raises(NodeTimeout):
        access.run(["slow"], timeout=1)
    with pytest.raises(NodeUnreachable, match="had an effect is unknown"):
        access.run(["gone"])


def test_start_streams_and_converts_the_state(tmp_path):
    access, shell = _access(tmp_path, {"apt-get": (0, b"done\n", b"")})
    seen = []
    command = access.start(["apt-get", "install"], stdin=b"y\n", as_root=True,
                           on_output=lambda stream, data: seen.append((stream, data)))
    started = shell.sessions[0].started[0]
    assert started.argv[:3] == ["sudo", "-n", "--"] and started.written == b"y\n" and started.stdin_closed
    state = command.wait()
    assert seen == [("stdout", b"done\n")]
    assert state["exit_code"] == 0 and state["last_output_at"] == 0.05 and state["stdout_bytes"] == 0
    command.cancel()
    assert started.cancelled


def test_a_monitoring_program_started_again_after_each_error_reads_failed(tmp_path):
    show = b"LoadState=loaded\nActiveState=activating\nSubState=auto-restart\n"
    access, _ = _access(tmp_path, {"systemctl show": (0, show, b"")})
    assert access.service("agent_mariadb", "status") == "failed"
    assert access.service("mariadb", "status") == "unknown", "a crashed server comes back"


def test_run_offline_refuses_while_the_component_runs(tmp_path):
    states = iter([b"LoadState=loaded\nActiveState=active\n", b"LoadState=loaded\nActiveState=inactive\n"])
    access, shell = _access(tmp_path, {"systemctl show": lambda argv, options: (0, next(states), b""),
                                       "/opt/mariadb-dba": (0, b"recovered", b"")})
    with pytest.raises(DbaError, match="`mariadb` runs on `shop-test-db-1`"):
        access.run_offline("mariadb", ["/opt/mariadb-dba/server/current/bin/mariadbd", "--wsrep-recover"])
    assert access.run_offline("mariadb", ["/opt/mariadb-dba/server/current/bin/mariadbd"]).stdout == b"recovered"


# --- Files ------------------------------------------------------------------------------


def test_put_file_writes_over_sftp_where_the_login_user_may(tmp_path):
    access, _ = _access(tmp_path)
    (tmp_path / "srv").mkdir()
    access.put_file("/srv/a.cnf", b"[mariadb]\n", mode=0o640)
    assert (tmp_path / "srv" / "a.cnf").read_bytes() == b"[mariadb]\n"
    assert (tmp_path / "srv" / "a.cnf").stat().st_mode & 0o777 == 0o640
    with pytest.raises(FileExists):
        access.put_file("/srv/a.cnf", b"x", exclusive=True)
    assert access.get_file("/srv/a.cnf") == b"[mariadb]\n"
    with pytest.raises(FileMissing):
        access.get_file("/srv/none")


def test_put_file_goes_through_root_for_another_owner_or_a_root_folder(tmp_path):
    placed = []

    def place(argv, options):
        placed.append(argv)
        return (17, b"", b"") if argv[-1] == "exclusive" else (0, b"", b"")
    access, shell = _access(tmp_path, {"sh -c set -eu\nstaged": place})
    (tmp_path / STAGING_DIR.lstrip("/")).mkdir(parents=True)
    access.put_file("/srv/my.cnf", b"x", mode=0o644, owner="mysql:mysql")
    access.put_file("/etc/mariadb-dba/my.cnf", b"y", mode=0o644)  # permission denied over SFTP
    with pytest.raises(FileExists):
        access.put_file("/etc/x", b"z", owner="root", exclusive=True)
    ran = [argv for argv, _ in shell.sessions[0].ran]
    assert ran[0][:3] == ["sudo", "-n", "--"] and ran[0][3:6] == ["install", "-d", "-m"], \
        "the work folder is created once"
    assert sum(1 for argv in ran if "install" in argv) == 1
    first, second, third = placed
    assert first[-4:] == ["/srv/my.cnf", "0644", "mysql:mysql", "replace"]
    assert first[-5].startswith(STAGING_DIR + "/")
    assert second[-4:] == ["/etc/mariadb-dba/my.cnf", "0644", "dba", "replace"], "the login user's by default"
    assert third[-4:] == ["/etc/x", "0600", "root", "exclusive"]


def test_get_file_reads_as_root_where_the_login_user_may_not(tmp_path):
    access, _ = _access(tmp_path, {"cat -- /etc/shadow": (0, b"secret", b""),
                                   "cat -- /etc/none": (1, b"", b"cat: /etc/none: No such file or directory")})
    assert access.get_file("/etc/shadow") == b"secret"
    with pytest.raises(FileMissing, match="No such file"):
        access.get_file("/etc/none")


def test_put_local_file_copies_with_progress_and_places_it_as_root(tmp_path):
    local = tmp_path / "package.tar.gz"
    local.write_bytes(b"p" * 100)
    node = tmp_path / "node"
    (node / "var/lib/mariadb-dba/packages").mkdir(parents=True)
    (node / STAGING_DIR.lstrip("/")).mkdir(parents=True, exist_ok=True)
    placed = []
    access, _ = _access(node, {"test -w /srv": (1, b"", b""),
                               "sh -c set -eu\nstaged": lambda argv, options: (placed.append(argv), (0, b"", b""))[1]})
    progress = []
    transfer = access.put_local_file(str(local), "/var/lib/mariadb-dba/packages/package.tar.gz", mode=0o644,
                                     on_progress=lambda done, total: progress.append((done, total)))
    assert transfer.wait()["state"] == "done" and progress == [(100, 100)]
    assert (node / "var/lib/mariadb-dba/packages/package.tar.gz").read_bytes() == b"p" * 100
    staged = access.put_local_file(str(local), "/srv/package.tar.gz", owner="root")
    assert staged.poll()["state"] == "running"
    assert staged.wait()["state"] == "done"
    assert placed[0][-4:] == ["/srv/package.tar.gz", "0600", "root", "replace"]


# --- Services ---------------------------------------------------------------------------


@pytest.mark.parametrize("show, state", [
    ("LoadState=loaded\nActiveState=active\n", "running"),
    ("LoadState=loaded\nActiveState=inactive\n", "stopped"),
    ("LoadState=loaded\nActiveState=failed\n", "failed"),
    ("LoadState=not-found\nActiveState=inactive\n", "missing"),
    ("LoadState=loaded\nActiveState=activating\n", "unknown"),
])
def test_service_states(show, state):
    assert service_state(show) == state


def test_a_service_is_defined_as_a_unit_written_through_root(tmp_path):
    placed = []
    unit_path = "/etc/systemd/system/dba-mariadb.service"
    units = {}

    def place(argv, options):
        staged = tmp_path / argv[-5].lstrip("/")
        units[argv[-4]] = staged.read_bytes()
        placed.append(argv[-4:])
        return (0, b"", b"")

    def cat(argv, options):
        return (0, units[unit_path], b"") if unit_path in units else (1, b"", b"No such file")
    access, shell = _access(tmp_path, {"sh -c set -eu\nstaged": place, f"cat -- {unit_path}": cat})
    (tmp_path / STAGING_DIR.lstrip("/")).mkdir(parents=True)
    assert access.define_service("mariadb", server.SERVICE_COMMAND, user="mysql") is True
    assert placed == [[unit_path, "0644", "root:root", "replace"]]
    assert units[unit_path] == vm_install.mariadbd_unit().encode()
    assert ["sudo", "-n", "--", "systemctl", "daemon-reload"] in [argv for argv, _ in shell.sessions[0].ran]
    assert access.define_service("mariadb", server.SERVICE_COMMAND, user="mysql") is False, "as defined"
    assert access.define_service("mariadb", ["/opt/mariadb/bin/mariadbd", "--verbose"], user="mysql") is True
    assert b"ExecStart=/opt/mariadb/bin/mariadbd --verbose\n" in units[unit_path]


def test_service_actions_and_logs(tmp_path):
    access, shell = _access(tmp_path, {"sh -c systemctl \"$2\"": (1, b"", b"Job failed"),
                                       "journalctl": (0, b"line\n", b"")})
    access.service("mariadb", "stop")
    access.service("mariadb", "kill")
    with pytest.raises(DbaError, match="`systemctl start` of dba-mariadb.service failed.*Job failed"):
        access.service("mariadb", "start")
    assert access.logs("mariadb", lines=5) == "line"
    access.service("mariadb", "start", at_boot=False)
    ran = [argv[3:] for argv, _ in shell.sessions[0].ran]
    assert ran[0] == ["sh", "-c", _STOP, "sh", "dba-mariadb.service", "stop"]
    assert ran[1][:2] == ["sh", "-c"] and ran[1][3:] == ["sh", "dba-mariadb.service", "kill"]
    assert ran[2] == ["sh", "-c", _START, "sh", "dba-mariadb.service", "start"]
    assert "systemctl kill --signal=SIGKILL" in ran[1][2] and '&& systemctl stop -- "$1"' in ran[1][2], \
        "the stop right after the kill cancels the restart systemd schedules for the killed server"
    assert ran[3][:4] == ["journalctl", "--unit", "dba-mariadb.service", "--lines"]
    assert ran[4] == ["systemctl", "start", "--", "dba-mariadb.service"], "not enabled yet"
    with pytest.raises(DbaError, match="no component name"):
        access.service("../x", "status")


def _systemctl_calls(tmp_path, script: str, action: str, failing=None) -> tuple:
    """The exit code of a unit's shell script and the verbs it ran, with a
    stand-in ``systemctl`` whose verb ``failing`` fails."""
    log, systemctl = tmp_path / "log", tmp_path / "systemctl"
    log.write_text("")
    systemctl.write_text(f'#!/bin/sh\necho "$*" >> {log}\n[ "$1" = "{failing}" ] && exit 1\nexit 0\n')
    systemctl.chmod(0o755)
    done = subprocess.run(["sh", "-c", script, "sh", "dba-mariadb.service", action],
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, check=False)
    calls = log.read_text().splitlines()
    assert all(call.endswith(" -- dba-mariadb.service") for call in calls)
    return done.returncode, [call.removesuffix(" -- dba-mariadb.service") for call in calls]


@pytest.mark.skipif(os.name != "posix", reason="runs the units' shell scripts")
@pytest.mark.parametrize("script, action, failing, status, calls", [
    (_KILL, "kill", None, 0, ["kill --signal=SIGKILL", "stop", "disable --quiet"]),
    (_KILL, "kill", "kill", 1, ["kill --signal=SIGKILL"]),   # no clean shutdown where the kill failed
    (_STOP, "stop", None, 0, ["disable --quiet", "stop", "reset-failed"]),
    (_STOP, "stop", "reset-failed", 0, ["disable --quiet", "stop", "reset-failed"]),
    (_STOP, "stop", "stop", 1, ["disable --quiet", "stop"]),
    (_STOP, "stop", "disable", 1, ["disable --quiet"]),
    (_START, "start", None, 0, ["start", "enable --quiet"]),
    (_START, "restart", None, 0, ["restart", "enable --quiet"]),
    (_START, "start", "start", 1, ["start"]),
])
def test_a_unit_starts_at_boot_until_it_is_stopped_or_killed(tmp_path, script, action, failing, status, calls):
    assert _systemctl_calls(tmp_path, script, action, failing) == (status, calls)


def test_a_service_is_enabled_to_start_at_boot_where_it_is_not(tmp_path):
    states = iter([(1, b"disabled\n", b""), (1, b"disabled\n", b""), (0, b"enabled\n", b""), (0, b"enabled\n", b"")])
    access, shell = _access(tmp_path, {"systemctl is-enabled": lambda argv, options: next(states)})
    assert access.starts_at_boot("mariadb") is False
    assert access.start_at_boot("mariadb") is True
    assert access.starts_at_boot("mariadb") is True
    assert access.start_at_boot("mariadb") is False
    ran = [argv[3:] for argv, _ in shell.sessions[0].ran]
    assert ran.count(["systemctl", "enable", "--quiet", "--", "dba-mariadb.service"]) == 1


def test_a_service_is_disabled_to_stay_down_at_boot_where_it_is_enabled(tmp_path):
    states = iter([(0, b"enabled\n", b""), (1, b"disabled\n", b"")])
    access, shell = _access(tmp_path, {"systemctl is-enabled": lambda argv, options: next(states)})
    assert access.stay_down_at_boot("mariadb") is True
    assert access.stay_down_at_boot("mariadb") is False
    ran = [argv[3:] for argv, _ in shell.sessions[0].ran]
    assert ran.count(["systemctl", "disable", "--quiet", "--", "dba-mariadb.service"]) == 1


def test_the_design_key_is_found_in_the_ssh_folder(tmp_path):
    (tmp_path / "id_a.pub").write_text("ssh-ed25519 AAAA anna@a\n")
    (tmp_path / "id_a").write_text("private")
    (tmp_path / "id_b.pub").write_text("ssh-ed25519 BBBB anna@b\n")  # no private key next to it
    assert find_key_file(["ssh-ed25519 AAAA other-comment"], str(tmp_path)) == str(tmp_path / "id_a")
    assert find_key_file(["ssh-ed25519 BBBB"], str(tmp_path)) is None


# --- The node lock ------------------------------------------------------------------------


def _locked_node(tmp_path):
    (tmp_path / "var/lib/mariadb-dba").mkdir(parents=True)
    return node_lock.NodeLock(_access(tmp_path)[0])


def test_the_node_lock_is_taken_renewed_released_and_taken_over(tmp_path):
    locks = _locked_node(tmp_path)
    folder = tmp_path / "var/lib/mariadb-dba"
    assert locks.take_lock("dp-1", {"token": "a", "holder": "anna@laptop", "expires": "2999-01-01T00:00:00Z"}) \
        is None
    assert sorted(os.listdir(folder)) == ["lock", "lock.a"]
    with pytest.raises(lock_file.LockHeld, match="anna@laptop runs"):
        locks.take_lock("dp-1", {"token": "b", "expires": "2999-01-01T00:00:00Z"})
    locks.update_lock("dp-1", "a", {"task_id": "t-1"})
    locks.update_lock("dp-1", "other", {"task_id": "x"})
    assert locks.get_lock("dp-1")["task_id"] == "t-1"
    broken = locks.take_lock("dp-1", {"token": "b", "expires": "2999-01-01T00:00:00Z"}, break_lock=True)
    assert broken["token"] == "a"
    assert sorted(os.listdir(folder)) == ["lock", "lock.b"], "the former holder's name is gone"
    locks.update_lock("dp-1", "a", {"expires": "2000-01-01T00:00:00Z"})
    locks.release_lock("dp-1", "a")
    assert locks.get_lock("dp-1")["token"] == "b", "a lock taken over is not the former holder's to change"
    locks.release_lock("dp-1", "b")
    assert locks.get_lock("dp-1") is None and sorted(os.listdir(folder)) == ["lock"]
    assert locks.take_lock("dp-1", {"token": "c", "expires": "2999-01-01T00:00:00Z"}) is None, \
        "a released lock is replaced without a takeover"


def test_the_node_lock_creates_its_folder_as_root(tmp_path):
    access, shell = _access(tmp_path)
    (tmp_path / "var/lib/mariadb-dba").mkdir(parents=True)
    node_lock.NodeLock(access).take_lock("dp-1", {"token": "a", "expires": "2999-01-01T00:00:00Z"})
    assert shell.sessions[0].ran[0][0][3:] == ["install", "-d", "-m", "0700", "-o", "dba",
                                               "/var/lib/mariadb-dba", STAGING_DIR]


def test_one_of_two_callers_racing_for_an_expired_node_lock_wins(tmp_path):
    for round_ in range(10):
        folder = tmp_path / str(round_)
        locks = _locked_node(folder)
        locks.take_lock("dp-1", {"token": "old", "expires": "2000-01-01T00:00:00Z"})
        racers = [node_lock.NodeLock(_access(folder)[0]) for _ in range(2)]
        outcome = []

        def take(locks, token):
            try:
                outcome.append((token, locks.take_lock("dp-1", {"token": token, "expires": "2999-01-01T00:00:00Z"})))
            except lock_file.LockHeld as e:
                outcome.append((token, e))
        threads = [threading.Thread(target=take, args=(racer, f"t{n}")) for n, racer in enumerate(racers)]
        [thread.start() for thread in threads]
        [thread.join() for thread in threads]
        winners = [token for token, answer in outcome if not isinstance(answer, Exception)]
        assert len(winners) == 1 and locks.get_lock("dp-1")["token"] == winners[0]


def test_the_lock_node_is_the_monitoring_group_first_then_the_first_set():
    nodes = [{"name": n, "group": g, "index": i, "set": s} for n, g, i, s in (
        ("db-2", "db", 2, "main"), ("db-1", "db", 1, "main"), ("mgmt-1", "mgmt", 1, None))]
    assert node_lock.lock_nodes(nodes, ["main"], ["mgmt"])[0]["name"] == "mgmt-1"
    assert node_lock.lock_nodes(nodes, ["main"])[0]["name"] == "db-1"
    assert node_lock.lock_nodes(nodes, []) == []
    assert [n["name"] for n in node_lock.lock_nodes(nodes, ["main"], ["mgmt"])] == ["mgmt-1", "db-1", "db-2"], \
        "the next one answering is tried where one does not"


# --- The install step ---------------------------------------------------------------------


def _package(tmp_path):
    path = tmp_path / "mariadb-11.8.5-linux-arm64.tar.gz"
    path.write_bytes(b"package")
    return str(path), hashlib.sha256(b"package").hexdigest()


def test_the_package_upload_is_skipped_when_the_node_has_it(tmp_path):
    local, sha = _package(tmp_path)
    remote = f"{vm_install.PACKAGES_DIR}/mariadb-11.8.5-linux-arm64.tar.gz"
    access = FakeAccess().expect("run", argv=["sha256sum", "--", remote], answer=f"{sha}  {remote}\n")
    assert vm_install.upload_package(access, local) == remote
    access.assert_done()


class _Task:
    def __init__(self):
        self.events = []
        self.canceller = None

    def stage_started(self, stage):
        self.events.append(("started", stage))

    def stage_finished(self, stage):
        self.events.append(("finished", stage))

    def message(self, text):
        pass

    def progress(self, done, total, stage=None):
        self.events.append(("progress", done, total))

    def set_canceller(self, canceller):
        self.canceller = canceller

    def check_cancelled(self):
        pass


def test_the_package_is_copied_with_progress_and_checked(tmp_path):
    local, sha = _package(tmp_path)
    remote = f"{vm_install.PACKAGES_DIR}/mariadb-11.8.5-linux-arm64.tar.gz"
    access = (FakeAccess()
              .expect("run", argv=["sha256sum", "--", remote], answer=1)
              .expect("run", argv=["install", "-d", "-m", "0755", vm_install.PACKAGES_DIR], as_root=True)
              .expect("put_local_file", path=remote, mode=0o644, owner="root")
              .expect("run", argv=["sha256sum", "--", remote], answer=f"{sha}  {remote}\n"))
    task = _Task()
    vm_install.upload_package(access, local, task=task)
    access.assert_done()
    assert task.events == [("started", "Copying mariadb-11.8.5-linux-arm64.tar.gz"), ("progress", 7, 7),
                           ("finished", "Copying mariadb-11.8.5-linux-arm64.tar.gz")]


def test_a_copy_that_does_not_match_is_removed(tmp_path):
    local, _ = _package(tmp_path)
    access = (FakeAccess().expect("run", answer=1).expect("run").expect("put_local_file")
              .expect("run", answer="0000  x\n").expect("run", argv=lambda argv: argv[0] == "rm"))
    with pytest.raises(DbaError, match="does not match its checksum"):
        vm_install.upload_package(access, local)
    access.assert_done()


def test_a_cancelled_copy_is_reported(tmp_path):
    local, _ = _package(tmp_path)
    transfer = FakeTransfer(hang=True)
    transfer.cancel()
    access = FakeAccess().expect("run", answer=1).expect("run").expect("put_local_file", answer=transfer)
    with pytest.raises(DbaError, match="was cancelled"):
        vm_install.upload_package(access, local)


SHA = "0123456789abcdef" * 4


def test_unpack_select_user_and_unit(tmp_path):
    unit = vm_install.mariadbd_unit().encode()
    access = (FakeAccess()
              .expect("run", argv=lambda argv: argv[:2] == ["sh", "-c"] and argv[-4:] == [
                  "/p.tar.gz", f"/opt/mariadb-dba/server/11.8.5-{SHA[:12]}", SHA, "bin/mariadbd"], as_root=True, answer="kept")
              .expect("run", argv=lambda argv: argv[4:] == ["/opt/mariadb-dba/server", f"11.8.5-{SHA[:12]}",
                                                            "/opt/mariadb", "mariadb", "mariadb-backup", "mbstream"]
                      and "/usr/local/bin/" in argv[2], as_root=True)
              .expect("run", argv=lambda argv: argv[-2:] == ["mysql", "/var/lib/mysql"] and "install -d" in argv[2],
                      as_root=True)
              .expect("run", argv=["cat", "--", "/etc/systemd/system/dba-mariadb.service"], answer=1)
              .expect("put_file", path="/etc/systemd/system/dba-mariadb.service", data=unit, owner="root:root",
                      mode=0o644)
              .expect("run", argv=["systemctl", "daemon-reload"], as_root=True)
              .expect("run", argv=["cat", "--", "/etc/systemd/system/dba-mariadb.service"], answer=unit))
    folder = vm_install.unpack_server(access, "/p.tar.gz", "11.8.5", SHA)
    assert folder == f"/opt/mariadb-dba/server/11.8.5-{SHA[:12]}", "a folder per package, not per version"
    vm_install.select_server(access, folder)
    vm_install.ensure_service_user(access)
    assert vm_install.install_unit(access)
    assert not vm_install.install_unit(access), "an unchanged unit is left alone"
    access.assert_done()
    with pytest.raises(DbaError, match="is no version"):
        vm_install.server_dir("../etc", SHA)
    with pytest.raises(DbaError, match="no SHA-256"):
        vm_install.server_dir("11.8.5", "abc")
    for folder in ("/etc", "/opt/mariadb-dba/server/current", "/opt/mariadb-dba/server/../x"):
        with pytest.raises(DbaError, match="no server folder"):
            vm_install.select_server(access, folder)


def test_a_folder_holding_another_package_is_refused_not_replaced():
    access = FakeAccess().expect("run", as_root=True, answer=Result(3, b"", b"holds another package"))
    with pytest.raises(DbaError, match="holds another package"):
        vm_install.unpack_server(access, "/p.tar.gz", "11.8.5", SHA)
    assert "rm -rf -- \"$target\"" not in vm_install._UNPACK, "a folder a server may run from is never removed"


def test_the_os_packages_are_installed_only_where_missing():
    installed = "ii \nii \nii \nii \n"
    access = (FakeAccess()
              .expect("run", argv=lambda argv: argv[0] == "dpkg-query", answer=installed)
              .expect("run", argv=lambda argv: argv[0] == "dpkg-query", answer=Result(1, b"ii \n"))
              .expect("start", argv=lambda argv: argv[-4:] == list(vm_install.STATE_TRANSFER_PACKAGES),
                      env={"DEBIAN_FRONTEND": "noninteractive"}, as_root=True)
              .expect("run", argv=lambda argv: argv[0] == "dpkg-query", answer=Result(1))
              .expect("start", answer=FakeCommand(Result(100, b"E: Unable to locate package socat\n"))))
    assert not vm_install.install_os_packages(access)
    assert vm_install.install_os_packages(access)
    with pytest.raises(DbaError, match="Unable to locate package socat"):
        vm_install.install_os_packages(access)
    access.assert_done()


def test_the_unit_runs_the_engines_server_command():
    unit = vm_install.mariadbd_unit()
    assert unit.split("ExecStart=/bin/sh -c ")[1].split("\n")[0].endswith('" mariadbd /opt/mariadb/bin/mariadbd'), \
        "the start script runs the engine's server home, which points at current"
    assert "User=mysql" in unit and "SendSIGKILL=no" in unit and "TimeoutStartSec=900" in unit
    assert "Restart=on-abnormal\nRestartSec=5s\n" in unit, "a crashed server starts again; a kill stops the unit"
    assert "RuntimeDirectory=mysqld" in unit, "the engine's socket folder"
    assert "Environment=PATH=/opt/mariadb/bin:" in unit, "the state transfer scripts are found"
    assert unit == vm_install.service_unit("mariadb", server.SERVICE_COMMAND, "mysql"), \
        "the install step's unit is the one the engine defines, so a deploy does not write it again"


def test_a_units_command_is_quoted_for_systemd():
    unit = vm_install.service_unit("proxy", ["/usr/bin/agent", "--name=a b", "100%", "$HOME", 'say "hi"'])
    assert 'ExecStart=/usr/bin/agent "--name=a b" "100%%" "$$HOME" "say \\"hi\\""\n' in unit
    assert "User=" not in unit and "Restart=on-abnormal" in unit and "RuntimeDirectory" not in unit
    assert "Restart=on-failure" in vm_install.service_unit("agent", ["/usr/bin/agent"]), "its address may come late"
    for argv in (["agent"], ["/usr/bin/a b"], ["/usr/bin/agent", "two\nlines"]):
        with pytest.raises(DbaError):
            vm_install.service_unit("agent", argv)


def test_a_take_cut_short_by_a_lost_node_raises_that(tmp_path):
    class Lost(lock_file.LocalFiles):
        def link(self, path, new_path):
            raise NodeUnreachable("the connection was lost")

        def remove(self, path):
            raise NodeUnreachable("still lost")
    lock = lock_file.LockFile(Lost(), str(tmp_path / "lock"), "dp-1")
    with pytest.raises(NodeUnreachable, match="the connection was lost"):
        lock.take({"token": "a", "expires": "2999-01-01T00:00:00Z"})
    with pytest.raises(DbaError, match="token is up to 64"):
        lock.take({"token": "../../etc/passwd"})


# --- The engine's install step ----------------------------------------------------------------


@pytest.fixture
def published(monkeypatch, tmp_path):
    """One published 11.8 release per platform, and its package kept on this machine."""
    local, sha = _package(tmp_path)
    monkeypatch.setattr(vm_install.images, "release", lambda version, platform: "11.8.5")
    monkeypatch.setattr(vm_install.server_packages, "package_info",
                        lambda version, platform: {"version": version, "url": "", "sha256": sha})
    fetched = []
    monkeypatch.setattr(vm_install.server_packages, "fetch_package",
                        lambda version, platform, log=None: fetched.append((version, platform)) or local)
    return {"sha": sha, "fetched": fetched, "folder": f"11.8.5-{sha[:12]}"}


def test_the_engines_install_step_on_a_new_node(published):
    sha, folder = published["sha"], published["folder"]
    remote = f"{vm_install.PACKAGES_DIR}/mariadb-11.8.5-linux-arm64.tar.gz"
    access = (FakeAccess()
              .expect("run", argv=["uname", "-m"], answer="aarch64\n")
              .expect("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer=1)
              .expect("run", argv=["sha256sum", "--", remote], answer=1)
              .expect("run", argv=lambda argv: argv[0] == "install")
              .expect("put_local_file", path=remote)
              .expect("run", argv=["sha256sum", "--", remote], answer=f"{sha}  {remote}\n")
              .expect("run", argv=lambda argv: argv[-2:] == [sha, "bin/mariadbd"], as_root=True, answer="unpacked")
              .expect("run", argv=lambda argv: argv[5] == folder, as_root=True)
              .expect("run", argv=lambda argv: argv[0] == "dpkg-query", answer="ii \nii \nii \nii \n")
              .expect("run", argv=lambda argv: argv[-2:] == ["mysql", "/var/lib/mysql"], as_root=True))
    task = _Task()
    assert vm_install.ensure_server(access, "11.8", task=task) == (True, None)
    access.assert_done()
    assert published["fetched"] == [("11.8.5", "linux-arm64")]
    assert ("progress", 7, 7) in task.events


def test_the_engines_install_step_skips_a_node_that_has_the_server(published):
    access = (FakeAccess()
              .expect("run", argv=["uname", "-m"], answer="x86_64\n")
              .expect("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer=published["folder"] + "\n")
              .expect("run", argv=lambda argv: argv[0] == "dpkg-query", answer="ii \nii \nii \nii \n")
              .expect("run", argv=lambda argv: argv[-2:] == ["mysql", "/var/lib/mysql"], as_root=True))
    assert vm_install.ensure_server(access, "11.8") == (False, None)
    access.assert_done()
    assert published["fetched"] == [], "nothing is fetched for a node that has it"


def test_a_node_running_another_server_keeps_it_until_an_upgrade(published):
    access = (FakeAccess()
              .expect("run", argv=["uname", "-m"], answer="x86_64\n")
              .expect("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer="11.8.4-aaaaaaaaaaaa\n"))
    changed, note = vm_install.ensure_server(access, "11.8")
    assert not changed and "runs the server 11.8.4-aaaaaaaaaaaa" in note and "upgrade action" in note
    access.assert_done()


def test_a_set_installs_the_release_its_members_run_on_a_new_member(published):
    # 11.8.5 is the newest published: a set running 11.8.4 gives its new member 11.8.4, not 11.8.5
    new = FakeAccess().stub("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer=1) \
        .stub("run", argv=["uname", "-m"], answer="x86_64\n")
    running = FakeAccess().stub("run", argv=["readlink", "--", vm_install.CURRENT_SERVER],
                                answer="/opt/mariadb-dba/server/11.8.4-aaaaaaaaaaaa\n") \
        .stub("run", argv=["uname", "-m"], answer="x86_64\n")
    gone = FakeAccess().stub("run", raises=NodeUnreachable("gone"))
    assert vm_install.set_release("11.8", [gone, new, running]) == "11.8.4"
    assert vm_install.set_release("11.8", [new]) == "11.8.5", "none runs one yet: the newest"
    other = FakeAccess().stub("run", argv=["readlink", "--", vm_install.CURRENT_SERVER],
                              answer="12.3.1-bbbbbbbbbbbb\n").stub("run", argv=["uname", "-m"], answer="x86_64\n")
    assert vm_install.set_release("11.8", [other]) == "11.8.5", "another series is the upgrade action's"
    assert vm_install.set_release("11.8.3", [running]) == "11.8.3", "an exact version is what it says"
    with pytest.raises(DbaError, match="No member answers"):
        vm_install.set_release("11.8", [gone])


@pytest.fixture
def garbd_package(tmp_path):
    """garbd in the package repository, for one platform: its SHA-256."""
    return add_garbd(tmp_path)


def test_the_install_step_of_an_arbitrators_node(garbd_package):
    sha, folder = garbd_package, f"26.4.27.1-{garbd_package[:12]}"
    remote = f"{vm_install.PACKAGES_DIR}/garbd-26.4.27.1-linux-arm64.tar.gz"
    access = (FakeAccess()
              .expect("run", argv=lambda argv: argv[0] == "dpkg-query" and argv[-1] == "openssl", answer="ii \n")
              .expect("run", argv=lambda argv: argv[-2:] == ["mysql", ""], as_root=True)
              .expect("run", argv=["test", "-x", "/opt/garbd/bin/garbd"], answer=1)
              .expect("run", argv=["uname", "-m"], answer="aarch64\n")
              .expect("run", argv=["sha256sum", "--", remote], answer=1)
              .expect("run", argv=lambda argv: argv[0] == "install")
              .expect("put_local_file", path=remote)
              .expect("run", argv=["sha256sum", "--", remote], answer=f"{sha}  {remote}\n")
              .expect("run", argv=lambda argv: argv[4:] == [remote, f"/opt/mariadb-dba/garbd/{folder}", sha,
                                                            "bin/garbd"], as_root=True, answer="unpacked")
              .expect("run", argv=lambda argv: argv[4:] == ["/opt/mariadb-dba/garbd", folder, "/opt/garbd"],
                      as_root=True))
    task = _Task()
    assert vm_install.ensure_garbd(access, task=task) is True
    access.assert_done()
    assert ("progress", 9, 9) in task.events


@pytest.mark.parametrize("there, machine", [(0, None), (1, "x86_64\n")])
def test_an_arbitrators_node_keeps_its_garbd_and_goes_without_where_there_is_no_package(garbd_package, there, machine):
    access = (FakeAccess()
              .expect("run", argv=lambda argv: argv[0] == "dpkg-query", answer="ii \n")
              .expect("run", argv=lambda argv: argv[-2:] == ["mysql", ""], as_root=True)
              .expect("run", argv=["test", "-x", "/opt/garbd/bin/garbd"], answer=there))
    if machine:
        access.expect("run", argv=["uname", "-m"], answer=machine)
    assert vm_install.ensure_garbd(access) is False
    access.assert_done()


def test_a_node_of_another_architecture_is_refused(published):
    access = FakeAccess().expect("run", argv=["uname", "-m"], answer="riscv64\n")
    with pytest.raises(DbaError, match="runs on `riscv64`"):
        vm_install.ensure_server(access, "11.8")


@pytest.mark.parametrize("text, host", [
    ("root@192.168.10.201", {"host": "192.168.10.201", "port": 22, "user": "root"}),
    ("bastion.example:2222", {"host": "bastion.example", "port": 2222, "user": None}),
    ("dba@[fd00::1]:22", {"host": "fd00::1", "port": 22, "user": "dba"}),
    ("root@bad host", None), ("a@b@c", None), ("host:70000", None), ("-oProxyCommand=x", None), (7, None),
])
def test_an_ssh_host_is_read_from_its_text(text, host):
    from dba_plugin.dba_core.lib.general import ssh_host
    assert ssh_host(text) == host


def test_a_jump_host_is_named_as_its_setting_writes_it():
    assert jump_name({"host": "192.0.2.1"}) == "192.0.2.1:22"
    assert jump_name({"host": "fd00::1", "port": 2222}) == "[fd00::1]:2222"



def test_a_host_key_pair_and_its_fingerprint():
    pair = host_keys.new_pair()
    assert pair.public.startswith("ssh-ed25519 ") and "PRIVATE" not in repr(pair)
    assert host_keys.fingerprint(pair.public).startswith("SHA256:") and "=" not in host_keys.fingerprint(pair.public)
    # the fingerprint OpenSSH prints for a known key
    known = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    assert host_keys.fingerprint(known) == host_keys.fingerprint(known + " comment")
    assert host_keys.fingerprint("ssh-ed25519") is None and host_keys.fingerprint("x !!!") is None


# --- The upgrade action's steps on a VM ---------------------------------------------------


def test_an_upgrade_unpacks_the_release_beside_the_running_server(published):
    sha, folder = published["sha"], published["folder"]
    remote = f"{vm_install.PACKAGES_DIR}/mariadb-11.8.5-linux-arm64.tar.gz"
    marker = f"{vm_install.SERVER_ROOT}/{folder}/{vm_install.PACKAGE_MARKER}"
    access = (FakeAccess()
              .expect("run", argv=["uname", "-m"], answer="aarch64\n")
              .expect("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer="11.8.4-aaaaaaaaaaaa\n")
              .expect("run", argv=["cat", "--", marker], answer=1)
              .expect("run", argv=["sha256sum", "--", remote], answer=1)
              .expect("run", argv=lambda argv: argv[0] == "install")
              .expect("put_local_file", path=remote)
              .expect("run", argv=["sha256sum", "--", remote], answer=f"{sha}  {remote}\n")
              .expect("run", argv=lambda argv: argv[-2:] == [sha, "bin/mariadbd"], as_root=True, answer="unpacked"))
    assert vm_install.stage_release(access, "11.8.5", task=_Task()) is True
    access.assert_done()
    assert published["fetched"] == [("11.8.5", "linux-arm64")], "current is not touched while the server runs"

    unpacked = (FakeAccess()
                .expect("run", argv=["uname", "-m"], answer="aarch64\n")
                .expect("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer="11.8.4-aaaaaaaaaaaa\n")
                .expect("run", argv=["cat", "--", marker], answer=sha))
    assert vm_install.stage_release(unpacked, "11.8.5") is False, "unpacked by an earlier run"
    unpacked.assert_done()


def test_an_upgrade_switches_a_stopped_server_to_the_unpacked_release(published):
    sha, folder = published["sha"], published["folder"]
    marker = f"{vm_install.SERVER_ROOT}/{folder}/{vm_install.PACKAGE_MARKER}"
    access = (FakeAccess()
              .expect("run", argv=["uname", "-m"], answer="x86_64\n")
              .expect("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer="11.8.4-aaaaaaaaaaaa\n")
              .expect("run", argv=["cat", "--", marker], answer=sha)
              .expect("run", argv=lambda argv: argv[4:6] == [vm_install.SERVER_ROOT, folder], as_root=True))
    assert vm_install.switch_release(access, "11.8.5") is True
    access.assert_done()

    switched = (FakeAccess()
                .expect("run", argv=["uname", "-m"], answer="x86_64\n")
                .expect("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer=folder + "\n"))
    assert vm_install.switch_release(switched, "11.8.5") is False
    assert vm_install.installed_release(
        FakeAccess().stub("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer=folder + "\n")) == "11.8.5"

    missing = (FakeAccess()
               .expect("run", argv=["uname", "-m"], answer="x86_64\n")
               .expect("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer="11.8.4-aaaaaaaaaaaa\n")
               .expect("run", argv=["cat", "--", marker], answer=1))
    with pytest.raises(DbaError, match="MariaDB 11.8.5 is not unpacked on"):
        vm_install.switch_release(missing, "11.8.5")


def test_a_member_added_halfway_through_an_upgrade_gets_the_newer_release(published):
    def member(folder):
        return FakeAccess().stub("run", argv=["readlink", "--", vm_install.CURRENT_SERVER], answer=folder + "\n") \
            .stub("run", argv=["uname", "-m"], answer="x86_64\n")

    assert vm_install.set_release("11.8", [member("11.8.4-aaaaaaaaaaaa"), member("11.8.5-bbbbbbbbbbbb")]) == "11.8.5"
