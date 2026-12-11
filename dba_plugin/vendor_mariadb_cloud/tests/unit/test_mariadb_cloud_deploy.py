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

"""Real deployments at MariaDB Cloud.

The serverless service, which MariaDB Cloud does not bill, is deployed with
--deploy-free; every service, the billed ones too, with --deploy:

    DBA_TEST_MARIADB_CLOUD_API_KEY="$(cat <key file>)" \\
        mariadb-shell --py -f run_tests.py --vendors=mariadb_cloud --deploy-free -k deploy

Each test creates one service through the dba operations - the background
tasks the shell and MCP functions start - checks it, changes it where the
test is about changes, and deletes it, waiting until it is gone. The services
are created one after the other, so that each is billed only while its own
test runs.

Nothing is left behind:

* every service carries the label ``dba_test_run`` with this run's id,
  ``dba_test_started`` with the time it started (the services' own creation
  time is not reliable: a new serverless one reported one days back), and
  the dba project ``dba-test-<run>``;
* each test deletes its service in ``finally``, retrying while MariaDB Cloud
  refuses to delete a service still being created;
* the module's teardown, and an ``atexit`` hook for a run that is
  interrupted, delete every service of the run that is still there;
* a run first deletes the services of earlier runs that were left behind
  more than :data:`STALE_AFTER` ago.

Where the services go: ``DBA_TEST_MARIADB_CLOUD_PROVIDER`` and
``DBA_TEST_MARIADB_CLOUD_LOCATION``, else the provider and location MariaDB
Cloud marks as default. The account needs a payment method for every
service but the serverless one (HTTP 402 without one).
"""

# cSpell:ignore mysqlsh MariaDB

import atexit
import os
import re
import time
import uuid

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import api_keys, object_types as types, operations, vendor as v
from dba_plugin.dba_core.lib.rest_client import VendorApiError

from dba_plugin.vendor_mariadb_cloud.vendor import MariadbCloud

VENDOR = "mariadb_cloud"
TYPE = types.MANAGED_MARIADB_SERVICES
RUN_LABEL = "dba_test_run"
STARTED_LABEL = "dba_test_started"
RUN = uuid.uuid4().hex[:6]
STARTED = int(time.time())
PROJECT = f"dba-test-{RUN}"

# How long a create, change or delete task may take, and how long cleaning up
# may wait for MariaDB Cloud to accept a delete.
TASK_TIMEOUT = operations.CREATE_TIMEOUT + 120
CLEANUP_TIMEOUT = 2700
CLEANUP_RETRY = 30
# A service of another run older than this was left behind by it.
STALE_AFTER = 2 * 3600

# The statuses of a service whose deletion runs or is done: billing ends.
GONE_STATUSES = ("retired", "deleted")


def _name(kind: str) -> str:
    return f"dbt-{RUN}-{kind}"


def _log(message: str) -> None:
    print(f"[mariadb_cloud deploy {RUN}] {message}", flush=True)


# --- Cleaning up --------------------------------------------------------------


def _deleting(status) -> bool:
    status = str(status or "").lower()
    return status in GONE_STATUSES or "delet" in status


def _ensure_deleted(vendor: MariadbCloud, service: dict, timeout=CLEANUP_TIMEOUT) -> bool:
    """Deletes a service, retrying while MariaDB Cloud refuses, until its deletion runs.

    Returns:
        bool: Whether the service is gone or being deleted.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            current = vendor.current_status(TYPE, service)
        except v.ObjectNotFound:
            return True
        except VendorApiError as e:
            if e.status == 404:
                return True
            current = service
        if _deleting(current.get("status")):
            return True
        try:
            vendor.delete_found(TYPE, current)
            _log(f"deleting '{current.get('name')}' ({current.get('id')})")
            return True
        except VendorApiError as e:
            if e.status == 404:
                return True
            if time.monotonic() > deadline:
                _log(f"could NOT delete '{current.get('name')}' ({current.get('id')}): {e}")
                return False
            _log(f"'{current.get('name')}' cannot be deleted yet ({e}); retrying")
            time.sleep(CLEANUP_RETRY)


def _services_of_runs(vendor: MariadbCloud) -> list:
    """Every service a test run created that is not being deleted, of any run."""
    return [
        service for service in vendor.list_objects(TYPE)
        if RUN_LABEL in (service.get("labels") or {}) and not _deleting(service.get("status"))
    ]


def _delete_services(vendor: MariadbCloud, keep=lambda service: False) -> list:
    """Deletes the test runs' services ``keep`` does not keep; returns those that failed."""
    failed = []
    for service in _services_of_runs(vendor):
        if not keep(service) and not _ensure_deleted(vendor, service):
            failed.append(service)
    return failed


