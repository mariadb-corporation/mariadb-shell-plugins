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

"""The Proxmox VE vendor: a cluster on the user's own machines, through the
Proxmox VE API (``/api2/json``).

What differs from the cloud vendors:

* The API runs on the cluster's nodes, so a key is stored with its endpoint
  (``needs_endpoint``): the URL of a node's API, usually
  ``https://<node>:8006``, and the certificate it is trusted by - the
  cluster's CA (``/etc/pve/pve-root-ca.pem``, every node, all renewals) or
  one node's certificate, pinned by its fingerprint.
* The key is an API token: ``<user>@<realm>!<token id>=<secret>``, as
  Proxmox shows it when the token is created, sent as
  ``Authorization: PVEAPIToken=<user>@<realm>!<token id>=<secret>``.
* A cluster has no projects; the dba plugin labels what it creates for a
  project, as at the other vendors without projects.
* Nothing is billed: the cluster is the user's.

The ``vms`` object type is the cluster's guests, of the ``kind`` a setting
picks: ``lxc`` - an unprivileged system container, a whole Debian system
reached over SSH like a VM - and, later, ``qemu`` VMs. Proxmox has no sizes,
so :data:`SIZES` names CPU and memory presets; a location is a node. What the
plugin creates goes in a pool, with its labels as a line of JSON in its notes:
listing reads the notes of the guests in a pool, and a guest is the plugin's
when they hold that line. (A tag cannot mark it: a token whose rights come
from its pool may not set tags on a guest it creates, which is not in the
pool yet when Proxmox checks.) Creating, starting and deleting are
Proxmox tasks: a guest is ``creating`` until its creation task ended, and a
running container ``starting`` until it has an IPv4 address.

A guest is on the hosts' network, or on a private one: a virtual network
(VNet) of the cluster's software-defined network, which
:mod:`.private_network` sets up. A guest given a ``private_network`` alone is
a gateway, with a device on each; one that names its ``gateway`` too is on the
private network only, and reaches the outside through it.
"""

# cSpell:ignore mysqlsh MariaDB proxmox pveapitoken vmid nextid rootdir rootfs vztmpl upid
# cSpell:ignore exitstatus vmbr qemu

import ipaddress
import json
import re
import threading
import time

from dba_plugin.dba_core.lib import endpoints, object_types as types, rest_client, vendors
from dba_plugin.dba_core.lib import settings_fields as sf
from dba_plugin.dba_core.lib import vendor as v
from dba_plugin.dba_core.lib.general import DbaError, SettingError

API_PATH = "/api2/json"
TOKEN_PREFIX = "PVEAPIToken="

# The line of a guest's notes that holds its labels, as JSON.
_LABELS_LINE = re.compile(r"^dba-labels: (\{.*\})\s*$", re.M)
_NOTES = "Created by the MariaDB Shell dba plugin. Its labels follow; keep the line as it is.\n\n"

# The guests' kinds: what the ``kind`` setting picks, as Proxmox's API names them.
KIND_LXC = "lxc"
KIND_QEMU = "qemu"
CREATABLE_KINDS = (KIND_LXC,)

# CPU and memory presets, as ``size`` names them: <cores>c-<memory>g.
SIZES = tuple(f"{cores}c-{memory}g" for cores, memory in (
    (1, 1), (1, 2), (2, 2), (2, 4), (4, 4), (4, 8), (8, 16), (8, 32), (16, 32), (16, 64)))
_SIZE = re.compile(r"(?P<cores>\d+)c-(?P<memory>\d+)g")
DEFAULT_DISK_GB = 16

# How long a Proxmox task (stop, delete) is waited for, and how often it is asked.
TASK_TIMEOUT = 300.0
TASK_POLL_INTERVAL = 2.0
# How long a template's download is waited for: about 1 GB.
DOWNLOAD_TIMEOUT = 3600.0
# How often a guest id taken meanwhile by another create is tried again.
_ID_ATTEMPTS = 5
# What a create answers then: the second for two creates of one id at the same moment, on different nodes.
_ID_TAKEN = re.compile(r"already exists|\.conf' failed: File exists")
# How often a gateway is looked for among the guests (TASK_POLL_INTERVAL apart).
_GATEWAY_ATTEMPTS = 15
# A container's network devices: the one its default route goes through, and a gateway's private one.
PUBLIC_DEVICE = "eth0"
PRIVATE_DEVICE = "eth1"
_sleep = time.sleep
# <user>@<realm>!<token id>=<secret>; Proxmox's token ids start with a letter.
_TOKEN = re.compile(r"(?P<id>[^\s@!=]+@[^\s@!=]+![A-Za-z][A-Za-z0-9._-]*)=(?P<secret>[0-9A-Fa-f-]{36})")


def parse_token(key: str) -> tuple:
    """The token's id and secret, from the key as stored.

    Raises:
        DbaError: It is not a Proxmox API token.
    """
    text = str(key or "").strip().removeprefix(TOKEN_PREFIX)
    match = _TOKEN.fullmatch(text)
    if not match:
        raise DbaError("A Proxmox VE API key is the API token as Proxmox shows it when it is created: "
                       "<user>@<realm>!<token id>=<secret>, such as "
                       "dba@pve!automation=01234567-89ab-cdef-0123-456789abcdef.")
    return match["id"], match["secret"]


def _parent(path: str) -> str:
    """The path one level up: ``/nodes/pve1`` -> ``/nodes`` -> ``/``."""
    return path.rstrip("/").rpartition("/")[0] or "/"


def _privileges(permissions) -> dict:
    """The token's privileges, by path, as sorted lists.

    Proxmox lists every path a propagated grant reaches, each with the same
    privileges; a path is kept only where its privileges differ from the
    nearest path above it that is listed.
    """
    if not isinstance(permissions, dict):
        return {}
    by_path = {path: sorted(name for name, granted in privs.items() if granted)
               for path, privs in sorted(permissions.items()) if isinstance(privs, dict)}
    kept = {}
    for path, names in by_path.items():
        above = path
        while above != "/":
            above = _parent(above)
            if above in by_path:
                break
        if path == "/" or by_path.get(above) != names:
            kept[path] = names
    return kept


