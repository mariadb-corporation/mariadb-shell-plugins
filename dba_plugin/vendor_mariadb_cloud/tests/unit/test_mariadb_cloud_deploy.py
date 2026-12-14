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

The serverless service, pay-per-use at its smallest, is deployed with
--deploy-free; every service, those with fixed costs too, with --deploy:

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
Cloud marks as default. The organization they go into (the key's
``X-MDB-Org``) can differ by kind: ``DBA_TEST_MARIADB_CLOUD_SERVERLESS_ORGANIZATION``
for the serverless service, ``DBA_TEST_MARIADB_CLOUD_DEDICATED_ORGANIZATION`` for
the others, each falling back on ``DBA_TEST_MARIADB_CLOUD_ORGANIZATION``, and
without any the key's default organization; the keys likewise
(``DBA_TEST_MARIADB_CLOUD_SERVERLESS_API_KEY``,
``DBA_TEST_MARIADB_CLOUD_DEDICATED_API_KEY``, falling back on
``DBA_TEST_MARIADB_CLOUD_API_KEY``). run_tests.py fills them from the
user's stored MCP keys of the dba projects ``dba-test-serverless`` and
``dba-test-dedicated``, where the variables are not set. Each test stores the key with
its organization, as a user would, and the cleanup covers every organization
the run used. The account needs a payment method for every
service but the serverless one (HTTP 402 without one).
"""

# cSpell:ignore mysqlsh MariaDB

import atexit
import functools
import os
import time
import uuid

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import api_keys, object_types as types, operations, vendor as v
from dba_plugin.dba_core.lib.rest_client import VendorApiError
from dba_plugin.dba_core.tests.fixtures import env_api_key

from dba_plugin.vendor_mariadb_cloud.vendor import RETIRED, MariadbCloud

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

# The kinds of service, each deployed with the key and in the organization
# of its variables, which fall back on DBA_TEST_MARIADB_CLOUD_API_KEY and
# DBA_TEST_MARIADB_CLOUD_ORGANIZATION.
SERVERLESS = "SERVERLESS"
DEDICATED = "DEDICATED"


def _credentials(kind: str) -> tuple:
    """The key and organization a kind of service is deployed with; the
    organization None for the key's default one. Skips the test without a key."""
    key = os.environ.get(f"DBA_TEST_MARIADB_CLOUD_{kind}_API_KEY")
    if key:
        organization = os.environ.get(f"DBA_TEST_MARIADB_CLOUD_{kind}_ORGANIZATION")
    else:
        key = env_api_key(VENDOR)
        organization = os.environ.get(f"DBA_TEST_MARIADB_CLOUD_{kind}_ORGANIZATION") or os.environ.get(
            "DBA_TEST_MARIADB_CLOUD_ORGANIZATION"
        )
    return key, organization or None


# The dedicated services go to a MariaDB Cloud account others share: their
# names start with this, so its users know whose they are. Lower case:
# MariaDB Cloud refuses a name with capitals ("name: must be in a valid format").
DEDICATED_NAME_PREFIX = "devx"


def _name(kind: str, dedicated: bool = False) -> str:
    return f"{DEDICATED_NAME_PREFIX + '-' if dedicated else ''}dbt-{RUN}-{kind}"


def _log(message: str) -> None:
    print(f"[mariadb_cloud deploy {RUN}] {message}", flush=True)


def _prop(service: dict, key: str):
    return v.current_value(service, key)


def _cancel_tasks() -> None:
    """Stops waiting for whatever the tests started: the cleanup deletes the services."""
    for task in task_manager.list_tasks():
        if task.status not in task_manager.FINISHED_STATES:
            task.cancel()


# --- Cleaning up --------------------------------------------------------------


def _deleting(status) -> bool:
    """Whether a service's deletion runs or is done: billing ends."""
    return status == RETIRED or v.state_of(status) == v.STATE_DELETING


def _ensure_deleted(vendor: MariadbCloud, service: dict) -> bool:
    """Deletes a service, retrying while MariaDB Cloud refuses, until its deletion runs.

    Returns:
        bool: Whether the service is gone or being deleted.
    """
    deadline = time.monotonic() + CLEANUP_TIMEOUT
    current = service
    while True:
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
        try:
            current = vendor.current_status(TYPE, current)
        except v.ObjectNotFound:
            return True
        except VendorApiError:
            pass  # asked again after the next delete


def _services_of_runs(vendor: MariadbCloud, run=None) -> list:
    """The services of a test run - of any run without one - that are not being deleted."""
    return [
        service for service in vendor.list_objects(TYPE, {RUN_LABEL: run})
        if not _deleting(service.get("status"))
    ]


