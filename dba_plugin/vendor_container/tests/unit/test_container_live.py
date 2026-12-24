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


def test_node_commands_on_a_single_node(opened, run, tmp_path):
    """Stop, start, restart and kill of a single node's server, each
    reflected by the status, then a deploy completing what was killed.
    Publishes nothing, so that it meets no other run on a host port."""
    name = f"n{secrets.token_hex(3)}"
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder / f"{name}.topology.json")
    document = doc_lib.new_document(name, "11.8", kind="async", nodes=1)
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    document["targets"]["local"]["publish"] = {}
    doc_lib.save(path, document)
    files = store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))
    node = f"{name}-local-db-1"

    def act(action, **scope):
        snapshot = ended(deployments.change_deployment(action, path, "local", store=files, **scope), timeout=600)
        assert snapshot["status"] == task_manager.COMPLETED, snapshot
        return snapshot["result"]

    try:
        result = act("deploy")
        assert result["state"] == "ok", result

        stopped = act("stop", node=node)
        assert stopped["nodes"][0]["components"][0]["state"] == "stopped", stopped
        assert stopped["sets"]["main"]["members"][0]["state"] == "offline" and stopped["state"] == "down"

        started = act("start", node=node)
        assert started["state"] == "ok" and started["sets"]["main"]["writer"] == node, started

        restarted = act("restart", component=f"{node}/mariadb")
        assert restarted["state"] == "ok", restarted

        killed = act("kill", node=node)
        assert killed["nodes"][0]["components"][0]["state"] == "failed", killed
        assert killed["state"] == "down"
        status = deployments.get_deployment(path, "local", store=files)
        assert status["nodes"][0]["components"][0]["state"] == "failed", "a killed server is not started again"
        logs = deployments.get_deployment(path, "local", detail="logs", component=f"{node}/mariadb", lines=20,
                                          store=files)
        assert logs["lines"], logs

        again = act("deploy")
        assert again["state"] == "ok", again
        history = deployments.get_deployment(path, "local", detail="history", store=files)["records"]
        assert [(r["action"], r["status"]) for r in history] == [
            (action, "succeeded") for action in ("deploy", "kill", "restart", "start", "stop", "deploy")]
    finally:
        if files.list_records():
            snapshot = ended(deployments.delete_deployment(path, "local", confirm=f"{name}/local", delete_data=True,
                                                           confirm_delete_data=f"{name}/local", store=files),
                             timeout=300)
            assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert files.list_records() == []
