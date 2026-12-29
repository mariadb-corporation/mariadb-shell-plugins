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

"""Sandbox lifecycle tests for the MariaDB MCP server, driven over stdio.

The lifecycle is split into two parts ordered around the rest of the suite by
the ``pytest_collection_modifyitems`` hook in conftest.py:

* ``test_sandbox_deploy`` runs first and deploys the shared sandbox instance.
* All other tests run in between and use that shared sandbox (see the
  ``sandbox`` fixture and ``test_db_sql.py``).
* ``test_sandbox_shutdown`` runs last and stops and deletes the sandbox,
  verifying the teardown.

The db and shutdown tests skip when ``sandbox.deployed`` is False (i.e. the
deployment failed). All are skipped if no MariaDB/MySQL server binary is on the
PATH.
"""

# cSpell:ignore mysqlsh MariaDB mcpserver mariadbd

import asyncio
import os
import re
import socket
from types import SimpleNamespace

import pytest

# The MCP client SDK is required to talk to the stdio server.
pytest.importorskip("mcp")

from mcp_plugin.lib import config, sandbox_functions
import mcp_plugin.tests.unit.helpers as helpers

# A deploy initializes a data directory and starts the server, so it needs a
# far more generous timeout than a normal tool call.
DEPLOY_TIMEOUT = 300


def _sandbox_call(tool_name, arguments, timeout=None):
    """Calls a sandbox tool over stdio and returns the CallToolResult."""
    return helpers.call_tool(
        function_groups=["sandbox"],
        tool_name=tool_name,
        arguments=arguments,
        timeout=timeout,
    )


def test_sandbox_deploy(sandbox):
    """Part 1: deploys the shared sandbox and verifies it is up. Runs first."""
    # TLS is disabled so the deploy does not depend on a working openssl for
    # certificate generation; a sandbox is for local testing only.
    deploy_result = _sandbox_call(
        "sandbox.run_action",
        {
            "action": "deploy", "port": sandbox.port,
            "sandbox_dir": sandbox.sandbox_dir,
            "password": sandbox.password,
            "ssl": False,
        },
        timeout=DEPLOY_TIMEOUT,
    )
    assert deploy_result.is_error is False
    # Mark the sandbox as deployed so dependent tests run (and are torn down).
    sandbox.deployed = True
    assert os.path.isdir(sandbox.instance_dir)

    # Deploy registers the instance as a configured connection, so it now shows
    # up in db.list_connections.
    listed = helpers.tool_payload(
        helpers.call_tool(function_groups=["db"], tool_name="db.list_connections")
    )
    assert sandbox.uri in listed

    # Filed in the Sandboxes folder, which the list above does not show: an
    # agent sees a plain URI, and only the extension sees the folder.
    stored = config.resolve_connection_uri(sandbox.uri)
    assert (
        config.get_connection_details(stored)["path"]
        == config.SANDBOX_CONNECTION_PATH
    )

    # The deployed instance reports a vendor and a version.
    instance = helpers.tool_payload(
        _sandbox_call(
            "sandbox.get_info",
            {"detail": "instance", "port": sandbox.port, "sandbox_dir": sandbox.sandbox_dir},
        )
    )["instance"]
    assert instance["vendor"] in ("MariaDB", "MySQL")
    assert isinstance(instance["version"], str) and instance["version"] != ""
    assert (instance["port"], instance["status"]) == (sandbox.port, "running")


def test_sandbox_shutdown(sandbox):
    """Part 2: stops and deletes the shared sandbox. Runs last."""
    if not sandbox.deployed:
        pytest.skip("sandbox was not deployed")

    stop_result = _sandbox_call(
        "sandbox.run_action",
        {
            "action": "stop", "port": sandbox.port,
            "sandbox_dir": sandbox.sandbox_dir,
            "password": sandbox.password,
        },
    )
    assert stop_result.is_error is False

    delete_result = _sandbox_call(
        "sandbox.run_action",
        {"action": "delete", "port": sandbox.port, "sandbox_dir": sandbox.sandbox_dir},
    )
    assert delete_result.is_error is False

    # After a successful delete the instance directory is gone.
    assert not os.path.isdir(sandbox.instance_dir)

    # Delete also removes the connection that deploy registered. An empty
    # connection list yields no content blocks, i.e. a None payload.
    listed = helpers.tool_payload(
        helpers.call_tool(function_groups=["db"], tool_name="db.list_connections")
    ) or []
    assert sandbox.uri not in listed