def _delete_services(vendor: MariadbCloud, services: list, side_by_side: bool = True) -> list:
    """Deletes services side by side - one after the other at exit, where no
    thread pool takes work any more; returns those that could not be deleted."""
    calls = [lambda service=service: _ensure_deleted(vendor, service) for service in services]
    deleted = v.parallel(*calls) if side_by_side else [call() for call in calls]
    return [service for service, done in zip(services, deleted) if not done]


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


# --- Fixtures -------------------------------------------------------------------


class _Clouds:
    """MariaDB Cloud with the test keys, one vendor per key and organization the run uses."""

    def __init__(self):
        self.vendors = {}

    def use(self, key: str, organization) -> MariadbCloud:
        """The vendor working with the key in the organization, which the
        operations now use too.

        Stores the key with the organization as the default one in the test
        run's own secret store; the first use of a key and organization
        deletes the services earlier runs left behind there.
        """
        vendor = self.vendors.get((key, organization))
        if vendor is None:
            vendor = self.vendors[(key, organization)] = MariadbCloud(api_key=key, organization=organization)
            _log(f"working in {f'organization {organization}' if organization else 'the default organization'}")
            left = [service for service in _services_of_runs(vendor) if _stale(service)]
            if left:
                _log(f"deleting {len(left)} service(s) earlier runs left behind: {[s['name'] for s in left]}")
                _delete_services(vendor, left)
        operations.set_api_key(VENDOR, key, organization=organization)
        return vendor

    def sweep(self, side_by_side=True) -> list:
        """Deletes every service of this run in every organization used; returns what was
        left behind - the services, and a ``{"name", "id"}`` entry for an organization
        that could not be swept. One organization failing never stops the others'."""
        failed = []
        for vendor in list(self.vendors.values()):
            where = f"organization {vendor.organization}" if vendor.organization else "the default organization"
            try:
                left = _delete_services(vendor, _services_of_runs(vendor, RUN), side_by_side)
            except Exception as e:  # noqa: BLE001 - reported, and the next organization swept
                _log(f"could NOT sweep {where}, check it in the portal: {e}")
                failed.append({"name": f"<{where}>", "id": None})
                continue
            for service in left:
                _log(f"LEFT BEHIND in {where}, delete it in the portal: '{service['name']}' ({service['id']})")
                failed.append(service)
        return failed

    def close(self) -> None:
        for vendor in self.vendors.values():
            vendor.close()


@pytest.fixture(scope="module")
def clouds():
    """The vendors of the organizations the tests use.

    Deletes every service of this run when the module ends - or, when the
    run is interrupted, when the process exits.
    """
    found = _Clouds()
    # at exit, the thread pools no longer take work: delete one after the other
    atexit.register(found.sweep, False)
    try:
        yield found
    finally:
        _cancel_tasks()
        failed = found.sweep()
        atexit.unregister(found.sweep)
        api_keys.delete_api_key(VENDOR)
        operations.close_vendors()
        found.close()
        assert not failed, f"services left behind: {[s['name'] for s in failed]}"


@pytest.fixture
def cloud(clouds, request):
    """MariaDB Cloud with the key and in the organization of the test's kind of
    service, for the operations and for checks: a billed (``deploy``) test is
    a dedicated service, a ``deploy_free`` one the serverless service."""
    kind = DEDICATED if request.node.get_closest_marker("deploy") else SERVERLESS
    return clouds.use(*_credentials(kind))


@pytest.fixture
def deployment(cloud, request):
    """Names the service of a test, and deletes it after the test, whatever happened.

    A billed (``deploy``) test's service is a dedicated one, named with
    :data:`DEDICATED_NAME_PREFIX`."""
    names = []
    dedicated = request.node.get_closest_marker("deploy") is not None

    def name(kind: str) -> str:
        names.append(_name(kind, dedicated))
        return names[-1]

    yield name
    _cancel_tasks()
    for service in _services_of_runs(cloud, RUN):
        if service["name"] in names:
            assert _ensure_deleted(cloud, service), f"'{service['name']}' could not be deleted"


def _default(items: list) -> str:
    """The name of the item marked default, else of the first."""
    return next((item["name"] for item in items if item["default"]), items[0]["name"])


_offers = {}


@pytest.fixture
def offer(cloud):
    """Where the services go: the provider and location, found once per key and organization."""
    where = (cloud.api_key, cloud.organization)
    if where not in _offers:
        _offers[where] = _find_offer(cloud)
    return _offers[where]


