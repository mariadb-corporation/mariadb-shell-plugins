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

"""The provisioner: a topology's target as vendor objects, and its nodes
(dba_plugin/docs/topology-manager-contract.md, section 9.2).

:class:`NodeProvider` is one class over the vendor contract
(:mod:`.vendor`), not one per vendor: it creates, lists, changes and deletes
only through :class:`Vendor` methods, and reads what a vendor can do from
the object types and settings it offers - never from its name. A deployment
on a cloud vendor is:

* a private network over the target's ``network`` range, where the vendor
  has private networks;
* a firewall letting SSH and HTTPS in from the target's ``ssh_sources`` and
  everything from the private range - a firewall object applied to every
  VM, or each VM's own rules where the vendor has no firewall objects,
  read from the VM's status and changed in place like a firewall's;
* a placement group spreading the nodes of the database set and of the
  monitoring across hosts - several, where a vendor's group holds fewer
  VMs than there are nodes - or, where each location is a host, those nodes
  given different locations;
* the design's SSH keys, stored at a vendor that keeps keys (a key the
  project holds already is used, never stored twice);
* per node a VM, and a data volume where the group has one.

Every object carries the labels of section 9.2, so that it is found again by
the deployment's id alone: a plan compares those found with those the file
asks for, ``apply`` creates what is missing and skips what exists, and
``destroy`` deletes what carries the label. A VM's data volume outlives the
VM: deleting a node, or a deployment without ``delete_data``, keeps it, and
the next node of that name takes it again.

The plan covers vendor objects only; the engine adds the member and
component changes of the contract's section 6.2.
"""

# cSpell:ignore mysqlsh MariaDB cloudinit NOPASSWD

import collections
import functools
import ipaddress
import itertools
import json
import math
import re
from dataclasses import dataclass, field, replace
from typing import Callable, Optional, TypedDict

from dba_plugin.dba_core.lib import (debian, gateway as gateway_lib, object_types as types, operations, os_updates, package_server,
                                     vendor as vendor_lib)
from dba_plugin.dba_core.lib.access import host_keys
from dba_plugin.dba_core.lib.access.base import NodeAccess, NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.access.ssh import (AuthenticationFailed, HostKeyChanged, SshAccess, find_key_file,
                                                jump_name)
from dba_plugin.dba_core.lib.general import DbaError, NotOffered, as_dict, key_material, quoted
from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.lib.topology import validation

# --- Labels (contract section 9.2) --------------------------------------------------

LABEL_PROJECT = vendor_lib.PROJECT_LABEL
LABEL_DEPLOYMENT = "dba_deployment"
LABEL_TOPOLOGY = "dba_topology"
LABEL_TARGET = "dba_target"
LABEL_SET = "dba_set"
LABEL_GROUP = "dba_group"
LABEL_NODE = "dba_node"
LABEL_COMPONENTS = "dba_components"
LABEL_DESIGN = "dba_design"
# The labels the provisioner owns: those it sets, and replaces on a relabel.
LABELS = (LABEL_DEPLOYMENT, LABEL_TOPOLOGY, LABEL_TARGET, LABEL_SET, LABEL_GROUP, LABEL_NODE,
          LABEL_COMPONENTS, LABEL_DESIGN)

# --- What a vendor can do for a deployment --------------------------------------------

CAP_FIREWALLS = "firewalls"            # traffic to the nodes is filtered
CAP_HOST_SPREADING = "host_spreading"  # nodes run on different hosts
CAP_VOLUMES = "volumes"                # data volumes that outlive a VM
CAP_SSH_KEY_STORE = "ssh_key_store"    # SSH keys are stored, and named on a VM
CAP_NODE_ACCESS = "node_access"        # access() reaches the nodes, so the engine runs on them
CAP_OS = "os"                          # the nodes have an operating system of their own, which updates itself
CAP_CLIENT = "client"                  # client(tool) runs a client (sysbench, the shell) apart from the servers

# The tools a client runs (ToolClient).
TOOL_SYSBENCH = "sysbench"
TOOL_SHELL = "shell"

# --- Changes -------------------------------------------------------------------------

OP_CREATE = "create"
OP_DELETE = "delete"
OP_REPLACE = "replace"    # delete and create, for what cannot change in place
OP_RESIZE = "resize"      # a volume grows
OP_UPDATE = "update"      # a firewall's rules change, or a VM's own
OP_RELABEL = "relabel"    # the labels change: the design revision, the components of a node
_CHANGES_IN_PLACE = (OP_RESIZE, OP_UPDATE, OP_RELABEL)

# The types a deployment is made of, in the order they are created: each
# names those before it. They are deleted in the reverse order. A
# container deployment's nodes are containers (:mod:`.container.provider`).
ORDER = (types.NETWORKING, types.FIREWALLS, types.PLACEMENT_GROUPS, types.SSH_KEYS, types.VOLUMES, types.VMS,
         types.CONTAINERS)
# The types that cost money while they exist.
BILLED = frozenset({types.VMS, types.VOLUMES})
# An image nodes are made from, got before the rest: no object of the deployment, and kept when that is deleted.
IMAGE = "image"
# What a plan and its messages call one object of a type.
WHAT = {types.NETWORKING: "network", types.FIREWALLS: "firewall", types.PLACEMENT_GROUPS: "placement_group",
        types.SSH_KEYS: "ssh_key", types.VOLUMES: "volume", types.VMS: "vm", types.CONTAINERS: "container"}

# The user every node gets, with the design's SSH keys and sudo: the account
# node access logs in with, whatever the vendor's own login user is.
ADMIN_USER = "dba"
# The ports the target's ssh_sources may reach: SSH, and HTTPS on what serves it.
PUBLIC_PORTS = (("22", "SSH"), ("443", "HTTPS"))
ALL_PORTS = "1-65535"

DATA_VOLUME_SUFFIX = "-data"

# The step of apply() that creates the VMs behind a gateway, after every other create.
_BEHIND_GATEWAY = (1, 0)

_INDEX = re.compile(r"-(\d+)$")


class Node(TypedDict):
    """A node of a deployment, as the engine and the status see it."""

    name: str
    id: str
    group: Optional[str]
    index: Optional[int]
    set: Optional[str]
    components: list
    private_address: Optional[str]
    public_address: Optional[str]
    state: str
    labels: dict


@dataclass(frozen=True)
class Change:
    """One change of a vendor object.

    ``settings`` are what the vendor is given: the create settings of a
    create or a replace, the settings that change otherwise. ``object_id``
    names the object a delete, replace, resize, update or relabel works on.
    """

    op: str
    object_type: str
    name: str
    settings: dict
    reason: str
    group: Optional[str] = None
    node: Optional[str] = None
    object_id: Optional[str] = None

    @property
    def keeps_volumes(self) -> bool:
        """Whether a node this change makes again keeps the files on its
        volumes (its TLS files among them): not a VM made again."""
        return False

    @property
    def billed(self) -> bool:
        """Whether the change creates, deletes or grows an object that costs money:
        new rules or labels cost nothing."""
        return self.object_type in BILLED and self.op not in (OP_UPDATE, OP_RELABEL)

    def as_dict(self) -> dict:
        """The change as a plan reports it, without the settings."""
        answer = {"op": self.op, "what": WHAT.get(self.object_type, self.object_type), "name": self.name,
                  "billed": self.billed, "reason": self.reason}
        answer.update((key, value) for key, value in (("group", self.group), ("node", self.node)) if value)
        if self.object_type == types.VMS and self.op in (OP_CREATE, OP_REPLACE):
            answer["price_hint"] = self.settings.get("size")
        return answer


@dataclass(frozen=True)
class Plan:
    """What the provisioner would do: ``changes``, and ``not_applied``, the
    differences it leaves alone on purpose, each ``{what, name, message}``;
    ``blocked``, what the provisioner found stopping a deploy, each
    ``{what, message}`` - a container engine that cannot host the nodes."""

    changes: list
    not_applied: list = field(default_factory=list)
    blocked: list = field(default_factory=list)

    @property
    def billed(self) -> bool:
        """Whether a change creates or deletes an object that costs money."""
        return any(change.billed for change in self.changes)


@dataclass(frozen=True)
class _Offer:
    """What a vendor offers a deployment, read once per call."""

    capabilities: frozenset
    vm_fields: dict
    firewall_objects: bool
    networks: bool               # VMs go on a private network of the deployment
    spread_by_location: bool     # hosts are spread by location, without placement groups


