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

"""Tests for the dba group: cloud vendor deployments through the dba plugin.

What matters here is who gets what. An agent - a server without ``--gui`` -
gets the tools that read, with the API keys mcp setup stored for it; the VS
Code extension gets every tool, with its own keys. The vendor is a stub
registered with the dba plugin for the test, so nothing reaches a network.
"""

# cSpell:ignore mysqlsh MariaDB mcpserver

import functools
import json
import sys
import time
from types import SimpleNamespace

import pytest

import mysqlsh

pytest.importorskip("mcp")
pytest.importorskip("dba_plugin.dba_core")

from mcp.server.mcpserver.exceptions import ToolError

from dba_plugin.dba_core.lib import api_keys, object_types, operations, vendor as vendor_lib, vendors

from mysqlsh import task_manager

from mcp_plugin.lib import config, dba_functions, general, server, setup_cli, tasks
import mcp_plugin.tests.unit.helpers as helpers

# The topology tools serve every client; the policy decides what each may do.
TOPOLOGY_TOOLS = {
    "dba.get_topology",
    "dba.edit_topology",
    "dba.get_deployment",
    "dba.run_action",
}
AGENT_TOOLS = TOPOLOGY_TOOLS | {"dba.get_vendor_info", "dba.change_vendor_object"}
GUI_TOOLS = AGENT_TOOLS | {"dba.set_api_key"}


# A request over stdio, where there is only ever the one client.
STDIO = SimpleNamespace(request_context=SimpleNamespace(request=None))


def _ended(started, timeout=5.0):
    """The snapshot of the task a tool started, once it ended."""
    task = tasks.get(started["task_id"], general.get_client_identity(STDIO))
    deadline = time.monotonic() + timeout
    while task.status not in task_manager.FINISHED_STATES:
        assert time.monotonic() < deadline, f"the task is still {task.status}"
        task.wait_for_change(task.version, 0.1)
    return task.snapshot()


class StubVendor(vendor_lib.Vendor):
    """A vendor answering from memory, recording the key it was opened with."""

    name = "stubcloud"
    display_name = "Stub Cloud"
    feature_sets = (object_types.CORE_COMPUTE,)
    opened_with = []
    deployed = []
    gone = []
    # where a vm's MariaDB server listens, for the connection tests; None for none
    address = None
    credentials = {"user": "app@admin", "password": "s3cret-pw"}
    settings_fields = {"vms": {"labels": {"is_updatable": True}}}

    def __init__(self, api_key=None, project=None, organization=None, endpoint=None):
        super().__init__(api_key, project, organization, endpoint)
        StubVendor.opened_with.append(api_key)

    def create_client(self):
        return None

    def _list_vms(self):
        listed = [vendor_lib.make_object("vms", 1, "db1", "running", "zone-1", {"env": "prod"})]
        return [o for o in listed if o["id"] not in StubVendor.gone] + [
            vendor_lib.make_object("vms", 2, d["name"], "running", labels=d["labels"])
            for d in StubVendor.deployed
            if "2" not in StubVendor.gone
        ]

    def _create_vms(self, settings):
        settings = vendor_lib.check_settings("vms", settings)
        StubVendor.deployed.append(settings)
        return vendor_lib.make_object("vms", 2, settings["name"], "starting")

    def _update_vms(self, obj, settings):
        return {**obj, "labels": settings["labels"]}

    def _delete_vms(self, obj):
        StubVendor.gone.append(obj["id"])
        return {"status": "deleting"}

    # A vm whose name starts with "free" is one the stub counts pay-per-use at its smallest.
    def _free_to_create_vms(self, settings):
        return str(settings["name"]).startswith("free")

    def _free_vms(self, obj):
        return str(obj["name"]).startswith("free")

    def _address_vms(self, obj):
        return StubVendor.address

    def _credentials_vms(self, obj):
        if isinstance(StubVendor.credentials, Exception):
            raise StubVendor.credentials
        return StubVendor.credentials


@pytest.fixture
def stub_vendor(monkeypatch):
    """Registers the stub vendor, with no API keys but the test's own."""
    from mysqlsh.globals import shell

    monkeypatch.setitem(vendors._vendors, StubVendor.name, StubVendor)
    StubVendor.opened_with = []
    StubVendor.deployed = []
    StubVendor.gone = []
    StubVendor.address = None
    StubVendor.credentials = {"user": "app@admin", "password": "s3cret-pw"}
    task_manager.clear()
    operations.close_vendors()

    saved = {
        name: shell.read_secret(name)
        for name in shell.list_secrets()
        if api_keys.is_dba_secret(name)
    }
    for name in saved:
        shell.delete_secret(name)
    try:
        yield StubVendor
    finally:
        for name in shell.list_secrets():
            if api_keys.is_dba_secret(name):
                shell.delete_secret(name)
        for name, value in saved.items():
            shell.store_secret(name, value)


def _tools():
    recorder = helpers.ToolRecorder()
    dba_functions.register_dba_tools(recorder)
    return recorder.tools


def test_an_agent_gets_one_tool_to_read_vendors_and_one_to_change_their_objects(stub_vendor):
    assert set(_tools()) == AGENT_TOOLS


def test_the_extension_gets_every_tool(stub_vendor, gui_mode):
    assert set(_tools()) == GUI_TOOLS


def test_no_tools_without_the_dba_plugin(monkeypatch):
    # A None entry in sys.modules makes the import fail as a missing package does.
    monkeypatch.setitem(sys.modules, "dba_plugin.dba_core.lib", None)
    assert _tools() == {}


def test_an_agent_uses_the_mcp_keys(stub_vendor):
    api_keys.store_api_key("stubcloud", "gui-key", context=api_keys.CONTEXT_GUI)
    tools = _tools()

    with pytest.raises(ToolError, match="mcp setup --setDbaApiKey=stubcloud"):
        tools["dba.get_vendor_info"]("objects", "stubcloud", "vms")

    api_keys.store_api_key("stubcloud", "mcp-key", context=api_keys.CONTEXT_MCP)
    [listed] = tools["dba.get_vendor_info"]("objects", "stubcloud", "vms", tags="env=prod")["objects"]
    assert listed["name"] == "db1"
    assert stub_vendor.opened_with == ["mcp-key"]

    # The real vendor plugins are listed too, wherever they are installed.
    [entry] = [e for e in tools["dba.get_vendor_info"]()["vendors"] if e["name"] == "stubcloud"]
    assert entry["api_key_projects"] == ["default"]


