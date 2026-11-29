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


def _tools(separator):
    mcp_server = server.build_mcp_server(["db", "msm"], tool_name_separator=separator)
    return mcp_server, asyncio.run(mcp_server.list_tools())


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


def test_the_msm_reads_are_published_as_read_only(tenant_config):
    """A client may run a tool marked readOnlyHint without asking: msm's
    reads carry it, kept through the renaming the `_` separator does."""
    for separator in (".", "_"):
        _, tools = _tools(separator)
        read_only = {
            tool.name.replace("msm_", "msm.", 1)
            for tool in tools
            if tool.name.startswith("msm") and tool.annotations and tool.annotations.read_only_hint
        }
        assert read_only == {
            "msm.list_projects", "msm.get_project_information", "msm.get_schema_diagrams",
            "msm.get_section_sql_content", "msm.list_live_schema_objects",
        }


def test_the_gui_only_msm_reads_are_published_as_read_only(tenant_config):
    """The reads only a --gui server serves carry readOnlyHint too."""
    from unittest import mock

    with mock.patch.object(tool_registrar, "serves_gui_only_tools", return_value=True):
        _, tools = _tools(".")
    read_only = {
        tool.name
        for tool in tools
        if tool.name.startswith("msm.") and tool.annotations and tool.annotations.read_only_hint
    }
    assert read_only == {
        "msm.list_projects", "msm.get_project_information", "msm.get_schema_diagrams",
        "msm.get_section_sql_content", "msm.list_live_schema_objects",
        "msm.get_schema_diagram_image", "msm.get_object_templates",
        "msm.get_online_alter_defaults", "msm.get_online_alter_settings",
    }


# Every tool that changes nothing, by group; the others may not carry the hint
_READS = {
    "db.list_connections", "db.test_connection", "db.list_schemas", "db.list_objects",
    "db.get_object_details",
    "dba.list_vendors", "dba.list_vendor_object_support", "dba.get_vendor_object_info",
    "dba.get_vendor_object_settings_info", "dba.validate_vendor_object_settings",
    "dba.list_vendor_objects", "dba.get_vendor_object_status",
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
}


def test_every_group_publishes_its_reads_as_read_only(tenant_config):
    """Of every tool a server serves, exactly the reads carry readOnlyHint.
    A group a machine cannot serve (no binary, no install) is left out of
    both sides."""
    mcp_server = server.build_mcp_server(list(general.SUPPORTED_FUNCTION_GROUPS))
    tools = asyncio.run(mcp_server.list_tools())
    served = {tool.name for tool in tools}
    read_only = {
        tool.name for tool in tools if tool.annotations and tool.annotations.read_only_hint
    }
    assert read_only == _READS & served
    assert {"db.list_schemas", "task.get"} <= read_only
