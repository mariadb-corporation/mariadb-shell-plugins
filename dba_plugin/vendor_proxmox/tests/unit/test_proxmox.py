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

"""Tests for the Proxmox VE vendor, against a mocked Proxmox VE API."""

# cSpell:ignore mysqlsh MariaDB proxmox pveapitoken

import re

import pytest

from dba_plugin.dba_core.lib import api_keys, operations
from dba_plugin.dba_core.lib import vendor as v
from dba_plugin.dba_core.lib.general import DbaError, SettingError
from dba_plugin.dba_core.tests.fake_cloud import FakeTask
from dba_plugin.dba_core.tests.fixtures import TEST_CA_PEM
from dba_plugin.vendor_proxmox import private_network, vendor as proxmox
from dba_plugin.vendor_proxmox.vendor import Proxmox

SECRET = "01234567-89ab-cdef-0123-456789abcdef"
TOKEN = f"dba@pve!automation={SECRET}"
URL = "https://192.0.2.10:8006"
ENDPOINT = {"url": URL}


def _api(mock_api, permissions=None):
    mock_api.add("GET", r"/api2/json/version", {"data": {"version": "9.3.1", "release": "9.3"}})
    mock_api.add("GET", r"/api2/json/access/permissions",
                 {"data": permissions if permissions is not None else
                  {"/": {"Sys.Audit": 1}, "/pool/dba": {"VM.Allocate": 1, "VM.Audit": 1, "VM.Console": 0}}})
    return mock_api


@pytest.mark.parametrize("key", [TOKEN, f"PVEAPIToken={TOKEN}", f"  {TOKEN}\n"])
def test_a_token_is_read_as_proxmox_shows_it(key):
    assert proxmox.parse_token(key) == ("dba@pve!automation", SECRET)


@pytest.mark.parametrize("key", [
    SECRET,                                   # the secret alone
    f"dba@pve={SECRET}",                      # no token id
    f"dba!automation={SECRET}",               # no realm
    "dba@pve!automation=not-a-uuid",
    f"dba@pve!1abc={SECRET}",                 # a token id starts with a letter
])
def test_what_is_no_token_is_refused_with_its_shape(key):
    with pytest.raises(DbaError, match="<user>@<realm>!<token id>=<secret>"):
        proxmox.parse_token(key)


def test_the_token_goes_in_proxmoxs_header_to_the_stored_endpoint(mock_api):
    _api(mock_api)
    vendor = Proxmox(api_key=TOKEN, endpoint=ENDPOINT)
    try:
        checked = vendor.check_api_key()
    finally:
        vendor.close()
    assert checked == {"token": "dba@pve!automation", "version": "9.3.1",
                       "privileges": {"/": ["Sys.Audit"], "/pool/dba": ["VM.Allocate", "VM.Audit"]}}
    request = mock_api.requests_to("GET", r"/api2/json/version")[0]
    assert request["headers"]["authorization"] == f"PVEAPIToken={TOKEN}"


def test_privileges_a_path_inherits_unchanged_are_not_repeated():
    admin = {"Sys.Audit": 1, "VM.Audit": 1}
    permissions = {"/": admin, "/access": admin, "/access/groups": admin, "/nodes": admin,
                   "/pool/dba": {**admin, "VM.Allocate": 1},        # more than above it
                   "/storage/local": {"Datastore.Audit": 1},        # its own grant, nothing above
                   "/vms/100": {"VM.Audit": 1, "Sys.Audit": 0}}     # less than above it
    assert proxmox._privileges(permissions) == {
        "/": ["Sys.Audit", "VM.Audit"],
        "/pool/dba": ["Sys.Audit", "VM.Allocate", "VM.Audit"],
        "/storage/local": ["Datastore.Audit"],
        "/vms/100": ["VM.Audit"],
    }


def test_a_rejected_token_is_named_without_its_secret(mock_api):
    mock_api.add("GET", r"/api2/json/version", None, status=401)
    vendor = Proxmox(api_key=TOKEN, endpoint=ENDPOINT)
    with pytest.raises(DbaError, match="rejected the API token dba@pve!automation") as raised:
        vendor.check_api_key()
    assert SECRET not in str(raised.value)


def test_without_an_endpoint_there_is_no_client():
    with pytest.raises(DbaError, match="no endpoint stored"):
        Proxmox(api_key=TOKEN).client  # noqa: B018 - creates it


def test_setting_the_key_checks_it_and_stores_it_with_the_endpoint(mock_api, clean_api_keys):
    _api(mock_api)
    stored = operations.set_api_key("proxmox", TOKEN, endpoint=URL, tls_ca_certificate=TEST_CA_PEM,
                                    context=api_keys.CONTEXT_MCP)
    assert stored["endpoint"] == f"{URL}, trusted by its CA certificate"
    assert stored["checked"]["token"] == "dba@pve!automation"
    credentials = api_keys.read_credentials("proxmox", context=api_keys.CONTEXT_MCP, with_endpoint=True)
    assert credentials.key == TOKEN and credentials.endpoint == {"url": URL, "ca_certificate": TEST_CA_PEM}


def test_a_key_the_cluster_rejects_is_not_stored(mock_api, clean_api_keys):
    mock_api.add("GET", r"/api2/json/version", None, status=401)
    with pytest.raises(DbaError, match="rejected the API token"):
        operations.set_api_key("proxmox", TOKEN, endpoint=URL, context=api_keys.CONTEXT_MCP)
    assert api_keys.list_api_keys(api_keys.CONTEXT_MCP) == []


def test_the_vendor_is_listed_as_needing_an_endpoint(clean_api_keys):
    listed = next(v for v in operations.list_vendors() if v["name"] == "proxmox")
    assert listed["needs_endpoint"] is True and listed["supports_organization"] is False
    assert listed["object_types"] == ["vms"]


@pytest.mark.parametrize("values", [
    {"user": "dba", "realm": "pve", "token": "automation", "secret": SECRET},
    {"user": "dba@pve", "realm": "pam", "token": "automation", "secret": f" {SECRET} "},  # realm in the user
    {"user": "", "realm": "", "token": "dba@pve!automation", "secret": SECRET},          # the whole token id
])
def test_a_key_is_made_of_the_parts_the_web_interface_shows(values):
    assert Proxmox.join_api_key(values) == TOKEN


def test_parts_that_make_no_token_are_refused():
    with pytest.raises(DbaError, match="<user>@<realm>!<token id>=<secret>"):
        Proxmox.join_api_key({"user": "dba", "realm": "pve", "token": "automation", "secret": "nope"})
    assert [field["name"] for field in Proxmox.api_key_fields] == ["user", "realm", "token", "secret"]
    assert [field["secret"] for field in Proxmox.api_key_fields] == [False, False, False, True]


# --- vms: guests, LXC containers first ----------------------------------------------------

PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleKeyMaterialOnlyForTests dba"
TEMPLATE = "local-btrfs:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst"
LABELS = {"dba_project": "default", "dba_deployment": "d-1", "dba_components": "mariadb.maxscale"}
GIB = 2**30


def _vendor():
    return Proxmox(api_key=TOKEN, endpoint=ENDPOINT)


def _cluster(mock_api, guests=(), nodes=None):
    """A cluster of two nodes, each with a container storage holding templates, one bridge and the pool dba."""
    nodes = nodes or [
        {"type": "node", "node": "pve1", "status": "online", "maxcpu": 16, "maxmem": 32 * GIB, "mem": 20 * GIB},
        {"type": "node", "node": "pve2", "status": "online", "maxcpu": 16, "maxmem": 64 * GIB, "mem": 4 * GIB},
    ]
    storages = [{"type": "storage", "node": node["node"], "storage": "local-btrfs", "status": "available",
                 "content": "backup,vztmpl,iso,images,rootdir", "maxdisk": 2000 * GIB, "disk": 100 * GIB}
                for node in nodes]

    def resources(request):
        if request["params"].get("type") == "vm":
            return 200, {"data": list(guests)}
        return 200, {"data": nodes + storages + list(guests)}

    mock_api.add("GET", r"/api2/json/cluster/resources", resources)
    mock_api.add("GET", r"/api2/json/pools", {"data": [{"poolid": "dba"}]})
    mock_api.add("GET", r"/api2/json/nodes/pve\d/storage/local-btrfs/content", {"data": [
        {"volid": "local-btrfs:vztmpl/debian-13-standard_13.1-1_amd64.tar.zst", "size": GIB},
        {"volid": TEMPLATE, "size": GIB},
        {"volid": "local-btrfs:vztmpl/debian-12-standard_12.12-1_amd64.tar.zst", "size": GIB},
    ]})
    mock_api.add("GET", r"/api2/json/nodes/pve\d/network", {"data": [{"iface": "vmbr0", "type": "bridge"}]})
    return mock_api


