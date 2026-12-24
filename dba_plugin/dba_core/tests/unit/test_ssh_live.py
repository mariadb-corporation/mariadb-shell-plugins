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

"""Node access against real SSH servers.

``--ssh``: two Debian 13 containers with systemd and sshd on this machine's
container engine (the docker CLI), root reachable with a throwaway key made
for the run - a node, and a jump host on the same network. Everything is
labelled ``dba_test_ssh=<run>`` and removed again, the image too.

``--proxmox``: one unprivileged container created at the Proxmox VE cluster
of the stored ``proxmox`` key (project ``default``), deleted again. It runs
only where the ``vendor_proxmox`` plugin is there.

On both: the admin user created as root (the vendors whose VMs take no
cloud-init user data), commands, files, streaming, the node lock raced by
two shell processes, and the install step with a real server package.
"""

# cSpell:ignore MariaDB mysqlsh sshd cgroupns tmpfs keygen proxmox mariadbd

import json
import os
import secrets
import shutil
import subprocess
import time
from typing import Optional

import pytest

from dba_plugin.dba_core.lib import server_packages, vm_install
from dba_plugin.dba_core.lib.access import node_lock
from dba_plugin.dba_core.lib.access.base import FileExists
from dba_plugin.dba_core.lib.access.ssh import HostKeyChanged, SshAccess
from dba_plugin.dba_core.lib.cluster import server as engine_server
from dba_plugin.dba_core.lib.lock_file import LockHeld

LABEL = "dba_test_ssh"
DOCKERFILE = """FROM debian:13
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \\
      systemd systemd-sysv openssh-server ca-certificates \\
 && rm -rf /var/lib/apt/lists/* && systemctl enable ssh && mkdir -p -m 0700 /root/.ssh
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
"""


def _docker(*args, check=True, stdin=None) -> str:
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True, input=stdin).stdout.strip()


def _key_pair(folder) -> tuple:
    key = os.path.join(folder, "id_test")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "dba-test", "-f", key], check=True)
    with open(key + ".pub", encoding="utf-8") as f:
        return key, f.read().strip()


def _wait_for_ssh(host: str, port: int, key: str, timeout: float = 60, jump: Optional[dict] = None) -> None:
    """Until root logs in: sshd starts after the container does."""
    import mysqlsh

    options = {"host": host, "port": port, "user": "root", "keyFile": key, "acceptNewHostKey": True,
               "connectTimeout": 2}
    if jump:
        options["jump"] = {"host": jump["host"], "port": jump.get("port", 22), "user": jump.get("user"),
                           "keyFile": jump.get("key_file"), "acceptNewHostKey": True}
    deadline = time.monotonic() + timeout
    while True:
        try:
            mysqlsh.open_ssh_session(options).close()
            return
        except mysqlsh.Error:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    """The node and the jump host: their ports on this machine, the key."""
    if shutil.which("docker") is None:
        pytest.skip("no docker CLI")
    run = secrets.token_hex(4)
    label = f"{LABEL}={run}"
    folder = str(tmp_path_factory.mktemp("ssh_lab"))
    key, public_key = _key_pair(folder)
    image = f"dba-test-sshd:{run}"
    network = f"dba-test-ssh-{run}"
    try:
        _docker("build", "-q", "--label", label, "-t", image, "-", stdin=DOCKERFILE)
        _docker("network", "create", "--label", label, network)
        ports = {}
        for name in ("node", "jump"):
            container = f"dba-test-ssh-{name}-{run}"
            _docker("create", "--label", label, "--name", container, "--network", network, "--network-alias", name,
                    "--cgroupns=host", "-v", "/sys/fs/cgroup:/sys/fs/cgroup:rw", "--tmpfs", "/run",
                    "--tmpfs", "/run/lock", "-p", "127.0.0.1::22", image)
            _docker("cp", key + ".pub", f"{container}:/root/.ssh/authorized_keys")
            _docker("start", container)
            _docker("exec", container, "chown", "root:root", "/root/.ssh/authorized_keys")
            ports[name] = int(_docker("port", container, "22").splitlines()[0].rsplit(":", 1)[1])
        for port in ports.values():
            _wait_for_ssh("127.0.0.1", port, key)
        yield {"node_port": ports["node"], "jump_port": ports["jump"], "key": key, "public_key": public_key,
               "folder": folder}
    finally:
        containers = _docker("ps", "-aq", "--filter", f"label={label}", check=False).split()
        if containers:
            _docker("rm", "-f", "-v", *containers, check=False)
        _docker("network", "rm", network, check=False)
        _docker("image", "rm", "-f", image, check=False)


