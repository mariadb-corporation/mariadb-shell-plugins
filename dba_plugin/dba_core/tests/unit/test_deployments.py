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

"""Tests for the topology tools on top of the provisioner: the plan, the
status and resources of a deployment, deploy and delete as tasks, with the
lock, the records and the history. The vendor is the in-memory one of
:mod:`..fake_cloud`, opened wherever the tools open a vendor."""

# cSpell:ignore mysqlsh MariaDB

import json
import time

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib.access import host_keys
from dba_plugin.dba_core.lib.access.ssh import HostKeyChanged
from dba_plugin.dba_core.lib import deployments, operations, provider as provider_lib, store as store_lib
from dba_plugin.dba_core.lib.access.base import FileMissing, Result
from dba_plugin.dba_core.lib.access.fake import FakeAccess
from dba_plugin.dba_core.lib.cluster import management, workbench
from dba_plugin.dba_core.lib.cluster import engine as engine_lib
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib import policy as policy_lib
from dba_plugin.dba_core.lib.policy import BilledRefusal, DefaultPolicy
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests.fake_cloud import fake_vendor, shop, ssh_key
from dba_plugin.dba_core.tests.fixtures import AN_AGENT, task_ended as ended

@pytest.fixture
def cloud(monkeypatch):
    """The fake vendor, which every vendor the tools open is."""
    vendor = fake_vendor()
    monkeypatch.setattr(operations, "open_vendor", lambda name, project=None, context=None: vendor)
    monkeypatch.setattr(operations, "shared_vendor", lambda name, project=None, context=None: vendor)
    monkeypatch.setattr(operations, "POLL_INTERVAL", 0)
    task_manager.clear()
    yield vendor
    for task in task_manager.list_tasks():
        task.cancel()
    task_manager.clear()


class _Vms:
    """Node access to the fake cloud's VMs, as the engine meets them before
    anything runs on them - each node's :class:`FakeAccess` answers that its
    server is missing - with the install step and the engine's deploy
    recorded in place of what they do, and the store keeping the lock."""

    def __init__(self):
        self.accesses = {}
        self.prepared, self.new = [], []
        self.deployed = []
        self.logins = []

    def access(self, provider, node, **kwargs):
        self.logins.append(provider.login)
        if node["name"] not in self.accesses:
            self.accesses[node["name"]] = (
                FakeAccess(node).stub("service", answer="missing").stub("get_file", raises=FileMissing("none"))
                .stub("run", answer=Result(1, b"", b"ERROR 2002 (HY000): Can't connect to local server"))
                .stub("run", argv=["uname", "-m"], answer="x86_64\n")
                .stub("run", argv=workbench._LOOK, answer="---\n---\n")   # nothing of it there
                .stub("run", argv=management._LOOK, answer="---\n" * 4 + "LoadState=not-found\nActiveState=inactive\n"))
        return self.accesses[node["name"]]

    def prepare(self, provider, task, stages, sets, nodes, new=None):
        self.prepared.append(sorted(n["name"] for name in sets for n in nodes.members(name)))
        self.new.append(sorted(new or ()))
        return []

    def deploy(self, task, sets, nodes, remembered=None, remember=None, design=None, keep_trusted=None):
        self.deployed.append(sorted(sets))
        return engine_lib.Outcome()


@pytest.fixture(autouse=True)
def vms(monkeypatch):
    fake = _Vms()
    monkeypatch.setattr(provider_lib.NodeProvider, "access", lambda provider, node, **kw: fake.access(provider, node))
    monkeypatch.setattr(provider_lib.NodeProvider, "prepare", lambda provider, *args: fake.prepare(provider, *args))
    monkeypatch.setattr(provider_lib.NodeProvider, "node_lock", lambda self, nodes, sets, avoid=(): None)
    monkeypatch.setattr(engine_lib, "deploy", fake.deploy)
    return fake


@pytest.fixture
def files(tmp_path):
    return store_lib.FileStore(str(tmp_path / "store" / "deployments.json"))


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "shop"
    folder.mkdir()
    path = str(folder / "shop.topology.json")
    doc_lib.save(path, doc_lib.with_deployment_ids(shop()))
    return path


def deploy(project, files, **kwargs) -> dict:
    snapshot = ended(deployments.run_action("deploy", project, "test", store=files, **kwargs))
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    return snapshot["result"]


def the_record(files) -> dict:
    [record] = files.list_records()
    return record


# --- The plan ------------------------------------------------------------------------


