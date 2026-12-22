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

"""Tests for the provisioner, against a vendor that keeps its objects in memory.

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

import pytest

from dba_plugin.dba_core.lib import object_types as types, vendor as v
from dba_plugin.dba_core.lib import settings_fields as sf
from dba_plugin.dba_core.lib.general import DbaError, NotOffered
from dba_plugin.dba_core.lib.provider import NodeProvider
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.vendor_hetzner.vendor import Hetzner
from dba_plugin.vendor_upcloud.vendor import UpCloud

DEPLOYMENT = "dp-4c1f09ab"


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
                pending_polls=0, name="hetzner"):
    """A vendor keeping its objects in memory, supporting what it is told to."""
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
            elif object_type == types.VOLUMES:
                properties = {"size_gb": settings["size_gb"], "server": settings.get("vm")}
            elif object_type == types.FIREWALLS:
                properties = {"rules": settings["rules"]}
            elif object_type == types.SSH_KEYS:
                properties = {"public_key": settings["public_key"]}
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
            for key in ("size_gb", "rules"):
                if key in settings:
                    stored["properties"][key] = settings[key]
            return copy.deepcopy(stored)
        return update

    def deleter(object_type):
        def delete(self, obj):
            self.deleted.append((object_type, obj["name"]))
            del self.objects[object_type][obj["id"]]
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
            types.VMS: {"labels": {"is_updatable": True}},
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


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    from dba_plugin.dba_core.lib import operations
    monkeypatch.setattr(operations, "POLL_INTERVAL", 0)


def ops(plan) -> list:
    return [(change.op, change.object_type, change.name) for change in plan.changes]


def deployed(vendor, document=None, target="test"):
    """A provider over the vendor, with the document's target applied."""
    provider = NodeProvider(vendor, DEPLOYMENT)
    provider.apply(provider.plan(document or shop(), target).changes, FakeTask())
    vendor.created.clear()
    return provider


# --- What a vendor offers ----------------------------------------------------------------


def test_the_capabilities_are_read_from_the_types_and_fields_a_vendor_offers():
    everything = {"firewalls", "host_spreading", "volumes", "ssh_key_store"}
    assert NodeProvider(fake_vendor(), DEPLOYMENT).capabilities() == everything
    assert NodeProvider(fake_vendor(firewalls=False, firewall_rules=True, key_store=False),
                        DEPLOYMENT).capabilities() == {"firewalls", "host_spreading", "volumes"}
    assert NodeProvider(fake_vendor(firewalls=False, spread=False), DEPLOYMENT).capabilities() == {
        "volumes", "ssh_key_store"}
    # the real vendors, asked nothing over the network
    assert NodeProvider(Hetzner(api_key="x"), DEPLOYMENT).capabilities() == everything
    assert NodeProvider(UpCloud(api_key="x"), DEPLOYMENT).capabilities() == {
        "firewalls", "host_spreading", "volumes"}


def test_a_vendor_without_vms_cannot_host_nodes():
    from dba_plugin.vendor_mariadb_cloud.vendor import MariadbCloud
    with pytest.raises(NotOffered, match="creates no VMs"):
        NodeProvider(MariadbCloud(api_key="x"), DEPLOYMENT).capabilities()


def test_a_deployment_needs_its_id():
    with pytest.raises(DbaError, match="needs its id"):
        NodeProvider(fake_vendor(), "")


# --- The first plan ------------------------------------------------------------------------


def test_the_first_plan_creates_everything_in_the_order_the_vendor_needs():
    plan = NodeProvider(fake_vendor(), DEPLOYMENT).plan(shop(), "test")
    assert ops(plan) == [
        ("create", "networking", "shop-test"),
        ("create", "firewalls", "shop-test"),
        ("create", "placement_groups", "shop-test"),
        ("create", "ssh_keys", "shop-test-anna"),
        ("create", "volumes", "shop-test-db-1-data"),
        ("create", "vms", "shop-test-db-1"),
        ("create", "volumes", "shop-test-db-2-data"),
        ("create", "vms", "shop-test-db-2"),
        ("create", "vms", "shop-test-mgmt-1"),
        ("create", "vms", "shop-test-proxy-1"),
    ]
    assert plan.billed and plan.not_applied == []
    assert [c.billed for c in plan.changes][:4] == [False] * 4, "networks, firewalls, groups and keys cost nothing"
    assert plan.changes[5].as_dict() == {"op": "create", "what": "vms", "name": "shop-test-db-1", "billed": True,
                                         "group": "db", "node": "shop-test-db-1",
                                         "reason": "A node of the group `db`."}