def _created_guest(mock_api, task_status=None):
    mock_api.add("GET", r"/api2/json/cluster/nextid", {"data": "9101"})
    mock_api.add("POST", r"/api2/json/nodes/pve\d/lxc", {"data": "UPID:pve2:0001:vzcreate:9101:dba@pve!automation:"})
    mock_api.add("GET", r"/api2/json/nodes/pve2/tasks/.+/status",
                 {"data": task_status or {"status": "stopped", "exitstatus": "OK"}})


def _settings(**more):
    return {"name": "db-1", "size": "2c-4g", "image": "debian-13-standard", "ssh_keys": [PUBLIC_KEY],
            "labels": dict(LABELS), **more}


def test_labels_travel_in_the_notes_and_back():
    text = proxmox.notes(LABELS)
    assert text.startswith("Created by the MariaDB Shell dba plugin.")
    assert proxmox.labels_of(text) == LABELS
    assert proxmox.labels_of("someone's own notes") is None
    assert proxmox.labels_of("dba-labels: {not json}") is None
    assert proxmox.labels_of(proxmox.notes({})) == {}


def test_sizes_are_presets_of_cores_and_memory():
    assert proxmox.parse_size("2c-4g") == (2, 4)
    assert proxmox.size_of(2, 4) == "2c-4g" and proxmox.size_of(3, 5) is None
    with pytest.raises(DbaError, match="presets of cores and memory"):
        proxmox.parse_size("3c-5g")


def test_listing_finds_the_guests_in_a_pool_whose_notes_hold_labels(mock_api):
    _cluster(mock_api, guests=[
        # the cluster's listing lags: a guest just created has no name in it yet, and an old status
        {"type": "lxc", "vmid": 9101, "node": "pve1", "status": "unknown",
         "maxcpu": 2, "maxmem": 4 * GIB, "maxdisk": 16 * GIB, "pool": "dba"},
        {"type": "lxc", "vmid": 9102, "name": "db-2", "node": "pve2", "status": "running", "pool": "dba",
         "maxcpu": 2, "maxmem": 4 * GIB},
        {"type": "lxc", "vmid": 9104, "name": "deleted-meanwhile", "node": "pve2", "pool": "dba"},
        {"type": "lxc", "vmid": 9103, "name": "in-the-pool-by-hand", "node": "pve2", "pool": "dba"},
        {"type": "qemu", "vmid": 210, "name": "someone-else", "node": "pve1", "status": "running"},
        {"type": "qemu", "vmid": 1212, "name": "a-template", "node": "pve1", "pool": "dba", "template": 1},
    ])
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9101/config", {"data": {"description": proxmox.notes(LABELS)}})
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9102/config",
                 {"data": {"description": proxmox.notes({"dba_project": "other"})}})
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9103/config", {"data": {"description": "my own"}})
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9104/config", {"data": {"description": proxmox.notes(LABELS)}})
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9101/status/current", {"data": {"name": "db-1", "status": "running"}})
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9102/status/current",
                 {"data": {"name": "db-2", "status": "stopped", "lock": "backup"}})
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9104/status/current",
                 {"errors": "Configuration file 'nodes/pve2/lxc/9104.conf' does not exist"}, status=500)
    vendor = _vendor()
    listed = vendor.list_objects("vms")
    assert [(obj["id"], obj["name"], obj["location"], obj["status"], obj["state"]) for obj in listed] == [
        ("9101", "db-1", "pve1", "running", "ready"), ("9102", "db-2", "pve2", "backup_locked", "pending")]
    first = listed[0]
    assert first["labels"] == LABELS and first["vendor_type"] == "lxc"
    assert first["properties"]["size"] == "2c-4g" and first["properties"]["disk_gb"] == 16
    assert mock_api.requests_to("GET", r"/api2/json/nodes/pve1/qemu/210/config") == []
    # a project's listing finds only its guests
    vendor.project = "default"
    assert [obj["id"] for obj in vendor.list_objects("vms")] == ["9101"]


def test_the_offer_names_nodes_sizes_templates_storages_bridges_and_pools(mock_api):
    _cluster(mock_api)
    info = _vendor().object_info("vms")
    assert [location["name"] for location in info["locations"]] == ["pve1", "pve2"]
    assert info["locations"][1]["free_memory_gb"] == 60
    big = next(size for size in info["sizes"] if size["name"] == "16c-64g")
    assert big["locations"] == ["pve2"]
    assert [image["name"] for image in info["images"]] == [
        "debian-12-standard_12.12-1_amd64.tar.zst", "debian-13-standard_13.1-1_amd64.tar.zst",
        "debian-13-standard_13.6-1_amd64.tar.zst"]
    assert info["images"][2]["locations"] == ["pve1", "pve2"]
    assert info["bridges"] == [{"name": "vmbr0", "node": "pve1"}, {"name": "vmbr0", "node": "pve2"}]
    assert info["pools"] == [{"name": "dba"}] and info["kinds"] == ["lxc"]


def test_a_container_is_created_unprivileged_with_nesting_on_the_freest_node(mock_api):
    _cluster(mock_api)
    _created_guest(mock_api)
    created = _vendor().create_object("vms", _settings())
    body = mock_api.requests_to("POST", r"/api2/json/nodes/pve\d/lxc")[0]
    assert body["path"] == "/api2/json/nodes/pve2/lxc"  # 60 GB free against 12
    sent = body["json"]
    assert sent["ostemplate"] == TEMPLATE  # the newest debian-13-standard
    assert (sent["unprivileged"], sent["features"], sent["start"], sent["swap"]) == (1, "nesting=1", 1, 0)
    assert (sent["cores"], sent["memory"], sent["rootfs"]) == (2, 4096, "local-btrfs:16")
    assert sent["net0"] == "name=eth0,bridge=vmbr0,ip=dhcp"
    assert sent["ssh-public-keys"] == PUBLIC_KEY and sent["pool"] == "dba"
    assert "tags" not in sent  # a token whose rights come from its pool may not set them
    assert proxmox.labels_of(sent["description"]) == LABELS
    assert (sent["vmid"], sent["hostname"]) == (9101, "db-1")
    assert (created["id"], created["status"], created["state"], created["location"]) == (
        "9101", "creating", "pending", "pve2")
    assert created["properties"]["task"].startswith("UPID:pve2")


def test_what_is_given_wins_over_what_is_found(mock_api):
    _cluster(mock_api)
    _created_guest(mock_api)
    mock_api.add("GET", r"/api2/json/nodes/pve1/tasks/.+/status", {"data": {"status": "running"}})
    _vendor().create_object("vms", _settings(location="pve1", image=TEMPLATE, disk_gb=40, bridge="vmbr1",
                                             pool="other", vendor_settings={"nameserver": "192.0.2.53"}))
    request = mock_api.requests_to("POST", r"/api2/json/nodes/pve\d/lxc")[0]
    sent = request["json"]
    assert request["path"] == "/api2/json/nodes/pve1/lxc"
    assert (sent["rootfs"], sent["net0"], sent["pool"]) == ("local-btrfs:40", "name=eth0,bridge=vmbr1,ip=dhcp",
                                                             "other")
    assert sent["nameserver"] == "192.0.2.53"  # passed through
    assert not set(sent) & {"kind", "disk_gb", "storage", "bridge", "address"}


RANGE_ENDPOINT = {"url": URL, "addresses": {"first": "192.0.2.230", "last": "192.0.2.232"}}


@pytest.fixture(autouse=True)
def no_claims(monkeypatch):
    """Each test starts with no names or addresses claimed by an earlier one."""
    monkeypatch.setattr(proxmox, "_CLAIMS", {})


def _bridge(mock_api, cidr="192.0.2.201/24", gateway="192.0.2.1"):
    mock_api.add("GET", r"/api2/json/nodes/pve\d/network/vmbr0",
                 {"data": {"iface": "vmbr0", "cidr": cidr, "gateway": gateway}})


def _net0(mock_api, index=0):
    return mock_api.requests_to("POST", r"/api2/json/nodes/pve\d/lxc")[index]["json"]["net0"]