def test_the_plan_of_a_target_not_deployed_is_everything_to_create(cloud, project, files):
    plan = deployments.get_deployment(project, "test", detail="plan", store=files)
    assert plan["deployment_id"] is None and plan["name"] == "shop/test"
    assert plan["action_class"] == "provision" and plan["blocked"] == [] and plan["in_sync"] is False
    assert [c["what"] for c in plan["changes"]][:4] == ["network", "firewall", "placement_group", "ssh_key"]
    assert {c["name"]: c.get("price_hint") for c in plan["changes"] if c["what"] == "vm"} == {
        "shop-test-db-1": "cx32", "shop-test-db-2": "cx32", "shop-test-mgmt-1": "cx22", "shop-test-proxy-1": "cx22"}
    assert ("install", "component", "shop-test-db-1/mariadb") in {
        (c["op"], c["what"], c["name"]) for c in plan["changes"]}, "the engine's part follows the provisioner's"
    assert "components" not in [n["what"] for n in plan["not_applied"]], "the engine runs on VMs"
    assert cloud.created == [], "a plan changes nothing"


def test_validation_errors_block_the_plan(cloud, project, files):
    document = doc_lib.load(project)
    del document["targets"]["test"]["ssh_sources"]
    doc_lib.save(project, document)
    plan = deployments.get_deployment(project, "test", detail="plan", store=files)
    assert plan["changes"] == [] and [b["what"] for b in plan["blocked"]] == ["validation"]
    with pytest.raises(DbaError, match="`shop/test` cannot be deployed: "):
        deployments.run_action("deploy", project, "test", store=files)
    assert files.list_records() == [] and cloud.created == []


# --- Deploy ----------------------------------------------------------------------------


def test_deploy_creates_the_nodes_and_records_the_deployment(cloud, project, files, vms):
    result = deploy(project, files)
    assert len(result["nodes"]) == 4 and result["findings"] == []
    assert result["state"] == "degraded", "the fake nodes say their servers are missing"
    assert "has 4 nodes at Fake Cloud; it is degraded." in result["summary"]
    assert vms.prepared == [["shop-test-db-1", "shop-test-db-2"]] and vms.deployed == [["main"]], \
        "the install step runs on the database nodes before the engine"
    assert len(vms.new[0]) == 4, "the nodes the deploy made are waited for"
    record = the_record(files)
    assert record["ssh_keys"] == [ssh_key()] and record["jump_host"] is None, \
        "the record tells how to log in to the nodes without the file"
    revision = doc_lib.design_revision(doc_lib.load(project), "test")
    assert record["design_revision"] == revision and record["topology_path"] == project
    entry = doc_lib.load(project)["deployments"]["test"]
    assert {key: value for key, value in entry.items() if key != "host_keys"} == {
        "deployment_id": record["deployment_id"], "vendor": "hetzner", "project": "shop-test",
        "design_revision": revision}, "a colleague's shell finds it through the file"
    assert sorted(entry["host_keys"]) == [n["name"] for n in result["nodes"]], "and the host keys of its nodes"
    assert files.get_lock(record["deployment_id"]) is None, "the lock goes with the task"
    [history] = files.list_history(record["deployment_id"])
    assert (history["action"], history["status"]) == ("deploy", "succeeded") and history["summary"]
    deploy(project, files)
    assert vms.new[-1] == [], "a later deploy made none: a node that does not answer is passed over"

    assert deployments.get_topology(project, store=files)["targets"]["test"]["in_sync"] is True
    plan = deployments.get_deployment(project, "test", detail="plan", store=files)
    assert [c["what"] for c in plan["changes"]] == ["component"] * 3 and plan["action_class"] == "change", \
        "the vendor objects are there; the fake nodes still say their servers and the monitoring are missing"


def test_the_status_and_resources_of_a_deployment_are_read_by_id_too(cloud, project, files):
    deploy(project, files)
    deployment_id = the_record(files)["deployment_id"]
    status = deployments.get_deployment(deployment_id=deployment_id, store=files)
    assert status["name"] == "shop/test" and status["operation"] is None
    assert status["design_revision"]["file"] is None, "the file is not read by id"
    node = next(n for n in status["nodes"] if n["name"] == "shop-test-mgmt-1")
    assert node["public_address"] and node["private_address"]
    assert node["components"] == [
        {"id": "shop-test-mgmt-1/monitoring", "component": "monitoring", "state": "missing"},
        {"id": "shop-test-mgmt-1/garbd", "component": "garbd", "state": "missing"}]
    resources = deployments.get_deployment(deployment_id=deployment_id, detail="resources", store=files)
    assert sorted(resources["resources"]) == ["firewalls", "networking", "placement_groups", "ssh_keys", "vms",
                                              "volumes"]


