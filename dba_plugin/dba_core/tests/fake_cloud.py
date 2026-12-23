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

"""A cloud vendor that keeps its objects in memory, for the provisioner's tests
and those of the tools on top of it.

The fake vendor is a real :class:`Vendor`: settings are checked, labels
filtered and projects applied by the contract's own code, and only the
per-type methods are the fake's. What it supports is chosen per test, so the
provider is seen to read a vendor's offer from its types and fields alone.
The Hetzner and UpCloud requests behind those methods are tested in each
vendor's own tests.
"""

# cSpell:ignore mysqlsh MariaDB garbd

import base64
import copy
import struct

from dba_plugin.dba_core.lib import object_types as types, vendor as v
from dba_plugin.dba_core.lib import settings_fields as sf
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.vendor_hetzner.vendor import Hetzner


def ssh_key(comment="anna@example.com", fill=0) -> str:
    """A public key of the right shape: its blob starts with its type."""
    blob = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + bytes([fill]) * 32
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} {comment}"


def shop(vendor="hetzner") -> dict:
    """A Galera topology with database nodes on volumes, a management node and a proxy."""
    document = doc_lib.new_document("shop", "11.8")
    design = document["design"]
    design["groups"]["db"]["count"] = 2
    design["groups"]["mgmt"] = {"components": ["monitoring", "garbd"], "count": 1, "set": "main"}
    design["groups"]["proxy"] = {"components": ["rest_daemon"], "count": 1}
    design["ssh_keys"] = {"anna": ssh_key()}
    document["targets"]["test"] = {
        "vendor": vendor, "project": "shop-test", "location": "fsn1",
        "network": "10.20.0.0/24", "ssh_sources": ["203.0.113.4/32"],
        "groups": {"db": {"size": "cx32", "volume": 40}, "mgmt": {"size": "cx22"}, "proxy": {"size": "cx22"}},
    }
    return document


