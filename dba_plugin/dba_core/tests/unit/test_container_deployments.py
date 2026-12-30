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

"""Tests for the topology tools on a container target: the plan, deploy,
the status and resources and delete, through the container vendor and its
provisioner, against the engine of :mod:`..fake_docker`."""

# cSpell:ignore mysqlsh MariaDB

import io
import os
import tarfile

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments, operations, store as store_lib
from dba_plugin.dba_core.lib.cluster import server, tls
from dba_plugin.dba_core.lib.container import provider as container_provider
from dba_plugin.dba_core.lib.container.provider import ContainerProvider
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests.fake_cloud import FakeTask
from dba_plugin.dba_core.tests.fake_docker import docker, packages  # noqa: F401 - the fixtures
from dba_plugin.dba_core.tests.fake_server import serve
from dba_plugin.dba_core.tests.fixtures import AN_AGENT, add_garbd, task_ended as ended
from dba_plugin.vendor_container.vendor import ContainerEngine

NODES = ["shop-local-db-1", "shop-local-db-2", "shop-local-db-3"]


@pytest.fixture
def engine(docker, packages, monkeypatch):
    """The fake engine, which every container vendor the tools open talks to,
    a server behind each node (:func:`serve`)."""
    serve(docker)
    monkeypatch.setattr(operations, "POLL_INTERVAL", 0)
    operations.close_vendors()
    task_manager.clear()
    yield docker
    for task in task_manager.list_tasks():
        task.cancel()
    task_manager.clear()
    operations.close_vendors()


@pytest.fixture
def files(tmp_path):
    return store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))


@pytest.fixture
def project(tmp_path):
    """A Galera topology of three database nodes on the local engine, its
    MariaDB published from port 13306 on."""
    folder = tmp_path / "shop"
    folder.mkdir()
    path = str(folder / "shop.topology.json")
    document = doc_lib.new_document("shop", "11.8")
    document["targets"]["local"]["publish"] = {"mariadb": 13306}
    doc_lib.save(path, document)
    return path


def deploy(project, files, **kwargs) -> dict:
    snapshot = ended(deployments.run_action("deploy", project, "local", store=files, **kwargs))
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    return snapshot["result"]


def the_record(files) -> dict:
    [record] = files.list_records()
    return record


def node_containers(docker) -> dict:
    return {c["Name"].lstrip("/"): c for c in docker.containers.values()}


# --- The plan ------------------------------------------------------------------------


def test_the_plan_builds_the_image_and_creates_network_volumes_and_nodes(engine, project, files):
    plan = deployments.get_deployment(project, "local", detail="plan", store=files)
    assert plan["blocked"] == [] and plan["deployment_id"] is None
    assert plan["action_class"] == "change", "nothing on the user's engine is billed"
    assert all("price_hint" not in c for c in plan["changes"])
    assert [(c["what"], c["name"]) for c in plan["changes"]] == [
        ("image", plan["changes"][0]["name"]), ("network", "shop-local"),
        ("volume", "shop-local-db-1-data"), ("volume", "shop-local-db-1-tls"), ("container", "shop-local-db-1"),
        ("volume", "shop-local-db-2-data"), ("volume", "shop-local-db-2-tls"), ("container", "shop-local-db-2"),
        ("volume", "shop-local-db-3-data"), ("volume", "shop-local-db-3-tls"), ("container", "shop-local-db-3"),
        *[("component", f"{n}/mariadb") for n in NODES], *[("certificate", n) for n in NODES]]
    assert plan["changes"][0]["name"].startswith("mariadb-dba-node:11.8.10-")
    assert engine.containers == {} and engine.builds == [], "a plan changes nothing"


def _with_arbiter(project):
    document = doc_lib.load(project)
    document["design"]["groups"]["db"]["count"] = 2
    document["design"]["groups"]["arb"] = {"components": ["garbd"], "count": 1, "set": "main"}
    doc_lib.save(project, document)


def test_an_arbitrator_node_gets_a_tls_volume_but_no_data_volume(engine, project, files):
    # garbd runs in a container of its own, which sees the node's TLS files only through the node's volumes
    _with_arbiter(project)
    plan = deployments.get_deployment(project, "local", detail="plan", store=files)
    assert plan["blocked"] == [], plan["blocked"]
    volumes = [c["name"] for c in plan["changes"] if c["what"] == "volume"]
    assert "shop-local-arb-1-tls" in volumes and "shop-local-arb-1-data" not in volumes


