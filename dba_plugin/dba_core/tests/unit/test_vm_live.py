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

"""The engine on VMs, live: deployments on the Proxmox VE cluster of the
stored ``proxmox`` key (project ``default``), through the topology tools as
a person calls them, each deleted again (``--proxmox``).

The design's key is this machine's ``~/.ssh/id_rsa.pub`` (or
``DBA_TEST_PROXMOX_KEY``), so node access and the jump host log in with
it; ``DBA_TEST_PROXMOX_JUMP`` (``user@host[:port]``) is the target's
``jump_host`` where this machine does not reach the guests' addresses.
``DBA_TEST_SHELL_PACKAGE`` is a Linux package of the MariaDB Shell that the test
of the managers puts on its management node.
Every guest is labelled with the run's topology name and deleted at the
end, whatever happened.
"""

# cSpell:ignore MariaDB mysqlsh proxmox

import json
import os
import secrets
import shlex
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments, operations, package_server, server_packages, store as store_lib
from dba_plugin.dba_core.lib.access import host_keys
from dba_plugin.dba_core.lib.cluster import dashboards
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.manager_client import SOCKET
from dba_plugin.dba_core.lib.packages import layout, settings as package_settings
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests.fixtures import task_ended

DEPLOY_SECONDS = 1800


def _vendor_factory():
    proxmox = pytest.importorskip("dba_plugin.vendor_proxmox.vendor")
    key_text, endpoint = os.environ.get("DBA_TEST_PROXMOX_API_KEY"), os.environ.get("DBA_TEST_PROXMOX_ENDPOINT")
    if not key_text or not endpoint:
        pytest.skip("no stored proxmox key of the project default")

    def open_vendor(name, project=None, context=None, endpoint_=None, **kwargs):
        assert name == "proxmox" and project == "default"
        return proxmox.Proxmox(api_key=key_text, project="default", endpoint=json.loads(endpoint))
    return open_vendor


@pytest.fixture
def proxmox(monkeypatch, tmp_path):
    open_vendor = _vendor_factory()
    shared = open_vendor("proxmox", "default")
    monkeypatch.setattr(operations, "open_vendor", open_vendor)
    monkeypatch.setattr(operations, "shared_vendor", lambda *args, **kwargs: shared)
    yield shared


def _public_key() -> str:
    path = os.path.expanduser(os.environ.get("DBA_TEST_PROXMOX_KEY") or "~/.ssh/id_rsa.pub")
    if not os.path.isfile(path):
        pytest.skip(f"no public key at {path}")
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def _project(tmp_path, name: str, kind: str, nodes: int) -> str:
    document = doc_lib.new_document(name, "11.8", kind, nodes)
    design = document["design"]
    design["ssh_keys"] = {"me": _public_key()}
    design["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    target = {"vendor": "proxmox", "project": "default", "groups": {"db": {"size": "1c-1g", "disk_gb": 8}}}
    if os.environ.get("DBA_TEST_PROXMOX_JUMP"):
        target["jump_host"] = os.environ["DBA_TEST_PROXMOX_JUMP"]
    document["targets"] = {"lab": target}
    path = str(tmp_path / f"{name}.topology.json")
    doc_lib.save(path, doc_lib.with_deployment_ids(document))
    return path


def _ended(answer) -> dict:
    snapshot = task_ended(answer, timeout=DEPLOY_SECONDS)
    assert snapshot["status"] == task_manager.COMPLETED, (snapshot.get("error"), snapshot["messages"][-15:])
    return snapshot["result"]


def _deploy(path, files) -> dict:
    return _ended(deployments.run_action("deploy", path, "lab", store=files))


def _command(path, files, action, node) -> dict:
    return _ended(deployments.run_action(action, path, "lab", node=node, store=files))


def _delete(path, files, name) -> None:
    _ended(deployments.run_action("delete", path, "lab", confirm=f"{name}/lab", store=files,
                                  options={"confirm_project": "default"}))


def _state(path, files) -> str:
    return deployments.get_deployment(path, "lab", store=files)["state"]


def _until(read, wanted: str, seconds: float) -> str:
    deadline = time.monotonic() + seconds
    while (state := read()) != wanted and time.monotonic() < deadline:
        time.sleep(5)
    return state


def _until_state(path, files, wanted: str, seconds: float) -> str:
    return _until(lambda: _state(path, files), wanted, seconds)


def _admin(vendor, vm: dict, *argv, stdin=None, seconds: float = 60) -> str:
    """Runs a command as root over plain SSH as the admin user, through the
    jump host where one is set, with an open file as its input; its output."""
    addresses = vendor.addresses("vms", vendor.current_status("vms", vm))
    address = addresses["public"] or addresses["private"]
    assert address, f"no address of {vm}"
    jump_host = os.environ.get("DBA_TEST_PROXMOX_JUMP") if vendor.name == "proxmox" else None
    jump = ["-J", jump_host] if jump_host else []
    options = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]
    # ssh joins its arguments into one command line for the remote shell: each is quoted for it
    done = subprocess.run(["ssh", *options, *jump, f"dba@{address.split('/')[0]}", "sudo", "-n",
                           *map(shlex.quote, argv)],
                          check=False, timeout=seconds, capture_output=True, text=True,
                          stdin=stdin or subprocess.DEVNULL)
    assert done.returncode == 0, (done.returncode, argv[:3], done.stderr[-800:], done.stdout[-400:])
    return done.stdout


def _crash(vendor, vm: dict) -> None:
    """Crashes a member's server as a fault would (SIGSEGV)."""
    _admin(vendor, vm, "systemctl", "kill", "--signal=SIGSEGV", "--", "dba-mariadb.service")


def _reboot(vendor, *vms: dict) -> None:
    """Reboots guests at the same moment, each from inside, and waits until
    each answers after its boot."""
    def booted(vm):
        return _admin(vendor, vm, "stat", "-c", "%Y", "/proc/1").strip()

    def back(vm):
        try:
            return booted(vm) != before[vm["name"]]
        except (subprocess.SubprocessError, AssertionError):
            return False   # down, or without its address yet

    before = {vm["name"]: booted(vm) for vm in vms}
    # at one moment for all, not by a timer: systemd may let one elapse up to a minute late, and a Galera set
    # survives where the first is back before the last goes down
    moment = int(time.time()) + 5 + 5 * len(vms)
    for vm in vms:
        _admin(vendor, vm, "systemd-run", "sh", "-c", f"until [ `date +%s` -ge {moment} ]; do sleep 0.1; done; systemctl reboot")
    assert time.time() < moment, "the reboots were not all set up in time"
    deadline = time.monotonic() + 180
    for vm in vms:
        while not back(vm):
            assert time.monotonic() < deadline, f"{vm['name']} is not back after a reboot"
            time.sleep(3)


_BOOTED = ("stat", "-c", "%Y", "/proc/1")
# What an update that needs a reboot leaves behind, gone with the reboot.
_ASK_REBOOT = ("touch", "/run/reboot-required")


def _update_os(path, files) -> dict:
    """Runs update_os on the deployment, prints how long its stages took, and answers its result."""
    result = _ended(deployments.run_action("update_os", path, "lab", store=files))
    print("update_os:", result["summary"], *[f"{s['name']}: {s['status']}" for s in result["stages"]], sep="\n  ")
    with pytest.raises(DbaError, match="No installed update needs"):
        deployments.run_action("update_os", path, "lab", store=files)
    return result


def _unit(vendor, vm: dict) -> tuple:
    """Whether the server's unit is active, and whether it is enabled."""
    shown = _admin(vendor, vm, "systemctl", "show", "--property=ActiveState,UnitFileState", "--",
                   "dba-mariadb.service")
    values = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
    return values["ActiveState"], values["UnitFileState"]


def _until_unit(vendor, vm: dict, wanted: str, seconds: float) -> str:
    return _until(lambda: _unit(vendor, vm)[0], wanted, seconds)


def _read_only(vendor, vm: dict) -> str:
    return _admin(vendor, vm, "mariadb", "-N", "-B", "-e", "SELECT @@global.read_only").strip()


def _cut_ssh(vendor, vm: dict, seconds: int) -> None:
    """Stops a guest's sshd, so that node access cannot reach it while its
    server runs on; a timer starts it again after ``seconds``."""
    _admin(vendor, vm, "systemd-run", f"--on-active={seconds}", "--unit=dba-test-ssh-back", "sh", "-c",
           "systemctl start ssh.socket; systemctl start ssh.service; true")
    _admin(vendor, vm, "sh", "-c", "(sleep 1; systemctl stop ssh.socket ssh.service) >/dev/null 2>&1 &")


def _succeeded(result: dict) -> list:
    return [s["name"] for s in result.get("stages") or [] if s["status"] == "succeeded"]