def test_with_a_range_stored_a_guest_gets_its_next_free_address(mock_api, no_claims):
    _cluster(mock_api, guests=[{"type": "lxc", "vmid": 9001, "name": "db-0", "node": "pve1", "pool": "dba"}])
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9001/config",
                 {"data": {"net0": "name=eth0,bridge=vmbr0,ip=192.0.2.230/24,gw=192.0.2.1"}})
    _bridge(mock_api)
    _created_guest(mock_api)
    vendor = Proxmox(api_key=TOKEN, endpoint=RANGE_ENDPOINT)
    vendor.create_object("vms", _settings())
    assert _net0(mock_api) == "name=eth0,bridge=vmbr0,ip=192.0.2.231/24,gw=192.0.2.1"
    # a create right after does not take the address the first one has, before its configuration shows it
    vendor.create_object("vms", _settings(name="db-2"))
    assert _net0(mock_api, 1) == "name=eth0,bridge=vmbr0,ip=192.0.2.232/24,gw=192.0.2.1"
    with pytest.raises(SettingError, match="All 3 addresses of the range"):
        vendor.create_object("vms", _settings(name="db-3"))
    # dhcp is still there for the asking
    vendor.create_object("vms", _settings(name="db-4", address="dhcp"))
    assert _net0(mock_api, 2) == "name=eth0,bridge=vmbr0,ip=dhcp"


def test_a_given_address_must_be_free_and_on_the_bridges_subnet(mock_api, no_claims):
    _cluster(mock_api, guests=[{"type": "lxc", "vmid": 9001, "name": "db-0", "node": "pve1", "pool": "dba"}])
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9001/config",
                 {"data": {"net0": "name=eth0,bridge=vmbr0,ip=192.0.2.230/24"}})
    _bridge(mock_api, gateway=None)
    _created_guest(mock_api)
    vendor = _vendor()  # no range: a given address is still taken
    vendor.create_object("vms", _settings(address="192.0.2.240"))
    assert _net0(mock_api) == "name=eth0,bridge=vmbr0,ip=192.0.2.240/24"
    for address, problem in (("192.0.2.230", "has the address 192.0.2.230 already"),
                             ("198.51.100.5", "not on the bridge's subnet 192.0.2.0/24"),
                             ("one", "no IPv4 address")):
        with pytest.raises(SettingError, match=problem):
            vendor.create_object("vms", _settings(name="db-9", address=address))


def test_a_fixed_address_needs_a_subnet_on_the_bridge(mock_api, no_claims):
    _cluster(mock_api)
    _bridge(mock_api, cidr=None, gateway=None)
    with pytest.raises(SettingError, match="no IPv4 subnet configured"):
        Proxmox(api_key=TOKEN, endpoint=RANGE_ENDPOINT).create_object("vms", _settings())


@pytest.mark.parametrize("answer", [
    {"errors": {"vmid": "CT 9101 already exists on node 'pve1'"}},
    {"message": "unable to create CT 9101 - close (rename) atomic file '/etc/pve/nodes/pve2/lxc/9101.conf' failed: "
                "File exists"},
])
def test_an_id_another_create_took_meanwhile_is_tried_again(mock_api, answer):
    _cluster(mock_api)
    _created_guest(mock_api)
    mock_api.routes.insert(0, {"method": "POST", "path": re.compile(r"/api2/json/nodes/pve\d/lxc"),
                               "json": answer,
                               "status": 500, "headers": {}, "times": 1})
    _vendor().create_object("vms", _settings())
    assert len(mock_api.requests_to("POST", r"/api2/json/nodes/pve\d/lxc")) == 2


@pytest.mark.parametrize("settings, message", [
    (_settings(ssh_keys=[]), "Missing settings for vms: ssh_keys"),
    (_settings(kind="qemu"), "kind"),
    (_settings(size="3c-5g"), "presets of cores and memory"),
    (_settings(user_data="#cloud-config"), "user_data"),
])
def test_settings_a_container_cannot_be_made_with_are_refused_before_a_request(mock_api, settings, message):
    with pytest.raises(DbaError, match=message):
        _vendor().check_create_settings("vms", settings)
    assert mock_api.requests == []


def test_a_template_the_node_lacks_is_named_with_those_it_has(mock_api):
    _cluster(mock_api)
    _created_guest(mock_api)
    with pytest.raises(DbaError, match="no container template 'ubuntu-24.04'.*debian-13-standard_13.6-1"):
        _vendor().create_object("vms", _settings(image="ubuntu-24.04"))


def test_a_name_taken_by_a_guest_of_the_plugin_is_refused(mock_api):
    _cluster(mock_api, guests=[{"type": "lxc", "vmid": 9101, "name": "db-1", "node": "pve1", "pool": "dba"}])
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9101/config", {"data": {"description": proxmox.notes({})}})
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9101/status/current", {"data": {"name": "db-1"}})
    with pytest.raises(DbaError, match="named 'db-1' already"):
        _vendor().create_object("vms", _settings())


def _status(mock_api, status="running", interfaces=None):
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9101/status/current",
                 {"data": {"status": status, "name": "db-1", "cpus": 2, "maxmem": 4 * GIB, "maxdisk": 16 * GIB}})
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9101/interfaces", {"data": interfaces or []})
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9101/config", {"data": {"hostname": "db-1"}})


def test_a_container_is_creating_until_its_task_ended_then_starting_until_it_has_an_address(mock_api):
    _cluster(mock_api)
    _created_guest(mock_api, task_status={"status": "running"})
    vendor = _vendor()
    created = vendor.create_object("vms", _settings())
    assert vendor.current_status("vms", created)["status"] == "creating"

    mock_api.routes = [route for route in mock_api.routes if "tasks" not in route["path"].pattern]
    mock_api.add("GET", r"/api2/json/nodes/pve2/tasks/.+/status", {"data": {"status": "stopped", "exitstatus": "OK"}})
    _status(mock_api, interfaces=[{"name": "lo", "inet": "127.0.0.1/8"}])
    starting = vendor.current_status("vms", created)
    assert (starting["status"], starting["state"]) == ("starting", "pending")
    assert vendor.addresses("vms", starting) == {"public": None, "private": None}

    mock_api.routes = [route for route in mock_api.routes if "interfaces" not in route["path"].pattern]
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9101/interfaces",
                 {"data": [{"name": "lo", "inet": "127.0.0.1/8"}, {"name": "eth0", "inet": "192.0.2.44/24"}]})
    ready = vendor.current_status("vms", created)
    assert (ready["status"], ready["state"], ready["labels"]) == ("running", "ready", LABELS)
    assert vendor.addresses("vms", ready) == {"public": "192.0.2.44", "private": "192.0.2.44"}
    assert ready["properties"]["task"] == created["properties"]["task"]
    # the task was seen ending well: later polls do not ask for it again
    assert len(mock_api.requests_to("GET", r"/api2/json/nodes/pve2/tasks/.+/status")) == 2


def test_a_failed_creation_task_fails_the_guest(mock_api):
    _cluster(mock_api)
    _created_guest(mock_api, task_status={"status": "stopped", "exitstatus": "unable to create CT 9101"})
    vendor = _vendor()
    failed = vendor.current_status("vms", vendor.create_object("vms", _settings()))
    assert failed["state"] == "failed" and "unable to create CT 9101" in failed["status"]


@pytest.mark.parametrize("status, answer", [
    (500, {"errors": "Configuration file 'nodes/pve2/lxc/9101.conf' does not exist"}),
    (403, {"message": "Permission check failed (/vms/9101, VM.Audit)"}),  # left the pool with its deletion
])
def test_a_guest_that_is_gone_is_not_found(mock_api, status, answer):
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9101/status/current", answer, status=status)
    gone = proxmox.guest({"type": "lxc", "vmid": 9101, "node": "pve2"}, {})
    with pytest.raises(DbaError, match="no Proxmox VE guest 9101"):
        _vendor().current_status("vms", gone)
    # deleting it finds it gone too: the provisioner takes that as deleted
    with pytest.raises(v.ObjectNotFound):
        _vendor().delete_found("vms", gone)
    assert mock_api.requests_to("DELETE", r".*") == []


def test_a_guest_deleted_since_the_listing_is_left_out(mock_api):
    labels = {"dba_project": "default"}
    _cluster(mock_api, guests=[
        {"type": "lxc", "vmid": vmid, "name": f"g{vmid}", "node": "pve1", "pool": "dba"} for vmid in (9001, 9002)])
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9001/config", {"data": {"description": proxmox.notes(labels)}})
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9002/config",
                 {"errors": "Configuration file 'nodes/pve1/lxc/9002.conf' does not exist"}, status=500)
    assert [config["description"] for _, config in _vendor()._pooled()] == [proxmox.notes(labels)]


