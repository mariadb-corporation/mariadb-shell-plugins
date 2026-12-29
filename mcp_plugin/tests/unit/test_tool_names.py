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

"""The names the tools are published under: ``mcp setup --toolNameSeparator``.

Arcade refuses a tool named ``db.list_connections`` - "tool name must only
contain ASCII letters, numbers, and the dash and underscore characters" -
although the MCP specification allows the dot, so a server can publish its
tools as ``db_list_connections`` instead, with every mention of one tool in
another's description or error rewritten to match.
"""

# cSpell:ignore mysqlsh MariaDB

import asyncio
import json
import re

import mysqlsh
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_plugin.lib import config, general, server, setup_cli, tool_registrar

# What Arcade accepts, quoted from its refusal.
ARCADE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


@pytest.fixture(autouse=True)
def _dotted_names_afterwards():
    """The separator is the server's, held by the module: put the default back."""
    yield
    tool_registrar._separator = "."
    tool_registrar._registered.clear()


def _tools(separator=".", groups=("db", "msm")):
    mcp_server = server.build_mcp_server(list(groups), tool_name_separator=separator)
    return mcp_server, asyncio.run(mcp_server.list_tools())


def _read_only(tools) -> set:
    """The names of the tools published with readOnlyHint."""
    return {tool.name for tool in tools if tool.annotations and tool.annotations.read_only_hint}


def test_tools_keep_their_dotted_names_by_default(tenant_config):
    _, tools = _tools(".")
    names = {tool.name for tool in tools}

    assert "db.list_connections" in names
    assert "msm.create_project" in names
    assert any("db.connect" in (tool.description or "") for tool in tools)


def test_the_published_schemas_are_trimmed(tenant_config):
    """Titles and the null alternative of optional parameters are dropped.

    The SDK titles every parameter ("Connection Id") and every schema, and
    publishes ``Optional[str] = None`` as ``anyOf [string, null], default
    null``; a model reads neither, and together they were a fifth of the
    tool listing a client sends with every request. finish_tool_names trims
    them whatever the separator.
    """
    for separator in (".", "_"):
        _, tools = _tools(separator)
        schemas = {tool.name: tool.input_schema for tool in tools}
        text = json.dumps(schemas)

        assert "title" not in text
        assert '{"type": "null"}' not in text
        # What the schema is there for stays.
        connect = schemas[f"db{separator}connect"]
        assert connect["required"] == ["uri"]
        assert connect["properties"]["uri"] == {"type": "string"}
        execute = schemas[f"db{separator}execute_sql"]["properties"]
        assert execute["limit"] == {"type": "integer"}
        # A union with null keeps its other types as alternatives
        assert schemas[f"msm{separator}create_project"]["properties"]["year_of_creation"] == {
            "anyOf": [{"type": "string"}, {"type": "integer"}]
        }
        assert execute["params"] == {"items": {}, "type": "array"}
        assert execute["column_metadata"] == {"default": False, "type": "boolean"}
        assert execute["output_format"] == {
            "default": "json", "enum": ["json", "table"], "type": "string"
        }


def test_an_explicit_null_is_still_accepted(tenant_config):
    """The trim narrows what is advertised, not what the server takes.

    A call is validated with the pydantic model the SDK built from the
    signature, never with the published schema.
    """
    mcp_server, tools = _tools(".")
    [info] = [tool for tool in tools if tool.name == "msm.get_project_information"]
    assert info.input_schema["properties"]["schema_project_path"] == {"type": "string"}

    def outcome(arguments):
        try:
            return asyncio.run(mcp_server.call_tool("msm.get_project_information", arguments))
        except Exception as error:  # whatever the working directory makes of it
            return type(error), str(error)

    # An explicit null does exactly what leaving the argument out does.
    assert outcome({"schema_project_path": None}) == outcome({})


def test_a_nullable_enum_and_list_keep_their_shape():
    trimmed = tool_registrar._trim_schema({
        "title": "T",
        "properties": {
            "indent": {
                "anyOf": [{"enum": ["tab", "2"], "type": "string"}, {"type": "null"}],
                "default": None, "title": "Indent",
            },
            "urls": {"anyOf": [{"type": "string"}, {"items": {}, "type": "array"}]},
            "flag": {"default": False, "type": "boolean"},
        },
    })

    assert trimmed == {
        "properties": {
            "indent": {"enum": ["tab", "2"], "type": "string"},
            "urls": {"anyOf": [{"type": "string"}, {"items": {}, "type": "array"}]},
            "flag": {"default": False, "type": "boolean"},
        },
    }


def test_a_parameter_called_title_is_kept():
    """Only the title keyword goes, not a property of that name."""
    trimmed = tool_registrar._trim_schema({
        "title": "T",
        "properties": {"title": {"title": "Title", "type": "string"}},
        "required": ["title"],
    })

    assert trimmed == {
        "properties": {"title": {"type": "string"}},
        "required": ["title"],
    }


