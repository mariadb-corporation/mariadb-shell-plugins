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

"""The pytest plugin every dba test module uses - the vendor plugins' too.

Loaded with ``-p dba_plugin.dba_core.tests.fixtures`` by run_tests.py rather than
from a conftest.py, so that the tests of the vendor plugins, which live in
folders of their own, get the same fixtures and options.

* ``mock_api`` - a :class:`MockApi` every RestClient sends its requests to
  instead of the network, with the retry delays skipped.
* ``clean_api_keys`` - removes the stored dba API keys for the test and
  puts them back afterwards.
* ``live_api_key(vendor)`` - the API key a live test runs with, from
  ``DBA_TEST_<VENDOR>_API_KEY``; such tests are marked ``live`` and run
  only with ``--live``. They only read.
* Tests that deploy real objects take their key the same way and delete
  what they created, also when they fail. Those the vendor does not bill
  (a serverless service) are marked ``deploy_free`` and run with
  ``--deploy-free``; the others are marked ``deploy``. ``--deploy`` runs
  both.
* Node access against real SSH servers: tests marked ``ssh`` run against
  sshd containers they start on this machine's container engine
  (``--ssh``), those marked ``proxmox`` on a container they create at the
  Proxmox VE cluster of the stored ``proxmox`` key (``--proxmox``).
* Tests marked ``go`` run upstream's Go code (the operator port's
  differential test) and run only with ``--go``.
"""

# cSpell:ignore mysqlsh MariaDB httpx

import json
import os
import re
import time

import pytest

from dba_plugin.dba_core.lib import rest_client
from dba_plugin.dba_core.lib.policy import AGENT, Caller


# An agent's call, as the MCP server makes it for any client but the editor.
AN_AGENT = Caller(kind=AGENT)


def task_ended(answer: dict, owner=None, timeout: float = 5.0) -> dict:
    """The snapshot of the task a call started, once it ended."""
    from mysqlsh import task_manager

    task = task_manager.get(answer["task_id"], owner)
    deadline = time.monotonic() + timeout
    while task.status not in task_manager.FINISHED_STATES:
        assert time.monotonic() < deadline, f"the task is still {task.status}"
        task.wait_for_change(task.version, 0.1)
    return task.snapshot()


def pytest_addoption(parser):
    parser.addoption(
        "--live",
        action="store_true",
        default=False,
        help="Also run the tests marked 'live', against the vendors' real APIs.",
    )
    parser.addoption(
        "--deploy-free",
        action="store_true",
        default=False,
        help="Also run the tests marked 'deploy_free', which create objects the vendors do not bill.",
    )
    parser.addoption(
        "--deploy",
        action="store_true",
        default=False,
        help="Also run every test deploying objects at the vendors, billed ones too "
        "('deploy' and 'deploy_free').",
    )
    parser.addoption(
        "--containers",
        action="store_true",
        default=False,
        help="Also run the tests marked 'containers', against this machine's container engine.",
    )
    parser.addoption(
        "--ssh",
        action="store_true",
        default=False,
        help="Also run the tests marked 'ssh', against sshd containers on this machine's container engine.",
    )
    parser.addoption(
        "--proxmox",
        action="store_true",
        default=False,
        help="Also run the tests marked 'proxmox', on a container they create at the Proxmox VE cluster of "
        "the stored proxmox key.",
    )
    parser.addoption(
        "--go",
        action="store_true",
        default=False,
        help="Also run the tests marked 'go': the operator port against upstream's Go code.",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "live: test against a vendor's real API. Skipped unless --live is given.",
    )
    config.addinivalue_line(
        "markers",
        "deploy_free: test creating objects a vendor does not bill. "
        "Skipped unless --deploy-free or --deploy is given.",
    )
    config.addinivalue_line(
        "markers",
        "deploy: test creating billed objects at a vendor. Skipped unless --deploy is given.",
    )
    config.addinivalue_line(
        "markers",
        "containers: test creating containers on this machine's container engine. "
        "Skipped unless --containers is given.",
    )
    config.addinivalue_line(
        "markers",
        "ssh: test of node access against sshd containers. Skipped unless --ssh is given.",
    )
    config.addinivalue_line(
        "markers",
        "proxmox: test of node access on a Proxmox VE container. Skipped unless --proxmox is given.",
    )
    config.addinivalue_line(
        "markers",
        "go: test running upstream's Go code (needs Go and a mariadb-operator checkout). "
        "Skipped unless --go is given.",
    )