def test_a_running_container_is_stopped_then_deleted_with_its_disks(mock_api):
    _status(mock_api)
    mock_api.add("POST", r"/api2/json/nodes/pve2/lxc/9101/status/stop", {"data": "UPID:pve2:stop"})
    mock_api.add("DELETE", r"/api2/json/nodes/pve2/lxc/9101", {"data": "UPID:pve2:destroy"})
    mock_api.add("GET", r"/api2/json/nodes/pve2/tasks/.+/status", {"data": {"status": "stopped", "exitstatus": "OK"}})
    obj = proxmox.guest({"type": "lxc", "vmid": 9101, "node": "pve2", "status": "running"}, {})
    deleted = _vendor().delete_found("vms", obj)
    assert deleted["result"] == {"task": "UPID:pve2:destroy", "status": "deleted"}
    request = mock_api.requests_to("DELETE", r"/api2/json/nodes/pve2/lxc/9101")[0]
    assert request["params"] == {"purge": "1", "destroy-unreferenced-disks": "1"}
    assert [r["path"].rsplit("/", 2)[-2] for r in mock_api.requests if "/tasks/" in r["path"]] == [
        "UPID:pve2:stop", "UPID:pve2:destroy"]


def test_new_labels_leave_the_rest_of_the_notes_alone(mock_api):
    text = "Mine, above.\n\n" + proxmox.notes(LABELS) + "\n\nMine, below.\n"
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9101/config", {"data": {"description": text}})
    mock_api.add("PUT", r"/api2/json/nodes/pve2/lxc/9101/config", {"data": None})
    changed = {**LABELS, "dba_design": "r-2"}
    obj = proxmox.guest({"type": "lxc", "vmid": 9101, "node": "pve2"}, LABELS)
    assert _vendor().update_found("vms", obj, {"labels": changed})["labels"] == changed
    [sent] = mock_api.requests_to("PUT", r".*/config")
    assert sent["json"]["description"] == text.replace(proxmox.notes(LABELS), proxmox.notes(changed))
    # labels are all that changes in place
    with pytest.raises(SettingError):
        _vendor().update_found("vms", obj, {"size": "4c-8g"})


def test_a_failed_deletion_says_why(mock_api):
    _status(mock_api, status="stopped")
    mock_api.add("DELETE", r"/api2/json/nodes/pve2/lxc/9101", {"data": "UPID:pve2:destroy"})
    mock_api.add("GET", r"/api2/json/nodes/pve2/tasks/.+/status",
                 {"data": {"status": "stopped", "exitstatus": "storage is locked"}})
    obj = proxmox.guest({"type": "lxc", "vmid": 9101, "node": "pve2"}, {})
    with pytest.raises(DbaError, match="could not delete the guest 9101: storage is locked"):
        _vendor().delete_found("vms", obj)
    assert mock_api.requests_to("POST", r".*/status/stop") == []


def test_nothing_a_guest_costs_needs_consent():
    vendor = _vendor()
    assert vendor.is_free_to_create("vms", _settings()) and vendor.is_free("vms", {})


def test_without_a_pool_to_put_it_in_no_guest_is_created(mock_api):
    _cluster(mock_api)
    mock_api.routes.insert(0, {"method": "GET", "path": re.compile(r"/api2/json/pools"),
                               "json": {"data": []}, "status": 200, "headers": {}, "times": None})
    _created_guest(mock_api)
    with pytest.raises(DbaError, match="sees no resource pool"):
        _vendor().create_object("vms", _settings())
    assert mock_api.requests_to("POST", r".*/lxc") == []


# --- The provisioner on Proxmox VE (the LAN layout) ---------------------------------------


def _shop(**target):
    from dba_plugin.dba_core.tests.fake_cloud import shop

    document = shop("proxmox")
    document["targets"]["test"] = {
        "vendor": "proxmox", "project": "shop-test",
        "groups": {"db": {"size": "2c-4g", "disk_gb": 40}, "mgmt": {"size": "1c-2g"}, "proxy": {"size": "1c-1g"}},
        **target,
    }
    return document


def test_the_provisioner_spreads_the_set_over_the_hosts_with_no_network_or_firewall(mock_api):
    from dba_plugin.dba_core.lib.provider import NodeProvider
    from dba_plugin.dba_core.tests.fake_cloud import ssh_key

    _cluster(mock_api)
    provider = NodeProvider(_vendor(), "dp-1")
    assert provider.capabilities() == {"host_spreading"}
    assert provider.login_user() == "root"  # no cloud-init: node access creates the admin user as root
    plan = provider.plan(_shop(), "test")
    assert [(c.op, c.object_type, c.name) for c in plan.changes] == [
        ("create", "vms", f"shop-test-{node}") for node in ("db-1", "db-2", "mgmt-1", "proxy-1")]
    assert [entry["what"] for entry in plan.not_applied] == ["network", "firewall", "placement_group"]
    assert "share 2 hosts" in plan.not_applied[2]["message"]
    vms = {c.name: c.settings for c in plan.changes}
    db = vms["shop-test-db-1"]
    assert {key: db[key] for key in ("image", "size", "disk_gb", "location", "ssh_keys")} == {
        "image": "debian-13-standard", "size": "2c-4g", "disk_gb": 40, "location": "pve1", "ssh_keys": [ssh_key()]}
    assert not {"networks", "user_data", "firewalls", "placement_group", "volumes"} & set(db)
    # the set's nodes and the management node take the hosts in turn; the proxy goes where there is room
    assert [vms[f"shop-test-{n}"].get("location") for n in ("db-1", "db-2", "mgmt-1", "proxy-1")] == [
        "pve1", "pve2", "pve1", None]
    # the settings are ones the vendor takes
    _vendor().check_create_settings("vms", db)


def _shop_with_workbench():
    document = _shop()
    document["design"]["groups"]["mgmt"]["components"].append("workbench")
    document["design"]["components"] = {"workbench": {"users": ["alice"]}}
    return document


def test_a_node_with_the_workbench_goes_where_its_template_is(mock_api):
    from dba_plugin.dba_core.lib.general import DbaError
    from dba_plugin.dba_core.lib.provider import NodeProvider

    template = "debian-13-mariadb-shell-workbench"
    document = _shop_with_workbench()
    _cluster(mock_api)
    _grants(mock_api, {})
    with pytest.raises(DbaError, match=f"No host of the target has the template `{template}`.*the API token may not"):
        NodeProvider(_vendor(), "dp-1").plan(document, "test")
    vendor = _vendor()
    info = vendor.object_info("vms")
    info["images"].append({"name": f"{template}_26.12.2_amd64.tar.zst", "locations": ["pve2"]})
    vendor.object_info = lambda object_type: info
    vms = {c.name: c.settings for c in NodeProvider(vendor, "dp-1").plan(document, "test").changes}
    assert vms["shop-test-mgmt-1"]["image"] == template and vms["shop-test-mgmt-1"]["location"] == "pve2"
    assert vms["shop-test-db-1"]["image"] == "debian-13-standard"


def test_a_management_node_is_made_again_only_where_the_workbenchs_template_is(mock_api):
    from dba_plugin.dba_core.lib.general import DbaError
    from dba_plugin.dba_core.lib.provider import NodeProvider

    template = "debian-13-mariadb-shell-workbench"
    document = _shop_with_workbench()
    _cluster(mock_api)
    _grants(mock_api, {})
    vendor = _vendor()
    info = vendor.object_info("vms")
    vendor.object_info = lambda object_type: info
    provider = NodeProvider(vendor, "dp-1")
    node = {"id": "9001", "name": "shop-test-mgmt-1", "object_type": "vms", "size": "1c-2g", "location": "pve1",
            "state": "ready", "labels": {"dba_deployment": "dp-1", "dba_group": "mgmt", "dba_node": "shop-test-mgmt-1"}}
    provider._listing = lambda all_keys=False: ({"vms": [node]}, [])

    def planned() -> dict:
        return {c.name: c for c in provider.plan(document, "test").changes if c.object_type == "vms"}

    assert planned()["shop-test-mgmt-1"].op == "relabel", "one not made again needs no template"
    document["targets"]["test"]["groups"]["mgmt"]["size"] = "2c-4g"
    with pytest.raises(DbaError, match="No host of the target has the template"):
        planned()
    info["images"].append({"name": f"{template}_26.12.2_amd64.tar.zst", "locations": ["pve2"]})
    again = planned()["shop-test-mgmt-1"]
    assert again.op == "replace" and again.settings["location"] == "pve2"


def _grants(mock_api, granted):
    """What the token may, by path: a privilege's value says only whether it is inherited below."""
    mock_api.add("GET", r"/api2/json/access/permissions", lambda request: (200, {"data": {
        request["params"]["path"]: dict.fromkeys(granted.get(request["params"]["path"], ()), 0)}}))