def _sweep(vendor, name: str) -> None:
    """Deletes every guest the run's topology left, whatever happened: looked
    for again where there were some, since a guest created just before a
    failure is not listed yet."""
    while found := vendor.list_objects("vms", {"dba_topology": name}):
        for vm in found:
            try:
                vendor.delete_found("vms", vm)
            except Exception as e:  # noqa: BLE001 - the sweep goes on
                print(f"could not delete {vm['name']}: {e}")
                return
        time.sleep(15)


@pytest.mark.proxmox
def test_an_async_node_on_a_proxmox_container(proxmox, tmp_path):
    name = f"dbatest-a{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "async", 1)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    try:
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        record = files.list_records()[0]
        node = f"{name}-lab-db-1"
        deployment_id = doc_lib.load(path)["deployments"]["lab"]["deployment_id"]
        assert record["deployment_id"] == deployment_id, "the deployment runs under the id the file holds"
        [vm] = proxmox.list_objects("vms", {"dba_topology": name})
        assert vm["labels"]["dba_deployment"] == doc_lib.deployment_label(deployment_id)
        made = doc_lib.load(path)["deployments"]["lab"]["host_keys"]
        assert set(made) == {node} and record["made_host_keys"] == made, "the host key made for it is in the file"
        assert record.get("host_keys", {}) == {}, "and no key was taken on first contact"
        # a colleague's machine, with the file only, reaches it checking that key
        colleague = store_lib.FileStore(str(tmp_path / "colleague" / "deployments.json"))
        deployment = deployments._find(colleague, path, "lab")
        provider = deployments._provider(proxmox, deployment.deployment_id, deployment, colleague)
        assert provider.login.host_keys == {node: host_keys.fingerprint(made[node])}
        [found] = provider.nodes()
        access = provider.access(found)
        try:
            assert access.connect() == host_keys.fingerprint(made[node]) and not access.host_key_is_new
        finally:
            access.close()
        assert bool(record.get("jump_host_keys")) == bool(os.environ.get("DBA_TEST_PROXMOX_JUMP"))
        history = files.list_history(record["deployment_id"])
        assert any(stage["name"] == f"Install the server on {node}" for stage in history[0]["stages"])

        assert _command(path, files, "stop", node)["state"] != "ok"
        assert _command(path, files, "start", node)["state"] == "ok"
        assert files.list_history(record["deployment_id"])[0]["lock_node"] == node, "held on the node"

        again = _deploy(path, files)
        assert again["state"] == "ok"
        stages = {s["name"]: s["status"] for s in files.list_history(record["deployment_id"])[0]["stages"]}
        assert stages[f"Install the server on {node}"] == "skipped", "a second deploy finds the server there"
        _delete(path, files, name)
        assert files.list_records() == []
        assert doc_lib.load(path)["deployments"]["lab"] == {"deployment_id": deployment_id}, "the id stays"
    finally:
        _sweep(proxmox, name)


@pytest.mark.proxmox
def test_a_node_is_installed_from_a_package_repository(proxmox, tmp_path, monkeypatch):
    """With downloads off: this machine fetches nothing. The node still
    takes its operating system packages from its Debian mirror."""
    version = server_packages.newest_of_series("11.8", server_packages.published_versions(("linux-x64",)))
    package = server_packages.fetch_package(version, "linux-x64")
    share = tmp_path / "share"
    share.mkdir()
    package_settings.write(str(share), downloads=False)
    package_settings.open_repository().add("mariadb-server", version, "linux-x64", [package])

    def refuse(url, *args, **kwargs):
        raise AssertionError(f"downloads {url}")
    monkeypatch.setattr(server_packages.urllib.request, "urlopen", refuse)

    name = f"dbatest-p{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "async", 1)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    try:
        assert _deploy(path, files)["state"] == "ok"
        _delete(path, files, name)
    finally:
        _sweep(proxmox, name)


@pytest.mark.proxmox
def test_a_galera_set_across_the_cluster(proxmox, tmp_path):
    name = f"dbatest-g{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "galera", 3)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    try:
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        vms = deployments.get_deployment(path, "lab", detail="resources", store=files)["resources"]["vms"]
        hosts = sorted(vm["location"] for vm in vms)
        assert len(set(hosts)) == 3, f"one member per host: {hosts}"

        killed = _command(path, files, "kill", f"{name}-lab-db-2")
        assert killed["state"] == "degraded", killed["state"]
        time.sleep(15)
        assert _state(path, files) == "degraded", "the kill stopped the unit: systemd did not start it again"
        repaired = _deploy(path, files)
        assert repaired["state"] == "ok", repaired
        assert repaired["sets"]["main"]["state"] == "ok"

        crashed = next(vm for vm in vms if vm["name"] == f"{name}-lab-db-3")
        _crash(proxmox, crashed)
        time.sleep(2)
        assert _state(path, files) != "ok", "the crashed member is down until systemd starts it again"
        assert _until_state(path, files, "ok", 300) == "ok", "systemd started the crashed server again"
        journal = _admin(proxmox, crashed, "journalctl", "-u", "dba-mariadb.service", "--no-pager", "-o", "cat")
        after = journal[journal.rindex("got signal 11"):]
        assert "Cleaning the existing datadir" not in after, \
            "the start recovered the crashed member's position: it rejoined without a full state transfer"

        # two members killed and a deploy right away: it waits until the survivor drops them from its view
        for member in (2, 3):
            _command(path, files, "kill", f"{name}-lab-db-{member}")
        quorum = _deploy(path, files)
        assert quorum["state"] == "ok", quorum
        print("quorum stages:", _succeeded(quorum))
        assert f"Re-form the quorum of `main` on {name}-lab-db-1" in _succeeded(quorum)

        # every member killed: the recovery reads their last positions with --wsrep-recover on the stopped units
        for member in (1, 2, 3):
            _command(path, files, "kill", f"{name}-lab-db-{member}")
        recovered = _deploy(path, files)
        assert recovered["state"] == "ok", recovered
        print("recovery stages:", _succeeded(recovered))
        assert any(stage.startswith("Bootstrap `main` from ") for stage in _succeeded(recovered))

        # a member node access cannot reach: deploy goes on without it, and a later one finds it again
        lost = next(vm for vm in vms if vm["name"] == f"{name}-lab-db-3")
        _cut_ssh(proxmox, lost, 120)
        time.sleep(3)
        snapshot = task_ended(deployments.run_action("deploy", path, "lab", store=files),
                              timeout=DEPLOY_SECONDS)
        assert snapshot["status"] == task_manager.COMPLETED, (snapshot.get("error"), snapshot["messages"][-15:])
        warnings = [m["text"] for m in snapshot["messages"] if m["level"] == "warning"]
        assert any(f"`{name}-lab-db-3` does not answer" in text for text in warnings), warnings
        time.sleep(130)
        assert _deploy(path, files)["state"] == "ok"
        _delete(path, files, name)
    finally:
        _sweep(proxmox, name)


class _GatewayPort:
    """A port of this machine that leads to the SSH port of a run's gateway
    through ``DBA_TEST_PROXMOX_JUMP``: each connection looks the gateway's
    address up, which is known only once the deploy created it, and may be
    another one once a deploy made it again."""

    def __init__(self, vendor, gateway: str):
        self.vendor, self.gateway = vendor, gateway
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._forward, args=(connection,), daemon=True).start()

    def _forward(self, connection):
        with connection:
            try:
                found = [vm for vm in self.vendor.list_objects("vms") if vm["name"] == self.gateway]
                address = found and self.vendor.addresses(
                    "vms", self.vendor.current_status("vms", found[0]))["public"]
            except DbaError:
                return   # deleted meanwhile
            if not address:
                return
            subprocess.run(["ssh", "-o", "BatchMode=yes", "-W", f"{address}:22",
                            os.environ["DBA_TEST_PROXMOX_JUMP"]],
                           stdin=connection, stdout=connection, stderr=subprocess.DEVNULL, check=False)

    def close(self):
        self.server.close()