def _find_offer(cloud) -> dict:
    info = cloud.object_info(TYPE)
    provider = os.environ.get("DBA_TEST_MARIADB_CLOUD_PROVIDER") or _default(info["providers"])
    location = os.environ.get("DBA_TEST_MARIADB_CLOUD_LOCATION") or _default(
        [loc for loc in info["locations"] if loc["provider"] == provider]
    )
    _log(f"deploying on {provider} in {location}")
    return {"provider": provider, "location": location}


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
        _log(f"  {message['text']}")
    return snapshot


def _completed(answer: dict) -> dict:
    snapshot = _ended(answer)
    assert snapshot["status"] == task_manager.COMPLETED, snapshot.get("error") or snapshot
    return snapshot["result"]


def _smallest_cluster(cloud, topology: str):
    """The fewest nodes above one MariaDB Cloud lists for a topology - the smallest that
    still replicates (es-replica lists 1 too) - None where it lists none."""
    counts = [
        choice["value"]
        for choice in v.applying_choices(cloud.settings_info(TYPE)["settings"], "nodes", {"topology": topology})
    ]
    return min((count for count in counts if count > 1), default=None)


def _settings(offer: dict, name: str, topology: str, **more) -> dict:
    return {
        "name": name,
        "provider": offer["provider"],
        "location": offer["location"],
        "topology": topology,
        "labels": {RUN_LABEL: RUN, STARTED_LABEL: str(STARTED)},
        **more,
    }


def _create(settings: dict, on_ready=None) -> dict:
    """Validates the settings, then creates the service and waits until it is ready."""
    checked = operations.validate_settings(VENDOR, TYPE, settings, PROJECT)
    assert checked["valid"], checked["errors"]
    _log(f"creating '{settings['name']}' ({settings['topology']})")
    started = time.monotonic()
    service = _completed(operations.create_object(VENDOR, TYPE, settings, PROJECT, on_ready=on_ready))
    _log(f"'{settings['name']}' is ready after {time.monotonic() - started:.0f} s")
    assert service["state"] == v.STATE_READY
    assert service["name"] == settings["name"]
    assert _prop(service, "topology") == settings["topology"]
    assert service["labels"][RUN_LABEL] == RUN
    assert service["labels"][v.PROJECT_LABEL] == PROJECT
    return service


def _delete(name: str, on_deleted=None) -> None:
    """Deletes the service through the delete task and checks it is gone."""
    result = _completed(operations.delete_object(VENDOR, TYPE, name, PROJECT, on_deleted=on_deleted))
    assert result["deleted"]["name"] == name
    assert name not in [s["name"] for s in operations.list_objects(VENDOR, TYPE, project=PROJECT)]
    _log(f"'{name}' is gone")


def _found(name: str) -> dict:
    """The service as the project lists it - by the run's label too - and its status, which must agree."""
    [listed] = [s for s in operations.list_objects(VENDOR, TYPE, project=PROJECT) if s["name"] == name]
    tagged = operations.list_objects(VENDOR, TYPE, tags={RUN_LABEL: RUN}, project=PROJECT)
    assert name in [s["name"] for s in tagged]
    status = operations.object_status(VENDOR, TYPE, name, PROJECT)
    assert (status["id"], status["state"]) == (listed["id"], v.STATE_READY)
    return status


# --- The deployments ----------------------------------------------------------


@pytest.mark.deploy_free
def test_deploy_a_serverless_service(cloud, deployment, offer):
    """The cheapest service: its topology alone makes it serverless, and it takes no size.
    Given no allowed_ips, anyone may connect - with the account the API gives for it.

    Created and deleted with the hooks the MCP tools pass, as an agent would: the
    create stores an MCP connection a session opens on, the delete drops it."""
    dba_functions = pytest.importorskip("mcp_plugin.lib.dba_functions", reason="the mcp plugin is not on the plugins path")
    from mcp_plugin.lib import config

    kind = config.CONNECTION_KIND_MCP
    name = deployment("sls")
    service = _create(
        _settings(offer, name, "serverless-standalone"),
        on_ready=functools.partial(dba_functions.store_connection, kind),
    )
    assert _prop(service, "service_type") == "transactional_serverless"
    uri = service.get("connection")
    assert uri, f"the create stored no connection: {sorted(service)}"
    assert uri in config.list_stored_connection_uris(kind)
    found = _found(name)
    assert _prop(found, "service_type") == "transactional_serverless"
    assert "0.0.0.0/0" in [ip for endpoint in _prop(found, "endpoints") for ip in endpoint.get("allowed_ips") or ()]
    _connects(cloud, found)
    _connects_stored(uri, kind)
    _delete(name, on_deleted=dba_functions.drop_connections)
    assert uri not in config.list_stored_connection_uris(kind), "the delete left the connection stored"