@pytest.fixture
def released(monkeypatch):
    """The release's template, and downloads turned on."""
    from dba_plugin.dba_core.lib.packages import publishers, settings

    name = "debian-13-mariadb-shell-workbench_27.1.0_amd64.tar.zst"
    offer = publishers.Offer("workbench-template", "27.1.0", "linux-x64", name, f"https://github.example/{name}",
                             "ab" * 32, 950_000_000)
    monkeypatch.setattr(publishers, "image", lambda name: offer)
    monkeypatch.setattr(settings, "read", lambda: settings.Settings(downloads=True))
    return offer


MAY_DOWNLOAD = {"/storage/local-btrfs": ["Datastore.AllocateTemplate"], "/nodes/pve2": ["Sys.AccessNetwork"]}


def test_a_host_that_may_downloads_the_workbenchs_template_first(mock_api, released, monkeypatch):
    from dba_plugin.dba_core.lib import provider as provider_lib

    document = _shop_with_workbench()
    _cluster(mock_api)
    _grants(mock_api, MAY_DOWNLOAD)
    provider = provider_lib.NodeProvider(_vendor(), "dp-1")
    plan = provider.plan(document, "test")
    download = next(c for c in plan.changes if c.object_type == "image")
    assert download.as_dict() == {"op": "create", "what": "image", "name": released.name, "billed": False,
                                  "reason": download.reason}
    assert "pve2 downloads" in download.reason and "950.0 MB" in download.reason
    assert next(c for c in plan.changes if c.name == "shop-test-mgmt-1").settings["location"] == "pve2"
    # it is made before the nodes
    done = []
    monkeypatch.setattr(provider.vendor, "download_image", lambda settings: done.append(settings["name"]))
    monkeypatch.setattr(provider.vendor, "create_object", lambda object_type, settings: done.append(settings["name"]))

    provider.apply(plan.changes, FakeTask())
    assert done[0] == released.name and "shop-test-mgmt-1" in done


def test_the_template_is_downloaded_to_the_host_with_the_fewest_nodes(mock_api, released):
    from dba_plugin.dba_core.lib.provider import NodeProvider

    hosts = ("pve1", "pve2", "pve3")
    _cluster(mock_api, nodes=[{"type": "node", "node": host, "status": "online", "maxcpu": 16, "maxmem": 64 * GIB,
                               "mem": 4 * GIB} for host in hosts])
    _grants(mock_api, {"/storage/local-btrfs": ["Datastore.AllocateTemplate"],
                       **{f"/nodes/{host}": ["Sys.AccessNetwork"] for host in hosts}})
    changes = {c.name: c.settings for c in NodeProvider(_vendor(), "dp-1").plan(_shop_with_workbench(), "test").changes}
    assert [changes[name]["location"] for name in ("shop-test-db-1", "shop-test-db-2", "shop-test-mgmt-1")] == [
        "pve1", "pve2", "pve3"]
    assert changes[released.name]["location"] == "pve3"


def test_without_a_release_or_downloads_the_plan_says_why(mock_api, released, monkeypatch):
    from dba_plugin.dba_core.lib.packages import publishers, settings
    from dba_plugin.dba_core.lib.provider import NodeProvider

    document = _shop_with_workbench()
    _cluster(mock_api)
    _grants(mock_api, MAY_DOWNLOAD)
    monkeypatch.setattr(publishers, "image", lambda name: None)
    with pytest.raises(DbaError, match="no release of mariadb-shell-workbench holds it yet"):
        NodeProvider(_vendor(), "dp-1").plan(document, "test")
    monkeypatch.setattr(settings, "read", lambda: settings.Settings(downloads=False))
    with pytest.raises(DbaError, match="downloads are turned off"):
        NodeProvider(_vendor(), "dp-1").plan(document, "test")


def test_proxmox_downloads_a_template_and_checks_it(mock_api):
    _cluster(mock_api)
    _grants(mock_api, MAY_DOWNLOAD)
    vendor = _vendor()
    assert vendor.image_downloads() == {"pve2": "local-btrfs"}
    mock_api.add("POST", r"/api2/json/nodes/pve2/storage/local-btrfs/download-url", {"data": "UPID:pve2:1:download:"})
    mock_api.add("GET", r"/api2/json/nodes/pve2/tasks/.+/status", {"data": {"status": "stopped", "exitstatus": "OK"}})
    wanted = {"location": "pve2", "storage": "local-btrfs", "name": "workbench.tar.zst",
              "url": "https://github.example/workbench.tar.zst", "sha256": "ab" * 32}
    vendor.download_image(wanted)
    vendor.download_image({**wanted, "name": "debian-13-standard_13.6-1_amd64.tar.zst"})   # there already
    sent = mock_api.requests_to("POST", r".*/download-url")
    assert [request["json"] for request in sent] == [{
        "content": "vztmpl", "filename": "workbench.tar.zst", "url": wanted["url"], "checksum": "ab" * 32,
        "checksum-algorithm": "sha256"}]
    mock_api.add("GET", r"/api2/json/nodes/pve1/tasks/.+/status",
                 {"data": {"status": "stopped", "exitstatus": "checksum mismatch"}})
    mock_api.add("POST", r"/api2/json/nodes/pve1/storage/local-btrfs/download-url", {"data": "UPID:pve1:1:download:"})
    with pytest.raises(DbaError, match="could not download workbench.tar.zst.*checksum mismatch"):
        vendor.download_image({**wanted, "location": "pve1"})


def test_the_target_names_the_hosts_to_spread_over(mock_api):
    from dba_plugin.dba_core.lib.provider import NodeProvider

    _cluster(mock_api)
    plan = NodeProvider(_vendor(), "dp-1").plan(_shop(locations=["pve3", "pve2", "pve1"]), "test")
    assert [c.settings.get("location") for c in plan.changes] == ["pve3", "pve2", "pve1", None]
    assert [entry["what"] for entry in plan.not_applied] == ["network", "firewall"]


def test_a_proxmox_target_takes_no_cloud_settings():
    from dba_plugin.dba_core.lib.topology import validation

    found = validation.validate(_shop(network="10.0.0.0/24", ssh_sources=["192.0.2.1/32"]))
    assert {f["code"] for f in found if f["severity"] == "error"} == {"target_setting"}
    assert validation.blocking(validation.validate(_shop()), "test") == []


def test_a_new_node_goes_to_the_host_with_the_fewest_and_a_node_keeps_its_host(mock_api):
    from dba_plugin.dba_core.lib.provider import NodeProvider

    labels = {"dba_deployment": "dp-1", "dba_group": "db", "dba_node": "shop-test-db-1", "dba_set": "main",
              "dba_project": "default"}
    _cluster(mock_api, guests=[{"type": "lxc", "vmid": 9001, "name": "shop-test-db-1", "node": "pve2",
                                "pool": "dba", "maxcpu": 2, "maxmem": 4 * GIB}])
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9001/config", {"data": {"description": proxmox.notes(labels)}})
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9001/status/current",
                 {"data": {"name": "shop-test-db-1", "status": "running"}})
    vendor = _vendor()
    vendor.project = "default"
    plan = NodeProvider(vendor, "dp-1").plan(_shop(), "test")
    # db-1 is on pve2, so db-2 takes pve1; the management node takes the first of two hosts with one each
    assert [(c.name, c.settings.get("location")) for c in plan.changes if c.op == "create"] == [
        ("shop-test-db-2", "pve1"), ("shop-test-mgmt-1", "pve1"), ("shop-test-proxy-1", None)]


def test_the_nodes_kept_are_counted_before_a_new_one_is_placed(mock_api):
    """db-1 comes back while db-2 stays on pve1: db-1 takes the empty host, though it is placed first."""
    from dba_plugin.dba_core.lib.provider import NodeProvider

    labels = {"dba_deployment": "dp-1", "dba_group": "db", "dba_node": "shop-test-db-2", "dba_set": "main",
              "dba_project": "default"}
    _cluster(mock_api, guests=[{"type": "lxc", "vmid": 9002, "name": "shop-test-db-2", "node": "pve1",
                                "pool": "dba", "maxcpu": 2, "maxmem": 4 * GIB}])
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9002/config", {"data": {"description": proxmox.notes(labels)}})
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9002/status/current",
                 {"data": {"name": "shop-test-db-2", "status": "running"}})
    vendor = _vendor()
    vendor.project = "default"
    plan = NodeProvider(vendor, "dp-1").plan(_shop(), "test")
    assert [(c.name, c.settings.get("location")) for c in plan.changes if c.op == "create"] == [
        ("shop-test-db-1", "pve2"), ("shop-test-mgmt-1", "pve1"), ("shop-test-proxy-1", None)]


