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

"""Tests for the topology project file: reading, writing, hashing and validation."""

# cSpell:ignore mysqlsh MariaDB garbd nginx maxscale

import base64
import copy
import json
import os
import struct

import pytest

from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.lib.topology.validation import deployable, pointer, ssh_key_problem, validate

UUID = "3f2b8c1e-9d4a-4b6e-8f0a-1c2d3e4f5a6b"


def ssh_key(key_type="ssh-ed25519", comment="anna@example.com") -> str:
    """A public key of the right shape: its blob starts with its type."""
    name = key_type.encode()
    blob = struct.pack(">I", len(name)) + name + struct.pack(">I", 32) + bytes(32)
    return f"{key_type} {base64.b64encode(blob).decode()} {comment}"


def shop() -> dict:
    """A deployable Galera topology with a container and a Hetzner target."""
    document = doc_lib.new_document("shop", "11.8")
    design = document["design"]
    design["groups"]["db"]["components"] = ["mariadb", "rest_daemon", "agent"]
    design["groups"]["mgmt"] = {"components": ["monitoring", "workbench", "garbd"], "count": 1, "set": "main"}
    design["groups"]["db"]["count"] = 2
    design["groups"]["proxy"] = {"components": ["nginx", "agent"], "count": 1}
    design["components"] = {"agent": {"collectors": ["node", "mariadb"], "interval": 60},
                            "nginx": {"certificate": "self_signed"}}
    design["ssh_keys"] = {"anna": ssh_key()}
    document["targets"]["test"] = {
        "vendor": "hetzner", "project": "shop-test", "location": "fsn1",
        "network": "10.20.0.0/24", "ssh_sources": ["203.0.113.4/32"],
        "groups": {"db": {"size": "cx32", "volume": 40}, "mgmt": {"size": "cx22"}, "proxy": {"size": "cx22"}},
    }
    return document


def check(document, **options) -> list:
    """Validates with everything available and the key registered, unless told otherwise."""
    options.setdefault("available_kinds", cat.KINDS)
    options.setdefault("available_components", cat.COMPONENTS)
    options.setdefault("download_key", True)
    return validate(document, **options)


def codes(findings) -> list:
    return sorted(f["code"] for f in findings)


def only(findings, code) -> dict:
    found = [f for f in findings if f["code"] == code]
    assert len(found) == 1, findings
    return found[0]


# --- the document ----------------------------------------------------------------


def test_new_document_is_valid_and_deployable_locally():
    document = doc_lib.new_document("shop", "11.8")
    findings = check(document)
    assert findings == []
    assert deployable(findings, "local")
    assert document["format"] == doc_lib.FORMAT
    assert document["targets"] == {"local": {"vendor": "container"}}


def test_full_example_is_valid():
    assert check(shop()) == []


def test_save_and_load_round_trip(tmp_path):
    path = os.path.join(tmp_path, doc_lib.file_name("shop"))
    document = shop()
    written = doc_lib.save(path, document)
    assert written == doc_lib.document_hash(document)
    assert doc_lib.load(path) == document
    text = open(path, encoding="utf-8").read()
    assert text.endswith("\n") and text.startswith('{\n  "deployments"')
    assert [name for name in os.listdir(tmp_path)] == ["shop.topology.json"]


def test_load_refuses_what_is_no_topology(tmp_path):
    path = os.path.join(tmp_path, "x.topology.json")
    with pytest.raises(doc_lib.TopologyFileError, match="There is no topology file"):
        doc_lib.load(path)
    with open(path, "w", encoding="utf-8") as f:
        f.write("{ not json")
    with pytest.raises(doc_lib.TopologyFileError, match="not valid JSON.*line 1"):
        doc_lib.load(path)
    with open(path, "w", encoding="utf-8") as f:
        f.write("[]")
    with pytest.raises(doc_lib.TopologyFileError, match="JSON object"):
        doc_lib.load(path)


def test_save_reports_a_folder_it_cannot_write(tmp_path):
    with pytest.raises(doc_lib.TopologyFileError, match="cannot be written"):
        doc_lib.save(os.path.join(tmp_path, "missing", "x.topology.json"), shop())