def _stale(service: dict) -> bool:
    """Whether a service is another run's, which started more than STALE_AFTER ago.

    A service of a run without the start label is not touched.
    """
    if service["labels"].get(RUN_LABEL) == RUN:
        return False
    try:
        started = int(service["labels"].get(STARTED_LABEL) or "")
    except ValueError:
        return False
    return time.time() - started > STALE_AFTER


def _prop(service: dict, key: str):
    """A vendor property of a service, as make_object keeps it."""
    return (service.get("properties") or {}).get(key)


# --- Fixtures -------------------------------------------------------------------


@pytest.fixture(scope="module")
def cloud(request):
    """MariaDB Cloud with the test key, for the operations and for checks.

    Stores the key as the default one in the test run's own secret store,
    and deletes every service of this run when the module ends - or, when
    the run is interrupted, when the process exits.
    """
    key = os.environ.get("DBA_TEST_MARIADB_CLOUD_API_KEY")
    if not key:
        pytest.skip("DBA_TEST_MARIADB_CLOUD_API_KEY is not set")
    vendor = MariadbCloud(api_key=key)

    left = [s for s in _services_of_runs(vendor) if _stale(s)]
    if left:
        _log(f"deleting {len(left)} service(s) earlier runs left behind: {[s['name'] for s in left]}")
        _delete_services(vendor, keep=lambda service: not _stale(service))

    def sweep():
        failed = _delete_services(vendor, keep=lambda s: s["labels"].get(RUN_LABEL) != RUN)
        for service in failed:
            _log(f"LEFT BEHIND, delete it in the portal: '{service['name']}' ({service['id']})")
        return failed

    atexit.register(sweep)
    operations.set_api_key(VENDOR, key)
    try:
        yield vendor
    finally:
        for task in task_manager.list_tasks():
            if task.status not in task_manager.FINISHED_STATES:
                task.cancel()
        failed = sweep()
        atexit.unregister(sweep)
        api_keys.delete_api_key(VENDOR)
        operations.close_vendors()
        vendor.close()
        assert not failed, f"services left behind: {[s['name'] for s in failed]}"


@pytest.fixture(scope="module")
def offer(cloud):
    """Where the services go, and what MariaDB Cloud offers there."""
    info = cloud.object_info(TYPE)
    provider = os.environ.get("DBA_TEST_MARIADB_CLOUD_PROVIDER") or next(
        (p["name"] for p in info["providers"] if p["default"]), info["providers"][0]["name"]
    )
    locations = [loc for loc in info["locations"] if loc["provider"] == provider]
    location = os.environ.get("DBA_TEST_MARIADB_CLOUD_LOCATION") or next(
        (loc["name"] for loc in locations if loc["default"]), locations[0]["name"]
    )
    _log(f"deploying on {provider} in {location}")
    return {"info": info, "provider": provider, "location": location}


def _gb(text) -> float:
    match = re.search(r"[\d.]+", str(text or ""))
    return float(match.group()) if match else float("inf")


def _smallest_size(offer: dict, topology: str):
    """The size with the least memory offered for a topology on the provider, or None."""
    sizes = [
        size for size in offer["info"]["sizes"]
        if topology in size["topologies"] and offer["provider"] in size["providers"]
    ]
    return min(sizes, key=lambda size: (_gb(size["memory"]), _gb(size["cpu"])))["name"] if sizes else None


# --- Helpers ------------------------------------------------------------------


def _ended(answer: dict) -> dict:
    """The snapshot of the task an operation started, once it ended."""
    task = task_manager.get(answer["task_id"])
    deadline = time.monotonic() + TASK_TIMEOUT
    while task.status not in task_manager.FINISHED_STATES:
        assert time.monotonic() < deadline, f"the task is still {task.status}"
        task.wait_for_change(task.version, 30)
    snapshot = task.snapshot()
    for message in snapshot.get("messages") or ():
        _log(f"  {message.get('text') if isinstance(message, dict) else message}")
    return snapshot


def _completed(answer: dict) -> dict:
    snapshot = _ended(answer)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot.get("error") or snapshot
    return snapshot["result"]


def _settings(offer: dict, name: str, topology: str, **more) -> dict:
    return {
        "name": name,
        "provider": offer["provider"],
        "location": offer["location"],
        "topology": topology,
        "labels": {RUN_LABEL: RUN, STARTED_LABEL: str(STARTED)},
        **more,
    }


def _create(settings: dict) -> dict:
    """Validates the settings, then creates the service and waits until it is ready."""
    checked = operations.validate_settings(VENDOR, TYPE, settings, PROJECT)
    assert checked["valid"], checked["errors"]
    _log(f"creating '{settings['name']}' ({settings['topology']})")
    started = time.monotonic()
    service = _completed(operations.create_object(VENDOR, TYPE, settings, PROJECT))
    _log(f"'{settings['name']}' is ready after {time.monotonic() - started:.0f} s")
    assert service["state"] == "ready"
    assert service["name"] == settings["name"]
    assert _prop(service, "topology") == settings["topology"]
    assert service["labels"][RUN_LABEL] == RUN
    assert service["labels"][v.PROJECT_LABEL] == PROJECT
    return service