@dataclass(frozen=True)
class Login:
    """How node access logs in to a deployment's VMs, and the host keys
    kept for them (contract sections 9.1 and 10.2).

    Args:
        public_keys (tuple): The design's public keys: the private key of
            one of them in ``~/.ssh`` logs in, else the SSH agent's keys.
        jump (dict): A jump host to connect through (the target's
            ``jump_host``): ``host``, ``port`` and ``user``; None for none.
        host_keys (dict): The host keys kept, by node name.
        jump_host_keys (dict): The host keys kept, by jump host (``host:port``).
        keep: Called with ``(node, host, key)`` when a host key is accepted
            on first contact: ``host`` None for the node itself, else the
            jump host; the caller keeps it, so that later sessions require it.
        made: Called with ``(node, public_key)`` when the provisioner made
            a node's host key pair, before the private key goes to the node
            (:mod:`.access.host_keys`); the caller keeps the public key - in
            the project file - so that every machine requires it. Without
            it no host key is made, and the first contact trusts the node's.
        debian_mirror (str): The target's own Debian archive.
        internet (bool): Whether the nodes of a private network reach the
            outside (:func:`.gateway.ensure_gateway`).
        os_updates (bool): Whether the nodes install Debian's security
            updates daily (:mod:`.os_updates`).
    """

    public_keys: tuple = ()
    jump: Optional[dict] = None
    host_keys: dict = field(default_factory=dict)
    jump_host_keys: dict = field(default_factory=dict)
    keep: Optional[Callable] = None
    made: Optional[Callable] = None
    debian_mirror: Optional[str] = None
    internet: Optional[bool] = None
    os_updates: bool = True


# How long a new VM may take to let node access in after its vendor says it
# is ready: sshd starting, cloud-init creating the admin user.
SSH_READY_SECONDS = 300
_SSH_POLL_SECONDS = 5


def node_index(name) -> Optional[int]:
    """The index a node name ends in, or None."""
    found = _INDEX.search(str(name or ""))
    return int(found.group(1)) if found else None


def monitoring_groups(nodes: list) -> list:
    """The groups whose nodes host ``monitoring``."""
    return sorted({str(node.get("group")) for node in nodes if cat.MONITORING in (node.get("components") or [])})


def _is_gateway(labels: dict) -> bool:
    """Whether a VM is its private network's gateway: it is on the network
    and names none itself."""
    return bool(labels.get(vendor_lib.PRIVATE_NETWORK_LABEL)) and not labels.get(vendor_lib.GATEWAY_LABEL)


def singular(object_type: str) -> str:
    """An object type as a message names one object of it: vms - vm, ssh_keys - ssh key."""
    return WHAT.get(object_type, object_type).replace("_", " ")


def _not_applied(what: str, name: str, message: str) -> dict:
    return {"what": what, "name": name, "message": message}


def _rule_key(rule: dict) -> tuple:
    """A firewall rule in one spelling, whatever the vendor made of its addresses."""

    def networks(ips):
        try:
            return tuple(sorted(str(ipaddress.ip_network(str(ip), strict=False)) for ip in ips or ()))
        except ValueError:
            return tuple(sorted(str(ip) for ip in ips or ()))

    return (
        str(rule.get("direction") or "in"),
        str(rule.get("protocol") or ""),
        None if rule.get("port") in (None, "") else str(rule["port"]),
        networks(rule.get("source_ips")),
        networks(rule.get("destination_ips")),
    )


def _same_rules(current, wanted) -> bool:
    return sorted(map(_rule_key, current or ())) == sorted(map(_rule_key, wanted or ()))


_CLOUD_CONFIG = "#cloud-config\n"


def cloud_config(public_keys) -> str:
    """The cloud-init user data of every node: the admin user, with the
    design's SSH keys and sudo without a password. Everything else is done
    over node access, in steps that can be repeated."""
    config = {
        "users": [
            "default",
            {
                "name": ADMIN_USER,
                "shell": "/bin/bash",
                "groups": ["sudo"],
                "sudo": "ALL=(ALL) NOPASSWD:ALL",
                "lock_passwd": True,
                "ssh_authorized_keys": list(public_keys),
            },
        ],
    }
    # JSON is YAML, so cloud-init reads it as it is
    return _CLOUD_CONFIG + json.dumps(config, indent=2) + "\n"


def with_host_key(user_data: str, pair) -> str:
    """The user data of :func:`cloud_config` with a node's own host key
    pair, which cloud-init installs in place of those it would make
    (``ssh_keys``: it then makes none, and deletes the image's)."""
    config = json.loads(user_data[len(_CLOUD_CONFIG):])
    config["ssh_keys"] = {"ed25519_private": pair.private, "ed25519_public": pair.public}
    config["ssh_deletekeys"] = True
    return _CLOUD_CONFIG + json.dumps(config, indent=2) + "\n"


def firewall_rules(spec: dict) -> list:
    """The firewall rules of every node of a target: SSH and HTTPS from its
    ssh_sources, and everything from its private network."""
    sources = list(spec["ssh_sources"])
    private = {"direction": "in", "source_ips": [spec["network"]], "description": "The private network"}
    return (
        [{"direction": "in", "protocol": "tcp", "port": port, "source_ips": sources, "description": what}
         for port, what in PUBLIC_PORTS]
        + [{**private, "protocol": protocol, "port": ALL_PORTS} for protocol in ("tcp", "udp")]
        + [{**private, "protocol": "icmp"}]
    )


def list_labelled(vendor, labels: dict, unfiltered: Optional[str] = None) -> list:
    """The objects carrying the labels, by type, in :data:`ORDER`, listed
    side by side: ``[(type, objects)]`` for each type the vendor has. The
    type ``unfiltered`` is listed whole."""
    supported = vendor.object_types()
    listed = [object_type for object_type in ORDER if object_type in supported]
    answers = vendor_lib.parallel(*[
        functools.partial(vendor.list_objects, object_type, None if object_type == unfiltered else labels)
        for object_type in listed
    ])
    return list(zip(listed, answers))


def labelled_deployment(vendor, topology: str, target: str) -> Optional[str]:
    """The ``dba_deployment`` label of the objects carrying a target's
    names at the vendor - volumes kept by a delete, or what a deploy made
    before its record was lost - None where there are none.

    Raises:
        DbaError: Objects of more than one deployment carry the target's names.
    """
    listing = list_labelled(vendor, {LABEL_TOPOLOGY: topology, LABEL_TARGET: target})
    found = sorted({obj["labels"].get(LABEL_DEPLOYMENT) for _, objects in listing for obj in objects} - {None, ""})
    if len(found) > 1:
        raise DbaError(f"Objects of the deployments {quoted(found)} carry the labels of `{topology}/{target}` "
                       f"at {vendor.display_name}. Delete those that are left over with dba.change_vendor_object "
                       "first.")
    return found[0] if found else None


def label_conflicts(vendor, label: str, topology: str, target: str) -> list:
    """Why a file's target may not deploy under its id at the vendor, as
    the plan's ``blocked`` entries: objects carrying its id's label under
    other names - the id of a target, or a file, that was copied - or
    objects carrying its names under another id. Empty where neither."""
    by_id, by_name = vendor_lib.parallel(
        functools.partial(list_labelled, vendor, {LABEL_DEPLOYMENT: label}),
        functools.partial(labelled_deployment, vendor, topology, target))
    names = sorted({f"{obj['labels'].get(LABEL_TOPOLOGY)}/{obj['labels'].get(LABEL_TARGET)}"
                    for _, objects in by_id for obj in objects} - {f"{topology}/{target}"})
    blocked = []
    if names:
        blocked.append({"what": "deployment_id", "message": (
            f"The deployment id of `{topology}/{target}` ({label}) is that of {quoted(names)} at "
            f"{vendor.display_name}: the target, or its file, was copied with its `deployments` entry. Remove "
            f"the entry of `{target}` from this file; its next deploy, or dba.edit_topology, gives it a new id.")})
    if by_name is not None and by_name != label:
        blocked.append({"what": "deployment_id", "message": (
            f"Objects of `{topology}/{target}` at {vendor.display_name} belong to another deployment, {by_name}, "
            f"not to this file's ({label}): one made from another copy of the file, or before the file held its "
            "id. Delete that deployment from the file that holds its id, or its objects with "
            "dba.change_vendor_object, first.")})
    return blocked


