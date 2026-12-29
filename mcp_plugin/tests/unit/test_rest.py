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

"""Tests for the rest.* MCP tools, driven over the stdio transport.

The tools that work on a REST service run against the shared sandbox. They
deploy the REST metadata under a schema name of their own and drop it again,
so that test_rest_sql.py still finds a server without any.
"""

# cSpell:ignore mysqlsh MariaDB mcpt

import asyncio
import json
import os
import re

import pytest

pytest.importorskip("mcp")

import mcp_plugin.tests.unit.helpers as helpers

# A metadata schema of this module's own: <prefix>mariadb_rest_service.
_METADATA_SCHEMA = "mcpt_mariadb_rest_service"
_ROLES = ("admin", "schema_admin", "dev", "user", "meta_provider", "data_provider")
_DATA_SCHEMA = "mcp_mrs_test"

_MRS_SCRIPT = """@Mrs.module({ name: "hello", requestPath: "/hello" })
class Hello {
    @Mrs.script({ name: "greet", requiresAuth: false })
    public static async greet(name: string): Promise<string> {
        return "Hello " + name;
    }
}
"""

# What an agent is served, and what only the extension is (gui_only), which
# is with the db group or without.
_AGENT_TOOLS = {
    "rest.dump_service", "rest.load_service", "rest.load_content_set", "rest.dump_sdk_service_files",
}
_GUI_SESSION_TOOLS = {
    "rest.get_sdk_service_classes", "rest.get_runtime_management_code", "rest.dump_audit_log",
}
_GUI_FILE_TOOLS = {
    "rest.version", "rest.get_sdk_base_classes", "rest.get_sdk_options",
    "rest.get_folder_mrs_script_language", "rest.get_folder_mrs_script_definitions",
    "rest.get_file_mrs_script_definitions",
}


def _served(groups, gui=False):
    return {name for name in helpers.list_tools(groups, gui=gui) if name.startswith("rest.")}


def test_the_readers_are_the_extension_s_only():
    assert _served(["rest", "db"]) == _AGENT_TOOLS
    assert _served(["rest", "db"], gui=True) == _AGENT_TOOLS | _GUI_SESSION_TOOLS | _GUI_FILE_TOOLS


def test_the_session_tools_need_the_db_group():
    """Without db.connect there is no session, so they are left out."""
    assert _served(["rest"], gui=True) == _GUI_FILE_TOOLS
    assert _served(["rest"]) == set()


@pytest.mark.parametrize("tool, arguments, message", [
    ("dump", {"kind": "zip"}, "`kind` is one of `script`, `project`, not `zip`"),
    ("dump", {"file_path": "/x"}, "`script` needs `service_path`"),
    ("dump", {"service_path": "/s", "file_path": "/x", "zip": False}, "`script` does not take `zip`"),
    ("dump", {"kind": "project", "project_path": "/x"}, "`project` needs `services`, `settings`"),
    ("dump", {"kind": "project", "project_path": "/x", "services": [], "settings": {}, "endpoints": ""},
     "`project` does not take `endpoints`"),
    ("load", {}, "`script` needs `file_path`"),
    ("load", {"kind": "project", "project_path": "/x", "as_path": "/y"}, "`project` does not take `as_path`"),
])
def test_a_kind_refuses_what_it_does_not_take(tool, arguments, message):
    from mcp_plugin.lib import rest_functions

    recorder = helpers.ToolRecorder()
    rest_functions.register_rest_tools(recorder, ["db", "rest"])
    with pytest.raises(Exception, match=re.escape(message)):
        asyncio.run(recorder.tools[f"rest.{tool}_service"](None, "c1", **arguments))


def test_mrs_is_a_default_group():
    """But not one of a multi-tenant server: its tools work on local files."""
    from mcp_plugin.lib import general

    assert "rest" in general.DEFAULT_FUNCTION_GROUPS
    assert "rest" not in general.MULTI_TENANT_FUNCTION_GROUPS


def test_version_and_sdk_base_classes():
    version = helpers.tool_payload(helpers.call_tool(["rest"], "rest.version", gui=True))
    assert isinstance(version, str) and version.count(".") == 2

    source = helpers.tool_payload(
        helpers.call_tool(["rest"], "rest.get_sdk_base_classes", {"sdk_language": "TypeScript"}, gui=True)
    )
    assert "class MrsBaseService" in source