def test_save_keeps_the_file_mode_and_leaves_no_temporary_file(tmp_path):
    path = os.path.join(tmp_path, doc_lib.file_name("shop"))
    doc_lib.save(path, shop())
    assert os.stat(path).st_mode & 0o777 == 0o644
    os.chmod(path, 0o640)
    doc_lib.save(path, shop())
    assert os.stat(path).st_mode & 0o777 == 0o640
    broken = shop()
    broken["name"] = "\ud800"
    with pytest.raises(doc_lib.TopologyFileError, match="cannot be written"):
        doc_lib.save(path, broken)
    assert os.listdir(tmp_path) == ["shop.topology.json"]


def test_document_hash_ignores_key_order_and_follows_content():
    document = shop()
    reordered = json.loads(json.dumps(document, sort_keys=False))
    reordered = dict(reversed(list(reordered.items())))
    assert doc_lib.document_hash(reordered) == doc_lib.document_hash(document)
    changed = copy.deepcopy(document)
    changed["layouts"]["logical"]["figures"]["set:main"] = {"left": 1, "top": 2}
    assert doc_lib.document_hash(changed) != doc_lib.document_hash(document)
    assert len(doc_lib.document_hash(document)) == doc_lib.HASH_LENGTH


def test_design_revision_covers_design_and_own_target_only():
    document = shop()
    before = doc_lib.design_revision(document, "test")
    moved = copy.deepcopy(document)
    moved["layouts"]["logical"]["figures"]["set:main"] = {"left": 1, "top": 2}
    moved["targets"]["other"] = {"vendor": "container"}
    moved["targets"]["local"]["publish"] = {"nginx": 8443}
    assert doc_lib.design_revision(moved, "test") == before
    resized = copy.deepcopy(document)
    resized["targets"]["test"]["groups"]["db"]["size"] = "cx42"
    assert doc_lib.design_revision(resized, "test") != before
    assert doc_lib.design_revision(resized, "local") == doc_lib.design_revision(document, "local")
    grown = copy.deepcopy(document)
    grown["design"]["groups"]["db"]["count"] = 4
    assert doc_lib.design_revision(grown, "local") != doc_lib.design_revision(document, "local")
    with pytest.raises(doc_lib.DbaError, match="no target `nowhere`"):
        doc_lib.design_revision(document, "nowhere")


# --- validation: shape -------------------------------------------------------------


def test_pointer_escapes():
    assert pointer("design", "groups", "a/b", "c~d") == "/design/groups/a~1b/c~0d"
    assert pointer() == ""


def test_not_an_object():
    assert codes(validate([])) == ["format"]


@pytest.mark.parametrize(
    "change, code, path",
    [
        (lambda d: d.update(format="mariadb-topology/2"), "format", "/format"),
        (lambda d: d.update(extra=1), "format", "/extra"),
        (lambda d: d.update(name="Shop"), "name", "/name"),
        (lambda d: d.update(name="a" * 21), "name", "/name"),
        (lambda d: d["design"]["groups"].update({"db-": d["design"]["groups"].pop("db")}), "name",
         "/design/groups/db-"),
        (lambda d: d["design"]["groups"].update(Db=d["design"]["groups"].pop("db")), "name", "/design/groups/Db"),
        (lambda d: d["design"]["sets"]["main"].update(version="11"), "format", "/design/sets/main/version"),
        (lambda d: d["design"]["sets"]["main"].update(tls="maybe"), "format", "/design/sets/main/tls"),
        (lambda d: d["design"]["sets"]["main"].update(packages="nightly"), "format", "/design/sets/main/packages"),
        (lambda d: d["design"]["sets"]["main"].update(colour="red"), "format", "/design/sets/main/colour"),
        (lambda d: d["design"]["groups"]["db"].update(count=0), "format", "/design/groups/db/count"),
        (lambda d: d["design"]["groups"]["db"].update(count=True), "format", "/design/groups/db/count"),
        (lambda d: d["design"]["groups"]["db"].update(components=["mariadb", "redis"]), "format",
         "/design/groups/db/components/1"),
        (lambda d: d["design"]["groups"]["db"].update(components=[]), "format", "/design/groups/db/components"),
        (lambda d: d["design"]["components"].update(agent={"interval": 0}), "format",
         "/design/components/agent/interval"),
        (lambda d: d["design"]["components"].update(nginx={"certificate": "stolen"}), "format",
         "/design/components/nginx/certificate"),
        (lambda d: d["design"]["components"].update(mariadb={"x": 1}), "format", "/design/components/mariadb/x"),
        (lambda d: d["design"]["components"].update(agent={"interval": "60"}), "format",
         "/design/components/agent/interval"),
        (lambda d: d["design"]["components"].update(agent={"collectors": "node"}), "format",
         "/design/components/agent/collectors"),
        (lambda d: d["layouts"]["logical"]["figures"].update({"set:main": {"left": 1}}), "format",
         "/layouts/logical/figures/set:main"),
        (lambda d: d["layouts"]["physical"].update(gone={"figures": {}}), "format", "/layouts/physical/gone"),
        (lambda d: d["deployments"].update(test={"deployment_id": "dp-1"}), "format",
         "/deployments/test/deployment_id"),
        (lambda d: d["deployments"].update(test={"deployment_id": UUID, "vendor": "hetzner"}), "format",
         "/deployments/test/project"),
        (lambda d: d["deployments"].update(test={"deployment_id": UUID.upper()}), "format",
         "/deployments/test/deployment_id"),
        (lambda d: d["deployments"].update(test={"deployment_id": UUID, "host_keys": {"shop-test-db-1": "x"}}),
         "format", "/deployments/test/host_keys/shop-test-db-1"),
        (lambda d: d["deployments"].update(test={"deployment_id": UUID, "host_keys": []}), "format",
         "/deployments/test/host_keys"),
        (lambda d: d["deployments"].update(test={"deployment_id": UUID}, local={"deployment_id": UUID}),
         "deployment_id_twice", "/deployments/test/deployment_id"),
        (lambda d: d["deployments"].update(gone={"deployment_id": "a", "design_revision": "b", "project": "c",
                                                 "vendor": "d"}), "format", "/deployments/gone"),
    ],
)
def test_shape_errors(change, code, path):
    document = shop()
    change(document)
    findings = check(document)
    assert any(f["code"] == code and f["path"] == path and f["severity"] == "error" for f in findings), findings


