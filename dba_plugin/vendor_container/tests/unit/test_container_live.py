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

"""Tests against the container engine of this machine, found as the Docker
CLI finds it: a container target planned, deployed, reached through node
access and deleted, with the node image built from the published server
package.

Marked ``containers``: skipped unless the runner is given ``--containers``.
Everything the tests create carries the label ``dba_test`` with the run's
id, and is removed by it at the end, also when a test fails - containers,
volumes, networks and the node images built. The base image a build pulls
(debian:13-slim) carries no label and is left on the engine.
"""

# cSpell:ignore mysqlsh MariaDB mariadbd

import secrets
import socket
import time

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments, object_types as types, operations, store as store_lib
from dba_plugin.dba_core.lib.access.base import FileExists
from dba_plugin.dba_core.lib.cluster import node_sql
from dba_plugin.dba_core.lib.container import engine as engine_lib, layout
from dba_plugin.dba_core.lib.container.provider import ContainerProvider
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests.fixtures import task_ended as ended
from dba_plugin.vendor_container.vendor import ContainerEngine

pytestmark = pytest.mark.containers

# The longest a deploy may take: the first one fetches the server package
# and builds the node image.
DEPLOY_TIMEOUT = 1800


def _remove_labelled(labels: dict) -> list:
    """Removes every container, volume, network and image carrying the
    labels; what could not be removed, as text."""
    left = []
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        for container in engine.containers(labels):
            try:
                engine.remove_container(container["Id"], force=True)
            except engine_lib.EngineError as e:
                left.append(f"container {container['Names']}: {e}")
        for volume in engine.volumes(labels):
            try:
                engine.remove_volume(volume["Name"])
            except engine_lib.EngineError as e:
                left.append(f"volume {volume['Name']}: {e}")
        for network in engine.networks(labels):
            try:
                engine.remove_network(network["Id"])
            except engine_lib.EngineError as e:
                left.append(f"network {network['Name']}: {e}")
        for image in engine.images(labels):
            try:
                engine.remove_image(image["Id"], force=True)
            except engine_lib.EngineError as e:
                left.append(f"image {image.get('RepoTags')}: {e}")
    return left


@pytest.fixture(scope="module")
def run():
    """The run's label, on everything created; all of it removed at the end."""
    labels = {"dba_test": f"run-{secrets.token_hex(4)}"}
    yield labels
    operations.close_vendors()
    assert _remove_labelled(labels) == []


@pytest.fixture
def opened(run, monkeypatch):
    """The container vendors the tools open, each labelling what it creates
    with the run's label; closed at the end."""
    vendors = []

    def open_vendor(name, project=None, context=None, endpoint=None):
        assert name == "container"
        vendor = ContainerEngine(None, project, None, endpoint=endpoint, labels=run)
        vendors.append(vendor)
        return vendor

    monkeypatch.setattr(operations, "open_vendor", open_vendor)
    monkeypatch.setattr(operations, "shared_vendor", open_vendor)
    monkeypatch.setattr(operations, "POLL_INTERVAL", 0.5)
    task_manager.clear()
    yield vendors
    for vendor in vendors:
        vendor.close()
    task_manager.clear()


def test_the_engine_is_found_and_answers(run):
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        assert engine.ping()
        info = engine.info()
        assert info["OSType"] == "linux"


