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

# cSpell:ignore mysqlsh MariaDB

import os
import shutil
import tempfile
from types import SimpleNamespace

import pytest

import mysqlsh

from mcp_plugin.lib import config
import mcp_plugin.tests.unit.helpers as helpers


def pytest_addoption(parser):
    """Adds the option that opts a run into the end-to-end tests.

    They are left out of a normal run rather than merely being slow-marked,
    because they deploy their own servers, reach the network and install
    software outside the plugin - none of which a routine ``run_tests.py`` is
    expected to do. One of them downloads a MariaDB server package, which is a
    few hundred megabytes.
    """
    parser.addoption(
        "--e2e",
        action="store_true",
        default=False,
        help=(
            "Also run the tests marked 'e2e'. They are skipped otherwise: they "
            "deploy their own servers, and download a server package or install "
            "the migration tooling."
        ),
    )
    _add_keycloak_option(parser)


def _add_keycloak_option(parser):
    """Adds the option that opts a run into the tests against a real Keycloak."""
    parser.addoption(
        "--keycloak",
        action="store_true",
        default=False,
        help=(
            "Also run the tests marked 'keycloak', against the realm the "
            "KEYCLOAK_* environment variables describe."
        ),
    )


def pytest_collection_modifyitems(config, items):
    """Orders the shared-sandbox lifecycle and skips the end-to-end tests.

    ``test_sandbox_deploy`` runs first (it deploys the shared sandbox) and
    ``test_sandbox_shutdown`` runs last (it tears it down); every other test
    runs in between and uses the deployed sandbox. This uses the native pytest
    collection hook so no ordering plugin is required.

    Anything marked ``e2e`` is skipped unless ``--e2e`` was given. Skipped and
    not deselected on purpose: a run then still reports that the test exists
    and why it did not run, instead of silently collecting one test fewer.
    """
    first, last, middle = [], [], []
    for item in items:
        if item.name == "test_sandbox_deploy":
            first.append(item)
        elif item.name == "test_sandbox_shutdown":
            last.append(item)
        else:
            middle.append(item)
    items[:] = first + middle + last

    if not config.getoption("--keycloak"):
        skip_keycloak = pytest.mark.skip(
            reason="live Keycloak test: pass --keycloak (run_tests.py --keycloak) to run it"
        )
        for item in items:
            if "keycloak" in item.keywords:
                item.add_marker(skip_keycloak)

    if config.getoption("--e2e"):
        return

    skip_e2e = pytest.mark.skip(
        reason="end-to-end test: pass --e2e (run_tests.py --e2e) to run it"
    )
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(skip_e2e)


@pytest.fixture(scope="session", autouse=True)
def non_interactive_shell():
    """Runs the shell non-interactively for the duration of the test session."""
    mysqlsh.globals.shell.options.set("useWizards", False)
    yield


@pytest.fixture
def gui_mode():
    """Serves the rest of the test as a server started with ``--gui``.

    GUI mode is a process-wide global (see
    :func:`mcp_plugin.lib.general.set_gui_mode`), and in a real run it is set
    once by a server that then blocks. A test has to put it back, or every test
    after it would run with the path allow-list off and the
    connection-management tools registered.
    """
    from mcp_plugin.lib import general as lib_general

    previous = lib_general.is_gui_mode()
    lib_general.set_gui_mode(True)
    try:
        yield
    finally:
        lib_general.set_gui_mode(previous)


@pytest.fixture
def stored_connections():
    """Stores the two test connections, restoring prior state afterwards.

    Any connections that existed before the test are backed up (URI and
    password) and restored exactly on teardown, so the test leaves the secret
    store as it found it.

    Yields:
        The list of test connection URIs.
    """
    # Back up the connections that existed prior to the test, then remove them
    # so the test starts from a clean, known set.
    original_connections = helpers.backup_connections()
    helpers.clear_connections()

    for uri in helpers.TEST_CONNECTION_URIS:
        config.store_connection(uri, helpers.TEST_CONNECTION_PASSWORD)

    yield list(helpers.TEST_CONNECTION_URIS)

    # Restore the original set of connections exactly: drop everything that is
    # currently stored, then re-store the backed-up connections.
    helpers.clear_connections()
    helpers.restore_connections(original_connections)


@pytest.fixture
def allowed_temp_dir():
    """Provides a temp directory registered as an allowed path.

    The directory (and anything created inside it) and the allowed-paths
    configuration are restored/removed after the test.

    Yields:
        The absolute path of the temporary directory.
    """
    had_settings = config.settings_file_exists()
    original_paths = config.get_allowed_paths()

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_dir = os.path.abspath(temp_dir)
        config.set_allowed_paths(original_paths + [temp_dir])
        try:
            yield temp_dir
        finally:
            if had_settings:
                config.set_allowed_paths(original_paths)
            else:
                settings_path = config.get_settings_file_path()
                if os.path.exists(settings_path):
                    os.remove(settings_path)


@pytest.fixture
def clean_config():
    """Isolates connection secrets, their details and settings.json for a test.

    The current connections (URI, password and details) and the
    allowed-paths settings are
    backed up before the test and restored exactly afterwards, so a test may
    freely add, clear or delete connections and paths.
    """
    original_connections = helpers.backup_connections()
    had_settings = config.settings_file_exists()
    original_paths = config.get_allowed_paths()

    try:
        yield
    finally:
        helpers.clear_connections()
        helpers.restore_connections(original_connections)
        if had_settings:
            config.set_allowed_paths(original_paths)
        else:
            settings_path = config.get_settings_file_path()
            if os.path.exists(settings_path):
                os.remove(settings_path)