def test_an_arbitrators_node_runs_from_an_image_of_garbd_alone(engine, project, tmp_path):
    _with_arbiter(project)
    add_garbd(tmp_path)
    provider = ContainerProvider(ContainerEngine(), "dp-1")
    plan = provider.plan(doc_lib.load(project), "local")
    assert plan.blocked == []
    server_image, garbd_image = [c.name for c in plan.changes if c.object_type == "image"]
    assert garbd_image.startswith("mariadb-dba-garbd:26.4.27.1-")
    wanted = {c.name: c.settings["image"] for c in plan.changes if c.object_type == "containers"}
    assert wanted == {"shop-local-db-1": server_image, "shop-local-db-2": server_image,
                      "shop-local-arb-1": garbd_image}
    provider.apply(plan.changes, FakeTask())
    [_, build] = engine.builds
    with tarfile.open(fileobj=io.BytesIO(build["context"])) as context:
        assert sorted(context.getnames()) == ["Dockerfile", "garbd.tar.gz"]
        dockerfile = context.extractfile("Dockerfile").read().decode()
        assert context.extractfile("garbd.tar.gz").read() == b"26.4.27.1"
    assert "/opt/garbd/bin/garbd --version" in dockerfile and "mariadbd" not in dockerfile
    add_garbd(tmp_path, "26.4.28.1")
    assert provider.plan(doc_lib.load(project), "local").changes == [], "a node keeps the garbd it has"


def test_a_node_that_becomes_a_database_node_leaves_the_arbitrators_image(engine, project, tmp_path):
    _with_arbiter(project)
    add_garbd(tmp_path)
    provider = ContainerProvider(ContainerEngine(), "dp-1")
    provider.apply(provider.plan(doc_lib.load(project), "local").changes, FakeTask())
    document = doc_lib.load(project)
    document["design"]["groups"]["arb"]["components"] = ["mariadb"]
    [node] = [c for c in provider.plan(document, "local").changes if c.name == "shop-local-arb-1"]
    assert node.op == "replace" and node.settings["image"].startswith("mariadb-dba-node:")


def test_an_arbitrators_node_made_without_garbd_is_made_again_once_there_is_a_package(engine, project, tmp_path):
    _with_arbiter(project)
    provider = ContainerProvider(ContainerEngine(), "dp-1")
    plan = provider.plan(doc_lib.load(project), "local")
    assert len([c for c in plan.changes if c.object_type == "image"]) == 1, "the server's image stands in"
    provider.apply(plan.changes, FakeTask())
    assert provider.plan(doc_lib.load(project), "local").changes == []
    add_garbd(tmp_path)
    image, node = provider.plan(doc_lib.load(project), "local").changes
    assert image.name.startswith("mariadb-dba-garbd:") and (node.op, node.name) == ("replace", "shop-local-arb-1")
    assert "The installed programs of shop-local-arb-1 differ" in node.reason


def test_what_the_engine_cannot_host_blocks_the_plan(engine, project, files):
    engine.memory = 1024 ** 3
    engine.add_container("someone-elses", ports={3306: 13307})
    plan = deployments.get_deployment(project, "local", detail="plan", store=files)
    [memory, port] = [b["message"] for b in plan["blocked"]]
    assert "memory" in memory and "13307" in port and "someone-elses" in port
    with pytest.raises(DbaError, match="`shop/local` cannot be deployed: "):
        deployments.run_action("deploy", project, "local", store=files)
    assert files.list_records() == [] and engine.builds == []


def test_mariadb_is_published_from_3310_without_a_publish_setting(project):
    document = doc_lib.load(project)
    del document["targets"]["local"]["publish"]
    nodes = [(f"shop-local-db-{i}", ["mariadb"]) for i in (1, 2, 3)] + [("shop-local-web-1", ["nginx"])]
    ports, _, _ = container_provider._host_ports(document, "local", nodes)
    assert ports == {"shop-local-db-1": {"3306": 3310}, "shop-local-db-2": {"3306": 3311},
                     "shop-local-db-3": {"3306": 3312}}
    document["targets"]["local"]["publish"] = {}
    assert container_provider._host_ports(document, "local", nodes)[0] == {}


