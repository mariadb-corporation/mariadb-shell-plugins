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

"""Tests for the msm.* MCP tools, driven over the stdio transport."""

# cSpell:ignore mysqlsh MariaDB

import asyncio
import os

import mysqlsh

import pytest

from mcp_plugin.lib import config
from msm_plugin.lib import lsp as msm_lsp
from msm_plugin.lib import management as management_lib
import mcp_plugin.tests.unit.helpers as helpers

SCHEMA_NAME = "mcp_pytest_schema"
COPYRIGHT_HOLDER = "MariaDB plc."

# A CREATE TABLE statement written into MSM section 140 (non-idempotent schema
# objects) of the development script so the prepared release has real content.
SECTION_140_SQL = """
CREATE TABLE `mcp_pytest_schema`.`mcp_pytest_table`(
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `name` VARCHAR(255)
);"""


def _accept_trust_path_callback():
    """Returns an elicitation callback that accepts and trusts the path.

    It answers every elicitation/create request with action "accept" and
    ``trust=True`` - i.e. the user confirming that the path should be added to
    the allowed paths.
    """
    import mcp.types as types

    async def _callback(context, params):
        return types.ElicitResult(action="accept", content={"trust": True})

    return _callback


def _decline_trust_path_callback():
    """Returns an elicitation callback that declines every request.

    It answers every elicitation/create request with action "decline" - i.e.
    the user refusing to add the path to the allowed paths.
    """
    import mcp.types as types

    async def _callback(context, params):
        return types.ElicitResult(action="decline")

    return _callback


def test_stdio_creates_msm_project(allowed_temp_dir):
    """Creating an MSM project through the server and verifying the result."""
    pytest.importorskip("mcp")

    result = helpers.call_tool(
        function_groups=["msm"],
        tool_name="msm.create_project",
        arguments={
            "schema_name": SCHEMA_NAME,
            "target_path": allowed_temp_dir,
            "copyright_holder": COPYRIGHT_HOLDER,
        },
    )

    assert result.is_error is False

    project_path = helpers.tool_payload(result)
    assert isinstance(project_path, str) and project_path != ""

    # The project folder must have been created inside the allowed directory
    # and must not be empty.
    assert os.path.isdir(project_path)
    assert os.path.abspath(project_path).startswith(os.path.abspath(allowed_temp_dir))
    assert os.listdir(project_path)


# The question travels as a request of the server's up to 2025-11-25 (None:
# the client's handshake) and in the call's result from 2026-07-28 on, where
# the client calls the tool again with the answer.
_PROTOCOLS = [None, "2026-07-28"]


@pytest.mark.parametrize("protocol", _PROTOCOLS)
def test_stdio_elicits_to_allow_new_path(clean_config, tmp_path, protocol):
    """Creating a project on a not-yet-allowed path succeeds when the user
    accepts the elicitation, and the path is then persisted as allowed."""
    pytest.importorskip("mcp")

    target_path = os.path.abspath(str(tmp_path / "new_project_root"))
    os.makedirs(target_path, exist_ok=True)

    # Precondition: the target path must not be allowed yet, so the server has
    # to ask the user (via elicitation) whether to trust it.
    assert config.is_path_allowed(target_path) is False

    result = helpers.call_tool(
        function_groups=["msm"],
        tool_name="msm.create_project",
        arguments={
            "schema_name": SCHEMA_NAME,
            "target_path": target_path,
            "copyright_holder": COPYRIGHT_HOLDER,
        },
        elicitation_callback=_accept_trust_path_callback(),
        protocol=protocol,
    )

    # The path was not allowed, but the accepted elicitation authorized it, so
    # the project is created.
    assert result.is_error is False

    project_path = helpers.tool_payload(result)
    assert isinstance(project_path, str) and project_path != ""
    assert os.path.isdir(project_path)
    assert os.path.abspath(project_path).startswith(target_path)

    # Accepting the elicitation persisted the path to the allowed paths, so a
    # later access no longer needs to ask.
    assert config.is_path_allowed(target_path) is True


@pytest.mark.parametrize("protocol", _PROTOCOLS)
def test_stdio_elicits_and_declines_new_path(clean_config, tmp_path, protocol):
    """Creating a project on a not-yet-allowed path is refused when the user
    declines the elicitation, and the path is not persisted."""
    pytest.importorskip("mcp")

    target_path = os.path.abspath(str(tmp_path / "new_project_root"))
    os.makedirs(target_path, exist_ok=True)

    # Precondition: the target path must not be allowed yet, so the server has
    # to ask the user (via elicitation) whether to trust it.
    assert config.is_path_allowed(target_path) is False

    result = helpers.call_tool(
        function_groups=["msm"],
        tool_name="msm.create_project",
        arguments={
            "schema_name": SCHEMA_NAME,
            "target_path": target_path,
            "copyright_holder": COPYRIGHT_HOLDER,
        },
        elicitation_callback=_decline_trust_path_callback(),
        protocol=protocol,
    )

    # Declining leaves the path disallowed, so the guard reports a tool error.
    assert result.is_error is True
    payload = helpers.tool_payload(result)
    assert isinstance(payload, str) and "not allowed" in payload

    # The path was not persisted and no project folder was created.
    assert config.is_path_allowed(target_path) is False
    assert os.listdir(target_path) == []


def test_stdio_deploy_schema_requires_the_db_group():
    """msm.deploy_schema is only advertised when the db group is served too.

    It needs a connection opened with db.connect, so serving the msm group on
    its own must leave it out - while still registering every other msm tool.
    """
    pytest.importorskip("mcp")

    msm_only = helpers.list_tool_names(["msm"])
    assert "msm.deploy_schema" not in msm_only
    # The tools registered around it are unaffected by the gate.
    assert "msm.create_project" in msm_only
    # Without its source live no task is started, so there are no task tools
    assert "msm.import_schema" in msm_only and "task.get" not in msm_only

    with_db = helpers.list_tool_names(["msm", "db"])
    assert "msm.deploy_schema" in with_db
    # A server without --gui: no gui_only tool (AGENT_TOOLS below)
    assert "msm.online_alter_table" not in with_db and "task.get" in with_db
    assert "msm.compare_schema" in with_db and "msm.compare_schema" not in msm_only
    assert "msm.import_schema" in with_db
    assert "db.connect" in with_db