@pytest.mark.proxmox
def test_a_set_on_a_private_network_behind_the_management_node(proxmox, tmp_path):
    """On the cluster's VNet dbanet (``DBA_TEST_PROXMOX_NETWORK``), which
    ``dba.vendor.proxmox.createPrivateNetwork`` creates."""
    network = os.environ.get("DBA_TEST_PROXMOX_NETWORK") or "dbanet"
    if network not in [item["name"] for item in proxmox.object_info("vms")["private_networks"]]:
        pytest.skip(f"the cluster has no private network {network} for this token")
    name = f"dbatest-n{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "async", 2)
    gateway = f"{name}-lab-mgmt-1"
    port = _GatewayPort(proxmox, gateway) if os.environ.get("DBA_TEST_PROXMOX_JUMP") else None
    document = doc_lib.load(path)
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring"], "count": 1}
    target = document["targets"]["lab"]
    target.update(private_network=network)
    target["groups"]["mgmt"] = {"size": "1c-1g", "disk_gb": 10}
    target.pop("jump_host", None)
    if port:
        target["jump_host"] = f"127.0.0.1:{port.port}"
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))

    def run(node, *argv):
        deployment = deployments._find(files, path, "lab")
        provider = deployments._provider(proxmox, deployment.deployment_id, deployment, files)
        access = provider.access(next(n for n in provider.nodes() if n["name"] == node))
        try:
            answer = access.run(list(argv), as_root=True, timeout=60)
            return answer.exit_code, answer.stdout.decode()
        finally:
            access.close()

    def set_state():
        return deployments.get_deployment(path, "lab", store=files)["sets"]["main"]["state"]

    def rebooted(node, when):
        try:
            return run(node, "stat", "-c", "%Y", "/proc/1")[1] not in ("", when)
        except DbaError:
            return False   # down, or without its address yet

    def server_pids():
        return [run(node, "systemctl", "show", "-p", "MainPID", "dba-mariadb")[1] for node in databases]

    def update_results():
        nodes = deployments.get_deployment(path, "lab", store=files)["nodes"]
        return {node["name"]: (node["os_updates"] or {}).get("result") for node in nodes}

    def updates(node):
        """Whether apt gets every index, those of the security updates too: it only warns of one it does not."""
        return run(node, "apt-get", "-q", "-o", "APT::Update::Error-Mode=any", "update")[0] == 0

    def reaches_outside(node):
        return run(node, "timeout", "8", "bash", "-c", "exec 3<>/dev/tcp/deb.debian.org/80")[0] == 0 or \
            run(node, "timeout", "8", "bash", "-c", "exec 3<>/dev/tcp/1.1.1.1/443")[0] == 0

    try:
        result = _deploy(path, files)
        assert result["sets"]["main"]["state"] == "ok", result
        vms = {vm["name"]: proxmox.addresses("vms", proxmox.current_status("vms", vm))
               for vm in proxmox.list_objects("vms", {"dba_topology": name})}
        assert vms[gateway]["public"] and vms[gateway]["private"]
        databases = [f"{name}-lab-db-{index}" for index in (1, 2)]
        assert [vms[node]["public"] for node in databases] == [None, None], "on the private network only"
        for node in databases:
            assert run(node, "cat", "/sys/class/net/eth0/mtu") == (0, "1450\n")
        made = doc_lib.load(path)["deployments"]["lab"]["host_keys"]
        assert set(made) == set(vms), "each node's host key was made here"
        record = files.list_records()[0]
        assert not record.get("jump_host_keys") and not record.get("host_keys"), "and none taken on first contact"

        assert _deploy(path, files)["sets"]["main"]["state"] == "ok"
        stages = {s["name"]: s["status"] for s in files.list_history(record["deployment_id"])[0]["stages"]}
        assert stages[f"Set up the gateway {gateway}"] == "skipped"
        assert stages[f"Set the packet size of the private network on {databases[0]}"] == "skipped"
        assert stages[f"Serve the package repository on {gateway}"] == "skipped"
        assert stages[f"Set where {databases[0]} gets Debian's packages"] == "skipped"

        # the network is closed: what was installed on the database nodes came from the gateway
        assert reaches_outside(gateway) and not any(reaches_outside(node) for node in databases)
        held = run(gateway, "find", package_server.ROOT, "-name", "*.tar.gz")[1]
        assert "/mariadb-server/" in held, held
        assert run(gateway, "runuser", "-u", "nobody", "--", "ls", package_server.ROOT)[0] == 0, "for every user there"
        assert updates(databases[0])

        # and so do their daily security updates: the last member goes first, the other waits for its server
        timers = {node: run(node, "systemctl", "cat", "mariadb-dba-os-updates.timer", "mariadb-dba-os-updates.service")[1]
                  for node in vms}
        assert ["01:00" in timers[node] for node in (*databases, gateway)] == [False, True, False]
        assert f"{vms[databases[1]]['private'].partition('/')[0]} 3306" in timers[databases[0]]
        assert set(update_results().values()) == {"waiting"}
        servers = server_pids()
        for node in (databases[1], databases[0], gateway):
            run(node, "systemctl", "start", "--no-block", "mariadb-dba-os-updates")
        assert _until(lambda: set(update_results().values()), {"ok"}, 600) == {"ok"}
        assert server_pids() == servers, "MariaDB was not restarted"
        print("updates:", [node["os_updates"] for node in deployments.get_deployment(path, "lab", store=files)["nodes"]])

        # a new connection that enters by the gateway's outer device is dropped
        rules = run(gateway, "nft", "list", "ruleset")[1]
        assert "policy drop" in rules and "masquerade" not in rules
        # after a restart of the gateway and of a node everything is as it was
        started = {node: run(node, "stat", "-c", "%Y", "/proc/1")[1] for node in (databases[1], gateway)}
        for node in started:
            run(node, "systemd-run", "--on-active=2", "systemctl", "reboot")
        assert _until(lambda: all(rebooted(node, when) for node, when in started.items()), True, 180)
        assert run(databases[1], "cat", "/sys/class/net/eth0/mtu") == (0, "1450\n")
        assert updates(databases[1]), "the repository is back"
        assert _until(set_state, "ok", 90) == "ok", "the server started with its node"

        # what asks for a reboot is rebooted one at a time, the gateway last, over which all of it is reached
        started = {node: run(node, *_BOOTED)[1] for node in vms}
        for node in vms:
            run(node, *_ASK_REBOOT)
        result = _update_os(path, files)
        assert result["state"] == "ok" and "The writer of `main` moved" in result["summary"]
        assert [s["name"] for s in result["stages"] if s["name"].startswith("Reboot ")] == [
            f"Reboot {node}" for node in (databases[1], databases[0], gateway)]
        assert all(run(node, *_BOOTED)[1] != when for node, when in started.items())
        assert _deploy(path, files)["state"] == "ok", "the lock is free, and nothing is left to do"

        # a gateway deleted by someone else: the nodes behind it do not answer, and a deploy brings it back
        [found] = [vm for vm in proxmox.list_objects("vms", {"dba_topology": name}) if vm["name"] == gateway]
        proxmox.delete_found("vms", found)
        assert set_state() != "ok"
        assert _deploy(path, files)["sets"]["main"]["state"] == "ok"

        # a gateway made again is where the nodes behind it look for it
        document = doc_lib.load(path)
        document["targets"]["lab"]["groups"]["mgmt"]["size"] = "1c-2g"
        document["targets"]["lab"].update(internet=True, os_updates=False)
        doc_lib.save(path, document)
        assert _deploy(path, files)["sets"]["main"]["state"] == "ok"
        [again] = [vm for vm in proxmox.list_objects("vms", {"dba_topology": name}) if vm["name"] == gateway]
        assert again["properties"]["size"] == "1c-2g"
        assert proxmox.addresses("vms", proxmox.current_status("vms", again))["private"] == vms[gateway]["private"]
        assert updates(databases[0]), "and their packages"
        assert reaches_outside(databases[0]), "the file opens the network now"
        assert set(update_results().values()) == {None}, "and ends the updates"
        _delete(path, files, name)
        assert proxmox.list_objects("vms", {"dba_topology": name}) == []
    finally:
        _sweep(proxmox, name)
        if port:
            port.close()


@pytest.mark.proxmox
def test_an_async_sets_servers_start_with_their_nodes(proxmox, tmp_path):
    name = f"dbatest-b{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "async", 2)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    try:
        assert _deploy(path, files)["state"] == "ok"
        vms = {vm["name"]: vm for vm in proxmox.list_objects("vms", {"dba_topology": name})}
        writer, replica = vms[f"{name}-lab-db-1"], vms[f"{name}-lab-db-2"]

        _reboot(proxmox, replica)
        assert _until_state(path, files, "ok", 90) == "ok", "the replica came back and replicates by itself"

        # stopped on purpose: it stays down through a reboot, until it is started
        _command(path, files, "stop", replica["name"])
        _reboot(proxmox, replica)
        time.sleep(15)
        assert _unit(proxmox, replica) == ("inactive", "disabled")
        assert _command(path, files, "start", replica["name"])["state"] == "ok"
        assert _unit(proxmox, replica) == ("active", "enabled")

        # a node set up before servers started at boot: the plan says so, a deploy enables it without a restart
        _admin(proxmox, replica, "systemctl", "disable", "dba-mariadb.service")
        pid = _admin(proxmox, replica, "systemctl", "show", "--property=MainPID", "--", "dba-mariadb.service")
        assert _deploy(path, files)["state"] == "ok"
        assert _unit(proxmox, replica) == ("active", "enabled")
        assert pid == _admin(proxmox, replica, "systemctl", "show", "--property=MainPID", "--", "dba-mariadb.service")

        # the writer comes back read-only: a start of the set gives it the writes again
        _reboot(proxmox, writer)
        assert _until_unit(proxmox, writer, "active", 60) == "active"
        time.sleep(10)
        assert (_read_only(proxmox, writer), _read_only(proxmox, replica)) == ("1", "1")
        assert _state(path, files) != "ok"
        assert _ended(deployments.run_action("start", path, "lab", set_name="main", store=files))["state"] == "ok"
        assert (_read_only(proxmox, writer), _read_only(proxmox, replica)) == ("0", "1")
        _delete(path, files, name)
    finally:
        _sweep(proxmox, name)