def test_a_node_keeps_the_host_port_it_is_published_on(project):
    document = doc_lib.load(project)
    del document["targets"]["local"]["publish"]
    nodes = [(f"shop-local-db-{i}", ["mariadb"]) for i in (1, 2, 3)]
    # db-2 was shifted to 3312 while a program held 3311, db-3 to 3313
    current = {"shop-local-db-2": {"3306": 3312}, "shop-local-db-3": {"3306": 3313}}
    ports, _, not_applied = container_provider._host_ports(document, "local", nodes, None, current)
    assert ports == {"shop-local-db-1": {"3306": 3310}, "shop-local-db-2": {"3306": 3312},
                     "shop-local-db-3": {"3306": 3313}}
    assert [e["name"] for e in not_applied] == ["shop-local-db-2/mariadb", "shop-local-db-3/mariadb"]
    assert "stays on the host port 3312" in not_applied[0]["message"]


def test_a_port_a_program_of_this_machine_holds_is_passed_over(engine, project, files):
    engine.held_ports = {13306, 13308}
    plan = deployments.get_deployment(project, "local", detail="plan", store=files)
    assert plan["blocked"] == []
    notes = [n["message"] for n in plan["not_applied"] if n["what"] == "publish"]
    assert notes == ["The host port 13306 is held by a program on this machine: `mariadb` of shop-local-db-1 is "
                     "published on 13307.",
                     "The host port 13307 is taken by `mariadb` of shop-local-db-1: `mariadb` of shop-local-db-2 "
                     "is published on 13309.",
                     "The host port 13308 is held by a program on this machine: `mariadb` of shop-local-db-3 is "
                     "published on 13310."]
    deploy(project, files)
    containers = node_containers(engine)
    assert [containers[n]["HostConfig"]["PortBindings"]["3306/tcp"][0]["HostPort"] for n in NODES] == [
        "13307", "13309", "13310"]
    # its own ports are the deployment's, not a program's: the next plan keeps them
    engine.held_ports |= {13307, 13309, 13310}
    plan = deployments.get_deployment(project, "local", detail="plan", store=files)
    assert plan["changes"] == [] and plan["in_sync"] is True


def test_a_remote_engine_is_not_asked_about_this_machines_ports(project):
    from dba_plugin.dba_core.lib.container import preflight
    from dba_plugin.dba_core.lib.container.engine import Endpoint

    assert preflight.is_local(Endpoint("unix:///var/run/docker.sock", "default"))
    assert preflight.is_local(Endpoint("tcp://127.0.0.1:2375", "setting"))
    assert not preflight.is_local(Endpoint("tcp://docker.example.com:2376", "setting"))


def test_a_port_the_engine_lacks_a_component_for_is_not_applied(engine, project, files):
    document = doc_lib.load(project)
    document["design"]["groups"]["proxy"] = {"components": ["rest_daemon"], "count": 1}
    document["targets"]["local"]["publish"]["rest_daemon"] = 18443
    doc_lib.save(project, document)
    plan = deployments.get_deployment(project, "local", detail="plan", store=files)
    assert plan["blocked"] == [], plan["blocked"]
    assert {"what": "publish", "name": "rest_daemon",
            "message": "`rest_daemon` is not published: its port comes with the component."} in plan["not_applied"]


# --- Deploy ----------------------------------------------------------------------------


def test_a_deploy_holds_the_engines_port_lock_until_its_containers_exist_and_waits_for_anothers(
        engine, project, files, monkeypatch):
    deploy(project, files)
    folder = os.path.join(os.path.dirname(files.records_path), store_lib.LOCKS_FOLDER)
    [name] = {f.split(".")[0] for f in os.listdir(folder) if f.startswith("container-engine-")}
    assert files.get_lock(name) is None, "taken by the deploy, released once its containers exist"

    # another deploy on the same engine holds it: this one waits, then gives up
    files.take_lock(name, {"token": "other", "holder": "someone@elsewhere", "action": "deploy",
                           "started": store_lib.timestamp(), "expires": "2999-01-01T00:00:00Z"})
    monkeypatch.setattr(deployments, "SHARED_LOCK_WAIT_SECONDS", 0)
    document = doc_lib.load(project)
    document["design"]["groups"]["db"]["count"] = 4
    doc_lib.save(project, document)
    snapshot = ended(deployments.run_action("deploy", project, "local", store=files))
    assert snapshot["status"] != task_manager.COMPLETED
    assert "Another deploy on the same container engine has held its ports" in str(snapshot), snapshot
    assert "shop-local-db-4" not in node_containers(engine), "nothing created without the lock"