def test_without_a_host_to_spread_over_the_plan_says_so(mock_api):
    from dba_plugin.dba_core.lib.provider import NodeProvider

    _cluster(mock_api, nodes=[{"type": "node", "node": "pve1", "status": "offline", "maxcpu": 16,
                               "maxmem": 32 * GIB}])
    plan = NodeProvider(_vendor(), "dp-1").plan(_shop(), "test")
    assert [entry["what"] for entry in plan.not_applied] == ["network", "firewall", "placement_group"]
    assert "offers no host" in plan.not_applied[2]["message"]
    assert not [c.name for c in plan.changes if {"placement_group", "location"} & set(c.settings)]


def test_a_name_just_created_is_refused_before_the_listing_shows_it(mock_api):
    """The cluster's listing lags seconds behind a create: the name is claimed meanwhile."""
    _cluster(mock_api)
    _created_guest(mock_api)
    vendor = _vendor()
    created = vendor.create_object("vms", _settings())
    with pytest.raises(DbaError, match="named 'db-1' already"):
        vendor.create_object("vms", _settings())
    assert len(mock_api.requests_to("POST", r"/api2/json/nodes/pve\d/lxc")) == 1

    # deleted, the name is free again: a node replaced is created anew under it
    _status(mock_api, status="stopped")
    mock_api.add("DELETE", r"/api2/json/nodes/pve2/lxc/9101", {"data": "UPID:pve2:destroy"})
    vendor.delete_found("vms", created)
    vendor.create_object("vms", _settings())
    assert len(mock_api.requests_to("POST", r"/api2/json/nodes/pve\d/lxc")) == 2


def test_a_create_that_fails_leaves_its_name_free(mock_api):
    _cluster(mock_api)
    vendor = _vendor()
    with pytest.raises(DbaError, match="no container template"):
        vendor.create_object("vms", _settings(image="ubuntu-24.04-standard"))
    _created_guest(mock_api)
    vendor.create_object("vms", _settings())


# --- A private network behind a gateway ---------------------------------------------------


def _private(mock_api, guests=()):
    """The cluster with the VNet dbanet, and guests as (vmid, name, labels, configuration)."""
    # before _cluster's own network: the first route that matches answers
    mock_api.add("GET", r"/api2/json/nodes/pve\d/network", {"data": [
        {"iface": "dbanet", "type": "vnet"}, {"iface": "lan0", "type": "bridge"}]})
    _cluster(mock_api, guests=[{"type": "lxc", "vmid": vmid, "name": name, "node": "pve1", "pool": "dba"}
                               for vmid, name, _, _ in guests])
    for vmid, name, labels, config in guests:
        mock_api.add("GET", rf"/api2/json/nodes/pve1/lxc/{vmid}/config",
                     {"data": {"hostname": name, "description": proxmox.notes(labels), **config}})
    mock_api.add("GET", r"/api2/json/cluster/sdn/vnets/dbanet/subnets", {"data": [{"cidr": "10.240.0.0/29"}]})
    mock_api.add("GET", r"/api2/json/nodes/pve\d/network/lan0",
                 {"data": {"iface": "lan0", "cidr": "192.0.2.201/24", "gateway": "192.0.2.1"}})
    _created_guest(mock_api)
    return Proxmox(api_key=TOKEN, endpoint=RANGE_ENDPOINT)


def _body(mock_api, index=0):
    return mock_api.requests_to("POST", r"/api2/json/nodes/pve\d/lxc")[index]["json"]


GATEWAY = (9001, "gw-1", {"dba_deployment": "d-1", "dba_private_network": "dbanet"},
           {"net0": "name=eth0,bridge=lan0,ip=192.0.2.230/24", "net1": "name=eth1,bridge=dbanet,ip=10.240.0.1/29"})


def test_a_gateway_has_a_device_on_each_network(mock_api, no_claims):
    created = _private(mock_api).create_object("vms", _settings(private_network="dbanet"))
    body = _body(mock_api)
    # the bridge is the only one: a virtual network listed with it is none
    assert body["net0"] == "name=eth0,bridge=lan0,ip=192.0.2.230/24,gw=192.0.2.1"
    assert body["net1"] == "name=eth1,bridge=dbanet,ip=10.240.0.1/29,mtu=1450"
    assert not {"private_network", "gateway"} & set(body)
    assert created["labels"] == {**LABELS, "dba_private_network": "dbanet"}
    assert proxmox.labels_of(body["description"]) == created["labels"]


def test_a_guest_behind_a_gateway_is_on_the_private_network_only(mock_api, no_claims):
    vendor = _private(mock_api, [GATEWAY])
    created = vendor.create_object("vms", _settings(private_network="dbanet", gateway="gw-1"))
    vendor.create_object("vms", _settings(name="db-2", private_network="dbanet", gateway="10.240.0.1"))
    assert _body(mock_api)["net0"] == "name=eth0,bridge=dbanet,ip=10.240.0.2/29,gw=10.240.0.1,mtu=1450"
    assert _body(mock_api, 1)["net0"] == "name=eth0,bridge=dbanet,ip=10.240.0.3/29,gw=10.240.0.1,mtu=1450"
    assert "net1" not in _body(mock_api)
    assert created["labels"]["dba_gateway"] == "gw-1"


def test_a_gateway_made_again_takes_the_address_its_guests_name(mock_api, no_claims):
    def behind(vmid, deployment, gateway, own):
        return (vmid, f"db-{vmid}", {"dba_deployment": deployment},
                {"net0": f"name=eth0,bridge=dbanet,ip={own}/29,gw={gateway}"})
    vendor = _private(mock_api, [behind(9002, "d-1", "10.240.0.4", "10.240.0.2"),
                                 behind(9003, "d-2", "10.240.0.5", "10.240.0.3")])
    vendor.create_object("vms", _settings(private_network="dbanet"))
    assert "ip=10.240.0.4/29" in _body(mock_api)["net1"], "not the other deployment's, nor the first free one"


def test_what_a_private_network_needs(mock_api, no_claims, monkeypatch):
    monkeypatch.setattr(proxmox, "_sleep", lambda seconds: None)
    vendor = _private(mock_api)
    for settings, problem in (({"gateway": "gw-1"}, "name the private_network too"),
                              ({"gateway": "gw-1", "private_network": "dbanet", "bridge": "lan0"}, "leave the bridge"),
                              ({"gateway": "gw-1", "private_network": "dbanet"}, "No guest 'gw-1'"),
                              ({"gateway": "10.240.0.1", "private_network": "dbanet", "address": "10.9.0.1"},
                               "not on the private network's subnet 10.240.0.0/29")):
        with pytest.raises(SettingError, match=problem):
            vendor.create_object("vms", _settings(**settings))
    mock_api.add("GET", r"/api2/json/cluster/sdn/vnets/other/subnets",
                 lambda request: (403, {"message": "Permission check failed"}))
    with pytest.raises(SettingError, match="sees no private network 'other'"):
        vendor.create_object("vms", _settings(private_network="other"))
    assert not mock_api.requests_to("POST", r"/api2/json/nodes/pve\d/lxc")


@pytest.mark.parametrize("labels, found, public, private, state", [
    ({}, ["192.0.2.5"], "192.0.2.5", "192.0.2.5", "ready"),
    ({"dba_private_network": "dbanet"}, ["192.0.2.5", "10.240.0.1"], "192.0.2.5", "10.240.0.1", "ready"),
    # a gateway whose device on the bridge waits for DHCP is not ready
    ({"dba_private_network": "dbanet"}, ["10.240.0.1"], "10.240.0.1", None, "pending"),
    ({"dba_private_network": "dbanet", "dba_gateway": "gw-1"}, ["10.240.0.2"], None, "10.240.0.2", "ready"),
])
def test_which_network_an_address_is_on(mock_api, labels, found, public, private, state):
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9001/status/current",
                 {"data": {"status": "running", "name": "db-1", "vmid": 9001}})
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9001/interfaces", {"data": [
        {"name": "lo", "inet": "127.0.0.1/8"}, *({"name": "eth", "inet": f"{ip}/24"} for ip in found)]})
    vendor = _vendor()
    status = vendor.current_status("vms", proxmox.guest({"vmid": 9001, "node": "pve1", "type": "lxc"}, labels))
    assert status["state"] == state
    assert vendor.addresses("vms", status) == {"public": public, "private": private}


# --- Setting the private network up -------------------------------------------------------