def _gb(value) -> int:
    """Bytes as whole GB (GiB), as Proxmox counts them."""
    return int(round((value or 0) / 2**30))


def size_of(cores, memory_gb):
    """The preset name of a guest's CPU and memory, or None if it is none."""
    name = f"{cores}c-{memory_gb}g"
    return name if name in SIZES else None


def parse_size(size: str) -> tuple:
    """The cores and memory (GB) of a preset."""
    if size not in SIZES:
        raise SettingError(f"Proxmox VE sizes are presets of cores and memory: {', '.join(SIZES)}.", "size")
    match = _SIZE.fullmatch(size)
    return int(match["cores"]), int(match["memory"])


def _labels_json(labels: dict) -> str:
    return json.dumps(labels or {}, sort_keys=True, separators=(",", ":"))


def notes(labels: dict) -> str:
    """A guest's notes, holding its labels."""
    return _NOTES + "dba-labels: " + _labels_json(labels)


def labels_of(description):
    """The labels in a guest's notes; None where they hold no labels line: the guest is not the plugin's."""
    match = _LABELS_LINE.search(str(description or ""))
    if not match:
        return None
    try:
        labels = json.loads(match[1])
    except ValueError:
        return None
    return {str(key): str(value) for key, value in labels.items()} if isinstance(labels, dict) else None


def ipv4_of(interfaces) -> list:
    """A container's IPv4 addresses, from its interfaces, loopback left out."""
    found = []
    for interface in interfaces or []:
        if not isinstance(interface, dict) or interface.get("name") == "lo":
            continue
        address = str(interface.get("inet") or "").partition("/")[0]
        if address:
            found.append(address)
    return found


def _status(status, lock=None) -> str:
    """A guest's status: Proxmox's, or what holds its lock (``create``, ``backup``, ...)."""
    if lock == "create":
        return "creating"
    return f"{lock}_locked" if lock else status


# The names and addresses given to guests the cluster's listing may not show
# yet - it lags several seconds behind a create - per endpoint and kind:
# {(url, "name" | "address" | "address on <VNet>"): {value: when}}. Checked and taken under
# _CLAIM_LOCK, so parallel creates never take the same one; a claim ends
# after TASK_TIMEOUT, or when its create fails or its guest is deleted.
_CLAIM_LOCK = threading.Lock()
_CLAIMS: dict = {}


# The kinds of claims on addresses: one on the hosts' network, and one on a private network.
_ADDRESS = "address"


def _address_on(vnet) -> str:
    return f"address on {vnet}"


def _claims(endpoint, kind: str) -> dict:
    return _CLAIMS.setdefault(((endpoint or {}).get("url"), kind), {})


def _claimed(endpoint, kind: str) -> set:
    claims = _claims(endpoint, kind)
    now = time.monotonic()
    for value in [value for value, when in claims.items() if now - when > TASK_TIMEOUT]:
        del claims[value]
    return set(claims)


def _claim(endpoint, kind: str, value: str) -> None:
    _claims(endpoint, kind)[value] = time.monotonic()


def _release(endpoint, kind: str, value) -> None:
    with _CLAIM_LOCK:
        _claims(endpoint, kind).pop(value, None)


def _devices(config: dict) -> list:
    """A guest's network devices (``net0`` ...), each its options as a dict (``bridge``, ``ip``, ``gw``, ...)."""
    return [dict(part.split("=", 1) for part in str(value).split(",") if "=" in part)
            for key, value in config.items() if re.fullmatch(r"net\d+", key)]


def _configured_addresses(config: dict, bridge: str = None) -> list:
    """The fixed IPv4 addresses of a guest's network devices, or of those on one bridge."""
    addresses = [device["ip"].partition("/")[0] for device in _devices(config)
                 if "/" in device.get("ip", "") and bridge in (None, device.get("bridge"))]
    return [address for address in addresses if re.fullmatch(r"[0-9.]+", address)]


def _named_gateways(pooled: list, vnet: str, deployment: str = None) -> set:
    """The gateways that guests' devices on a VNet name, there or not: every guest's, or a deployment's."""
    return {device["gw"] for _, config in pooled
            if deployment is None
            or (labels_of(config.get("description")) or {}).get("dba_deployment") == deployment
            for device in _devices(config) if device.get("bridge") == vnet and device.get("gw")}


def _unwrap(body):
    """The ``data`` of an answer: Proxmox wraps every answer in one."""
    return body.get("data") if isinstance(body, dict) else None


def _holding(storages: list, content: str) -> list:
    """The storages that hold a kind of content (``vztmpl``, ``rootdir``, ...)."""
    return [item for item in storages if content in str(item.get("content") or "").split(",")]


def _free(storage: dict) -> int:
    """The free bytes of a storage."""
    return (storage.get("maxdisk") or 0) - (storage.get("disk") or 0)


def _fits(node: dict, cores: int, memory_gb: int) -> bool:
    """Whether a node has the cores and memory of a size."""
    return (node.get("maxcpu") or 0) >= cores and _gb(node.get("maxmem")) >= memory_gb


def _node_of(obj: dict) -> str:
    """The node a guest object is on."""
    return (obj.get("properties") or {}).get("node") or obj.get("location")


def _gone(error, vmid) -> bool:
    """Whether an API error says the guest is gone: a token whose rights come from its pool may no
    longer see a deleted guest, and answers 403."""
    return (error.status in (404, 500) and "does not exist" in str(error)) or (
        error.status == 403 and f"(/vms/{vmid}," in str(error))