class _Grafana:
    """A node's Grafana through the tunnel the status names, on a free port."""

    def __init__(self, endpoint: dict):
        self.port = _free_port()
        self.path = urllib.parse.urlsplit(endpoint["url"]).path
        words = shlex.split(endpoint["tunnel"])
        at = words.index("-L") + 1
        words[at] = f"{self.port}:{words[at].partition(':')[2]}"
        self.process = subprocess.Popen([words[0], "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o",
                                         "UserKnownHostsFile=/dev/null", *words[1:]], stderr=subprocess.DEVNULL)

    def query(self, query: str, until=bool, seconds: float = 60) -> dict:
        """What a query answers by node, once ``until`` says it is there."""
        url = (f"http://127.0.0.1:{self.port}{self.path}api/datasources/proxy/uid/{dashboards.DATASOURCE}/api/v1/query?"
               + urllib.parse.urlencode({"query": query}))
        deadline, found = time.monotonic() + seconds, {}
        while True:
            try:
                with urllib.request.urlopen(url, timeout=20) as answer:
                    found = {r["metric"].get("instance"): float(r["value"][1])
                             for r in json.loads(answer.read())["data"]["result"]}
            except OSError:
                pass   # the tunnel, or Grafana, is not there yet
            if until(found) or time.monotonic() > deadline:
                return found
            time.sleep(2)

    def close(self) -> None:
        self.process.terminate()
        self.process.wait(timeout=10)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.proxmox
def test_the_management_node_monitors_a_set_of_vms(proxmox, tmp_path):
    name = f"dbatest-m{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "async", 2)
    document = doc_lib.load(path)
    document["design"]["groups"]["db"]["components"] = ["mariadb", "agent"]
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring"], "count": 1}
    document["design"]["components"] = {"agent": {"interval": 5}}
    document["targets"]["lab"]["groups"]["mgmt"] = {"size": "1c-2g", "disk_gb": 10}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    db, mgmt, grafana = [f"{name}-lab-db-{i}" for i in (1, 2)], f"{name}-lab-mgmt-1", None
    try:
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        assert deployments.get_deployment(path, "lab", detail="plan", store=files)["changes"] == []
        vms = {vm["name"]: vm for vm in proxmox.list_objects("vms", {"dba_topology": name})}
        [endpoint] = [e for e in result["endpoints"] if e["component"] == "monitoring"]
        grafana = _Grafana(endpoint)
        up = grafana.query("mysql_up", lambda found: len(found) == 2 and all(found.values()))
        assert up == dict.fromkeys(db, 1.0), up
        time.sleep(15)   # rates need a few samples
        unanswered = [(board, title) for board, title, query in dashboards.queries() if board != "galera" and not
                      grafana.query(query.replace("$node", ".*").replace("$__rate_interval", "1m"), seconds=20)]
        assert unanswered == []
        listening = _admin(proxmox, vms[mgmt], "ss", "-Hltn")
        addresses = [line.split()[3].rpartition(":") for line in listening.splitlines()]
        open_to_others = {port for host, _, port in addresses if not host.startswith(("127.", "[::1]"))}
        assert open_to_others - {"22", "53", "5355"} == {"4318"}, listening

        agent = _admin(proxmox, vms[db[0]], "systemctl", "show", "--property=MainPID", "--", "dba-agent.service")
        _ended(deployments.run_action("set_collection", path, "lab", node=db[0], store=files,
                                      options={"interval": 1, "duration": 25}))
        samples = grafana.query("count_over_time(mysql_up[12s])", lambda found: found.get(db[0], 0) >= 9, 20)
        assert samples.get(db[0], 0) >= 9 and samples.get(db[1], 0) <= 4, samples
        time.sleep(15)
        shown = _admin(proxmox, vms[db[0]], "systemctl", "show", "--property=LoadState", "--", "dba-agent_fast.service")
        assert shown.strip() == "LoadState=not-found", "it ended by itself"
        assert agent == _admin(proxmox, vms[db[0]], "systemctl", "show", "--property=MainPID", "--",
                               "dba-agent.service")

        grafana.close()
        _reboot(proxmox, vms[mgmt], vms[db[1]])
        assert _until_state(path, files, "ok", 90) == "ok", "everything started with its node"
        grafana = _Grafana(endpoint)
        assert set(grafana.query("mysql_up", lambda found: len(found) == 2)) == set(db)

        document = doc_lib.load(path)
        document["design"]["groups"]["db"]["components"] = ["mariadb"]
        del document["design"]["components"]
        doc_lib.save(path, document)
        assert _deploy(path, files)["state"] == "ok"
        assert "dba-agent" not in _admin(proxmox, vms[db[0]], "systemctl", "list-units", "--all", "--no-legend", "dba-*")
        _delete(path, files, name)
    finally:
        if grafana:
            grafana.close()
        _sweep(proxmox, name)


@pytest.fixture
def workbench_template(proxmox):
    """Skips the test where no host of the cluster has the Workbench's template."""
    if not any(image["name"].startswith("debian-13-mariadb-shell-workbench")
               for image in proxmox.object_info("vms")["images"]):
        pytest.skip("no host has the Workbench's template")


def _workbench_account(vendor, vm, user: str) -> None:
    """A user's account, as the spawner makes it at the first sign-in."""
    _admin(vendor, vm, "useradd", "--create-home", "--groups", "workbench", "-K", "UID_MIN=10000", user)


def _workbench_get(proxmox, vm, host, at, *options) -> str:
    """The status of a page of the Workbench, asked for on its node over verified TLS; 000 without an answer."""
    return _admin(proxmox, vm, "sh", "-c", "curl -s -o /dev/null -w '%{http_code}' --cacert "
                  f"/etc/mariadb-shell-workbench/own-ca/ca.crt --resolve {host}:443:127.0.0.1 {' '.join(options)} "
                  f"https://{host}{at} || true")


def _workbench_answers(proxmox, vm, host) -> list:
    """What the front page, unsigned in, and the login's realm answer."""
    return [_workbench_get(proxmox, vm, host, at) for at in ("/", "/sso/realms/workbench")]


def _workbench_login(proxmox, vm, host) -> str:
    """What a sign-in is led to: Keycloak answers 400 where it would not lead back to this host."""
    return _workbench_get(proxmox, vm, host, "/oauth2/start", "-L")


def _workbench_logins(proxmox, vm) -> dict:
    """The users the Workbench's Keycloak lets in, and its managers."""
    said = _admin(proxmox, vm, "bash", "-c", """cd /opt/mariadb-shell-workbench/deploy/Debian
. ./keycloak-login.sh 2>/dev/null
kc get users -r "$REALM" | jq -c '[.[] | select(.enabled) | .username] | sort'
kc get "groups/$(group_id workbench-managers)/members" -r "$REALM" | jq -c '[.[].username] | sort'""")
    users, managers = [json.loads(line) for line in said.splitlines() if line.startswith("[")]
    return {"users": users, "managers": managers}


@pytest.mark.proxmox
def test_the_workbench_on_the_gateway_of_a_private_network(proxmox, tmp_path, workbench_template):
    network = os.environ.get("DBA_TEST_PROXMOX_NETWORK") or "dbanet"
    if network not in [item["name"] for item in proxmox.object_info("vms")["private_networks"]]:
        pytest.skip(f"the cluster has no private network {network} for this token")
    name = f"dbatest-x{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "async", 1)
    gateway = f"{name}-lab-mgmt-1"
    port = _GatewayPort(proxmox, gateway) if os.environ.get("DBA_TEST_PROXMOX_JUMP") else None
    document = doc_lib.load(path)
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring", "workbench"], "count": 1}
    document["design"]["components"] = {"workbench": {"users": ["alice"]}}
    target = document["targets"]["lab"]
    target.update(private_network=network)
    target["groups"]["mgmt"] = {"size": "2c-4g", "disk_gb": 16}
    target.pop("jump_host", None)
    if port:
        target["jump_host"] = f"127.0.0.1:{port.port}"
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    try:
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        vm = next(v for v in proxmox.list_objects("vms", {"dba_topology": name}) if v["name"] == gateway)
        [endpoint] = [e for e in result["endpoints"] if e["component"] == "workbench"]
        assert endpoint["address"] == proxmox.addresses("vms", proxmox.current_status("vms", vm))["public"]
        host = endpoint["names"][0]
        assert _workbench_answers(proxmox, vm, host)[1] == "200" == _workbench_login(proxmox, vm, host)
        plan = deployments.get_deployment(path, "lab", detail="plan", store=files)
        assert plan["changes"] == [], plan
        _delete(path, files, name)
    finally:
        _sweep(proxmox, name)
        if port:
            port.close()