def test_sandbox_dir_outside_allowed_paths_is_rejected(allowed_temp_dir, tmp_path):
    """A sandbox_dir outside the allowed paths must be rejected by the server."""
    disallowed_dir = str(tmp_path / "not_allowed")
    os.makedirs(disallowed_dir, exist_ok=True)

    result = _sandbox_call(
        "sandbox.get_info",
        {"port": helpers.find_free_port(), "sandbox_dir": disallowed_dir},
    )

    # The path guard raises, which the MCP server reports as a tool error.
    assert result.is_error is True
    payload = helpers.tool_payload(result)
    assert isinstance(payload, str) and "not allowed" in payload


@pytest.mark.parametrize("tool_name, choice, argument", [
    ("sandbox.run_action", {"action": "deploy"}, "mariadbd_path"),
    ("sandbox.run_action", {"action": "deploy"}, "openssl_path"),
    ("sandbox.run_action", {"action": "start"}, "mariadbd_path"),
    ("sandbox.get_info", {"detail": "instance"}, "mariadbd_path"),
])
def test_an_executable_outside_allowed_paths_is_rejected(
    allowed_temp_dir, tmp_path, tool_name, choice, argument
):
    """An executable outside the allowed paths is refused before anything runs."""
    disallowed = tmp_path / "not_allowed" / "binary"
    disallowed.parent.mkdir()
    disallowed.write_text("")

    arguments = {**choice, "port": helpers.find_free_port(), argument: str(disallowed)}
    if argument == "openssl_path":
        arguments["ssl"] = True  # openssl is only run for certificates
    result = _sandbox_call(tool_name, arguments)

    assert result.is_error is True
    payload = helpers.tool_payload(result)
    assert isinstance(payload, str) and "not allowed" in payload


def _list_instances_tool(monkeypatch, sandbox_dir, versions=None):
    """Registers the sandbox tools against stand-ins; returns the instances' reader.

    Driven in-process: what is checked is how the default sandbox path is
    read, and a real deploy per case would cost minutes to lay out a few
    directories. The shell's ``sandbox`` and ``shell`` globals are the seams.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        sandbox_dir: What the shell's ``sandboxDir`` option should answer.
        versions: The version sandbox.version reports per port; a port not
            in it reports None.

    Returns:
        A ``(list_instances, asked)`` pair: a call of the tool, and the list
        every call to sandbox.version is recorded in as ``(port, options)``.
    """
    import mysqlsh.globals

    versions = versions or {}
    asked = []

    def version(port, options):
        asked.append((port, options))
        return versions.get(port)

    monkeypatch.setattr(
        mysqlsh.globals, "sandbox", SimpleNamespace(version=version), raising=False
    )
    monkeypatch.setattr(
        mysqlsh.globals,
        "shell",
        SimpleNamespace(options={"sandboxDir": sandbox_dir}),
        raising=False,
    )

    recorder = helpers.ToolRecorder()
    sandbox_functions.register_sandbox_tools(recorder)
    get_info = recorder.tools["sandbox.get_info"]
    return lambda **arguments: asyncio.run(get_info(None, **arguments))["instances"], asked


def _make_instance(base_dir, port):
    """Lays out what the shell leaves behind for a deployed instance."""
    instance_dir = os.path.join(str(base_dir), str(port))
    os.makedirs(instance_dir)
    with open(os.path.join(instance_dir, "my.cnf"), "w", encoding="utf-8") as f:
        f.write("[mysqld]\n")


def test_list_instances_without_a_sandbox_path_is_empty(monkeypatch, tmp_path):
    """Nothing deployed yet means no sandbox path, which is not an error."""
    list_instances, asked = _list_instances_tool(
        monkeypatch, str(tmp_path / "never_created")
    )

    assert list_instances() == []
    assert asked == []