def test_tool_names_with_a_separator(tenant_config):
    """Names, descriptions and parameter descriptions all use the separator.

    Pins the SDK's private tool manager, which finish_tool_names rewrites.
    """
    _, tools = _tools("_")
    names = {tool.name for tool in tools}
    text = json.dumps([[tool.description, tool.input_schema] for tool in tools])

    assert all(ARCADE_NAME.match(name) for name in names), names
    assert {"db_list_connections", "db_connect", "msm_create_project"} <= names
    assert "db_connect" in text
    assert not re.search(r"\b(db|msm)\.(connect|execute_sql|list_connections)\b", text)


def test_a_dotted_word_that_names_no_tool_is_left_alone(tenant_config):
    _tools("_")

    assert tool_registrar.translate_tool_names(
        "Call db.connect, then read sales.orders and db.nothing."
    ) == "Call db_connect, then read sales.orders and db.nothing."


def test_a_tools_error_names_the_published_tools(tenant_config):
    mcp_server, _ = _tools("_")

    @mcp_server.tool(name="db.refuse")
    def refuse() -> str:
        raise ToolError("Open one with db.connect first.")

    with pytest.raises(ToolError, match="Open one with db_connect first"):
        asyncio.run(mcp_server.call_tool("db_refuse", {}))


def test_the_group_is_read_from_either_name():
    assert tool_registrar.tool_group("db.list_connections") == "db"
    assert tool_registrar.tool_group("db_list_connections") == "db"
    assert tool_registrar.tool_group("msm-create_project") == "msm"


def test_mcp_setup_sets_the_separator(tenant_config, capsys):
    setup_cli.apply({"tool_name_separator": "_"})
    assert config.get_tool_name_separator() == "_"
    assert "db_list_connections" in capsys.readouterr().out

    setup_cli.apply({"tool_name_separator": "."})
    assert config.get_tool_name_separator() == "."
    assert "toolNameSeparator" not in config.get_settings()

    with pytest.raises(mysqlsh.Error, match="must be one of"):
        setup_cli.apply({"tool_name_separator": "/"})


def test_a_server_given_a_separator_uses_it_whatever_is_saved(tenant_config):
    setup_cli.apply({"tool_name_separator": "-"})

    assert server.resolve_tool_name_separator("_", gui=False) == "_"
    assert server.resolve_tool_name_separator("_", gui=True) == "_"
    # The dotted default, given explicitly, wins over a saved separator too.
    assert server.resolve_tool_name_separator(".", gui=False) == "."
    # For that server only: the saved setting is left as it was.
    assert config.get_tool_name_separator() == "-"


def test_a_server_without_one_uses_the_saved_separator_but_gui_keeps_dots(tenant_config):
    setup_cli.apply({"tool_name_separator": "_"})

    assert server.resolve_tool_name_separator(None, gui=False) == "_"
    assert server.resolve_tool_name_separator(None, gui=True) == "."


def test_a_server_refuses_an_unknown_separator_before_serving(tenant_config, monkeypatch):
    def serve(_mcp_server):
        raise AssertionError("served")

    monkeypatch.setattr(server, "_serve_stdio", serve)
    with pytest.raises(mysqlsh.Error, match="--toolNameSeparator must be one of"):
        server.start("127.0.0.1", 0, "stdio", ["db"], tool_name_separator="/")


def test_the_read_only_hint_survives_the_renaming(tenant_config):
    """The `_` separator renames the published tools; the hint stays."""
    _, tools = _tools("_")
    names = {tool.name for tool in tools}
    renamed = {name.replace(".", "_", 1) for name in _READS}
    assert {"db_list_schemas", "msm_list_projects"} <= _read_only(tools)
    assert _read_only(tools) == renamed & names


# Every tool that changes nothing, by group; the others may not carry the hint
_READS = {
    "db.list_connections", "db.list_schemas", "db.list_objects",
    "db.get_object_details", "db.get_schema_columns",
    "dba.list_vendors", "dba.list_vendor_object_support", "dba.get_vendor_object_info",
    "dba.get_vendor_object_settings_info", "dba.validate_vendor_object_settings",
    "dba.list_vendor_objects", "dba.get_vendor_object_status", "dba.get_topology", "dba.get_deployment",
    "rest.version", "rest.get_sdk_base_classes", "rest.get_sdk_options",
    "rest.get_folder_mrs_script_language", "rest.get_folder_mrs_script_definitions",
    "rest.get_file_mrs_script_definitions", "rest.get_sdk_service_classes",
    "rest.get_runtime_management_code",
    "restd.get_restd_status", "restd.get_certificate_status",
    "sandbox.list_available_versions", "sandbox.list_instances", "sandbox.vendor",
    "sandbox.version",
    "sql.check", "sql.outline", "sql.format",
    "task.get", "task.list",
    "util.inspect_dump",
    "msm.list_projects", "msm.get_project_information", "msm.get_schema_diagrams",
    "msm.get_section_sql_content", "msm.list_live_schema_objects",
    "msm.compare_schema",
    "msm.get_schema_diagram_image", "msm.get_object_templates",
    "msm.get_object_script", "msm.get_object_script_templates",
    "msm.get_online_alter_defaults", "msm.get_online_alter_settings",
    "msm.list_extensions",
}


