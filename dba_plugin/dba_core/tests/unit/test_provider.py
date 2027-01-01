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

"""Tests for the provisioner, against a vendor that keeps its objects in
memory (:mod:`..fake_cloud`)."""

# cSpell:ignore mysqlsh MariaDB garbd

import json
from dataclasses import replace

import pytest

from dba_plugin.dba_core.lib import debian, os_updates, provider as provider_lib
from dba_plugin.dba_core.lib.access import host_keys
from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.access.ssh import AuthenticationFailed, HostKeyChanged, SshAccess
from dba_plugin.dba_core.lib.general import DbaError, NotOffered
from dba_plugin.dba_core.lib.provider import NodeProvider
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests.fake_cloud import FakeTask, fake_vendor, shop, ssh_key
from dba_plugin.vendor_hetzner.vendor import Hetzner
from dba_plugin.vendor_upcloud.vendor import UpCloud

DEPLOYMENT = "dp-4c1f09ab"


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
    assert plan.changes[5].as_dict() == {"op": "create", "what": "vm", "name": "shop-test-db-1", "billed": True,
                                         "group": "db", "node": "shop-test-db-1", "price_hint": "cx32",
                                         "reason": "A node of the group `db`."}
    assert plan.changes[4].as_dict()["what"] == "volume" and "price_hint" not in plan.changes[4].as_dict()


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


def _cloud_config(user_data: str) -> dict:
    assert user_data.startswith("#cloud-config\n")
    return json.loads(user_data[len("#cloud-config\n"):])


def test_a_vm_created_gets_a_host_key_made_for_it_in_its_user_data():
    vendor = fake_vendor()
    made = []

    def keep(node, public_key):
        assert not any(settings["name"] == node for _, settings in vendor.created), "kept before the node gets it"
        made.append((node, public_key))

    provider = NodeProvider(vendor, DEPLOYMENT, provider_lib.Login(public_keys=(ssh_key(),), made=keep))
    plan = provider.plan(shop(), "test")
    assert all("ssh_keys" not in _cloud_config(c.settings["user_data"]) for c in plan.changes
               if c.object_type == "vms"), "a plan holds no host key"
    provider.apply(plan.changes, FakeTask())
    vms = {settings["name"]: _cloud_config(settings["user_data"]) for object_type, settings in vendor.created
           if object_type == "vms"}
    assert sorted(vms) == sorted(node for node, _ in made)
    for node, public_key in made:
        assert vms[node]["ssh_keys"]["ed25519_public"] == public_key and vms[node]["ssh_deletekeys"] is True
        assert vms[node]["ssh_keys"]["ed25519_private"].startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
        assert vms[node]["users"][1]["ssh_authorized_keys"] == [ssh_key()]
    assert len({key for _, key in made}) == len(made), "each node its own"

    vendor.created.clear()
    NodeProvider(vendor, DEPLOYMENT).apply(plan.changes, FakeTask())
    assert vendor.created == [], "nothing is made for a VM that exists"


def test_the_user_data_with_a_host_key_stays_small():
    # Hetzner takes 32 KiB of user data; UpCloud documents no limit we rely on
    keys = [ssh_key(comment=f"user{n}@example.com", fill=n) for n in range(10)]
    user_data = provider_lib.with_host_key(provider_lib.cloud_config(keys), host_keys.new_pair())
    assert len(user_data.encode()) < 4096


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


def test_new_ssh_sources_update_the_rules_each_vm_holds():
    vendor = fake_vendor(firewalls=False, firewall_rules=True)
    provider = deployed(vendor)
    document = shop()
    document["targets"]["test"]["ssh_sources"] = ["203.0.113.0/28"]
    plan = provider.plan(document, "test")
    updates = [c for c in plan.changes if c.op == "update"]
    assert [c.name for c in updates] == ["shop-test-db-1", "shop-test-db-2", "shop-test-mgmt-1", "shop-test-proxy-1"]
    assert updates[0].settings == {"firewall_rules": provider_lib.firewall_rules(document["targets"]["test"])}
    assert updates[0].as_dict() == {
        "op": "update", "what": "vm", "name": "shop-test-db-1", "billed": False, "group": "db",
        "node": "shop-test-db-1", "reason": "The firewall rules of shop-test-db-1 follow the target's ssh_sources "
                                            "and network."}
    assert not plan.billed, "new rules cost nothing"
    provider.apply(plan.changes, FakeTask())
    rules = {obj["name"]: obj["properties"]["firewall_rules"] for obj in vendor.objects["vms"].values()}
    assert {r[0]["source_ips"][0] for r in rules.values()} == {"203.0.113.0/28"}
    assert provider.plan(document, "test").changes == []