def test_mrs_scripts_are_found_in_a_folder(allowed_temp_dir):
    helpers.write_file(allowed_temp_dir, "src/hello.mts", _MRS_SCRIPT)
    helpers.write_file(allowed_temp_dir, "static/index.html", "<html></html>")

    language = helpers.tool_payload(
        helpers.call_tool(
            ["rest"], "rest.get_folder_mrs_script_language", {"path": allowed_temp_dir},
            gui=True,
        )
    )
    assert language == "TypeScript"

    definitions = helpers.tool_payload(
        helpers.call_tool(
            ["rest"], "rest.get_folder_mrs_script_definitions", {"path": allowed_temp_dir},
            gui=True,
        )
    )
    (module,) = definitions["script_modules"]
    assert module["class_name"] == "Hello"
    assert [script["function_name"] for script in module["scripts"]] == ["greet"]
    # The analysis also wants the project built; nothing else is wrong.
    assert [error["kind"] for error in definitions["errors"]] == ["BuildError"]

    one_file = helpers.tool_payload(
        helpers.call_tool(
            ["rest"],
            "rest.get_file_mrs_script_definitions",
            {"path": os.path.join(allowed_temp_dir, "src", "hello.mts")},
            gui=True,
        )
    )
    # A list of one comes back as that one item.
    if isinstance(one_file, dict):
        one_file = [one_file]
    assert [module["class_name"] for module in one_file] == ["Hello"]


def test_a_path_that_is_not_allowed_is_refused(allowed_temp_dir, tmp_path):
    """The client did not advertise elicitation, so nobody could trust it.
    Checked before the connection, which is not there either."""
    outside, inside = str(tmp_path / "x"), os.path.join(allowed_temp_dir, "x")
    project = {"kind": "project", "services": [], "settings": {}}

    async def run():
        async with helpers.mcp_session(["db", "rest"]) as call:
            for tool, arguments in (
                ("dump", {"service_path": "/s", "file_path": outside}),
                ("dump", {**project, "project_path": outside}),
                ("dump", {**project, "project_path": inside, "settings": {"icon_path": outside}}),
                ("dump", {**project, "project_path": inside, "schemas": [{"name": "s", "file_path": outside}]}),
                ("load", {"file_path": outside}),
                ("load", {"kind": "project", "project_path": outside}),
            ):
                result = await call(f"rest.{tool}_service", {"connection_id": "none", **arguments})
                assert result.is_error is True, arguments
                assert "not allowed" in result.content[0].text, arguments

    asyncio.run(run())


def test_sdk_options_of_a_folder_without_any(allowed_temp_dir):
    options = helpers.tool_payload(
        helpers.call_tool(["rest"], "rest.get_sdk_options", {"directory": allowed_temp_dir}, gui=True)
    )
    assert options in ({}, None)