class NodeProvider:
    """A deployment's vendor objects and nodes, over the vendor contract.

    Args:
        vendor (Vendor): The vendor, opened with the target's project and its
            API key; closed by its owner, not here.
        deployment_id (str): The deployment's id; its objects carry its
            short form (:func:`document.deployment_label`) as their
            ``dba_deployment`` label.
    """

    def __init__(self, vendor, deployment_id: str, login: Optional[Login] = None):
        if not isinstance(deployment_id, str) or not deployment_id:
            raise DbaError("A deployment needs its id.")
        self.vendor = vendor
        self.deployment_id = deployment_id
        self.label = doc_lib.deployment_label(deployment_id)
        self.login = login
        # the gateways of the deployment's private network, by name, as nodes() last found them
        self._gateways = None
        self._repositories = {}   # of those gateways, by name and address

    # --- What the vendor can do -------------------------------------------------

    def _offer(self) -> _Offer:
        """What the vendor offers, read from the types it creates and the
        settings of its VMs.

        Raises:
            NotOffered: The vendor creates no VMs.
        """
        creatable = {entry["object_type"] for entry in self.vendor.object_support()
                     if "create" in entry["operations"]}
        if types.VMS not in creatable:
            raise NotOffered(f"{self.vendor.display_name} creates no VMs, so it cannot host the nodes of a "
                             "topology.")
        vm_fields = self.vendor.fields(types.VMS)
        firewall_objects = types.FIREWALLS in creatable and "firewalls" in vm_fields
        found = set()
        if firewall_objects or "firewall_rules" in vm_fields:
            found.add(CAP_FIREWALLS)
        placement_groups = types.PLACEMENT_GROUPS in creatable and "placement_group" in vm_fields
        spread_by_location = not placement_groups and bool(self.vendor.locations_are_hosts)
        if placement_groups or spread_by_location:
            found.add(CAP_HOST_SPREADING)
        if types.VOLUMES in creatable and "volumes" in vm_fields:
            found.add(CAP_VOLUMES)
        if types.SSH_KEYS in creatable:
            found.add(CAP_SSH_KEY_STORE)
        networks = types.NETWORKING in creatable and "networks" in vm_fields
        return _Offer(frozenset(found), vm_fields, firewall_objects, networks, spread_by_location)

    def capabilities(self) -> frozenset:
        """What the vendor offers a deployment: ``firewalls``,
        ``host_spreading``, ``volumes`` and ``ssh_key_store``; and
        ``node_access`` where the provisioner was given a :class:`Login`
        with the design's public keys, so that :meth:`access` can log in
        (whether this machine holds one of their private keys, or its SSH
        agent does, is found at the first contact).

        Raises:
            NotOffered: The vendor creates no VMs.
        """
        found = self._offer().capabilities
        if self.login is not None and self.login.public_keys:
            found |= {CAP_NODE_ACCESS, CAP_OS}
        return found

    # --- What exists ------------------------------------------------------------------

    def _listing(self, all_keys: bool = False) -> tuple:
        """The deployment's objects by type, as :meth:`resources` answers them,
        and with ``all_keys`` every SSH key of the project too - asked for in
        the same listing, not twice."""
        labels = {LABEL_DEPLOYMENT: self.label}
        unfiltered = types.SSH_KEYS if all_keys else None
        found, keys = {}, []
        for object_type, objects in list_labelled(self.vendor, labels, unfiltered):
            if object_type == unfiltered:
                keys = objects
                objects = [obj for obj in objects if vendor_lib.matches_tags(obj, labels)]
            if objects:
                found[object_type] = [{**obj, "node": obj["labels"].get(LABEL_NODE)} for obj in objects]
        return found, keys

    def resources(self) -> dict:
        """Every object carrying the deployment's label, by type: each as
        the vendor contract makes objects, with ``node`` set on those that
        belong to one. Types the deployment has none of are left out."""
        return self._listing()[0]

    def nodes(self) -> list:
        """The deployment's nodes, by group and index: its VMs, as :class:`Node`."""
        vms = self.vendor.list_objects(types.VMS, {LABEL_DEPLOYMENT: self.label})
        # a listing may leave the private address out: the status of a
        # ready VM tells it, asked for side by side
        lacking = [vm for vm in vms if vm["state"] == vendor_lib.STATE_READY
                   and self.vendor.addresses(types.VMS, vm)["private"] is None]
        details = dict(zip((vm["id"] for vm in lacking),
                           vendor_lib.parallel(*[functools.partial(self._details, vm) for vm in lacking])))
        nodes = [self._node(vm, details.get(vm["id"], vm)) for vm in vms]
        self._gateways = {node["name"]: node for node in nodes if _is_gateway(node["labels"])}
        return sorted(nodes, key=lambda node: (str(node["group"]), node["index"] or 0))

    def _details(self, vm: dict) -> dict:
        try:
            return self.vendor.current_status(types.VMS, vm)
        except vendor_lib.ObjectNotFound:
            return vm

    def _node(self, vm: dict, details: dict) -> Node:
        addresses = self.vendor.addresses(types.VMS, details)
        labels = vm["labels"]
        name = labels.get(LABEL_NODE) or vm["name"]
        return Node(
            name=name,
            id=vm["id"],
            group=labels.get(LABEL_GROUP),
            index=node_index(name),
            set=labels.get(LABEL_SET) or None,
            components=[c for c in str(labels.get(LABEL_COMPONENTS) or "").split(".") if c],
            private_address=addresses["private"],
            public_address=addresses["public"],
            state=vm["state"],
            labels=labels,
        )

    def login_user(self) -> str:
        """The user node access first logs in as: the admin user
        (:data:`ADMIN_USER`), which cloud-init creates - or, on a vendor whose
        VMs take no user data, the vendor's ``login_user``, as which node
        access creates the admin user."""
        if "user_data" in self.vendor.fields(types.VMS):
            return ADMIN_USER
        return self.vendor.login_user or ADMIN_USER

    def access(self, node: Node, *, public_keys=None, host_key: Optional[str] = None,
               jump: Optional[dict] = None) -> NodeAccess:
        """Node access to a node over SSH, as the admin user
        (:data:`ADMIN_USER`). The session opens at the first call. What is
        not given comes from the provisioner's :class:`Login`, whose
        ``keep`` is told the host keys accepted on first contact.

        Args:
            node (Node): The node.
            public_keys (list): The design's public keys: the private key of
                one of them in ``~/.ssh`` logs in, else the SSH agent's keys;
                on a vendor whose VMs take no cloud-init user data they are
                the admin user's when node access creates it, logged in as
                the vendor's ``login_user``.
            host_key (str): The node's host key as the deployment record
                keeps it; accepted on first contact without one, and then
                answered by the access's ``host_key`` (``host_key_is_new``)
                for the record.
            jump (dict): A jump host to connect through: ``host``, and
                optionally ``port``, ``user``, ``key_file`` and ``host_key``.

        A node without an address, or behind a gateway that is gone, is
        unreachable from the first call on.
        """
        login = self.login or Login()
        public_keys = list(login.public_keys if public_keys is None else public_keys)
        jump = jump if jump is not None else login.jump
        keep = functools.partial(login.keep, node["name"]) if login.keep is not None else None
        address, port, unreachable = None, 22, None
        if _is_gateway(node["labels"]):
            address, port = self._gateway_endpoint(node, jump)
            jump = None
        elif node["labels"].get(vendor_lib.GATEWAY_LABEL):
            name = node["labels"][vendor_lib.GATEWAY_LABEL]
            if self._gateways is None:
                self.nodes()
            gateway = self._gateways.get(name)
            host, hop_port = self._gateway_endpoint(gateway, jump) if gateway else (None, None)
            if not host:
                unreachable = (f"The node `{node['name']}` is reached through the gateway `{name}`, which "
                               + ("has no address yet." if gateway else "is not there."))
            jump = {"node": name, "host": host, "port": hop_port, "user": ADMIN_USER,
                    "host_key": login.host_keys.get(name)}
            if login.keep is not None:
                keep = functools.partial(self._keep_behind_gateway, login.keep, node["name"], name)
        elif jump is not None and not jump.get("host_key"):
            jump = {**jump, "host_key": login.jump_host_keys.get(jump_name(jump))}
        login_user = self.login_user()
        bootstrap_user = None if login_user == ADMIN_USER else login_user
        # the bootstrap makes the node's host key on a vendor without user data;
        # elsewhere it replaces the one the user data carried (prepare)
        made = functools.partial(login.made, node["name"]) if login.made is not None else None
        repository = self._repository(node)
        return SshAccess(node, user=ADMIN_USER, host_key=host_key or login.host_keys.get(node["name"]),
                         key_file=find_key_file(public_keys), jump=jump, bootstrap_user=bootstrap_user,
                         public_keys=public_keys, on_host_key=keep, on_host_key_made=made, address=address,
                         port=port, unreachable=unreachable, repository=repository,
                         debian=login.debian_mirror or debian.ARCHIVE
                         if repository is None or _is_gateway(node["labels"]) else repository.url)

    def _repository(self, node: Node) -> Optional[package_server.PackageServer]:
        """The package repository of a private network's nodes, its gateway
        among them; None for another node."""
        name = node["name"] if _is_gateway(node["labels"]) else node["labels"].get(vendor_lib.GATEWAY_LABEL)
        address = ((self._gateways or {}).get(name) or {}).get("private_address")
        if not address:
            return None
        return self._repositories.setdefault((name, address), package_server.PackageServer(
            name, address, lambda: self.access(self._gateways[name])))

    @staticmethod
    def _gateway_endpoint(gateway: Node, jump: Optional[dict]) -> tuple:
        """Where this machine reaches a gateway: at its own address, or where
        the target's jump host says."""
        return (jump["host"], jump.get("port") or 22) if jump else (gateway["public_address"], 22)

    @staticmethod
    def _keep_behind_gateway(keep, node: str, gateway: str, host: Optional[str], key: str) -> None:
        """Keeps a host key met on the way to a node behind a gateway: the
        gateway's (``host`` given) as that of the node it is, since it is
        reached as one too."""
        keep(gateway if host else node, None, key)

    # --- The engine's part on VMs -------------------------------------------------------

    def endpoints(self, nodes: list, access, states: dict) -> list:
        """What clients reach on the ``nodes`` besides the servers, as the
        status's ``endpoints``: the Workbench, by the name it was configured
        with, and Grafana. That has no login of its own and so listens on its
        node's loopback address only: it is behind the Workbench's login
        where that runs, else reached through the SSH ``tunnel``.

        Args:
            nodes (list): The nodes.
            access: ``access(node)``, the access to a node.
            states (dict): The components' states, by ``<node>/<component>``:
                one that is not set up, or does not answer, is not asked again.
        """
        from dba_plugin.dba_core.lib.cluster import monitoring, workbench

        found = []
        for node in nodes:
            state, reached = states.get(f"{node['name']}/{cat.WORKBENCH}", "unknown"), None
            if state not in ("missing", "unknown"):
                address = node.get("public_address") or node.get("private_address")
                reached = workbench.endpoint(access(node), node, address)
            grafana = monitoring.vm_endpoint(access(node), reached if state == "running" else None) \
                if cat.MONITORING in node["components"] else None
            found += [endpoint for endpoint in (reached, grafana) if endpoint]
        return found

    def prepare(self, task, stages, sets: dict, nodes, new=None) -> list:
        """What a VM needs before the engine sets up its components: node
        access once it lets one in and the host key its user data exposed
        replaced, on every node, and on each database member the server
        of its set's version (:func:`.vm_install.ensure_server`, run as a
        stage per node) and on each arbitrator's node ``garbd``
        (:func:`.vm_install.ensure_garbd`). Containers have it in their image.

        Args:
            task: The task the work runs in: its cancel stops the copy.
            stages (Stages): Where the stages run.
            sets (dict): The design's sets, by name.
            nodes (Nodes): The deployment's nodes, with their access.
            new: The names of the nodes this deploy made: each is waited
                for (:data:`SSH_READY_SECONDS`), as a new VM may not let one
                in yet. Another node that does not answer is passed over,
                for the engine to go on without it where it may. None: every
                node is waited for.

        Returns:
            list: ``not_applied`` entries: nodes that run another server,
            and nodes passed over.

        Raises:
            DbaError: A node does not let node access in, or a stage failed.
        """
        from dba_plugin.dba_core.lib import vm_install
        from dba_plugin.dba_core.lib.cluster import engine

        not_applied, gone = [], set()

        def reach(access) -> bool:
            if new is None or access.node["name"] in new:
                return self.wait_for_access(access, task)
            try:
                access.connect()
            except (NodeUnreachable, NodeTimeout):
                gone.add(access.node["name"])
            return False

        # every node, also a management or proxy node whose components are not installed yet: its user data's
        # host key is replaced all the same
        # - a private network's gateway first, which is the way to the others and theirs to the outside
        for node in sorted(nodes.nodes, key=lambda node: not _is_gateway(node["labels"])):
            access = nodes.access(node)
            if node["labels"].get(vendor_lib.GATEWAY_LABEL) in gone:
                gone.add(node["name"])   # not waited for: the way to it does not answer
            else:
                stages.run(f"Wait until {node['name']} lets node access in", lambda access=access: reach(access))
            if node["name"] in gone:
                not_applied.append(_not_applied("node", node["name"], (
                    f"`{node['name']}` does not answer: nothing was installed on it. A later deploy does it once it "
                    "answers.")))
                continue
            stages.run(f"Replace the host key {node['name']} got in its user data",
                       lambda access=access: self._replace_exposed_host_key(access))
            stages.run(f"Set where {node['name']} gets Debian's packages",
                       lambda access=access: debian.use_archive(access, access.debian))
            if node["labels"].get(vendor_lib.PRIVATE_NETWORK_LABEL):
                not_applied += self._set_up_network(task, stages, node, access)
        for set_name, spec in sets.items():
            version = as_dict(spec).get("version")
            if engine.handler(as_dict(spec).get("kind")) is None:
                continue  # the engine sets up nothing on its nodes
            members = [n for n in nodes.members(set_name) if n["name"] not in gone]
            if not members:
                continue  # nothing to install on
            # one release for the set, once every member lets node access in
            release = vm_install.set_release(str(version), [nodes.access(n) for n in members])
            for node in members:
                access = nodes.access(node)

                def install(access=access):
                    changed, note = vm_install.ensure_server(access, release, task=task)
                    if note:
                        not_applied.append(_not_applied("server", access.node["name"], note))
                    return changed
                stages.run(f"Stop the arbitrator {node['name']} ran before",
                           lambda access=access: vm_install.retire_garbd(access))
                stages.run(f"Install the server on {node['name']}", install)
            for node in nodes.members(set_name, cat.GARBD):
                if node["name"] not in gone:
                    stages.run(f"Install the arbitrator on {node['name']}",
                               lambda access=nodes.access(node): vm_install.ensure_garbd(access, task=task))
        return not_applied + self._keep_updated(task, stages, sets, nodes, gone)

    def _keep_updated(self, task, stages, sets: dict, nodes, gone: set) -> list:
        """Has every node that answers install Debian's security updates
        daily, or no longer, as the target says. A node where that fails is a
        ``not_applied`` entry: its servers do not depend on it."""
        from dba_plugin.dba_core.lib.cluster import engine

        wanted = self.login is None or self.login.os_updates
        first, failed = {}, []
        for set_name, spec in sets.items():
            if engine.handler(as_dict(spec).get("kind")) is not None:   # else no server of ours to wait for
                members = nodes.members(set_name)
                first.update(dict.fromkeys((member["name"] for member in members), os_updates.first_of(members)))

        def update(access) -> bool:
            name = access.node["name"]
            try:
                return os_updates.set_up(access, first.get(name), task=task) if wanted else os_updates.remove(access)
            except DbaError as e:
                failed.append(_not_applied("os_updates", name, (
                    f"{e} `{name}` " + ("does not update itself" if wanted else "still updates itself")
                    + " until a later deploy succeeds with this.")))
                return False

        for node in nodes.nodes:
            if node["name"] not in gone:
                stages.run(f"{'Set up' if wanted else 'End'} the security updates of {node['name']}",
                           functools.partial(update, nodes.access(node)))
        return failed

    def _set_up_network(self, task, stages, node: Node, access) -> list:
        """A node's part of its private network: the packet size the
        network carries, and on the gateway the repository the others get
        their packages from, and their way out where they have one. Answers
        ``not_applied`` entries."""
        mtu = self.vendor.private_network_mtu
        stages.run(f"Set the packet size of the private network on {node['name']}",
                   lambda: gateway_lib.set_mtu(access, node["private_address"], mtu))
        if not _is_gateway(node["labels"]):
            return []
        stages.run(f"Set up the gateway {node['name']}",
                   lambda: gateway_lib.ensure_gateway(access, node["private_address"], mtu,
                                                      self.login.internet if self.login else None, task=task))
        stages.run(f"Serve the package repository on {node['name']}",
                   lambda: package_server.serve(access, node["private_address"], access.debian, task=task))
        if package_server.reaches_debian(access, node["private_address"]):
            return []
        return [_not_applied("debian_archive", node["name"], (
            f"`{node['name']}` does not reach {access.debian}, so the nodes "
            "behind it get no Debian packages: what is missing on them cannot be installed, and they get no updates. "
            "Name the site's own archive as the target's `debian_mirror`."))]

    def own_node(self) -> Optional[str]:
        """The name of the node this runs on; None on any other machine."""
        return None

    def server_install(self) -> "ServerInstall":
        """How the nodes change the server release a member runs, for the
        upgrade action: on a VM, a folder per release and the ``current``
        link (:mod:`.vm_install`)."""
        return VmServerInstall()

    def client(self, tool: str) -> "ToolClient":
        """Where a client tool (``TOOL_*``) runs, apart from the set's
        servers: none on VMs yet (the management node of phase 6 is to host
        it).

        Raises:
            NotOffered: The provisioner has none.
        """
        raise NotOffered("This needs a client apart from the servers, which this target lacks yet.")

    @staticmethod
    def _replace_exposed_host_key(access) -> bool:
        """A node's host key made here and handed over in its cloud-init
        user data, which its metadata service serves to every process on
        it, replaced by one that went only over a session that key checked
        (:meth:`.access.ssh.SshAccess.replace_exposed_host_key`)."""
        replace = getattr(access, "replace_exposed_host_key", None)
        return bool(replace()) if replace is not None else False

    @staticmethod
    def wait_for_access(access, task) -> bool:
        """Waits until a node lets node access in: a new VM's sshd may not
        run yet, and cloud-init may not have made the admin user. A host key
        that changed is never waited out. ``task`` is what sleeps."""
        waited = 0
        while True:
            try:
                access.connect()
                return False
            except (NodeUnreachable, AuthenticationFailed) as e:
                if getattr(access, "unreachable", None):
                    raise   # known without asking: waiting changes nothing
                if waited >= SSH_READY_SECONDS:
                    raise DbaError(f"`{access.node['name']}` did not let node access in within "
                                   f"{SSH_READY_SECONDS} seconds: {e}") from e
            task.sleep(_SSH_POLL_SECONDS)
            waited += _SSH_POLL_SECONDS

    def shared_lock(self) -> Optional[str]:
        """The name of a lock that deploys of different deployments on the
        same place take from their plan until their objects exist, where
        they would take the same things otherwise (a container engine's
        host ports); None where they cannot clash."""
        return None

    def node_lock(self, nodes: list, sets, avoid=()) -> Optional[object]:
        """The deployment lock on a node (contract 10.2): on the lowest index
        of the group hosting ``monitoring``, then of the groups of the first
        set, of the ready nodes that let node access in, tried in that
        order; None where none does, or there is no node access - the
        store's lock is the deployment's then.

        Args:
            nodes (list): The deployment's nodes.
            sets: The design's set names, the first first.
            avoid: Names of nodes not to hold it: those the operation
                deletes or makes again.

        Returns:
            NodeLock: With its own access, which the caller closes. A node
            that answers with another host key than the kept one is passed
            over, as one that does not answer.
        """
        from dba_plugin.dba_core.lib.access import node_lock

        if CAP_NODE_ACCESS not in self.capabilities():
            return None
        # nor on one reached through a gateway to avoid: the lock's session would end with it
        ready = [node for node in nodes if node.get("state") == vendor_lib.STATE_READY and node["name"] not in avoid
                 and node["labels"].get(vendor_lib.GATEWAY_LABEL) not in avoid]
        silent = set()
        for node in node_lock.lock_nodes(ready, list(sets), monitoring_groups(ready)):
            if node["labels"].get(vendor_lib.GATEWAY_LABEL) in silent:
                continue   # its gateway does not answer
            try:
                access = self.access(node)
                access.connect()
            except (NodeUnreachable, AuthenticationFailed, HostKeyChanged):
                silent.add(node["name"])
                continue
            return node_lock.NodeLock(access)
        return None

    # --- The plan -----------------------------------------------------------------------

    def plan(self, document: dict, target: str, remove_nodes=None) -> Plan:
        """What creates, changes and deletes the vendor objects of a file's
        target, compared with those carrying the deployment's label.

        Args:
            document (dict): The topology document.
            target (str): The target, on this provider's vendor.
            remove_nodes (list): Node names to remove where a group's count
                went down; the highest indexes without them.

        Raises:
            DbaError: The document cannot be deployed to the target, or
                ``remove_nodes`` does not match the counts.
            NotOffered: The vendor creates no VMs.
        """
        self._check_target(document, target)
        offer = self._offer()
        existing, keys = self._listing(all_keys=CAP_SSH_KEY_STORE in offer.capabilities)
        not_applied = []
        wanted = self._wanted(document, target, offer, existing, keys, remove_nodes or [], not_applied)
        self._read_vm_rules(offer, wanted, existing, not_applied)
        return Plan(self._diff(wanted, existing, not_applied), not_applied)

    def _read_vm_rules(self, offer: _Offer, wanted: list, existing: dict, not_applied: list) -> None:
        """Adds the firewall rules of the existing VMs the plan wants with
        rules of their own (no firewall objects) to their ``properties``,
        as :meth:`_diff` compares them: read from their status, side by side,
        since a listing does not tell them. A VM whose vendor reports none
        is left as it is; None where they are not a firewall's rules.

        Where the vendor cannot change a VM's rules, none are read: the plan
        says that new rules reach new nodes only.
        """
        if offer.firewall_objects or CAP_FIREWALLS not in offer.capabilities:
            return
        ruled = {item.name for item in wanted if item.object_type == types.VMS and "firewall_rules" in item.settings}
        vms = [vm for vm in existing.get(types.VMS, []) if vm["name"] in ruled]
        if not vms:
            return
        if not offer.vm_fields["firewall_rules"]["is_updatable"]:
            not_applied.append(_not_applied("firewall", "firewall_rules", (
                f"{self.vendor.display_name} cannot change the firewall rules of a VM: new ssh_sources or a new "
                "network reach only the nodes created from now on.")))
            for vm in vms:  # rules a listing tells are not compared either
                vm["properties"] = {key: value for key, value in (vm.get("properties") or {}).items()
                                    if key != "firewall_rules"}
            return
        for vm, status in zip(vms, vendor_lib.parallel(*[functools.partial(self._details, vm) for vm in vms])):
            properties = status.get("properties") or {}
            if "firewall_rules" in properties:
                vm["properties"] = {**(vm.get("properties") or {}), "firewall_rules": properties["firewall_rules"]}

    def _check_target(self, document: dict, target: str) -> None:
        if target not in as_dict(document.get("targets")):
            raise DbaError(f"The topology `{document.get('name')}` has no target `{target}`.")
        errors = [f["message"] for f in validation.blocking(validation.validate(document), target)]
        if errors:
            raise DbaError(f"The target `{target}` cannot be deployed: " + " ".join(errors[:3])
                           + (f" ({len(errors) - 3} more.)" if len(errors) > 3 else ""))
        vendor = document["targets"][target].get("vendor")
        if vendor != self.vendor.name:
            raise DbaError(f"The target `{target}` is on `{vendor}`, not on `{self.vendor.name}`.")
        if not cat.can_provision(vendor):
            raise NotOffered(f"Deploying to `{vendor}` is not available in this version: it names no image to "
                             "create nodes from.")

    def _wanted(self, document, target, offer, existing, keys, remove_nodes, not_applied) -> list:
        """The objects the file asks for, as the changes creating them, in
        the order they are created."""
        capabilities = offer.capabilities
        design = document["design"]
        spec = document["targets"][target]
        prefix = f"{document['name']}-{target}"
        labels = {LABEL_DEPLOYMENT: self.label, LABEL_TOPOLOGY: document["name"], LABEL_TARGET: target,
                  LABEL_DESIGN: doc_lib.design_revision(document, target)}
        if spec.get("project"):
            labels[LABEL_PROJECT] = spec["project"]
        vendor = self.vendor.display_name

        wanted = []
        public_keys = as_dict(design.get("ssh_keys"))
        vm_common = {"image": cat.VENDORS[self.vendor.name]["image"]}
        if spec.get("location"):
            vm_common["location"] = spec["location"]
        if offer.networks:
            wanted.append(Change(OP_CREATE, types.NETWORKING, prefix,
                                 {"name": prefix, "ip_range": spec["network"], "location": spec["location"],
                                  "labels": labels}, "The deployment's private network."))
            vm_common["networks"] = [prefix]
        elif spec.get("private_network"):
            vm_common["private_network"] = spec["private_network"]
        else:
            not_applied.append(_not_applied("network", prefix, (
                "The nodes are on the network of the hosts, and so is their traffic: the target names no "
                "`private_network`." if "private_network" in offer.vm_fields else
                f"{vendor} has no private network for the nodes: they are on the network of its hosts, and so is "
                "their traffic.")))
        gateway_group = doc_lib.gateway_group(document, target)
        gateway = f"{prefix}-{gateway_group}-1" if gateway_group else None
        if "user_data" in offer.vm_fields:
            vm_common["user_data"] = cloud_config(public_keys.values())

        rules = firewall_rules(spec) if CAP_FIREWALLS in capabilities else None
        if offer.firewall_objects:
            wanted.append(Change(OP_CREATE, types.FIREWALLS, prefix, {"name": prefix, "rules": rules, "labels": labels},
                                 f"Lets SSH and HTTPS in from {', '.join(spec['ssh_sources'])}, and the private "
                                 "network."))
            vm_common["firewalls"] = [prefix]
        elif CAP_FIREWALLS in capabilities:
            vm_common["firewall_rules"] = rules
        else:
            not_applied.append(_not_applied("firewall", prefix, (
                f"{vendor} cannot filter the traffic to the nodes: every port the gateway {gateway} listens on is "
                "reachable from the hosts' network, and every port of the others from the private network, which "
                "other deployments on it share." if gateway else
                f"{vendor} cannot filter the traffic to the nodes: every port they listen on is reachable.")))

        spreading = CAP_HOST_SPREADING in capabilities
        offered = functools.cache(lambda: self.vendor.object_info(types.VMS))   # slow, and not always needed
        hosts = self._hosts(spec, offered) if offer.spread_by_location else []
        # the placement groups go here, once the nodes they spread are known
        spread_at, grouped = len(wanted), []
        if not spreading:
            not_applied.append(_not_applied("placement_group", prefix, f"{vendor} cannot spread the nodes across "
                                            "hosts: one host failing may stop several."))
        elif offer.spread_by_location and not hosts:
            spreading = False
            not_applied.append(_not_applied("placement_group", prefix, f"{vendor} offers no host to spread the "
                                            "nodes across: one host failing may stop several."))

        if CAP_SSH_KEY_STORE in capabilities:
            vm_common["ssh_keys"], stored = self._ssh_keys(public_keys, keys, prefix, labels)
            wanted += stored
        else:
            vm_common["ssh_keys"] = list(public_keys.values())

        existing_vms = existing.get(types.VMS, [])
        # a file changed by hand may name another network, or none: the nodes stay on theirs, apart from new ones
        networks = {vm["labels"].get(vendor_lib.PRIVATE_NETWORK_LABEL) or None for vm in existing_vms}
        if networks - {spec.get("private_network") or None}:
            there = quoted(sorted(networks - {None})) or "none"
            raise DbaError(f"The `private_network` of `{prefix}`'s nodes is {there}, and the file names "
                           f"{quoted([spec['private_network']]) if spec.get('private_network') else 'none'}: it "
                           "cannot change while the target is deployed. Put it back in the file, or delete the "
                           "deployment first.")
        # the design may move the default gateway (the group hosting monitoring), but the nodes' routes stay
        gateways = {vm["name"] if _is_gateway(vm["labels"]) else vm["labels"].get(vendor_lib.GATEWAY_LABEL)
                    for vm in existing_vms} - {None, ""}
        if gateway and gateways - {gateway}:
            raise DbaError(f"The gateway of `{prefix}` is {quoted(sorted(gateways))}, and the file makes it "
                           f"`{gateway}`: it cannot change while the target is deployed. Name its group as the "
                           "target's `gateway`, or delete the deployment first.")
        unknown = sorted(set(remove_nodes) - {vm["name"] for vm in existing_vms})
        if unknown:
            raise DbaError(f"`remove_nodes` names {quoted(unknown)}, which `{prefix}` does not have.")

        counts = doc_lib.group_counts(document, target)
        # the VM settings a group's settings name, such as a vendor's own disk size
        passed = [key for key in cat.VENDORS[self.vendor.name]["group_settings"] if key in offer.vm_fields]

        def spread_group(details) -> bool:
            # the database set's nodes and the monitoring's are spread
            return bool(spreading and (details.get("set") or cat.MONITORING in (details.get("components") or [])))

        # each group's node indexes: those it has, and those it has once the plan is applied
        indexes = {}
        for group in design["groups"]:
            have = sorted(index for index in (node_index(vm["name"]) for vm in existing_vms
                                              if vm["labels"].get(LABEL_GROUP) == group) if index is not None)
            indexes[group] = have, self._indexes(group, f"{prefix}-{group}", counts[group], have, remove_nodes)
        # the spread nodes per host, so that a new node goes where there are fewest; a node keeps its host,
        # so every one kept is counted before the first new one is placed
        on_host = dict.fromkeys(hosts, 0)
        located = {vm["name"]: vm.get("location") for vm in existing_vms}
        sizes = {vm["name"]: vendor_lib.current_value(vm, "size") for vm in existing_vms}
        for group, details in design["groups"].items():
            if spread_group(details):
                for index in set(indexes[group][0]) & set(indexes[group][1]):
                    host = located.get(f"{prefix}-{group}-{index}")
                    if host in on_host:
                        on_host[host] += 1
        spread_nodes = 0
        for group, details in design["groups"].items():
            target_group = as_dict(as_dict(spec.get("groups")).get(group))
            count = counts[group]
            have, kept = indexes[group]
            components = list(details.get("components") or [])
            spread = spread_group(details)
            image = cat.component_image(self.vendor.name, components)
            holding = self._hosts_with(image, hosts, offered) if image and hosts else []
            # the nodes made by this plan: new ones, and those another size makes again (_diff)
            made = {index for index in kept if index not in have
                    or sizes.get(f"{prefix}-{group}-{index}") not in (None, target_group["size"])}
            if image and hosts and not holding and made:
                there = {located.get(f"{prefix}-{group}-{index}") for index in made}
                # the host a node made again is on, then the one with the fewest spread nodes, as the node goes there
                download = self._image_download(image, sorted(
                    hosts, key=lambda host, there=there: (host not in there, on_host[host])))
                wanted.append(download)
                holding = [download.settings["location"]]
            volume = target_group.get("volume")
            if volume and CAP_VOLUMES not in capabilities:
                not_applied.append(_not_applied("volume", f"{prefix}-{group}", (
                    f"{vendor} has no volumes for the nodes: the data of the group `{group}` lives on the disk of "
                    "each VM, and goes with it.")))
                volume = None
            reason = (f"A node of the group `{group}`." if not have else
                      f"The group `{group}` has {len(have)} nodes and the file asks for {count}.")

            for index in kept:
                node = f"{prefix}-{group}-{index}"
                node_labels = {**labels, LABEL_GROUP: group, LABEL_NODE: node,
                               LABEL_COMPONENTS: ".".join(components)}
                if details.get("set"):
                    node_labels[LABEL_SET] = details["set"]
                settings = {**vm_common, "name": node, "size": target_group["size"], "labels": node_labels}
                settings.update((key, target_group[key]) for key in passed
                                if key != "size" and target_group.get(key) is not None)
                if image:
                    settings["image"] = image
                if gateway and node != gateway:
                    settings["gateway"] = gateway
                if spread and hosts:
                    host = located.get(node)
                    # one made again leaves a host without its template
                    if index in made and host and holding and host not in holding:
                        if host in on_host:
                            on_host[host] -= 1
                        host = None
                    if not host:
                        host = min(holding or hosts, key=lambda name: on_host[name])
                        on_host[host] += 1
                    settings["location"] = host
                    spread_nodes += 1
                elif spread:
                    grouped.append(settings)
                if volume:
                    data = node + DATA_VOLUME_SUFFIX
                    settings["volumes"] = [data]
                    wanted.append(Change(OP_CREATE, types.VOLUMES, data,
                                         {"name": data, "size_gb": volume, "location": spec["location"],
                                          "labels": node_labels},
                                         f"The data volume of {node}.", group, node))
                wanted.append(Change(OP_CREATE, types.VMS, node, settings, reason, group, node))
        if spread_nodes > len(hosts) > 0:
            not_applied.append(_not_applied("placement_group", prefix, (
                f"The {spread_nodes} nodes to spread share {len(hosts)} hosts: one host failing may stop several.")))
        if spreading and not offer.spread_by_location:
            wanted[spread_at:spread_at] = self._placement_groups(offer, prefix, labels, grouped, existing,
                                                                 not_applied)
        return wanted

    def _hosts_with(self, image: str, hosts: list, offered) -> list:
        """Those of the ``hosts`` that have a template of an ``image`` a component comes in."""
        found = {place for template in offered().get("images") or []
                 if str(template.get("name")).startswith(image) for place in template.get("locations") or []}
        return [host for host in hosts if host in found]

    def _image_download(self, image: str, hosts: list) -> Change:
        """The download of the template the Workbench comes in to the first
        of the ``hosts`` that may.

        Raises:
            DbaError: It cannot be downloaded: a node made again is not
                deleted then.
        """
        from dba_plugin.dba_core.lib.packages import layout, publishers, settings as package_settings

        def refused(why: str) -> DbaError:
            return DbaError(f"No host of the target has the template `{image}`, which the node with the Workbench is "
                            f"made from, and {why}. An administrator puts it in the template storage of one of them: "
                            "see `deploy/Proxmox` of mariadb-shell-workbench.")

        if not package_settings.read().downloads:
            raise refused("downloads are turned off in the package repository's settings")
        places = self.vendor.image_downloads()
        host = next((host for host in hosts if host in places), None)
        if host is None:
            raise refused(self.vendor.no_image_downloads)
        offer = publishers.image(image)
        if offer is None:
            raise refused("no release of mariadb-shell-workbench holds it yet")
        size = f", {layout.size_text(offer.size)}" if offer.size else ""
        return Change(OP_CREATE, IMAGE, offer.name, {
            "location": host, "storage": places[host], "name": offer.name, "url": offer.url, "sha256": offer.sha256},
            f"{host} downloads the template the node with the Workbench is made from{size}, from {offer.url}.")

    def _hosts(self, spec: dict, offered) -> list:
        """The locations - each a host - the target spreads its nodes over:
        its ``locations``, or every one the vendor offers."""
        if spec.get("locations"):
            return list(spec["locations"])
        return sorted(location["name"] for location in offered().get("locations") or []
                      if location.get("name"))

    def _placement_groups(self, offer, prefix: str, labels: dict, nodes: list, existing: dict,
                          not_applied: list) -> list:
        """The placement groups spreading the nodes, as the changes creating
        them; each node's settings get the group it is in.

        Where a vendor puts at most so many VMs in a placement group - the
        VM field ``placement_group``'s ``max_members`` - the nodes are
        spread over as many groups as they need: ``<prefix>``, then
        ``<prefix>-spread-2`` and on. A node stays in the group it is in,
        as the groups' ``servers`` tell, since moving it means stopping it;
        a new node takes the first group with room, in the order of the
        design's groups and indexes. A node removed leaves its place free
        once it is deleted - the VMs created come first, so not to a node
        created by the same deploy - and a group left with no nodes is
        deleted - all but the first. Nodes
        of different groups may share a host, which the plan says.

        Args:
            offer (_Offer): What the vendor offers.
            prefix (str): The deployment's name, ``<topology>-<target>``.
            labels (dict): The deployment's labels.
            nodes (list): The create settings of the nodes to spread, in order.
            existing (dict): The deployment's objects, by type.
            not_applied (list): Where the plan's notes go.
        """
        limit = offer.vm_fields["placement_group"].get("max_members") or math.inf

        def name(number):
            return prefix if number == 1 else f"{prefix}-spread-{number}"

        def number_of(group):
            found = re.fullmatch(re.escape(prefix) + r"(?:-spread-(\d+))?", str(group))
            return int(found.group(1) or 1) if found else None

        # a VM's listing does not tell its group: the groups' servers do
        vm_names = {vm["id"]: vm["name"] for vm in existing.get(types.VMS, [])}
        current = {vm_names[str(server)]: group["name"]
                   for group in existing.get(types.PLACEMENT_GROUPS, [])
                   for server in vendor_lib.current_value(group, "servers") or []
                   if str(server) in vm_names and number_of(group["name"])}
        # a node removed holds its place until the deploy deletes it, after
        # it creates the new nodes: a new node takes it at the next deploy
        taken = collections.Counter(current.values())
        members = collections.Counter()
        for settings in nodes:
            if settings["name"] in current:
                settings["placement_group"] = current[settings["name"]]
                members[settings["placement_group"]] += 1
        for settings in nodes:
            if "placement_group" not in settings:
                number = 1
                while taken[name(number)] >= limit:
                    number += 1
                settings["placement_group"] = name(number)
                members[name(number)] += 1
                taken[name(number)] += 1

        numbered = sorted({prefix} | members.keys(), key=number_of)
        if len(numbered) == 1:
            reason = "Runs the database nodes on different hosts."
        else:
            reason = (f"Runs up to {limit} of the database nodes on different hosts: {self.vendor.display_name} "
                      f"spreads at most {limit} VMs in a placement group.")
            not_applied.append(_not_applied("placement_group", prefix, (
                f"{self.vendor.display_name} spreads at most {limit} VMs in a placement group: the "
                f"{len(nodes)} nodes to spread are in the groups {quoted(numbered)}, and nodes of different "
                "groups may share a host.")))
        return [Change(OP_CREATE, types.PLACEMENT_GROUPS, group, {"name": group, "labels": labels}, reason)
                for group in numbered]

    def _ssh_keys(self, public_keys: dict, held_keys: list, prefix: str, labels: dict) -> tuple:
        """What a VM names as its SSH keys, and the keys to store for it.

        A key the project holds already is named as it is there - a vendor
        may refuse to store one key twice - and the others are stored for
        the deployment.
        """
        held = {}
        for obj in held_keys:
            material = key_material((obj.get("properties") or {}).get("public_key"))
            # a key of this deployment's wins over another's with the same material
            if material and (material not in held or obj["labels"].get(LABEL_DEPLOYMENT) == self.label):
                held[material] = obj
        names, stored, storing = [], [], {}
        for key_name, public_key in public_keys.items():
            material = key_material(public_key)
            obj = held.get(material)
            if obj is not None and obj["labels"].get(LABEL_DEPLOYMENT) != self.label:
                names.append(obj["name"])
                continue
            if material in storing:
                # the design names one key twice: it is stored once
                continue
            name = obj["name"] if obj is not None else f"{prefix}-{key_name}"
            storing[material] = name
            names.append(name)
            stored.append(Change(OP_CREATE, types.SSH_KEYS, name,
                                 {"name": name, "public_key": public_key, "labels": labels},
                                 f"The SSH key `{key_name}` of the design."))
        return names, stored

    @staticmethod
    def _indexes(group: str, prefix: str, count: int, have: list, remove_nodes) -> list:
        """The indexes a group's nodes have once the plan is applied.

        Nodes are removed by name where ``remove_nodes`` names them - exactly
        as many as the count went down by - else the highest indexes; new
        nodes take the lowest free indexes.
        """
        named = sorted(index for index in have if f"{prefix}-{index}" in remove_nodes)
        if named and len(have) - len(named) != count:
            raise DbaError(f"The group `{group}` goes from {len(have)} nodes to {count}: `remove_nodes` must name "
                           f"{max(len(have) - count, 0)} of them, not {len(named)}.")
        keep = [index for index in have if index not in named][:count]
        free = (index for index in range(1, count + len(have) + 1) if index not in have)
        while len(keep) < count:
            keep.append(next(free))
        return sorted(keep)

    @staticmethod
    def _diff(wanted: list, existing: dict, not_applied: list) -> list:
        """The changes that make what exists what the file asks for."""
        found = {(object_type, obj["name"]): obj for object_type, objects in existing.items() for obj in objects}
        changes, replaced = [], set()

        def change(item, op, settings, reason, obj):
            changes.append(replace(item, op=op, settings=settings, reason=reason, object_id=obj["id"]))

        for item in wanted:
            obj = found.get((item.object_type, item.name))
            if obj is None:
                if (item.object_type == types.VOLUMES and (types.VMS, item.node) in found
                        and item.node not in replaced):
                    # a volume added to a node that exists is attached to it at
                    # once, and goes where the VM is
                    settings = {key: value for key, value in item.settings.items() if key != "location"}
                    settings["vm"] = item.node
                    item = replace(item, settings=settings)
                changes.append(item)
                continue
            if item.object_type == types.VMS:
                size = vendor_lib.current_value(obj, "size")
                if size is not None and size != item.settings["size"]:
                    replaced.add(item.name)
                    change(item, OP_REPLACE, item.settings,
                           f"{item.name} is a {size} and the file asks for a {item.settings['size']}: it is "
                           "deleted and created again, its data volume kept.", obj)
                    continue
            if item.object_type == types.VOLUMES:
                size = vendor_lib.current_value(obj, "size_gb")
                if size is not None and size < item.settings["size_gb"]:
                    change(item, OP_RESIZE, {"size_gb": item.settings["size_gb"]},
                           f"{item.name} grows from {size} GB to {item.settings['size_gb']} GB.", obj)
                elif size is not None and size > item.settings["size_gb"]:
                    not_applied.append(_not_applied("volume", item.name, (
                        f"{item.name} has {size} GB and the file asks for {item.settings['size_gb']} GB: a volume "
                        "does not shrink.")))
            properties = obj.get("properties") or {}
            if item.object_type == types.FIREWALLS and not _same_rules(properties.get("rules"),
                                                                       item.settings["rules"]):
                change(item, OP_UPDATE, {"rules": item.settings["rules"]},
                       f"The rules of {item.name} follow the target's ssh_sources and network.", obj)
            if (item.object_type == types.VMS and "firewall_rules" in item.settings and "firewall_rules" in properties
                    and (properties["firewall_rules"] is None
                         or not _same_rules(properties["firewall_rules"], item.settings["firewall_rules"]))):
                change(item, OP_UPDATE, {"firewall_rules": item.settings["firewall_rules"]},
                       f"The firewall rules of {item.name} follow the target's ssh_sources and network.", obj)
            labels = item.settings["labels"]
            if {key: obj["labels"].get(key) for key in LABELS} != {key: labels.get(key) for key in LABELS}:
                kept = {key: value for key, value in obj["labels"].items() if key not in LABELS}
                change(item, OP_RELABEL, {"labels": {**kept, **labels}},
                       f"{item.name} is labelled with the design applied.", obj)

        names = {(item.object_type, item.name) for item in wanted}
        for object_type in reversed(ORDER):
            for obj in existing.get(object_type, []):
                if (object_type, obj["name"]) in names:
                    continue
                if object_type == types.VOLUMES:
                    not_applied.append(_not_applied("volume", obj["name"], (
                        f"{obj['name']} is kept with its data: a node it belonged to is gone, or its group has no "
                        "volume any more. dba.run_action's delete with delete_data deletes it.")))
                    continue
                changes.append(Change(OP_DELETE, object_type, obj["name"], {},
                                      f"The file no longer asks for {obj['name']}.",
                                      obj["labels"].get(LABEL_GROUP), obj["labels"].get(LABEL_NODE), obj["id"]))
        return changes

    # --- Applying a plan ----------------------------------------------------------------

    def apply(self, changes: list, task) -> None:
        """Makes the changes of a plan, and waits for the VMs created to be
        ready. Safe to repeat: what a create would make and exists is
        skipped, what a delete would delete and is gone too.

        The order is the one the vendor needs: the objects a VM names first,
        a VM replaced deleted before it is created again, deletions of VMs
        before those of what they named. The changes of one step - the VMs
        to create, the objects of one type to delete - are made side by side.

        Args:
            changes (list): The plan's changes.
            task: The task the work runs in: its messages report each change.

        Raises:
            DbaError: A vendor refused a change; what was done stays done,
                and applying the plan again completes it.
        """
        existing, _ = self._listing()
        names = {(t, obj["name"]) for t, objects in existing.items() for obj in objects}
        by_id = {(t, obj["id"]): obj for t, objects in existing.items() for obj in objects}
        created = []

        def wait_for_created():
            while created:
                obj = created.pop(0)
                operations.wait_ready(task, self.vendor, types.VMS, f"The VM {obj['name']}", obj,
                                      operations.CREATE_TIMEOUT)

        # first, so that no node is deleted whose image does not come
        for change in changes:
            if change.object_type == IMAGE:
                task.message(change.reason)
                self.vendor.download_image(change.settings)
        changes = sorted((change for change in changes if change.object_type != IMAGE), key=self._step)
        for step_key, step in itertools.groupby(changes, key=self._step):
            if step_key == _BEHIND_GATEWAY:
                wait_for_created()   # the gateway: the VMs behind it are given its address
            # the changes of one object - a firewall's rules and its labels,
            # a volume's size and its labels - are made one after the other:
            # a vendor refuses a change to an object another one still works on
            per_object = {}
            for change in step:
                current = by_id.get((change.object_type, change.object_id))
                if change.op in (OP_CREATE, OP_REPLACE) and current is None:
                    # exists already: created by an earlier run of the same plan
                    if (change.object_type, change.name) in names:
                        continue
                elif current is None:
                    continue  # gone already
                verb = {OP_CREATE: "Creating", OP_REPLACE: "Replacing", OP_DELETE: "Deleting"}.get(
                    change.op, "Changing")
                task.message(f"{verb} the {singular(change.object_type)} {change.name}."
                             + (f" {change.reason}" if change.op in _CHANGES_IN_PLACE else ""))
                key = (change.object_type, change.object_id or change.name)
                per_object.setdefault(key, []).append((change, current))
            work = [functools.partial(self._apply_all, pending) for pending in per_object.values()]
            created += [obj for obj in vendor_lib.parallel(*work) if obj and obj["object_type"] == types.VMS]
        wait_for_created()

    def _apply_all(self, pending: list) -> Optional[dict]:
        """Makes the changes of one object in turn; returns the object one created."""
        created = None
        for change, current in pending:
            created = self._apply_one(change, current) or created
        return created

    def _apply_one(self, change: Change, current: Optional[dict]) -> Optional[dict]:
        """Makes one change; returns the object it created."""
        if change.op in (OP_DELETE, OP_REPLACE) and current is not None:
            self.vendor.delete_found(change.object_type, current)
        if change.op in (OP_CREATE, OP_REPLACE):
            return self.vendor.create_object(change.object_type, self._with_host_key(change))
        if change.op in _CHANGES_IN_PLACE:
            self.vendor.update_found(change.object_type, current, change.settings)
        return None

    def _with_host_key(self, change: Change) -> dict:
        """The create settings of a change; a VM's with a host key pair made
        for it in its cloud-init user data, its public key handed to the
        login's ``made`` first. The private key lives in these settings
        only, which go to the vendor and are dropped."""
        settings = change.settings
        made = self.login.made if self.login is not None else None
        if change.object_type != types.VMS or not settings.get("user_data") or made is None:
            return settings
        pair = host_keys.new_pair()
        made(change.name, pair.public)
        return {**settings, "user_data": with_host_key(settings["user_data"], pair)}

    @staticmethod
    def _step(change: Change) -> tuple:
        """Where a change goes in the order :meth:`apply` makes them in."""
        position = ORDER.index(change.object_type) if change.object_type in ORDER else len(ORDER)
        if change.op == OP_DELETE:
            return (3, -position)
        if change.op in _CHANGES_IN_PLACE:
            return (2, position)
        return _BEHIND_GATEWAY if change.settings.get("gateway") else (0, position)

    # --- Deleting a deployment -----------------------------------------------------------

    def destroy(self, task, *, keep_volumes: bool = True, last: Optional[str] = None) -> list:
        """Deletes every object carrying the deployment's label: the VMs
        first, the network last, the objects of one type side by side - but
        the VM of the node ``last``, the one holding the deployment's lock,
        after the other VMs, so that the lock outlasts their deletion and
        no one else starts on the deployment meanwhile; and a private
        network's gateway after that one, whose session goes through it. Kept volumes keep
        their labels, so that a later deploy of the target takes them again
        and a later destroy without ``keep_volumes`` deletes them.

        Returns:
            list: The names of the volumes kept.

        Raises:
            DbaError: A vendor refused a deletion; destroying again goes on.
        """
        existing = self.resources()
        for object_type in reversed(ORDER):
            if object_type == types.VOLUMES and keep_volumes:
                continue
            objects = existing.get(object_type, [])

            def turn(obj, vms=object_type == types.VMS):
                if vms and _is_gateway(obj["labels"]):
                    return 2
                return 1 if vms and last is not None and obj.get("node") == last else 0

            for _, group in itertools.groupby(sorted(objects, key=turn), key=turn):
                batch = list(group)
                for obj in batch:
                    task.message(f"Deleting the {singular(object_type)} {obj['name']}.")
                vendor_lib.parallel(*[functools.partial(self._delete, object_type, obj) for obj in batch])
        return [obj["name"] for obj in existing.get(types.VOLUMES, [])] if keep_volumes else []

    def _delete(self, object_type: str, obj: dict) -> None:
        try:
            self.vendor.delete_found(object_type, obj)
        except vendor_lib.ObjectNotFound:
            pass