def pytest_collection_modifyitems(config, items):
    for marker, options, reason in (
        ("live", ("--live",), "a live API test: pass --live to run it"),
        ("deploy_free", ("--deploy-free", "--deploy"),
         "a test deploying objects the vendor does not bill: pass --deploy-free to run it"),
        ("deploy", ("--deploy",), "a test deploying billed objects: pass --deploy to run it"),
        ("containers", ("--containers",),
         "a test on this machine's container engine: pass --containers to run it"),
        ("ssh", ("--ssh",), "a test against sshd containers: pass --ssh to run it"),
        ("proxmox", ("--proxmox",), "a test on a Proxmox VE container: pass --proxmox to run it"),
        ("go", ("--go",), "a differential test against upstream's Go code: pass --go to run it"),
    ):
        if any(config.getoption(option) for option in options):
            continue
        skip = pytest.mark.skip(reason=reason)
        for item in items:
            # not item.keywords: it holds names and parameters too, e.g. a vendor's
            if item.get_closest_marker(marker) is not None:
                item.add_marker(skip)


# A CA certificate made for the tests; its key was thrown away.
TEST_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBcjCCARigAwIBAgIUN9dfmmoJ6TcdbLCFDo/+P5V+kqgwCgYIKoZIzj0EAwIw
FjEUMBIGA1UEAwwLZGJhIHRlc3QgQ0EwIBcNMjYxMjIzMTYzODIwWhgPMjEyNjEx
MjkxNjM4MjBaMBYxFDASBgNVBAMMC2RiYSB0ZXN0IENBMFkwEwYHKoZIzj0CAQYI
KoZIzj0DAQcDQgAEhMedd6ZTMyQfglRvRG+qny/FRUarIA2Id25c4pCvBam/xH5e
BUfz6d8heBaJy/sitPyLg5CVGTN/5P4+a2rqq6NCMEAwHQYDVR0OBBYEFCNTT6xw
iRnTgoGq45z/04zJ4+4EMA8GA1UdEwEB/wQFMAMBAf8wDgYDVR0PAQH/BAQDAgIE
MAoGCCqGSM49BAMCA0gAMEUCIDSym9HooXWU1uoX9859g3stqrKrtUnPo0L809+d
k1U1AiEAtA64h+2vIrmnVnNTV2F9zsXQXiK4UO14VOq70wrYlvg=
-----END CERTIFICATE-----
"""


class MockApi:
    """A vendor API in the test process.

    Routes are matched in the order added, on the method and the URL's path
    (a full match of a regular expression); a route without a match answers
    404. Every request is recorded in ``requests`` as a dict: method, path,
    params, json, headers.
    """

    def __init__(self):
        self.routes = []
        self.requests = []

    def add(self, method, path, json=None, status=200, headers=None, times=None):
        """Adds a route.

        Args:
            method (str): The HTTP method.
            path (str): A regular expression the whole path must match.
            json: The body to answer with, or a callable taking the recorded
                request and returning ``(status, body)``.
            status (int): The status to answer with.
            headers (dict): Response headers.
            times (int): Answer this many requests only, then fall through
                to the next matching route.
        """
        self.routes.append(
            {
                "method": method.upper(),
                "path": re.compile(path),
                "json": json,
                "status": status,
                "headers": headers or {},
                "times": times,
            }
        )
        return self

    def requests_to(self, method, path):
        """The recorded requests of a method to a path (a regular expression)."""
        pattern = re.compile(path)
        return [
            request
            for request in self.requests
            if request["method"] == method.upper() and pattern.fullmatch(request["path"])
        ]

    def handle(self, request):
        import httpx2

        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = request.content.decode("utf-8", "replace")
        recorded = {
            "method": request.method,
            "path": request.url.path,
            "params": dict(request.url.params),
            "json": body,
            "headers": dict(request.headers),
        }
        self.requests.append(recorded)

        for route in self.routes:
            if route["method"] != request.method or not route["path"].fullmatch(request.url.path):
                continue
            if route["times"] is not None:
                if route["times"] <= 0:
                    continue
                route["times"] -= 1

            status, answer = route["status"], route["json"]
            if callable(answer):
                status, answer = answer(recorded)
            if answer is None:
                return httpx2.Response(status, headers=route["headers"])
            return httpx2.Response(status, json=answer, headers=route["headers"])

        return httpx2.Response(
            404, json={"error": {"code": "not_found", "message": f"no route for {request.method} {request.url.path}"}}
        )


@pytest.fixture(autouse=True)
def own_packages(request, monkeypatch, tmp_path_factory):
    """Keeps the tests off the user's own package repository and settings:
    some add packages that are none. The live ones share a folder that stays,
    so that the published packages are fetched once."""
    from dba_plugin.dba_core.lib.packages import settings

    own = tmp_path_factory.mktemp("own")
    folder = str(own / settings.FOLDER_NAME)
    if any(request.node.get_closest_marker(name) for name in ("containers", "ssh", "proxmox", "deploy")):
        folder = settings.default_folder() + "-tests"
    monkeypatch.setattr(settings, "_path", lambda: str(own / settings.SETTINGS_FILE))
    monkeypatch.setattr(settings, "default_folder", lambda: folder)
    yield folder


def add_garbd(folder, version: str = "26.4.27.1") -> str:
    """A stand-in for a garbd package in the package repository, for
    linux-arm64, its content the version: its SHA-256."""
    import hashlib

    from dba_plugin.dba_core.lib.packages import settings

    package = folder / f"garbd-{version}-linux-arm64.tar.gz"
    package.write_bytes(version.encode())
    settings.open_repository().add("garbd", version, "linux-arm64", [str(package)])
    return hashlib.sha256(version.encode()).hexdigest()


@pytest.fixture
def garbd_packages(own_packages):
    """The live tests' garbd: the packages in the folder
    ``DBA_TEST_GARBD_PACKAGES`` names, such as ``out`` of
    mariadb-shell-topology-components, added to the tests' package
    repository; the test is skipped without one."""
    import re

    from dba_plugin.dba_core.lib.packages import settings

    folder, repository = os.environ.get("DBA_TEST_GARBD_PACKAGES"), settings.open_repository()
    for name in sorted(os.listdir(folder)) if folder else ():
        match = re.fullmatch(r"garbd-([0-9.]+)-(linux-(?:x64|arm64))\.tar\.gz", name)
        if match:
            repository.add("garbd", match[1], match[2], [os.path.join(folder, name)], replace=True)
    if not repository.versions("garbd"):
        pytest.skip("no garbd package: DBA_TEST_GARBD_PACKAGES names no folder with one")


@pytest.fixture
def mock_api(monkeypatch):
    import httpx2

    from dba_plugin.dba_core.lib import operations

    api = MockApi()
    monkeypatch.setattr(rest_client, "_transport_factory", lambda: httpx2.MockTransport(api.handle))
    monkeypatch.setattr(rest_client, "_sleep", lambda seconds: None)
    # a vendor the operations share keeps the client - and the mock - it was
    # made with: none is carried from one test to the next
    operations.close_vendors()
    yield api
    operations.close_vendors()


def _dba_secrets():
    from mysqlsh.globals import shell

    from dba_plugin.dba_core.lib import api_keys

    return [name for name in shell.list_secrets() if api_keys.is_dba_secret(name)]


@pytest.fixture
def clean_api_keys():
    from mysqlsh.globals import shell

    from dba_plugin.dba_core.lib import operations

    saved = {name: shell.read_secret(name) for name in _dba_secrets()}
    for name in saved:
        shell.delete_secret(name)
    operations.close_vendors()
    yield
    operations.close_vendors()
    for name in _dba_secrets():
        shell.delete_secret(name)
    for name, value in saved.items():
        shell.store_secret(name, value)


def env_api_key(vendor_name: str) -> str:
    """The API key live and deploy tests run with, from ``DBA_TEST_<VENDOR>_API_KEY``;
    the test is skipped without one."""
    variable = f"DBA_TEST_{vendor_name.upper()}_API_KEY"
    key = os.environ.get(variable)
    if not key:
        pytest.skip(f"{variable} is not set")
    return key


def env_credentials(vendor_name: str, kind: str = None) -> tuple:
    """The API key and organization a live or deploy test of a kind runs with:
    ``DBA_TEST_<VENDOR>_<KIND>_API_KEY`` and ``..._<KIND>_ORGANIZATION``, else
    the plain key with the kind's organization or ``DBA_TEST_<VENDOR>_ORGANIZATION``;
    the organization None for the key's default one. Skips the test without a key."""
    prefix = f"DBA_TEST_{vendor_name.upper()}_"
    key = os.environ.get(f"{prefix}{kind}_API_KEY") if kind else None
    organization = os.environ.get(f"{prefix}{kind}_ORGANIZATION") if kind else None
    if not key:
        key = env_api_key(vendor_name)
        organization = organization or os.environ.get(f"{prefix}ORGANIZATION")
    return key, organization or None


@pytest.fixture
def live_api_key():
    return env_api_key