# Every tool an agent is served, by group. Clients limit how many tools may be
# active at once, across all their servers: a new tool is a decision, not a
# side effect, so think of an action or a detail of an existing one first.
_AGENT_TOOLS = {
    "db": {
        "close", "connect", "execute_sql", "execute_sql_script", "get_object_details", "get_schema_columns",
        "list_connections", "list_objects", "list_schemas",
    },
    "dba": {
        "get_topology", "edit_topology", "get_deployment", "run_action",
        "list_vendors", "list_vendor_object_support", "get_vendor_object_info", "get_vendor_object_settings_info",
        "validate_vendor_object_settings", "list_vendor_objects", "get_vendor_object_status",
        "create_vendor_object", "delete_vendor_object",
    },
    "msm": {
        "compare_schema", "create_project", "deploy_schema", "edit_schema", "edit_schema_diagram",
        "generate_deployment_script", "get_project_information", "get_schema_diagrams", "get_section_sql_content",
        "import_live_schema", "import_schema_reference", "import_workbench_model", "list_live_schema_objects",
        "list_projects", "prepare_release", "set_development_version", "set_schema_statements",
        "set_section_sql_content",
    },
    "rest": {
        "dump_audit_log", "dump_sdk_service_files", "dump_service", "dump_service_project",
        "get_file_mrs_script_definitions", "get_folder_mrs_script_definitions", "get_folder_mrs_script_language",
        "get_runtime_management_code", "get_sdk_base_classes", "get_sdk_options", "get_sdk_service_classes",
        "load_content_set", "load_service", "load_service_project", "version",
    },
    "restd": {
        "configure_restd", "delete_restd_config", "get_certificate_status", "get_restd_status", "start_restd",
        "stop_restd", "trust_certificate",
    },
    "sandbox": {
        "delete", "deploy", "kill", "list_available_versions", "list_instances", "start", "stop", "vendor", "version",
    },
    "sql": {"check", "format", "outline"},
    "task": {"cancel", "get", "list"},
    "util": {
        "copy_instance", "copy_schemas", "copy_tables", "dump_instance", "dump_schemas", "dump_tables",
        "export_table", "import_table", "inspect_dump", "load_dump",
    },
}


def test_an_agent_is_served_exactly_these_tools(tenant_config):
    """Of every group this machine can serve (see below) exactly the tools
    listed, and no group that is not listed."""
    previous = general.is_gui_mode()
    general.set_gui_mode(False)
    try:
        _, tools = _tools(groups=list(general.SUPPORTED_FUNCTION_GROUPS))
    finally:
        general.set_gui_mode(previous)
    served = {}
    for tool in tools:
        group, _, name = tool.name.partition(".")
        served.setdefault(group, set()).add(name)
    assert served == {group: _AGENT_TOOLS.get(group) for group in served}
    assert {"db", "msm", "task"} <= set(served)
    assert sum(map(len, _AGENT_TOOLS.values())) == 87


def test_the_action_tool_carries_the_hint_of_its_strictest_action(tenant_config):
    _, tools = _tools(groups=["dba"])
    hints = {tool.name: tool.annotations for tool in tools}
    if "dba.run_action" not in hints:
        pytest.skip("the dba plugin is not installed")
    assert hints["dba.run_action"].destructive_hint is True


def test_every_group_publishes_its_reads_as_read_only(tenant_config):
    """Of every tool a server serves, with --gui and without, exactly the
    reads carry readOnlyHint, and every read listed of a group served is
    served. A group a machine cannot serve (no binary, no install) is left
    out."""
    groups = list(general.SUPPORTED_FUNCTION_GROUPS)
    previous = general.is_gui_mode()
    general.set_gui_mode(False)
    try:
        _, tools = _tools(groups=groups)
        general.set_gui_mode(True)
        _, gui_tools = _tools(groups=groups)
    finally:
        general.set_gui_mode(previous)
    for served in (tools, gui_tools):
        assert _read_only(served) == _READS & {tool.name for tool in served}
    served = {tool.name for tool in tools + gui_tools}
    served_groups = {name.split(".")[0] for name in served}
    assert {name for name in _READS if name.split(".")[0] in served_groups} <= served
    assert {"db.list_schemas", "msm.get_schema_diagram_image", "task.get"} <= served