def test_stdio_msm_project_lifecycle(allowed_temp_dir, sandbox):
    """Drives a project through every remaining msm.* tool over one session.

    A single persistent stdio session (one server subprocess) is used so the
    whole create -> edit -> release -> deploy-script -> deploy lifecycle runs
    against the same project. All paths live under the pre-allowed temp
    directory, so no elicitation is involved. This exercises the msm tools that
    the create/elicit tests do not touch (get/set version, sections, release,
    deployment script and the deployment itself onto the shared sandbox).
    """
    pytest.importorskip("mcp")

    if not sandbox.deployed:
        pytest.skip("sandbox was not deployed")

    async def _run():
        async with helpers.mcp_session(function_groups=["msm", "db"]) as call:
            def payload(result):
                assert result.is_error is False, helpers.tool_payload(result)
                return helpers.tool_payload(result)

            # Create the project inside the allowed directory.
            project_path = payload(
                await call(
                    "msm.create_project",
                    {
                        "schema_name": SCHEMA_NAME,
                        "target_path": allowed_temp_dir,
                        "copyright_holder": COPYRIGHT_HOLDER,
                    },
                )
            )
            assert isinstance(project_path, str) and os.path.isdir(project_path)

            # A freshly created project starts at development version 0.0.1 with
            # nothing released or deployed yet.
            info = payload(
                await call(
                    "msm.get_project",
                    {"schema_project_path": project_path},
                )
            )["project"]
            assert info["currentDevelopmentVersion"] == "0.0.1"
            assert info["lastReleasedVersion"] is None
            assert info["releasedVersions"] == [] and info["deploymentScriptVersions"] == []
            assert info["missingDeploymentScripts"] == info["unreleasedDeploymentScripts"] == []

            # Bump the development version and confirm it round-trips, then set
            # it back so the release below is created as 0.0.1.
            payload(
                await call(
                    "msm.run_release_action",
                    {"action": "set_version", "schema_project_path": project_path, "version": "0.0.2"},
                )
            )
            info = payload(
                await call(
                    "msm.get_project",
                    {"schema_project_path": project_path},
                )
            )["project"]
            assert info["currentDevelopmentVersion"] == "0.0.2"
            payload(
                await call(
                    "msm.run_release_action",
                    {"action": "set_version", "schema_project_path": project_path, "version": "0.0.1"},
                )
            )

            # Write SQL into section 140 of the development script and read it
            # back through the section tools.
            dev_file = os.path.join(
                project_path, "development", f"{SCHEMA_NAME}_next.sql"
            )
            assert os.path.isfile(dev_file)
            payload(
                await call(
                    "msm.set_section_sql_content",
                    {
                        "file_path": dev_file,
                        "section_id": "140",
                        "sql_content": SECTION_140_SQL,
                    },
                )
            )
            section_sql = payload(
                await call(
                    "msm.get_project",
                    {"detail": "section", "file_path": dev_file, "section_id": "140"},
                )
            )["section"]
            assert section_sql == SECTION_140_SQL.strip()

            # Prepare the first release (0.0.1 -> next 0.0.2). The first release
            # produces exactly the versions/<schema>_0.0.1.sql file.
            generated = payload(
                await call(
                    "msm.run_release_action",
                    {
                        "action": "prepare",
                        "schema_project_path": project_path,
                        "version": "0.0.1",
                        "next_version": "0.0.2",
                    },
                )
            )
            assert generated["version"] == "0.0.1" and len(generated["files"]) == 1

            # The release now shows up as the last released version, still
            # without its deployment script.
            info = payload(
                await call(
                    "msm.get_project",
                    {"schema_project_path": project_path},
                )
            )["project"]
            assert info["lastReleasedVersion"] == "0.0.1"
            assert info["releasedVersions"] == ["0.0.1"]
            assert info["missingDeploymentScripts"] == ["0.0.1"]

            # Generate the deployment script for the release; it must be created
            # as a real file and then be listed among the deployment versions.
            (deployment_script,) = payload(
                await call(
                    "msm.run_release_action",
                    {"action": "generate_script", "schema_project_path": project_path,
                     "version": "0.0.1"},
                )
            )["files"]
            assert os.path.isfile(deployment_script)
            info = payload(
                await call(
                    "msm.get_project",
                    {"schema_project_path": project_path},
                )
            )["project"]
            assert info["deploymentScriptVersions"] == ["0.0.1"]
            assert info["missingDeploymentScripts"] == []

            # Deploy the release onto the sandbox. msm.deploy_schema is the only
            # msm tool that needs a database connection, so the db group is
            # loaded alongside and db.connect provides the connection id.
            connection_id = payload(await call("db.connect", {"uri": sandbox.uri}))
            try:
                deploy_answer = await call(
                    "msm.deploy_schema",
                    {
                        "connection_id": connection_id,
                        "schema_project_path": project_path,
                        "version": "0.0.1",
                    },
                )
                deployed = payload(deploy_answer)
                assert "0.0.1" in deployed
                # What the verification found, as data beside the message
                # (failed only where this run has no mariadb-lsp to compare with)
                # `result` is the message, as before, so clients reading it keep working
                assert deploy_answer.structured_content["result"] == deployed
                verification = deploy_answer.structured_content["verification"]
                assert verification["version"] == "0.0.1"
                assert verification["status"] in ("verified", "failed"), verification
                if verification["status"] == "verified":
                    assert "Verified: the schema on the server matches release 0.0.1." in deployed

                # The schema and the table from section 140 are really there,
                # and the deployed version is now reported as such.
                tables = payload(
                    await call(
                        "db.list_objects",
                        {
                            "connection_id": connection_id,
                            "schema_name": SCHEMA_NAME,
                        },
                    )
                )
                # tool_payload hands back the bare entry for a single-entry
                # list, and the schema holds exactly one table.
                if isinstance(tables, dict):
                    tables = [tables]
                assert "mcp_pytest_table" in [
                    entry["name"] for entry in tables or []
                ]

                # The deployed schema, read back into a project of its own
                listed = payload(
                    await call(
                        "msm.import_schema",
                        {"source": "live", "dry_run": True,
                         "connection_id": connection_id, "schema": SCHEMA_NAME},
                    )
                )
                assert [t["name"] for t in listed["tables"]] == ["mcp_pytest_table"]
                assert listed["schema_version"] == "0.0.1"
                assert "msm_schema_version" in listed["left_out"]
                assert listed["project_folder_name"] == f"{SCHEMA_NAME}.msm.project"

                # The deployed schema compared with what it should be, then
                # changed by hand (needs mariadb-lsp, as the snapshot does)
                if msm_lsp.find_lsp() is not None:
                    for arguments in (
                        {"expected": "deployed"},
                        {"expected": "development", "schema_project_path": project_path},
                        {"expected": "release", "schema_project_path": project_path},
                    ):
                        compared = payload(
                            await call(
                                "msm.compare_schema",
                                {"connection_id": connection_id, "schema": SCHEMA_NAME,
                                 **arguments},
                            )
                        )
                        assert compared["equal"] is True, compared
                        assert compared["version"] == "0.0.1"
                    assert compared["expected"] == compared["expected_version"] == "0.0.1"
                    # Only some objects, and nothing changed
                    compared = payload(
                        await call(
                            "msm.compare_schema",
                            {"connection_id": connection_id, "schema": SCHEMA_NAME,
                             "objects": {"tables": ["mcp_pytest_table", "never_made"]}},
                        )
                    )
                    assert compared["partial"] is True and compared["equal"] is True
                    # Two versions of the project, with no connection at all
                    compared = payload(
                        await call(
                            "msm.compare_schema",
                            {"expected": "previous", "actual": "development",
                             "schema_project_path": project_path},
                        )
                    )
                    assert compared["expected"] == "0.0.1" and compared["version"] is None
                    payload(
                        await call(
                            "db.execute_sql",
                            {
                                "connection_id": connection_id,
                                "sql": f"ALTER TABLE `{SCHEMA_NAME}`.`mcp_pytest_table` "
                                "ADD COLUMN `by_hand` INT",
                            },
                        )
                    )
                    compared = payload(
                        await call(
                            "msm.compare_schema",
                            {"connection_id": connection_id, "schema": SCHEMA_NAME},
                        )
                    )
                    assert compared["equal"] is False
                    (table,) = compared["diff"]["tables"]["changed"]
                    assert table["columns"]["added"] == ["by_hand"]
                    payload(
                        await call(
                            "db.execute_sql",
                            {
                                "connection_id": connection_id,
                                "sql": f"ALTER TABLE `{SCHEMA_NAME}`.`mcp_pytest_table` "
                                "DROP COLUMN `by_hand`",
                            },
                        )
                    )
                    refused = await call(
                        "msm.compare_schema",
                        {"connection_id": connection_id, "schema": SCHEMA_NAME,
                         "expected": "9.9.9", "schema_project_path": project_path},
                    )
                    assert refused.is_error is True
                    assert "has no release 9.9.9" in str(helpers.tool_payload(refused))
                    # A referenced schema: the project refers to none
                    refused = await call(
                        "msm.compare_schema",
                        {"connection_id": connection_id, "reference": "sakila",
                         "schema_project_path": project_path},
                    )
                    assert refused.is_error is True
                    assert "does not refer to the schema `sakila`" in str(
                        helpers.tool_payload(refused)
                    )
                # Refused before a task starts, as msm.create_project refuses
                refused = await call(
                    "msm.import_schema",
                    {
                        "source": "live",
                        "connection_id": connection_id,
                        "schema": SCHEMA_NAME,
                        "target_path": allowed_temp_dir,
                    },
                )
                assert refused.is_error is True
                assert "already exists" in str(helpers.tool_payload(refused))
                started = payload(
                    await call(
                        "msm.import_schema",
                        {
                            "source": "live",
                            "connection_id": connection_id,
                            "schema": SCHEMA_NAME,
                            "target_path": os.path.join(allowed_temp_dir, "imported"),
                            "enforce_target_path": True,
                            "copyright_holder": COPYRIGHT_HOLDER,
                            "objects": {"tables": ["mcp_pytest_table"]},
                            "folder": "/Imported",
                        },
                    )
                )
                # A task, followed with task.get
                state = {"status": started["status"]}
                for _ in range(30):
                    if state["status"] in ("completed", "failed", "cancelled"):
                        break
                    state = payload(
                        await call(
                            "task.get", {"task_id": started["task_id"], "wait_ms": 1000}
                        )
                    )
                assert state["status"] == "completed", state
                imported = state["result"]
                assert imported["tables"] == 1 and imported["schema_version"] == "0.0.1"
                assert os.path.isdir(imported["project_path"])
                projects = payload(
                    await call("msm.get_project", {"detail": "projects"})
                )["projects"]
                assert {"project_path": imported["project_path"], "folder": "/Imported"} in [
                    {"project_path": p["project_path"], "folder": p["folder"]} for p in projects
                ]

                # The extension's tools (--gui only): the online ALTER TABLE
                # setting, written and read back, and one ALTER TABLE run online
                async with helpers.mcp_session(
                    function_groups=["msm", "db"], gui=True
                ) as gui_call:
                    gui_connection = payload(
                        await gui_call("db.connect", {"uri": sandbox.uri})
                    )
                    payload(
                        await gui_call(
                            "msm.set_project_settings",
                            {
                                "schema_project_path": project_path,
                                "settings": {"onlineAlter": {
                                    "maxRetries": 3,
                                    "tables": {"mcp_pytest_table": {"lockWait": 2}},
                                }},
                            },
                        )
                    )
                    settings = payload(
                        await gui_call(
                            "msm.get_online_alter_settings",
                            {"schema_project_path": project_path, "table": "mcp_pytest_table"},
                        )
                    )
                    assert settings["enabled"] is True and settings["options"]["lockWait"] == 2
                    assert settings["options"]["maxRetries"] == 3

                    # One ALTER TABLE run online, as a task followed with task.get
                    started = payload(
                        await gui_call(
                            "msm.online_alter_table",
                            {
                                "connection_id": gui_connection,
                                "schema": SCHEMA_NAME,
                                "table": "mcp_pytest_table",
                                "spec": "ADD COLUMN `mcp_note` INT",
                                "options": {"lockWait": 2},
                            },
                        )
                    )
                    state = {"status": started["status"]}
                    for _ in range(20):
                        if state["status"] in ("completed", "failed", "cancelled"):
                            break
                        state = payload(
                            await gui_call(
                                "task.get", {"task_id": started["task_id"], "wait_ms": 1000}
                            )
                        )
                    assert state["status"] == "completed", state
                    assert state["result"]["method"] == "INSTANT"
                    assert state["result"]["applied"] is True

                    refused = await gui_call(
                        "msm.online_alter_table",
                        {
                            "connection_id": gui_connection,
                            "schema": SCHEMA_NAME,
                            "table": "mcp_pytest_table",
                            "spec": "ADD COLUMN `x` INT, ALGORITHM=COPY",
                        },
                    )
                    assert refused.is_error is True
                    await gui_call("db.close", {"connection_id": gui_connection})
            finally:
                payload(
                    await call(
                        "db.execute_sql",
                        {
                            "connection_id": connection_id,
                            "sql": f"DROP SCHEMA IF EXISTS `{SCHEMA_NAME}`",
                        },
                    )
                )
                await call("db.close", {"connection_id": connection_id})

    asyncio.run(_run())


