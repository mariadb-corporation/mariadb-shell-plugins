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

"""Tests for the container vendor, against the engine of
dba_core/tests/fake_docker.py."""

# cSpell:ignore mysqlsh MariaDB

import pytest

from dba_plugin.dba_core.lib import object_types as types, operations, vendor as vendor_lib
from dba_plugin.dba_core.lib.general import DbaError, SettingError
from dba_plugin.dba_core.tests.fake_docker import FAKE_SOCKET, docker  # noqa: F401 - the fixture
from dba_plugin.vendor_container import vendor as container_vendor
from dba_plugin.vendor_container.vendor import ContainerEngine

MANAGED = {"dba_managed": "true"}


@pytest.fixture(autouse=True)
def no_shared_vendors():
    """No vendor the operations share - and its fake engine - outlives a test."""
    operations.close_vendors()
    yield
    operations.close_vendors()


@pytest.fixture
def engine(docker):
    vendor = ContainerEngine()
    yield vendor
    vendor.close()


def test_the_vendor_needs_no_api_key_and_offers_containers_volumes_and_networks(docker, clean_api_keys):
    listed = {v["name"]: v for v in operations.list_vendors("containers")}
    assert list(listed) == ["container"]
    entry = listed["container"]
    assert entry["api_key_required"] is False and entry["api_key_projects"] == []
    assert entry["object_types"] == ["volumes", "networking", "containers"]
    assert {e["object_type"]: e["operations"] for e in ContainerEngine.object_support()} == {
        types.VOLUMES: ["list", "status", "create", "delete"],
        types.NETWORKING: ["list", "status", "create", "delete"],
        types.CONTAINERS: ["list", "status", "create", "delete"]}
    vendor = operations.open_vendor("container")
    assert vendor.engine.endpoint.url == f"unix://{FAKE_SOCKET}" and vendor.api_key is None
    assert operations.list_objects("container", "containers") == []
    assert all(v["api_key_required"] for name, v in {x["name"]: x for x in operations.list_vendors()}.items()
               if name != "container")


def test_the_endpoint_given_is_the_one_used(docker):
    vendor = operations.open_vendor("container", endpoint={"url": "unix:///other/docker.sock"})
    assert vendor.engine.endpoint.url == "unix:///other/docker.sock"
    shared = operations.shared_vendor("container", endpoint={"url": "tcp://10.0.0.5:2375"})
    assert shared is operations.shared_vendor("container", endpoint={"url": "tcp://10.0.0.5:2375"})
    assert shared is not operations.shared_vendor("container", endpoint={"url": "tcp://10.0.0.6:2375"})
    assert shared.engine.endpoint.url == "tcp://10.0.0.5:2375"


def test_only_what_the_plugin_made_is_listed(docker, engine):
    docker.add_container("keycloak", labels={"dba_deployment": "dp-1"})
    docker.add_container("shop-local-db-1", labels={**MANAGED, "dba_deployment": "dp-1"})
    assert [c["name"] for c in engine.list_objects(types.CONTAINERS)] == ["shop-local-db-1"]
    assert [c["name"] for c in engine.list_objects(types.CONTAINERS, {"dba_deployment": "dp-1"})] == [
        "shop-local-db-1"]
    with pytest.raises(vendor_lib.ObjectNotFound):
        engine.current_status(types.CONTAINERS, {"id": docker.by_name("keycloak")["Id"]})
    with pytest.raises(vendor_lib.ObjectNotFound, match="no containers named 'keycloak'"):
        engine.delete_object(types.CONTAINERS, "keycloak")
    assert docker.by_name("keycloak") is not None


def test_a_node_container_is_created_on_its_network_with_its_volume_and_ports(docker, engine):
    docker.add_image("mariadb-dba-node:11.8.10-abc")
    network = engine.create_object(types.NETWORKING, {"name": "shop-local", "labels": {"dba_deployment": "dp-1"}})
    volume = engine.create_object(types.VOLUMES, {"name": "shop-local-db-1-data"})
    assert (network["name"], network["state"], network["properties"]["ip_range"]) == (
        "shop-local", "ready", "172.20.0.0/16")
    assert network["labels"] == {"dba_deployment": "dp-1", **MANAGED}
    assert (volume["id"], volume["name"], volume["labels"]) == ("shop-local-db-1-data", "shop-local-db-1-data",
                                                                MANAGED)
    created = engine.create_object(types.CONTAINERS, {
        "name": "shop-local-db-1", "image": "mariadb-dba-node:11.8.10-abc", "network": "shop-local",
        "volumes": ["shop-local-db-1-data:/var/lib/mysql"], "ports": {"3306": 13306},
        "labels": {"dba_node": "shop-local-db-1"}})
    details = docker.by_name("shop-local-db-1")
    assert details["Config"]["Hostname"] == "shop-local-db-1"
    assert details["HostConfig"]["Init"] is True and details["HostConfig"]["RestartPolicy"] == {
        "Name": "unless-stopped"}
    assert details["HostConfig"]["Mounts"] == [
        {"Type": "volume", "Source": "shop-local-db-1-data", "Target": "/var/lib/mysql"}]
    assert details["HostConfig"]["PortBindings"] == {"3306/tcp": [{"HostIp": "127.0.0.1", "HostPort": "13306"}]}
    [request] = [r for r in docker.requests if r["path"].endswith("/containers/create")]
    assert request["json"]["NetworkingConfig"] == {"EndpointsConfig": {"shop-local": {"Aliases": ["shop-local-db-1"]}}}
    assert created["state"] == "ready" and created["status"] == "running"
    assert created["labels"] == {"dba_node": "shop-local-db-1", **MANAGED}
    assert created["properties"]["ipv4"] == "172.20.0.2" and created["properties"]["ports"] == {"3306": 13306}
    assert created["properties"]["volumes"] == ["shop-local-db-1-data:/var/lib/mysql"]
    assert engine.addresses(types.CONTAINERS, created) == {"public": None, "private": "172.20.0.2"}
    [listed] = engine.list_objects(types.CONTAINERS)
    assert {k: listed[k] for k in ("id", "name", "state")} == {k: created[k] for k in ("id", "name", "state")}
    assert listed["properties"] == created["properties"], "a listing and the details say the same"