def _delete(cloud: MariadbCloud, name: str) -> None:
    """Deletes the service through the delete task and checks it is gone."""
    result = _completed(operations.delete_object(VENDOR, TYPE, name, PROJECT))
    assert result["deleted"]["name"] == name
    assert name not in [s["name"] for s in operations.list_objects(VENDOR, TYPE, project=PROJECT)]
    _log(f"'{name}' is gone")


def _cleanup(cloud: MariadbCloud, name: str) -> None:
    """After a test, whatever happened: its service is deleted."""
    for task in task_manager.list_tasks():
        if task.status not in task_manager.FINISHED_STATES:
            task.cancel()
    for service in _services_of_runs(cloud):
        if service["name"] == name and service["labels"].get(RUN_LABEL) == RUN:
            assert _ensure_deleted(cloud, service), f"'{name}' could not be deleted"


def _found(name: str) -> dict:
    """The service as the project lists it, and its status, which must agree."""
    [listed] = [s for s in operations.list_objects(VENDOR, TYPE, project=PROJECT) if s["name"] == name]
    tagged = operations.list_objects(VENDOR, TYPE, tags={RUN_LABEL: RUN}, project=PROJECT)
    assert name in [s["name"] for s in tagged]
    status = operations.object_status(VENDOR, TYPE, name, PROJECT)
    assert (status["id"], status["state"]) == (listed["id"], "ready")
    return status


# --- The deployments ----------------------------------------------------------


@pytest.mark.deploy_free
def test_deploy_a_serverless_service(cloud, offer):
    """The cheapest service: its topology alone makes it serverless, and it takes no size."""
    name = _name("sls")
    try:
        service = _create(_settings(offer, name, "serverless-standalone"))
        assert _prop(service, "service_type") == "transactional_serverless"
        found = _found(name)
        assert _prop(found, "service_type") == "transactional_serverless"
        assert _prop(found, "fqdn") or _prop(found, "endpoints")
        _delete(cloud, name)
    finally:
        _cleanup(cloud, name)


@pytest.mark.deploy
def test_deploy_a_single_node_and_change_it(cloud, offer):
    """A single node of the smallest size: its allow list replaced, its storage grown."""
    name = _name("single")
    size = _smallest_size(offer, "es-single")
    assert size, f"no size for es-single on {offer['provider']}"
    try:
        service = _create(_settings(offer, name, "es-single", size=size, allowed_ips=["203.0.113.7"]))
        assert [_prop(service, key) for key in ("service_type", "size", "nodes")] == ["transactional", size, 1]

        _completed(operations.update_object(
            VENDOR, TYPE, name, {"allowed_ips": ["198.51.100.0/24", {"ip": "203.0.113.9", "comment": "dba test"}]},
            PROJECT,
        ))
        allowed = sorted(ip for endpoint in _prop(_found(name), "endpoints") for ip in endpoint.get("allowed_ips") or ())
        assert allowed == ["198.51.100.0/24", "203.0.113.9/32"]

        storage = _prop(_found(name), "storage_gb")
        _completed(operations.update_object(VENDOR, TYPE, name, {"storage_gb": storage + 10}, PROJECT))
        assert _prop(_found(name), "storage_gb") == storage + 10

        _delete(cloud, name)
    finally:
        _cleanup(cloud, name)


@pytest.mark.deploy
def test_deploy_a_primary_with_a_replica(cloud, offer):
    """Two nodes, replicating: both reported, and reachable through an endpoint."""
    name = _name("replica")
    size = _smallest_size(offer, "es-replica")
    assert size, f"no size for es-replica on {offer['provider']}"
    try:
        service = _create(_settings(offer, name, "es-replica", size=size, nodes=2))
        assert _prop(service, "nodes") == 2
        assert _prop(_found(name), "endpoints")
        _delete(cloud, name)
    finally:
        _cleanup(cloud, name)


@pytest.mark.deploy
def test_deploy_a_galera_cluster(cloud, offer):
    """Three Galera nodes. MariaDB Cloud lists no size for galera, so none is given
    unless one is offered: the test shows whether it takes the service so."""
    name = _name("galera")
    size = _smallest_size(offer, "galera")
    try:
        service = _create(_settings(offer, name, "galera", nodes=3, **({"size": size} if size else {})))
        assert _prop(service, "nodes") == 3
        assert _prop(_found(name), "topology") == "galera"
        _delete(cloud, name)
    finally:
        _cleanup(cloud, name)