def guest(resource: dict, labels: dict, **properties) -> dict:
    """A guest, from Proxmox's listing (``/cluster/resources``) or status."""
    kind = resource.get("type") or properties.pop("kind", None) or KIND_LXC
    cores = resource.get("maxcpu") or resource.get("cpus")
    memory_gb = _gb(resource.get("maxmem"))
    return v.make_object(
        types.VMS,
        resource.get("vmid"),
        resource.get("name"),
        _status(resource.get("status"), resource.get("lock")),
        resource.get("node"),
        labels,
        None,
        kind,
        kind=kind,
        node=resource.get("node"),
        size=size_of(cores, memory_gb),
        cores=cores,
        memory_gb=memory_gb,
        disk_gb=_gb(resource.get("maxdisk")) or None,
        pool=resource.get("pool"),
        **properties,
    )


@vendors.register
class Proxmox(v.Vendor):
    """Proxmox VE: a cluster of the user's own machines."""

    name = "proxmox"
    display_name = "Proxmox VE"
    feature_sets = (types.CORE_COMPUTE,)
    native_projects = False
    needs_endpoint = True
    # The token's id is shown as its parts in the web interface: the user
    # (with its realm) and the token's name, next to the secret.
    api_key_fields = (
        {"name": "user", "caption": "the user the API token belongs to, without its realm, such as dba",
         "secret": False, "default": None},
        {"name": "realm", "caption": "the user's realm", "secret": False, "default": "pam"},
        {"name": "token", "caption": "the API token's name (Token ID), such as automation", "secret": False,
         "default": None},
        {"name": "secret", "caption": "the API token's secret", "secret": True, "default": None},
    )
    api_key_help = (
        "Create an API token in the Proxmox VE web interface (Datacenter > Permissions > API Tokens) and "
        "store it as <user>@<realm>!<token id>=<secret>. Store it with the API's URL "
        "(https://<node>:8006) and the cluster's CA certificate (/etc/pve/pve-root-ca.pem)."
    )

    endpoint_help = {
        "ca_certificate": "a copy of the cluster's /etc/pve/pve-root-ca.pem",
        "fingerprint": "the node's System > Certificates in the web interface",
    }

    settings_fields = {
        types.VMS: {
            "name": {"pattern": sf.HOSTNAME_PATTERN, "max_length": 63,
                     "description": "The guest's name: its hostname."},
            "size": {"description": "The cores and memory: <cores>c-<memory>g (see object_info 'sizes')."},
            "location": {"caption": "Node", "strict": False,
                         "description": "The node to run on (see object_info 'locations'); the online node "
                         "with the most free memory without one."},
            "image": {"strict": False,
                      "description": "The template: its name or the start of it, such as debian-13-standard "
                      "(the newest matching one on the node), or its volume id."},
            "ssh_keys": {"description": "The public keys to install for root. Required: the guest is reached "
                         "over SSH."},
            "labels": {"is_updatable": True},
            "kind": sf.field(
                "Kind",
                "What the guest is: lxc, an unprivileged system container (VMs follow).",
                group="image", choices=list(CREATABLE_KINDS), strict=True, default=KIND_LXC,
            ),
            "disk_gb": sf.field(
                "Disk", "The size of the guest's disk in GB.", sf.INTEGER, group="storage",
                minimum=2, maximum=65536, default=DEFAULT_DISK_GB,
            ),
            "storage": sf.field(
                "Storage",
                "The storage the disk is created on; the node's storage for containers with the most free "
                "space without one.",
                group="storage", choices_from={"info": "storages"}, strict=False,
            ),
            "bridge": sf.field(
                "Bridge",
                "The bridge the guest's network is on, such as vmbr0; the node's only bridge, or vmbr0, "
                "without one.",
                group="networking", choices_from={"info": "bridges"}, strict=False,
            ),
            "address": sf.field(
                "Address",
                "The guest's IPv4 address: dhcp, or a fixed address on the bridge's subnet. Without one, the "
                "next free address of the range stored with the API key, or DHCP when none is stored.",
                group="networking", strict=False,
            ),
            "private_network": sf.field(
                "Private network",
                "The virtual network (VNet) the guest is on. Without a gateway the guest is one itself, with a "
                "device on the bridge and one on this network; with a gateway it is on this network only.",
                group="networking", choices_from={"info": "private_networks"}, strict=False,
            ),
            "gateway": sf.field(
                "Gateway",
                "The gateway of a guest on the private network only: the name of a guest that is one, or its "
                "address there.",
                group="networking", strict=False,
            ),
            "pool": sf.field(
                "Pool",
                "The resource pool the guest goes in, as every guest of the plugin does; the token's only "
                "visible pool without one.",
                group="placement", choices_from={"info": "pools"}, strict=False,
            ),
        },
    }
    settings_order = {
        types.VMS: ("name", "kind", "size", "location", "image", "disk_gb", "storage", "bridge", "address",
                    "private_network", "gateway", "pool", "ssh_keys"),
    }
    create_settings = {
        types.VMS: {"required": ("name", "size", "image", "ssh_keys"),
                    "supported": ("size", "location", "image", "ssh_keys")},
    }

    # The settings of this vendor's own that are no Proxmox parameters, kept
    # out of what vendor_settings passes through into a create.
    _OWN_SETTINGS = ("kind", "disk_gb", "storage", "bridge", "address", "private_network", "gateway", "pool")

    # a container takes no cloud-init: its ssh_keys are root's
    login_user = "root"
    # a location is one of the cluster's nodes
    locations_are_hosts = True
    # what a VXLAN zone leaves of the hosts' 1500; Proxmox VE sets it on the
    # host's side of a container's device only, so the node sets its own
    private_network_mtu = 1450

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # the create tasks seen ending well
        self._tasks_done = set()

    @classmethod
    def join_api_key(cls, values: dict) -> str:
        """``<user>@<realm>!<token>=<secret>``, checked. A user given with
        its realm, or a token name given as the whole token id, is taken as
        it is."""
        user = str(values.get("user") or "").strip()
        realm = str(values.get("realm") or "").strip()
        token = str(values.get("token") or "").strip()
        secret = str(values.get("secret") or "").strip()
        if "!" in token:
            token_id = token
        else:
            token_id = f"{user if '@' in user else f'{user}@{realm}'}!{token}"
        key = f"{token_id}={secret}"
        parse_token(key)
        return key

    def create_client(self):
        """The API client at the stored endpoint, trusting what it says,
        sending the token in Proxmox's own header."""
        endpoint = endpoints.check_endpoint(self.endpoint)
        token_id, secret = parse_token(self.api_key)
        return rest_client.RestClient(
            self.display_name,
            endpoint["url"] + API_PATH,
            headers={"Authorization": f"{TOKEN_PREFIX}{token_id}={secret}"},
            verify=endpoints.ssl_context(endpoint),
        )

    def _data(self, path: str, params=None):
        return _unwrap(self.client.get(path, params))

    def check_api_key(self) -> dict:
        """Reads the version and the token's privileges: a token the cluster
        rejects, or a server whose certificate is not the trusted one, fails.

        Returns:
            dict: ``token`` (its id), ``version`` and ``privileges`` (by path).
        """
        token_id, _ = parse_token(self.api_key)
        try:
            version = self._data("/version") or {}
            privileges = _privileges(self._data("/access/permissions"))
        except rest_client.VendorApiError as e:
            if e.status == 401:
                raise DbaError(f"Proxmox VE at {self.endpoint['url']} rejected the API token {token_id}: "
                               "check its id and secret, and that it has not expired.") from e
            raise
        return {"token": token_id, "version": version.get("version"), "privileges": privileges}

    # --- Proxmox's API ------------------------------------------------------------

    def _post(self, path: str, body=None):
        return _unwrap(self.client.post(path, json=body or {}))

    def _delete(self, path: str, params=None):
        return _unwrap(self.client.delete(path, params=params))

    def _wait_task(self, node: str, upid: str, what: str, timeout: float = TASK_TIMEOUT) -> dict:
        """Waits until a Proxmox task ended, and returns its status.

        Raises:
            DbaError: It failed, or did not end in ``timeout`` seconds.
        """
        deadline = time.monotonic() + timeout
        while True:
            status = self._task(node, upid)
            if status.get("status") == "stopped":
                if status.get("exitstatus") != "OK":
                    raise DbaError(f"Proxmox VE could not {what}: {status.get('exitstatus') or 'the task failed'}.")
                return status
            if time.monotonic() > deadline:
                raise DbaError(f"Proxmox VE did not {what} within {int(timeout)} seconds (task {upid}).")
            _sleep(TASK_POLL_INTERVAL)

    def _task(self, node: str, upid: str) -> dict:
        return self._data(f"/nodes/{node}/tasks/{upid}/status") or {}

    @staticmethod
    def _guest_path(node: str, kind: str, vmid) -> str:
        return f"/nodes/{node}/{kind or KIND_LXC}/{vmid}"

    def _path_of(self, obj: dict) -> str:
        """The API path of a guest object."""
        return self._guest_path(_node_of(obj), (obj.get("properties") or {}).get("kind"), obj["id"])

    @staticmethod
    def _resource_of(obj: dict) -> dict:
        """A guest object as the cluster's listing names it."""
        return {"node": _node_of(obj), "type": (obj.get("properties") or {}).get("kind") or KIND_LXC,
                "vmid": obj["id"]}

    # --- What the settings to create a guest with must be, before any request -----

    @staticmethod
    def _check_vms(settings) -> None:
        # ssh_keys are required and the kind is one of its strict choices: the fields check both
        parse_size(settings["size"])
        own = settings["vendor_settings"]
        if own.get("gateway") and not own.get("private_network"):
            raise SettingError("A gateway is one on a private network: name the private_network too.", "gateway")
        if own.get("gateway") and own.get("bridge"):
            raise SettingError("A guest with a gateway is on the private network only: leave the bridge out.",
                               "bridge")

    @staticmethod
    def _free_to_create_vms(settings) -> bool:
        return True  # the cluster is the user's: nothing is billed

    @staticmethod
    def _free_vms(obj) -> bool:
        return True

    # --- vms ---------------------------------------------------------------------

    def _pooled(self, resources=None) -> list:
        """The guests in a pool, each with its configuration: ``[(resource, config)]``.

        Args:
            resources (list): The cluster's resources, as read already; read
                (its guests only) without them.
        """
        if resources is None:
            resources = self._data("/cluster/resources", {"type": "vm"}) or []
        pooled = [resource for resource in resources
                  if resource.get("type") in (KIND_LXC, KIND_QEMU) and not resource.get("template")
                  and resource.get("pool")]
        configs = v.parallel(*[(lambda r=resource: self._config(r)) for resource in pooled])
        # a guest deleted since the listing is left out
        return [(resource, config) for resource, config in zip(pooled, configs) if config is not None]

    def _config(self, resource: dict):
        """A guest's configuration, or None once it is gone."""
        try:
            return self._data(self._guest_path(resource["node"], resource["type"], resource["vmid"])
                              + "/config") or {}
        except rest_client.VendorApiError as e:
            if _gone(e, resource["vmid"]):
                return None
            raise

    def _list_vms(self) -> list:
        # the plugin's guests are in a pool: only those guests' notes are read
        found = [(resource, labels) for resource, labels in
                 ((resource, labels_of(config.get("description"))) for resource, config in self._pooled())
                 if labels is not None]
        # the cluster's listing lags a few seconds behind (a guest just created has no name in it yet,
        # and its status is old): each guest's own status is read
        live = v.parallel(*[(lambda r=resource: self._live(r)) for resource, _ in found])
        return [guest({**resource, "name": current.get("name") or resource.get("name"),
                       "status": current.get("status"), "lock": current.get("lock")}, labels)
                for (resource, labels), current in zip(found, live) if current is not None]

    def _live(self, resource: dict):
        """A guest's current status, or None once it is gone."""
        try:
            return self._data(self._guest_path(resource["node"], resource["type"], resource["vmid"])
                              + "/status/current") or {}
        except rest_client.VendorApiError as e:
            if _gone(e, resource["vmid"]):
                return None
            raise

    def _resources_and_pools(self) -> tuple:
        """The cluster's resources and the pools the token sees, read together."""
        return v.parallel(lambda: self._data("/cluster/resources") or [], lambda: self._data("/pools") or [])

    def _templates(self, node: str, storages: list) -> list:
        """The container templates on a node's storages."""
        found = []
        for storage in storages:
            for item in self._data(f"/nodes/{node}/storage/{storage}/content", {"content": "vztmpl"}) or []:
                volid = item.get("volid") or ""
                found.append({"name": volid.rpartition("/")[2], "volid": volid, "node": node,
                              "storage": storage, "size_gb": round((item.get("size") or 0) / 2**30, 2)})
        return found

    no_image_downloads = ("the API token may not have a host download it, which takes `Datastore.AllocateTemplate` on "
                          "the template storage and `Sys.AccessNetwork` on the host")

    def image_downloads(self) -> dict:
        """The online nodes the token may have download a container template, each with the storage to
        put it on: the one with the most free space."""
        resources = self._data("/cluster/resources") or []
        nodes = {item["node"] for item in resources if item.get("type") == "node" and item.get("status") == "online"}
        storages = sorted((item for item in _holding(resources, "vztmpl") if item.get("type") == "storage"
                           and item.get("status") == "available" and item.get("node") in nodes),
                          key=_free)
        paths = sorted({f"/nodes/{node}" for node in nodes} | {f"/storage/{item['storage']}" for item in storages})
        # asked for by path, the answer holds what is granted there, inherited or not
        granted = dict(zip(paths, v.parallel(*[
            (lambda p=path: (self._data("/access/permissions", {"path": p}) or {}).get(p) or {}) for path in paths])))
        return {item["node"]: item["storage"] for item in storages
                if "Datastore.AllocateTemplate" in granted[f"/storage/{item['storage']}"]
                and "Sys.AccessNetwork" in granted[f"/nodes/{item['node']}"]}

    def download_image(self, settings: dict) -> None:
        node, storage, name = settings["location"], settings["storage"], settings["name"]
        if any(template["name"] == name for template in self._templates(node, [storage])):
            return
        upid = self._post(f"/nodes/{node}/storage/{storage}/download-url", {
            "content": "vztmpl", "filename": name, "url": settings["url"],
            "checksum": settings["sha256"], "checksum-algorithm": "sha256"})
        self._wait_task(node, upid, f"download {name} to {storage} on {node}", DOWNLOAD_TIMEOUT)

    def _subnet(self, node: str, bridge: str) -> tuple:
        """The bridge's subnet and gateway on a node, as Proxmox has them configured."""
        config = self._data(f"/nodes/{node}/network/{bridge}") or {}
        try:
            subnet = ipaddress.IPv4Interface(config.get("cidr") or "").network
        except ValueError:
            raise SettingError(f"The bridge '{bridge}' on '{node}' has no IPv4 subnet configured: "
                               "a fixed address needs one. Use dhcp.", "address") from None
        return subnet, config.get("gateway")

    def _address(self, wanted, node: str, bridge: str, pooled: list) -> str:
        """The ``ip=`` part of a guest's network: ``dhcp``, the given address, or the next free one of the
        endpoint's range, with the bridge's prefix and gateway. ``pooled`` (:meth:`_pooled`) holds the
        addresses taken. The address is chosen and claimed under :data:`_CLAIM_LOCK`, so parallel
        creates take different ones; no request is made under it."""
        wanted = str(wanted or "").strip().lower()
        pool = endpoints.addresses(self.endpoint)
        if wanted == "dhcp" or (not wanted and not pool):
            return "ip=dhcp"
        if wanted:
            wanted = self._ipv4(wanted, "address", ", or dhcp.")
        subnet, gateway = self._subnet(node, bridge)
        address = self._take_address(wanted, pool, subnet, pooled, bridge=None, full=(
            f"All {len(pool)} addresses of the range stored with the API key are taken. Delete a guest, store a "
            "larger range, or use dhcp."))
        return f"ip={address}/{subnet.prefixlen}" + (f",gw={gateway}" if gateway else "")

    @staticmethod
    def _ipv4(text: str, key: str, hint: str = ".") -> str:
        try:
            return str(ipaddress.IPv4Address(text))
        except ValueError:
            raise SettingError(f"'{text}' is no IPv4 address: give one{hint}", key) from None

    def _take_address(self, wanted, offered, subnet, pooled: list, *, bridge, full: str, reserved=()) -> str:
        """The address wanted, or the first free one of those offered, claimed: chosen and claimed under
        :data:`_CLAIM_LOCK`, with no request made under it. ``bridge`` limits the addresses that count as
        taken to one network's (None: every one); those ``reserved`` are given only where wanted."""
        configured = {address for _, config in pooled for address in _configured_addresses(config, bridge)}
        kind = _address_on(bridge) if bridge else _ADDRESS
        with _CLAIM_LOCK:
            used = configured | _claimed(self.endpoint, kind)
            if wanted and wanted in used:
                raise SettingError(f"A guest in a pool has the address {wanted} already.", "address")
            address = wanted or next((item for item in offered if item not in used and item not in reserved), None)
            if not address:
                raise SettingError(full, "address")
            if ipaddress.IPv4Address(address) not in subnet:
                raise SettingError(f"The address {address} is not on the "
                                   + ("private network's" if bridge else "bridge's") + f" subnet {subnet}.",
                                   "address")
            _claim(self.endpoint, kind, address)
        return address

    def _release_addresses(self, config: dict) -> None:
        """Frees the addresses claimed for a guest's network devices."""
        for device in _devices(config):
            address = device.get("ip", "").partition("/")[0]
            _release(self.endpoint, _ADDRESS, address)
            _release(self.endpoint, _address_on(device.get("bridge")), address)

    # --- The private network -------------------------------------------------------

    def _vnet_subnet(self, vnet: str) -> tuple:
        """The IPv4 subnet of a VNet, and the gateway Proxmox has configured for it (None without one).

        Raises:
            SettingError: The token does not see the VNet, or it has no IPv4 subnet.
        """
        try:
            subnets = self._data(f"/cluster/sdn/vnets/{vnet}/subnets") or []
        except rest_client.VendorApiError as e:
            if e.status not in (400, 403, 404, 500):
                raise
            raise SettingError(f"This token sees no private network '{vnet}': an administrator creates it and "
                               "lets the token use it (dba.vendor.proxmox.createPrivateNetwork).",
                               "private_network") from e
        for item in subnets:
            try:
                return ipaddress.IPv4Network(item.get("cidr") or ""), item.get("gateway")
            except ValueError:
                continue
        raise SettingError(f"The private network '{vnet}' has no IPv4 subnet.", "private_network")

    def _gateway_address(self, gateway: str, vnet: str, pooled: list) -> str:
        """The address on a VNet of the gateway a guest names: by the gateway's name, or as given. A gateway
        created a moment ago may not be listed yet, so it is looked for again for a while."""
        if re.fullmatch(r"[0-9.]+", gateway):
            return self._ipv4(gateway, "gateway")
        for attempt in range(_GATEWAY_ATTEMPTS):
            if attempt:
                _sleep(TASK_POLL_INTERVAL)
                # a guest created a moment ago has no name in the listing yet
                pooled = self._pooled([resource for resource in self._data("/cluster/resources", {"type": "vm"}) or []
                                       if resource.get("name") in (gateway, None)])
            for resource, config in pooled:
                if (config.get("hostname") or resource.get("name")) == gateway:
                    addresses = _configured_addresses(config, vnet)
                    if addresses:
                        return addresses[0]
        raise SettingError(f"No guest '{gateway}' with an address on the private network '{vnet}' was found.",
                           "gateway")

    @staticmethod
    def _expected_gateway(vnet: str, labels, pooled: list):
        """The gateway the deployment's guests on a VNet name already, where no guest has that address: a
        gateway made again takes it, so that they find it where it was."""
        deployment = (labels or {}).get("dba_deployment")
        if not deployment:
            return None
        named = _named_gateways(pooled, vnet, deployment)
        taken = {address for _, config in pooled for address in _configured_addresses(config, vnet)}
        return min(named - taken, default=None)

    def _add_networks(self, devices: dict, settings: dict, place: dict, pooled: list) -> None:
        """Adds a guest's network devices to ``devices``, as the create's ``net0`` and ``net1``, each once its
        address is claimed: the caller releases them where the create fails."""
        own = settings["vendor_settings"]
        vnet, gateway = own.get("private_network"), own.get("gateway")
        if not gateway:
            devices["net0"] = f"name={PUBLIC_DEVICE},bridge={place['bridge']}," + self._address(
                own.get("address"), place["node"], place["bridge"], pooled)
        if vnet:
            subnet, configured = self._vnet_subnet(vnet)
            # not for another guest: the network's own gateway, and those guests name, also while one is gone
            reserved = _named_gateways(pooled, vnet) | {configured}
            route = ""
            if gateway:
                address = self._gateway_address(gateway, vnet, pooled)
                reserved.add(address)
                route = f",gw={address}"
                wanted = own.get("address") and self._ipv4(str(own["address"]).strip(), "address")
            else:
                wanted = self._expected_gateway(vnet, settings.get("labels"), pooled)
            address = self._take_address(wanted, map(str, subnet.hosts()), subnet, pooled, bridge=vnet,
                                         reserved=reserved,
                                         full=f"All addresses of the private network '{vnet}' ({subnet}) are taken.")
            key, name = ("net0", PUBLIC_DEVICE) if gateway else ("net1", PRIVATE_DEVICE)
            devices[key] = (f"name={name},bridge={vnet},ip={address}/{subnet.prefixlen}{route},"
                            f"mtu={self.private_network_mtu}")

    def _bridges(self, node: str) -> list:
        """A node's bridges; the cluster's virtual networks, listed with them, are left out."""
        return [item.get("iface") for item in self._data(f"/nodes/{node}/network", {"type": "any_bridge"}) or []
                if item.get("iface") and item.get("type") != "vnet"]

    def _private_networks(self) -> list:
        """The VNets the token sees; none where it may not list them."""
        try:
            return self._data("/cluster/sdn/vnets") or []
        except rest_client.VendorApiError as e:
            if e.status in (403, 404, 501):
                return []
            raise

    def _info_vms(self) -> dict:
        (resources, pools), vnets = v.parallel(self._resources_and_pools, self._private_networks)
        nodes = [item for item in resources if item.get("type") == "node" and item.get("status") == "online"]
        storages = [item for item in resources if item.get("type") == "storage"
                    and item.get("status") == "available"]

        def template_storages(node):
            return [item["storage"] for item in _holding(storages, "vztmpl") if item.get("node") == node]

        names = [node["node"] for node in nodes]
        per_node = v.parallel(*[
            (lambda n=name: (self._templates(n, template_storages(n)), self._bridges(n))) for name in names
        ])
        templates = {}
        for name, (found, _) in zip(names, per_node):
            for template in found:
                entry = templates.setdefault(template["name"], {"name": template["name"], "kind": KIND_LXC,
                                                                "size_gb": template["size_gb"], "locations": [],
                                                                "volids": {}})
                entry["locations"].append(name)
                entry["volids"][name] = template["volid"]
        sizes = []
        for size in SIZES:
            cores, memory = parse_size(size)
            sizes.append({"name": size, "cores": cores, "memory_gb": memory,
                          "locations": [node["node"] for node in nodes if _fits(node, cores, memory)]})
        return {
            "sizes": sizes,
            "locations": [{"name": node["node"], "cores": node.get("maxcpu"), "memory_gb": _gb(node.get("maxmem")),
                           "free_memory_gb": _gb((node.get("maxmem") or 0) - (node.get("mem") or 0))}
                          for node in nodes],
            "images": sorted(templates.values(), key=lambda t: t["name"]),
            "storages": [{"name": item["storage"], "node": item.get("node"),
                          "free_gb": _gb(_free(item)),
                          "content": item.get("content")} for item in storages],
            "bridges": [{"name": bridge, "node": name} for name, (_, bridges) in zip(names, per_node)
                        for bridge in bridges],
            "private_networks": [{"name": vnet["vnet"], "zone": vnet.get("zone")} for vnet in vnets
                                 if vnet.get("vnet")],
            "pools": [{"name": pool.get("poolid")} for pool in pools if pool.get("poolid")],
            "kinds": list(CREATABLE_KINDS),
        }

    def _placement(self, settings: dict, resources: list, pools: list) -> dict:
        """Where a container goes: its node, template, storage, bridge and pool, each as given or found
        among the cluster's resources and the pools (:meth:`_resources_and_pools`)."""
        own = settings["vendor_settings"]
        cores, memory = parse_size(settings["size"])
        nodes = {item["node"]: item for item in resources if item.get("type") == "node"}
        node = settings.get("location")
        if node:
            if node not in nodes:
                raise SettingError(f"Proxmox VE has no node '{node}' this token can see: "
                                   f"{', '.join(sorted(nodes)) or 'none'}.", "location")
        else:
            fitting = [item for item in nodes.values() if item.get("status") == "online" and _fits(item, cores, memory)]
            if not fitting:
                raise SettingError(f"No online node this token can see has {cores} cores and {memory} GB.",
                                   ("size", "location"))
            node = max(fitting, key=lambda item: (item.get("maxmem") or 0) - (item.get("mem") or 0))["node"]
        storages = [item for item in resources if item.get("type") == "storage" and item.get("node") == node
                    and item.get("status") == "available"]
        template = self._template(node, settings["image"], [item["storage"] for item in _holding(storages, "vztmpl")])
        storage = own.get("storage")
        if not storage:
            disks = sorted(_holding(storages, "rootdir"),
                           key=_free)
            if not disks:
                raise SettingError(f"The node '{node}' has no storage for containers this token can use.", "storage")
            storage = disks[-1]["storage"]
        bridge = own.get("private_network") if own.get("gateway") else own.get("bridge")
        if not bridge:
            bridges = self._bridges(node)
            bridge = bridges[0] if len(bridges) == 1 else ("vmbr0" if "vmbr0" in bridges else None)
            if not bridge:
                raise SettingError(f"Name the bridge: the node '{node}' has {', '.join(bridges) or 'none'}.", "bridge")
        pool = own.get("pool")
        if not pool:
            visible = [item.get("poolid") for item in pools if item.get("poolid")]
            if len(visible) != 1:
                raise SettingError(f"Name the pool: this token sees {', '.join(visible)}." if visible else
                                   "This token sees no resource pool: the plugin's guests go in one, which an "
                                   "administrator creates (see the vendor's README).", "pool")
            pool = visible[0]
        return {"node": node, "template": template, "storage": storage, "bridge": bridge, "pool": pool,
                "cores": cores, "memory_gb": memory}

    def _template(self, node: str, image: str, storages: list) -> str:
        """The volume id of the template an image names on a node: the volume id itself, or the newest
        template whose name starts with it."""
        templates = self._templates(node, storages)
        for template in templates:
            if image in (template["volid"], template["name"]):
                return template["volid"]
        matching = sorted((t for t in templates if t["name"].startswith(image)
                           and t["name"][len(image):len(image) + 1] in ("-", "_", ".")),
                          key=lambda t: [int(part) if part.isdigit() else part
                                         for part in re.split(r"(\d+)", t["name"])])
        if not matching:
            raise SettingError(f"The node '{node}' has no container template '{image}': "
                               f"{', '.join(t['name'] for t in templates) or 'it has none'}. An administrator "
                               "downloads one with pveam.", "image")
        return matching[-1]["volid"]

    def _create_vms(self, settings) -> dict:
        settings = self.check_create_settings(types.VMS, settings)
        name = settings["name"]
        # one listing for the name check, the placement and the addresses taken
        resources, pools = self._resources_and_pools()
        pooled = self._pooled(resources)
        listed = any((config.get("hostname") or resource.get("name")) == name
                     and labels_of(config.get("description")) is not None for resource, config in pooled)
        with _CLAIM_LOCK:
            # a guest created a moment ago is not listed yet: its name is claimed
            if listed or name in _claimed(self.endpoint, "name"):
                raise SettingError(f"There is a Proxmox VE guest named '{name}' already.", "name")
            _claim(self.endpoint, "name", name)
        try:
            return self._create_guest(settings, resources, pools, pooled)
        except Exception:
            _release(self.endpoint, "name", name)
            raise

    def _create_guest(self, settings, resources: list, pools: list, pooled: list) -> dict:
        """Creates a container whose name is checked and claimed."""
        name = settings["name"]
        place = self._placement(settings, resources, pools)
        own = settings["vendor_settings"]
        passed = {key: value for key, value in own.items() if key not in self._OWN_SETTINGS}
        disk_gb = own.get("disk_gb") or DEFAULT_DISK_GB
        # which of its networks a guest's address is on is read from its labels
        labels = {**(settings.get("labels") or {}),
                  **{label: own[key] for label, key in ((v.PRIVATE_NETWORK_LABEL, "private_network"),
                                                        (v.GATEWAY_LABEL, "gateway")) if own.get(key)}}
        body = {
            "hostname": name,
            "ostemplate": place["template"],
            "unprivileged": 1,
            # Debian 13's systemd needs it: without, its /tmp, /run/lock and mqueue mounts fail
            "features": "nesting=1",
            "cores": place["cores"],
            "memory": place["memory_gb"] * 1024,
            "swap": 0,
            "rootfs": f"{place['storage']}:{disk_gb}",
            "ssh-public-keys": "\n".join(str(key).strip() for key in v.as_list(settings["ssh_keys"])),
            "start": 1,
            "onboot": 1,
            "description": notes(labels),
            "pool": place["pool"],
            **passed,
        }
        devices = {}
        try:
            self._add_networks(devices, settings, place, pooled)
            body.update(devices)
            upid = self._post_guest(place["node"], body)
        except Exception:
            self._release_addresses(devices)
            raise
        return guest({"type": KIND_LXC, "vmid": body["vmid"], "name": name, "node": place["node"],
                      "status": "creating", "maxcpu": place["cores"], "maxmem": place["memory_gb"] * 2**30,
                      "maxdisk": disk_gb * 2**30, "pool": place["pool"]},
                     labels, task=upid, template=place["template"], storage=place["storage"],
                     bridge=place["bridge"])

    def _post_guest(self, node: str, body: dict) -> str:
        """Asks for a container under the next free id, put in ``body``; returns its creation task."""
        for attempt in range(_ID_ATTEMPTS):
            body["vmid"] = int(self._data("/cluster/nextid"))
            try:
                return self._post(f"/nodes/{node}/lxc", body)
            except rest_client.VendorApiError as e:
                # another create took the id meanwhile
                if not _ID_TAKEN.search(str(e)) or attempt == _ID_ATTEMPTS - 1:
                    raise

    def _status_vms(self, obj: dict) -> dict:
        properties = obj.get("properties") or {}
        path = self._path_of(obj)
        upid = properties.get("task")
        known = {key: properties[key] for key in ("task", "template", "storage", "bridge") if key in properties}
        # a poll passes the create's answer each time: a task seen ending well is not asked again
        if upid and upid not in self._tasks_done:
            task = self._task(properties["node"], upid)
            if task.get("status") != "stopped":
                return {**obj, "status": "creating", "state": v.state_of("creating")}
            if task.get("exitstatus") != "OK":
                failed = f"create_failed: {task.get('exitstatus') or 'unknown'}"
                return {**obj, "status": failed, "state": v.state_of(failed)}
            self._tasks_done.add(upid)
        resource = self._resource_of(obj)
        current = self._live(resource)
        if current is None:
            raise v.ObjectNotFound(f"There is no Proxmox VE guest {obj['id']}.")
        resource = {**current, **resource}
        if current.get("status") != "running" or resource["type"] != KIND_LXC:
            return guest(resource, obj.get("labels"), **known)
        addresses = ipv4_of(self._data(f"{path}/interfaces"))
        labels = obj.get("labels") or {}
        public, private = (addresses or [None])[0], addresses
        if labels.get(v.GATEWAY_LABEL):
            public = None   # on the private network only
        elif labels.get(v.PRIVATE_NETWORK_LABEL):
            private = addresses[1:]   # a gateway: its first device is on the bridge
        found = guest(resource, labels, ipv4=public, private_ips=private or None, **known)
        if not private:
            # running, but no address yet: DHCP is not done
            found.update(status="starting", state=v.state_of("starting"))
        return found

    @staticmethod
    def _addresses_vms(obj: dict) -> dict:
        # a guest on the LAN has one address, reachable from the user's machine and from the other guests; one
        # on a private network has its address there, and a gateway both (_status_vms)
        properties = obj.get("properties") or {}
        return {"public": properties.get("ipv4"), "private": next(iter(properties.get("private_ips") or []), None)}

    def _update_vms(self, obj: dict, settings) -> dict:
        """Changes a guest's labels: the line of its notes that holds them, what else they say kept."""
        config = self._config(self._resource_of(obj))
        if config is None:
            raise v.ObjectNotFound(f"There is no Proxmox VE guest {obj['id']}.")
        text = str(config.get("description") or "")
        # the networks it is on do not change with its labels, and are read from them
        networks = {key: value for key, value in (labels_of(text) or {}).items()
                    if key in (v.PRIVATE_NETWORK_LABEL, v.GATEWAY_LABEL)}
        labels = {**(settings.get("labels") or {}), **networks}
        found = _LABELS_LINE.search(text)
        text = text[:found.start(1)] + _labels_json(labels) + text[found.end(1):] if found else notes(labels)
        self.client.put(self._path_of(obj) + "/config", json={"description": text})
        return {**obj, "labels": labels}

    def _delete_vms(self, obj: dict) -> dict:
        node = _node_of(obj)
        path = self._path_of(obj)
        gone = f"There is no Proxmox VE guest {obj['id']}."
        resource = self._resource_of(obj)
        current = self._live(resource)
        config = self._config(resource) if current is not None else None
        if config is None:
            raise v.ObjectNotFound(gone)
        if current.get("status") == "running":
            self._wait_task(node, self._post(f"{path}/status/stop"), f"stop the guest {obj['id']}")
        try:
            upid = self._delete(path, {"purge": 1, "destroy-unreferenced-disks": 1})
        except rest_client.VendorApiError as e:
            if _gone(e, obj["id"]):
                raise v.ObjectNotFound(gone) from e
            raise
        if upid:
            self._wait_task(node, upid, f"delete the guest {obj['id']}")
        # its name and addresses are free again: a node replaced is created anew under it, a gateway at the
        # address its guests know
        _release(self.endpoint, "name", obj.get("name"))
        self._release_addresses(config)
        return {"task": upid, "status": "deleted"}