def test_rules_the_vendor_cannot_read_as_a_firewalls_are_replaced():
    vendor = fake_vendor(firewalls=False, firewall_rules=True)
    provider = deployed(vendor)
    db1 = next(obj for obj in vendor.objects["vms"].values() if obj["name"] == "shop-test-db-1")
    db1["properties"]["firewall_rules"] = None
    assert [(c.op, c.name) for c in provider.plan(shop(), "test").changes] == [("update", "shop-test-db-1")]
    # the same rules, spelled otherwise, are the same
    db1["properties"]["firewall_rules"] = [
        {**rule, "source_ips": [ip.replace("/32", "") for ip in rule["source_ips"]]}
        for rule in reversed(provider_lib.firewall_rules(shop()["targets"]["test"]))]
    assert provider.plan(shop(), "test").changes == []


def test_a_vendor_that_cannot_change_a_vms_rules_says_so_in_the_plan():
    vendor = fake_vendor(firewalls=False, firewall_rules=True, rules_updatable=False)
    provider = deployed(vendor)
    document = shop()
    document["targets"]["test"]["ssh_sources"] = ["203.0.113.0/28"]
    plan = provider.plan(document, "test")
    assert "update" not in {c.op for c in plan.changes}
    assert [entry["what"] for entry in plan.not_applied] == ["firewall"]
    assert "reach only the nodes created from now on" in plan.not_applied[0]["message"]


def groups_of(vendor) -> dict:
    """The VMs of each placement group, by name."""
    names = {int(vm["id"]): vm["name"] for vm in vendor.objects["vms"].values()}
    return {group["name"]: sorted(names[server] for server in group["properties"]["servers"])
            for group in vendor.objects["placement_groups"].values()}


def test_nodes_beyond_what_a_placement_group_holds_go_into_more_groups():
    vendor = fake_vendor(spread_limit=2)
    document = shop()
    document["design"]["groups"]["db"]["count"] = 4
    plan = NodeProvider(vendor, DEPLOYMENT).plan(document, "test")
    assert [c.name for c in plan.changes if c.object_type == "placement_groups"] == [
        "shop-test", "shop-test-spread-2", "shop-test-spread-3"]
    assert ops(plan)[:5] == [("create", "networking", "shop-test"), ("create", "firewalls", "shop-test"),
                             ("create", "placement_groups", "shop-test"),
                             ("create", "placement_groups", "shop-test-spread-2"),
                             ("create", "placement_groups", "shop-test-spread-3")]
    assert "spreads at most 2 VMs in a placement group" in plan.changes[2].reason
    [note] = plan.not_applied
    assert note["what"] == "placement_group" and "nodes of different groups may share a host" in note["message"]
    assert "the 5 nodes to spread are in the groups `shop-test`, `shop-test-spread-2`, `shop-test-spread-3`" \
        in note["message"]
    provider = deployed(vendor, document)
    assert groups_of(vendor) == {"shop-test": ["shop-test-db-1", "shop-test-db-2"],
                                 "shop-test-spread-2": ["shop-test-db-3", "shop-test-db-4"],
                                 "shop-test-spread-3": ["shop-test-mgmt-1"]}
    assert [c for c in provider.plan(document, "test").changes] == []