def test_list_instances_reports_port_version_and_status(monkeypatch, tmp_path):
    """Each instance is reported by port, with its version and whether it runs.

    Only ``<port>/my.cnf`` counts as an instance: the shell's boilerplate
    directory, a stray file and a port directory without an option file are
    all skipped.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        running_port = listener.getsockname()[1]
        stopped_port = helpers.find_free_port()

        _make_instance(tmp_path, running_port)
        _make_instance(tmp_path, stopped_port)
        os.makedirs(tmp_path / "3399")
        os.makedirs(tmp_path / "boilerplate-mariadb-12.3.2-MariaDB")
        (tmp_path / "3398").write_text("")

        list_instances, asked = _list_instances_tool(
            monkeypatch,
            str(tmp_path),
            versions={running_port: "12.3.2", stopped_port: "11.8.9"},
        )
        instances = list_instances()

    assert instances == sorted(
        [
            {"port": running_port, "version": "12.3.2", "status": "running"},
            {"port": stopped_port, "version": "11.8.9", "status": "stopped"},
        ],
        key=lambda instance: instance["port"],
    )
    # Asked of the path that was listed, not left to the shell's default.
    assert {options["sandboxDir"] for _, options in asked} == {str(tmp_path)}


def test_list_instances_keeps_an_unknown_version(monkeypatch, tmp_path):
    """An instance whose version cannot be determined is listed, as None."""
    port = helpers.find_free_port()
    _make_instance(tmp_path, port)
    list_instances, _ = _list_instances_tool(monkeypatch, str(tmp_path))

    assert list_instances() == [{"port": port, "version": None, "status": "stopped"}]


def test_list_instances_expands_the_home_directory(monkeypatch, tmp_path):
    """The option may be spelled with ``~``, as the shell itself accepts."""
    monkeypatch.setenv("HOME", str(tmp_path))
    port = helpers.find_free_port()
    _make_instance(tmp_path / "sandboxes", port)
    list_instances, asked = _list_instances_tool(monkeypatch, "~/sandboxes")

    assert [instance["port"] for instance in list_instances()] == [port]
    assert asked[0][1]["sandboxDir"] == str(tmp_path / "sandboxes")


def test_list_instances_reports_one_instance_by_port(monkeypatch, tmp_path):
    """A port asks about that instance alone, and still answers a list."""
    wanted = helpers.find_free_port()
    other = helpers.find_free_port()
    _make_instance(tmp_path, wanted)
    _make_instance(tmp_path, other)
    list_instances, asked = _list_instances_tool(
        monkeypatch, str(tmp_path), versions={wanted: "12.3.2", other: "11.8.9"}
    )

    assert list_instances(port=wanted) == [
        {"port": wanted, "version": "12.3.2", "status": "stopped"}
    ]
    # Only the instance asked about was asked for its version.
    assert [port for port, _ in asked] == [wanted]


def test_list_instances_by_port_reports_a_running_instance(monkeypatch, tmp_path):
    """The one instance asked about is probed like any other."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        _make_instance(tmp_path, port)
        list_instances, _ = _list_instances_tool(monkeypatch, str(tmp_path))

        assert list_instances(port=port) == [
            {"port": port, "version": None, "status": "running"}
        ]


def test_list_instances_by_port_without_an_instance_is_empty(monkeypatch, tmp_path):
    """No sandbox on the port - or no sandbox path at all - is an empty list."""
    port = helpers.find_free_port()
    # A directory with no my.cnf is not an instance.
    os.makedirs(tmp_path / str(port))
    list_instances, asked = _list_instances_tool(monkeypatch, str(tmp_path))

    assert list_instances(port=port) == []

    list_instances, asked = _list_instances_tool(
        monkeypatch, str(tmp_path / "never_created")
    )
    assert list_instances(port=port) == []
    assert asked == []


