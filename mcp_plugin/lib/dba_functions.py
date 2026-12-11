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

"""MCP tools for the dba plugin: MariaDB deployments on cloud vendors.

Thin wrappers around ``dba_plugin.dba_core.lib.operations``, registered only where the
dba plugin is installed. What a client gets depends on who it is:

* With ``--gui`` (the MariaDB VS Code extension) every tool, working with the
  GUI API keys: storing a key, creating, updating and deleting included.
  Creating, updating and deleting start a background task of the client and
  return its id;
  ``task.get`` follows it (see :mod:`mcp_plugin.lib.task_functions`).
* Otherwise (an agent) only the tools that read: vendors, object types,
  offerings, the settings to create objects with and their validation,
  deployed objects and their status, with the MCP API keys that
  ``mcp setup --setDbaApiKey`` stores. An agent can neither store a key nor
  create, update or delete anything that costs money or holds data.

A MariaDB server created - a MariaDB Cloud service - becomes a configured
connection once it is ready, so that ``db.connect`` opens it at once: its
password goes from the vendor straight into the secret store, and the task's
result names only the connection's URI. It is stored for the client that
created it - an agent's in the shared MCP list, the extension's in its own,
where the user may grant agents access - and filed in a folder named after
the vendor. Deleting the server drops every connection to it, once it is gone.

A multi-tenant server does not serve this group (see
``general.MULTI_TENANT_FUNCTION_GROUPS``): the keys are the server's, not a
user's, so every user would reach the same vendor accounts.
"""

# cSpell:ignore mysqlsh MariaDB

import urllib.parse
from typing import Optional, Union

from mcp_plugin.lib import config, general, tasks
from mcp_plugin.lib.tool_registrar import tool_error, tool_registrar


def _connection_uri(user: str, address: dict) -> str:
    """The URI of a connection to a created server's account."""
    return (
        f"{config.DEFAULT_CONNECTION_SCHEME}://{urllib.parse.quote(str(user), safe='')}"
        f"@{address['host']}:{address['port']}"
    )


def store_connection(kind: str):
    """A create task's ``on_ready``: stores the connection to the server created, of the kind given.

    The password goes from the vendor into the secret store and nowhere
    else; the task's result gets the URI as ``connection``. Nothing for an
    object that is no MariaDB server, or whose vendor gives no account.
    """

    def on_ready(vendor, object_type, obj) -> Optional[dict]:
        address = vendor.connection_address(object_type, obj)
        credentials = address and vendor.connection_credentials(object_type, obj)
        if not credentials:
            return None
        uri = _connection_uri(credentials["user"], address)
        config.store_connection(
            uri, credentials["password"], kind, path=f"/{vendor.display_name}", caption=obj.get("name")
        )
        config.drop_superseded_spellings(uri, kind)
        return {"connection": uri}

    return on_ready


def drop_connections(vendor, object_type, obj) -> None:
    """A delete task's ``on_deleted``: drops every stored connection to the server deleted, of any kind."""
    address = vendor.connection_address(object_type, obj)
    if not address:
        return
    host, port = str(address["host"]).lower(), int(address["port"])
    for kind in config.SUPPORTED_CONNECTION_KINDS:
        for uri in config.list_stored_connection_uris(kind):
            parsed = config.parse_connection_uri(uri) or {}
            if str(parsed.get("host") or "").lower() == host and int(parsed.get("port") or 0) == port:
                config.delete_connection(uri, kind)