def _lab_access(lab, **kwargs) -> SshAccess:
    node = {"name": "ssh-test-node", "public_address": "127.0.0.1"}
    return SshAccess(node, user="dba", port=lab["node_port"], key_file=lab["key"], bootstrap_user="root",
                     public_keys=[lab["public_key"]], **kwargs)


# --- What runs on any node -------------------------------------------------------------------


def check_node_access(make_access, folder: str) -> str:
    """Commands, files and streaming as the admin user it creates; answers the host key."""
    with make_access() as access:
        host_key = access.connect()
        assert host_key.startswith("SHA256:") and access.host_key_is_new
        assert access.run(["whoami"]).stdout == b"dba\n"
        assert access.run(["id", "-u"], as_root=True).stdout == b"0\n"
        assert access.run(["sh", "-c", "echo $A"], env={"A": "x y"}, as_root=True).stdout == b"x y\n"
        assert access.run(["false"]).exit_code == 1, "a failed command is a result"

        access.put_file("/etc/dba-test.cnf", b"[mariadb]\n", mode=0o640, owner="root:root")
        assert access.run(["stat", "-c", "%a %U", "/etc/dba-test.cnf"]).stdout == b"640 root\n"
        with pytest.raises(FileExists):
            access.put_file("/etc/dba-test.cnf", b"x", exclusive=True, owner="root")
        access.run(["chmod", "0600", "/etc/dba-test.cnf"], as_root=True)
        assert access.get_file("/etc/dba-test.cnf") == b"[mariadb]\n", "read as root where dba may not"
        access.put_file("/home/dba/own.txt", b"mine")
        assert access.run(["stat", "-c", "%a %U", "/home/dba/own.txt"]).stdout == b"600 dba\n"

        local = os.path.join(folder, "big.bin")
        with open(local, "wb") as f:
            f.write(os.urandom(8 * 1024 * 1024))
        progress = []
        transfer = access.put_local_file(local, "/opt/big.bin", mode=0o644, owner="root",
                                         on_progress=lambda done, total: progress.append(done))
        assert transfer.wait()["state"] == "done" and progress[-1] == 8 * 1024 * 1024
        assert access.run(["stat", "-c", "%s %a %U", "/opt/big.bin"]).stdout == b"8388608 644 root\n"

        seen = []
        command = access.start(["sh", "-c", "for i in 1 2 3; do echo $i; sleep 0.3; done; sleep 30"],
                               on_output=lambda stream, data: seen.append(data))
        assert command.wait(2) is None and b"".join(seen) == b"1\n2\n3\n"
        command.cancel()
        assert command.wait(5)["cancelled"]
        assert access.service("dba-none", "status") == "missing"
    with make_access(host_key=host_key) as again:
        assert again.run(["true"]).ok and not again.host_key_is_new
    with pytest.raises(HostKeyChanged):
        make_access(host_key="SHA256:" + "A" * 43).connect()
    return host_key


_LOCK_WORKER = """
import json, sys, time
sys.path.insert(0, sys.argv[1])
from dba_plugin.dba_core.lib.access import node_lock
from dba_plugin.dba_core.lib.access.ssh import SshAccess
from dba_plugin.dba_core.lib.lock_file import LockHeld
node, key, host_key, token, start = json.loads(sys.argv[2])
access = SshAccess(node, user="dba", port=node.pop("port"), key_file=key, host_key=host_key,
                   jump=node.pop("jump", None))
access.connect()
time.sleep(max(0, start - time.time()))
try:
    node_lock.NodeLock(access).take_lock("dp-test", {"token": token, "expires": "2999-01-01T00:00:00Z"})
    print("won")
except LockHeld:
    print("held")
"""