def _registered(
    monkeypatch,
    gui,
    sandbox_calls,
    stored,
    deleted=None,
    stored_under=None,
    stored_password=None,
):
    """Registers the sandbox tools in or out of GUI mode, against stand-ins.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        gui (bool): Whether the server is in GUI mode.
        sandbox_calls (list): Every call to the shell's sandbox, as
            ``(name, port, options)``.
        stored (list): Every stored connection, as
            ``(uri, kind, path, password)``.
        deleted (list): Every deleted connection, as ``(uri, kind)``.
        stored_under (dict): kind -> the URI configured in that list, for
            resolve_connection_uri and find_connection to answer with.
        stored_password: What the secret store holds for it, or an exception
            for a secret it cannot read.

    Returns:
        The registered tools, by name.
    """
    import mysqlsh.globals

    def read_secret(uri, kind=None):
        if isinstance(stored_password, Exception):
            raise stored_password
        return stored_password

    def recorder(name):
        return lambda port, options=None: sandbox_calls.append((name, port, options))

    monkeypatch.setattr(
        mysqlsh.globals,
        "sandbox",
        SimpleNamespace(
            deploy=recorder("deploy"),
            delete=recorder("delete"),
            stop=recorder("stop"),
        ),
        raising=False,
    )
    monkeypatch.setattr(
        sandbox_functions.config,
        "store_connection",
        lambda uri, password, kind=None, path=None: stored.append(
            (uri, kind, path, password)
        ),
    )
    monkeypatch.setattr(
        sandbox_functions.config,
        "resolve_connection_uri",
        lambda uri, kind=None: (stored_under or {}).get(kind),
    )
    monkeypatch.setattr(
        sandbox_functions.config,
        "delete_connection",
        lambda uri, kind=None: (deleted if deleted is not None else []).append(
            (uri, kind)
        ),
    )
    monkeypatch.setattr(
        sandbox_functions.config,
        "find_connection",
        lambda uri, kinds=None, mcp_user_id=None: next(
            (
                ((stored_under or {})[kind], kind)
                for kind in kinds
                if kind in (stored_under or {})
            ),
            None,
        ),
    )
    monkeypatch.setattr(
        sandbox_functions.config,
        "get_connection_password",
        read_secret,
    )
    monkeypatch.setattr(
        sandbox_functions.restd, "sandbox_deployment_dirs", lambda base, port: []
    )
    monkeypatch.setattr(sandbox_functions.general, "is_gui_mode", lambda: gui)

    recorder_server = helpers.ToolRecorder()
    sandbox_functions.register_sandbox_tools(recorder_server)
    return recorder_server.tools


def test_deploy_offers_mcp_access_only_with_gui():
    """--gui advertises mcp_access on sandbox.run_action; without it, nothing does."""
    gui = helpers.list_tools(["sandbox"], gui=True)["sandbox.run_action"]
    plain = helpers.list_tools(["sandbox"])["sandbox.run_action"]

    assert gui.input_schema["properties"]["mcp_access"]["type"] == "boolean"
    assert "mcp_access" in gui.description
    assert "mcp_access" not in plain.input_schema["properties"]
    assert "mcp_access" not in plain.description
    # Only the one argument differs.
    assert set(gui.input_schema["properties"]) - set(
        plain.input_schema["properties"]
    ) == {"mcp_access"}


def test_deploy_stores_the_connection_in_the_list_asked_for(monkeypatch):
    """mcp_access picks the shared list or the extension's own, in /Sandboxes."""
    calls, stored = [], []
    tools = _registered(monkeypatch, True, calls, stored)

    asyncio.run(tools["sandbox.run_action"](None, "deploy", 3399, password="pw"))
    asyncio.run(tools["sandbox.run_action"](None, "deploy", 3398, password="pw", mcp_access=False))

    assert [(uri, kind) for uri, kind, _, _ in stored] == [
        ("mariadb://root@127.0.0.1:3399", config.CONNECTION_KIND_MCP),
        ("mariadb://root@127.0.0.1:3398", config.CONNECTION_KIND_GUI),
    ]
    assert {path for _, _, path, _ in stored} == {config.SANDBOX_CONNECTION_PATH}
    # Not an option of the shell's own deploy.
    assert all("mcpAccess" not in options for _, _, options in calls)