def test_deploy_runs_the_node_containers_and_records_the_deployment(engine, project, files, packages):
    result = deploy(project, files)
    assert [n["name"] for n in result["nodes"]] == NODES
    assert "has 3 nodes at Container engine" in result["summary"]
    assert packages == [("11.8.10", "linux-arm64")] and len(engine.builds) == 1

    record = the_record(files)
    deployment_id = record["deployment_id"]
    assert record["vendor"] == "container" and record["design_revision"]
    assert "local" not in doc_lib.load(project)["deployments"], "a container deployment is this machine's own"
    assert files.get_lock(deployment_id) is None

    containers = node_containers(engine)
    assert sorted(containers) == sorted(NODES + [f"{n}-mariadb" for n in NODES]), "each with its server"
    first = containers["shop-local-db-1"]
    assert first["State"]["Status"] == "running"
    assert first["Config"]["Labels"]["dba_deployment"] == deployment_id
    assert first["Config"]["Labels"]["dba_managed"] == "true"
    assert first["HostConfig"]["PortBindings"] == {"3306/tcp": [{"HostIp": "127.0.0.1", "HostPort": "13306"}]}
    assert node_containers(engine)["shop-local-db-3"]["HostConfig"]["PortBindings"] == {
        "3306/tcp": [{"HostIp": "127.0.0.1", "HostPort": "13308"}]}
    assert sorted(v["Name"] for v in engine.volumes.values()) == sorted(f"{n}-{v}" for n in NODES for v in ("data", "tls"))
    assert [n["Name"] for n in engine.networks.values()] == ["shop-local"]

    plan = deployments.get_deployment(project, "local", detail="plan", store=files)
    assert plan["changes"] == [] and plan["in_sync"] is True


def test_the_status_and_resources_of_a_container_deployment(engine, project, files):
    deploy(project, files)
    deployment_id = the_record(files)["deployment_id"]
    status = deployments.get_deployment(deployment_id=deployment_id, store=files)
    assert status["name"] == "shop/local" and status["vendor"] == "container"
    assert [(n["name"], n["state"]) for n in status["nodes"]] == [(n, "ready") for n in NODES]
    assert all(n["private_address"] for n in status["nodes"])
    resources = deployments.get_deployment(project, "local", detail="resources", store=files)["resources"]
    assert sorted(resources) == ["containers", "networking", "volumes"]
    history = deployments.get_deployment(project, "local", detail="history", store=files)
    assert [(r["action"], r["status"]) for r in history["records"]] == [("deploy", "succeeded")]


def test_an_agent_may_deploy_containers(engine, project, files):
    deploy(project, files, caller=AN_AGENT)
    assert the_record(files)["design_revision"]


def _count(project, count) -> None:
    document = doc_lib.load(project)
    document["design"]["groups"]["db"]["count"] = count
    doc_lib.save(project, document)


def test_scaling_down_keeps_the_data_volume(engine, project, files):
    _count(project, 4)
    deploy(project, files)
    _count(project, 3)
    plan = deployments.get_deployment(project, "local", detail="plan", store=files)
    assert [(c["op"], c["what"], c["name"]) for c in plan["changes"]] == [
        ("delete", "container", "shop-local-db-4"), ("delete", "container", "shop-local-db-4-mariadb"),
        ("leave", "member", "shop-local-db-4/mariadb")] + [
        ("configure", "component", f"{n}/mariadb") for n in NODES], "the members' cluster address names three"
    assert any(n["what"] == "volume" and n["name"] == "shop-local-db-4-data" for n in plan["not_applied"])
    deploy(project, files)
    assert sorted(node_containers(engine)) == sorted(NODES + [f"{n}-mariadb" for n in NODES])
    assert len(engine.volumes) == 8, "the removed node's data and TLS volumes are kept"