def test_a_node_is_created_with_everything_it_names_and_labelled():
    plan = NodeProvider(fake_vendor(), DEPLOYMENT).plan(shop(), "test")
    vms = {c.name: c.settings for c in plan.changes if c.object_type == "vms"}
    db = vms["shop-test-db-1"]
    assert {key: value for key, value in db.items() if key != "user_data"} == {
        "name": "shop-test-db-1", "size": "cx32", "location": "fsn1", "image": "debian-13",
        "networks": ["shop-test"], "firewalls": ["shop-test"], "placement_group": "shop-test",
        "ssh_keys": ["shop-test-anna"], "volumes": ["shop-test-db-1-data"],
        "labels": {"dba_deployment": DEPLOYMENT, "dba_topology": "shop", "dba_target": "test",
                   "dba_design": doc_lib.design_revision(shop(), "test"), "dba_project": "shop-test",
                   "dba_group": "db", "dba_node": "shop-test-db-1", "dba_components": "mariadb",
                   "dba_set": "main"},
    }
    assert db["user_data"].startswith("#cloud-config\n")
    assert '"name": "dba"' in db["user_data"] and ssh_key() in db["user_data"]
    # the monitoring node shares the database nodes' hosts spread; the proxy does not
    assert vms["shop-test-mgmt-1"]["placement_group"] == "shop-test"
    assert "placement_group" not in vms["shop-test-proxy-1"]
    assert "dba_set" not in vms["shop-test-proxy-1"]["labels"]
    assert vms["shop-test-mgmt-1"]["labels"]["dba_components"] == "monitoring.garbd"


def test_the_firewall_lets_in_ssh_and_https_from_the_sources_and_the_private_network():
    plan = NodeProvider(fake_vendor(), DEPLOYMENT).plan(shop(), "test")
    [firewall] = [c for c in plan.changes if c.object_type == "firewalls"]
    assert firewall.settings["rules"] == [
        {"direction": "in", "protocol": "tcp", "port": "22", "source_ips": ["203.0.113.4/32"], "description": "SSH"},
        {"direction": "in", "protocol": "tcp", "port": "443", "source_ips": ["203.0.113.4/32"],
         "description": "HTTPS"},
        {"direction": "in", "protocol": "tcp", "port": "1-65535", "source_ips": ["10.20.0.0/24"],
         "description": "The private network"},
        {"direction": "in", "protocol": "udp", "port": "1-65535", "source_ips": ["10.20.0.0/24"],
         "description": "The private network"},
        {"direction": "in", "protocol": "icmp", "source_ips": ["10.20.0.0/24"], "description": "The private network"},
    ]


def test_a_vendor_without_firewall_objects_gets_each_vm_its_own_rules_and_the_public_keys():
    vendor = fake_vendor(firewalls=False, firewall_rules=True, key_store=False)
    plan = NodeProvider(vendor, DEPLOYMENT).plan(shop(), "test")
    assert "firewalls" not in {c.object_type for c in plan.changes}
    assert "ssh_keys" not in {c.object_type for c in plan.changes}
    vm = next(c.settings for c in plan.changes if c.object_type == "vms")
    assert vm["ssh_keys"] == [ssh_key()]
    assert len(vm["firewall_rules"]) == 5 and "firewalls" not in vm


def test_what_a_vendor_cannot_do_is_said_in_the_plan():
    plan = NodeProvider(fake_vendor(firewalls=False, spread=False, volumes=False), DEPLOYMENT).plan(shop(), "test")
    assert {c.object_type for c in plan.changes} == {"networking", "ssh_keys", "vms"}
    assert [(entry["what"], entry["name"]) for entry in plan.not_applied] == [
        ("firewall", "shop-test"), ("placement_group", "shop-test"), ("volume", "shop-test-db")]
    assert "every port they listen on is reachable" in plan.not_applied[0]["message"]
    vm = next(c.settings for c in plan.changes if c.object_type == "vms")
    assert not {"volumes", "placement_group", "firewalls"} & set(vm)


