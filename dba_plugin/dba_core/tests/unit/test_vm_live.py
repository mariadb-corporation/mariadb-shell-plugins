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
Every guest is labelled with the run's topology name and deleted at the
end, whatever happened.
"""

# cSpell:ignore MariaDB mysqlsh proxmox

import json
import os
import secrets
import shlex
import subprocess
import time

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments, operations, server_packages, store as store_lib
from dba_plugin.dba_core.lib.access import host_keys
from dba_plugin.dba_core.lib.packages import settings as package_settings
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
    return _ended(deployments.change_deployment("deploy", path, "lab", store=files))


def _command(path, files, action, node) -> dict:
    return _ended(deployments.change_deployment(action, path, "lab", node=node, store=files))


def _delete(path, files, name) -> None:
    _ended(deployments.delete_deployment(path, "lab", confirm=f"{name}/lab", confirm_project="default",
                                         store=files))


def _state(path, files) -> str:
    return deployments.get_deployment(path, "lab", store=files)["state"]


def _until_state(path, files, wanted: str, seconds: float) -> str:
    deadline = time.monotonic() + seconds
    while (state := _state(path, files)) != wanted and time.monotonic() < deadline:
        time.sleep(5)
    return state


def _admin(vendor, vm: dict, *argv) -> str:
    """Runs a command as root over plain SSH as the admin user, through the
    jump host where one is set; its output."""
    addresses = vendor.addresses("vms", vendor.current_status("vms", vm))
    address = addresses["private"] or addresses["public"]
    assert address, f"no address of {vm}"
    jump = ["-J", os.environ["DBA_TEST_PROXMOX_JUMP"]] if os.environ.get("DBA_TEST_PROXMOX_JUMP") else []
    options = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]
    # ssh joins its arguments into one command line for the remote shell: each is quoted for it
    return subprocess.run(["ssh", *options, *jump, f"dba@{address.split('/')[0]}", "sudo", "-n",
                           *map(shlex.quote, argv)],
                          check=True, timeout=60, capture_output=True, text=True).stdout


def _crash(vendor, vm: dict) -> None:
    """Crashes a member's server as a fault would (SIGSEGV)."""
    _admin(vendor, vm, "systemctl", "kill", "--signal=SIGSEGV", "--", "dba-mariadb.service")


def _cut_ssh(vendor, vm: dict, seconds: int) -> None:
    """Stops a guest's sshd, so that node access cannot reach it while its
    server runs on; a timer starts it again after ``seconds``."""
    _admin(vendor, vm, "systemd-run", f"--on-active={seconds}", "--unit=dba-test-ssh-back", "sh", "-c",
           "systemctl start ssh.socket; systemctl start ssh.service; true")
    _admin(vendor, vm, "sh", "-c", "(sleep 1; systemctl stop ssh.socket ssh.service) >/dev/null 2>&1 &")


def _succeeded(result: dict) -> list:
    return [s["name"] for s in result.get("stages") or [] if s["status"] == "succeeded"]


def _sweep(vendor, name: str) -> None:
    """Deletes every guest the run's topology left, whatever happened."""
    for vm in vendor.list_objects("vms", {"dba_topology": name}):
        try:
            vendor.delete_found("vms", vm)
        except Exception as e:  # noqa: BLE001 - the sweep goes on
            print(f"could not delete {vm['name']}: {e}")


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
        snapshot = task_ended(deployments.change_deployment("deploy", path, "lab", store=files),
                              timeout=DEPLOY_SECONDS)
        assert snapshot["status"] == task_manager.COMPLETED, (snapshot.get("error"), snapshot["messages"][-15:])
        warnings = [m["text"] for m in snapshot["messages"] if m["level"] == "warning"]
        assert any(f"`{name}-lab-db-3` does not answer" in text for text in warnings), warnings
        time.sleep(130)
        assert _deploy(path, files)["state"] == "ok"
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


@pytest.mark.deploy
def test_a_hetzner_node_replaces_the_host_key_its_user_data_holds(hetzner, tmp_path):
    """A billed run (a cx23 for minutes): the key cloud-init installed, which
    the metadata service hands any local process, is replaced over the first
    checked session, and the file keeps the new one."""
    name = f"dbatest-h{secrets.token_hex(2)}"
    document = doc_lib.new_document(name, "11.8", "async", 1)
    document["design"]["ssh_keys"] = {"me": _public_key()}
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    document["targets"] = {"lab": {"vendor": "hetzner", "project": "default", "location": "fsn1",
                                   "network": "10.20.0.0/24", "ssh_sources": [_own_address()],
                                   "groups": {"db": {"size": "cx23"}}}}
    path = str(tmp_path / f"{name}.topology.json")
    doc_lib.save(path, doc_lib.with_deployment_ids(document))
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