@pytest.mark.proxmox
def test_the_management_node_has_the_workbench(proxmox, tmp_path, workbench_template):
    name = f"dbatest-w{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "async", 1)
    document = doc_lib.load(path)
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring", "workbench"], "count": 1}
    document["design"]["components"] = {"workbench": {"users": ["alice"], "managers": ["alice"]}}
    document["targets"]["lab"]["groups"]["mgmt"] = {"size": "2c-4g", "disk_gb": 16}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    mgmt = f"{name}-lab-mgmt-1"
    host = f"{mgmt}.internal"

    def answers(vm, host=host) -> list:
        return _workbench_answers(proxmox, vm, host)

    def users(vm) -> list:
        listed = _admin(proxmox, vm, "cut", "-d ", "-f1", "/etc/mariadb-shell-workbench/initial-passwords")
        return listed.split()

    def edit(change) -> None:
        document = doc_lib.load(path)
        change(document["design"])
        doc_lib.save(path, document)

    def changes() -> list:
        plan = deployments.get_deployment(path, "lab", detail="plan", store=files)
        return [(c["op"], c["name"]) for c in plan["changes"] if c["what"] == "component"]

    try:
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        assert changes() == []
        vm = next(v for v in proxmox.list_objects("vms", {"dba_topology": name}) if v["name"] == mgmt)
        [endpoint] = [e for e in result["endpoints"] if e["component"] == "workbench"]
        assert endpoint["url"] == f"https://{host}/" and endpoint["names"] == [host, f"webview.{host}"]
        front, login = answers(vm)
        assert front in ("302", "401", "403") and login == "200", (front, login)
        assert users(vm) == ["alice"] and _workbench_login(proxmox, vm, host) == "200"
        assert _workbench_logins(proxmox, vm) == {"users": ["alice"], "managers": ["alice"]}

        # Grafana is behind the same login; it runs as no user of the node could, below port 1024
        [grafana] = [e for e in result["endpoints"] if e["component"] == "monitoring"]
        assert grafana["url"] == f"https://{host}/grafana/" and "tunnel" not in grafana
        assert _workbench_get(proxmox, vm, host, "/grafana/") == "302"
        assert "/grafana/" in _admin(proxmox, vm, "curl", "-s", "http://127.0.0.1:845/grafana/")

        # an account as the spawner makes it, with something running that outlives the IDE
        _workbench_account(proxmox, vm, "alice")
        _admin(proxmox, vm, "systemd-run", "--uid=alice", "--unit=left-by-alice", "sleep", "3600")
        edit(lambda design: design["components"]["workbench"].update(users=["bob"], managers=["bob"]))
        assert changes() == [("configure", f"{mgmt}/workbench")]
        result = _deploy(path, files)
        assert result["state"] == "ok" and users(vm) == ["alice", "bob"]
        plan = deployments.get_deployment(path, "lab", detail="plan", store=files)
        assert plan["changes"] == [], plan
        assert _workbench_logins(proxmox, vm) == {"users": ["bob"], "managers": ["bob"]}
        assert _admin(proxmox, vm, "sh", "-c", "pgrep -u alice | wc -l").strip() == "0"
        assert _admin(proxmox, vm, "cat", "/etc/mariadb-shell-workbench/disabled-users").split() == ["alice"]

        _ended(deployments.run_action("stop", path, "lab", component=f"{mgmt}/workbench", store=files))
        assert _state(path, files) == "degraded" and answers(vm) == ["000", "000"]
        _reboot(proxmox, vm)
        time.sleep(20)
        assert answers(vm) == ["000", "000"], "one stopped stays down"
        # Keycloak has to be ready before it takes a user
        edit(lambda design: design["components"]["workbench"].update(users=["bob", "carol", "alice"]))
        assert _deploy(path, files)["state"] == "ok" and users(vm) == ["alice", "bob", "carol"]
        assert _workbench_logins(proxmox, vm) == {"users": ["alice", "bob", "carol"], "managers": ["bob"]}
        assert _admin(proxmox, vm, "cat", "/etc/mariadb-shell-workbench/disabled-users") == ""
        _ended(deployments.run_action("kill", path, "lab", component=f"{mgmt}/workbench", store=files))
        status = deployments.get_deployment(path, "lab", store=files)
        assert [c["state"] for n in status["nodes"] for c in n["components"] if c["component"] == "workbench"] == [
            "stopped"]
        _ended(deployments.run_action("start", path, "lab", component=f"{mgmt}/workbench", store=files))
        assert _until_state(path, files, "ok", 90) == "ok" and answers(vm)[1] == "200"
        _reboot(proxmox, vm)
        assert _until_state(path, files, "ok", 180) == "ok", "it starts with its node"
        _ended(deployments.run_action("restart", path, "lab", component=f"{mgmt}/workbench", store=files))
        assert _until(lambda: answers(vm)[1], "200", 90) == "200"
        log = deployments.get_deployment(path, "lab", detail="logs", component=f"{mgmt}/workbench", store=files)
        assert log["lines"]

        edit(lambda design: design["groups"]["mgmt"].update(components=["monitoring"]))
        assert changes() == [("delete", f"{mgmt}/workbench")]
        _admin(proxmox, vm, "systemctl", "stop", "oauth2-proxy.service")   # one unit down does not hide the others
        assert _deploy(path, files)["state"] == "ok" and answers(vm) == ["000", "000"] and changes() == []

        # it comes back, by another name, which the login leads back to
        other = f"{name}.example.internal"
        document = doc_lib.load(path)
        document["design"]["groups"]["mgmt"].update(components=["monitoring", "workbench"])
        document["targets"]["lab"]["workbench_host"] = other
        doc_lib.save(path, document)
        assert _deploy(path, files)["state"] == "ok" and changes() == []
        assert answers(vm, other)[1] == "200" and _workbench_login(proxmox, vm, other) == "200"
        _delete(path, files, name)
    finally:
        _sweep(proxmox, name)


@pytest.mark.proxmox
def test_an_installed_workbench_is_upgraded(proxmox, tmp_path, workbench_template, monkeypatch):
    """From the template's version to the newer one of the server package in
    the repository ``DBA_TEST_WORKBENCH_REPOSITORY`` names."""
    packages = os.environ.get("DBA_TEST_WORKBENCH_REPOSITORY")
    if not packages:
        pytest.skip("DBA_TEST_WORKBENCH_REPOSITORY names no package repository with the Workbench's server package")
    name = f"dbatest-u{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "async", 1)
    document = doc_lib.load(path)
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring", "workbench"], "count": 1}
    document["design"]["components"] = {"workbench": {"users": ["alice", "bob"], "managers": ["alice"]}}
    document["targets"]["lab"]["groups"]["mgmt"] = {"size": "2c-4g", "disk_gb": 16}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    mgmt = f"{name}-lab-mgmt-1"
    host, part = f"{mgmt}.internal", f"{mgmt}/workbench"

    def versions() -> list:
        plan = deployments.get_deployment(path, "lab", detail="plan", store=files)
        assert plan["changes"] == [], plan
        return [e["message"] for e in plan["not_applied"] if e["what"] == "version" and e.get("name") == part]

    def installed(vm) -> str:
        return json.loads(_admin(proxmox, vm, "cat", "/opt/mariadb-shell-workbench/package.json"))["version"]

    try:
        assert _deploy(path, files)["state"] == "ok"
        vms = {v["name"]: v for v in proxmox.list_objects("vms", {"dba_topology": name})}
        vm, database = vms[mgmt], vms[f"{name}-lab-db-1"]
        before = installed(vm)
        monkeypatch.setattr(layout, "SHARED_FOLDER", packages)   # read beside this machine's own
        [told] = versions()
        assert f"runs {before}. Apply it with the upgrade action." in told
        logins = _workbench_logins(proxmox, vm)
        server = _admin(proxmox, database, "systemctl", "show", "--property=MainPID", "dba-mariadb.service")
        _workbench_account(proxmox, vm, "alice")
        _admin(proxmox, vm, "sh", "-c", "echo mine > /home/alice/kept")
        began = time.monotonic()
        result = _ended(deployments.run_action("upgrade", path, "lab", component=part, store=files))
        print(f"upgraded in {time.monotonic() - began:.0f} s:", result["summary"])
        after = installed(vm)
        assert after != before and f"runs {after}" in result["summary"] and after in told
        assert _until_state(path, files, "ok", 180) == "ok" and versions() == []
        assert _workbench_logins(proxmox, vm) == logins and _workbench_login(proxmox, vm, host) == "200"
        assert _workbench_get(proxmox, vm, host, "/grafana/") == "302"
        assert _admin(proxmox, vm, "cat", "/home/alice/kept").strip() == "mine"
        kept = _admin(proxmox, vm, "sh", "-c", "stat -c '%a %U' /etc/mariadb-shell-workbench/keycloak-before-upgrade.sql;"
                                               " grep -c 'CREATE TABLE' /etc/mariadb-shell-workbench/keycloak-before-upgrade.sql")
        mode, tables = kept.split("\n")[:2]
        assert mode == "600 root" and int(tables) > 50, kept
        assert server == _admin(proxmox, database, "systemctl", "show", "--property=MainPID", "dba-mariadb.service")
        with pytest.raises(DbaError, match="no newer one"):
            deployments.run_action("upgrade", path, "lab", component=part, store=files)
        _reboot(proxmox, vm)
        assert _until_state(path, files, "ok", 180) == "ok" and _workbench_login(proxmox, vm, host) == "200"
        _delete(path, files, name)
    finally:
        _sweep(proxmox, name)