def test_a_changed_port_creates_the_node_container_again(engine, project, files):
    deploy(project, files)
    document = doc_lib.load(project)
    document["targets"]["local"]["publish"]["mariadb"] = 23306
    doc_lib.save(project, document)
    plan = deployments.get_deployment(project, "local", detail="plan", store=files)
    assert [(c["op"], c["name"]) for c in plan["changes"]] == [("replace", n) for n in NODES] + [
        ("install", f"{n}/mariadb") for n in NODES], "the keys and certificates stay on the TLS volumes"
    kept = {n: engine.files(n)[tls.KEY_FILE]["data"] for n in NODES}
    authority = engine.files(NODES[0])[tls.AUTHORITY_KEY]["data"]
    result = deploy(project, files)
    assert result["state"] == "ok", result
    containers = node_containers(engine)
    assert containers["shop-local-db-2"]["HostConfig"]["PortBindings"] == {
        "3306/tcp": [{"HostIp": "127.0.0.1", "HostPort": "23307"}]}
    for n in NODES:   # the components join the new node container's namespace, and run in it
        component = containers[f"{n}-mariadb"]
        assert component["HostConfig"]["NetworkMode"] == f"container:{containers[n]['Id']}"
        assert component["State"]["Status"] == "running"
    assert {n: engine.files(n)[tls.KEY_FILE]["data"] for n in NODES} == kept
    assert engine.files(NODES[0])[tls.AUTHORITY_KEY]["data"] == authority, "the same authority"


def test_the_endpoint_of_the_target_opens_the_vendor_and_is_remembered(engine, project, files, monkeypatch):
    opened = []
    real = operations.open_vendor

    def open_vendor(name, project=None, context=None, endpoint=None):
        opened.append(endpoint)
        return real(name, project, context, endpoint=endpoint)

    monkeypatch.setattr(operations, "open_vendor", open_vendor)
    document = doc_lib.load(project)
    document["targets"]["local"]["endpoint"] = "unix:///fake/docker.sock"
    doc_lib.save(project, document)
    deploy(project, files)
    assert opened == [{"url": "unix:///fake/docker.sock"}]
    assert the_record(files)["endpoint"] == {"url": "unix:///fake/docker.sock"}


# --- The engine on a container target ---------------------------------------------------


@pytest.fixture
def single(tmp_path):
    """An async topology of one database node on the local engine."""
    folder = tmp_path / "solo"
    folder.mkdir()
    path = str(folder / "solo.topology.json")
    document = doc_lib.new_document("solo", "11.8", kind="async", nodes=1)
    document["design"]["sets"]["main"]["options"] = {"innodb_buffer_pool_size": "64M"}
    doc_lib.save(path, document)
    return path


SOLO = "solo-local-db-1"


def test_the_plan_of_a_single_node_installs_its_server(engine, single, files):
    plan = deployments.get_deployment(single, "local", detail="plan", store=files)
    assert plan["changes"][-2:] == [
        {"op": "install", "what": "component", "name": f"{SOLO}/mariadb", "billed": False, "set": "main",
         "reason": "A new member: deploy sets up its server."},
        {"op": "issue", "what": "certificate", "name": SOLO, "billed": False, "set": "main",
         "reason": "A new member gets a certificate of the deployment's authority."}]
    assert not any(n["what"] == "components" for n in plan["not_applied"]), "the engine sets up the components"