def fake_vendor(firewalls=True, firewall_rules=False, spread=True, key_store=True, volumes=True,
                pending_polls=0, name="hetzner", rules_updatable=True, spread_limit=None):
    """A vendor keeping its objects in memory, supporting what it is told to.

    A VM's own ``firewall_rules`` are reported by its status, and changed
    where ``rules_updatable``. A placement group lists its VMs' ids in
    ``servers``, and holds at most ``spread_limit`` of them."""
    supported = [types.NETWORKING, types.VMS]
    supported += [types.FIREWALLS] if firewalls else []
    supported += [types.PLACEMENT_GROUPS] if spread else []
    supported += [types.SSH_KEYS] if key_store else []
    supported += [types.VOLUMES] if volumes else []

    # the standardized VM fields, without those the vendor is told not to have
    left_out = {key for key, offered in (("firewalls", firewalls), ("firewall_rules", firewall_rules),
                                         ("placement_group", spread), ("volumes", volumes)) if not offered}
    vm_supported = tuple(key for key in sf.FIELDS[types.VMS] if key not in left_out)

    def lister(object_type):
        return lambda self: [copy.deepcopy(obj) for obj in self.objects[object_type].values()]

    def creator(object_type):
        def create(self, settings):
            settings = self.check_create_settings(object_type, settings)
            self.created.append((object_type, settings))
            self.ids += 1
            properties = {}
            status = v.STATUS_ACTIVE
            if object_type == types.VMS:
                status = "starting" if pending_polls else "running"
                properties = {"size": settings["size"], "ipv4": f"198.51.100.{self.ids}",
                              "private_ips": [f"10.20.0.{self.ids}"], "settings": settings}
                if firewall_rules:
                    properties["firewall_rules"] = copy.deepcopy(settings.get("firewall_rules") or [])
                if settings.get("placement_group"):
                    [group] = [g for g in self.objects[types.PLACEMENT_GROUPS].values()
                               if g["name"] == settings["placement_group"]]
                    if spread_limit and len(group["properties"]["servers"]) >= spread_limit:
                        raise DbaError(f"The placement group {group['name']} is full.")
                    group["properties"]["servers"].append(int(self.ids))
            elif object_type == types.VOLUMES:
                properties = {"size_gb": settings["size_gb"], "server": settings.get("vm")}
            elif object_type == types.FIREWALLS:
                properties = {"rules": settings["rules"]}
            elif object_type == types.SSH_KEYS:
                properties = {"public_key": settings["public_key"]}
            elif object_type == types.PLACEMENT_GROUPS:
                properties = {"servers": []}
            obj = v.make_object(object_type, self.ids, settings["name"], status, settings.get("location"),
                                settings["labels"], None, None, **properties)
            self.objects[object_type][obj["id"]] = obj
            return copy.deepcopy(obj)
        return create

    def updater(object_type):
        def update(self, obj, settings):
            self.updated.append((object_type, obj["name"], settings))
            stored = self.objects[object_type][obj["id"]]
            if "labels" in settings:
                stored["labels"] = dict(settings["labels"])
            for key in ("size_gb", "rules", "firewall_rules"):
                if key in settings:
                    stored["properties"][key] = settings[key]
            return copy.deepcopy(stored)
        return update

    def deleter(object_type):
        def delete(self, obj):
            self.deleted.append((object_type, obj["name"]))
            del self.objects[object_type][obj["id"]]
            for group in self.objects.get(types.PLACEMENT_GROUPS, {}).values():
                if object_type == types.VMS and int(obj["id"]) in group["properties"]["servers"]:
                    group["properties"]["servers"].remove(int(obj["id"]))
            if object_type == types.VMS:
                # a VM's volumes are kept, detached
                for volume in self.objects.get(types.VOLUMES, {}).values():
                    if volume["properties"].get("server") == obj["name"]:
                        volume["properties"]["server"] = None
            return {"status": "deleted"}
        return delete

    def status_vms(self, obj):
        self.polls += 1
        stored = self.objects[types.VMS].get(obj["id"])
        if stored is None:
            raise v.ObjectNotFound(f"There is no VM {obj['id']}.")
        if self.polls > pending_polls:
            stored.update(status="running", state=v.STATE_READY)
        return copy.deepcopy(stored)

    namespace = {
        "name": name,
        "display_name": "Fake Cloud",
        "native_projects": True,
        "settings_fields": {
            **{object_type: {"labels": {"is_updatable": True}} for object_type in supported},
            types.VMS: {"labels": {"is_updatable": True},
                        **({"firewall_rules": {"is_updatable": True}} if rules_updatable else {}),
                        **({"placement_group": {"max_members": spread_limit}} if spread_limit else {})},
            types.VOLUMES: {"labels": {"is_updatable": True},
                            "size_gb": {"is_updatable": True, "grows_only": True}},
            types.FIREWALLS: {"labels": {"is_updatable": True}, "rules": {"is_updatable": True}},
        },
        "create_settings": {types.VMS: {"supported": vm_supported}},
        "_status_vms": status_vms,
        # the fake's VMs have Hetzner's address properties
        "_addresses_vms": staticmethod(Hetzner._addresses_vms),
    }
    for object_type in supported:
        namespace[f"_list_{object_type}"] = lister(object_type)
        namespace[f"_create_{object_type}"] = creator(object_type)
        namespace[f"_update_{object_type}"] = updater(object_type)
        namespace[f"_delete_{object_type}"] = deleter(object_type)

    def init(self):
        v.Vendor.__init__(self, api_key="fake-key", project="shop-test")
        self.objects = {object_type: {} for object_type in supported}
        self.created, self.updated, self.deleted = [], [], []
        self.ids = 0
        self.polls = 0

    namespace["__init__"] = init
    return type("FakeCloud", (v.Vendor,), namespace)()


class FakeTask:
    """What a task offers the provisioner: messages and sleeping."""

    def __init__(self):
        self.messages = []
        self.slept = 0

    def message(self, text, level="info"):
        self.messages.append(text)

    def sleep(self, seconds):
        self.slept += 1

    def stage_started(self, *args, **kwargs):
        pass

    def stage_finished(self, *args, **kwargs):
        pass