# What a user of the management node runs there: a call of the library, or the end of the task it starts.
_USERS_CALL = """
import json
from mysqlsh import task_manager
from dba_plugin.dba_core.lib import deployments
from dba_plugin.dba_core.lib.general import DbaError
call, args = json.loads(%r)
try:
    answer = getattr(deployments, call)(**args)
    if "task_id" in answer:
        task = task_manager.get(answer["task_id"])
        while task.status not in task_manager.FINISHED_STATES:
            task.wait_for_change(task.version, 1)
        answer = task.snapshot()
except DbaError as e:
    answer = {"error": str(e)}
print("ANSWER" + json.dumps(answer))
"""


def _as_user(vendor, vm: dict, user: str, call: str, **args) -> dict:
    code = _USERS_CALL % json.dumps([call, args])
    said = _admin(vendor, vm, "runuser", "-u", user, "--", "env", "-C", f"/home/{user}", f"HOME=/home/{user}",
                  "/usr/local/bin/mariadb-shell", "--py", "-e", code, seconds=300)
    [line] = [line for line in said.splitlines() if line.startswith("ANSWER")]
    return json.loads(line.removeprefix("ANSWER"))


def _give_shell(vendor, vm: dict, package: str, tmp_path) -> None:
    """Puts another MariaDB Shell on a management node, with these plugins."""
    plugins = str(tmp_path / "plugins.tar.gz")
    here = os.path.realpath(deployments.__file__).removesuffix("/dba_plugin/dba_core/lib/deployments.py")
    folders = [name for name in ("dba_plugin", "mcp_plugin") if os.path.isdir(os.path.join(here, name))]
    subprocess.run(["tar", "--exclude=__pycache__", "--exclude=.*", "--exclude=tests", "-chzf", plugins, "-C", here,
                    *folders], check=True, env={**os.environ, "COPYFILE_DISABLE": "1"})
    for path, name in ((package, "shell.tar.gz"), (plugins, "plugins.tar.gz")):
        with open(path, "rb") as f:
            _admin(vendor, vm, "sh", "-c", f"cat > /root/{name}", stdin=f, seconds=600)
    _admin(vendor, vm, "sh", "-euc", """home=$(dirname "$(dirname "$(readlink -f /usr/local/bin/mariadb-shell)")")
rm -rf "$home"; mkdir "$home"
tar -xzf /root/shell.tar.gz -C "$home" --strip-components=1 --no-same-owner
cd "$home/lib/mariadb-shell/plugins"
for name in "$@"; do rm -rf "$name"; done
tar -xzf /root/plugins.tar.gz --no-same-owner
chmod -R a+rX "$home"; rm /root/shell.tar.gz /root/plugins.tar.gz""", "sh", *folders, seconds=120)


@pytest.mark.proxmox
def test_the_managers_drive_the_deployment_from_its_workbench(proxmox, tmp_path, workbench_template):
    package = os.environ.get("DBA_TEST_SHELL_PACKAGE")
    if not package:
        pytest.skip("DBA_TEST_SHELL_PACKAGE names no Linux package (.tar.gz) of a MariaDB Shell with SSH sessions")
    name = f"dbatest-m{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "async", 2)
    document = doc_lib.load(path)
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring", "workbench"], "count": 1}
    document["design"]["components"] = {"workbench": {"users": ["alice", "bob"], "managers": ["alice"]}}
    document["targets"]["lab"]["groups"]["mgmt"] = {"size": "2c-4g", "disk_gb": 16}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    mgmt, first, second = (f"{name}-lab-{node}" for node in ("mgmt-1", "db-1", "db-2"))

    def plan() -> dict:
        return deployments.get_deployment(path, "lab", detail="plan", store=files)

    def keys(vm) -> int:
        return int(_admin(proxmox, vm, "sh", "-c", "grep -c ' dba-manager$' /home/dba/.ssh/authorized_keys || true"))

    try:
        assert _deploy(path, files)["state"] == "ok"
        vms = {vm["name"]: vm for vm in proxmox.list_objects("vms", {"dba_topology": name})}
        node = vms[mgmt]
        for user in ("alice", "bob"):   # as the spawner makes them
            _workbench_account(proxmox, node, user)
        _give_shell(proxmox, node, package, tmp_path)
        assert [(c["op"], c["name"]) for c in plan()["changes"]] == [("create", f"{mgmt}/manager")]
        assert _deploy(path, files)["state"] == "ok"
        assert plan()["changes"] == [] and [keys(vm) for vm in vms.values()] == [1] * 3

        def alice(call, **args):
            return _as_user(proxmox, node, "alice", call, **args)

        [listed] = alice("get_deployment")["deployments"]
        its = {"deployment_id": listed["deployment_id"]}
        status = alice("get_deployment", **its)
        assert status["state"] == "ok" and len(status["nodes"]) == 3, status
        for action in ("deploy", "delete", "upgrade"):
            assert "where the project file is kept" in alice("run_action", action=action, **its)["error"]

        moved = alice("run_action", action="switchover", set_name="main", options={"to": second}, **its)
        assert moved.get("status") == "completed" and moved["result"]["state"] == "ok", moved
        assert [_read_only(proxmox, vms[n]) for n in (first, second)] == ["1", "0"]
        restarted = alice("run_action", action="restart", node=first, **its)
        assert restarted.get("status") == "completed", restarted
        assert alice("get_deployment", detail="logs", component=f"{first}/mariadb", **its)["lines"]
        assert "alice" in json.dumps(alice("get_deployment", detail="history", **its))
        assert plan()["changes"] == [], "what a manager did is no difference for the project file's owner"

        # nobody else, by the socket or past it
        assert _as_user(proxmox, node, "bob", "get_deployment") == {"deployments": []}
        for call, args in (("get_deployment", {}), ("run_action", {"action": "stop", "node": first})):
            assert "none of this deployment's managers" in _as_user(proxmox, node, "bob", call, **its, **args)["error"]
        for user, what in (("alice", "ls /var/lib/mariadb-dba-manager"), ("nobody", "test -w " + SOCKET)):
            assert "no" in _admin(proxmox, node, "runuser", "-u", user, "--", "sh", "-c", f"{what} || echo no")

        # the node reboots itself as the last step, and its service ends the operation after that
        def last() -> dict:
            try:
                return alice("get_deployment", detail="history", **its)["records"][0]
            except (DbaError, AssertionError, subprocess.TimeoutExpired, KeyError, ValueError):
                return {}   # the node is down, or its login not ready yet

        started = {n: _admin(proxmox, vm, *_BOOTED) for n, vm in vms.items()}
        for vm in vms.values():
            _admin(proxmox, vm, *_ASK_REBOOT)
        updated = alice("run_action", action="update_os", **its)
        assert updated.get("status") == "completed" and "itself restarts" in updated["result"]["summary"], updated
        began = time.monotonic()
        assert _until(lambda: last().get("status"), "succeeded", 400) == "succeeded", last()
        print(f"the management node finished its own reboot after {time.monotonic() - began:.0f} s:", last())
        assert all(_admin(proxmox, vm, *_BOOTED) != started[n] for n, vm in vms.items())
        assert alice("get_deployment", **its)["operation"] is None, "the lock is released"
        assert alice("get_deployment", **its)["state"] == "ok"

        # in the weekly window it runs by itself: one that began just now
        _admin(proxmox, vms[first], *_ASK_REBOOT)
        before, runs = _admin(proxmox, vms[first], *_BOOTED), last()["id"]
        document = doc_lib.load(path)
        document["targets"]["lab"]["restart_window"] = _admin(proxmox, node, "env", "LC_ALL=C", "date", "+%a %H:%M").strip()
        doc_lib.save(path, document)
        assert _deploy(path, files)["state"] == "ok"
        assert _until(lambda: last().get("id") != runs and last().get("status"), "succeeded", 300) == "succeeded", last()
        assert last()["action"] == "update_os" and "restart_window" in last()["caller"]["user"], last()
        assert _admin(proxmox, vms[first], *_BOOTED) != before

        # taken out of Keycloak's group: refused at the next call
        _admin(proxmox, node, "/opt/mariadb-shell-workbench/deploy/Debian/set-users.sh", "--managers", "")
        assert "none of this deployment's managers" in alice("get_deployment", **its)["error"]

        document = doc_lib.load(path)
        document["design"]["components"]["workbench"]["managers"] = []
        del document["targets"]["lab"]["restart_window"]   # which needs them
        doc_lib.save(path, document)
        assert ("delete", f"{mgmt}/manager") in [(c["op"], c["name"]) for c in plan()["changes"]]
        assert _deploy(path, files)["state"] == "ok" and plan()["changes"] == []
        assert [keys(vm) for vm in vms.values()] == [0] * 3
        gone = _admin(proxmox, node, "sh", "-c", f"ls -d {SOCKET} /var/lib/mariadb-dba-manager 2>/dev/null || true")
        assert gone == "" and alice("get_deployment") == {"deployments": []}
        _delete(path, files, name)
    finally:
        _sweep(proxmox, name)