def test_deploy_sets_up_a_single_node_and_its_status_is_ok(engine, single, files):
    servers = serve(engine)
    result = deploy(single, files)
    assert result["state"] == "ok", result
    assert result["summary"] == "`solo/local` has 1 node at Container engine; it is ok."
    component = node_containers(engine)[f"{SOLO}-mariadb"]
    assert component["State"]["Status"] == "running"
    assert component["Config"]["Cmd"] == server.SERVICE_COMMAND and component["Config"]["User"] == "mysql"
    assert component["HostConfig"]["NetworkMode"] == f"container:{node_containers(engine)[SOLO]['Id']}"
    config = component["files"]["/etc/my.cnf"]["data"].decode()
    assert "server_id=10" in config and "innodb_buffer_pool_size=64M" in config
    assert "\nbind_address=0.0.0.0\n" in config, "a container node's namespace is its own"
    assert servers[SOLO].initialized and servers[SOLO].variables["read_only"] == "0"

    record = the_record(files)
    assert record["server_ids"] == {"main": {SOLO: 10}} and record["sets"] == {"main": "async"}
    [history] = deployments.get_deployment(single, "local", detail="history", store=files)["records"]
    assert [s["status"] for s in history["stages"]][:3] == ["succeeded"] * 3
    assert [s["name"] for s in history["stages"]][:3] == [
        f"Make the deployment's certificate authority on {SOLO}", f"Write the trusted authorities on {SOLO}",
        f"Issue the certificate of {SOLO} (it has no certificate yet)"]

    status = deployments.get_deployment(deployment_id=record["deployment_id"], store=files)
    assert status["state"] == "ok" and status["sets"]["main"]["writer"] == SOLO
    assert status["sets"]["main"]["version"] == "11.8.10"
    assert status["nodes"][0]["components"] == [{"id": f"{SOLO}/mariadb", "component": "mariadb",
                                                 "state": "running"}]
    plan = deployments.get_deployment(single, "local", detail="plan", store=files)
    assert plan["changes"] == [] and plan["in_sync"] is True


def test_deploying_a_single_node_again_completes_what_is_missing(engine, single, files):
    servers = serve(engine)
    deploy(single, files)
    again = deploy(single, files)
    assert {s["status"] for s in again["stages"]} == {"skipped"}

    engine.by_name(f"{SOLO}-mariadb")["State"].update(Status="exited", ExitCode=137)
    status = deployments.get_deployment(single, "local", store=files)
    assert status["state"] == "down" and status["sets"]["main"]["members"][0]["state"] == "offline"
    plan = deployments.get_deployment(single, "local", detail="plan", store=files)
    assert [(c["op"], c["reason"]) for c in plan["changes"]] == [
        ("configure", "Its server is failed: deploy starts it.")]
    deploy(single, files)
    assert deployments.get_deployment(single, "local", store=files)["state"] == "ok"
    assert servers[SOLO].initialized


def test_a_deleted_single_node_leaves_nothing_but_its_volumes(engine, single, files):
    serve(engine)
    deploy(single, files)
    snapshot = ended(deployments.run_action("delete", single, "local", confirm="solo/local", store=files))
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert engine.containers == {} and engine.networks == {} and len(engine.volumes) == 2


def test_node_access_to_a_container_node(engine, project, files):
    deploy(project, files)
    vendor = ContainerEngine()
    try:
        provider = ContainerProvider(vendor, the_record(files)["deployment_id"])
        node = provider.nodes()[0]
        access = provider.access(node)
        assert access.run(["true"]).exit_code == 0
        assert access.service("mariadb", "status") == "running", "the engine set up its server"
    finally:
        vendor.close()


# --- Delete ----------------------------------------------------------------------------


def test_delete_keeps_the_data_volumes_for_the_next_deploy(engine, project, files):
    deploy(project, files)
    deployment_id = the_record(files)["deployment_id"]
    snapshot = ended(deployments.run_action("delete", project, "local", confirm="shop/local", store=files))
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert sorted(snapshot["result"]["kept_volumes"]) == sorted(f"{n}-{v}" for n in NODES for v in ("data", "tls"))
    assert engine.containers == {} and engine.networks == {} and len(engine.volumes) == 6
    assert files.list_records() == []

    builds = len(engine.builds)
    deploy(project, files)
    assert the_record(files)["deployment_id"] == deployment_id, "the kept volumes' deployment is taken again"
    assert len(engine.builds) == builds, "the node image is there already"


def test_delete_with_its_data(engine, project, files):
    deploy(project, files)
    snapshot = ended(deployments.run_action("delete", project, "local", confirm="shop/local", store=files,
                                            options={"delete_data": True, "confirm_delete_data": "shop/local"}))
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert engine.containers == {} and engine.volumes == {} and engine.networks == {}
    assert engine.images, "the node image stays for the next deployment"
