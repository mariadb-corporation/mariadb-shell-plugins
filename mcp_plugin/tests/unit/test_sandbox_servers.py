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

"""Tests for the sandbox tools' versions: lib/sandbox_servers.py and the tools.

Finding, downloading and installing a server is the dba plugin's
``server_packages``, tested there (``dba_plugin/dba_core/tests/unit/
test_server_packages.py``). Here: that the sandbox tools reach it, report its
errors as tool errors with the same message, and say so without the dba plugin.

The one test that really downloads and really deploys is marked ``e2e`` and runs
only with ``--e2e`` (``run_tests.py --e2e``).
"""

# cSpell:ignore mysqlsh MariaDB mariadbd

import asyncio
import functools
import builtins
import os
from types import SimpleNamespace

import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import mysqlsh

from dba_plugin.dba_core.lib import server_packages
from mcp_plugin.lib import sandbox_functions, sandbox_servers
import mcp_plugin.tests.unit.helpers as helpers


# --------------------------------------------------------------------------
# The adapter over the dba plugin's server_packages
# --------------------------------------------------------------------------


def test_the_sources_are_the_libraries():
    """The sandbox's names for where a server came from are the library's."""
    assert sandbox_servers.SOURCE_PATH == server_packages.SOURCE_PATH
    assert sandbox_servers.SOURCE_INSTALLED == server_packages.SOURCE_INSTALLED
    assert sandbox_servers.SOURCE_DOWNLOADED == server_packages.SOURCE_DOWNLOADED


def test_a_library_error_is_a_tool_error_with_its_message():
    with pytest.raises(ToolError, match="major.minor"):
        sandbox_servers.available_versions("not-a-version")
    with pytest.raises(ToolError, match="major.minor"):
        sandbox_servers.resolve("latest")


def test_resolve_logs_through_the_mcp_log(monkeypatch):
    """The library's log lines go where the MCP server's other events go."""
    seen = {}

    def resolve(version, log):
        seen["log"] = log
        return server_packages.ResolvedServer(version, None, server_packages.SOURCE_PATH)

    monkeypatch.setattr(server_packages, "resolve", resolve)

    assert sandbox_servers.resolve("11.8.9").version == "11.8.9"
    assert seen["log"] is sandbox_servers.general.log_event


def test_without_the_dba_plugin_a_version_is_refused_with_the_reason(monkeypatch):
    real_import = builtins.__import__

    def without_dba(name, *args, **kwargs):
        if name.startswith("dba_plugin"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_dba)

    with pytest.raises(ToolError, match="needs the dba plugin") as failure:
        sandbox_servers.resolve("11.8")
    assert "on the PATH" in str(failure.value)


# --------------------------------------------------------------------------
# The MCP tools
# --------------------------------------------------------------------------


def test_the_listing_tool_answers_with_the_shipped_versions():
    """Over the protocol, the tool lists what the shipped index publishes."""
    result = helpers.call_tool(
        function_groups=["sandbox"],
        tool_name="sandbox.get_info",
        arguments={"detail": "available_versions"},
    )

    assert result.is_error is False
    versions = helpers.tool_payload(result)["available_versions"]
    assert versions == sandbox_servers.available_versions()
    assert versions, "the shipped index publishes nothing for this platform"


def test_the_listing_tool_gives_the_maturity_of_a_preview_or_rc():
    """Beside the list, the maturity of the versions of the series the index marks."""
    result = helpers.call_tool(
        function_groups=["sandbox"],
        tool_name="sandbox.get_info",
        arguments={"detail": "available_versions"},
    )

    assert result.is_error is False
    payload = helpers.tool_payload(result)
    assert payload["maturity"] == sandbox_servers.version_maturity(payload["available_versions"])


def test_version_maturity_is_that_of_the_marked_series(monkeypatch):
    """The tool server runs in its own process, so the marking is checked here."""
    library = sandbox_servers._packages()
    index = json.loads(json.dumps(library.load_index()))
    newest = max(index["serverVersions"], key=lambda e: (e["major"], e["minor"]))
    for entry in index["serverVersions"]:
        entry.pop("maturity", None)
    newest["maturity"] = "RC"
    monkeypatch.setattr(library, "load_index", lambda: index)
    series = f"{newest['major']}.{newest['minor']}"
    older = min(index["serverVersions"], key=lambda e: (e["major"], e["minor"]))

    versions = [f"{older['major']}.{older['minor']}.{older['latestPatch']}", f"{series}.{newest['latestPatch']}"]
    assert sandbox_servers.version_maturity(versions) == {versions[1]: "RC"}