def _sdn(mock_api, zones=(), vnets=(), subnets=()):
    mock_api.add("GET", r"/api2/json/cluster/sdn/zones", {"data": list(zones)})
    mock_api.add("GET", r"/api2/json/cluster/sdn/vnets", {"data": list(vnets)})
    mock_api.add("GET", r"/api2/json/cluster/sdn/vnets/dbanet/subnets", {"data": list(subnets)})
    mock_api.add("GET", r"/api2/json/cluster/status", {"data": [
        {"type": "cluster", "name": "lab"}, {"type": "node", "ip": "192.0.2.12"}, {"type": "node", "ip": "192.0.2.11"}]})
    mock_api.add("POST", r"/api2/json/cluster/sdn/.*", {"data": None})
    mock_api.add("PUT", r"/api2/json/cluster/sdn", {"data": "UPID:pve2:0002:reloadnetworkall::dba@pve!admin:"})
    mock_api.add("PUT", r"/api2/json/access/acl", {"data": None})
    mock_api.add("GET", r"/api2/json/nodes/pve2/tasks/.+/status", {"data": {"status": "stopped", "exitstatus": "OK"}})


ZONE = {"zone": "dbavx", "type": "vxlan", "peers": "192.0.2.11,192.0.2.12", "mtu": 1450}
VNET = {"vnet": "dbanet", "zone": "dbavx", "tag": 10240}
SUBNET = {"cidr": "10.240.0.0/24"}


def _changed(mock_api):
    return [(r["method"], r["path"].removeprefix("/api2/json"), r["json"]) for r in mock_api.requests
            if r["method"] != "GET"]


def test_the_private_network_is_created_applied_and_granted(mock_api):
    _sdn(mock_api, vnets=[{"vnet": "other", "zone": "z", "tag": 10240}])
    mock_api.add("GET", r"/api2/json/cluster/sdn/vnets/other/subnets", {"data": []})
    answer = private_network.create(_vendor(), "dba@pve!limited")
    assert _changed(mock_api) == [
        ("POST", "/cluster/sdn/zones", ZONE),
        ("POST", "/cluster/sdn/vnets", {"vnet": "dbanet", "zone": "dbavx", "tag": 10241,
                                        "alias": "MariaDB deployments"}),
        ("POST", "/cluster/sdn/vnets/dbanet/subnets", {"subnet": "10.240.0.0/24", "type": "subnet"}),
        ("PUT", "/cluster/sdn", {}),
        ("PUT", "/access/acl", {"path": "/sdn/zones/dbavx/dbanet", "roles": "PVESDNUser",
                                "tokens": "dba@pve!limited", "propagate": 1})]
    assert answer["private_network"] == "dbanet" and answer["peers"] == ["192.0.2.11", "192.0.2.12"]


def test_a_network_that_is_there_is_only_granted(mock_api):
    _sdn(mock_api, [ZONE], [VNET], [SUBNET])
    private_network.create(_vendor(), "dba@pve!limited")
    assert [path for _, path, _ in _changed(mock_api)] == ["/access/acl"]


def test_a_network_created_but_not_applied_is_applied(mock_api):
    _sdn(mock_api, [{"zone": "dbavx", "state": "new", "pending": ZONE}], [{**VNET, "state": "new"}],
         [{**SUBNET, "state": "new"}])
    private_network.create(_vendor(), "dba@pve!limited")
    assert [path for _, path, _ in _changed(mock_api)] == ["/cluster/sdn", "/access/acl"]


@pytest.mark.parametrize("zones, vnets, subnets, options, problem", [
    ([{**ZONE, "zone": "mine", "state": "new"}], [], [], {}, "not applied yet"),
    ([{**ZONE, "state": "changed"}], [VNET], [SUBNET], {}, "not applied yet"),
    ([{**ZONE, "peers": "192.0.2.11"}], [], [], {}, "a zone 'dbavx' already"),
    ([ZONE], [{**VNET, "zone": "z"}], [], {}, "in the zone 'z'"),
    ([], [{**VNET, "zone": "z"}], [], {}, "in the zone 'z'"),
    ([ZONE], [VNET], [{"cidr": "10.9.0.0/24"}], {}, "has the subnet 10.9.0.0/24 already"),
    ([], [], [], {"subnet": "192.0.2.0/24"}, "holds the nodes' own addresses"),
    ([], [], [], {"subnet": "8.8.8.0/24"}, "must be a private range"),
    ([], [], [], {"name": "Too-long-name"}, "is no name"),
])
def test_nothing_is_changed_where_the_network_cannot_be_made(mock_api, zones, vnets, subnets, options, problem):
    _sdn(mock_api, zones, vnets, subnets)
    with pytest.raises(DbaError, match=problem):
        private_network.create(_vendor(), "dba@pve!limited", **options)
    assert _changed(mock_api) == []


def test_a_private_target_makes_the_management_node_the_gateway(mock_api):
    from dba_plugin.dba_core.lib.provider import NodeProvider

    _cluster(mock_api)
    plan = NodeProvider(_vendor(), "dp-1").plan(_shop(private_network="dbanet"), "test")
    assert {c.name: c.settings.get("gateway") for c in plan.changes} == {
        "shop-test-db-1": "shop-test-mgmt-1", "shop-test-db-2": "shop-test-mgmt-1", "shop-test-mgmt-1": None,
        "shop-test-proxy-1": "shop-test-mgmt-1"}
    assert {c.settings["private_network"] for c in plan.changes} == {"dbanet"}
    assert "network" not in [entry["what"] for entry in plan.not_applied]
    for change in plan.changes:
        _vendor().check_create_settings("vms", change.settings)


@pytest.mark.parametrize("target, groups, code, problem", [
    ({"gateway": "mgmt"}, {}, "target_setting", "name the `private_network` too"),
    ({"internet": False}, {}, "target_setting", "name the `private_network` too"),
    ({"debian_mirror": "http://mirror.example.com/debian"}, {}, "target_setting", "debian_mirror"),
    ({"debian_mirror": "http://x; }"}, {}, "target_setting", "debian_mirror"),
    ({"debian_mirror": "http://mirror.example.com:8081"}, {}, None, None),
    ({"private_network": "dbanet", "gateway": "db"}, {}, "target_setting", "cannot be the gateway"),
    ({"private_network": "dbanet", "gateway": "none"}, {}, "target_setting", "no group of the design"),
    ({"private_network": "dbanet"}, {"mgmt": {"components": ["monitoring"], "count": 2}}, "target_setting",
     "has 2"),
    ({"private_network": "dbanet"}, {"mgmt": {"components": ["rest_daemon"], "count": 1}}, "target_incomplete",
     "needs a gateway"),
    ({"private_network": "dbanet", "gateway": "proxy"}, {}, None, None),
])
def test_what_a_private_target_needs(target, groups, code, problem):
    from dba_plugin.dba_core.lib.topology import validation

    document = _shop(**target)
    document["design"]["groups"].update(groups)
    found = [f for f in validation.validate(document) if f["code"].startswith("target")]
    assert [f["code"] for f in found] == ([code] if code else [])
    assert problem is None or problem in found[0]["message"]


def test_a_deleted_guests_addresses_are_free_at_once(mock_api, no_claims):
    _private(mock_api)
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9001/status/current", {"data": {"status": "stopped"}})
    mock_api.add("GET", r"/api2/json/nodes/pve1/lxc/9001/config", {"data": GATEWAY[3]})
    mock_api.add("DELETE", r"/api2/json/nodes/pve1/lxc/9001", {"data": None})
    vendor = Proxmox(api_key=TOKEN, endpoint=RANGE_ENDPOINT)
    vendor.create_object("vms", _settings(private_network="dbanet"))
    vendor.delete_found("vms", proxmox.guest({"vmid": 9001, "node": "pve1", "type": "lxc", "name": "db-1"}, LABELS))
    vendor.create_object("vms", _settings(private_network="dbanet"))
    first, second = _body(mock_api), _body(mock_api, 1)
    assert (first["net0"], first["net1"]) == (second["net0"], second["net1"])


def test_a_create_that_fails_leaves_its_addresses_free(mock_api, no_claims):
    behind = (9002, "db-2", {"dba_deployment": LABELS["dba_deployment"]},
              {"net0": "name=eth0,bridge=dbanet,ip=10.240.0.2/29,gw=10.240.0.4"})
    vendor = _private(mock_api, [behind])
    mock_api.routes.insert(0, {"method": "POST", "path": re.compile(r"/api2/json/nodes/pve\d/lxc"),
                               "json": {"message": "no space left"}, "status": 500, "headers": {}, "times": 1})
    with pytest.raises(DbaError, match="no space left"):
        vendor.create_object("vms", _settings(private_network="dbanet"))
    vendor.create_object("vms", _settings(private_network="dbanet"))
    first, second = _body(mock_api), _body(mock_api, 1)
    assert "ip=10.240.0.4/29" in first["net1"]
    assert (first["net0"], first["net1"]) == (second["net0"], second["net1"])