@pytest.mark.proxmox
def test_two_galera_members_and_an_arbitrator(proxmox, tmp_path, garbd_packages):
    """One member goes on alone with the arbitrator's vote, which comes back
    by itself after a reboot of its node."""
    name = f"dbatest-v{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "galera", 2)
    document = doc_lib.load(path)
    document["design"]["groups"]["arb"] = {"components": ["garbd"], "count": 1, "set": "main"}
    document["targets"]["lab"]["groups"]["arb"] = {"size": "1c-1g", "disk_gb": 4}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    try:
        assert _deploy(path, files)["state"] == "ok"
        vms = {vm["name"]: vm for vm in proxmox.list_objects("vms", {"dba_topology": name})}
        first, second = f"{name}-lab-db-1", f"{name}-lab-db-2"

        def sees():
            return " ".join(_admin(proxmox, vms[first], "mariadb", "-N", "-B", "-e", (
                "SELECT VARIABLE_VALUE FROM information_schema.GLOBAL_STATUS WHERE VARIABLE_NAME IN "
                "('wsrep_cluster_size', 'wsrep_cluster_status') ORDER BY VARIABLE_NAME")).split())

        assert sees() == "3 Primary"
        assert deployments.get_deployment(path, "lab", detail="plan", store=files)["changes"] == []
        _reboot(proxmox, vms[f"{name}-lab-arb-1"])
        assert _until(sees, "3 Primary", 90) == "3 Primary", "the arbitrator came back by itself"
        assert _command(path, files, "kill", second)["state"] == "degraded"
        assert _until(sees, "2 Primary", 60) == "2 Primary", "its vote keeps the other member writable"
        _admin(proxmox, vms[first], "mariadb", "-e", "CREATE DATABASE alone")
        assert _deploy(path, files)["state"] == "ok"
        assert sees() == "3 Primary"
        for vm in vms.values():
            _admin(proxmox, vm, *_ASK_REBOOT)
        result = _update_os(path, files)
        assert result["state"] == "ok" and sees() == "3 Primary"
        assert [s["name"] for s in result["stages"] if s["name"].startswith("Reboot ")] == [
            f"Reboot {node}" for node in (second, first, f"{name}-lab-arb-1")]
        _delete(path, files, name)
    finally:
        _sweep(proxmox, name)


@pytest.mark.proxmox
def test_a_galera_sets_servers_start_with_their_nodes(proxmox, tmp_path):
    name = f"dbatest-h{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "galera", 3)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    try:
        assert _deploy(path, files)["state"] == "ok"
        found = {vm["name"]: vm for vm in proxmox.list_objects("vms", {"dba_topology": name})}
        vms = [found[f"{name}-lab-db-{index}"] for index in (1, 2, 3)]
        assert [_unit(proxmox, vm) for vm in vms] == [("active", "enabled")] * 3, "the bootstrapped one too"

        _reboot(proxmox, vms[2])
        assert _until_state(path, files, "ok", 120) == "ok", "the member rejoined by itself"

        # all at once: none finds a cluster, and each gives up after one try, out of the recovery's way
        _reboot(proxmox, *vms)
        began = time.monotonic()
        assert [_until_unit(proxmox, vm, "failed", 120) for vm in vms] == ["failed"] * 3
        print(f"every member gave up within {time.monotonic() - began:.0f} s of the boot")
        time.sleep(15)
        assert [_unit(proxmox, vm) for vm in vms] == [("failed", "enabled")] * 3, "and does not try again"
        assert _ended(deployments.run_action("start", path, "lab", set_name="main", store=files))["state"] == "ok"
        assert [_unit(proxmox, vm) for vm in vms] == [("active", "enabled")] * 3
        _delete(path, files, name)
    finally:
        _sweep(proxmox, name)


@pytest.mark.proxmox
def test_a_galera_sets_writer_moves_and_fails_over(proxmox, tmp_path):
    name = f"dbatest-w{secrets.token_hex(2)}"
    path = _project(tmp_path, name, "galera", 3)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    names = [f"{name}-lab-db-{index}" for index in (1, 2, 3)]

    def act(action, **kwargs):
        result = _ended(deployments.run_action(action, path, "lab", set_name="main", store=files, **kwargs))
        print(f"{action}:", result["summary"], result["stages"])
        return result

    def writers(among):
        return [n for n in among if _read_only(proxmox, vms[n]) == "0"]

    try:
        assert _deploy(path, files)["state"] == "ok"
        vms = {vm["name"]: vm for vm in proxmox.list_objects("vms", {"dba_topology": name})}
        assert act("switchover")["sets"]["main"]["writer"] == names[1] and writers(names) == [names[1]]

        # the engine does not reach the writer, which runs on: another gets the writes only where confirmed
        _cut_ssh(proxmox, vms[names[1]], 60)
        time.sleep(3)
        refused = task_ended(deployments.run_action("failover", path, "lab", set_name="main", store=files), timeout=300)
        assert refused["status"] == task_manager.FAILED and "still counts a member that was not read" in refused["error"]
        assert writers([names[0], names[2]]) == []
        assert _until_state(path, files, "ok", 120) == "ok", "the engine reaches it again"

        # its network is cut: the others drop it, and it still means to be the writer once it is back
        _admin(proxmox, vms[names[1]], "systemd-run", "sh", "-c",
               "sleep 2; ip link set eth0 down; sleep 90; ip link set eth0 up")
        time.sleep(4)
        assert "does not answer" in act("failover")["summary"]
        assert writers([names[0], names[2]]) == [names[0]]
        assert _until_state(path, files, "ok", 240) == "ok", "it joined again by itself"
        assert writers(names) == names[:2], "the summary warns of it"
        assert _deploy(path, files)["state"] == "ok" and len(writers(names)) == 1
        _delete(path, files, name)
    finally:
        _sweep(proxmox, name)


@pytest.fixture
def hetzner(monkeypatch):
    module = pytest.importorskip("dba_plugin.vendor_hetzner.vendor")
    key_text = os.environ.get("DBA_TEST_HETZNER_API_KEY")
    if not key_text:
        pytest.skip("no stored hetzner key of the project default")

    def open_vendor(name, project=None, context=None, endpoint_=None, **kwargs):
        assert name == "hetzner" and project == "default"
        return module.Hetzner(api_key=key_text, project="default")
    shared = open_vendor("hetzner", "default")
    monkeypatch.setattr(operations, "open_vendor", open_vendor)
    monkeypatch.setattr(operations, "shared_vendor", lambda *args, **kwargs: shared)
    yield shared


def _own_address() -> str:
    """This machine's public address, which the firewall lets SSH in from."""
    given = os.environ.get("DBA_TEST_SSH_SOURCE")
    if given:
        return given
    found = subprocess.run(["curl", "-s", "-m", "10", "https://api.ipify.org"], capture_output=True, text=True)
    if found.returncode or not found.stdout.strip():
        pytest.skip("no public address of this machine")
    return found.stdout.strip() + "/32"


def _sweep_hetzner(vendor, name: str) -> list:
    """Deletes every object the run's topology left; the names of those found."""
    left = []
    for kind in ("vms", "firewalls", "networking", "placement_groups", "ssh_keys"):
        try:
            found = vendor.list_objects(kind, {"dba_topology": name})
        except Exception:  # noqa: BLE001 - a kind the vendor has not
            continue
        for item in found:
            left.append(f"{kind}:{item.get('name')}")
            try:
                vendor.delete_found(kind, item)
            except Exception as e:  # noqa: BLE001 - the sweep goes on
                print(f"could not delete {kind} {item.get('name')}: {e}")
    return left