def test_a_node_gone_missing_degrades_the_status(cloud, project, files):
    deploy(project, files)
    vm = next(obj for obj in cloud.objects["vms"].values() if obj["name"] == "shop-test-db-2")
    del cloud.objects["vms"][vm["id"]]
    status = deployments.get_deployment(project, "test", store=files)
    assert status["state"] == "degraded"
    assert [f["message"] for f in status["findings"]] == [
        "The group `db` has 1 of 2 nodes. Deploy to create the others."]
    assert status["sets"]["main"]["state"] == "unknown", "no member answers"


def test_an_agent_may_not_create_billed_objects_unless_allowed(cloud, project, files):
    with pytest.raises(BilledRefusal, match="objects the vendor bills"):
        deployments.run_action("deploy", project, "test", caller=AN_AGENT, store=files)
    assert files.list_records() == [] and cloud.created == []
    deploy(project, files, caller=AN_AGENT, policy=DefaultPolicy(allow_billed=True))
    assert the_record(files)["design_revision"]


def test_one_operation_at_a_time(cloud, project, files):
    deploy(project, files)
    deployment_id = the_record(files)["deployment_id"]
    files.take_lock(deployment_id, {"token": "t", "holder": "ben@laptop", "kind": "person", "action": "restart",
                                    "task_id": "task-9", "started": "2027-01-12T08:59:10Z",
                                    "expires": "2999-01-01T00:00:00Z"})
    with pytest.raises(store_lib.LockHeld, match="ben@laptop runs `restart` since 2027-01-12T08:59:10Z, task task-9"):
        deployments.run_action("deploy", project, "test", store=files)
    plan = deployments.get_deployment(project, "test", detail="plan", store=files)
    assert [b["what"] for b in plan["blocked"]] == ["lock"]
    status = deployments.get_deployment(project, "test", store=files)
    assert status["state"] == "changing" and status["operation"]["action"] == "restart"

    deploy(project, files, options={"break_lock": True})
    [taken, _] = files.list_history(deployment_id)
    assert taken["lock_taken_over"]["holder"] == "ben@laptop"
    assert files.get_lock(deployment_id) is None


def test_a_failed_deploy_is_in_the_history_and_leaves_no_lock(cloud, project, files, monkeypatch):
    def refused(settings):
        raise DbaError("The vendor refused the VM.")

    with monkeypatch.context() as patched:
        patched.setattr(cloud, "_create_vms", refused)
        snapshot = ended(deployments.run_action("deploy", project, "test", store=files))
    assert snapshot["status"] == task_manager.FAILED
    record = the_record(files)
    assert record["design_revision"] is None, "nothing is deployed yet"
    [history] = files.list_history(record["deployment_id"])
    assert history["status"] == "failed" and "refused the VM" in history["summary"]
    assert files.get_lock(record["deployment_id"]) is None
    deploy(project, files)
    assert the_record(files)["deployment_id"] == record["deployment_id"], "deploying again completes it"


def _new_id(project) -> str:
    """The id a first deploy of the project's target takes: the file's."""
    return doc_lib.load(project)["deployments"]["test"]["deployment_id"]


def test_the_deployment_id_is_the_one_the_file_holds(cloud, project, files):
    deploy(project, files)
    deployment_id = _new_id(project)
    assert the_record(files)["deployment_id"] == deployment_id
    label = doc_lib.deployment_label(deployment_id)
    assert label == "dp-" + deployment_id.replace("-", "")[:12]
    assert {obj["labels"]["dba_deployment"] for objects in cloud.objects.values() for obj in objects.values()} \
        == {label}, "names and labels carry its short form"
    status = deployments.get_deployment(deployment_id=label, store=files)
    assert status["deployment_id"] == deployment_id, "found by the label its objects carry, too"


def test_a_record_of_another_id_than_the_file_holds_is_not_the_targets(cloud, project, files):
    deploy(project, files)
    record = the_record(files)
    files.put_record("dp-00000001", {**record, "design_revision": "old"})
    for _ in range(2):   # whichever of the two the store lists first
        answer = deployments.get_topology(project, store=files)["targets"]["test"]
        assert answer["deployment_id"] == record["deployment_id"] and answer["in_sync"] is True
        files.delete_record(record["deployment_id"])
        files.put_record(record["deployment_id"], record)
    files.delete_record(record["deployment_id"])
    document = doc_lib.load(project)
    document["deployments"]["test"] = {"deployment_id": record["deployment_id"]}
    doc_lib.save(project, document)
    assert deployments.get_topology(project, store=files)["targets"]["test"]["deployed"] is False