def test_reserved_kind_is_refused():
    document = shop()
    document["design"]["sets"]["main"]["kind"] = "raft"
    finding = [f for f in check(document) if f["path"] == "/design/sets/main/kind"]
    assert finding and "reserved" in finding[0]["message"]


def test_a_version_is_checked_against_the_packages_only_when_asked():
    document = shop()

    def unpublished(version, published):
        document["design"]["sets"]["main"]["version"] = version
        return [(f["path"], f["severity"]) for f in validate(document, published=published)
                if f["code"] == "not_published"]

    error, warning = [("/design/sets/main/version", "error")], [("/design/sets/main/version", "warning")]
    assert unpublished("11.8", None) == [], "nothing is checked without the releases"
    assert unpublished("11.8", ["11.8.10", "12.3.4"]) == []
    assert unpublished("11.8.10", ["11.8.10"]) == []
    assert unpublished("11.8", ["11.80.1", "12.3.4"]) == error, "11.80 is no 11.8"
    assert unpublished("11.8.9", ["12.3.4"]) == error, "a series that is gone blocks"
    assert unpublished("11.8.9", ["11.8.10"]) == warning, "a pin the index moved past stays deployable"
    assert unpublished("11", ["11.8.10"]) == [], "a malformed version is a format finding only"


def test_malformed_parts_do_not_crash():
    for broken in ({"design": []}, {"design": {"sets": [], "groups": "x"}}, {"targets": {"t": 5}},
                   {"design": {"sets": {"main": 3}, "groups": {"db": {"count": 1, "components": "mariadb"}}}},
                   {"layouts": {"physical": {"t": []}}}, {"deployments": {"t": 1}}):
        document = {"format": doc_lib.FORMAT, "name": "x", **broken}
        assert any(f["severity"] == "error" for f in validate(document))


def test_values_of_the_wrong_json_type_do_not_crash():
    for path, value in ((("design", "groups", "db", "components"), ["mariadb", {"x": 1}, ["y"]]),
                        (("design", "sets", "main", "packages"), ["enterprise"]),
                        (("design", "sets", "main", "tls"), {"on": True}),
                        (("targets", "local", "vendor"), ["container"])):
        document = shop()
        parent = document
        for key in path[:-1]:
            parent = parent[key]
        parent[path[-1]] = value
        assert any(f["severity"] == "error" for f in validate(document))


def test_layout_and_record_of_a_target_with_a_bad_vendor_block_that_target_only():
    document = shop()
    document["targets"]["odd"] = {"vendor": "nope"}
    document["layouts"]["physical"]["odd"] = {"figures": {}}
    findings = check(document)
    assert codes(findings) == ["target_setting"]
    assert deployable(findings, "local") and not deployable(findings, "odd")