def register_dba_tools(server, function_groups=()) -> None:
    """Registers the dba tools on the given server, if the dba plugin is there.

    Args:
        server: The MCPServer instance to register the tools on.
        function_groups (list): All function groups being served.

    Returns:
        None
    """
    try:
        from dba_plugin.dba_core.lib import api_keys, operations
        from dba_plugin.dba_core.lib.general import DbaError
    except ImportError:
        general.log_event("dba tools not registered: the dba plugin is not installed")
        return

    gui = general.is_gui_mode()
    context = api_keys.CONTEXT_GUI if gui else api_keys.CONTEXT_MCP
    tool = tool_registrar(server)

    def _run(call):
        try:
            return call()
        except DbaError as e:
            raise tool_error(str(e)) from e

    @tool(name="dba.list_vendors", read_only=True)
    def list_vendors(feature_set: Optional[str] = None) -> list:
        """Lists the cloud vendors MariaDB can be deployed on.

        Args:
            feature_set: Only vendors implementing this feature set:
                ManagedService (managed MariaDB services) or CoreCompute
                (VMs and infrastructure to run MariaDB Server or Galera on).

        Returns:
            One object per vendor: name, display_name, feature_sets,
            object_types and api_key_projects (projects an API key is
            stored for; a vendor without one cannot be used yet).
        """
        return _run(lambda: operations.list_vendors(feature_set, context))

    @tool(name="dba.list_vendor_object_support", read_only=True)
    def list_vendor_object_support(vendor_name: Optional[str] = None) -> list:
        """Lists the standardized object types, such as vms or volumes.

        Args:
            vendor_name: A vendor from dba.list_vendors. Without it, every
                type with its description, feature set, settings to create objects with
                and the vendors supporting it.

        Returns:
            For a vendor, the types it supports and the operations on each.
        """
        return _run(lambda: operations.object_support(vendor_name))

    @tool(name="dba.get_vendor_object_info", read_only=True)
    def get_vendor_object_info(
        vendor_name: str, object_type: str, project: Optional[str] = None
    ) -> dict:
        """Returns what of an object type a vendor offers to create.

        For vms the sizes (architecture, cores, RAM, disk, included traffic,
        prices), locations and images; for managed_mariadb_services sizes,
        versions, topologies and locations.

        Args:
            vendor_name: The vendor.
            object_type: The standardized object type.
            project: The project whose API key to use.
        """
        return _run(
            lambda: operations.object_info(vendor_name, object_type, project, context)
        )

    @tool(name="dba.get_vendor_object_settings_info", read_only=True)
    def get_vendor_object_settings_info(
        vendor_name: str, object_type: str, project: Optional[str] = None
    ) -> dict:
        """Returns the settings to create an object type with at a vendor, described for a dialog.

        Every setting the vendor takes, its own included, with its position,
        group (section), caption, description, type, required, default,
        range and form, is_updatable (changeable once deployed), and the
        values to choose from: what the vendor offers (sizes with resources
        and prices per location, locations, images) and what is deployed
        (networks, SSH keys, VMs), with the filter rules saying which apply
        with the other settings chosen.

        Args:
            vendor_name: The vendor.
            object_type: The standardized object type, e.g. vms.
            project: The project whose API key to use.

        Returns:
            vendor, display_name, object_type, groups (the sections, in
            order) and settings (by key; order them by position).
        """
        return _run(
            lambda: operations.settings_info(vendor_name, object_type, project, context)
        )

    @tool(name="dba.validate_vendor_object_settings", read_only=True)
    def validate_vendor_object_settings(
        vendor_name: str,
        object_type: str,
        settings: dict,
        project: Optional[str] = None,
        object_name: Optional[str] = None,
    ) -> dict:
        """Checks the settings to create an object with, or to change one with, without changing anything.

        What creating - or updating - an object checks before its task
        starts, and whether the sizes, locations, images and versions named
        are offered together and the objects named are deployed.

        Args:
            vendor_name: The vendor.
            object_type: The standardized object type.
            settings: The settings, as dba.create_vendor_object takes them;
                with object_name, only those to change.
            project: The project to create it in, or that the object is in.
            object_name: The name or id of the object to change, to check
                settings to update it with; omitted to check settings to
                create one with.

        Returns:
            valid, errors and warnings: each problem a message and the keys
            of the settings it is about.
        """
        return _run(
            lambda: operations.validate_settings(
                vendor_name, object_type, settings, project, context, object_name
            )
        )

    @tool(name="dba.list_vendor_objects", read_only=True)
    def list_vendor_objects(
        vendor_name: str,
        object_type: str,
        tags: Union[dict, list, str, None] = None,
        project: Optional[str] = None,
    ) -> list:
        """Lists the deployed objects of a type at a vendor.

        Args:
            vendor_name: The vendor.
            object_type: The standardized object type.
            tags: Only objects with these tags: {"key": "value"},
                ["key=value", "key"] or "key=value,key". A key alone matches
                any value.
            project: The project to list.

        Returns:
            One object each: object_type, id, name, status, location,
            labels, created, vendor_type and properties.
        """
        return _run(
            lambda: operations.list_objects(vendor_name, object_type, tags, project, context)
        )

    @tool(name="dba.get_vendor_object_status", read_only=True)
    def get_vendor_object_status(
        vendor_name: str, object_type: str, object_name: str, project: Optional[str] = None
    ) -> dict:
        """Returns the current status of one deployed object.

        Args:
            vendor_name: The vendor.
            object_type: The standardized object type.
            object_name: The object's name or id.
            project: The project it belongs to.
        """
        return _run(
            lambda: operations.object_status(
                vendor_name, object_type, object_name, project, context
            )
        )

    if not gui:
        return

    @tool(name="dba.set_api_key")
    def set_api_key(vendor_name: str, key: str, project: Optional[str] = None) -> dict:
        """Stores a vendor's REST API key in the shell's secret store.

        Replaces the key stored before for that vendor and project.

        Args:
            vendor_name: The vendor.
            key: The API key.
            project: The project the key is for; the default one if omitted.

        Returns:
            The vendor, project and secret store key. Never the API key.
        """
        return _run(lambda: operations.set_api_key(vendor_name, key, project, context))

    from mcp.server.mcpserver import Context

    @tool(name="dba.create_vendor_object", starts_tasks=True)
    def create_vendor_object(
        ctx: Context,
        vendor_name: str,
        object_type: str,
        settings: dict,
        project: Optional[str] = None,
    ) -> dict:
        """Starts creating an object, such as a VM, at a vendor, as a background task.

        Args:
            vendor_name: The vendor.
            object_type: The standardized object type.
            settings: The object's settings, as listed by
                dba.list_vendor_object_support; always name, and optionally
                labels and vendor_settings (merged into the vendor's own
                request as is).
            project: The project to create it in.

        Returns:
            The task_id and status of the task. Follow it with task.get: it
            reports the vendor's status of the object as it changes, and
            ends once the object is ready to use, with the object as its
            result. For a MariaDB server, such as a MariaDB Cloud service,
            the result's connection is the URI of the connection stored for
            it, which db.connect opens; its password is never shown.
            Cancelling it with task.cancel stops the waiting, not the
            vendor.
        """
        owner = tasks.owner(general.get_client_identity(ctx))
        return _run(
            lambda: operations.create_object(
                vendor_name, object_type, settings, project, context, owner,
                on_ready=store_connection(config.CONNECTION_KIND_GUI if gui else config.CONNECTION_KIND_MCP),
            )
        )

    @tool(name="dba.update_vendor_object", starts_tasks=True)
    def update_vendor_object(
        ctx: Context,
        vendor_name: str,
        object_type: str,
        object_name: str,
        settings: dict,
        project: Optional[str] = None,
    ) -> dict:
        """Starts changing an object, such as a VM, at a vendor, as a background task.

        Args:
            vendor_name: The vendor.
            object_type: The standardized object type.
            object_name: The object's name or id.
            settings: Only the settings to change, with their new values; each
                one dba.get_vendor_object_settings_info marks is_updatable.
                labels replace the object's labels.
            project: The project it belongs to.

        Returns:
            The task_id and status of the task. Follow it with task.get: it
            ends once the object is ready again, with the object as its
            result.
        """
        owner = tasks.owner(general.get_client_identity(ctx))
        return _run(
            lambda: operations.update_object(
                vendor_name, object_type, object_name, settings, project, context, owner
            )
        )

    @tool(name="dba.delete_vendor_object", starts_tasks=True)
    def delete_vendor_object(
        ctx: Context,
        vendor_name: str,
        object_type: str,
        object_name: str,
        project: Optional[str] = None,
    ) -> dict:
        """Starts deleting an object, such as a VM, at a vendor, as a background task.

        Args:
            vendor_name: The vendor.
            object_type: The standardized object type.
            object_name: The object's name or id.
            project: The project it belongs to.

        Returns:
            The task_id and status of the task. Follow it with task.get: it
            ends once the vendor no longer lists the object, with the object
            as it was and what the vendor reported as its result. Deleting a
            VM keeps the volumes attached to it. Deleting a MariaDB server,
            such as a MariaDB Cloud service, drops the connections stored
            for it once it is gone.
        """
        owner = tasks.owner(general.get_client_identity(ctx))
        return _run(
            lambda: operations.delete_object(
                vendor_name, object_type, object_name, project, context, owner,
                on_deleted=drop_connections,
            )
        )