# --- the project list -----------------------------------------------------------


@pytest.fixture
def project_lists(tmp_path, monkeypatch):
    """Keeps every project list a test writes in a directory of its own."""
    from msm_plugin.lib import projects

    data_path = tmp_path / "msm_plugin_data"
    data_path.mkdir()
    monkeypatch.setattr(projects, "get_data_path", lambda: str(data_path))

    return projects


def _set_diagram(tools, path, document):
    """Adds or replaces a diagram through msm.edit_schema_diagram."""
    return _call(tools, "msm.edit_schema_diagram", "set", schema_project_path=path,
                 document=document)


def _call(tools, name, *args, **kwargs):
    """Calls one of the async msm tools, as a single-tenant stdio client."""
    return asyncio.run(tools[name](None, *args, **kwargs))


def _listed(tools):
    """The project list, through msm.get_project."""
    return _call(tools, "msm.get_project", "projects")["projects"]


def _project(tools, path):
    """A project's settings and versions, through msm.get_project."""
    return _call(tools, "msm.get_project", schema_project_path=path)["project"]


def _make_project(root, name):
    """Makes a folder that passes for a schema project and returns its path."""
    import json

    folder = os.path.join(root, f"{name}.msm.project")
    os.makedirs(folder)
    with open(os.path.join(folder, "msm.project.json"), "w", encoding="utf-8") as settings:
        json.dump({"schemaName": name}, settings)

    return folder


def test_the_project_colors_are_the_connection_colors(project_lists):
    """One palette for both lists, so a client shows them with one piece of code."""
    assert project_lists.COLORS == config.CONNECTION_COLORS