def test_deploy_without_gui_stores_in_the_shared_list(monkeypatch):
    """An agent's sandbox goes where the agent can open it."""
    calls, stored = [], []
    tools = _registered(monkeypatch, False, calls, stored)

    asyncio.run(tools["sandbox.run_action"](None, "deploy", 3399, password="pw"))

    assert stored[0][1] == config.CONNECTION_KIND_MCP


@pytest.mark.parametrize(
    "given, expected",
    [({"password": ""}, ""), ({"password": "chosen"}, "chosen")],
    ids=["empty", "chosen"],
)
def test_deploy_stores_the_password_it_sets(monkeypatch, given, expected):
    """The stored password is the one root was given, an empty one included."""
    calls, stored = [], []
    tools = _registered(monkeypatch, False, calls, stored)

    asyncio.run(tools["sandbox.run_action"](None, "deploy", 3399, **given))

    assert {k: v for k, v in calls[0][2].items() if k == "password"} == given
    assert [password for _, _, _, password in stored] == [expected]


def test_deploy_without_a_password_generates_and_stores_one(monkeypatch):
    """Left out, root gets a random password that only the secret store holds."""
    calls, stored = [], []
    tools = _registered(monkeypatch, False, calls, stored)

    answer = asyncio.run(tools["sandbox.run_action"](None, "deploy", 3399))
    asyncio.run(tools["sandbox.run_action"](None, "deploy", 3398))

    given = [options["password"] for _, _, options in calls]
    assert [password for _, _, _, password in stored] == given
    for password in given:
        assert len(password) == 24
        assert password.isascii() and password.isalnum()
    # Generated afresh for each instance.
    assert given[0] != given[1]
    # The agent never sees it.
    assert given[0] not in str(answer)


def test_deploy_description_recommends_no_password():
    """The agent is told to leave the password out, not to make one up."""
    description = " ".join(
        helpers.list_tools(["sandbox"])["sandbox.run_action"].description.split()
    )

    assert "password: deploy, stop. Leave this out" in description
    assert "only when the user explicitly asks" in description
    assert "freshly generated" not in description
    assert "Required" not in description


def test_stop_uses_the_password_deploy_stored(monkeypatch):
    """Windows asks for the shutdown with root's password; the caller has none."""
    monkeypatch.setattr(sandbox_functions, "os", helpers.OsNamed("nt"))
    calls = []
    stop = _registered(
        monkeypatch,
        False,
        calls,
        [],
        stored_under={config.CONNECTION_KIND_MCP: "mariadb://root@127.0.0.1:3399"},
        stored_password="from-the-store",
    )["sandbox.run_action"]

    asyncio.run(stop(None, "stop", 3399))
    asyncio.run(stop(None, "stop", 3399, password="given"))

    assert [options["password"] for _, _, options in calls] == [
        "from-the-store",
        "given",
    ]


def test_stop_off_windows_does_not_read_the_store(monkeypatch):
    """Elsewhere the shell ignores the password, so none is looked up."""
    monkeypatch.setattr(sandbox_functions, "os", helpers.OsNamed("posix"))
    calls = []
    stop = _registered(
        monkeypatch,
        False,
        calls,
        [],
        stored_under={config.CONNECTION_KIND_MCP: "mariadb://root@127.0.0.1:3399"},
        stored_password="from-the-store",
    )["sandbox.run_action"]

    asyncio.run(stop(None, "stop", 3399))

    assert "password" not in calls[0][2]


def test_stop_without_a_stored_password_passes_none(monkeypatch):
    """A sandbox deployed by hand has no connection; the shell does without."""
    monkeypatch.setattr(sandbox_functions, "os", helpers.OsNamed("nt"))
    calls = []
    stop = _registered(monkeypatch, False, calls, [])["sandbox.run_action"]

    asyncio.run(stop(None, "stop", 3399))

    assert "password" not in calls[0][2]