def test_a_node_stays_in_its_placement_group_and_a_new_one_takes_a_free_place():
    vendor = fake_vendor(spread_limit=2)
    document = shop()
    document["design"]["groups"]["db"]["count"] = 4
    provider = deployed(vendor, document)
    # db-1 goes: its place is free, and no node moves into it
    document["design"]["groups"]["db"]["count"] = 3
    plan = provider.plan(document, "test", remove_nodes=["shop-test-db-1"])
    assert [c for c in ops(plan) if c[0] != "relabel"] == [("delete", "vms", "shop-test-db-1")]
    provider.apply(plan.changes, FakeTask())
    assert groups_of(vendor)["shop-test"] == ["shop-test-db-2"]
    # two new nodes take the first free places
    document["design"]["groups"]["db"]["count"] = 5
    plan = provider.plan(document, "test")
    vms = {c.name: c.settings["placement_group"] for c in plan.changes if c.op == "create" and c.object_type == "vms"}
    assert vms == {"shop-test-db-1": "shop-test", "shop-test-db-5": "shop-test-spread-3"}
    provider.apply(plan.changes, FakeTask())
    assert groups_of(vendor)["shop-test-spread-3"] == ["shop-test-db-5", "shop-test-mgmt-1"]
    # a new size replaces a node in its own group
    document["targets"]["test"]["groups"]["db"]["size"] = "cx42"
    plan = provider.plan(document, "test")
    assert {c.settings["placement_group"] for c in plan.changes if c.name == "shop-test-db-3"} == {
        "shop-test-spread-2"}
    provider.apply(plan.changes, FakeTask())
    assert groups_of(vendor)["shop-test-spread-2"] == ["shop-test-db-3", "shop-test-db-4"]


def test_a_node_removed_holds_its_placement_group_place_until_the_deploy_deleted_it():
    vendor = fake_vendor(spread_limit=2)
    document = shop()
    document["design"]["groups"]["db"]["count"] = 4
    provider = deployed(vendor, document)
    # db-1 goes and a node comes in one deploy: the VMs are created before
    # db-1 is deleted, so the new node cannot take its place
    document["design"]["groups"]["db"]["count"] = 3
    document["design"]["groups"]["more"] = {**document["design"]["groups"]["db"], "count": 1}
    document["targets"]["test"]["groups"]["more"] = {"size": "cx32"}
    plan = provider.plan(document, "test", remove_nodes=["shop-test-db-1"])
    [(name, group)] = [(c.name, c.settings["placement_group"]) for c in plan.changes
                       if c.op == "create" and c.object_type == "vms"]
    assert group == "shop-test-spread-3"
    provider.apply(plan.changes, FakeTask())
    assert groups_of(vendor)["shop-test"] == ["shop-test-db-2"]
    assert name in groups_of(vendor)["shop-test-spread-3"]


def test_a_placement_group_left_without_nodes_is_deleted_but_the_first():
    vendor = fake_vendor(spread_limit=2)
    document = shop()
    document["design"]["groups"]["db"]["count"] = 4
    provider = deployed(vendor, document)
    document["design"]["groups"]["db"]["count"] = 2
    plan = provider.plan(document, "test")
    assert [c for c in ops(plan) if c[0] == "delete" and c[1] == "placement_groups"] == [
        ("delete", "placement_groups", "shop-test-spread-2")]
    provider.apply(plan.changes, FakeTask())
    assert groups_of(vendor) == {"shop-test": ["shop-test-db-1", "shop-test-db-2"],
                                 "shop-test-spread-3": ["shop-test-mgmt-1"]}


def test_hetzner_says_how_many_servers_a_placement_group_holds():
    assert Hetzner.fields("vms")["placement_group"]["max_members"] == 10
    assert "max_members" not in UpCloud.fields("vms")["placement_group"]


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