@pytest.mark.parametrize("levels", [2, 1])
def test_the_listing_tool_lists_one_series(levels):
    """The series argument switches it to the releases below that series.

    Run for both shapes it accepts: a major.minor series and a bare major.
    """
    series = ".".join(sandbox_servers.available_versions()[0].split(".")[:levels])

    result = helpers.call_tool(
        function_groups=["sandbox"],
        tool_name="sandbox.get_info",
        arguments={"detail": "available_versions", "series": series},
    )

    assert result.is_error is False
    listed = helpers.tool_payload(result)["available_versions"]
    assert listed == sandbox_servers.available_versions(series)


def test_the_listing_tool_reports_a_bad_series():
    """A malformed series comes back as a tool error that still has its message.

    Because it is raised as a ToolError: SDK 2.1 answers anything else that
    reaches it with a bare "Error executing tool".
    """
    result = helpers.call_tool(
        function_groups=["sandbox"],
        tool_name="sandbox.get_info",
        arguments={"detail": "available_versions", "series": "not-a-version"},
    )

    assert result.is_error is True
    assert "major.minor" in helpers.tool_payload(result)


def _deploy_tool(monkeypatch, resolved):
    """Registers the sandbox tools against stand-ins and returns its deploy.

    Driven in-process rather than over stdio because what is being checked is
    the message a successful deploy answers with, and paying for a real server
    start - three times, once per source - to read a string back would be a
    poor trade. The shell's ``sandbox`` global and the secret store are the two
    seams: neither is what these tests are about, and both have real side
    effects.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        resolved: What :func:`sandbox_servers.resolve` should answer, or None
            to make any call to it a failure.

    Returns:
        A ``(deploy, deployed)`` pair: the tool function, and the list every
        call's options dict is appended to.
    """
    import mysqlsh.globals

    deployed = []
    monkeypatch.setattr(
        mysqlsh.globals,
        "sandbox",
        SimpleNamespace(deploy=lambda port, options: deployed.append((port, options))),
        raising=False,
    )
    monkeypatch.setattr(
        sandbox_functions.config,
        "store_connection",
        lambda uri, password, kind=None, path=None: None,
    )

    def resolve(version):
        assert resolved is not None, f"resolve({version!r}) should not have been called"
        return resolved

    monkeypatch.setattr(sandbox_servers, "resolve", resolve)

    recorder = helpers.ToolRecorder()
    sandbox_functions.register_sandbox_tools(recorder)
    return functools.partial(recorder.tools["sandbox.run_action"], None, "deploy"), deployed


def test_deploy_without_a_version_says_nothing_about_one(monkeypatch):
    """The message is unchanged when no version was asked for."""
    deploy, deployed = _deploy_tool(monkeypatch, None)

    message = asyncio.run(deploy(3399))["message"]

    assert message == "Sandbox instance deployed and started on port 3399."
    assert deployed[0][1].get("mariadbdPath") is None


def test_deploy_on_the_path_server_names_the_version_it_got(monkeypatch):
    """A series request reports the patch release that actually runs.

    And passes no ``mariadbdPath``: the shell finds the server on the PATH
    itself, which is the whole reason the PATH is searched first.
    """
    deploy, deployed = _deploy_tool(
        monkeypatch,
        server_packages.ResolvedServer("12.3.2", None, sandbox_servers.SOURCE_PATH),
    )

    message = asyncio.run(deploy(3399, server_version="12.3"))["message"]

    assert "MariaDB 12.3.2" in message
    assert "found on the PATH" in message
    # No binary was named, so nothing has to be named to start it again either.
    assert "start it again" not in message
    assert "mariadbdPath" not in deployed[0][1]