def _read_bytes(path):
    """Returns a file's bytes, or None if it does not exist."""
    if not os.path.exists(path):
        return None

    with open(path, "rb") as content:
        return content.read()


def _restore_bytes(path, data) -> None:
    """Puts a file back as _read_bytes found it, removing it if it was absent."""
    if data is None:
        if os.path.exists(path):
            os.remove(path)
        return

    with open(path, "wb") as content:
        content.write(data)


@pytest.fixture
def saved_settings():
    """Puts settings.json back exactly as the test found it, every setting."""
    path = config.get_settings_file_path()
    before = _read_bytes(path)
    yield
    _restore_bytes(path, before)


def _generic_oauth_secrets() -> set:
    """Returns the OAuth secrets in the generic group: client secrets and keys."""
    return {
        key for key in mysqlsh.globals.shell.list_secrets() if key.startswith("MCP:OAUTH:")
    }


@pytest.fixture
def tenant_config():
    """Isolates the multi-tenant configuration for a test.

    settings.json (which says whether the server is multi-tenant) and
    users.json - and oauth_clients.json - are backed up as BYTES and put back
    exactly; the OAuth secrets the test added to the generic group (client
    secrets, the signing key) are deleted; and every secret group the test
    created - a user's API key and connections - is deleted
    afterwards, so a test may add and remove users freely without touching the
    developer's own. Groups that existed before the test are left alone. The
    process-wide multi-tenant flag a server would set is turned off again.

    Yields:
        None
    """
    from mcp_plugin.lib import general as lib_general
    from mcp_plugin.lib import tenants

    from mcp_plugin.lib import oauth_config

    settings_path = config.get_settings_file_path()
    users_path = tenants.get_users_file_path()
    clients_path = oauth_config.get_clients_file_path()
    settings = _read_bytes(settings_path)
    users = _read_bytes(users_path)
    clients = _read_bytes(clients_path)
    groups_before = set(tenants.list_groups())
    oauth_secrets_before = _generic_oauth_secrets()

    try:
        yield
    finally:
        lib_general.set_multi_tenant(False)
        for group in set(tenants.list_groups()) - groups_before:
            try:
                tenants.purge_group(group)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass

        for key in _generic_oauth_secrets() - oauth_secrets_before:
            try:
                mysqlsh.globals.shell.delete_secret(key)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass

        _restore_bytes(settings_path, settings)
        _restore_bytes(users_path, users)
        _restore_bytes(clients_path, clients)


@pytest.fixture(scope="session")
def sandbox():
    """Provides a shared sandbox context for the whole test session.

    The context (port, directory, connection URI and password) is created once;
    the sandbox directory is registered as an allowed path so the sandbox and db
    tools accept it. The connection is registered in the secret store by
    sandbox.deploy (via test_sandbox_deploy), not by this fixture.

    The sandbox itself is deployed by ``test_sandbox_deploy`` (which runs first)
    and torn down by ``test_sandbox_shutdown`` (which runs last). This fixture's
    finalizer only performs a best-effort stop/delete as a safety net, then
    removes the connection secret, the allowed-path entry and the directory.

    Yields:
        A namespace with ``port``, ``sandbox_dir``, ``uri``, ``password`` and
        ``instance_dir`` attributes.
    """
    if not helpers.server_binary_available():
        pytest.skip("No MariaDB/MySQL server binary available for sandboxes.")

    sandbox_dir = os.path.abspath(tempfile.mkdtemp(prefix="mcp_sandbox_"))
    port = helpers.find_free_port()
    ctx = SimpleNamespace(
        port=port,
        sandbox_dir=sandbox_dir,
        uri=f"mariadb://root@127.0.0.1:{port}",
        password="mcp_pytest_root",
        instance_dir=os.path.join(sandbox_dir, str(port)),
        # Set to True by test_sandbox_deploy on success; dependent tests skip
        # when it is False (native replacement for a dependency plugin).
        deployed=False,
    )

    # Register the sandbox directory as an allowed path so the sandbox and db
    # tools accept it. The connection itself is registered by sandbox.deploy
    # (see test_sandbox_deploy) and removed again by sandbox.delete.
    had_settings = config.settings_file_exists()
    original_paths = config.get_allowed_paths()
    config.set_allowed_paths(original_paths + [sandbox_dir])

    try:
        yield ctx
    finally:
        # Safety-net teardown in case test_sandbox_shutdown did not run.
        for tool_name, arguments in (
            (
                "sandbox.run_action",
                {
                    "action": "stop", "port": port,
                    "sandbox_dir": sandbox_dir,
                    "password": ctx.password,
                },
            ),
            ("sandbox.run_action", {"action": "delete", "port": port, "sandbox_dir": sandbox_dir}),
        ):
            try:
                helpers.call_tool(["sandbox"], tool_name, arguments)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass

        try:
            config.delete_connection(ctx.uri)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass

        if had_settings:
            config.set_allowed_paths(original_paths)
        else:
            settings_path = config.get_settings_file_path()
            if os.path.exists(settings_path):
                os.remove(settings_path)

        shutil.rmtree(sandbox_dir, ignore_errors=True)