def test_a_gateways_address_goes_to_no_other_guest(mock_api, no_claims):
    # the network's own gateway, and that of a deployment whose gateway is gone
    mock_api.add("GET", r"/api2/json/cluster/sdn/vnets/dbanet/subnets",
                 {"data": [{"cidr": "10.240.0.0/29", "gateway": "10.240.0.1"}]})
    vendor = _private(mock_api, [(9002, "db-9", {"dba_deployment": "d-9"},
                                  {"net0": "name=eth0,bridge=dbanet,ip=10.240.0.3/29,gw=10.240.0.2"})])
    vendor.create_object("vms", _settings(private_network="dbanet", gateway="10.240.0.4"))
    assert "ip=10.240.0.5/29" in _body(mock_api)["net0"]


@pytest.mark.parametrize("vnet, state", [("dbanet", "deleted"), ("other", "new")])
def test_a_subnet_that_waits_to_be_applied_stops_the_creation(mock_api, vnet, state):
    pending = {"cidr": "10.9.0.0/24" if vnet == "other" else SUBNET["cidr"], "state": state}
    mock_api.add("GET", rf"/api2/json/cluster/sdn/vnets/{vnet}/subnets", {"data": [pending]})
    _sdn(mock_api, [ZONE], [VNET, {"vnet": "other", "zone": "z", "tag": 7}], [SUBNET])
    mock_api.add("GET", r"/api2/json/cluster/sdn/vnets/other/subnets", {"data": []})
    with pytest.raises(DbaError, match=f"subnet .* of {vnet}"):
        private_network.create(_vendor(), "dba@pve!limited")
    assert _changed(mock_api) == []


def test_an_empty_gateway_is_a_finding():
    from dba_plugin.dba_core.lib.topology import validation

    document = _shop(private_network="dbanet", gateway="")
    document["design"]["groups"]["mgmt"]["components"] = ["rest_daemon"]
    assert "/targets/test/gateway" in [f["path"] for f in validation.validate(document)]


def test_the_default_gateway_cannot_move_while_there_are_nodes(mock_api):
    from dba_plugin.dba_core.lib.provider import NodeProvider
    from dba_plugin.dba_core.lib.topology.edits import EditError, apply_edits

    _cluster(mock_api)
    provider, document = NodeProvider(_vendor(), "dp-1"), _shop(private_network="dbanet")
    network = {"dba_deployment": provider.label, "dba_private_network": "dbanet"}
    vms = [{"id": "1", "name": "shop-test-mgmt-1", "labels": {**network, "dba_group": "mgmt"}, "properties": {}},
           {"id": "2", "name": "shop-test-db-1",
            "labels": {**network, "dba_group": "db", "dba_gateway": "shop-test-mgmt-1"}, "properties": {}}]
    provider._listing = lambda all_keys=False: ({"vms": vms}, [])
    provider.plan(document, "test")
    # naming the gateway it has changes nothing, naming another does
    named = apply_edits(document, [{"op": "set_target", "target": "test", "settings": {"gateway": "mgmt"}}],
                        deployed={"test"})
    provider.plan(named, "test")
    with pytest.raises(EditError, match="The `gateway` of the target"):
        apply_edits(document, [{"op": "set_target", "target": "test", "settings": {"gateway": "proxy"}}],
                    deployed={"test"})
    with pytest.raises(DbaError, match="cannot change while the target is deployed"):
        provider.plan(_shop(private_network="dbanet", gateway="proxy"), "test")


@pytest.mark.parametrize("deployed, wanted", [(None, "dbanet"), ("dbanet", None), ("dbanet", "other")])
def test_the_private_network_cannot_change_while_there_are_nodes(mock_api, deployed, wanted):
    from dba_plugin.dba_core.lib.provider import NodeProvider

    _cluster(mock_api)
    provider = NodeProvider(_vendor(), "dp-1")
    labels = {"dba_deployment": provider.label, "dba_group": "mgmt",
              **({"dba_private_network": deployed} if deployed else {})}
    provider._listing = lambda all_keys=False: (
        {"vms": [{"id": "1", "name": "shop-test-mgmt-1", "labels": labels, "properties": {}}]}, [])
    provider.plan(_shop(**({"private_network": deployed} if deployed else {})), "test")
    with pytest.raises(DbaError, match="The `private_network` of .* cannot change while the target is deployed"):
        provider.plan(_shop(**({"private_network": wanted} if wanted else {})), "test")


def test_renaming_the_gateways_group_renames_it_in_the_target():
    from dba_plugin.dba_core.lib.topology.edits import apply_edits

    after = apply_edits(_shop(private_network="dbanet", gateway="mgmt"),
                        [{"op": "rename_group", "group": "mgmt", "new_name": "ops"}])
    assert after["targets"]["test"]["gateway"] == "ops"


def test_new_labels_keep_those_of_a_guests_networks(mock_api):
    network = {"dba_private_network": "dbanet", "dba_gateway": "gw-1"}
    mock_api.add("GET", r"/api2/json/nodes/pve2/lxc/9101/config",
                 {"data": {"description": proxmox.notes({"env": "a", **network})}})
    mock_api.add("PUT", r"/api2/json/nodes/pve2/lxc/9101/config", {"data": None})
    obj = proxmox.guest({"type": "lxc", "vmid": 9101, "node": "pve2"}, {"env": "a", **network})
    assert _vendor().update_found("vms", obj, {"labels": {"env": "b"}})["labels"] == {"env": "b", **network}


def test_the_network_is_created_with_the_administrators_own_key(mock_api, clean_api_keys, monkeypatch):
    _api(mock_api)
    admin = TOKEN.replace("dba@pve!automation", "root@pam!admin")

    def store(token, project, context):
        operations.set_api_key("proxmox", token, project, endpoint=URL, tls_ca_certificate=TEST_CA_PEM,
                               context=context)
    used = []
    monkeypatch.setattr(private_network, "create", lambda vendor, token, **options: used.append(
        (proxmox.parse_token(vendor.api_key)[0], token)))
    store(TOKEN, "default", api_keys.CONTEXT_GUI)
    # the default project's limited token never stands in for the administrator's
    with pytest.raises(DbaError, match="No API key is stored for the project 'admin'"):
        private_network.create_with_stored_keys()
    store(admin, "admin", api_keys.CONTEXT_MCP)
    private_network.create_with_stored_keys()
    assert used == [("root@pam!admin", "dba@pve!automation")]


@pytest.mark.parametrize("edits, refused", [
    ([{"op": "set_target", "target": "test", "settings": {"gateway": "mgmt"}}], False),
    ([{"op": "set_target", "target": "test", "settings": {"gateway": "proxy"}}], True),
    # the design moves the default gateway
    ([{"op": "set_group", "group": "proxy", "components": ["monitoring"]},
      {"op": "set_group", "group": "mgmt", "components": ["garbd"]}], True),
    # a second group hosting monitoring, with the gateway named
    ([{"op": "set_group", "group": "proxy", "components": ["monitoring"]},
      {"op": "set_target", "target": "test", "settings": {"gateway": "mgmt"}}], False),
])
def test_the_gateway_in_effect_is_what_cannot_change_while_deployed(edits, refused):
    from dba_plugin.dba_core.lib import deployments
    from dba_plugin.dba_core.lib.topology import edits as edits_lib

    before = _shop(private_network="dbanet")
    after = edits_lib.apply_edits(before, edits)
    if not refused:
        assert edits_lib.apply_edits(before, edits, {"test"}) == after
        deployments._refuse_set_while_deployed(before, after, {"test"})
        # and back again: leaving out the default changes nothing either
        if len(edits) == 1:
            deployments._refuse_set_while_deployed(after, before, {"test"})
        return
    with pytest.raises(DbaError, match="The `gateway` of the target `test` cannot change"):
        edits_lib.apply_edits(before, edits, {"test"})
    with pytest.raises(DbaError, match="The `gateway` of the target `test` cannot change"):
        deployments._refuse_set_while_deployed(before, after, {"test"})


@pytest.mark.parametrize("settled", [
    {"op": "set_target", "target": "test", "settings": {"gateway": "mgmt"}},
    {"op": "set_group", "group": "proxy", "components": ["maxscale"]},
])
def test_a_gateway_an_edit_left_undecided_can_be_settled_by_the_next(settled):
    from dba_plugin.dba_core.lib import deployments
    from dba_plugin.dba_core.lib.topology import document as doc_lib, edits as edits_lib

    undecided = edits_lib.apply_edits(_shop(private_network="dbanet"), [
        {"op": "set_group", "group": "proxy", "components": ["monitoring"]}], {"test"})
    assert doc_lib.gateway_group(undecided, "test") is None
    after = edits_lib.apply_edits(undecided, [settled], {"test"})
    assert doc_lib.gateway_group(after, "test") == "mgmt"
    deployments._refuse_set_while_deployed(undecided, after, {"test"})