def test_a_file_from_before_the_ids_gets_one_with_its_first_deploy(cloud, project, files):
    doc_lib.save(project, shop())
    assert "test" not in doc_lib.load(project)["deployments"]
    deploy(project, files)
    assert the_record(files)["deployment_id"] == _new_id(project)
    assert doc_lib.is_deployment_uuid(_new_id(project))


def test_a_copied_file_or_target_is_refused_where_its_id_is_another_ones(cloud, project, files, tmp_path):
    deploy(project, files)
    copy = doc_lib.load(project)
    copy["name"] = "shop2"
    copy["deployments"]["test"] = {"deployment_id": _new_id(project)}
    path = str(tmp_path / "shop2.topology.json")
    doc_lib.save(path, copy)
    plan = deployments.get_deployment(path, "test", detail="plan", store=files)
    [blocked] = plan["blocked"]
    assert blocked["what"] == "deployment_id" and "is that of `shop/test` at Fake Cloud" in blocked["message"]
    with pytest.raises(DbaError, match="the target, or its file, was copied"):
        deployments.run_action("deploy", path, "test", store=files)


def test_objects_of_the_target_under_another_id_block_the_deploy(cloud, project, files):
    deploy(project, files)
    deployment_id = _new_id(project)
    document = doc_lib.load(project)
    document["deployments"]["test"] = {"deployment_id": doc_lib.new_deployment_uuid()}
    doc_lib.save(project, document)
    files.delete_record(deployment_id)
    plan = deployments.get_deployment(project, "test", detail="plan", store=files)
    assert [b["what"] for b in plan["blocked"]] == ["deployment_id"]
    assert f"belong to another deployment, {doc_lib.deployment_label(deployment_id)}" in plan["blocked"][0]["message"]


def test_a_second_first_deploy_of_a_target_meets_the_first_ones_lock(cloud, project, files):
    files.take_lock(_new_id(project), {"token": "t", "holder": "ben@laptop", "kind": "person",
                                       "action": "deploy", "started": "2027-01-12T08:59:10Z",
                                       "expires": "2999-01-01T00:00:00Z"})
    with pytest.raises(DbaError, match="ben@laptop runs `deploy` since 2027-01-12T08:59:10Z"):
        deployments.run_action("deploy", project, "test", store=files)
    assert cloud.created == []
    assert [r["deployment_id"] for r in files.list_records()] == [_new_id(project)], \
        "the record is left to the deploy holding the lock"
    deploy(project, files, options={"break_lock": True})
    assert files.get_lock(_new_id(project)) is None


def test_a_first_deploy_losing_the_lock_leaves_the_record_to_the_one_that_won(cloud, project, files, monkeypatch):
    def won_meanwhile(deployment_id, lock, **kwargs):
        # another first deploy of the target, with the same id, found the
        # record this one made and took the lock first
        raise store_lib.LockHeld(deployment_id, {"holder": "ben@laptop", "action": "deploy",
                                                 "started": "2027-01-12T08:59:10Z"})

    monkeypatch.setattr(files, "take_lock", won_meanwhile)
    with pytest.raises(DbaError, match="ben@laptop runs `deploy`"):
        deployments.run_action("deploy", project, "test", store=files)
    assert [r["deployment_id"] for r in files.list_records()] == [_new_id(project)]


def test_a_deploy_whose_task_does_not_start_keeps_the_record(cloud, project, files, monkeypatch):
    # another first deploy of the target, with the same id, may run with the
    # record, its history kept through it
    def refused(*args, **kwargs):
        raise DbaError("The task cannot start: another task works on the deployment.")

    with monkeypatch.context() as patched:
        patched.setattr(deployments.operations, "start_task", refused)
        with pytest.raises(DbaError, match="cannot start"):
            deployments.run_action("deploy", project, "test", store=files)
    assert [r["deployment_id"] for r in files.list_records()] == [_new_id(project)]
    assert files.get_lock(_new_id(project)) is None, "the lock goes with the task that did not start"
    deploy(project, files)
    assert the_record(files)["design_revision"] is not None, "deploying again completes it"


# --- Delete ----------------------------------------------------------------------------


def test_delete_keeps_the_data_volumes_for_the_next_deploy(cloud, project, files):
    deploy(project, files)
    deployment_id = the_record(files)["deployment_id"]
    answer = deployments.run_action("delete", project, "test", confirm="shop/test", store=files,
                                    options={"confirm_project": "shop-test"})
    snapshot = ended(answer)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert snapshot["result"]["kept_volumes"] == ["shop-test-db-1-data", "shop-test-db-2-data"]
    assert cloud.objects["vms"] == {} and len(cloud.objects["volumes"]) == 2
    assert files.list_records() == [] and files.get_lock(deployment_id) is None
    assert doc_lib.load(project)["deployments"]["test"] == {"deployment_id": deployment_id}, \
        "the target keeps its id, and is no longer deployed"
    assert deployments.get_topology(project, store=files)["targets"]["test"]["deployed"] is False

    cloud.created.clear()
    deploy(project, files)
    assert the_record(files)["deployment_id"] == deployment_id, "the kept volumes' deployment is taken again"
    assert "volumes" not in {object_type for object_type, _ in cloud.created}