def test_a_component_joins_the_node_containers_namespace(docker, engine):
    docker.add_image("node:1")
    engine.create_object(types.CONTAINERS, {"name": "n1", "image": "node:1"})
    engine.create_object(types.CONTAINERS, {"name": "n1-mariadb", "image": "node:1", "network": "container:n1",
                                            "command": ["mariadbd"]})
    details = docker.by_name("n1-mariadb")
    assert details["HostConfig"]["NetworkMode"] == "container:n1" and details["Config"]["Hostname"] is None
    assert details["Config"]["Cmd"] == ["mariadbd"]


def test_an_image_the_engine_lacks_is_pulled(docker, engine):
    engine.create_object(types.CONTAINERS, {"name": "c1", "image": "nginx:1.26"})
    assert docker.pulls == ["nginx:1.26"]


def test_a_container_that_cannot_start_is_not_left_behind(docker, engine):
    docker.add_image("node:1")
    docker.refuse_start.add("c1")
    with pytest.raises(DbaError, match="port is already allocated"):
        engine.create_object(types.CONTAINERS, {"name": "c1", "image": "node:1"})
    assert docker.containers == {}


def test_a_container_needs_an_image_and_volumes_need_a_path(engine):
    with pytest.raises(SettingError, match="Missing settings for containers: image"):
        engine.check_create_settings(types.CONTAINERS, {"name": "c1"})
    with pytest.raises(SettingError, match="has the wrong form"):
        engine.check_create_settings(types.CONTAINERS, {"name": "c1", "image": "x", "volumes": ["data"]})
    with pytest.raises(SettingError, match="Unsupported settings for volumes: size_gb"):
        engine.check_create_settings(types.VOLUMES, {"name": "v1", "size_gb": 10})


@pytest.mark.parametrize("state, status, expected", [
    ("running", "Up 2 minutes", ("running", "ready")),
    ("exited", "Exited (0) 1 minute ago", ("stopped", "stopped")),
    ("exited", "Exited (137) 1 minute ago", ("failed", "failed")),
    ("created", "Created", ("stopped", "stopped")),
    ("restarting", "Restarting (1)", ("restarting", "pending")),
    ("removing", "Removal In Progress", ("deleting", "deleting")),
    ("dead", "Dead", ("failed", "failed")),
])
def test_a_containers_state_is_the_contracts(state, status, expected):
    found = container_vendor.container_object({"Id": "c", "Names": ["/n"], "State": state, "Status": status,
                                               "Created": 1798020000})
    assert (found["status"], found["state"]) == expected
    assert found["created"] == "2026-12-23T10:00:00Z"


def test_deleting_removes_what_the_plugin_made(docker, engine):
    docker.add_image("node:1")
    engine.create_object(types.NETWORKING, {"name": "n"})
    engine.create_object(types.VOLUMES, {"name": "v"})
    engine.create_object(types.CONTAINERS, {"name": "c", "image": "node:1", "volumes": ["v:/data"]})
    engine.delete_object(types.CONTAINERS, "c")
    engine.delete_object(types.VOLUMES, "v")
    engine.delete_object(types.NETWORKING, "n")
    assert docker.containers == {} and docker.volumes == {} and docker.networks == {}


def test_nothing_is_billed(engine):
    assert all(engine.is_free_to_create(t, {}) and engine.is_free(t, {})
               for t in (types.CONTAINERS, types.VOLUMES, types.NETWORKING))


def test_a_container_mounts_only_volumes_the_plugin_made(docker, engine):
    docker.add_image("node:1")
    docker.volumes["theirs"] = {"Name": "theirs", "Driver": "local", "Labels": {}}
    for volume in ("theirs", "missing"):
        with pytest.raises(SettingError, match=f"The volume `{volume}` is not one the dba plugin made"):
            engine.create_object(types.CONTAINERS, {"name": "c1", "image": "node:1", "volumes": [f"{volume}:/d"]})
    assert docker.by_name("c1") is None and "missing" not in docker.volumes


def test_a_volume_whose_name_is_taken_is_refused(docker, engine):
    docker.volumes["theirs"] = {"Name": "theirs", "Driver": "local", "Labels": {}}
    with pytest.raises(DbaError, match="has a volume `theirs` already"):
        engine.create_object(types.VOLUMES, {"name": "theirs"})
    assert docker.volumes["theirs"]["Labels"] == {}


def test_vendor_settings_cannot_reach_the_host_side(docker, engine):
    docker.add_image("node:1")
    for key in ("HostConfig", "Labels", "NetworkingConfig"):
        with pytest.raises(SettingError, match=f"vendor_settings may not set {key}"):
            engine.create_object(types.CONTAINERS, {"name": "c1", "image": "node:1",
                                                    "vendor_settings": {key: {"Privileged": True}}})
    assert docker.by_name("c1") is None


def test_no_api_key_is_stored_for_the_engine():
    with pytest.raises(DbaError, match="needs no API key"):
        operations.check_api_key_options("container")