def test_a_container_target_is_deployed_reached_and_deleted(opened, run, tmp_path):
    name = f"t{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    # a series of its own, so that the run builds - and removes - its node image
    document = doc_lib.new_document(name, "12.3", kind="async", nodes=2)
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    nodes = [f"{name}-local-db-1", f"{name}-local-db-2"]

    plan = deployments.get_deployment(path, "local", detail="plan", store=files)
    assert plan["blocked"] == [], plan["blocked"]
    assert [c["what"] for c in plan["changes"]][-1] == "container"

    snapshot = ended(deployments.change_deployment("deploy", path, "local", store=files), timeout=DEPLOY_TIMEOUT)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert [n["name"] for n in snapshot["result"]["nodes"]] == nodes
    [record] = files.list_records()
    deployment_id = record["deployment_id"]

    status = deployments.get_deployment(path, "local", store=files)
    assert [(n["name"], n["state"]) for n in status["nodes"]] == [(n, "ready") for n in nodes]
    assert all(n["private_address"] for n in status["nodes"])
    plan = deployments.get_deployment(path, "local", detail="plan", store=files)
    assert plan["changes"] == [] and plan["in_sync"] is True

    vendor = opened[-1]
    provider = ContainerProvider(vendor, deployment_id)
    node = provider.nodes()[0]
    access = provider.access(node)

    # the server package is in the node image, and commands take stdin
    version = access.run(["mariadbd", "--version"])
    assert version.exit_code == 0 and "12.3" in version.stdout.decode()
    echoed = access.run(["cat"], stdin=b"through stdin")
    assert echoed.stdout == b"through stdin"

    # files: exclusive create, read back, refused the second time
    access.put_file("/tmp/dba-live.txt", b"first", mode=0o640, exclusive=True)
    assert access.get_file("/tmp/dba-live.txt") == b"first"
    with pytest.raises(FileExists):
        access.put_file("/tmp/dba-live.txt", b"second", exclusive=True)
    access.put_file("/tmp/dba-live.txt", b"second")
    assert access.get_file("/tmp/dba-live.txt") == b"second"
    access.put_file("/var/lib/mysql/marker", b"on the data volume", owner="mysql")

    # a component's container in the node's network namespace, as the engine
    # will create it: the service actions, its logs, and a one-off container
    image = vendor.engine.container(node["name"])["Config"]["Image"]
    component = layout.component_container(node["name"], "mariadb")
    vendor.create_object(types.CONTAINERS, {
        "name": component, "image": image, "network": f"container:{node['name']}",
        "volumes": [f"{layout.data_volume(node['name'])}:{layout.DATA_DIR}"],
        "command": ["sh", "-c", "echo component started; exec sleep infinity"],
        "labels": {**{k: v for k, v in node["labels"].items() if k.startswith("dba_")},
                   layout.LABEL_COMPONENT: "mariadb"}})
    assert access.service("mariadb", "status") == "running"
    assert "component started" in access.logs("mariadb", lines=10)
    assert access.service("mariadb", "stop") == "stopped"
    offline = access.run_offline("mariadb", ["cat", "/var/lib/mysql/marker"])
    assert offline.exit_code == 0 and offline.stdout == b"on the data volume"
    assert access.service("mariadb", "start") == "started"
    assert access.service("mariadb", "status") == "running"
    assert access.run(["hostname"], component="mariadb").stdout.decode().strip() == node["name"]

    # delete with the data: nothing of the deployment is left
    snapshot = ended(deployments.delete_deployment(path, "local", confirm=f"{name}/local", delete_data=True,
                                                   confirm_delete_data=f"{name}/local", store=files),
                     timeout=300)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        left = {"dba_deployment": deployment_id}
        assert engine.containers(left) == [] and engine.volumes(left) == [] and engine.networks(left) == []
    assert files.list_records() == []


def _free_port(first: int) -> int:
    """The first port from ``first`` on that nothing on this machine listens
    on: 3310, the default, unless a server of the user's holds it."""
    for port in range(first, first + 50):
        with socket.socket() as probe:
            probe.settimeout(0.5)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                continue
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise AssertionError(f"No free port from {first} on.")


def test_the_engine_deploys_a_single_node(opened, run, tmp_path):
    name = f"s{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="async", nodes=1)
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    port = _free_port(3310)
    if port != 3310:
        document["targets"]["local"]["publish"] = {"mariadb": port}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    node = f"{name}-local-db-1"

    snapshot = ended(deployments.change_deployment("deploy", path, "local", store=files), timeout=DEPLOY_TIMEOUT)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    result = snapshot["result"]
    assert result["state"] == "ok", result
    assert result["sets"]["main"]["writer"] == node and result["sets"]["main"]["state"] == "ok"
    [record] = files.list_records()
    deployment_id = record["deployment_id"]
    assert record["server_ids"] == {"main": {node: 10}}

    status = deployments.get_deployment(deployment_id=deployment_id, store=files)
    assert status["state"] == "ok" and status["sets"]["main"]["version"].startswith("11.8.")
    assert status["nodes"][0]["components"][0]["state"] == "running"

    # the client reaches the server through the published port on this machine
    vendor = opened[-1]
    provider = ContainerProvider(vendor, deployment_id)
    access = provider.access(provider.nodes()[0])
    assert node_sql.read_only(access) is False
    assert node_sql.global_variables(access, ["innodb_buffer_pool_size"])["innodb_buffer_pool_size"] == str(64 << 20)
    password = secrets.token_urlsafe(18)
    node_sql.ensure_account(access, "dba_live", "%", ["SELECT"], password=password)
    from mysqlsh import mysql

    session = mysql.get_session({"host": "127.0.0.1", "port": port, "user": "dba_live", "password": password})
    try:
        row = session.run_sql("SELECT @@server_id, @@hostname, CURRENT_USER()").fetch_one()
        assert (row[0], row[1]) == (10, node) and row[2].startswith("dba_live@")
    finally:
        session.close()

    # deploying again finds everything done
    plan = deployments.get_deployment(path, "local", detail="plan", store=files)
    assert plan["changes"] == [] and plan["in_sync"] is True, plan
    snapshot = ended(deployments.change_deployment("deploy", path, "local", store=files), timeout=600)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert {s["status"] for s in snapshot["result"]["stages"]} == {"skipped"}

    snapshot = ended(deployments.delete_deployment(path, "local", confirm=f"{name}/local", delete_data=True,
                                                   confirm_delete_data=f"{name}/local", store=files),
                     timeout=300)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        left = {"dba_deployment": deployment_id}
        assert engine.containers(left) == [] and engine.volumes(left) == [] and engine.networks(left) == []
    assert files.list_records() == []