def test_delete_with_its_data(cloud, project, files):
    deploy(project, files)
    answer = deployments.run_action("delete", project, "test", confirm="shop/test", store=files,
                                    options={"confirm_project": "shop-test", "delete_data": True,
                                             "confirm_delete_data": "shop/test"})
    assert ended(answer)["status"] == task_manager.COMPLETED
    assert all(objects == {} for objects in cloud.objects.values())


def test_the_lock_is_renewed_while_an_operation_runs(files, monkeypatch):
    monkeypatch.setattr(deployments, "LOCK_RENEW_SECONDS", 0.01)
    files.take_lock("dp-1", {"token": "t", "expires": "2000-01-01T00:00:00Z"})
    with deployments._renewing(files, "dp-1", "t"):
        deadline = time.monotonic() + 2
        while store_lib.lock_expired(files.get_lock("dp-1")):
            assert time.monotonic() < deadline, "the lock was not renewed"
            time.sleep(0.01)


# --- The engine on VMs ---------------------------------------------------------------------


def test_a_vm_target_offers_the_node_commands_and_logs(cloud, project, files):
    deploy(project, files)
    status = deployments.get_deployment(project, "test", store=files)
    assert status["sets"]["main"]["actions"] == ["deploy", "switchover", "failover", "recover", "start", "stop",
                                                 "restart", "kill", "rebuild", "upgrade", "set_collection", "update_os",
                                                 "delete"]


def test_the_login_comes_from_the_file_else_from_the_record(cloud, project, files, vms):
    document = doc_lib.load(project)
    document["targets"]["test"]["jump_host"] = "root@192.0.2.1:2222"
    doc_lib.save(project, document)
    deploy(project, files)
    record = the_record(files)
    assert record["jump_host"] == "root@192.0.2.1:2222"
    login = vms.logins[-1]
    assert login.public_keys == (ssh_key(),) and login.jump == {"host": "192.0.2.1", "port": 2222, "user": "root"}
    vms.logins.clear()
    deployments.get_deployment(deployment_id=record["deployment_id"], store=files)
    assert vms.logins[-1].jump == {"host": "192.0.2.1", "port": 2222, "user": "root"}, "by id, from the record"
    assert vms.logins[-1].public_keys == (ssh_key(),)


def test_a_jump_host_is_validated(cloud, project, files):
    document = doc_lib.load(project)
    document["targets"]["test"]["jump_host"] = "root@bad host"
    doc_lib.save(project, document)
    plan = deployments.get_deployment(project, "test", detail="plan", store=files)
    assert [b["what"] for b in plan["blocked"]] == ["validation"]
    assert "must be an SSH host" in plan["blocked"][0]["message"]


def _as_if_not_made(project, files) -> None:
    """Forgets the host keys the tool made for the nodes: as if it had not
    created them, or before it made host keys."""
    document = doc_lib.load(project)
    document["deployments"]["test"].pop("host_keys", None)
    doc_lib.save(project, document)
    record = the_record(files)
    files.put_record(record["deployment_id"], {k: v for k, v in record.items() if k != "made_host_keys"})