# --- validation: sets and groups -----------------------------------------------------


def test_one_set_only():
    document = shop()
    document["design"]["sets"]["second"] = dict(document["design"]["sets"]["main"])
    assert "one_set" in codes(check(document))
    document = shop()
    document["design"]["sets"] = {}
    assert "one_set" in codes(check(document))
    document = shop()
    document["design"]["links"] = [{"from": "main", "to": "main"}]
    assert only(check(document), "one_set")["path"] == "/design/links"


def test_set_needs_database_nodes():
    document = shop()
    document["design"]["groups"]["db"]["components"] = ["rest_daemon", "agent"]
    document["design"]["groups"]["db"].pop("set")
    assert "set_needs_nodes" in codes(check(document))


def test_group_and_set():
    document = shop()
    document["design"]["groups"]["db"].pop("set")
    assert only(check(document), "group_needs_set")["path"] == "/design/groups/db"
    document = shop()
    document["design"]["groups"]["db"]["set"] = "other"
    assert only(check(document), "group_needs_set")["path"] == "/design/groups/db/set"
    document = shop()
    document["design"]["groups"]["proxy"]["set"] = "main"
    assert only(check(document), "group_needs_set")["path"] == "/design/groups/proxy/set"


def test_one_kind_per_node():
    document = shop()
    document["design"]["groups"]["db"]["components"].append("garbd")
    assert "one_kind_per_node" in codes(check(document))


def test_garbd_only_in_galera():
    document = shop()
    document["design"]["sets"]["main"]["kind"] = "async"
    assert only(check(document), "garbd_kind")["path"] == "/design/groups/mgmt/components"


def test_engine_options_are_refused_however_spelled():
    document = shop()
    document["design"]["sets"]["main"]["options"] = {
        "innodb_buffer_pool_size": "1G", "server-id": 3, "wsrep_provider": "x", "SSL_CA": "y",
        "max_connections": {"no": "dicts"},
    }
    findings = check(document)
    assert sorted(f["path"] for f in findings if f["code"] == "engine_option") == [
        "/design/sets/main/options/SSL_CA", "/design/sets/main/options/server-id",
        "/design/sets/main/options/wsrep_provider"]
    assert only(findings, "format")["path"] == "/design/sets/main/options/max_connections"


@pytest.mark.parametrize("option", ["loose-wsrep-on", "skip-log-bin", "disable_log_bin", "loose_server_id"])
def test_engine_options_are_refused_with_server_prefixes(option):
    assert cat.is_engine_option(option)


@pytest.mark.parametrize("option", ["default-storage-engine", "innodb_autoinc_lock_mode", "log-basename",
                                    "sync_binlog"])
def test_options_the_cluster_configs_write_belong_to_the_engine(option):
    assert cat.is_engine_option(option)


@pytest.mark.parametrize("option", ["skip-name-resolve", "loose-innodb-buffer-pool-size"])
def test_prefixed_options_the_engine_leaves_alone(option):
    assert not cat.is_engine_option(option)


@pytest.mark.parametrize("key, value", [("network", ""), ("ssh_sources", []), ("ssh_sources", [""])])
def test_empty_required_cloud_settings_block_that_target(key, value):
    document = shop()
    document["targets"]["test"][key] = value
    findings = check(document)
    assert findings and all(f["targets"] == ["test"] for f in findings)
    assert deployable(findings, "local") and not deployable(findings, "test")


# --- validation: counts --------------------------------------------------------------


def test_galera_votes():
    document = doc_lib.new_document("shop", "11.8", nodes=2)
    finding = only(check(document), "galera_votes")
    assert finding["path"] == "/design/groups/db/count" and "targets" not in finding
    document["design"]["groups"]["arb"] = {"components": ["garbd"], "count": 1, "set": "main"}
    assert check(document) == []
    document["design"]["groups"]["db"]["count"] = 3
    finding = only(check(document), "galera_even_votes")
    assert finding["severity"] == "warning" and "4 votes" in finding["message"]


def test_one_arbitrator_per_set():
    document = shop()
    document["design"]["groups"]["arb"] = {"components": ["garbd"], "count": 1, "set": "main"}
    assert "garbd_kind" in codes(check(document))