def test_the_settings_are_described_and_validated_for_any_client(stub_vendor):
    api_keys.store_api_key("stubcloud", "mcp-key", context=api_keys.CONTEXT_MCP)
    tools = _tools()

    info = tools["dba.get_vendor_info"]("settings", "stubcloud", "vms")
    assert info["object_type"] == "vms"
    assert info["settings"]["name"] == {**info["settings"]["name"], "position": 1, "required": True}
    assert [c["value"] for c in info["settings"]["firewalls"].get("choices", [])] == []

    assert tools["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={"name": "db2"}, dry_run=True) == {
        "valid": True, "errors": [], "warnings": [],
    }
    result = tools["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={"user_data": 5, "colour": "red"}, dry_run=True)
    assert [error["settings"] for error in result["errors"]] == [["colour"], ["name"]]
    with pytest.raises(ToolError, match="Unknown vendor 'nocloud'"):
        tools["dba.change_vendor_object"](STDIO, "create", "nocloud", "vms", settings={}, dry_run=True)
    assert stub_vendor.opened_with == ["mcp-key"]


@pytest.mark.parametrize("arguments, refusal", [
    ({"detail": "prices"}, "`detail` is one of `vendors`, `object_types`, .*, not `prices`"),
    ({"detail": "offers"}, "The detail `offers` needs `vendor_name`, `object_type`"),
    ({"detail": "status", "vendor_name": "stubcloud", "object_type": "vms"}, "needs `object_name`"),
    ({"vendor_name": "stubcloud"}, "The detail `vendors` does not take `vendor_name`"),
    ({"detail": "offers", "vendor_name": "stubcloud", "object_type": "vms", "tags": "env"}, "does not take `tags`"),
])
def test_reading_vendors_refuses_what_a_detail_does_not_take(stub_vendor, arguments, refusal):
    with pytest.raises(ToolError, match=refusal):
        _tools()["dba.get_vendor_info"](**arguments)
    assert stub_vendor.opened_with == []


@pytest.mark.parametrize("arguments, refusal", [
    ({"action": "resize"}, "`action` is one of `create`, `update`, `delete`, not `resize`"),
    ({"action": "create"}, "The action `create` needs `settings`"),
    ({"action": "create", "object_name": "db1", "settings": {}}, "does not take `object_name`"),
    ({"action": "update", "settings": {}}, "needs `object_name`"),
    ({"action": "delete"}, "needs `object_name`"),
    ({"action": "delete", "object_name": "db1", "settings": {}}, "does not take `settings`"),
    ({"action": "delete", "object_name": "db1", "dry_run": True}, "does not take `dry_run`"),
])
def test_changing_an_object_refuses_what_an_action_does_not_take(stub_vendor, gui_mode, arguments, refusal):
    with pytest.raises(ToolError, match=refusal):
        _tools()["dba.change_vendor_object"](STDIO, vendor_name="stubcloud", object_type="vms", **arguments)
    assert stub_vendor.opened_with == [] and stub_vendor.gone == []


def test_each_detail_answers_an_object(stub_vendor, gui_mode):
    api_keys.store_api_key("stubcloud", "gui-key")
    read, vm = _tools()["dba.get_vendor_info"], ("stubcloud", "vms")
    assert "stubcloud" in [v["name"] for v in read("vendors", feature_set="CoreCompute")["vendors"]]
    assert read("vendors", feature_set="ManagedService") == {
        "vendors": operations.list_vendors("ManagedService", api_keys.CONTEXT_GUI)}
    assert "vms" in [t["object_type"] for t in read("object_types")["object_types"]]
    assert read("object_types", "stubcloud") == {"object_types": operations.object_support("stubcloud")}
    assert read("settings", *vm)["object_type"] == "vms"
    assert [o["name"] for o in read("objects", *vm)["objects"]] == ["db1"]
    assert read("status", *vm, "db1") == operations.object_status(*vm, "db1")


def test_an_agent_only_checks_the_settings_to_update_an_object_with(agent_keys):
    config.set_dba_allow_billed_objects(True)  # not even then
    change = functools.partial(_tools()["dba.change_vendor_object"], STDIO, "update", "stubcloud", "vms", "db1")
    assert change({"labels": {"env": "dev"}}, dry_run=True)["valid"] is True
    assert change({"name": "db9"}, dry_run=True)["valid"] is False
    with pytest.raises(ToolError, match="An agent cannot change a vendor object. Check the settings with `dry_run`"):
        change({"labels": {"env": "dev"}})
    assert tasks.list_for(general.get_client_identity(STDIO), "dba") == []


def test_the_extension_uses_its_own_keys(stub_vendor, gui_mode):
    api_keys.store_api_key("stubcloud", "mcp-key", context=api_keys.CONTEXT_MCP)
    tools = _tools()

    stored = tools["dba.set_api_key"]("stubcloud", "gui-key", "staging")
    assert stored == {
        "vendor": "stubcloud",
        "project": "staging",
        "secret": "GUI:DBA_API_KEY:stubcloud:staging",
    }
    stub_vendor.opened_with.clear()  # the vendor storing the key made to check it

    started = tools["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={"name": "db2"}, project="staging")
    ended = _ended(started)
    assert ended["status"] == "completed"
    assert ended["result"]["name"] == "db2"
    assert stub_vendor.opened_with == ["gui-key"]
    # A vendor without projects of its own labels what it deploys for one.
    assert stub_vendor.deployed[0]["labels"] == {vendor_lib.PROJECT_LABEL: "staging"}


def test_a_refusal_is_a_tool_error(stub_vendor, gui_mode):
    api_keys.store_api_key("stubcloud", "gui-key")
    tools = _tools()

    with pytest.raises(ToolError, match="Stub Cloud does not support volumes"):
        tools["dba.get_vendor_info"]("objects", "stubcloud", "volumes")
    with pytest.raises(ToolError, match="Unknown vendor 'nocloud'"):
        tools["dba.get_vendor_info"]("status", "nocloud", "vms", "db1")
    with pytest.raises(ToolError, match="Missing settings for vms: name"):
        tools["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={})

    with pytest.raises(ToolError, match="Stub Cloud cannot change name of vms once created"):
        tools["dba.change_vendor_object"](STDIO, "update", "stubcloud", "vms", "db1", {"name": "db9"})
    updated = _ended(tools["dba.change_vendor_object"](STDIO, "update", "stubcloud", "vms", "db1", {"labels": {"env": "dev"}}))
    assert updated["kind"] == "update_object"

    deleted = _ended(tools["dba.change_vendor_object"](STDIO, "delete", "stubcloud", "vms", "db1"))
    assert deleted["result"]["deleted"]["id"] == "1"
    assert deleted["result"]["result"] == {"status": "deleting"}


def test_a_task_belongs_to_the_client_that_started_it(stub_vendor, gui_mode):
    api_keys.store_api_key("stubcloud", "gui-key")
    started = _tools()["dba.change_vendor_object"](STDIO, "delete", "stubcloud", "vms", "db1")
    _ended(started)

    other = general.ClientIdentity("10.0.0.2", "session-2")
    assert [t.kind for t in tasks.list_for(general.get_client_identity(STDIO), "dba")] == ["delete_object"]
    assert tasks.list_for(other) == []
    with pytest.raises(ToolError, match="There is no task with the id"):
        tasks.get(started["task_id"], other)


def test_the_instructions_tell_an_agent_not_to_ask_for_a_key():
    instructions = server.server_instructions(["dba"])
    assert "Never ask the user for a cloud vendor's API key" in instructions
    assert "--setDbaApiKey=<vendor>" in instructions
    assert "API key" not in server.server_instructions(["db"])


# --- the connection to a MariaDB server created ------------------------------

ADDRESS = {"host": "db2.stub.example", "port": 3306}
URI = "mariadb://app%40admin@db2.stub.example:3306"


@pytest.fixture
def no_connections(clean_config):
    """No stored connections for the test; clean_config brings back those there were."""
    helpers.clear_connections()
    yield


def _stored(kind):
    return {uri: stored for (of_kind, uri), stored in helpers.backup_connections().items() if of_kind == kind}


def test_a_server_created_by_the_extension_is_stored_as_its_connection(stub_vendor, gui_mode, no_connections):
    api_keys.store_api_key("stubcloud", "gui-key")
    stub_vendor.address = ADDRESS
    ended = _ended(_tools()["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={"name": "db2"}))

    assert ended["status"] == "completed"
    assert ended["result"]["connection"] == URI
    # the password goes into the secret store, and nowhere the client could read it
    assert "s3cret-pw" not in json.dumps(ended, default=str)
    stored = _stored(config.CONNECTION_KIND_GUI)
    assert list(stored) == [URI]
    password, details = stored[URI]
    assert password == "s3cret-pw"
    assert (details.get("path"), details.get("caption")) == ("/Stub Cloud", "db2")
    # the user grants agents access to it in the extension
    assert _stored(config.CONNECTION_KIND_MCP) == {}


def test_a_server_created_for_an_agent_is_stored_in_the_mcp_list(stub_vendor, no_connections):
    api_keys.store_api_key("stubcloud", "mcp-key", context=api_keys.CONTEXT_MCP)
    stub_vendor.address = ADDRESS
    started = operations.create_object(
        "stubcloud", "vms", {"name": "db2"}, context=api_keys.CONTEXT_MCP,
        owner=tasks.owner(general.get_client_identity(STDIO)),
        on_ready=functools.partial(dba_functions.store_connection, config.CONNECTION_KIND_MCP),
    )
    assert _ended(started)["result"]["connection"] == URI
    assert config.get_connection_password(URI, config.CONNECTION_KIND_MCP) == "s3cret-pw"


def test_no_connection_for_an_object_that_is_no_server(stub_vendor, gui_mode, no_connections):
    api_keys.store_api_key("stubcloud", "gui-key")
    ended = _ended(_tools()["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={"name": "db2"}))
    assert ended["status"] == "completed" and "connection" not in ended["result"]
    assert _stored(config.CONNECTION_KIND_GUI) == {}


def test_a_connection_that_cannot_be_stored_only_warns(stub_vendor, gui_mode, no_connections):
    api_keys.store_api_key("stubcloud", "gui-key")
    stub_vendor.address = ADDRESS
    stub_vendor.credentials = vendor_lib.DbaError("HTTP 403 (error): forbidden")
    ended = _ended(_tools()["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={"name": "db2"}))

    assert ended["status"] == "completed" and "connection" not in ended["result"]
    assert "HTTP 403 (error): forbidden" in json.dumps(ended, default=str)
    assert _stored(config.CONNECTION_KIND_GUI) == {}


def test_deleting_a_server_drops_its_connections(stub_vendor, gui_mode, no_connections):
    api_keys.store_api_key("stubcloud", "gui-key")
    stub_vendor.address = {"host": "DB2.stub.example", "port": 3306}
    config.store_connection(URI, "pw", config.CONNECTION_KIND_GUI)
    # stored without the default port, it is the same server
    config.store_connection("mariadb://admin@db2.stub.example", "pw", config.CONNECTION_KIND_MCP)
    config.store_connection("mariadb://admin@db2.stub.example:3307", "pw", config.CONNECTION_KIND_MCP)
    config.store_connection("mariadb://admin@other.example:3306", "pw", config.CONNECTION_KIND_MCP)

    ended = _ended(_tools()["dba.change_vendor_object"](STDIO, "delete", "stubcloud", "vms", "db1"))

    assert ended["status"] == "completed"
    assert _stored(config.CONNECTION_KIND_GUI) == {}
    assert sorted(_stored(config.CONNECTION_KIND_MCP)) == [
        "mariadb://admin@db2.stub.example:3307", "mariadb://admin@other.example:3306",
    ]


def test_a_failed_delete_keeps_the_connections(stub_vendor, gui_mode, no_connections, monkeypatch):
    api_keys.store_api_key("stubcloud", "gui-key")
    stub_vendor.address = ADDRESS
    config.store_connection(URI, "pw", config.CONNECTION_KIND_GUI)

    def refuse(self, obj):
        raise vendor_lib.DbaError("Stub Cloud refuses")

    monkeypatch.setattr(StubVendor, "_delete_vms", refuse)
    ended = _ended(_tools()["dba.change_vendor_object"](STDIO, "delete", "stubcloud", "vms", "db1"))

    assert ended["status"] == "failed"
    assert list(_stored(config.CONNECTION_KIND_GUI)) == [URI]


# --- what an agent may create and delete --------------------------------------


@pytest.fixture
def agent_keys(stub_vendor, saved_settings):
    """An agent's key for the stub vendor, billed objects not allowed."""
    api_keys.store_api_key("stubcloud", "mcp-key", context=api_keys.CONTEXT_MCP)
    config.set_dba_allow_billed_objects(False)
    return stub_vendor


def test_an_agent_creates_and_deletes_a_free_object(agent_keys, no_connections):
    agent_keys.address = ADDRESS
    tools = _tools()

    created = _ended(tools["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={"name": "free-db"}))
    assert created["status"] == "completed"
    assert created["result"]["connection"] == URI
    assert list(_stored(config.CONNECTION_KIND_MCP)) == [URI]

    deleted = _ended(tools["dba.change_vendor_object"](STDIO, "delete", "stubcloud", "vms", "free-db"))
    assert deleted["status"] == "completed"
    assert _stored(config.CONNECTION_KIND_MCP) == {}


def test_an_agent_is_refused_a_billed_object(agent_keys):
    tools = _tools()

    with pytest.raises(ToolError, match=r"Creating the vms 'db2' as given on Stub Cloud would create or delete objects the vendor bills.*--allowDbaBilledObjects=true"):
        tools["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={"name": "db2"})
    with pytest.raises(ToolError, match=r"Deleting the vms 'db1' on Stub Cloud would create or delete objects the vendor bills.*--allowDbaBilledObjects=true"):
        tools["dba.change_vendor_object"](STDIO, "delete", "stubcloud", "vms", "db1")

    assert agent_keys.deployed == [] and agent_keys.gone == []
    assert tasks.list_for(general.get_client_identity(STDIO), "dba") == []


def test_an_agent_may_create_and_delete_billed_objects_once_allowed(agent_keys):
    config.set_dba_allow_billed_objects(True)
    tools = _tools()

    created = _ended(tools["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={"name": "db2"}))
    assert created["status"] == "completed"
    assert _ended(tools["dba.change_vendor_object"](STDIO, "delete", "stubcloud", "vms", "db1"))["status"] == "completed"
    assert agent_keys.gone == ["1"]


def test_the_extension_creates_billed_objects_without_the_switch(stub_vendor, gui_mode, saved_settings):
    api_keys.store_api_key("stubcloud", "gui-key")
    config.set_dba_allow_billed_objects(False)
    ended = _ended(_tools()["dba.change_vendor_object"](STDIO, "create", "stubcloud", "vms", settings={"name": "db2"}))
    assert ended["status"] == "completed", ended


def test_the_instructions_say_what_an_agent_may_create():
    instructions = server.server_instructions(["dba"])
    assert "--allowDbaBilledObjects=true" in instructions
    assert "MariaDB Cloud serverless" in instructions


# --- mcp setup ----------------------------------------------------------------


def test_setup_allows_billed_objects_and_takes_it_back(stub_vendor, saved_settings, capsys):
    setup_cli.apply({"allow_dba_billed_objects": "true"})
    assert "Agents may now create and delete cloud objects with fixed or larger costs" in capsys.readouterr().out
    assert config.get_dba_allow_billed_objects() is True
    assert setup_cli.configuration()["dba_allow_billed_objects"] is True

    setup_cli.apply({"allow_dba_billed_objects": "false"})
    assert "only pay-per-use cloud objects at their smallest" in capsys.readouterr().out
    assert config.get_dba_allow_billed_objects() is False
    assert setup_cli.configuration()["dba_allow_billed_objects"] is False


def test_setup_refuses_billed_objects_in_multi_tenant_mode(stub_vendor, saved_settings):
    with pytest.raises(mysqlsh.Error, match="--allowDbaBilledObjects: cloud vendor options are not available in multi-tenant"):
        setup_cli.apply({"allow_dba_billed_objects": True, "multi_tenant": True})
    assert config.get_dba_allow_billed_objects() is False


def test_setup_stores_an_mcp_key_from_the_environment(stub_vendor, monkeypatch, capsys):
    monkeypatch.setenv("STUB_TOKEN", "  env-key  ")
    setup_cli.apply(
        {"set_dba_api_key": "stubcloud", "dba_project": "prod", "dba_api_key_env": "STUB_TOKEN"}
    )

    assert "Stored the API key of stubcloud for project 'prod'" in capsys.readouterr().out
    assert api_keys.read_api_key("stubcloud", "prod", api_keys.CONTEXT_MCP) == "env-key"
    assert api_keys.read_api_key("stubcloud", "prod", api_keys.CONTEXT_GUI) is None

    assert setup_cli.configuration()["dba_api_keys"] == [{"vendor": "stubcloud", "project": "prod"}]

    setup_cli.apply({"delete_dba_api_key": "stubcloud", "dba_project": "prod"})
    assert "Deleted the API key of stubcloud for project 'prod'" in capsys.readouterr().out
    assert api_keys.list_api_keys(api_keys.CONTEXT_MCP) == []


def test_setup_stores_an_organization_with_the_key(stub_vendor, monkeypatch, capsys):
    monkeypatch.setattr(stub_vendor, "supports_organization", True)
    monkeypatch.setenv("STUB_TOKEN", "env-key")
    setup_cli.apply(
        {"set_dba_api_key": "stubcloud", "dba_organization": "org-1", "dba_api_key_env": "STUB_TOKEN"}
    )

    out = capsys.readouterr().out
    assert "Stored the API key of stubcloud for project 'default', in organization 'org-1'" in out
    assert api_keys.read_credentials("stubcloud", None, api_keys.CONTEXT_MCP)[:2] == ("env-key", "org-1")
    assert setup_cli.configuration()["dba_api_keys"] == [
        {"vendor": "stubcloud", "project": "default", "organization": "org-1"}
    ]

    setup_cli.apply({"show": True})
    assert "stubcloud, project default, organization org-1" in capsys.readouterr().out

    # the agent's vendor works in it
    _tools()["dba.get_vendor_info"]("objects", "stubcloud", "vms")
    assert [v.organization for v in operations._shared.values()] == ["org-1"]

    setup_cli.apply({"delete_dba_api_key": "stubcloud"})
    assert api_keys.read_credentials("stubcloud", None, api_keys.CONTEXT_MCP)[:2] == (None, None)


class EndpointStub(StubVendor):
    """A vendor on the user's own machines that checks keys, as Proxmox VE."""

    name = "endpointstub"
    display_name = "Endpoint Stub"
    needs_endpoint = True

    def __init__(self, api_key=None, project=None, organization=None, endpoint=None):
        super().__init__(api_key, project, organization)
        self.endpoint = endpoint

    api_key_fields = (
        {"name": "user", "caption": "the user", "secret": False, "default": None},
        {"name": "realm", "caption": "the realm", "secret": False, "default": "pam"},
        {"name": "secret", "caption": "the secret", "secret": True, "default": None},
    )

    @classmethod
    def join_api_key(cls, values):
        if values["secret"] == "short":
            from dba_plugin.dba_core.lib.general import DbaError

            raise DbaError("That is no token.")
        return f"{values['user']}@{values['realm']}={values['secret']}"

    def check_api_key(self):
        if self.api_key == "bad":
            from dba_plugin.dba_core.lib.general import DbaError

            raise DbaError("Endpoint Stub rejected the API token t1.")
        return {"token": "t1", "version": "9.3.1",
                "privileges": {"/": ["Sys.Audit"], "/pool/dba": ["VM.Allocate", "VM.Audit"]}}


@pytest.fixture
def endpoint_stub(stub_vendor, monkeypatch):
    monkeypatch.setitem(vendors._vendors, EndpointStub.name, EndpointStub)
    return EndpointStub


def test_setup_stores_an_endpoint_and_prints_what_the_api_said(endpoint_stub, monkeypatch, tmp_path, capsys):
    from dba_plugin.dba_core.tests.fixtures import TEST_CA_PEM

    ca_file = tmp_path / "pve-root-ca.pem"
    ca_file.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setenv("STUB_TOKEN", "env-key")
    setup_cli.apply({"set_dba_api_key": "endpointstub", "dba_project": "full", "dba_api_key_env": "STUB_TOKEN",
                     "dba_endpoint": "https://192.0.2.10:8006/", "dba_tls_ca_file": str(ca_file)})
    out = capsys.readouterr().out
    assert ("Stored the API key of endpointstub for project 'full', at https://192.0.2.10:8006, trusted by its "
            "CA certificate.") in out
    assert "The API took the key t1 (version 9.3.1)." in out
    assert "  /pool/dba: VM.Allocate, VM.Audit" in out
    credentials = api_keys.read_credentials("endpointstub", "full", api_keys.CONTEXT_MCP, with_endpoint=True)
    assert credentials.endpoint == {"url": "https://192.0.2.10:8006", "ca_certificate": TEST_CA_PEM.strip() + "\n"}

    setup_cli.apply({"show": True})
    assert "endpointstub, project full, at https://192.0.2.10:8006" in capsys.readouterr().out


def test_setup_stores_the_fixed_addresses_with_the_endpoint(endpoint_stub, monkeypatch, capsys):
    monkeypatch.setenv("STUB_TOKEN", "env-key")
    setup_cli.apply({"set_dba_api_key": "endpointstub", "dba_api_key_env": "STUB_TOKEN",
                     "dba_endpoint": "https://192.0.2.10:8006", "dba_address_range": "192.0.2.230-239"})
    assert "fixed addresses 192.0.2.230 to 192.0.2.239" in capsys.readouterr().out
    credentials = api_keys.read_credentials("endpointstub", None, api_keys.CONTEXT_MCP, with_endpoint=True)
    assert credentials.endpoint["addresses"] == {"first": "192.0.2.230", "last": "192.0.2.239"}


def test_setup_stores_nothing_the_api_rejects(endpoint_stub, monkeypatch):
    monkeypatch.setenv("STUB_TOKEN", "bad")
    with pytest.raises(mysqlsh.Error, match="rejected the API token t1. Nothing was stored."):
        setup_cli.apply({"set_dba_api_key": "endpointstub", "dba_api_key_env": "STUB_TOKEN",
                         "dba_endpoint": "https://192.0.2.10:8006"})
    assert api_keys.list_api_keys(api_keys.CONTEXT_MCP) == []


@pytest.mark.parametrize(
    "options, refusal",
    [
        ({"set_dba_api_key": "endpointstub"}, "runs on your own machines"),
        ({"set_dba_api_key": "endpointstub", "dba_endpoint": "http://192.0.2.10:8006"}, "must start with https"),
        ({"set_dba_api_key": "stubcloud", "dba_endpoint": "https://192.0.2.10:8006"}, "has a fixed API URL"),
        ({"set_dba_api_key": "endpointstub", "dba_tls_fingerprint": "ab" * 32}, "goes with --dbaEndpoint"),
        ({"set_dba_api_key": "endpointstub", "dba_address_range": "192.0.2.230-239"}, "goes with --dbaEndpoint"),
        ({"set_dba_api_key": "endpointstub", "dba_endpoint": "https://192.0.2.10:8006",
          "dba_address_range": "192.0.2.239-230"}, "ends before it starts"),
        ({"set_dba_api_key": "endpointstub", "dba_endpoint": "https://192.0.2.10:8006",
          "dba_tls_ca_file": "ca.pem", "dba_tls_fingerprint": "ab" * 32}, "not both"),
        ({"delete_dba_api_key": "endpointstub", "dba_endpoint": "https://192.0.2.10:8006"},
         "--dbaEndpoint only applies"),
        ({"set_dba_api_key": "endpointstub", "dba_endpoint": "https://192.0.2.10:8006",
          "dba_tls_ca_file": "/no/such/ca.pem"}, "Could not read the CA certificate file"),
    ],
)
def test_setup_refuses_an_endpoint_before_it_asks_for_the_key(endpoint_stub, monkeypatch, options, refusal):
    def read_key(options):
        raise AssertionError("the API key was asked for")

    monkeypatch.setattr(setup_cli, "_resolve_dba_api_key", read_key)
    with pytest.raises(mysqlsh.Error, match=refusal):
        setup_cli.apply(options)
    assert api_keys.list_api_keys(api_keys.CONTEXT_MCP) == []


class _Prompts:
    """Scripted answers to the setup's prompts, each recorded with whether it was hidden."""

    def __init__(self, monkeypatch, *answers, choose=None, trust=True):
        from mcp_plugin.lib import setup_dba

        self.answers, self.asked = list(answers), []
        monkeypatch.setattr(setup_dba.prompts, "ask", lambda message, options=None: self._next(message, False))
        monkeypatch.setattr(setup_dba.prompts, "password", lambda message: self._next(message, True))
        monkeypatch.setattr(setup_dba.prompts, "yes_no", lambda message, default=True: trust)
        monkeypatch.setattr(setup_dba.prompts, "select_or_cancel",
                            lambda message, choices: choices.index(choose))

    def _next(self, message, hidden):
        self.asked.append((message, hidden))
        return self.answers.pop(0)


def test_the_menu_asks_for_a_project_and_each_part_of_a_key(endpoint_stub, monkeypatch, tmp_path, capsys):
    from dba_plugin.dba_core.tests.fixtures import TEST_CA_PEM
    from mcp_plugin.lib import setup_dba

    ca_file = tmp_path / "ca.pem"
    ca_file.write_text(TEST_CA_PEM, encoding="utf-8")
    prompts = _Prompts(monkeypatch, "admin", "https://192.0.2.10:8006", str(ca_file), "192.0.2.239-230",
                       "192.0.2.230-239", "claude", "", "s3cret", choose="endpointstub")
    setup_dba.add_api_key()
    assert [hidden for _, hidden in prompts.asked] == [False, False, False, False, False, False, False, True]
    assert "project" in prompts.asked[0][0], "a second key needs a project of its own"
    assert "fixed IPv4 addresses" in prompts.asked[3][0] and prompts.asked[4][0] == prompts.asked[3][0]
    assert "the realm (default: pam)" in prompts.asked[6][0]
    assert api_keys.read_api_key("endpointstub", "admin", api_keys.CONTEXT_MCP) == "claude@pam=s3cret"
    out = capsys.readouterr().out
    assert "ends before it starts" in out  # and was asked again
    assert "Stored the API key of endpointstub for project 'admin'" in out
    credentials = api_keys.read_credentials("endpointstub", "admin", api_keys.CONTEXT_MCP, with_endpoint=True)
    assert credentials.endpoint["addresses"] == {"first": "192.0.2.230", "last": "192.0.2.239"}

    setup_dba.print_vendors()
    assert "Deployment vendors:\n  1. endpointstub, project admin, at https://192.0.2.10:8006" in (
        capsys.readouterr().out)


def test_the_menu_stores_nothing_for_parts_that_make_no_key(endpoint_stub, monkeypatch, tmp_path, capsys):
    from dba_plugin.dba_core.tests.fixtures import TEST_CA_PEM
    from mcp_plugin.lib import setup_dba

    ca_file = tmp_path / "ca.pem"
    ca_file.write_text(TEST_CA_PEM, encoding="utf-8")
    _Prompts(monkeypatch, "", "https://192.0.2.10:8006", str(ca_file), "", "claude", "pve", "short",
             choose="endpointstub")
    setup_dba.add_api_key()
    assert "That is no token. Nothing was stored." in capsys.readouterr().out
    # a part left empty that has no default ends it too
    _Prompts(monkeypatch, "", "https://192.0.2.10:8006", str(ca_file), "", "", choose="endpointstub")
    setup_dba.add_api_key()
    assert "No API key entered. Nothing was stored." in capsys.readouterr().out
    assert api_keys.list_api_keys(api_keys.CONTEXT_MCP) == []
    setup_dba.print_vendors()
    assert "No deployment vendors set up yet." in capsys.readouterr().out


def test_the_menu_asks_every_vendor_for_a_project(stub_vendor, monkeypatch):
    from mcp_plugin.lib import setup_dba

    prompts = _Prompts(monkeypatch, "prod", "one-key", choose="stubcloud")
    setup_dba.add_api_key()
    assert "project" in prompts.asked[0][0] and prompts.asked[1][1] is True
    assert api_keys.read_api_key("stubcloud", "prod", api_keys.CONTEXT_MCP) == "one-key"


def test_the_command_line_prompt_asks_for_the_parts_too(endpoint_stub, monkeypatch):
    prompts = _Prompts(monkeypatch, "claude", "pve", "s3cret")
    monkeypatch.setattr(setup_cli.prompts, "shell", lambda: SimpleNamespace(options=SimpleNamespace(useWizards=True)))
    assert setup_cli._resolve_dba_api_key({"set_dba_api_key": "endpointstub"}) == "claude@pve=s3cret"
    assert [hidden for _, hidden in prompts.asked] == [False, False, True]


def test_the_extension_stores_an_endpoint_with_its_key(endpoint_stub, gui_mode):
    from dba_plugin.dba_core.tests.fixtures import TEST_CA_PEM

    stored = _tools()["dba.set_api_key"]("endpointstub", "gui-key", None, None, "https://192.0.2.10:8006",
                                         TEST_CA_PEM)
    assert stored["endpoint"] == "https://192.0.2.10:8006, trusted by its CA certificate"
    assert stored["checked"]["token"] == "t1"
    listed = next(v for v in _tools()["dba.get_vendor_info"]()["vendors"] if v["name"] == "endpointstub")
    assert listed["api_key_endpoints"] == {"default": "https://192.0.2.10:8006"}


def test_the_extension_stores_an_organization_with_its_key(stub_vendor, gui_mode, monkeypatch):
    monkeypatch.setattr(stub_vendor, "supports_organization", True)
    stored = _tools()["dba.set_api_key"]("stubcloud", "gui-key", None, "org-1")
    assert stored["organization"] == "org-1"
    assert api_keys.read_credentials("stubcloud")[:2] == ("gui-key", "org-1")


@pytest.mark.parametrize(
    "options, refusal",
    [
        ({"set_dba_api_key": "nocloud", "dba_organization": "o"}, "Unknown vendor 'nocloud'"),
        ({"set_dba_api_key": "stubcloud", "dba_organization": "o"}, "Stub Cloud has no organizations"),
        ({"set_dba_api_key": "stubcloud", "dba_project": "a:b"}, "cannot contain ':'"),
    ],
)
def test_setup_refuses_a_vendor_before_it_asks_for_the_key(
    stub_vendor, saved_settings, monkeypatch, tmp_path, options, refusal
):
    """Neither the key is read (stdin, a prompt) nor an action of the same
    call run before the vendor and organization are refused."""

    def read_key(options):
        raise AssertionError("the API key was asked for")

    monkeypatch.setattr(setup_cli, "_resolve_dba_api_key", read_key)
    before = config.get_allowed_paths()
    with pytest.raises(mysqlsh.Error, match=refusal):
        setup_cli.apply({**options, "add_paths": str(tmp_path)})
    assert config.get_allowed_paths() == before
    assert api_keys.list_api_keys(api_keys.CONTEXT_MCP) == []


@pytest.mark.parametrize(
    "options, refusal",
    [
        ({"set_dba_api_key": "nocloud", "dba_api_key_env": "STUB_TOKEN"}, "Unknown vendor 'nocloud'"),
        ({"set_dba_api_key": "stubcloud", "dba_api_key_env": "UNSET_TOKEN"}, "'UNSET_TOKEN', which is not set"),
        ({"set_dba_api_key": "stubcloud", "dba_api_key_env": "STUB_TOKEN", "dba_api_key_stdin": True}, "at most"),
        ({"dba_api_key_env": "STUB_TOKEN"}, "only applies to --setDbaApiKey"),
        ({"add_paths": "/tmp", "dba_project": "x"}, "--dbaProject only applies"),
        ({"delete_dba_api_key": "stubcloud", "dba_organization": "o"}, "--dbaOrganization only applies"),
        (
            {"set_dba_api_key": "stubcloud", "dba_api_key_env": "STUB_TOKEN", "dba_organization": "o"},
            "Stub Cloud has no organizations",
        ),
        ({"set_dba_api_key": "stubcloud", "non_interactive": True}, "cannot prompt"),
        (
            {"set_dba_api_key": "stubcloud", "dba_api_key_stdin": True, "add_connection": "a@b", "password_stdin": True},
            "cannot both read stdin",
        ),
        ({"set_dba_api_key": "stubcloud", "dba_api_key_env": "STUB_TOKEN", "multi_tenant": True}, "multi-tenant"),
    ],
)
def test_setup_refuses_what_it_cannot_honour(stub_vendor, monkeypatch, options, refusal):
    monkeypatch.setenv("STUB_TOKEN", "env-key")
    monkeypatch.delenv("UNSET_TOKEN", raising=False)
    with pytest.raises(mysqlsh.Error, match=refusal):
        setup_cli.apply(options)
    assert api_keys.list_api_keys(api_keys.CONTEXT_MCP) == []


# --- The topology tools ----------------------------------------------------------------


def _call(tools, tool_name, /, **arguments):
    """Calls an async topology tool as a stdio client would."""
    import asyncio

    return asyncio.run(tools[tool_name](STDIO, **arguments))


def test_the_extension_creates_and_reads_a_topology(stub_vendor, gui_mode, tmp_path):
    tools = _tools()
    created = _call(tools, "dba.edit_topology", action="create", topology_path=str(tmp_path), name="shop",
                    version="11.8")
    assert created["path"] == str(tmp_path / "shop.topology.json") and created["written"] is True
    read = _call(tools, "dba.get_topology", topology_path=created["path"])
    assert read["hash"] == created["hash"]
    edited = _call(tools, "dba.edit_topology", action="edit", topology_path=created["path"],
                   base_hash=read["hash"], edits=[{"op": "set_group", "group": "db", "count": 5}])
    assert edited["document"]["design"]["groups"]["db"]["count"] == 5
    assert _call(tools, "dba.get_deployment", topology_path=created["path"], target="local")["state"] == (
        "not_deployed")
    assert "switchover" in _call(tools, "dba.get_topology", detail="options")["actions"]


def test_an_agent_needs_an_allowed_path_for_a_topology(stub_vendor, clean_config, tmp_path, allowed_temp_dir):
    tools = _tools()
    with pytest.raises(ToolError, match="not in the MCP server's list of allowed paths|not allowed"):
        _call(tools, "dba.edit_topology", action="create", topology_path=str(tmp_path), name="shop",
              version="11.8")
    created = _call(tools, "dba.edit_topology", action="create", topology_path=allowed_temp_dir, name="shop",
                    version="11.8")
    assert created["written"] is True


def test_a_topology_refusal_is_a_tool_error(stub_vendor, gui_mode, tmp_path):
    with pytest.raises(ToolError, match="`explode` is no action"):
        _call(_tools(), "dba.run_action", action="explode", topology_path=str(tmp_path / "x.topology.json"),
              target="local")


@pytest.fixture
def package_settings(monkeypatch, tmp_path):
    """The package repository's settings and default folder, the test's own."""
    from dba_plugin.dba_core.lib.packages import settings

    monkeypatch.setattr(settings, "_path", lambda: str(tmp_path / "packages.json"))
    monkeypatch.setattr(settings, "default_folder", lambda: str(tmp_path / "own"))
    return settings


def test_an_agent_adds_and_copies_packages_in_allowed_paths_only(
    stub_vendor, clean_config, package_settings, tmp_path, allowed_temp_dir
):
    tools = _tools()
    name = "mariadb-11.8.10-linux.tar.gz"
    options = {"product": "mariadb-server", "version": "11.8.10", "platform": "linux-x64"}
    for folder in (str(tmp_path), allowed_temp_dir):
        with open(f"{folder}/{name}", "wb") as f:
            f.write(b"a server")
    refused = "not in the MCP server's list of allowed paths|not allowed"
    with pytest.raises(ToolError, match=refused):
        _call(tools, "dba.run_action", action="add_packages",
              options={**options, "files": [f"{allowed_temp_dir}/{name}", f"{tmp_path}/{name}"]})
    task = _call(tools, "dba.run_action", action="add_packages",
                 options={**options, "files": [f"{allowed_temp_dir}/{name}"]})
    deadline = time.monotonic() + 20
    while not (listed := _call(tools, "dba.get_topology", detail="packages"))["packages"]:
        assert time.monotonic() < deadline, task
        time.sleep(0.05)
    assert listed["packages"][0]["version"] == "11.8.10"
    with pytest.raises(ToolError, match=refused):
        _call(tools, "dba.run_action", action="copy_packages", options={"to": str(tmp_path / "disk")})
    assert not (tmp_path / "disk").exists()


def test_setup_sets_the_package_repository_one_setting_at_a_time(stub_vendor, package_settings, tmp_path, capsys):
    share = tmp_path / "share"
    share.mkdir()
    setup_cli.apply({"set_dba_package_repository": str(share), "dba_package_downloads": "false"})
    assert f"Package repository: {share}, downloads off" in capsys.readouterr().out
    setup_cli.apply({"dba_package_require_checksums": True})
    setup_cli.apply({"dba_package_downloads": False})
    assert setup_cli.configuration()["dba_package_repository"] == {
        "location": str(share), "downloads": False, "require_checksums": True}
    setup_cli.apply({"set_dba_package_repository": ""})
    assert setup_cli.configuration()["dba_package_repository"]["location"] == str(tmp_path / "own")
    with pytest.raises(mysqlsh.Error, match="Nothing was changed"):
        setup_cli.apply({"set_dba_package_repository": str(tmp_path / "unmounted")})


@pytest.fixture
def deployed_shop(allowed_temp_dir):
    """A topology whose target test has a deployment record on this machine."""
    from dba_plugin.dba_core.lib import deployments, store

    path = deployments.edit_topology("create", allowed_temp_dir, name="shop", version="11.8")["path"]
    deployments.edit_topology("edit", path, base_hash=deployments.get_topology(path)["hash"], edits=[
        {"op": "add_target", "target": "test", "vendor": "hetzner"}])
    files = store.FileStore()
    # the id the file holds for the target since it was added
    deployment_id = deployments.get_topology(path)["document"]["deployments"]["test"]["deployment_id"]
    files.put_record(deployment_id, {"topology": "shop", "target": "test", "vendor": "hetzner",
                                     "project": "shop-test", "design_revision": "x", "topology_path": path})
    try:
        yield path
    finally:
        files.delete_record(deployment_id)


def test_an_agents_delete_is_put_to_the_user(stub_vendor, clean_config, deployed_shop, monkeypatch):
    asked = []

    async def confirm(ctx, message, field, description):
        asked.append(message)
        return False

    monkeypatch.setattr(general, "confirm", confirm)
    with pytest.raises(ToolError, match="The user did not confirm it"):
        _call(_tools(), "dba.run_action", action="delete", topology_path=deployed_shop, target="test",
              confirm="shop/test", options={"confirm_project": "shop-test"})
    assert asked == ["An agent asks to delete `shop/test` and everything in it. Allow it?"]


def test_on_2026_07_28_an_agents_delete_is_put_to_the_user_in_the_calls_result(stub_vendor, clean_config,
                                                                                deployed_shop, monkeypatch):
    """The question is asked on a worker thread, deep in the plugin, before
    anything is deleted: it is the call's result, and the next round - the
    same call, with the user's answer - goes on, or is refused."""
    import asyncio

    from dba_plugin.dba_core.lib import deployments
    from mcp.types import InputRequiredResult

    from dba_plugin.dba_core.lib.general import DbaError

    def delete(ctx):
        return asyncio.run(_tools()["dba.run_action"](
            ctx, action="delete", topology_path=deployed_shop, target="test", confirm="shop/test",
            options={"confirm_project": "shop-test"}))

    def past_the_question(*args, **kwargs):
        raise DbaError("the delete goes on")

    monkeypatch.setattr(deployments, "_open_vendor", past_the_question)
    asked = delete(helpers.modern_context())
    assert isinstance(asked, InputRequiredResult)
    (request,) = asked.input_requests.values()
    assert request.params.message == "An agent asks to delete `shop/test` and everything in it. Allow it?"
    with pytest.raises(ToolError, match="The user did not confirm it"):
        delete(helpers.answered(asked, "decline"))
    with pytest.raises(ToolError, match="the delete goes on"):
        delete(helpers.answered(asked, allow=True))


def test_the_deployment_tools_use_the_agents_keys_and_own_their_tasks(stub_vendor, clean_config, deployed_shop,
                                                                      monkeypatch):
    from dba_plugin.dba_core.lib import deployments

    seen = {}

    def stub(name):
        def call(*args, **kwargs):
            seen[name] = kwargs
            return {"task_id": "t", "status": "running"}
        return call

    for name in ("run_action", "get_deployment"):
        monkeypatch.setattr(deployments, name, stub(name))
    tools = _tools()
    _call(tools, "dba.run_action", action="deploy", topology_path=deployed_shop, target="test")
    _call(tools, "dba.get_deployment", topology_path=deployed_shop, target="test")
    assert {name: kwargs["context"] for name, kwargs in seen.items()} == {
        "run_action": api_keys.CONTEXT_MCP, "get_deployment": api_keys.CONTEXT_MCP}
    assert seen["run_action"]["owner"] is not None


def test_a_deployment_named_by_id_is_authorized_by_its_project_file(stub_vendor, clean_config, deployed_shop):
    from dba_plugin.dba_core.lib import deployments
    from dba_plugin.dba_core.lib.topology import document as doc_lib

    deployment_id = deployments.get_topology(deployed_shop)["targets"]["test"]["deployment_id"]
    tools = _tools()
    for named in (deployment_id, doc_lib.deployment_label(deployment_id)):
        assert _call(tools, "dba.get_deployment", deployment_id=named, detail="history")["name"] == "shop/test"
    config.set_allowed_paths([])
    for named in (deployment_id, doc_lib.deployment_label(deployment_id)):
        with pytest.raises(ToolError, match="not in the MCP server's list of allowed paths|not allowed"):
            _call(tools, "dba.get_deployment", deployment_id=named, detail="history")


# --- S3 targets of backups ----------------------------------------------------------------------


def test_setup_stores_lists_and_deletes_an_s3_target(stub_vendor, monkeypatch, capsys):
    from dba_plugin.dba_core.lib import s3_targets

    monkeypatch.setenv("S3_SECRET", "  the-secret  ")
    setup_cli.apply({"set_dba_s3_target": "nightly", "dba_s3_bucket": "shop-backups", "dba_s3_access_key_id": "AKIA1",
                     "dba_endpoint": "https://s3.lan:9000", "dba_api_key_env": "S3_SECRET"})
    assert ("Stored the S3 target nightly: bucket shop-backups in us-east-1 at https://s3.lan:9000, access key id "
            "AKIA1.") in capsys.readouterr().out
    assert s3_targets.read_target("nightly", api_keys.CONTEXT_MCP)["secret_access_key"] == "the-secret"
    assert s3_targets.list_targets(api_keys.CONTEXT_GUI) == []
    assert setup_cli.configuration()["dba_s3_targets"] == [
        {"name": "nightly", "bucket": "shop-backups", "region": "us-east-1", "endpoint": "https://s3.lan:9000",
         "access_key_id": "AKIA1"}]
    assert "the-secret" not in str(setup_cli.configuration())

    setup_cli.apply({"delete_dba_s3_target": "nightly"})
    assert "Deleted the S3 target nightly." in capsys.readouterr().out
    assert s3_targets.list_targets(api_keys.CONTEXT_MCP) == []


@pytest.mark.parametrize(
    "options, refusal",
    [
        ({"set_dba_s3_target": "nightly", "dba_s3_access_key_id": "AKIA1"}, "needs --dbaS3Bucket"),
        ({"set_dba_s3_target": "nightly", "dba_s3_bucket": "shop-backups"}, "needs --dbaS3AccessKeyId"),
        ({"set_dba_s3_target": "nightly", "dba_s3_bucket": "Bad_Bucket", "dba_s3_access_key_id": "AKIA1"},
         "is no S3 bucket name"),
        ({"set_dba_s3_target": "nightly", "dba_s3_bucket": "shop-backups", "dba_s3_access_key_id": "AKIA1",
          "dba_endpoint": "ftp://s3.lan"}, "is no S3 endpoint"),
        ({"set_dba_s3_target": "a:b", "dba_s3_bucket": "shop-backups", "dba_s3_access_key_id": "AKIA1"},
         "An S3 target's name is"),
        ({"dba_s3_bucket": "shop-backups"}, "only applies to --setDbaS3Target"),
        ({"set_dba_s3_target": "nightly", "set_dba_api_key": "stubcloud"}, "not both"),
        ({"set_dba_s3_target": "nightly", "dba_s3_bucket": "shop-backups", "dba_s3_access_key_id": "AKIA1",
          "dba_organization": "o"}, "--dbaOrganization only applies to --setDbaApiKey"),
        ({"set_dba_s3_target": "nightly", "dba_s3_bucket": "shop-backups", "dba_s3_access_key_id": "AKIA1",
          "multi_tenant": True}, "multi-tenant"),
    ],
)
def test_setup_refuses_an_s3_target_before_it_asks_for_the_secret(
    stub_vendor, saved_settings, monkeypatch, tmp_path, options, refusal
):
    from dba_plugin.dba_core.lib import s3_targets

    def read_secret(options):
        raise AssertionError("the secret was asked for")

    monkeypatch.setattr(setup_cli, "_resolve_dba_api_key", read_secret)
    before = config.get_allowed_paths()
    with pytest.raises(mysqlsh.Error, match=refusal):
        setup_cli.apply({**options, "add_paths": str(tmp_path)})
    assert config.get_allowed_paths() == before
    assert s3_targets.list_targets(api_keys.CONTEXT_MCP) == []


def test_setup_asks_for_the_secret_of_an_s3_target(stub_vendor, monkeypatch):
    from mcp_plugin.lib import setup_dba

    monkeypatch.setattr(setup_dba.prompts, "password", lambda message: f"typed for: {message}")
    monkeypatch.setattr(setup_cli.prompts, "shell", lambda: SimpleNamespace(options=SimpleNamespace(useWizards=True)))
    secret = setup_cli._resolve_dba_api_key({"set_dba_s3_target": "nightly"})
    assert secret == "typed for: Enter the secret access key of the S3 target nightly: "