def test_host_keys_are_kept_when_first_met_and_forgotten_with_their_node(cloud, project, files, vms):
    deploy(project, files)
    _as_if_not_made(project, files)
    deployment_id = the_record(files)["deployment_id"]
    deployment = deployments._find(files, project, "test")
    login = deployments._login(deployment, deployment_id, files)
    before = deployments._login(deployment, deployment_id, files)   # read before the first key was kept
    login.keep("shop-test-db-1", None, "SHA256:one")
    login.keep("shop-test-db-1", None, "SHA256:one")
    with pytest.raises(HostKeyChanged, match="forget_host_keys"):
        login.keep("shop-test-db-1", None, "SHA256:other")
    with pytest.raises(HostKeyChanged):
        before.keep("shop-test-db-1", None, "SHA256:other")   # kept meanwhile by another session
    login.keep("shop-test-db-2", "192.0.2.1:22", "SHA256:jump")
    record = the_record(files)
    assert record["host_keys"] == {"shop-test-db-1": "SHA256:one"}, "the first key met is kept, never replaced"
    assert record["jump_host_keys"] == {"192.0.2.1:22": "SHA256:jump"}
    assert deployments._login(deployment, deployment_id, files).host_keys == {"shop-test-db-1": "SHA256:one"}

    document = doc_lib.load(project)
    document["targets"]["test"]["groups"]["db"]["size"] = "cx42"   # both db nodes are made again
    doc_lib.save(project, document)
    with pytest.raises(BilledRefusal):
        deployments.run_action("deploy", project, "test", caller=AN_AGENT, store=files,
                               options={"forget_host_keys": ["shop-test-db-1", "192.0.2.1"]})
    assert the_record(files)["host_keys"] and the_record(files)["jump_host_keys"], "a refused deploy forgets nothing"
    deploy(project, files, caller=None)
    assert the_record(files)["host_keys"] == {}, "a node made again has a new host key"
    assert sorted(the_record(files)["made_host_keys"]) == ["shop-test-db-1", "shop-test-db-2"], \
        "which the tool made for it"
    deploy(project, files, options={"forget_host_keys": ["192.0.2.1"]})
    assert the_record(files)["jump_host_keys"] == {}, "a jump host named without its port is port 22"
    with pytest.raises(DbaError, match="`forget_host_keys` is a list"):
        deployments.run_action("deploy", project, "test", options={"forget_host_keys": "x"}, store=files)


def test_a_machine_without_the_record_keeps_the_host_keys_it_meets_outside_the_records(cloud, project, files,
                                                                                       tmp_path):
    deploy(project, files)
    _as_if_not_made(project, files)
    other = store_lib.FileStore(str(tmp_path / "other" / "deployments.json"))   # a machine the file came to
    deployment = deployments._find(other, project, "test")
    deployment_id = deployment.deployment_id
    deployments._login(deployment, deployment_id, other).keep("shop-test-db-1", None, "SHA256:one")
    deployments._login(deployment, deployment_id, other).keep("shop-test-db-2", "192.0.2.1:22", "SHA256:jump")
    later = deployments._login(deployment, deployment_id, other)
    assert later.host_keys == {"shop-test-db-1": "SHA256:one"}, "the next call requires it, no first use again"
    assert later.jump_host_keys == {"192.0.2.1:22": "SHA256:jump"}
    with pytest.raises(HostKeyChanged, match="forget_host_keys"):
        later.keep("shop-test-db-1", None, "SHA256:other")
    assert other.list_records() == [], "this machine still has no record of the deployment"
    deployments._forget_host_keys(other, deployment_id, ["shop-test-db-1"])
    assert deployments._login(deployment, deployment_id, other).host_keys == {}
    other.delete_record(deployment_id)
    assert other.get_host_keys(deployment_id, deployment.file_revision) == {}


def test_the_record_a_machine_makes_takes_over_the_host_keys_it_met_without_one(cloud, project, files, tmp_path):
    deploy(project, files)
    _as_if_not_made(project, files)
    other = store_lib.FileStore(str(tmp_path / "other" / "deployments.json"))
    deployment = deployments._find(other, project, "test")
    deployment_id = deployment.deployment_id
    deployments._login(deployment, deployment_id, other).keep("shop-test-db-1", None, "SHA256:one")
    deployments._remember(other, deployment, deployment_id)
    assert other.get_record(deployment_id)["host_keys"] == {"shop-test-db-1": "SHA256:one"}
    assert other.get_host_keys(deployment_id, deployment.file_revision) == {}, "kept in one place only"
    later = deployments._login(deployment, deployment_id, other)
    assert later.host_keys == {"shop-test-db-1": "SHA256:one"}, "the record's first call still requires it"
    with pytest.raises(HostKeyChanged):
        later.keep("shop-test-db-1", None, "SHA256:other")


def test_the_host_keys_met_without_a_record_go_once_the_file_names_another_deploy(cloud, project, files, tmp_path):
    deploy(project, files)
    _as_if_not_made(project, files)
    other = store_lib.FileStore(str(tmp_path / "other" / "deployments.json"))
    deployment = deployments._find(other, project, "test")
    deployment_id = deployment.deployment_id
    deployments._login(deployment, deployment_id, other).keep("shop-test-db-1", None, "SHA256:one")
    # deleted and deployed again from the other machine: the same id, another revision
    deployments._edit_file_entry(project, "test", lambda entry: {**entry, "design_revision": "another"})
    again = deployments._find(other, project, "test")
    login = deployments._login(again, deployment_id, other)
    assert login.host_keys == {}, "a key met before that deploy does not count"
    login.keep("shop-test-db-1", None, "SHA256:new")
    assert deployments._login(again, deployment_id, other).host_keys == {"shop-test-db-1": "SHA256:new"}