def test_a_key_the_project_holds_already_is_named_and_never_stored_twice():
    vendor = fake_vendor()
    vendor.create_object("ssh_keys", {"name": "anna-laptop", "public_key": ssh_key(comment="other")})
    vendor.created.clear()
    provider = deployed(vendor)
    assert "ssh_keys" not in {t for t, _ in vendor.created}
    assert {tuple(obj["properties"]["settings"]["ssh_keys"]) for obj in vendor.objects["vms"].values()} == {
        ("anna-laptop",)}
    # not the deployment's: neither its resources nor deleted with it
    assert "ssh_keys" not in provider.resources()
    provider.destroy(FakeTask(), keep_volumes=False)
    assert [obj["name"] for obj in vendor.objects["ssh_keys"].values()] == ["anna-laptop"]


def test_a_key_the_design_names_twice_is_stored_once():
    vendor = fake_vendor()
    document = shop()
    document["design"]["ssh_keys"]["ops"] = ssh_key(comment="ops@example.com")
    deployed(vendor, document)
    assert [obj["name"] for obj in vendor.objects["ssh_keys"].values()] == ["shop-test-anna"]
    assert {tuple(obj["properties"]["settings"]["ssh_keys"]) for obj in vendor.objects["vms"].values()} == {
        ("shop-test-anna",)}


# --- Plans of a deployment that exists ----------------------------------------------------


def test_applying_a_plan_again_changes_nothing():
    vendor = fake_vendor()
    provider = deployed(vendor)
    plan = provider.plan(shop(), "test")
    assert plan.changes == [] and plan.not_applied == []
    provider.apply(provider.plan(shop(), "test").changes, FakeTask())
    assert vendor.created == []


def test_apply_skips_what_an_earlier_run_of_the_same_plan_created():
    vendor = fake_vendor()
    provider = NodeProvider(vendor, DEPLOYMENT)
    plan = provider.plan(shop(), "test")
    provider.apply(plan.changes[:6], FakeTask())  # a run that failed after the first VM
    provider.apply(plan.changes, FakeTask())
    assert sorted(obj["name"] for obj in vendor.objects["vms"].values()) == [
        "shop-test-db-1", "shop-test-db-2", "shop-test-mgmt-1", "shop-test-proxy-1"]


def test_apply_waits_until_the_vms_created_are_ready():
    vendor = fake_vendor(pending_polls=2)
    task = FakeTask()
    provider = NodeProvider(vendor, DEPLOYMENT)
    provider.apply(provider.plan(shop(), "test").changes, task)
    assert task.slept == 2
    assert "Creating the vm shop-test-db-1." in task.messages
    assert "The VM shop-test-db-1 is running." in task.messages
    assert all(obj["state"] == "ready" for obj in vendor.objects["vms"].values())


def test_a_bigger_count_takes_the_lowest_free_index():
    vendor = fake_vendor()
    provider = deployed(vendor)
    document = shop()
    document["design"]["groups"]["db"]["count"] = 3
    provider.apply(provider.plan(document, "test").changes, FakeTask())
    document["design"]["groups"]["db"]["count"] = 2
    provider.apply(provider.plan(document, "test", remove_nodes=["shop-test-db-2"]).changes, FakeTask())
    assert sorted(n["name"] for n in provider.nodes() if n["group"] == "db") == ["shop-test-db-1", "shop-test-db-3"]
    document["design"]["groups"]["db"]["count"] = 3
    created = [(c.object_type, c.name) for c in provider.plan(document, "test").changes if c.op == "create"]
    assert created == [("vms", "shop-test-db-2")], "the free index 2, on its kept volume"


def test_a_smaller_count_removes_the_highest_index_or_the_nodes_named():
    vendor = fake_vendor()
    document = shop()
    document["design"]["groups"]["db"]["count"] = 3
    provider = deployed(vendor, document)
    document["design"]["groups"]["db"]["count"] = 2
    plan = provider.plan(document, "test")
    assert [change for change in ops(plan) if change[0] == "delete"] == [("delete", "vms", "shop-test-db-3")]
    assert plan.not_applied[0]["name"] == "shop-test-db-3-data"
    assert "is kept with its data" in plan.not_applied[0]["message"]

    plan = provider.plan(document, "test", remove_nodes=["shop-test-db-1"])
    assert [change for change in ops(plan) if change[0] == "delete"] == [("delete", "vms", "shop-test-db-1")]
    with pytest.raises(DbaError, match="goes from 3 nodes to 2: `remove_nodes` must name 1 of them, not 2"):
        provider.plan(document, "test", remove_nodes=["shop-test-db-1", "shop-test-db-2"])
    with pytest.raises(DbaError, match="`remove_nodes` names `shop-test-db-9`"):
        provider.plan(document, "test", remove_nodes=["shop-test-db-9"])