def test_node_access_is_ssh_as_the_admin_user(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_test").write_text("private")
    (tmp_path / ".ssh" / "id_test.pub").write_text(ssh_key() + " anna@laptop\n")
    provider = deployed(fake_vendor())
    node = provider.nodes()[0]
    access = provider.access(node, public_keys=[ssh_key()], host_key="SHA256:kept")
    assert isinstance(access, SshAccess)
    assert (access.user, access.address, access.host_key) == ("dba", node["public_address"], "SHA256:kept")
    assert access.key_file == str(tmp_path / ".ssh" / "id_test")
    assert access.bootstrap_user is None, "cloud-init creates the admin user"


def test_node_access_logs_in_as_the_login_says_and_hands_back_new_host_keys():
    kept = []
    login = provider_lib.Login(public_keys=(ssh_key(),), jump={"host": "192.0.2.1", "port": 22, "user": "root"},
                               host_keys={"shop-test-db-1": "SHA256:kept"},
                               jump_host_keys={"192.0.2.1:22": "SHA256:jump"},
                               keep=lambda node, host, key: kept.append((node, host, key)))
    provider = NodeProvider(fake_vendor(), DEPLOYMENT, login)
    assert "node_access" in provider.capabilities(), "the design's keys log in"
    deployed(provider.vendor)
    first, second = provider.nodes()[:2]
    access = provider.access(first)
    assert access.host_key == "SHA256:kept" and access.public_keys == [ssh_key()]
    assert access.jump == {"host": "192.0.2.1", "port": 22, "user": "root", "host_key": "SHA256:jump"}
    other = provider.access(second)
    assert other.host_key is None, "accepted on first contact"
    other._kept(None, "SHA256:new")
    assert kept == [(second["name"], None, "SHA256:new")]
    assert "node_access" not in NodeProvider(fake_vendor(), DEPLOYMENT, provider_lib.Login()).capabilities(), \
        "without a key of the design nothing logs in"


class _Answering:
    """Node access that lets in or not, counting its tries."""

    def __init__(self, node, refusals=0, error=None):
        self.node, self.refusals, self.error, self.tries, self.closed = node, refusals, error, 0, False

    def connect(self):
        self.tries += 1
        if self.tries <= self.refusals:
            raise self.error
        return "SHA256:node"

    def close(self):
        self.closed = True


def test_a_new_vm_is_waited_for_until_it_lets_node_access_in():
    task = FakeTask()
    access = _Answering({"name": "shop-test-db-1"}, refusals=2, error=AuthenticationFailed("no user dba yet"))
    assert NodeProvider._wait_for_access(access, task) is False and access.tries == 3 and task.slept == 2
    gone = _Answering({"name": "shop-test-db-1"}, refusals=1000, error=NodeUnreachable("no route"))
    with pytest.raises(DbaError, match="did not let node access in within 300 seconds: no route"):
        NodeProvider._wait_for_access(gone, task)
    changed = _Answering({"name": "shop-test-db-1"}, refusals=1, error=HostKeyChanged("another key"))
    with pytest.raises(HostKeyChanged):
        NodeProvider._wait_for_access(changed, task)
    assert changed.tries == 1, "a changed host key is never waited out"


def test_the_node_lock_is_on_the_first_node_that_lets_node_access_in(monkeypatch):
    provider = NodeProvider(fake_vendor(), DEPLOYMENT, provider_lib.Login(public_keys=(ssh_key(),)))
    deployed(provider.vendor)
    nodes = provider.nodes()
    tried = []

    def access(node, **kwargs):
        tried.append(node["name"])
        return _Answering(node, refusals=1 if node["name"] == "shop-test-mgmt-1" else 0,
                          error=NodeUnreachable("down"))
    monkeypatch.setattr(provider, "access", access)
    lock = provider.node_lock(nodes, ["main"])
    assert tried == ["shop-test-mgmt-1", "shop-test-db-1"], "monitoring's group first, then the set's"
    assert lock.node_name == "shop-test-db-1"
    for node in nodes:
        node["state"] = "starting"
    assert provider.node_lock(nodes, ["main"]) is None, "no ready node: the store keeps the lock"
    assert NodeProvider(fake_vendor(), DEPLOYMENT).node_lock(nodes, ["main"]) is None, "no node access"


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


def test_destroy_deletes_the_vm_holding_the_lock_after_the_other_vms():
    vendor = fake_vendor()
    provider = deployed(vendor)
    holder = provider.nodes()[0]["name"]
    provider.destroy(FakeTask(), last=holder)
    vms = [name for t, name in vendor.deleted if t == "vms"]
    assert len(vms) == 4 and vms[-1] == holder, "the lock outlasts the deletion of the other VMs"
    assert [t for t, _ in vendor.deleted][:4] == ["vms"] * 4


def test_node_access_on_a_vendor_with_user_data_can_replace_the_key_made_for_the_node():
    made = []
    login = provider_lib.Login(public_keys=(ssh_key(),), host_keys={"shop-test-db-1": "SHA256:made"},
                               made=lambda node, key: made.append((node, key)))
    provider = NodeProvider(fake_vendor(), DEPLOYMENT, login)
    deployed(provider.vendor)
    access = provider.access(provider.nodes()[0])
    assert access.bootstrap_user is None, "cloud-init makes the admin user"
    access._on_host_key_made("ssh-ed25519 AAAA")
    assert made == [("shop-test-db-1", "ssh-ed25519 AAAA")], "a replaced key reaches the file through the login"
    plain = NodeProvider(fake_vendor(), DEPLOYMENT, provider_lib.Login(public_keys=(ssh_key(),)))
    deployed(plain.vendor)
    assert plain.access(plain.nodes()[0])._on_host_key_made is None, "outside a deploy nothing is replaced"


@pytest.fixture(autouse=True)
def archives(monkeypatch):
    """The Debian archive each node was pointed at, by name."""
    used = {}
    monkeypatch.setattr(debian, "use_archive", lambda access, source: used.update({access.node["name"]: source}))
    return used


@pytest.fixture(autouse=True)
def updating(monkeypatch):
    """The node each node's security updates wait for, by name; `off` where they were ended."""
    told = {}
    monkeypatch.setattr(os_updates, "set_up", lambda access, first, *, task=None: told.update(
        {access.node["name"]: first and first["name"]}))
    monkeypatch.setattr(os_updates, "remove", lambda access: told.update({access.node["name"]: "off"}))
    return told


@pytest.mark.parametrize("wanted", [True, False])
def test_prepare_has_every_node_that_answers_install_security_updates(monkeypatch, updating, wanted):
    from dba_plugin.dba_core.lib.access.fake import FakeNodes, fake_node
    from dba_plugin.dba_core.lib.cluster import engine

    nodes = FakeNodes([*(fake_node(f"db-{i}", group="db", index=i, set="main", private_address=f"10.0.0.{i}/24")
                         for i in (1, 2, 3)), fake_node("mgmt-1", group="mgmt", index=1, components=["monitoring"])])
    provider = NodeProvider(fake_vendor(), DEPLOYMENT, provider_lib.Login(os_updates=wanted))
    assert provider._keep_updated(FakeTask(), engine.Stages(FakeTask()), {"main": {"kind": "galera"}},
                                  engine.Nodes(nodes.nodes, nodes.access), {"db-2"}) == []
    assert updating == ({"db-1": "db-3", "db-3": "db-3", "mgmt-1": None} if wanted
                        else {"db-1": "off", "db-3": "off", "mgmt-1": "off"})


def test_a_node_that_cannot_be_kept_updated_does_not_fail_the_deploy(monkeypatch):
    from dba_plugin.dba_core.lib.access.fake import FakeNodes, fake_node
    from dba_plugin.dba_core.lib.cluster import engine

    def set_up(access, first, *, task=None):
        raise DbaError("No archive.")
    monkeypatch.setattr(os_updates, "set_up", set_up)
    nodes = FakeNodes([fake_node("mgmt-1", group="mgmt", index=1, components=["monitoring"])])
    failed = NodeProvider(fake_vendor(), DEPLOYMENT)._keep_updated(
        FakeTask(), engine.Stages(FakeTask()), {}, engine.Nodes(nodes.nodes, nodes.access), set())
    assert failed == [{"what": "os_updates", "name": "mgmt-1", "message": (
        "No archive. `mgmt-1` does not update itself until a later deploy succeeds with this.")}]


def test_prepare_lets_every_node_in_and_replaces_its_exposed_host_key_also_where_nothing_is_installed(monkeypatch):
    from dba_plugin.dba_core.lib.access.fake import FakeNodes, fake_node
    from dba_plugin.dba_core.lib.cluster import engine

    nodes = FakeNodes([fake_node("shop-test-mgmt-1", group="mgmt", index=1, components=["monitoring"]),
                       fake_node("shop-test-proxy-1", group="proxy", index=1, components=["maxscale"])])
    waited, replaced = [], []
    monkeypatch.setattr(NodeProvider, "_wait_for_access",
                        staticmethod(lambda access, task: waited.append(access.node["name"]) or False))
    monkeypatch.setattr(NodeProvider, "_replace_exposed_host_key",
                        staticmethod(lambda access: replaced.append(access.node["name"]) or True))
    stages = engine.Stages(FakeTask())
    assert NodeProvider(fake_vendor(), DEPLOYMENT).prepare(FakeTask(), stages, {}, engine.Nodes(
        nodes.nodes, nodes.access)) == []
    assert waited == replaced == ["shop-test-mgmt-1", "shop-test-proxy-1"]
    assert [s["name"] for s in stages.records if s["status"] == "succeeded"] == [
        "Replace the host key shop-test-mgmt-1 got in its user data",
        "Replace the host key shop-test-proxy-1 got in its user data"]


def test_prepare_waits_for_the_nodes_it_made_and_passes_over_another_that_does_not_answer(monkeypatch):
    from dba_plugin.dba_core.lib.access.fake import FakeNodes, fake_node
    from dba_plugin.dba_core.lib.cluster import engine

    nodes = FakeNodes([fake_node("shop-test-mgmt-1", group="mgmt", index=1, components=["monitoring"]),
                       fake_node("shop-test-proxy-1", group="proxy", index=1, components=["maxscale"])])
    def unreachable():
        raise NodeUnreachable("no route")
    nodes["shop-test-proxy-1"].connect = unreachable
    waited = []
    monkeypatch.setattr(NodeProvider, "_wait_for_access",
                        staticmethod(lambda access, task: waited.append(access.node["name"]) or False))
    monkeypatch.setattr(NodeProvider, "_replace_exposed_host_key", staticmethod(lambda access: False))
    not_applied = NodeProvider(fake_vendor(), DEPLOYMENT).prepare(
        FakeTask(), engine.Stages(FakeTask()), {}, engine.Nodes(nodes.nodes, nodes.access), {"shop-test-mgmt-1"})
    assert waited == ["shop-test-mgmt-1"], "only the node the deploy made is waited for"
    assert not_applied == [{"what": "node", "name": "shop-test-proxy-1", "message": (
        "`shop-test-proxy-1` does not answer: nothing was installed on it. A later deploy does it once it answers.")}]


def test_prepare_waits_for_the_members_it_made_and_passes_over_another_that_does_not_answer(monkeypatch):
    from dba_plugin.dba_core.lib import vm_install
    from dba_plugin.dba_core.lib.access.fake import FakeNodes, fake_node
    from dba_plugin.dba_core.lib.cluster import engine

    nodes = FakeNodes([fake_node(f"shop-test-db-{i}", group="db", index=i, set="main") for i in (1, 2)])

    def unreachable():
        raise NodeUnreachable("no route")
    nodes["shop-test-db-2"].connect = unreachable
    nodes["shop-test-db-1"].stub("service", component="garbd", action="status", answer="missing")
    waited, installed = [], []
    monkeypatch.setattr(NodeProvider, "_wait_for_access",
                        staticmethod(lambda access, task: waited.append(access.node["name"]) or False))
    monkeypatch.setattr(NodeProvider, "_replace_exposed_host_key", staticmethod(lambda access: False))
    monkeypatch.setattr(vm_install, "set_release", lambda version, accesses: [a.node["name"] for a in accesses])
    monkeypatch.setattr(vm_install, "ensure_server",
                        lambda access, release, task=None: installed.append((access.node["name"], release)) or (True, None))
    not_applied = NodeProvider(fake_vendor(), DEPLOYMENT).prepare(
        FakeTask(), engine.Stages(FakeTask()), {"main": {"kind": "galera", "version": "11.8"}},
        engine.Nodes(nodes.nodes, nodes.access), {"shop-test-db-1"})
    assert waited == ["shop-test-db-1"], "only the member the deploy made is waited for"
    assert installed == [("shop-test-db-1", ["shop-test-db-1"])], "the release is chosen and installed without it"
    assert not_applied == [{"what": "node", "name": "shop-test-db-2", "message": (
        "`shop-test-db-2` does not answer: nothing was installed on it. A later deploy does it once it answers.")}]


@pytest.mark.parametrize("state, at_boot, stopped", [("missing", True, None), ("running", True, True),
                                                     ("failed", True, True), ("stopped", True, False),
                                                     ("stopped", False, None)])
def test_prepare_stops_the_arbitrator_of_a_node_that_became_a_database_member(monkeypatch, state, at_boot, stopped):
    # both listen on Galera's port, so the member's server could not start beside it
    from dba_plugin.dba_core.lib import vm_install
    from dba_plugin.dba_core.lib.access.fake import FakeNodes, fake_node
    from dba_plugin.dba_core.lib.cluster import engine

    nodes = FakeNodes([fake_node("shop-test-arb-1", group="arb", index=1, set="main")])
    access, calls = nodes["shop-test-arb-1"], []
    access.stub("service", component="garbd", answer=lambda call: calls.append(call["action"]) or state)
    if not at_boot:
        access.not_at_boot.add("garbd")
    monkeypatch.setattr(NodeProvider, "_wait_for_access", staticmethod(lambda access, task: False))
    monkeypatch.setattr(NodeProvider, "_replace_exposed_host_key", staticmethod(lambda access: False))
    monkeypatch.setattr(vm_install, "set_release", lambda version, accesses: version)
    monkeypatch.setattr(vm_install, "ensure_server",
                        lambda access, release, task=None: calls.append("install") or (True, None))
    stages = engine.Stages(FakeTask())
    NodeProvider(fake_vendor(), DEPLOYMENT).prepare(
        FakeTask(), stages, {"main": {"kind": "galera", "version": "11.8"}}, engine.Nodes(nodes.nodes, nodes.access))
    assert calls == ["status", *(["stop"] if stopped else []), "install"]
    done = [s["name"] for s in stages.records if s["status"] == "succeeded"]
    assert ("Stop the arbitrator shop-test-arb-1 ran before" in done) is (stopped is not None)
    assert state == "missing" or "garbd" in access.not_at_boot


def test_prepare_replaces_a_host_key_only_on_node_access_that_can():
    class Replacing:
        def replace_exposed_host_key(self):
            return True

    assert NodeProvider._replace_exposed_host_key(Replacing()) is True
    assert NodeProvider._replace_exposed_host_key(_Answering({"name": "shop-test-db-1"})) is False, \
        "node access without SSH has no host key"


# --- A private network behind a gateway ----------------------------------------------------


def _behind_gateway():
    """A login that keeps what it is told, and a provider whose nodes are a gateway and one behind it."""
    network = {"dba_private_network": "dbanet"}
    gateway = {"name": "gw-1", "labels": network, "public_address": "192.0.2.5", "private_address": "10.240.0.1",
               "group": "mgmt", "index": 1, "state": "ready", "set": None, "components": ["monitoring"]}
    node = {"name": "db-1", "labels": {**network, "dba_gateway": "gw-1"}, "public_address": None,
            "private_address": "10.240.0.2", "group": "db", "index": 1, "state": "ready", "set": "main",
            "components": ["mariadb"]}
    kept = []
    login = provider_lib.Login(public_keys=(ssh_key(),), host_keys={"gw-1": "SHA256:gw"},
                               keep=lambda *key: kept.append(key))
    provider = NodeProvider(fake_vendor(), DEPLOYMENT, login)
    provider._gateways = {"gw-1": gateway}
    return provider, gateway, node, kept


def test_a_node_on_a_private_network_is_reached_through_its_gateway():
    provider, gateway, node, kept = _behind_gateway()
    access = provider.access(node)
    assert access.address == "10.240.0.2"
    assert access.jump == {"node": "gw-1", "host": "192.0.2.5", "port": 22, "user": "dba", "host_key": "SHA256:gw"}
    # the gateway's host key is kept as the node's it is, not as a jump host's
    access._on_host_key("192.0.2.5:22", "SHA256:a")
    access._on_host_key(None, "SHA256:b")
    assert kept == [("gw-1", None, "SHA256:a"), ("db-1", None, "SHA256:b")]
    own = provider.access(gateway)
    assert (own.address, own.port, own.jump, own.host_key) == ("192.0.2.5", 22, None, "SHA256:gw")


def test_a_jump_host_is_where_the_gateway_is_reached():
    provider, gateway, node, _ = _behind_gateway()
    provider.login = provider_lib.Login(public_keys=(ssh_key(),), jump={"host": "127.0.0.1", "port": 2201})
    own, access = provider.access(gateway), provider.access(node)
    assert (own.address, own.port, own.jump) == ("127.0.0.1", 2201, None)
    assert (access.jump["host"], access.jump["port"]) == ("127.0.0.1", 2201)


def test_a_node_whose_gateway_is_gone_is_unreachable():
    provider, _, node, _ = _behind_gateway()
    provider._gateways = {}
    with pytest.raises(NodeUnreachable, match="through the gateway `gw-1`, which is not there"):
        provider.access(node).connect()


def test_a_deployment_whose_gateway_is_gone_can_still_be_read():
    from dba_plugin.dba_core.lib.cluster import engine

    provider, _, node, _ = _behind_gateway()
    provider._gateways = {}
    with engine.Nodes([node], provider.access) as nodes:
        readings = engine.read({"main": {"kind": "async"}}, nodes)
    assert readings["components"] == {"db-1/mariadb": "unknown"}


def test_the_lock_is_on_no_node_behind_a_gateway_to_avoid(monkeypatch):
    provider, gateway, node, _ = _behind_gateway()
    tried = []

    def access(node):
        tried.append(node["name"])
        raise NodeUnreachable("no")
    monkeypatch.setattr(provider, "access", access)
    assert provider.node_lock([gateway, node], ["main"], avoid={"gw-1"}) is None and tried == []
    assert provider.node_lock([gateway, node], ["main"]) is None and tried == ["gw-1"], "nor asked for behind a silent one"


def test_the_gateway_is_created_before_and_deleted_after_the_nodes_behind_it(monkeypatch):
    done = []

    class Vendor:
        display_name = "Lab"

        def create_object(self, object_type, settings):
            done.append(("create", settings["name"]))
            return {"object_type": object_type, "name": settings["name"]}

        def delete_found(self, object_type, obj):
            done.append(("delete", obj["name"]))

    provider = NodeProvider(Vendor(), DEPLOYMENT)
    monkeypatch.setattr(provider, "_listing", lambda: ({}, []))
    monkeypatch.setattr(provider_lib.operations, "wait_ready",
                        lambda task, vendor, object_type, what, obj, timeout: done.append(("ready", obj["name"])))
    provider.apply([provider_lib.Change("create", "vms", name, {"name": name, **more}, "")
                    for name, more in (("db-1", {"gateway": "gw-1"}), ("gw-1", {}))], FakeTask())
    assert done == [("create", "gw-1"), ("ready", "gw-1"), ("create", "db-1"), ("ready", "db-1")]

    done.clear()
    network = {"dba_private_network": "dbanet"}
    behind = {**network, "dba_gateway": "gw-1"}
    monkeypatch.setattr(provider, "resources", lambda: {"vms": [
        {"name": "gw-1", "node": "gw-1", "labels": network}, {"name": "db-1", "node": "db-1", "labels": behind},
        {"name": "db-2", "node": "db-2", "labels": behind}]})
    provider.destroy(FakeTask(), last="db-1")
    assert done == [("delete", "db-2"), ("delete", "db-1"), ("delete", "gw-1")]


def test_a_changed_host_key_behind_a_gateway_names_both_nodes():
    """Either may be the one to forget: forget_host_keys knows both by their node names."""
    provider, _, node, _ = _behind_gateway()
    access = provider.access(node)

    def changed(options):
        error = RuntimeError("the host key changed")
        error.code = 54603
        raise error
    access._open_session = changed
    with pytest.raises(HostKeyChanged, match="node `db-1` .*through the node `gw-1`"):
        access.connect()


def test_a_node_without_an_address_is_unreachable_from_the_first_call():
    provider, _, node, _ = _behind_gateway()
    access = provider.access({**node, "labels": {}, "private_address": None})
    with pytest.raises(NodeUnreachable, match="`db-1` has no address yet"):
        access.connect()


@pytest.mark.parametrize("mirror", [None, "http://mirror.example.com"])
def test_only_the_gateway_needs_to_reach_debians_archive(mirror):
    provider, gateway, node, _ = _behind_gateway()
    provider.login = replace(provider.login, debian_mirror=mirror)
    there, behind = provider.access(gateway), provider.access(node)
    assert there.debian == (mirror or debian.ARCHIVE) and behind.debian == "http://10.240.0.1:8480"
    assert there.repository is behind.repository is provider.access(node).repository, "one for all of them"


def test_the_nodes_behind_a_silent_gateway_are_not_waited_for():
    from dba_plugin.dba_core.lib.cluster import engine

    provider, gateway, node, _ = _behind_gateway()
    tried = []

    class Silent:
        def __init__(self, node):
            self.node = node

        def connect(self):
            tried.append(self.node["name"])
            raise NodeUnreachable("no")

        def close(self):
            pass

    with engine.Nodes([node, gateway], Silent) as nodes:
        left = provider.prepare(FakeTask(), engine.Stages(FakeTask()), {}, nodes, new=set())
    assert tried == ["gw-1"] and [entry["name"] for entry in left] == ["gw-1", "db-1"]