def test_the_policy_is_asked_about_a_deploy_by_name_with_the_host_keys_it_forgets(cloud, project, files):
    deploy(project, files)
    seen = []

    class Recording(policy_lib.Policy):
        def check(self, request):
            seen.append(request.subject)
            return policy_lib.Decision(policy_lib.ALLOW)

    deploy(project, files, policy=Recording(), options={"forget_host_keys": ["shop-test-db-1", "192.0.2.1"]})
    assert set(seen) == {"`deploy` of `shop/test`, forgetting the kept host keys of `shop-test-db-1`, `192.0.2.1`"}
    seen.clear()
    deploy(project, files, policy=Recording())
    assert set(seen) == {"`deploy` of `shop/test`"}


def test_a_policy_asking_on_change_is_asked_once_per_deploy_and_again_for_another_class(cloud, project, files):
    classes = []

    class Asking(policy_lib.Policy):
        def check(self, request):
            classes.append(request.action_class)   # the question names the labels, which differ between the checks
            return policy_lib.Decision(policy_lib.ASK, f"Allow it on {sorted(request.labels)}?")

    asked = []
    deploy(project, files, policy=Asking(), ask=lambda message: asked.append(message) or True)
    assert classes == ["change", "provision"] and len(asked) == 2, "another class is asked"
    classes.clear(), asked.clear()
    deploy(project, files, policy=Asking(), ask=lambda message: asked.append(message) or True)
    assert classes == ["change", "change"] and len(asked) == 1, "a class confirmed is not asked about again"


def _private_keys(settings) -> list:
    """The host keys a VM's cloud-init user data hands it."""
    user_data = settings.get("user_data") or ""
    config = json.loads(user_data[len("#cloud-config\n"):]) if user_data else {}
    return [config["ssh_keys"]] if "ssh_keys" in config else []


def _db_count(project, count) -> None:
    document = doc_lib.load(project)
    document["design"]["groups"]["db"]["count"] = count
    doc_lib.save(project, document)


def test_the_nodes_get_host_keys_made_here_and_the_file_holds_their_public_keys(cloud, project, files, tmp_path):
    _db_count(project, 3)
    result = deploy(project, files)
    entry = doc_lib.load(project)["deployments"]["test"]
    made = entry["host_keys"]
    handed = {settings["name"]: keys for object_type, settings in cloud.created if object_type == "vms"
              for keys in _private_keys(settings)}
    assert sorted(handed) == sorted(made) == sorted(n["name"] for n in result["nodes"])
    for node, keys in handed.items():
        assert keys["ed25519_public"] == made[node] and made[node].startswith("ssh-ed25519 ")
        assert keys["ed25519_private"].startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    record = the_record(files)
    assert record["made_host_keys"] == made and record.get("host_keys", {}) == {}
    stored = json.dumps([doc_lib.load(project), files.list_records(), files.list_history(record["deployment_id"])])
    assert not any(keys["ed25519_private"] in stored or "PRIVATE KEY" in stored for keys in handed.values()), \
        "the private keys are kept nowhere"

    # a colleague's machine requires them, never trusting on first use
    colleague = store_lib.FileStore(str(tmp_path / "colleague" / "deployments.json"))
    deployment = deployments._find(colleague, project, "test")
    login = deployments._login(deployment, deployment.deployment_id, colleague)
    assert login.host_keys == {node: host_keys.fingerprint(key) for node, key in made.items()}
    # and so does this machine reaching it by its id, through the record's copy
    by_id = deployments._find(files, deployment_id=record["deployment_id"])
    assert deployments._login(by_id, record["deployment_id"], files).host_keys == login.host_keys

    # a node removed takes its key with it; a node named in forget_host_keys too
    _db_count(project, 2)
    deploy(project, files, options={"remove_nodes": ["shop-test-db-3"], "forget_host_keys": ["shop-test-mgmt-1"]})
    kept = doc_lib.load(project)["deployments"]["test"]["host_keys"]
    assert sorted(kept) == ["shop-test-db-1", "shop-test-db-2", "shop-test-proxy-1"]
    assert sorted(the_record(files)["made_host_keys"]) == sorted(kept)

    deployments_answer = ended(deployments.run_action("delete", project, "test", confirm="shop/test", store=files,
                                                      options={"confirm_project": "shop-test"}))
    assert deployments_answer["status"] == task_manager.COMPLETED
    assert doc_lib.load(project)["deployments"]["test"] == {"deployment_id": record["deployment_id"]}


def test_a_planned_deploy_makes_no_host_key(cloud, project, files):
    deployments.get_deployment(project, "test", detail="plan", store=files)
    with pytest.raises(BilledRefusal):
        deployments.run_action("deploy", project, "test", caller=AN_AGENT, store=files)
    assert "host_keys" not in doc_lib.load(project)["deployments"]["test"] and cloud.created == []