async def _service_flow(uri, directory):
    async with (
        helpers.mcp_session(["db", "rest"], timeout=180) as call,
        helpers.mcp_session(["db", "rest"], timeout=180, gui=True) as gui_call,
    ):
        connection_id = helpers.tool_payload(await call("db.connect", {"uri": uri}))
        gui_connection_id = helpers.tool_payload(await gui_call("db.connect", {"uri": uri}))

        async def sql(statement):
            result = await call(
                "db.execute_sql", {"connection_id": connection_id, "sql": statement}
            )
            assert result.is_error is False, result.content[0].text
            return result

        async def rest(tool, **arguments):
            result = await call(tool, {"connection_id": connection_id, **arguments})
            assert result.is_error is False, result.content[0].text
            return helpers.tool_payload(result)

        async def extension(tool, **arguments):
            """A tool only the extension's server has."""
            result = await gui_call(tool, {"connection_id": gui_connection_id, **arguments})
            assert result.is_error is False, result.content[0].text
            return helpers.tool_payload(result)

        async def service_paths():
            result = await sql("SHOW REST SERVICES")
            return sorted(row["REST SERVICE Path"] for row in helpers.tool_rows(result))

        try:
            await sql(f"CREATE DATABASE {_DATA_SCHEMA}")
            await sql(
                f"CREATE TABLE {_DATA_SCHEMA}.product"
                "(id INT PRIMARY KEY, name VARCHAR(40))"
            )
            await sql(f"CONFIGURE REST METADATA SCHEMA {_METADATA_SCHEMA}")
            await sql("CREATE REST SERVICE /mcpTest")
            await sql(f"CREATE REST SCHEMA /db ON SERVICE /mcpTest FROM `{_DATA_SCHEMA}`")
            await sql(
                "CREATE REST VIEW /product ON SERVICE /mcpTest SCHEMA /db "
                f"AS {_DATA_SCHEMA}.product CLASS Product {{ id: id @KEY, name: name }}"
            )

            # A service dumped to a file and loaded again under another path.
            script = os.path.join(directory, "service.sql")
            written = await rest("rest.dump_service", service_path="/mcpTest", file_path=script)
            assert written == {"message": f"Wrote the REST service /mcpTest to {script}.", "path": script}
            with open(script, encoding="utf-8") as f:
                assert "CREATE OR REPLACE REST SERVICE /mcpTest" in f.read()
            await rest("rest.load_service", file_path=script, as_path="/mcpCopy")
            assert await service_paths() == ["/mcpCopy", "/mcpTest"]

            # The copy written as a project, dropped, and loaded again.
            project = os.path.join(directory, "project")
            await rest(
                "rest.dump_service",
                kind="project",
                project_path=project,
                services=[{
                    "name": "/mcpCopy",
                    "include_database_endpoints": True,
                    "include_static_endpoints": False,
                    "include_dynamic_endpoints": False,
                }],
                settings={"name": "MCP test", "version": "1.0.0"},
            )
            assert os.path.isfile(os.path.join(project, "mrs.package.json"))
            await sql("DROP REST SERVICE /mcpCopy")
            loaded = await rest("rest.load_service", kind="project", project_path=project)
            assert loaded["path"] == project
            assert await service_paths() == ["/mcpCopy", "/mcpTest"]

            # The client SDK of the service, as text and as files.
            (row,) = helpers.tool_rows(
                await sql("SHOW CREATE REST SERVICE /mcpTest FORMAT=JSON")
            )
            service = json.loads(next(iter(row.values())))
            classes = await extension(
                "rest.get_sdk_service_classes",
                service_id=service["id"],
                service_url="https://localhost:8443/mcpTest",
            )
            assert "Product" in classes

            sdk_dir = os.path.join(directory, "sdk")
            os.makedirs(sdk_dir)
            assert await rest(
                "rest.dump_sdk_service_files",
                directory=sdk_dir,
                options={
                    "url_context_root": "/mcpTest",
                    "service_url": "https://localhost:8443/mcpTest",
                    "sdk_language": "TypeScript",
                },
            ) is True
            assert os.listdir(sdk_dir)
            stored = helpers.tool_payload(
                await gui_call("rest.get_sdk_options", {"directory": sdk_dir})
            )
            assert stored["serviceUrl"] == "https://localhost:8443/mcpTest"

            # A directory uploaded as a content set, its MRS script registered.
            web = os.path.join(directory, "web")
            helpers.write_file(web, "src/hello.mts", _MRS_SCRIPT)
            helpers.write_file(web, "static/index.html", "<html></html>")
            helpers.write_file(web, "dist/hello.mjs", "export class Hello {}")
            loaded = await rest(
                "rest.load_content_set",
                directory=web,
                content_set_path="/app",
                service_path="/mcpTest",
            )
            assert len(loaded["files"]) == 3
            sets = helpers.tool_rows(await sql("SHOW REST CONTENT SETS ON SERVICE /mcpTest"))
            assert [row["REST CONTENT SET path"] for row in sets] == ["/app"]

            # The audit log records all of it.
            log = os.path.join(directory, "audit.log")
            await extension("rest.dump_audit_log", file_path=log, starting_from_today=False)
            with open(log, encoding="utf-8") as f:
                assert f.read().strip()

            assert "mrs" in (await extension("rest.get_runtime_management_code")).lower()
        finally:
            await call(
                "db.execute_sql",
                {"connection_id": connection_id,
                 "sql": f"DROP DATABASE IF EXISTS {_METADATA_SCHEMA}"},
            )
            await call(
                "db.execute_sql",
                {"connection_id": connection_id,
                 "sql": f"DROP DATABASE IF EXISTS {_DATA_SCHEMA}"},
            )
            for role in _ROLES:
                await call(
                    "db.execute_sql",
                    {"connection_id": connection_id,
                     "sql": f"DROP ROLE IF EXISTS mcpt_mariadb_rest_service_{role}"},
                )
            await call("db.close", {"connection_id": connection_id})
            await gui_call("db.close", {"connection_id": gui_connection_id})


def test_mrs_tools_work_on_a_rest_service(sandbox, allowed_temp_dir):
    if not sandbox.deployed:
        pytest.skip("sandbox was not deployed")

    asyncio.run(_service_flow(sandbox.uri, allowed_temp_dir))


# --- the OpenAPI UI ------------------------------------------------------------