def _free_ports(first: int, count: int) -> int:
    """The first of ``count`` free ports in a row from ``first`` on."""
    port = first
    while True:
        port = _free_port(port)
        if all(_free_port(port + i) == port + i for i in range(1, count)):
            return port
        port += 1


def _status(files, deployment_id) -> dict:
    return deployments.get_deployment(deployment_id=deployment_id, store=files)


def _deploy(path, files) -> dict:
    snapshot = ended(deployments.change_deployment("deploy", path, "local", store=files), timeout=DEPLOY_TIMEOUT)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    return snapshot["result"]


def test_the_engine_deploys_and_repairs_a_galera_set(opened, run, tmp_path):
    name = f"g{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="galera", nodes=3)
    document["design"]["sets"]["main"].update(tls="off", options={"innodb_buffer_pool_size": "64M"})
    port = _free_ports(3310, 3)
    if port != 3310:
        document["targets"]["local"]["publish"] = {"mariadb": port}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    names = [f"{name}-local-db-{i}" for i in (1, 2, 3)]

    # deploy: bootstrapped from the first member, the others joined by a state transfer
    result = _deploy(path, files)
    assert result["state"] == "ok", result
    main = result["sets"]["main"]
    assert (main["state"], main["writer"], main["tolerates"]) == ("ok", names[0], 1), main
    assert [(m["role"], m["state"], m["view"]) for m in main["members"]] == [
        ("writer", "online", "primary"), ("reader", "online", "primary"), ("reader", "online", "primary")]
    [record] = files.list_records()
    deployment_id = record["deployment_id"]

    provider = ContainerProvider(opened[-1], deployment_id)
    access = {node["name"]: provider.access(node) for node in provider.nodes()}
    assert node_sql.global_status(access[names[1]], ["wsrep_cluster_size"]) == {"wsrep_cluster_size": "3"}
    node_sql.execute(access[names[0]], ["CREATE DATABASE live", "CREATE TABLE live.t (id INT PRIMARY KEY)",
                                        "INSERT INTO live.t VALUES (1)"])

    def rows(member):
        return [r["id"] for r in node_sql.query(access[member], "SELECT id FROM live.t ORDER BY id")]

    assert rows(names[2]) == ["1"], "replicated to every member"
    plan = deployments.get_deployment(path, "local", detail="plan", store=files)
    assert plan["changes"] == [] and plan["in_sync"] is True, plan

    # a member killed: the set goes on without tolerance; deploy rejoins it
    access[names[1]].service("mariadb", "kill")
    status = _status(files, deployment_id)
    assert status["state"] == "degraded" and status["sets"]["main"]["state"] in ("no_tolerance", "partial"), status
    node_sql.execute(access[names[0]], "INSERT INTO live.t VALUES (2)")
    result = _deploy(path, files)
    assert result["state"] == "ok", result
    assert rows(names[1]) == ["1", "2"]
    print("rejoin stages:", [s["name"] for s in result["stages"] if s["status"] == "succeeded"])

    # every member stopped: deploy bootstraps from the furthest and keeps the data
    for member in names:
        access[member].service("mariadb", "stop")
    assert _status(files, deployment_id)["sets"]["main"]["state"] == "unavailable"
    result = _deploy(path, files)
    assert result["state"] == "ok", result
    print("recovery stages:", [s["name"] for s in result["stages"] if s["status"] == "succeeded"])
    assert rows(names[0]) == ["1", "2"] and rows(names[2]) == ["1", "2"]

    # two members killed: the survivor has no quorum; deploy re-forms it there
    writer = result["sets"]["main"]["writer"]
    node_sql.execute(access[writer], "INSERT INTO live.t VALUES (3)")
    survivor = names[1]
    for member in names:
        if member != survivor:
            access[member].service("mariadb", "kill")
    # the survivor drops out of the primary component once it gives the others up (evs.inactive_timeout)
    for _ in range(90):
        status = _status(files, deployment_id)
        if status["sets"]["main"]["state"] != "no_tolerance":
            break
        time.sleep(1)
    assert status["state"] == "down" and status["sets"]["main"]["state"] == "no_quorum", status
    assert [m["view"] for m in status["sets"]["main"]["members"] if m["node"] == survivor] == ["non_primary"]
    result = _deploy(path, files)
    assert result["state"] == "ok", result
    stages = [s["name"] for s in result["stages"] if s["status"] == "succeeded"]
    print("quorum stages:", stages)
    assert f"Re-form the quorum of `main` on {survivor}" in stages
    assert all(rows(member) == ["1", "2", "3"] for member in names)

    snapshot = ended(deployments.delete_deployment(path, "local", confirm=f"{name}/local", delete_data=True,
                                                   confirm_delete_data=f"{name}/local", store=files),
                     timeout=300)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    with engine_lib.EngineClient(engine_lib.discover()) as engine:
        left = {"dba_deployment": deployment_id}
        assert engine.containers(left) == [] and engine.volumes(left) == [] and engine.networks(left) == []
    assert files.list_records() == []