def test_async_single_node_warns():
    document = doc_lib.new_document("shop", "11.8", kind="async", nodes=1)
    finding = only(check(document), "async_nodes")
    assert finding["severity"] == "warning"
    assert deployable(check(document), "local")


def test_counts_per_target():
    document = shop()
    document["targets"]["local"]["groups"] = {"db": {"count": 1}}
    findings = check(document)
    finding = only(findings, "galera_votes")
    assert finding["targets"] == ["local"]
    assert finding["path"] == "/targets/local/groups/db/count"
    assert not deployable(findings, "local")
    assert deployable(findings, "test")


def test_targets_with_the_same_counts_share_findings():
    document = shop()
    document["design"]["groups"]["db"]["count"] = 3
    document["targets"]["other"] = {"vendor": "container"}
    document["targets"]["local"]["groups"] = {"db": {"count": 2}}
    findings = check(document)
    finding = only(findings, "galera_even_votes")
    assert finding["targets"] == ["other", "test"]
    assert finding["path"] == "/design/groups/db/count"


def test_monitoring_once():
    document = shop()
    document["design"]["groups"]["mgmt"]["count"] = 2
    assert "monitoring_once" in codes(check(document))
    document = shop()
    document["design"]["groups"]["proxy"]["components"].append("monitoring")
    assert "monitoring_once" in codes(check(document))
    document = shop()
    document["design"]["groups"]["proxy"]["components"].append("workbench")
    assert only(check(document), "monitoring_once")["path"] == "/design/groups/proxy/components/2"


# --- validation: components and keys -------------------------------------------------


@pytest.mark.parametrize(
    "group, components, missing",
    [("db", ["mariadb"], "rest_daemon"), ("mgmt", ["garbd"], "monitoring")],
)
def test_component_needs(group, components, missing):
    document = shop()
    document["design"]["groups"][group]["components"] = components
    findings = [f for f in check(document) if f["code"] == "component_needs"]
    assert findings and all(missing in f["message"] for f in findings)


def test_download_key():
    document = shop()
    document["design"]["sets"]["main"]["packages"] = "enterprise"
    document["design"]["groups"]["proxy"]["components"].append("maxscale")
    findings = check(document, download_key=False)
    assert sorted(f["path"] for f in findings if f["code"] == "key_required") == [
        "/design/groups/proxy/components/2", "/design/sets/main/packages"]
    assert not [f for f in check(document) if f["code"] == "key_required"]


def test_not_available_by_default():
    document = shop()
    findings = validate(document, download_key=True)
    reported = [f for f in findings if f["code"] == "not_available"]
    assert all(f["severity"] == "warning" for f in reported)
    kinds = {s["kind"] for s in document["design"]["sets"].values()} - cat.AVAILABLE_KINDS
    components = {c for g in document["design"]["groups"].values() for c in g["components"]} - cat.AVAILABLE_COMPONENTS
    elsewhere = [f for f in reported if "on containers only" in f["message"]]   # agent and monitoring
    assert len(elsewhere) == 2 and all(f["targets"] == ["test"] for f in elsewhere)
    assert len(reported) == len(kinds) + len(components) + len(elsewhere)
    assert deployable(findings, "local")


# --- validation: targets and keys ----------------------------------------------------


def test_cloud_target_incomplete_blocks_that_target_only():
    document = shop()
    del document["targets"]["test"]["network"]
    del document["targets"]["test"]["groups"]["proxy"]
    findings = check(document)
    blocking = [f for f in findings if f["code"] == "target_incomplete"]
    assert len(blocking) == 2 and all(f["targets"] == ["test"] for f in blocking)
    assert not deployable(findings, "test")
    assert deployable(findings, "local")


@pytest.mark.parametrize(
    "change, path",
    [
        (lambda t: t.update(vendor="azure"), "/targets/test/vendor"),
        (lambda t: t.update(publish={"nginx": 8443}), "/targets/test/publish"),
        (lambda t: t.update(network="10.20.0.0/33"), "/targets/test/network"),
        (lambda t: t.update(ssh_sources=["nowhere"]), "/targets/test/ssh_sources"),
        (lambda t: t.update(ssh_sources="203.0.113.4"), "/targets/test/ssh_sources"),
        (lambda t: t.update(groups=[]), "/targets/test/groups"),
        (lambda t: t.update(private_nodes=True), "/targets/test/private_nodes"),
        (lambda t: t["groups"].update(cache={"size": "cx22"}), "/targets/test/groups/cache"),
        (lambda t: t["groups"]["db"].update(volume=0), "/targets/test/groups/db/volume"),
        (lambda t: t["groups"]["db"].update(disks=2), "/targets/test/groups/db/disks"),
    ],
)
def test_target_settings(change, path):
    document = shop()
    change(document["targets"]["test"])
    findings = check(document)
    finding = [f for f in findings if f["path"] == path]
    assert finding and finding[0]["code"] == "target_setting" and finding[0]["targets"] == ["test"]
    assert deployable(findings, "local")