@pytest.fixture
def content_set_tool(monkeypatch):
    """rest.load_content_set in-process, its plugin call and paths recorded."""
    import contextlib

    import rest_plugin.content_sets
    import rest_plugin.lib.open_api_ui
    from mcp_plugin.lib import db_functions, general, rest_functions

    calls, checked = [], []

    def load(directory, content_set_path, **kwargs):
        calls.append({"directory": directory, "content_set_path": content_set_path,
                      **{k: v for k, v in kwargs.items() if k != "session"}})
        return {"files": ["/index.html"], "message": None}

    async def require(ctx, path):
        checked.append(path)

    @contextlib.contextmanager
    def use_session(connection_id, client):
        calls.append("session")
        yield object()

    monkeypatch.setattr(rest_plugin.content_sets, "load_content_set", load)
    monkeypatch.setattr(
        rest_plugin.lib.open_api_ui, "download_assets",
        lambda: calls.append("download"),
    )
    monkeypatch.setattr(general, "require_allowed_path", require)
    monkeypatch.setattr(general, "get_client_identity", lambda ctx: None)
    monkeypatch.setattr(db_functions, "use_session", use_session)
    recorder = helpers.ToolRecorder()
    rest_functions.register_rest_tools(recorder, ["db", "rest"])

    return recorder.tools["rest.load_content_set"], calls, checked


def test_the_open_api_ui_is_an_option_of_the_content_set_tool(content_set_tool):
    """No directory, so no path to allow; the plugin does the download."""
    load, calls, checked = content_set_tool

    asyncio.run(load(None, "c1", service_path="/shop", open_api_ui=True))

    # Downloaded before the connection's lock is taken.
    assert calls == ["download", "session",
                     {"directory": None, "content_set_path": None,
                      "replace": False, "open_api_ui": True,
                      "service_path": "/shop"}]
    assert checked == []


def test_the_content_set_tool_wants_a_directory_or_the_open_api_ui(content_set_tool):
    load, calls, checked = content_set_tool

    with pytest.raises(Exception, match="pass no directory"):
        asyncio.run(load(None, "c1", directory="/web", open_api_ui=True))
    # What is for a directory's files is refused rather than ignored.
    with pytest.raises(Exception, match="ignore_list is for a directory"):
        asyncio.run(load(None, "c1", open_api_ui=True, ignore_list="*.md"))
    with pytest.raises(Exception, match="or open_api_ui"):
        asyncio.run(load(None, "c1", directory="/web"))
    assert calls == []

    # A directory is still checked against the allowed paths.
    asyncio.run(load(None, "c1", directory="/web", content_set_path="/app"))
    assert checked == ["/web"]
    assert "download" not in calls


@pytest.mark.e2e
def test_the_open_api_ui_is_downloaded_and_uploaded_for_real(sandbox):
    """Swagger UI from github.com, its checksum, and the patched page served.

    Marked e2e: it reaches the network.
    """
    if not sandbox.deployed:
        pytest.skip("sandbox was not deployed")

    async def run():
        async with helpers.mcp_session(["db", "rest"], timeout=300) as call:
            connection_id = helpers.tool_payload(
                await call("db.connect", {"uri": sandbox.uri}))

            async def sql(statement):
                result = await call("db.execute_sql",
                                    {"connection_id": connection_id, "sql": statement})
                assert result.is_error is False, result.content[0].text
                return result

            try:
                await sql(f"CONFIGURE REST METADATA SCHEMA {_METADATA_SCHEMA}")
                await sql("CREATE REST SERVICE /apiTest")
                result = await call("rest.load_content_set", {
                    "connection_id": connection_id, "service_path": "/apiTest",
                    "open_api_ui": True,
                })
                assert result.is_error is False, result.content[0].text
                loaded = helpers.tool_payload(result)
                assert "/swagger-initializer.js" in loaded["files"]
                # What is patched is checked by rest_plugin's own tests;
                # here, that it is all on the server.
                rows = helpers.tool_rows(await sql(
                    "SHOW REST CONTENT FILES ON SERVICE /apiTest "
                    "CONTENT SET /openApiUi"))
                served = {next(iter(row.values())) for row in rows}
                assert {"/index.html", "/swagger-initializer.js",
                        "/favicon.svg"} <= served, served
            finally:
                await call("db.execute_sql", {
                    "connection_id": connection_id,
                    "sql": f"DROP DATABASE IF EXISTS {_METADATA_SCHEMA}"})
                for role in _ROLES:
                    await call("db.execute_sql", {
                        "connection_id": connection_id,
                        "sql": f"DROP ROLE IF EXISTS mcpt_mariadb_rest_service_{role}"})
                await call("db.close", {"connection_id": connection_id})

    asyncio.run(run())