@pytest.mark.parametrize(
    "source, description",
    [
        (sandbox_servers.SOURCE_INSTALLED, "already downloaded"),
        (sandbox_servers.SOURCE_DOWNLOADED, "downloaded now"),
    ],
)
def test_deploy_on_a_downloaded_server_says_how_to_start_it_again(
    monkeypatch, source, description
):
    """A server that is not the PATH's is passed through, and named for later.

    The action ``start`` takes no ``server_version``, so an instance built on a
    downloaded server would come back up on the PATH's server unless the client
    is told what to pass. That makes the path part of the answer, not a detail.
    """
    binary = os.path.join("/srv", "roots", "11.8.9", "bin", "mariadbd")
    deploy, deployed = _deploy_tool(
        monkeypatch, server_packages.ResolvedServer("11.8.9", binary, source)
    )

    message = asyncio.run(deploy(3399, server_version="11.8.9"))["message"]

    assert f"MariaDB 11.8.9 ({description})" in message
    assert f"mariadbd_path='{binary}'" in message
    assert deployed[0][1]["mariadbdPath"] == binary


def test_deploy_refuses_a_version_and_a_path_together(allowed_temp_dir):
    """The two arguments that both name the server cannot both be given."""
    result = helpers.call_tool(
        function_groups=["sandbox"],
        tool_name="sandbox.run_action",
        arguments={
            "action": "deploy",
            "port": helpers.find_free_port(),
            "sandbox_dir": allowed_temp_dir,
            "server_version": "11.8",
            "mariadbd_path": "/usr/bin/mariadbd",
        },
    )

    assert result.is_error is True
    assert "cannot be combined" in helpers.tool_payload(result)


def test_deploy_reports_an_unknown_version_without_deploying(allowed_temp_dir):
    """An impossible version is refused before a sandbox directory is touched."""
    port = helpers.find_free_port()

    result = helpers.call_tool(
        function_groups=["sandbox"],
        tool_name="sandbox.run_action",
        arguments={
            "action": "deploy",
            "port": port,
            "sandbox_dir": allowed_temp_dir,
            "server_version": "99.9.9",
        },
    )

    assert result.is_error is True
    assert not os.path.isdir(os.path.join(allowed_temp_dir, str(port)))


# --------------------------------------------------------------------------
# The real thing
# --------------------------------------------------------------------------


@pytest.mark.e2e
def test_a_sandbox_really_runs_a_downloaded_server(allowed_temp_dir, monkeypatch):
    """Downloads a published server for real and deploys a sandbox on it.

    The one test here that reaches the network. It proves the parts the stubbed
    tests cannot: that the published packages are still downloadable and still
    match their checksums, that a real one extracts to a server that really
    runs, and that the shell's sandbox accepts the path this hands it.

    The version is deliberately the OLDEST the index publishes, so that it is
    not the one the developer's machine has on its PATH - a test that resolved
    to the PATH server would download nothing and prove none of the above.

    **Runs on whatever platform it finds itself on.** The package it fetches is
    chosen by ``available_versions``, which filters the index by
    ``server_packages.platform_key`` - so this pulls the Linux package on
    Linux and the macOS one on macOS, and skips itself on a platform the index
    publishes nothing for. It is marked ``e2e`` because it reaches the network
    and downloads a few hundred megabytes, not because of where it runs; CI
    invokes ``run_tests.py`` without ``--e2e``, so it does not run there at all.
    """
    versions = sandbox_servers.available_versions()
    if not versions:
        pytest.skip("no server packages are published for this platform")

    wanted = versions[0]
    if server_packages.path_server_version() == wanted:
        pytest.skip(f"the server on the PATH is already {wanted}")

    # Installed into the test's own root so the developer's home is left alone.
    root = os.path.join(allowed_temp_dir, "servers")
    monkeypatch.setattr(server_packages, "server_root", lambda: root)

    resolved = sandbox_servers.resolve(wanted)
    assert resolved.source == sandbox_servers.SOURCE_DOWNLOADED
    assert resolved.version == wanted

    from mysqlsh.globals import sandbox, shell

    port = helpers.find_free_port()
    sandbox.deploy(
        port,
        {
            "password": "mcp_pytest_root",
            "sandboxDir": allowed_temp_dir,
            "ssl": False,
            "mariadbdPath": resolved.mariadbd_path,
        },
    )
    try:
        session = shell.open_session(f"root:mcp_pytest_root@127.0.0.1:{port}")
        try:
            running = session.run_sql("SELECT VERSION()").fetch_one()[0]
        finally:
            session.close()

        # The sandbox runs the version that was downloaded, not the PATH's.
        assert running.startswith(wanted)
    finally:
        sandbox.stop(port, {"sandboxDir": allowed_temp_dir, "password": "mcp_pytest_root"})
        sandbox.delete(port, {"sandboxDir": allowed_temp_dir})