def test_a_new_size_replaces_the_vm_and_keeps_its_volume():
    vendor = fake_vendor()
    provider = deployed(vendor)
    document = shop()
    document["targets"]["test"]["groups"]["db"]["size"] = "cx42"
    plan = provider.plan(document, "test")
    replaced = [c for c in plan.changes if c.op == "replace"]
    assert [c.name for c in replaced] == ["shop-test-db-1", "shop-test-db-2"]
    assert "is a cx32 and the file asks for a cx42" in replaced[0].reason
    volume_ids = set(vendor.objects["volumes"])
    provider.apply(plan.changes, FakeTask())
    assert set(vendor.objects["volumes"]) == volume_ids
    sizes = {obj["name"]: obj["properties"]["size"] for obj in vendor.objects["vms"].values()}
    assert sizes["shop-test-db-1"] == "cx42" and len(sizes) == 4
    # a second run finds the new VMs and replaces nothing again
    vendor.created.clear()
    provider.apply(plan.changes, FakeTask())
    assert [t for t, _ in vendor.created] == []


def test_a_volume_grows_and_never_shrinks():
    vendor = fake_vendor()
    provider = deployed(vendor)
    document = shop()
    document["targets"]["test"]["groups"]["db"]["volume"] = 80
    plan = provider.plan(document, "test")
    assert [(c.op, c.name, c.settings) for c in plan.changes if c.op == "resize"] == [
        ("resize", "shop-test-db-1-data", {"size_gb": 80}), ("resize", "shop-test-db-2-data", {"size_gb": 80})]
    provider.apply(plan.changes, FakeTask())
    document["targets"]["test"]["groups"]["db"]["volume"] = 20
    plan = provider.plan(document, "test")
    assert "resize" not in {c.op for c in plan.changes}
    assert "a volume does not shrink" in plan.not_applied[0]["message"]


def test_a_volume_added_to_a_group_is_attached_to_its_nodes():
    vendor = fake_vendor()
    provider = deployed(vendor)
    document = shop()
    document["targets"]["test"]["groups"]["mgmt"]["volume"] = 10
    [change] = [c for c in provider.plan(document, "test").changes if c.op == "create"]
    assert change.settings["vm"] == "shop-test-mgmt-1" and "location" not in change.settings


def test_new_ssh_sources_update_the_firewall_rules():
    vendor = fake_vendor()
    provider = deployed(vendor)
    document = shop()
    document["targets"]["test"]["ssh_sources"] = ["203.0.113.0/28"]
    plan = provider.plan(document, "test")
    [update] = [c for c in plan.changes if c.op == "update"]
    assert update.object_type == "firewalls"
    assert update.settings["rules"][0]["source_ips"] == ["203.0.113.0/28"]
    # the firewall's rules and labels change one after the other, and both stick
    assert [c.op for c in plan.changes if c.object_type == "firewalls"] == ["update", "relabel"]
    provider.apply(plan.changes, FakeTask())
    assert [(t, name) for t, name, _ in vendor.updated if t == "firewalls"] == [
        ("firewalls", "shop-test"), ("firewalls", "shop-test")]
    assert provider.plan(document, "test").changes == []


def test_a_design_change_relabels_what_exists():
    vendor = fake_vendor()
    provider = deployed(vendor)
    document = shop()
    document["design"]["groups"]["proxy"]["components"] = ["rest_daemon", "agent"]
    plan = provider.plan(document, "test")
    assert {c.op for c in plan.changes} == {"relabel"}, "a new design revision is stamped on everything"
    proxy = next(c for c in plan.changes if c.name == "shop-test-proxy-1")
    assert proxy.settings["labels"]["dba_components"] == "rest_daemon.agent"
    assert not proxy.billed
    provider.apply(plan.changes, FakeTask())
    assert provider.plan(document, "test").changes == []