def test_the_project_list_is_managed_through_the_tools(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()
    shop = _make_project(allowed_temp_dir, "shop")
    assert _listed(tools) == []

    added = _call(tools, "msm.add_project", shop, folder="Shop", color="green")
    assert added == {
        "project_path": shop,
        "folder": "/Shop",
        "caption": "",
        "color": "green",
        "mcp_access": True,
        "schema_name": "shop",
        "exists": True,
    }
    assert _listed(tools) == [
        {**added, "development_version": None, "last_released_version": None}
    ]

    moved = _call(
        tools, "msm.update_project", schema_project_path=shop, folder="/Archive", caption="Old"
    )
    assert moved["folder"] == "/Archive"
    assert moved["caption"] == "Old"
    assert moved["color"] == "green"

    assert _call(tools, "msm.remove_project", schema_project_path=shop) == shop
    assert _listed(tools) == []
    assert os.path.isdir(shop)


def test_a_created_project_is_listed(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()

    created = _call(
        tools,
        "msm.create_project",
        SCHEMA_NAME,
        allowed_temp_dir,
        copyright_holder=COPYRIGHT_HOLDER,
    )

    [listed] = _listed(tools)
    assert listed["project_path"] == created
    assert listed["folder"] == "/"
    assert listed["schema_name"] == SCHEMA_NAME
    assert listed["development_version"] == "0.0.1"


def test_a_project_is_created_into_its_place_in_the_list(project_lists, allowed_temp_dir):
    from mcp.server.mcpserver.exceptions import ToolError

    tools = helpers.msm_tools()
    with pytest.raises(ToolError, match="not a color"):
        _call(tools, "msm.create_project", SCHEMA_NAME, allowed_temp_dir,
              copyright_holder=COPYRIGHT_HOLDER, color="teal")
    # Refused before the folder was made.
    assert os.listdir(allowed_temp_dir) == []

    _call(tools, "msm.create_project", SCHEMA_NAME, allowed_temp_dir,
          copyright_holder=COPYRIGHT_HOLDER, folder="Shop", caption="Shop", color="blue")
    [listed] = _listed(tools)
    assert (listed["folder"], listed["caption"], listed["color"]) == ("/Shop", "Shop", "blue")


def test_adding_a_project_needs_an_allowed_path(project_lists, clean_config, tmp_path):
    """The list is no way around the allowed paths."""
    from mcp.server.mcpserver.exceptions import ToolError

    tools = helpers.msm_tools()
    shop = _make_project(str(tmp_path), "shop")
    assert config.is_path_allowed(shop) is False

    with pytest.raises(ToolError, match="not allowed"):
        _call(tools, "msm.add_project", shop)

    assert _listed(tools) == []


def test_a_missing_project_is_listed_as_such(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()
    shop = _make_project(allowed_temp_dir, "shop")
    _call(tools, "msm.add_project", shop)
    os.remove(os.path.join(shop, "msm.project.json"))

    [listed] = _listed(tools)

    assert listed["exists"] is False
    assert listed["schema_name"] is None
    assert _call(tools, "msm.remove_project", shop) == shop


def test_a_bad_detail_is_refused_before_anything_is_written(project_lists, allowed_temp_dir):
    """The plugin's ValueError reaches the client as a tool error, nothing written."""
    from mcp.server.mcpserver.exceptions import ToolError

    tools = helpers.msm_tools()
    shop = _make_project(allowed_temp_dir, "shop")

    with pytest.raises(ToolError, match="not a color"):
        _call(tools, "msm.add_project", shop, color="teal")
    with pytest.raises(ToolError, match="not in the project list"):
        _call(tools, "msm.update_project", shop, folder="/Shop")

    assert _listed(tools) == []


# --- MCP access to a project ----------------------------------------------------


def _parameters(tools, name):
    import inspect

    return list(inspect.signature(tools[name]).parameters)


# The msm tools a server without --gui serves: what an agent needs to develop,
# release and deploy a schema project with SQL.
AGENT_TOOLS = {
    "msm.create_project", "msm.get_project", "msm.set_section_sql_content",
    "msm.set_schema_statements", "msm.edit_schema", "msm.run_release_action",
    "msm.deploy_schema", "msm.compare_schema", "msm.import_schema",
    "msm.get_schema_diagrams", "msm.edit_schema_diagram",
}


def test_an_agent_is_served_the_agent_tools_and_the_extension_every_tool(gui_mode):
    """Every tool counts against an MCP client's limit (Copilot: 128), so a
    server without --gui leaves out what serves the extension's views."""
    from mcp_plugin.lib import general, msm_functions

    def registered():
        recorder = helpers.ToolRecorder()
        msm_functions.register_msm_tools(recorder, function_groups=["msm", "db"])
        return set(recorder.tools)

    every_tool = registered()
    assert AGENT_TOOLS < every_tool
    assert {"msm.get_schema_diagram_image", "msm.add_project"} <= every_tool
    general.set_gui_mode(False)
    assert registered() == AGENT_TOOLS


def test_only_a_gui_server_offers_mcp_access(project_lists, gui_mode):
    from mcp_plugin.lib import general

    gui_tools = helpers.msm_tools()
    assert "mcp_access" in _parameters(gui_tools, "msm.create_project")
    assert "mcp_access" in _parameters(gui_tools, "msm.import_schema")
    assert "mcp_access:" in gui_tools["msm.import_schema"].__doc__
    assert "mcp_access" in _parameters(gui_tools, "msm.add_project")
    assert "mcp_access" in _parameters(gui_tools, "msm.update_project")
    assert "mcp_access:" in gui_tools["msm.add_project"].__doc__

    general.set_gui_mode(False)
    tools = helpers.msm_tools()
    assert "mcp_access" not in _parameters(tools, "msm.create_project")
    assert "mcp_access" not in _parameters(tools, "msm.import_schema")
    assert "mcp_access:" not in tools["msm.import_schema"].__doc__
    assert "mcp_access" not in _parameters(tools, "msm.add_project")
    assert "mcp_access" not in _parameters(tools, "msm.update_project")
    assert "mcp_access" not in tools["msm.add_project"].__doc__
    assert "{gui_argument_doc}" not in tools["msm.update_project"].__doc__


def test_a_gui_server_adds_projects_without_mcp_access(project_lists, gui_mode, tmp_path):
    tools = helpers.msm_tools()
    shop = _make_project(str(tmp_path), "shop")
    notes = _make_project(str(tmp_path), "notes")

    assert _call(tools, "msm.add_project", shop)["mcp_access"] is False
    assert _call(tools, "msm.add_project", notes, mcp_access=True)["mcp_access"] is True
    assert _call(tools, "msm.update_project", notes, mcp_access=False)[
        "mcp_access"
    ] is False

    created = _call(
        tools,
        "msm.create_project",
        SCHEMA_NAME,
        str(tmp_path),
        copyright_holder=COPYRIGHT_HOLDER,
    )
    listed = {project["project_path"]: project for project in _listed(tools)}
    assert listed[created]["mcp_access"] is False
    assert len(listed) == 3, "a --gui server lists every project"


def test_an_agent_adds_projects_with_mcp_access(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()
    shop = _make_project(allowed_temp_dir, "shop")

    assert _call(tools, "msm.add_project", shop)["mcp_access"] is True
    created = _call(
        tools,
        "msm.create_project",
        SCHEMA_NAME,
        allowed_temp_dir,
        copyright_holder=COPYRIGHT_HOLDER,
    )
    assert all(project["mcp_access"] for project in _listed(tools))
    assert created in [project["project_path"] for project in _listed(tools)]


def test_an_agent_cannot_reach_a_project_kept_from_it(project_lists, allowed_temp_dir):
    """Listed without MCP access, a project is out of an agent's reach, even
    inside an allowed path: not listed, not read, not changed, not removed."""
    from mcp.server.mcpserver.exceptions import ToolError

    tools = helpers.msm_tools()
    shop = _make_project(allowed_temp_dir, "shop")
    notes = _make_project(allowed_temp_dir, "notes")
    project_lists.add_project(shop, mcp_access=False)
    project_lists.add_project(notes)

    assert [project["project_path"] for project in _listed(tools)] == [notes]

    refused = [
        ("msm.get_project", (), {"schema_project_path": shop}),
        ("msm.get_project", ("section",),
         {"file_path": os.path.join(shop, "x.sql"), "section_id": "100"}),
        ("msm.run_release_action", ("set_version", "0.0.1"), {"schema_project_path": shop}),
        ("msm.run_release_action", ("generate_script", "0.0.1"), {"schema_project_path": shop}),
        ("msm.run_release_action", ("prepare", "0.0.1"),
         {"schema_project_path": shop, "next_version": "0.0.2"}),
        ("msm.add_project", (shop,), {"caption": "mine now"}),
        ("msm.update_project", (shop,), {"folder": "/Taken"}),
        ("msm.remove_project", (shop,), {}),
    ]
    for name, args, kwargs in refused:
        with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
            _call(tools, name, *args, **kwargs)

    [kept] = [p for p in project_lists.list_projects() if p["project_path"] == shop]
    assert kept["caption"] == "" and kept["folder"] == "/" and kept["mcp_access"] is False


def test_an_agent_cannot_replace_a_project_kept_from_it(project_lists, allowed_temp_dir):
    from mcp.server.mcpserver.exceptions import ToolError

    tools = helpers.msm_tools()
    shop = _make_project(allowed_temp_dir, SCHEMA_NAME)
    project_lists.add_project(shop, mcp_access=False)

    with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
        _call(
            tools,
            "msm.create_project",
            SCHEMA_NAME,
            allowed_temp_dir,
            copyright_holder=COPYRIGHT_HOLDER,
            overwrite_existing=True,
        )
    assert os.path.isfile(os.path.join(shop, "msm.project.json"))


def test_the_working_directory_counts_for_a_project_left_out(
    project_lists, allowed_temp_dir, monkeypatch
):
    from mcp.server.mcpserver.exceptions import ToolError

    tools = helpers.msm_tools()
    shop = _make_project(allowed_temp_dir, "shop")
    project_lists.add_project(shop, mcp_access=False)
    monkeypatch.chdir(shop)

    with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
        _call(tools, "msm.get_project")
    # "" reaches the working directory on disk just as None does.
    with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
        _call(tools, "msm.get_project", schema_project_path="")


# Every agent tool that takes a project, called without one
_WITHOUT_A_PROJECT = [
    ("msm.get_project", {}),
    ("msm.run_release_action", {"action": "set_version", "version": "9.9.9"}),
    ("msm.run_release_action", {"action": "prepare", "version": "9.9.9", "next_version": "9.9.10"}),
    ("msm.run_release_action", {"action": "generate_script", "version": "9.9.9"}),
    ("msm.set_schema_statements", {"statements": ["CREATE TABLE `t` (`id` INT)"]}),
    ("msm.edit_schema", {"edits": [{"op": "drop_table", "table": "t"}], "base_hash": "sha256:0"}),
    ("msm.get_schema_diagrams", {}),
    ("msm.edit_schema_diagram", {"action": "create", "diagram": "Main"}),
    ("msm.deploy_schema", {"connection_id": "c"}),
    ("msm.compare_schema", {"expected": "previous", "actual": "development"}),
    ("msm.import_schema", {"source": "reference", "connection_id": "c", "schema": "sakila"}),
]


@pytest.fixture
def msm_working_dir(monkeypatch):
    """Sets msm's own working directory, the one msm.cd stores."""
    from msm_plugin.lib import core

    return lambda path: monkeypatch.setattr(core, "get_working_dir", lambda: path)


def _files(folder):
    """The files below a folder with their contents."""
    found = {}
    for root, _, names in os.walk(folder):
        for name in names:
            with open(os.path.join(root, name), "rb") as f:
                found[os.path.join(root, name)] = f.read()
    return found


@pytest.mark.parametrize("name, arguments", _WITHOUT_A_PROJECT)
def test_a_project_left_out_is_never_msms_own_working_directory(
    project_lists, allowed_temp_dir, monkeypatch, msm_working_dir, name, arguments
):
    """What is checked is what is worked on: the server's working directory,
    not the project msm.cd left behind, here one kept from LLMs."""
    tools = _served_with_db()
    shop = _call(tools, "msm.create_project", "shop", allowed_temp_dir)
    project_lists.update_project(shop, mcp_access=False)
    before = _files(shop)
    msm_working_dir(shop)
    elsewhere = os.path.join(allowed_temp_dir, "elsewhere")
    os.makedirs(elsewhere)
    monkeypatch.chdir(elsewhere)

    with pytest.raises(Exception) as refused:
        _call(tools, name, **arguments)
    assert "shop" not in str(refused.value)
    assert _files(shop) == before


@pytest.mark.parametrize("name, arguments", _WITHOUT_A_PROJECT)
def test_a_project_left_out_is_checked_like_one_given(
    project_lists, clean_config, tmp_path, monkeypatch, name, arguments
):
    from mcp.server.mcpserver.exceptions import ToolError

    tools = _served_with_db()
    shop = _make_project(str(tmp_path), "shop")
    before = _files(shop)
    monkeypatch.chdir(shop)

    # Not within the allowed paths
    with pytest.raises(ToolError, match="not allowed"):
        _call(tools, name, **arguments)
    # Within them, but kept from LLMs
    config.add_allowed_path(str(tmp_path))
    project_lists.add_project(shop, mcp_access=False)
    with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
        _call(tools, name, **arguments)
    assert _files(shop) == before


def test_an_agent_cannot_recreate_a_missing_project_kept_from_it(
    project_lists, allowed_temp_dir
):
    """A listed project whose folder went missing keeps its setting: creating
    a project in its place would otherwise add it to the list with access."""
    import shutil

    from mcp.server.mcpserver.exceptions import ToolError

    tools = helpers.msm_tools()
    shop = _make_project(allowed_temp_dir, SCHEMA_NAME)
    project_lists.add_project(shop, mcp_access=False)
    shutil.rmtree(shop)

    with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
        _call(
            tools,
            "msm.create_project",
            SCHEMA_NAME,
            allowed_temp_dir,
            copyright_holder=COPYRIGHT_HOLDER,
        )
    assert not os.path.exists(shop)
    (listed,) = project_lists.list_projects()
    assert listed["mcp_access"] is False


def test_other_tool_groups_cannot_reach_a_project_kept_from_it(
    project_lists, allowed_temp_dir
):
    """The check sits in require_allowed_path, which every path argument of
    every group goes through."""
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp_plugin.lib import general

    shop = _make_project(allowed_temp_dir, "shop")
    project_lists.add_project(shop, mcp_access=False)

    with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
        asyncio.run(general.require_allowed_path(None, os.path.join(shop, "dump")))
    asyncio.run(general.require_allowed_path(None, os.path.join(allowed_temp_dir, "dump")))


def test_the_other_case_of_a_project_kept_from_it_is_refused_too(
    project_lists, allowed_temp_dir
):
    """Where the file system ignores case, SHOP.msm.project is the listed
    shop.msm.project, and the allowed path keeps its spelling."""
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp_plugin.lib import general

    shop = _make_project(allowed_temp_dir, "shop")
    project_lists.add_project(shop, mcp_access=False)
    recased = os.path.join(allowed_temp_dir, "SHOP.msm.project", "dump")
    if not os.path.isdir(os.path.dirname(recased)):
        pytest.skip("the file system tells the two spellings apart")

    with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
        asyncio.run(general.require_allowed_path(None, recased))


def test_a_sql_script_in_a_project_kept_from_it_is_not_read(project_lists, allowed_temp_dir):
    """db.execute_sql_script checks its paths itself, the same way."""
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp_plugin.lib import db_functions

    shop = _make_project(allowed_temp_dir, "shop")
    script = os.path.join(shop, "script.sql")
    with open(script, "w", encoding="utf-8") as script_file:
        script_file.write("SELECT 1;")
    project_lists.add_project(shop, mcp_access=False)

    for text, file_path, source_dir in ((None, script, None), ("SELECT 1;", None, shop)):
        with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
            db_functions.read_sql_input(
                None, text, file_path, source_dir, "sql_script", "inline"
            )
    with pytest.raises(ValueError, match="keeps to the MariaDB VS Code extension"):
        db_functions.allowed_include(script, None)


def test_a_gui_server_reaches_every_project(project_lists, gui_mode, tmp_path):
    tools = helpers.msm_tools()
    shop = _make_project(str(tmp_path), "shop")
    project_lists.add_project(shop, mcp_access=False)

    assert _call(tools, "msm.update_project", shop, caption="Mine")["caption"] == "Mine"
    assert _call(tools, "msm.remove_project", shop) == shop


# --- the merged tools: what each choice takes --------------------------------------

_ON_SERVER = {"connection_id": "c", "schema": "sakila"}


@pytest.mark.parametrize("name, arguments, message", [
    ("msm.get_project", {"detail": "versions"}, "`detail` is one of `project`, `projects`, `section`"),
    ("msm.get_project", {"detail": "projects", "schema_project_path": "/x"},
     "`projects` does not take `schema_project_path`"),
    ("msm.get_project", {"detail": "section", "file_path": "/x"}, "`section` needs `section_id`"),
    ("msm.get_project", {"file_path": "/x"}, "`project` does not take `file_path`"),
    ("msm.run_release_action", {"action": "release", "version": "1.0.0"},
     "`action` is one of `set_version`, `prepare`, `generate_script`"),
    ("msm.run_release_action", {"action": "prepare", "version": "1.0.0"},
     "`prepare` needs `next_version`"),
    ("msm.run_release_action", {"action": "set_version", "version": "1.0.0", "next_version": "1.1.0"},
     "`set_version` does not take `next_version`"),
    ("msm.run_release_action", {"action": "generate_script", "version": "1.0.0",
                                "allow_to_stay_on_same_version": True},
     "`generate_script` does not take `allow_to_stay_on_same_version`"),
    ("msm.import_schema", {"source": "dump"}, "`source` is one of `live`, `reference`, `workbench`"),
    ("msm.import_schema", {"source": "dump", "dry_run": True},
     "`source` is one of `live`, `reference`, `workbench`"),
    ("msm.import_schema", {"source": "live", **_ON_SERVER}, "`live` needs `target_path`"),
    ("msm.import_schema", {"source": "live"}, "`live` needs `connection_id`, `schema`, `target_path`"),
    ("msm.import_schema", {"source": "live", **_ON_SERVER, "target_path": "/x", "model_path": "/y"},
     "`live` does not take `model_path`"),
    ("msm.import_schema", {"source": "live", "dry_run": True, **_ON_SERVER, "target_path": "/x"},
     "dry_run of the source `live` does not take `target_path`"),
    ("msm.import_schema", {"source": "reference", **_ON_SERVER, "target_path": "/x"},
     "`reference` does not take `target_path`"),
    ("msm.import_schema", {"source": "reference", **_ON_SERVER, "mcp_access": True},
     "`reference` does not take `mcp_access`"),
    ("msm.import_schema", {"source": "workbench", "target_path": "/x"}, "`workbench` needs `model_path`"),
    ("msm.import_schema", {"source": "workbench", "model_path": "/y", "target_path": "/x",
                           "folder": "/Shop"}, "`workbench` does not take `folder`"),
    ("msm.import_schema", {"source": "workbench", "dry_run": True}, "`workbench` has no dry_run"),
    # helpers.msm_tools serves msm without the db group
    ("msm.import_schema", {"source": "live", "dry_run": True, **_ON_SERVER},
     "does not serve the db function group"),
    ("msm.import_schema", {"source": "reference", **_ON_SERVER}, "does not serve the db function group"),
])
def test_a_choice_refuses_what_it_does_not_take(project_lists, name, arguments, message):
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError, match=message):
        _call(helpers.msm_tools(), name, **arguments)


def _served_with_db():
    """The msm tools as a server that serves the db group too registers them."""
    from mcp_plugin.lib import msm_functions

    recorder = helpers.ToolRecorder()
    msm_functions.register_msm_tools(recorder, function_groups=["msm", "db"])
    return recorder.tools


@pytest.mark.parametrize("source", ["live", "workbench"])
def test_an_import_needs_allowed_paths(project_lists, clean_config, tmp_path, source):
    from mcp.server.mcpserver.exceptions import ToolError

    arguments = _ON_SERVER if source == "live" else {"model_path": str(tmp_path / "shop.mwb")}
    with pytest.raises(ToolError, match="not allowed"):
        _call(_served_with_db(), "msm.import_schema", source, target_path=str(tmp_path), **arguments)
    assert os.listdir(tmp_path) == ["msm_plugin_data"], "only the list's folder"


def test_an_import_does_not_reach_a_project_kept_from_it(project_lists, allowed_temp_dir):
    from mcp.server.mcpserver.exceptions import ToolError

    shop = _make_project(allowed_temp_dir, "sakila")
    project_lists.add_project(shop, mcp_access=False)
    for arguments in (
        {"source": "live", "target_path": allowed_temp_dir, "overwrite_existing": True},
        {"source": "reference", "schema_project_path": shop},
    ):
        with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
            _call(_served_with_db(), "msm.import_schema", **_ON_SERVER, **arguments)
    assert os.path.isfile(os.path.join(shop, "msm.project.json"))


def test_a_release_action_names_the_files_it_wrote(project_lists, allowed_temp_dir, monkeypatch):
    tools = helpers.msm_tools()
    path = _call(tools, "msm.create_project", "shop", allowed_temp_dir)
    script = _project(tools, path)["schemaDevelopmentFilePath"]

    assert _call(tools, "msm.run_release_action", "set_version", "0.2.0",
                 schema_project_path=path) == {"version": "0.2.0", "files": [script]}
    assert _project(tools, path)["currentDevelopmentVersion"] == "0.2.0"
    # The server's working directory, for a project left out
    monkeypatch.chdir(path)
    answer = _call(tools, "msm.run_release_action", "set_version", "0.3.0")
    assert os.path.samefile(answer["files"][0], script)
    assert _project(tools, path)["currentDevelopmentVersion"] == "0.3.0"


# --- renaming the schema ---------------------------------------------------------


def _rename_lsp():
    """A binary that renames schemas: MSM_TEST_LSP, else the one msm finds."""
    binary = msm_lsp.find_lsp(os.environ.get("MSM_TEST_LSP"))
    if binary is not None and "rename_schema" in msm_lsp.edit_ops(binary):
        return binary
    return None


def test_a_project_kept_from_llms_is_not_renamed(project_lists, allowed_temp_dir):
    from mcp.server.mcpserver.exceptions import ToolError

    tools = helpers.msm_tools()
    shop = _make_project(allowed_temp_dir, "shop")
    project_lists.add_project(shop, mcp_access=False)

    answer = _call(tools, "msm.rename_schema", "store", True, shop)
    assert (answer["allowed"], answer["reason"]) == (False, "restricted")
    assert "keeps to the MariaDB VS Code extension" in answer["message"]
    with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
        _call(tools, "msm.rename_schema", "store", False, shop)
    assert os.path.isdir(shop)


def test_a_released_project_is_not_renamed_through_the_tool(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    with open(os.path.join(path, "releases", "versions", "shop_1.0.0.sql"), "w", encoding="utf-8") as f:
        f.write("-- released\n")

    [listed] = _listed(tools)
    assert listed["last_released_version"] == "1.0.0"
    answer = _call(tools, "msm.rename_schema", None, True, path)
    assert (answer["allowed"], answer["reason"]) == (False, "released")
    with pytest.raises(Exception, match="released already"):
        _call(tools, "msm.rename_schema", "store", False, path)


@pytest.mark.skipif(_rename_lsp() is None, reason="no mariadb-lsp binary that renames schemas")
def test_a_schema_is_renamed_through_the_tool(project_lists, allowed_temp_dir, monkeypatch):
    monkeypatch.setattr(config, "get_lsp_path", _rename_lsp)
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)

    assert _call(tools, "msm.rename_schema", None, True, path)["allowed"] is True
    dry = _call(tools, "msm.rename_schema", "store", True, path)
    new_path = os.path.join(allowed_temp_dir, "store.msm.project")
    assert (dry["allowed"], dry["project_path"], dry["previous_project_path"]) == (
        True, new_path, path
    )
    assert os.path.isdir(path)

    done = _call(tools, "msm.rename_schema", "store", False, path)
    assert done["project_path"] == new_path
    assert done["migration"] == []
    assert not os.path.exists(path)
    [listed] = _listed(tools)
    assert (listed["project_path"], listed["schema_name"]) == (new_path, "store")


# --- schema diagrams ------------------------------------------------------------

_DIAGRAM_TABLES = """CREATE TABLE `customer` (`id` INT NOT NULL PRIMARY KEY);
CREATE TABLE `orders` (
    `id` INT NOT NULL PRIMARY KEY,
    `customer_id` INT NOT NULL,
    CONSTRAINT `fk_orders_customer` FOREIGN KEY (`customer_id`) REFERENCES `customer` (`id`)
);"""


def _diagram_project(tools, root):
    """A project with two tables, created through the tools."""
    from msm_plugin.lib import management

    path = _call(tools, "msm.create_project", "shop", root)
    management.set_section_sql_content(
        "140", _DIAGRAM_TABLES, management.get_schema_development_file_path(path)
    )
    return path


def test_project_information_reports_msms_lsp_edit_ops(project_lists, allowed_temp_dir,
                                                      monkeypatch):
    """lspEditOps: what msm's own binary answers to `edit --ops`, the one
    msm.edit_schema runs, which may not be the client's."""
    tools = helpers.msm_tools()
    path = _call(tools, "msm.create_project", "shop", allowed_temp_dir)
    # Passed on whole: the extension reads fold_migration and the rest from it
    answer = {"format": 1, "ops": ["modify_column"], "merge_alters": True, "column_moves": True,
              "fold_migration": True}
    asked = []
    monkeypatch.setattr(config, "get_lsp_path", lambda: "/opt/lsp/mariadb-lsp")
    monkeypatch.setattr(msm_lsp, "find_lsp", lambda lsp_path: asked.append(lsp_path) or lsp_path)
    monkeypatch.setattr(msm_lsp, "edit_ops_answer", lambda binary: answer)
    reported = _project(tools, path)["lspEditOps"]
    assert reported == answer and reported["fold_migration"] is True
    assert asked == ["/opt/lsp/mariadb-lsp"]
    # No binary, or one without `edit --ops`
    monkeypatch.setattr(msm_lsp, "edit_ops_answer", lambda binary: None)
    assert _project(tools, path)["lspEditOps"] is None
    monkeypatch.setattr(msm_lsp, "find_lsp", lambda lsp_path: None)
    assert _project(tools, path)["lspEditOps"] is None


def _diagram(name="Main"):
    return {
        "format": "msm-diagram/1",
        "name": name,
        "width": 1000.0,
        "height": 800.0,
        "layers": [],
        "figures": [
            {"id": "f1", "type": "TableFigure", "name": "customer", "table": "customer",
             "left": 10.0, "top": 10.0, "width": 150.0, "height": 80.0, "color": "#98BFDA"},
        ],
        "connections": [],
    }


def test_the_online_alter_defaults_need_no_project():
    defaults = helpers.msm_tools()["msm.get_online_alter_defaults"]()
    assert defaults == {"maxRebuildBytes": 10 * 1024 ** 3, "galeraMaxBytes": 256 * 1024 ** 2,
                        "nboLock": None, "maxLockedBytes": None, "lockWait": 5, "maxRetries": 10}


def test_an_object_script_needs_no_project_or_connection():
    """What the extension's "+" items on a live schema ask for."""
    from mcp.server.mcpserver.exceptions import ToolError

    tools = helpers.msm_tools()
    result = tools["msm.get_object_script"]("trigger", "shop", "tr`1", table_name="orders")
    assert result["sql"].startswith("DELIMITER //\nCREATE OR REPLACE TRIGGER `shop`.`tr``1`\n")
    assert result["cursor"] == {"line": 5, "column": 4}
    assert result["selection_end"]["line"] == 5
    with pytest.raises(ToolError, match="not supported yet"):
        tools["msm.get_object_script"]("procedure", "shop", "p", language="JavaScript")
    templates = tools["msm.get_object_script_templates"]()
    assert set(templates["templates"]) == set(templates["placeholders"]) == {
        "view", "procedure", "function", "trigger", "event", "sequence"
    }


def test_project_settings_are_changed_through_the_tool(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    year = _project(tools, path)["copyrights"][0]["yearOfCreation"]
    custom = "/*\n${copyright_notices}\n * Internal use only.\n */\n"

    written = _call(tools, "msm.set_project_settings", {
        "copyrights": [{"holder": "Example Ltd.", "yearOfCreation": year, "tracksUpdates": True},
                       {"holder": "Partner Inc.", "yearOfCreation": year}],
        "license": "CUSTOM",
        "customLicense": custom,
        "onlineAlter": {"tables": {"customer": {"lockWait": 2}}},
    }, path)
    assert os.path.join(path, "msm.project.json") in written
    info = _project(tools, path)
    assert [c["holder"] for c in info["copyrights"]] == ["Example Ltd.", "Partner Inc."]
    assert (info["license"], info["customLicense"]) == ("CUSTOM", custom)
    assert info["onlineAlter"] == {"tables": {"customer": {"lockWait": 2}}}
    with open(info["schemaDevelopmentFilePath"], encoding="utf-8") as f:
        assert " * Internal use only.\n" in f.read()

    with pytest.raises(Exception, match="the project's identity"):
        _call(tools, "msm.set_project_settings", {"schemaName": "other"}, path)


def test_project_settings_preview_a_removed_reference(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    _call(tools, "msm.set_project_settings", {"schemaDependencies": ["sakila"]}, path)

    preview = _call(tools, "msm.set_project_settings", {"schemaDependencies": None}, path,
                    preview=True)
    assert [entry["schema"] for entry in preview["removed_schemas"]] == ["sakila"]
    # Nothing written
    info = _project(tools, path)
    assert info["schemaDependencies"] == ["sakila"]

    written = _call(tools, "msm.set_project_settings", {"schemaDependencies": None}, path)
    assert os.path.join(path, "msm.project.json") in written


def _diagram_names(rows: list) -> list:
    """The diagrams' names of rows; a diagram write makes the schema
    snapshot where it can (with a mariadb-lsp binary), so it may be among them."""
    return [row["name"] for row in rows if row["format"] == "msm-diagram/1"]


def test_diagrams_are_kept_through_the_tools(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)

    assert _call(tools, "msm.get_schema_diagrams", path) == {
        "schema_definition": None,
        "diagrams": [],
    }
    _set_diagram(tools, path, _diagram())
    listed = _call(tools, "msm.get_schema_diagrams", path)
    assert listed["diagrams"][0].pop("hash").startswith("sha256:")
    assert listed["diagrams"] == [{"name": "Main", "figures": 1, "connections": 0}]
    rows = _call(tools, "msm.get_schema_diagrams", path, "Main")
    assert _diagram_names(rows) == ["Main"]

    with pytest.raises(Exception, match="format"):
        _set_diagram(tools, path, {**_diagram(), "format": "mwb-diagram/1"})

    _call(tools, "msm.edit_schema_diagram", "rename", "Main", path, new_name="Orders")
    assert _diagram_names(_call(tools, "msm.get_schema_diagrams", path, all_rows=True)) == [
        "Orders"
    ]
    with pytest.raises(Exception, match="no diagram `Main`"):
        _call(tools, "msm.edit_schema_diagram", "rename", "Main", path, new_name="Other")

    _call(tools, "msm.edit_schema_diagram", "remove", "Orders", path)

    with pytest.raises(Exception, match="new_name does not go with action layout"):
        _call(tools, "msm.edit_schema_diagram", "layout", "Main", path, new_name="X")
    with pytest.raises(Exception, match="needs the diagram.s name"):
        _call(tools, "msm.edit_schema_diagram", "remove", schema_project_path=path)
    with pytest.raises(Exception, match="diagram or all_rows"):
        _call(tools, "msm.get_schema_diagrams", path, "Main", True)
    assert _diagram_names(_call(tools, "msm.get_schema_diagrams", path, all_rows=True)) == []


def test_a_diagram_is_edited_against_the_hash_it_was_read_with(project_lists, allowed_temp_dir):
    """Two servers may write one project: a change made against an older
    version of a diagram is refused, so neither overwrites the other."""
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    first = _set_diagram(tools, path, _diagram())["hash"]
    assert _call(tools, "msm.get_schema_diagrams", path)["diagrams"][0]["hash"] == first

    moved = _call(
        tools, "msm.edit_schema_diagram", "edit", "Main", path,
        edits=[{"op": "move_figures", "figures": ["customer"], "dx": 40, "dy": 0},
               {"op": "add_layer", "name": "Core", "figures": ["customer"]}],
        base_hash=first,
    )
    assert moved["hash"] != first and moved["files"]
    assert [(c["type"], c["action"]) for c in moved["changed"]] == [
        ("figure", "changed"), ("layer", "added")
    ]
    row = _call(tools, "msm.get_schema_diagrams", path, "Main")[-1]
    assert row["hash"] == moved["hash"]
    assert row["document"]["figures"][0]["layer"] == row["document"]["layers"][0]["id"]

    with pytest.raises(Exception, match="The diagram `Main` changed since the version"):
        _call(tools, "msm.edit_schema_diagram", "set", schema_project_path=path,
              document=_diagram(), base_hash=first)
    with pytest.raises(Exception, match="base_hash does not go with action rename"):
        _call(tools, "msm.edit_schema_diagram", "rename", "Main", path, new_name="X",
              base_hash=first)


@pytest.mark.skipif(msm_lsp.find_lsp() is None, reason="no mariadb-lsp binary")
def test_a_linked_project_kept_from_llms_is_not_read(project_lists, allowed_temp_dir):
    """A project another one links (schemaDependencies) is read through the
    include check, so one the user keeps to the extension stays unread."""
    from msm_plugin.lib import management

    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    films = os.path.join(allowed_temp_dir, "films")
    os.makedirs(films)
    linked = _call(tools, "msm.create_project", "sakila", films)
    linked_script = management.get_schema_development_file_path(linked)
    management.set_section_sql_content(
        "140", "\nCREATE TABLE `film` (`film_id` INT PRIMARY KEY);\n", linked_script
    )
    link = [{"schema": "sakila", "project": os.path.relpath(linked, path)}]
    _call(tools, "msm.set_project_settings", {"schemaDependencies": link}, path)

    _call(tools, "msm.update_schema_definition", path)
    schema = _call(tools, "msm.get_schema_diagrams", path, all_rows=True)[0]["document"]
    assert [table["name"] for table in schema["referenced_schemas"][0]["tables"]] == ["film"]

    # Only the references read again, after the linked project changed
    management.set_section_sql_content(
        "140", "\nCREATE TABLE `film` (`film_id` INT PRIMARY KEY);\n"
        "CREATE TABLE `actor` (`actor_id` INT PRIMARY KEY);\n", linked_script
    )
    result = _call(tools, "msm.update_schema_definition", path, references_only=True)
    assert set(result) == {"files", "warnings"} and result["files"]
    schema = _call(tools, "msm.get_schema_diagrams", path, all_rows=True)[0]["document"]
    assert [table["name"] for table in schema["referenced_schemas"][0]["tables"]] == [
        "film", "actor"
    ]
    assert _call(tools, "msm.update_schema_definition", path, references_only=True)[
        "files"] == []

    project_lists.add_project(linked, mcp_access=False)
    with open(linked_script, "a", encoding="utf-8") as script:
        script.write("\n-- changed\n")
    _call(tools, "msm.update_schema_definition", path)
    schema = _call(tools, "msm.get_schema_diagrams", path, all_rows=True)[0]["document"]
    entry = schema["referenced_schemas"][0]
    assert "keeps to the MariaDB VS Code extension" in entry["error"]
    # What was read before stays, as for any reference that cannot be read
    assert [table["name"] for table in entry["tables"]] == ["film", "actor"]


@pytest.mark.skipif(msm_lsp.find_lsp() is None, reason="no mariadb-lsp binary")
def test_the_schema_snapshot_is_made_through_the_tools(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    _set_diagram(tools, path, _diagram())

    result = _call(tools, "msm.update_schema_definition", path)
    assert result["tables"] == 2
    rows = _call(tools, "msm.get_schema_diagrams", path, all_rows=True)
    schema = rows[0]
    assert schema["format"] == "msm-schema/1"
    assert {table["name"] for table in schema["document"]["tables"]} == {"customer", "orders"}
    # The snapshot is the project's file; the VIEW's catalog row is never an
    # answer's (the extension takes its source_hash as an edit base)
    assert os.path.isfile(os.path.join(path, "development", "schema_definition.json"))
    one = _call(tools, "msm.get_schema_diagrams", path, diagram="Main")
    for answer in (rows, one):
        assert [row["format"] for row in answer] == ["msm-schema/1", "msm-diagram/1"]
    assert _call(tools, "msm.get_schema_diagrams", path)["schema_definition"] == {
        "tables": 2,
        "current": True,
        "source_hash": schema["document"]["source_hash"],
    }


@pytest.mark.skipif(msm_lsp.find_lsp() is None, reason="no mariadb-lsp binary")
def test_diagrams_are_laid_out_through_the_tools(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)

    result = _call(tools, "msm.edit_schema_diagram", "create", "Main", path, tables=["customer"])
    assert (result["figures"], result["connections"]) == (1, 0)
    result = _call(tools, "msm.edit_schema_diagram", "layout", "Main", path, tables=["orders"])
    assert (result["added"], result["placed"], result["connections_added"]) == (
        ["orders"], ["orders"], 1,
    )
    document = _call(tools, "msm.get_schema_diagrams", path, "Main")[1]["document"]
    figures = {figure["table"]: figure for figure in document["figures"]}
    assert figures["customer"]["top"] < figures["orders"]["top"]

    result = _call(tools, "msm.edit_schema_diagram", "layout", "Main", path, keep_placed=False)
    assert sorted(result["placed"]) == ["customer", "orders"]


@pytest.mark.skipif(msm_lsp.find_lsp() is None, reason="no mariadb-lsp binary")
def test_sections_are_split_through_the_tools(project_lists, allowed_temp_dir):
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)

    result = _call(tools, "msm.split_sections", ["140"], path)
    assert result["split"] == {"140": ["140-10_tables.sql"]}
    assert result["skipped"] == {}
    assert os.path.isfile(os.path.join(path, "development", "sections", "140-10_tables.sql"))
    result = _call(tools, "msm.split_sections", None, path)
    assert result["split"] == {}
    assert set(result["skipped"]) == {"140", "150", "170"}


def test_pictures_stay_out_of_the_tool_results(project_lists, allowed_temp_dir):
    from msm_plugin.lib import modeling

    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    picture = "data:image/png;base64,iVBORw0KGgo="
    document = _diagram("Pics")
    document["figures"].append({
        "id": "logo", "type": "ImageFigure", "name": "Logo", "left": 1.0, "top": 1.0,
        "width": 10.0, "height": 10.0, "image": picture,
    })
    _set_diagram(tools, path, document)
    rows = _call(tools, "msm.get_schema_diagrams", path, "Pics")
    logo = next(f for f in rows[-1]["document"]["figures"] if f["id"] == "logo")
    assert "image" not in logo
    assert logo["image_size"] == len(picture)
    # Sent back as received, the figure keeps its picture.
    _set_diagram(tools, path, rows[-1]["document"])
    stored = modeling.get_diagram_rows(path, "Pics")[-1]["document"]
    assert next(f for f in stored["figures"] if f["id"] == "logo")["image"] == picture
    # And the picture itself comes by its figure.
    assert _call(tools, "msm.get_schema_diagram_image", "Pics", "logo", path) == picture


@pytest.mark.skipif(msm_lsp.find_lsp() is None, reason="no mariadb-lsp binary")
def test_schema_edits_go_through_the_tool(project_lists, allowed_temp_dir, monkeypatch):
    """The binary's edit command is stood in for: a rename of `customer`."""
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    picture = "data:image/png;base64,iVBORw0KGgo="
    document = _diagram()
    document["figures"].append({"id": "logo", "type": "ImageFigure", "name": "Logo", "image": picture})
    _set_diagram(tools, path, document)
    _call(tools, "msm.update_schema_definition", path)
    base = _call(tools, "msm.get_schema_diagrams", path, all_rows=True)[0]["document"]["source_hash"]

    def edit(binary, sql, source_dir, request):
        lines = sql.split("\n")
        edits = [
            {"range": {"start": {"line": number, "character": line.index("`customer`")},
                       "end": {"line": number, "character": line.index("`customer`") + 10}},
             "new_text": "`client`"}
            for number, line in enumerate(lines) if "`customer`" in line
        ]
        return {"files": [{"file": "-", "edits": edits}],
                "migration": [{"edit": 0, "sql": "RENAME TABLE `customer` TO `client`"}],
                "notes": []}

    monkeypatch.setattr(msm_lsp, "supports_edit", lambda binary: True)
    monkeypatch.setattr(msm_lsp, "edit", edit)
    rename = {"op": "rename_table", "table": "customer", "new_name": "client"}
    result = _call(tools, "msm.edit_schema", [rename], base, path)
    assert {table["name"] for table in result["rows"][0]["document"]["tables"]} == {"client", "orders"}
    figures = result["rows"][1]["document"]["figures"]
    assert figures[0]["table"] == "client"
    # Pictures stay out, as from msm.get_schema_diagrams.
    assert "image" not in figures[1] and figures[1]["image_size"] == len(picture)
    assert result["migration_file"] is None
    with pytest.raises(Exception, match="changed since"):
        _call(tools, "msm.edit_schema", [rename], base, path)


def _test_lsp(capable):
    """The mariadb-lsp a test runs with (MSM_TEST_LSP, else the one msm finds), where
    capable says it does what the test needs; else None."""
    binary = msm_lsp.find_lsp(os.environ.get("MSM_TEST_LSP"))
    return binary if binary is not None and capable(binary) else None


def _rest_statements_lsp():
    """A mariadb-lsp that lists every statement of each REST item (MSM_TEST_LSP, else the
    one msm finds), or None."""
    from msm_plugin.lib import rest_editing

    return _test_lsp(lambda binary: rest_editing.lists_statements(binary)
                     and msm_lsp.describes_statements(binary))


@pytest.mark.skipif(_rest_statements_lsp() is None,
                    reason="no mariadb-lsp binary that lists REST statements and describes them")
def test_rest_items_are_set_and_dropped_through_the_tools(
    project_lists, allowed_temp_dir, monkeypatch
):
    from mcp_plugin.lib import config
    from msm_plugin.lib import management

    monkeypatch.setattr(config, "get_lsp_path", _rest_statements_lsp)
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    _call(tools, "msm.update_schema_definition", path)
    base = _call(tools, "msm.get_schema_diagrams", path, all_rows=True)[0]["document"]["source_hash"]

    result = _call(tools, "msm.set_schema_statements", [
        "CREATE REST SERVICE /svc",
        "CREATE REST SCHEMA /shop ON SERVICE /svc FROM `shop`",
        "CREATE REST VIEW /customer ON SERVICE /svc SCHEMA /shop AS `shop`.`customer`",
    ], base, schema_project_path=path)
    assert [(entry["action"], entry["kind"]) for entry in result["statements"]] == [
        ("added", "service"), ("added", "schema"), ("added", "view")
    ]
    script = management.get_schema_development_file_path(path)
    with open(script, encoding="utf-8") as f:
        assert "CREATE OR REPLACE REST VIEW /customer ON SERVICE /svc SCHEMA /shop" in f.read()

    # The service's client SDK, made from the project without a server
    from msm_plugin.lib import rest_sdk_data

    if rest_sdk_data.SDK_OUTLINE_FEATURES <= msm_lsp.outline_features(_rest_statements_lsp()):
        directory = os.path.join(allowed_temp_dir, "svc.mrs.sdk")
        dumped = _call(tools, "msm.dump_rest_sdk", "/svc", directory,
                       {"service_url": "https://localhost:8443/svc"}, schema_project_path=path)
        assert dumped["service"] == "/svc" and dumped["sdk_language"] == "TypeScript"
        assert sorted(os.path.basename(f) for f in dumped["files"]) == [
            "MrsBaseClasses.ts", "mrs.config.json", "svc.ts"
        ]
        with open(os.path.join(directory, "svc.ts"), encoding="utf-8") as f:
            assert "class SvcShopCustomer" in f.read()

    base = result["rows"][0]["document"]["source_hash"]
    result = _call(tools, "msm.set_schema_statements",
                   ["DROP REST VIEW /customer FROM SERVICE /svc SCHEMA /shop"], base,
                   schema_project_path=path)
    assert result["statements"][0]["action"] == "dropped"
    assert len(result["removed"]) == 1
    with open(script, encoding="utf-8") as f:
        assert "REST VIEW /customer" not in f.read()


def _schema_statements_lsp():
    """A mariadb-lsp with the add_view and drop_view edit ops whose edits take the
    outline's objects back (lsp-server #48), or None."""
    return _test_lsp(lambda binary: {"add_view", "drop_view"} <= msm_lsp.edit_ops(binary)
                     and msm_lsp.edits_take_outline_objects(binary)
                     and msm_lsp.describes_statements(binary))


@pytest.mark.skipif(_schema_statements_lsp() is None,
                    reason="no mariadb-lsp binary with the add_view and drop_view edit ops "
                    "and describe")
def test_schema_objects_are_set_and_dropped_through_the_tools(
    project_lists, allowed_temp_dir, monkeypatch
):
    from mcp_plugin.lib import config

    monkeypatch.setattr(config, "get_lsp_path", _schema_statements_lsp)
    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    _call(tools, "msm.update_schema_definition", path)
    base = _call(tools, "msm.get_schema_diagrams", path, all_rows=True)[0]["document"]["source_hash"]

    result = _call(tools, "msm.set_schema_statements",
                   ["CREATE VIEW `v_customer` AS SELECT `id` FROM `customer`"], base,
                   expect=[{"kind": "view", "name": "v_customer"}], schema_project_path=path)
    (entry,) = result["statements"]
    assert (entry["kind"], entry["name"], entry["replaced"]) == ("view", "v_customer", False)
    assert entry["file"] and entry["line"]

    base = result["rows"][0]["document"]["source_hash"]
    result = _call(tools, "msm.set_schema_statements", ["DROP VIEW v_customer"], base,
                   schema_project_path=path)
    assert result["statements"][0] == {
        "action": "dropped", "kind": "view", "names": ["v_customer"], "skipped": []
    }
    assert "v_customer" not in [v["name"] for v in result["rows"][0]["document"]["views"]]


def test_a_diagram_include_outside_the_allowed_paths_is_refused(
    project_lists, allowed_temp_dir, tmp_path
):
    """The development script's includes are read without asking, so they are checked."""
    from msm_plugin.lib import management

    tools = helpers.msm_tools()
    path = _diagram_project(tools, allowed_temp_dir)
    outside = tmp_path / "secret.sql"
    outside.write_text("CREATE TABLE t (id INT);\n")
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("160", f"SOURCE '{outside}';", dev_file)

    with pytest.raises(Exception, match="allowed"):
        _call(tools, "msm.get_schema_diagrams", path, all_rows=True)
    with pytest.raises(Exception, match="allowed"):
        _call(tools, "msm.get_schema_diagrams", path)


# --- MySQL Workbench import ------------------------------------------------------

_MWB_XML = """<?xml version="1.0"?>
<data grt_format="2.0" document_type="MySQL Workbench Model" version="1.4.4">
<value type="object" struct-name="workbench.Document" id="{D}">
 <value type="list" content-type="object" key="physicalModels">
  <value type="object" struct-name="workbench.physical.Model" id="{PM}">
   <value type="object" struct-name="db.mysql.Catalog" id="{CAT}" key="catalog">
    <value type="list" content-type="object" key="roles"/>
    <value type="list" content-type="object" key="schemata">
     <value type="object" struct-name="db.mysql.Schema" id="{S}">
      <value type="string" key="name">wbshop</value>
      <value type="list" content-type="object" key="tables">
       <value type="object" struct-name="db.mysql.Table" id="{T}">
        <value type="string" key="name">item</value>
        <value type="string" key="tableEngine">InnoDB</value>
        <value type="list" content-type="object" key="columns">
         <value type="object" struct-name="db.mysql.Column" id="{C}">
          <value type="string" key="name">id</value>
          <link type="object" key="simpleType">com.mysql.rdbms.mysql.datatype.int</link>
          <value type="int" key="isNotNull">1</value>
          <value type="int" key="length">-1</value>
          <value type="int" key="precision">-1</value>
          <value type="int" key="scale">-1</value>
         </value>
        </value>
        <value type="list" content-type="object" key="indices"/>
        <value type="list" content-type="object" key="foreignKeys"/>
       </value>
      </value>
     </value>
    </value>
   </value>
   <value type="list" content-type="object" key="diagrams"/>
  </value>
 </value>
</value>
</data>"""


@pytest.mark.skipif(msm_lsp.find_lsp() is None, reason="no mariadb-lsp binary")
def test_a_workbench_model_is_imported_through_the_tools(project_lists, allowed_temp_dir):
    import zipfile

    model = os.path.join(allowed_temp_dir, "shop.mwb")
    with zipfile.ZipFile(model, "w") as archive:
        archive.writestr("document.mwb.xml", _MWB_XML)
    tools = helpers.msm_tools()

    result = _call(tools, "msm.import_schema", "workbench", model_path=model,
                   target_path=allowed_temp_dir, copyright_holder="Example Ltd.")
    assert result["schema"] == "wbshop"
    assert result["tables"] == 1
    assert [project["project_path"] for project in _listed(tools)] == [
        result["project_path"]
    ]
    listed = _call(tools, "msm.get_schema_diagrams", result["project_path"])
    assert listed["schema_definition"].pop("source_hash").startswith("sha256:")
    assert listed["schema_definition"] == {"tables": 1, "current": True}


# --- MSM extensions ---------------------------------------------------------------


def _greet(schema_project_path, greeting="hello"):
    """Greets the project.

    Args:
        schema_project_path (str): The project.
        greeting (str): What to say.
    """
    return {"message": f"{greeting} {os.path.basename(schema_project_path)}"}


@pytest.fixture
def msm_extensions(monkeypatch):
    """Two MSM extensions in the registry msm reads."""
    from mysqlsh.plugin_manager import registrar
    from msm_plugin.lib import extensions

    entries = []
    for name in ("greeter.greet", "greeter.wave"):
        entry = registrar.PluginRegistrar.FunctionData(_greet, fully_qualified_name=name, shell=False)
        entry.msm = {"caption": name}
        entries.append(entry)
    monkeypatch.setattr(extensions, "_registry", lambda: list(entries))


def _registered_tools():
    from mcp_plugin.lib import msm_functions

    recorder = helpers.ToolRecorder()
    msm_functions.register_msm_tools(recorder, function_groups=["msm"])
    return recorder.tools


def test_the_gui_server_lists_and_runs_every_msm_extension(
        msm_extensions, gui_mode, saved_settings, allowed_temp_dir):
    tools = _registered_tools()
    project = management_lib.create_schema_project_folder(
        schema_name="shop", target_path=allowed_temp_dir, copyright_holder="X", license="MIT")
    listed = _call(tools, "msm.list_extensions", schema_project_path=project)
    assert [e["extension"] for e in listed["extensions"]] == ["greeter.greet", "greeter.wave"]
    result = _call(tools, "msm.run_extension", "greeter.wave", schema_project_path=project,
                   options={"greeting": "hi"})
    assert result["message"] == "hi shop.msm.project"
    [wave] = [e for e in _call(tools, "msm.list_extensions", schema_project_path=project)["extensions"]
              if e["extension"] == "greeter.wave"]
    assert wave["last_run"]["options"] == {"greeting": "hi"}


def test_agents_get_only_the_msm_extensions_the_user_allows(
        msm_extensions, gui_mode, saved_settings, allowed_temp_dir):
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp_plugin.lib import general

    general.set_gui_mode(False)
    config.set_msm_extensions([])
    # None allowed: the tools are not even offered
    assert "msm.run_extension" not in _registered_tools()

    config.set_msm_extensions(["greeter.greet"])
    tools = _registered_tools()
    project = management_lib.create_schema_project_folder(
        schema_name="shop", target_path=allowed_temp_dir, copyright_holder="X", license="MIT")
    listed = _call(tools, "msm.list_extensions", schema_project_path=project)
    assert [e["extension"] for e in listed["extensions"]] == ["greeter.greet"]
    assert _call(tools, "msm.run_extension", "greeter.greet",
                 schema_project_path=project)["message"] == "hello shop.msm.project"
    with pytest.raises(ToolError, match="greeter.wave is not allowed on this server"):
        _call(tools, "msm.run_extension", "greeter.wave", schema_project_path=project)


def test_a_directory_an_extension_is_given_has_to_be_allowed(
        monkeypatch, gui_mode, saved_settings, project_lists, allowed_temp_dir, tmp_path):
    from mcp.server.mcpserver.exceptions import ToolError
    from mysqlsh.plugin_manager import registrar
    from mcp_plugin.lib import general
    from msm_plugin.lib import extensions

    written = []

    def export(schema_project_path, directory):
        """Exports the project.

        Args:
            schema_project_path (str): The project.
            directory (str): The folder to write into.
        """
        written.append(directory)

    entry = registrar.PluginRegistrar.FunctionData(
        export, fully_qualified_name="exporter.export", shell=False)
    entry.msm = {"caption": "Export", "parameters": {"directory": {"input": "directory"}}}
    monkeypatch.setattr(extensions, "_registry", lambda: [entry])
    general.set_gui_mode(False)
    config.set_msm_extensions(["exporter.export"])
    tools = _registered_tools()
    project = _make_project(allowed_temp_dir, "shop")
    kept = _make_project(allowed_temp_dir, "kept")
    project_lists.add_project(kept, mcp_access=False)

    def run(directory):
        _call(tools, "msm.run_extension", "exporter.export", schema_project_path=project,
              options={"directory": directory})

    outside = str(tmp_path / "outside")
    for directory in (outside, os.path.relpath(outside, project)):
        with pytest.raises(ToolError, match="not allowed"):
            run(directory)
    with pytest.raises(ToolError, match="keeps to the MariaDB VS Code extension"):
        run(kept)
    assert written == []
    # A relative one is the project folder's
    run("docs")
    assert written == [os.path.join(project, "docs")]


def test_extensions_are_listed_outside_a_project_too(
        msm_extensions, gui_mode, saved_settings, allowed_temp_dir, monkeypatch, msm_working_dir):
    """Without their last runs, and not with those of the project in msm's
    own working directory, which nobody checked."""
    from mcp_plugin.lib import general

    tools = _registered_tools()
    project = management_lib.create_schema_project_folder(
        schema_name="shop", target_path=allowed_temp_dir, copyright_holder="X", license="MIT")
    _call(tools, "msm.run_extension", "greeter.wave", schema_project_path=project)
    general.set_gui_mode(False)
    config.set_msm_extensions(["greeter.wave"])
    tools = _registered_tools()

    def last_run():
        [wave] = _call(tools, "msm.list_extensions")["extensions"]
        return wave.get("last_run")

    monkeypatch.chdir(allowed_temp_dir)
    msm_working_dir(project)
    assert last_run() is None
    monkeypatch.chdir(project)
    assert last_run() is not None


def test_msm_extension_ids_are_checked_when_allowed(saved_settings):
    with pytest.raises(mysqlsh.Error, match="not an MSM extension id"):
        config.set_msm_extensions(["greet"])
    assert config.set_msm_extensions(["a.b", "a.b", "c.d"]) == ["a.b", "c.d"]
    assert config.get_msm_extensions() == ["a.b", "c.d"]