def _hetzner_project(tmp_path, name: str) -> str:
    document = doc_lib.new_document(name, "11.8", "async", 1)
    document["design"]["ssh_keys"] = {"me": _public_key()}
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    document["targets"] = {"lab": {"vendor": "hetzner", "project": "default",
                                   "location": os.environ.get("DBA_TEST_HETZNER_LOCATION", "fsn1"),
                                   "network": "10.20.0.0/24", "ssh_sources": [_own_address()],
                                   "groups": {"db": {"size": "cx23"}}}}
    path = str(tmp_path / f"{name}.topology.json")
    doc_lib.save(path, doc_lib.with_deployment_ids(document))
    return path


@pytest.mark.deploy
def test_a_hetzner_node_replaces_the_host_key_its_user_data_holds(hetzner, tmp_path):
    """A billed run (a cx23 for minutes): the key cloud-init installed, which
    the metadata service hands any local process, is replaced over the first
    checked session, and the file keeps the new one."""
    name = f"dbatest-h{secrets.token_hex(2)}"
    path = _hetzner_project(tmp_path, name)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    node = f"{name}-lab-db-1"
    replace = f"Replace the host key {node} got in its user data"
    try:
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        record = files.list_records()[0]
        stages = {s["name"]: s["status"] for s in files.list_history(record["deployment_id"])[0]["stages"]}
        assert stages.get(replace) == "succeeded", stages
        kept = doc_lib.load(path)["deployments"]["lab"]["host_keys"][node]
        [vm] = hetzner.list_objects("vms", {"dba_topology": name})
        address = hetzner.addresses("vms", hetzner.current_status("vms", vm))["public"].split("/")[0]
        options = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]
        # the metadata service answers a process that is not root
        user_data = subprocess.run(
            ["ssh", *options, f"dba@{address}", "sudo", "-n", "-u", "nobody", "curl", "-s", "-m", "10",
             "http://169.254.169.254/hetzner/v1/userdata"],
            check=True, timeout=60, capture_output=True, text=True).stdout
        assert "ed25519_public" in user_data, "a process that is not root reads the made key"
        assert kept.split()[1] not in user_data, "the key it reads no longer opens the node"
        served = subprocess.run(["ssh-keyscan", "-t", "ed25519", address], capture_output=True, text=True,
                                timeout=30).stdout
        assert kept.split()[1] in served, "the node serves the key the file keeps"

        again = _deploy(path, files)
        assert again["state"] == "ok"
        stages = {s["name"]: s["status"] for s in files.list_history(record["deployment_id"])[0]["stages"]}
        assert stages.get(replace) in (None, "skipped"), stages
        assert doc_lib.load(path)["deployments"]["lab"]["host_keys"][node] == kept
        _delete(path, files, name)
        assert files.list_records() == []
    finally:
        left = _sweep_hetzner(hetzner, name)
        print(f"swept: {left}")


@pytest.mark.deploy
def test_a_hetzner_nodes_server_starts_with_its_node(hetzner, tmp_path):
    """A billed run (a cx23 for minutes): the server listens on the private
    address after a reboot, though Hetzner's images bring that address up
    after ``network-online.target``. Before that it installs its security
    updates."""
    name = f"dbatest-b{secrets.token_hex(2)}"
    path = _hetzner_project(tmp_path, name)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    try:
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        [vm] = hetzner.list_objects("vms", {"dba_topology": name})
        private = hetzner.addresses("vms", hetzner.current_status("vms", vm))["private"].split("/")[0]

        # its security updates, from whatever mirror its image names, and nothing of Debian's own beside them
        def updates():
            return deployments.get_deployment(path, "lab", store=files)["nodes"][0]["os_updates"]

        print(_admin(hetzner, vm, "sh", "-c", "grep -rhs '^URIs\\|^deb ' /etc/apt/sources.list /etc/apt/sources.list.d; "
                     "ls /var/lib/mariadb-dba-os-updates; apt-get -s dist-upgrade | grep ^Inst | grep -v Debian-Security; true"))
        periodic = _admin(hetzner, vm, "apt-config", "dump", "APT::Periodic")
        assert 'Unattended-Upgrade "0"' in periodic and 'Update-Package-Lists "0"' in periodic, periodic
        assert updates()["result"] == "waiting"
        _admin(hetzner, vm, "systemctl", "start", "--no-block", "mariadb-dba-os-updates")
        assert _until(lambda: updates()["result"], "ok", 600) == "ok", updates()
        print("updates:", updates())
        assert updates()["pending"] == 0
        _reboot(hetzner, vm)
        assert _until(lambda: f"{private}:3306 " in _admin(hetzner, vm, "ss", "-ltnH"), True, 60), _unit(hetzner, vm)
        after = updates()
        assert (after["restart"], after["reboot"]) == ([], False), "the reboot was all that was due"
        _delete(path, files, name)
        assert files.list_records() == []
    finally:
        left = _sweep_hetzner(hetzner, name)
        print(f"swept: {left}")


@pytest.mark.deploy
def test_a_hetzner_management_node_gets_the_workbench_from_its_package(hetzner, tmp_path, monkeypatch):
    """A billed run (two cx23 for about half an hour): a plain Debian server
    gets the Workbench from the server package of a repository
    ``DBA_TEST_WORKBENCH_REPOSITORY`` names, as no release may have it."""
    packages = os.environ.get("DBA_TEST_WORKBENCH_REPOSITORY")
    if not packages:
        pytest.skip("DBA_TEST_WORKBENCH_REPOSITORY names no package repository with the Workbench's server package")
    monkeypatch.setattr(layout, "SHARED_FOLDER", packages)   # read beside this machine's own
    name = f"dbatest-w{secrets.token_hex(2)}"
    path = _hetzner_project(tmp_path, name)
    document = doc_lib.load(path)
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring", "workbench"], "count": 1}
    document["design"]["components"] = {"workbench": {"users": ["alice"], "managers": ["alice"]}}
    document["targets"]["lab"]["groups"]["mgmt"] = {"size": "cx23"}
    document["targets"]["lab"]["workbench_host"] = host = "wb.example.internal"
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))

    def plan() -> list:
        return [(c["op"], c["name"]) for c in deployments.get_deployment(path, "lab", detail="plan", store=files)["changes"]]

    try:
        began = time.monotonic()
        result = _deploy(path, files)
        assert result["state"] == "ok", result
        print(f"deployed in {time.monotonic() - began:.0f} s:",
              [(s["name"], s.get("seconds")) for s in result["stages"] if "Workbench" in s["name"]])
        assert plan() == [], "a second deploy has nothing to do"
        vm = next(v for v in hetzner.list_objects("vms", {"dba_topology": name}) if v["name"] == f"{name}-lab-mgmt-1")

        def answers() -> tuple:
            return (*_workbench_answers(hetzner, vm, host), _workbench_login(hetzner, vm, host),
                    _workbench_get(hetzner, vm, host, "/grafana/"))

        assert answers() == ("302", "200", "200", "302")
        assert _workbench_logins(hetzner, vm) == {"users": ["alice"], "managers": ["alice"]}
        [endpoint] = [e for e in result["endpoints"] if e["component"] == "workbench"]
        public = hetzner.addresses("vms", hetzner.current_status("vms", vm))["public"].split("/")[0]
        # from this machine, as its users come: the firewall lets HTTPS in
        reached = subprocess.run(["curl", "-sk", "-m", "20", "-o", os.devnull, "-w", "%{http_code}", "--resolve",
                                  f"{host}:443:{public}", f"{endpoint['url']}sso/realms/workbench"],
                                 check=False, capture_output=True, text=True)
        assert reached.stdout == "200", reached
        # an IDE of the built tree, as the spawner starts it at a sign-in
        _workbench_account(hetzner, vm, "alice")
        _admin(hetzner, vm, "install", "-d", "-o", "alice", "-g", "alice", "/home/alice/workspace")
        _admin(hetzner, vm, "systemctl", "start", "mariadb-shell-workbench@alice", seconds=200)
        assert "MariaDB Shell Workbench" in _admin(
            hetzner, vm, "curl", "-s", "--unix-socket", "/run/mariadb-shell-workbench/ide.d/alice.sock", "http://wb/")
        print(_admin(hetzner, vm, "sh", "-c", "free -m; df -h /; ls /opt/mariadb-dba; command -v gcc || echo no compiler"))
        assert "workbench-package" not in _admin(hetzner, vm, "ls", "/opt/mariadb-dba")

        _reboot(hetzner, vm)
        assert _until_state(path, files, "ok", 240) == "ok"
        assert _until(answers, ("302", "200", "200", "302"), 120) == ("302", "200", "200", "302")
        assert plan() == []
        _delete(path, files, name)
        assert files.list_records() == []
    finally:
        left = _sweep_hetzner(hetzner, name)
        print(f"swept: {left}")