def _connects_stored(uri: str, kind: str) -> None:
    """A session opens on the stored connection, with the password from the secret store; it is never shown."""
    from mysqlsh.globals import shell
    from mcp_plugin.lib import config

    session = shell.open_session(uri, config.get_connection_password(uri, kind))
    try:
        assert session.run_sql("SELECT 1").fetch_one()[0] == 1
    finally:
        session.close()


def _connects(cloud, found: dict) -> None:
    """A session opens on the service's address with its credentials; the password is never shown."""
    from mysqlsh.globals import shell

    address = cloud.connection_address(TYPE, found)
    assert address is not None, f"no address to connect to: {_prop(found, 'endpoints')}"
    credentials = cloud.connection_credentials(TYPE, found)
    assert credentials is not None, "MariaDB Cloud gave no credentials"
    session = shell.open_session({
        "scheme": "mariadb", "host": address["host"], "port": address["port"],
        "user": credentials["user"], "password": credentials["password"],
    })
    try:
        assert session.run_sql("SELECT 1").fetch_one()[0] == 1
    finally:
        session.close()


# The dedicated services are billed for as long as they exist, on an account
# others share: each is the smallest MariaDB Cloud offers its topology - the
# fewest nodes listed (above one where it replicates), the size with the least
# memory, the smallest storage -
# and is deleted as soon as its test has checked it. Only es-single grows, to
# the next storage size, to cover a change.


@pytest.mark.deploy
def test_deploy_a_single_node_and_change_it(cloud, deployment, offer):
    """A single node given no nodes, storage or size - the defaults the create fills in,
    the smallest offered - then its allow list replaced and its storage grown to the
    next size offered."""
    name = deployment("single")
    storage_sizes = [
        choice["value"]
        for choice in v.applying_choices(cloud.settings_info(TYPE)["settings"], "storage_gb", {"topology": "es-single"})
    ]
    assert len(storage_sizes) > 1, f"MariaDB Cloud lists no storage size to grow es-single to: {storage_sizes}"
    size = cloud._default_size("es-single", offer["provider"])
    service = _create(_settings(offer, name, "es-single", allowed_ips=["203.0.113.7"]))
    assert [_prop(service, key) for key in ("service_type", "size", "nodes", "storage_gb")] == [
        "transactional", size, 1, storage_sizes[0]
    ]

    _completed(operations.update_object(
        VENDOR, TYPE, name, {"allowed_ips": ["198.51.100.0/24", {"ip": "203.0.113.9", "comment": "dba test"}]},
        PROJECT,
    ))
    found = _found(name)
    allowed = sorted(ip for endpoint in _prop(found, "endpoints") or () for ip in endpoint.get("allowed_ips") or ())
    assert allowed == ["198.51.100.0/24", "203.0.113.9/32"]

    grown = next((gb for gb in storage_sizes if gb > _prop(found, "storage_gb")), None)
    assert grown, f"'{name}' has the largest storage size offered already"
    _completed(operations.update_object(VENDOR, TYPE, name, {"storage_gb": grown}, PROJECT))
    assert _prop(_found(name), "storage_gb") == grown

    _delete(name)


@pytest.mark.deploy
def test_deploy_a_primary_with_a_replica(cloud, deployment, offer):
    """The fewest nodes listed above one, of the smallest size given, replicating: all
    reported, and reachable through an endpoint. Storage is left to the create's default,
    the smallest."""
    name = deployment("replica")
    size = cloud._default_size("es-replica", offer["provider"])
    assert size, f"no size for es-replica on {offer['provider']}"
    nodes = _smallest_cluster(cloud, "es-replica")
    assert nodes, "MariaDB Cloud lists no node count above one for es-replica"
    service = _create(_settings(offer, name, "es-replica", size=size, nodes=nodes))
    assert _prop(service, "nodes") == nodes
    assert _prop(_found(name), "endpoints")
    _delete(name)


@pytest.mark.deploy
def test_deploy_a_galera_cluster(cloud, deployment, offer):
    """The fewest Galera nodes listed above one, of the size the create picks (the smallest). Not
    every organization's tier is offered Galera: then there is no size for it, and the
    test is skipped."""
    if not cloud._default_size("galera", offer["provider"]):
        pytest.skip(f"MariaDB Cloud offers no galera size on {offer['provider']} to this organization")
    nodes = _smallest_cluster(cloud, "galera")
    assert nodes, "MariaDB Cloud lists no node count above one for galera"
    name = deployment("galera")
    service = _create(_settings(offer, name, "galera", nodes=nodes))
    assert _prop(service, "nodes") == nodes
    assert _prop(_found(name), "topology") == "galera"
    _delete(name)