def check_node_lock(make_access, worker_node: dict, key: str, host_key: str, folder: str) -> None:
    """Taken, renewed, released, taken over; two shell processes race for it."""
    with make_access(host_key=host_key) as access:
        locks = node_lock.NodeLock(access)
        access.run(["rm", "-f", node_lock.NODE_LOCK_PATH], as_root=True)
        assert locks.take_lock("dp-test", {"token": "a1", "holder": "test", "expires": "2999-01-01T00:00:00Z"}) \
            is None
        with pytest.raises(LockHeld):
            locks.take_lock("dp-test", {"token": "b1", "expires": "2999-01-01T00:00:00Z"})
        locks.update_lock("dp-test", "a1", {"expires": "2000-01-01T00:00:00Z", "task_id": "a-much-longer-id"})
        assert locks.get_lock("dp-test")["task_id"] == "a-much-longer-id"
        assert locks.take_lock("dp-test", {"token": "b1", "expires": "2999-01-01T00:00:00Z"})["token"] == "a1"
        locks.update_lock("dp-test", "a1", {"expires": "2999-01-01T00:00:00Z"})
        assert locks.get_lock("dp-test")["token"] == "b1", "a renewal after a takeover is lost"
        locks.release_lock("dp-test", "b1")
        assert locks.get_lock("dp-test") is None
        assert access.run(["ls", "/var/lib/mariadb-dba"]).stdout.split() == [b"lock", b"staging"]

        import dba_plugin
        root = os.path.dirname(os.path.dirname(os.path.abspath(dba_plugin.__file__)))
        shell = os.environ.get("MARIADB_SHELL") or shutil.which("mariadb-shell")
        script = os.path.join(folder, "lock_worker.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(_LOCK_WORKER)
        for round_ in range(3):
            start = time.time() + 4
            workers = [subprocess.Popen(
                [shell, "--py", "-f", script, root, json.dumps([worker_node, key, host_key, f"w{round_}{n}", start])],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for n in range(2)]
            outcomes = []
            for worker in workers:
                out, errors = worker.communicate(timeout=120)
                assert worker.returncode == 0, errors
                outcomes.append(out.strip().splitlines()[-1])
            assert sorted(outcomes) == ["held", "won"], outcomes
            holder = locks.get_lock("dp-test")["token"]
            locks.release_lock("dp-test", holder)


class _Task:
    """What the install step reports, as a task would get it."""

    def __init__(self):
        self.events = []

    def stage_started(self, stage):
        self.events.append(("started", stage))

    def stage_finished(self, stage):
        self.events.append(("finished", stage))

    def progress(self, done, total, stage=None):
        self.events.append(("progress", done, total))

    def set_canceller(self, canceller):
        pass

    def check_cancelled(self):
        pass


_CONFIG = b"""[mariadbd]
datadir=/var/lib/mariadb-dba-data
socket=/run/mysqld/mysqld.sock
bind-address=127.0.0.1
"""


def check_install_step(make_access, host_key: str) -> None:
    """A real package of the newest 11.8 installed, the server started by its unit, and a rerun that skips."""
    with make_access(host_key=host_key) as access:
        machine = access.run(["uname", "-m"]).stdout.strip()
        platform = "linux-arm64" if machine in (b"aarch64", b"arm64") else "linux-x64"
        version = [v for v in server_packages.published_versions([platform], latest=True) if v.startswith("11.8.")][-1]
        package = server_packages.fetch_package(version, platform)
        task = _Task()
        folder = vm_install.install_server(access, package, version, task=task)
        assert any(event[0] == "progress" for event in task.events)
        assert access.run([f"{folder}/bin/mariadbd", "--version"]).stdout.startswith(b"/opt/mariadb-dba")
        tools = access.run(["sh", "-c", "for c in socat ss rsync openssl; do command -v $c; done"])
        assert tools.stdout.count(b"\n") == 4, "the state transfer tools are there"

        access.put_file(vm_install.CONFIG_PATH, _CONFIG, mode=0o644, owner="root:root")
        installed = access.run(["sh", "-c", "test -d /var/lib/mariadb-dba-data/mysql || "
                                f"{vm_install.CURRENT_SERVER}/scripts/mariadb-install-db "
                                f"--defaults-file={vm_install.CONFIG_PATH} --user=mysql "
                                f"--basedir={vm_install.CURRENT_SERVER} --auth-root-authentication-method=socket"],
                               as_root=True, timeout=300)
        assert installed.ok, installed.stderr
        access.service("mariadb", "start")
        try:
            deadline = time.monotonic() + 60
            while True:
                answer = access.run([f"{vm_install.CURRENT_SERVER}/bin/mariadb", "--socket",
                                     "/run/mysqld/mysqld.sock", "-BN", "-e", "SELECT VERSION()"], as_root=True)
                if answer.ok or time.monotonic() > deadline:
                    break
                time.sleep(1)
            assert answer.ok and answer.stdout.startswith(version.encode()), answer.stderr
            assert access.service("mariadb", "status") == "running"
            assert "mariadbd" in access.logs("mariadb", lines=20)
        finally:
            access.service("mariadb", "stop")
        assert access.service("mariadb", "status") == "stopped"
        # the engine's commands beside a stopped server (mariadbd --wsrep-recover) find it at the engine's path
        offline = access.run_offline("mariadb", [engine_server.MARIADBD, "--version"], as_root=True)
        assert offline.ok and version.encode() in offline.stdout, offline.stderr

        again = _Task()
        vm_install.install_server(access, package, version, task=again)
        assert again.events == [], "a rerun finds every stage done"


# --- On sshd containers ----------------------------------------------------------------------


@pytest.mark.ssh
def test_node_access_lock_and_install_on_an_sshd_container(lab):
    def make_access(**kwargs):
        return _lab_access(lab, **kwargs)
    host_key = check_node_access(make_access, lab["folder"])
    check_node_lock(make_access, {"name": "ssh-test-node", "public_address": "127.0.0.1", "port": lab["node_port"]},
                    lab["key"], host_key, lab["folder"])
    check_install_step(make_access, host_key)


@pytest.mark.ssh
def test_a_node_through_a_jump_host(lab):
    node = {"name": "ssh-test-node", "public_address": "node"}  # its name on the containers' network
    jump = {"host": "127.0.0.1", "port": lab["jump_port"], "user": "root", "key_file": lab["key"]}
    with SshAccess(node, user="root", key_file=lab["key"], jump=jump) as access:
        assert access.run(["hostname", "-I"]).ok
        assert access.host_key_is_new and access.jump_host_key.startswith("SHA256:")
        access.put_file("/root/via-jump", b"j")
        assert access.get_file("/root/via-jump") == b"j"
    with SshAccess(node, user="root", key_file=lab["key"], host_key=access.host_key,
                   jump={**jump, "host_key": "SHA256:" + "B" * 43}) as wrong:
        with pytest.raises(HostKeyChanged, match="(?i)bastion"):
            wrong.connect()


# --- On a Proxmox VE container ---------------------------------------------------------------


def _proxmox_jump() -> Optional[dict]:
    """The jump host to reach the cluster's guests through, where this machine
    reaches the Proxmox VE hosts but not the guests' addresses (a VPN that
    routes only known hosts): ``DBA_TEST_PROXMOX_JUMP`` as ``user@host[:port]``,
    logged in with ``DBA_TEST_PROXMOX_JUMP_KEY`` (default ``~/.ssh/id_rsa``)."""
    given = os.environ.get("DBA_TEST_PROXMOX_JUMP")
    if not given:
        return None
    user, _, host = given.rpartition("@")
    host, _, port = host.partition(":")
    return {"host": host, "port": int(port or 22), "user": user or "root",
            "key_file": os.path.expanduser(os.environ.get("DBA_TEST_PROXMOX_JUMP_KEY") or "~/.ssh/id_rsa")}


@pytest.mark.proxmox
def test_node_access_lock_and_install_on_a_proxmox_container(tmp_path):
    proxmox = pytest.importorskip("dba_plugin.vendor_proxmox.vendor")
    key_text, endpoint = os.environ.get("DBA_TEST_PROXMOX_API_KEY"), os.environ.get("DBA_TEST_PROXMOX_ENDPOINT")
    if not key_text or not endpoint:
        pytest.skip("no stored proxmox key of the project default")
    vendor = proxmox.Proxmox(api_key=key_text, project="default", endpoint=json.loads(endpoint))
    key, public_key = _key_pair(str(tmp_path))
    name = f"dba-test-ssh-{secrets.token_hex(3)}"
    created = vendor.create_object("vms", {"name": name, "size": "1c-1g", "image": "debian-13-standard",
                                           "ssh_keys": [public_key], "labels": {"dba_test": "ssh"}})
    try:
        deadline = time.monotonic() + 600
        while True:
            current = vendor.current_status("vms", created)
            address = vendor.addresses("vms", current)["public"]
            if vendor.is_ready(current) and address:
                break
            assert time.monotonic() < deadline, f"{name} is still {current.get('status')}"
            time.sleep(5)
        node = {"name": name, "public_address": address}
        jump = _proxmox_jump()

        def make_access(**kwargs):
            return SshAccess(node, user="dba", key_file=key, bootstrap_user=vendor.login_user,
                             public_keys=[public_key], jump=jump, **kwargs)
        _wait_for_ssh(address, 22, key, timeout=180, jump=jump)
        host_key = check_node_access(make_access, str(tmp_path))
        check_node_lock(make_access, {**node, "port": 22, "jump": jump}, key, host_key, str(tmp_path))
        check_install_step(make_access, host_key)
    finally:
        vendor.delete_found("vms", vendor.current_status("vms", created))