class ServerInstall:
    """How a provisioner's nodes change the server release a database
    member runs: what the upgrade action asks of them, so that the engine
    knows no VM and no container. Every method is safe to repeat."""

    def installed(self, access: NodeAccess) -> Optional[str]:
        """The release the member's server runs from; None where it has none."""
        raise NotImplementedError

    def outdated(self, access: NodeAccess) -> bool:
        """Whether the member runs an older build of its release than the
        provisioner makes of it now, which the upgrade takes it to as to a
        new release; none where a release has one build."""
        return False

    def stage(self, access: NodeAccess, release: str, task) -> bool:
        """Makes a release ready beside the server, which goes on running;
        whether anything was done."""
        raise NotImplementedError

    def switch(self, access: NodeAccess, release: str) -> bool:
        """Points the member's stopped server at a staged release, which its
        next start runs; whether it ran another one."""
        raise NotImplementedError


class VmServerInstall(ServerInstall):
    """On a VM: one folder per release, ``current`` pointing at the one the
    unit runs (:mod:`.vm_install`)."""

    def installed(self, access: NodeAccess) -> Optional[str]:
        from dba_plugin.dba_core.lib import vm_install

        return vm_install.installed_release(access)

    def stage(self, access: NodeAccess, release: str, task) -> bool:
        from dba_plugin.dba_core.lib import vm_install

        return vm_install.stage_release(access, release, task=task)

    def switch(self, access: NodeAccess, release: str) -> bool:
        from dba_plugin.dba_core.lib import vm_install

        return vm_install.switch_release(access, release)


class ToolClient:
    """Where a client tool runs apart from the set's servers, so that it
    takes nothing from them: sysbench for the benchmark action (:mod:`.cluster.
    benchmark`), the shell for the backup action (:mod:`.cluster.backup`)."""

    def prepare(self, task) -> bool:
        """Makes the client ready; whether anything was done."""
        raise NotImplementedError

    def run(self, near: NodeAccess, argv: list, *, stdin: bytes, timeout: float, files: dict) -> tuple:
        """Runs a command in the client, on the network of the member
        ``near``, in a working directory holding ``files`` (name -> bytes,
        readable by the client only); its exit code, stdout and stderr.

        Raises:
            DbaError: It could not be run, or did not end in time.
        """
        raise NotImplementedError