class _NodeLock(store_lib.FileStore):
    """A lock kept on a node, here in a file of the test."""

    node_name = "shop-test-db-1"

    def __init__(self, path, fail_release=False):
        super().__init__(path)
        self.closed = False
        self.fail_release = fail_release

    def release_lock(self, deployment_id, token):
        if self.fail_release:
            raise DbaError("the node is gone")
        super().release_lock(deployment_id, token)

    def close(self):
        self.closed = True


def test_vm_operations_hold_the_lock_on_a_node_once_there_are_nodes(cloud, project, files, monkeypatch, tmp_path):
    taken = []

    def node_lock(provider, nodes, sets, avoid=()):
        if not nodes:
            return None
        taken.append(_NodeLock(str(tmp_path / "node" / "deployments.json")))
        return taken[-1]
    monkeypatch.setattr(provider_lib.NodeProvider, "node_lock", node_lock)
    deploy(project, files)
    deployment_id = the_record(files)["deployment_id"]
    [first] = files.list_history(deployment_id)
    assert "lock_node" not in first, "a first deploy keeps the store's lock: there is no node yet"
    taken.clear()
    deploy(project, files)
    lock = taken[-1]
    latest = files.list_history(deployment_id)[0]
    assert latest["lock_node"] == "shop-test-db-1" and lock.closed
    assert lock.get_lock(deployment_id) is None, "released on the node"
    assert files.get_lock(deployment_id) is None

    lock.take_lock(deployment_id, {"token": "t", "holder": "ben@laptop", "kind": "person", "action": "restart",
                                   "started": "2027-01-12T08:59:10Z", "expires": "2999-01-01T00:00:00Z"})
    monkeypatch.setattr(provider_lib.NodeProvider, "node_lock", lambda provider, nodes, sets, avoid=(): lock)
    status = deployments.get_deployment(project, "test", store=files)
    assert status["state"] == "changing" and status["operation"]["caller"]["user"] == "ben@laptop", \
        "the node's lock is the one read"
    with pytest.raises(store_lib.LockHeld, match="ben@laptop runs `restart`"):
        deployments.run_action("deploy", project, "test", store=files)


def test_a_lock_the_store_holds_keeps_the_store_the_place(cloud, project, files, monkeypatch, tmp_path):
    deploy(project, files)
    deployment_id = the_record(files)["deployment_id"]
    node = _NodeLock(str(tmp_path / "node" / "deployments.json"))
    avoided = []

    def node_lock(provider, nodes, sets, avoid=()):
        avoided.append(sorted(avoid))
        return node
    monkeypatch.setattr(provider_lib.NodeProvider, "node_lock", node_lock)
    files.take_lock(deployment_id, {"token": "t", "holder": "ann@desk", "kind": "person", "action": "deploy",
                                    "started": "2027-01-12T08:59:10Z", "expires": "2999-01-01T00:00:00Z"})
    status = deployments.get_deployment(project, "test", store=files)
    assert status["operation"]["caller"]["user"] == "ann@desk", "a first deploy's lock in the store is seen"
    with pytest.raises(store_lib.LockHeld, match="ann@desk runs `deploy`"):
        deployments.run_action("deploy", project, "test", store=files)
    assert avoided == [], "no lock is looked for on a node while the store holds one"
    files.release_lock(deployment_id, "t")

    document = doc_lib.load(project)
    document["targets"]["test"]["groups"]["db"]["size"] = "cx42"   # both db nodes are made again
    doc_lib.save(project, document)
    deploy(project, files, caller=None)
    assert ["shop-test-db-1", "shop-test-db-2"] in avoided, "no node the deploy makes again holds its lock"


def test_a_lock_on_a_node_the_delete_deletes_goes_with_it(cloud, project, files, monkeypatch, tmp_path):
    deploy(project, files)
    lock = _NodeLock(str(tmp_path / "node" / "deployments.json"), fail_release=True)
    monkeypatch.setattr(provider_lib.NodeProvider, "node_lock", lambda provider, nodes, sets, avoid=(): lock)
    answer = deployments.run_action("delete", project, "test", confirm="shop/test", store=files,
                                    options={"confirm_project": "shop-test"})
    snapshot = ended(answer)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert not [m for m in snapshot["messages"] if m["level"] == "warning"] and lock.closed
    vms = [m["text"] for m in snapshot["messages"] if m["text"].startswith("Deleting the vm ")]
    assert vms[-1] == "Deleting the vm shop-test-db-1.", "the node holding the lock is deleted after the other VMs"
