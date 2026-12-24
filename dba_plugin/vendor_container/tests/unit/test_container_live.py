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

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments, object_types as types, operations, store as store_lib
from dba_plugin.dba_core.lib.access.base import FileExists
from dba_plugin.dba_core.lib.access.container import ContainerAccess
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


def test_commands_stream_and_files_copy_into_a_container(run, tmp_path):
    """Streaming on the engine itself: output as it comes, input written
    later, a cancel that kills what the command started, and a local file
    streamed into place."""
    name = f"t{secrets.token_hex(3)}-stream"
    with engine_lib.EngineClient(engine_lib.discover(), labels=run) as engine:
        engine.create_container(name, {"Image": "debian:13-slim", "Cmd": ["sleep", "infinity"],
                                       "Labels": dict(run), "HostConfig": {"Init": True}})
        engine.start(name)
        node = ContainerAccess({"name": name, "labels": {}}, engine, run)

        seen = []
        command = node.start(["sh", "-c", "echo one; sleep 0.3; echo two >&2; exit 3"],
                             on_output=lambda stream, data: seen.append((stream, data)))
        state = command.wait(30)
        assert (state["exit_code"], state["cancelled"]) == (3, False)
        assert seen == [("stdout", b"one\n"), ("stderr", b"two\n")]

        typed = node.start(["sh", "-c", "read line; echo got:$line"])
        typed.write(b"secret\n")
        typed.close_stdin()
        assert typed.wait(30)["exit_code"] == 0 and typed.read_new()["stdout"] == b"got:secret\n"

        hanging = node.start(["sh", "-c", "sleep 300 & sleep 300; echo never"])
        assert hanging.wait(0.5) is None
        hanging.cancel()
        state = hanging.wait(30)
        assert (state["cancelled"], state["exit_signal"]) == (True, "KILL")
        left = node.run(["sh", "-c", "for f in /proc/[0-9]*/cmdline; do tr '\\0' ' ' < $f; echo; done "
                                     "| grep -c '^sleep 300' || true"])
        assert left.stdout.strip() == b"0", "the cancel killed the command's children too"

        local = tmp_path / "package"
        local.write_bytes(secrets.token_bytes(3 * 1024 * 1024 + 7))
        progress = []
        state = node.put_local_file(str(local), "/opt/package", mode=0o640, owner="nobody",
                                    on_progress=lambda done, total: progress.append(done)).wait(120)
        assert (state["state"], state["bytes_done"]) == ("done", local.stat().st_size)
        assert progress[-1] == local.stat().st_size
        assert node.get_file("/opt/package") == local.read_bytes()
        listing = node.run(["sh", "-c", "stat -c '%a %U' /opt/package; ls -A /opt"]).stdout.decode()
        assert listing == "640 nobody\npackage\n", "nothing is left aside"
        with pytest.raises(FileExists):
            node.put_local_file(str(local), "/opt/package", exclusive=True).wait(120)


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