def test_stop_with_a_secret_gone_from_the_store_passes_none(monkeypatch):
    """The connection is registered but its secret was deleted since."""
    monkeypatch.setattr(sandbox_functions, "os", helpers.OsNamed("nt"))
    calls = []
    stop = _registered(
        monkeypatch,
        False,
        calls,
        [],
        stored_under={config.CONNECTION_KIND_MCP: "mariadb://root@127.0.0.1:3399"},
        stored_password=RuntimeError("Could not find secret"),
    )["sandbox.run_action"]

    asyncio.run(stop(None, "stop", 3399))

    assert "password" not in calls[0][2]


def test_stop_with_a_failing_lookup_passes_none(monkeypatch):
    """The same connection stored under two spellings must not break stop."""
    import mysqlsh

    monkeypatch.setattr(sandbox_functions, "os", helpers.OsNamed("nt"))
    calls = []
    stop = _registered(monkeypatch, False, calls, [])["sandbox.run_action"]

    def ambiguous(uri, kinds=None, mcp_user_id=None):
        raise mysqlsh.Error(f"'{uri}' names more than one configured connection")

    monkeypatch.setattr(sandbox_functions.config, "find_connection", ambiguous)

    asyncio.run(stop(None, "stop", 3399))

    assert [name for name, _, _ in calls] == ["stop"]
    assert "password" not in calls[0][2]


def test_delete_removes_the_connection_from_either_list(monkeypatch):
    """Whichever list deploy put the connection in, delete finds it there."""
    calls, stored, deleted = [], [], []
    tools = _registered(
        monkeypatch,
        True,
        calls,
        stored,
        deleted,
        stored_under={config.CONNECTION_KIND_GUI: "mariadb://root@127.0.0.1:3399"},
    )

    asyncio.run(tools["sandbox.run_action"](None, "delete", 3399))

    assert deleted == [("mariadb://root@127.0.0.1:3399", config.CONNECTION_KIND_GUI)]


@pytest.mark.parametrize("arguments, message", [
    ({"action": "restart"}, "`action` is one of `deploy`, `start`, `stop`, `kill`, `delete`, not `restart`"),
    ({"action": "kill", "timeout": 5}, "`kill` does not take `timeout`"),
    ({"action": "delete", "password": "pw"}, "`delete` does not take `password`"),
    # Not left out: false and "" are values
    ({"action": "start", "ssl": False, "allow_root_from": ""}, "`start` does not take `allow_root_from`, `ssl`"),
])
def test_an_action_refuses_what_it_does_not_take(monkeypatch, arguments, message):
    calls = []
    run_action = _registered(monkeypatch, True, calls, [])["sandbox.run_action"]

    with pytest.raises(Exception, match=re.escape(message)):
        asyncio.run(run_action(None, port=3399, **arguments))
    assert calls == []


def test_deploy_passes_an_empty_allow_root_from_on(monkeypatch):
    """An empty pattern asks for no remote root account."""
    calls = []
    tools = _registered(monkeypatch, True, calls, [])

    answer = asyncio.run(tools["sandbox.run_action"](None, "deploy", 3399, allow_root_from="", ssl=False))

    assert (calls[0][2]["allowRootFrom"], calls[0][2]["ssl"]) == ("", False)
    assert answer == {"message": "Sandbox instance deployed and started on port 3399.", "restd": []}


@pytest.mark.parametrize("arguments, message", [
    ({"detail": "vendor"}, "`detail` is one of `instances`, `instance`, `available_versions`, not `vendor`"),
    ({"detail": "instance"}, "`instance` needs `port`"),
    ({"mariadbd_path": "/x"}, "`instances` does not take `mariadbd_path`"),
    ({"detail": "available_versions", "port": 3399}, "`available_versions` does not take `port`"),
])
def test_a_detail_refuses_what_it_does_not_take(monkeypatch, tmp_path, arguments, message):
    read, asked = _list_instances_tool(monkeypatch, str(tmp_path))

    with pytest.raises(Exception, match=re.escape(message)):
        read(**arguments)
    assert asked == []


def test_an_instance_that_is_not_there_is_null(allowed_temp_dir):
    result = _sandbox_call(
        "sandbox.get_info",
        {"detail": "instance", "port": helpers.find_free_port(), "sandbox_dir": allowed_temp_dir},
    )
    assert result.is_error is False
    assert helpers.tool_payload(result) == {"instance": None}