def test_container_target_settings():
    document = shop()
    document["targets"]["local"]["publish"] = {"nginx": 8443, "redis": 6379, "mariadb": 70000}
    document["targets"]["local"]["location"] = "fsn1"
    findings = check(document)
    assert sorted(f["path"] for f in findings) == [
        "/targets/local/location", "/targets/local/publish/mariadb", "/targets/local/publish/redis"]


def test_mariadb_cloud_target():
    document = shop()
    document["targets"]["prod"] = {"vendor": "mariadb_cloud", "project": "shop"}
    assert only(check(document), "target_incomplete")["targets"] == ["prod"]
    document["targets"]["prod"]["service"] = "shop-prod"
    document["targets"]["prod"]["groups"] = {"db": {"count": 1}}
    finding = only(check(document), "target_setting")
    assert finding["path"] == "/targets/prod/groups" and finding["targets"] == ["prod"]


def test_invalid_count_override_is_reported_and_not_used():
    document = shop()
    document["targets"]["local"]["groups"] = {"db": {"count": 0}}
    findings = check(document)
    assert only(findings, "target_setting")["path"] == "/targets/local/groups/db/count"
    assert not [f for f in findings if f["code"] == "galera_votes"]


def test_ssh_open_warns():
    document = shop()
    document["targets"]["test"]["ssh_sources"] = ["0.0.0.0/0"]
    finding = only(check(document), "ssh_open")
    assert finding["severity"] == "warning" and finding["targets"] == ["test"]


def test_ssh_keys():
    assert ssh_key_problem(ssh_key()) is None
    assert ssh_key_problem(ssh_key("ssh-rsa")) is None
    assert "type" in ssh_key_problem("ssh-dss AAAA")
    assert "needs a type" in ssh_key_problem("AAAAC3NzaC1lZDI1NTE5")
    assert "cut short" in ssh_key_problem("ssh-ed25519 AAAA")
    assert "cut short" in ssh_key_problem("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5")  # the type and no key
    assert "says it is" in ssh_key_problem(ssh_key().replace("ssh-ed25519", "ssh-rsa", 1))
    document = shop()
    document["design"]["ssh_keys"] = {"anna": "ssh-ed25519 broken"}
    findings = check(document)
    assert sorted(f["path"] for f in findings if f["code"] == "ssh_key") == ["/design/ssh_keys",
                                                                           "/design/ssh_keys/anna"]
    assert only([f for f in findings if f["path"] == "/design/ssh_keys"], "ssh_key")["targets"] == ["test"]
    assert deployable(findings, "local") is False  # a broken key is an error for the whole design


def test_container_only_topology_needs_no_ssh_key():
    document = doc_lib.new_document("shop", "11.8")
    assert not [f for f in check(document) if f["code"] == "ssh_key"]


def test_deployment_ids_and_their_labels():
    deployment_id = doc_lib.new_deployment_uuid()
    assert doc_lib.is_deployment_uuid(deployment_id) and not doc_lib.is_deployment_uuid(deployment_id.upper())
    assert doc_lib.deployment_label(UUID) == "dp-3f2b8c1e9d4a"
    assert doc_lib.deployment_label("dp-4c1f09ab") == "dp-4c1f09ab", "a local or older id is its own label"
    local = doc_lib.new_local_deployment_id()
    assert local.startswith("dp-") and len(local) == 15 and doc_lib.deployment_label(local) == local

    document = shop()
    document["deployments"] = {"gone": {"deployment_id": UUID}, "local": {"deployment_id": UUID}}
    with_ids = doc_lib.with_deployment_ids(document)
    assert sorted(with_ids["deployments"]) == ["test"], \
        "a shared target gets an id; a container target and one that is gone have no entry"
    assert doc_lib.with_deployment_ids(with_ids) is with_ids, "an id once given stays"