def test_a_relabel_keeps_the_labels_that_are_not_the_provisioners():
    vendor = fake_vendor()
    provider = deployed(vendor)
    network = next(iter(vendor.objects["networking"].values()))
    network["labels"]["owner"] = "anna"
    document = shop()
    document["design"]["groups"]["db"]["components"] = ["mariadb", "rest_daemon"]
    change = next(c for c in provider.plan(document, "test").changes if c.object_type == "networking")
    assert change.settings["labels"]["owner"] == "anna"


def test_a_removed_group_and_key_are_deleted_and_their_volumes_kept():
    vendor = fake_vendor()
    provider = deployed(vendor)
    document = shop()
    del document["design"]["groups"]["proxy"]
    del document["targets"]["test"]["groups"]["proxy"]
    document["design"]["ssh_keys"] = {"ben": ssh_key("ben@example.com", fill=1)}
    plan = provider.plan(document, "test")
    assert [c for c in ops(plan) if c[0] in ("create", "delete")] == [
        ("create", "ssh_keys", "shop-test-ben"),
        ("delete", "vms", "shop-test-proxy-1"),
        ("delete", "ssh_keys", "shop-test-anna"),
    ]
    provider.apply(plan.changes, FakeTask())
    assert vendor.deleted == [("vms", "shop-test-proxy-1"), ("ssh_keys", "shop-test-anna")], \
        "a VM is deleted before what it names"


# --- What the plan refuses ---------------------------------------------------------------


def test_a_target_that_cannot_be_deployed_is_refused():
    document = shop()
    del document["targets"]["test"]["location"]
    provider = NodeProvider(fake_vendor(), DEPLOYMENT)
    with pytest.raises(DbaError, match="The target `test` cannot be deployed:"):
        provider.plan(document, "test")
    with pytest.raises(DbaError, match="has no target `prod`"):
        provider.plan(shop(), "prod")
    with pytest.raises(DbaError, match="is on `hetzner`, not on `upcloud`"):
        NodeProvider(fake_vendor(name="upcloud"), DEPLOYMENT).plan(shop(), "test")


# --- Nodes, resources and deleting ----------------------------------------------------------


def test_the_nodes_are_found_by_label_with_their_addresses():
    vendor = fake_vendor()
    provider = deployed(vendor)
    nodes = provider.nodes()
    assert [node["name"] for node in nodes] == [
        "shop-test-db-1", "shop-test-db-2", "shop-test-mgmt-1", "shop-test-proxy-1"]
    db = nodes[0]
    assert {key: db[key] for key in ("group", "index", "set", "components", "state")} == {
        "group": "db", "index": 1, "set": "main", "components": ["mariadb"], "state": "ready"}
    assert db["public_address"].startswith("198.51.100.") and db["private_address"].startswith("10.20.0.")
    assert nodes[3]["set"] is None
    # another deployment's nodes are not these
    assert NodeProvider(vendor, "dp-00000000").nodes() == []


def test_the_resources_are_grouped_by_type_with_their_node():
    provider = deployed(fake_vendor())
    resources = provider.resources()
    assert list(resources) == ["networking", "firewalls", "placement_groups", "ssh_keys", "volumes", "vms"]
    assert resources["volumes"][0]["node"] == "shop-test-db-1"
    assert resources["networking"][0]["node"] is None


def test_node_access_comes_later():
    provider = deployed(fake_vendor())
    with pytest.raises(NotOffered, match="node access comes with the topology engine"):
        provider.access(provider.nodes()[0])


def test_destroy_keeps_the_data_volumes_and_a_later_deploy_takes_them_again():
    vendor = fake_vendor()
    provider = deployed(vendor)
    task = FakeTask()
    provider.destroy(task)
    assert list(provider.resources()) == ["volumes"]
    assert [t for t, _ in vendor.deleted][:4] == ["vms"] * 4 and vendor.deleted[-1] == ("networking", "shop-test")
    assert "Deleting the placement group shop-test." in task.messages

    plan = provider.plan(shop(), "test")
    assert "volumes" not in {c.object_type for c in plan.changes if c.op == "create"}
    provider.apply(plan.changes, FakeTask())
    provider.destroy(FakeTask(), keep_volumes=False)
    assert provider.resources() == {}
