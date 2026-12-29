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
  GUI API keys: storing a key, creating, updating and deleting included; and,
  for one release, the vendor tools' former names.
* Otherwise (an agent) ``dba.get_vendor_info``, which reads, and
  ``dba.change_vendor_object``, which creates and deletes, with the
  MCP API keys that ``mcp setup --setDbaApiKey`` stores. An agent creates and
  deletes only objects that are pay-per-use at their smallest
  (``Vendor.is_free_to_create``, ``Vendor.is_free``), such as a MariaDB Cloud
  serverless service, unless the user allowed ones with fixed or larger costs
  with ``mcp setup --allowDbaBilledObjects=true``. It can neither store a key
  nor change an object, only check the settings to change one with.

Creating, updating and deleting start a background task of the client and
return its id; ``task.get`` follows it (see
:mod:`mcp_plugin.lib.task_functions`).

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

import contextlib
import functools
import urllib.parse
from typing import Optional, Union

from mcp_plugin.lib import config, general, tasks
from mcp_plugin.lib.tool_registrar import tool_error, tool_registrar


# What an agent refused a billed object is told: the user's switch, not the agent's.
BILLED_HINT = (
    "The user can let agents create and delete objects with fixed or larger costs with "
    "`mariadb-shell -- mcp setup --allowDbaBilledObjects=true`; do not run it yourself."
)


def store_connection(kind: str, vendor, object_type: str, obj: dict) -> Optional[dict]:
    """A create task's ``on_ready`` (bound to a kind): stores the connection to the server created.

    The password goes from the vendor into the secret store and nowhere
    else; the task's result gets the URI as ``connection``. Nothing for an
    object that is no MariaDB server, or whose vendor gives no account.
    """
    from mcp_plugin.lib import db_functions

    address = vendor.connection_address(object_type, obj)
    if not address:
        return None
    credentials = vendor.connection_credentials(object_type, obj)
    if not credentials:
        return None
    # spelled as it normalizes, so that the key stored is the one every lookup resolves to
    uri = config.normalize_connection_uri(
        f"{config.DEFAULT_CONNECTION_SCHEME}://{urllib.parse.quote(str(credentials['user']), safe='')}"
        f"@{address['host']}:{address['port']}"
    )
    if uri is None:
        return None
    config.store_connection(
        uri, credentials["password"], kind, path=f"/{vendor.display_name}", caption=obj.get("name")
    )
    for superseded in config.drop_superseded_spellings(uri, kind):
        db_functions._drop_connections_on(superseded, kind)
    return {"connection": uri}


def drop_connections(vendor, object_type: str, obj: dict) -> None:
    """A delete task's ``on_deleted``: drops every stored connection to the server deleted, of any kind,
    and ends the sessions open on them, as ``db.delete_connection`` does."""
    from mcp_plugin.lib import db_functions

    address = vendor.connection_address(object_type, obj)
    if not address:
        return
    host, port = str(address["host"]).lower(), int(address["port"])
    for kind in config.SUPPORTED_CONNECTION_KINDS:
        for uri in config.list_stored_connection_uris(kind):
            # normalized first: a stored URI may leave out the default port
            parsed = config.parse_connection_uri(config.normalize_connection_uri(uri)) or {}
            if str(parsed.get("host") or "").lower() == host and int(parsed.get("port") or 0) == port:
                # one that cannot be deleted - gone meanwhile - must not keep the others
                with contextlib.suppress(Exception):
                    config.delete_connection(uri, kind)
                db_functions._drop_connections_on(uri, kind)


# What each detail of dba.get_vendor_info needs, and what it takes besides.
_INFO_DETAILS = {
    "vendors": ((), ("feature_set",)),
    "object_types": ((), ("vendor_name",)),
    "offers": (("vendor_name", "object_type"), ("project",)),
    "settings": (("vendor_name", "object_type"), ("project",)),
    "objects": (("vendor_name", "object_type"), ("project", "tags")),
    "status": (("vendor_name", "object_type", "object_name"), ("project",)),
}
# The same for each action of dba.change_vendor_object, of what not every action takes.
_CHANGE_ACTIONS = {
    "create": (("settings",), ("dry_run",)),
    "update": (("object_name", "settings"), ("dry_run",)),
    "delete": (("object_name",), ()),
}


def _check_arguments(parameter: str, value: str, choices: dict, arguments: dict) -> None:
    """Refuses a call whose arguments are not those of the choice made: an
    unknown choice, one it needs left out, or one it does not take.

    Args:
        parameter (str): The parameter the choice is made with.
        value (str): The choice.
        choices (dict): Per choice what it needs, and what it takes besides.
        arguments (dict): The arguments, None for one not given.

    Raises:
        ToolError: Naming the arguments that are wrong.
    """
    def named(names):
        return ", ".join(f"`{name}`" for name in names)

    if value not in choices:
        raise tool_error(f"`{parameter}` is one of {named(choices)}, not `{value}`.")
    needed, optional = choices[value]
    given = [name for name, argument in arguments.items() if argument is not None]
    missing = [name for name in needed if name not in given]
    if missing:
        raise tool_error(f"The {parameter} `{value}` needs {named(missing)}.")
    unknown = [name for name in given if name not in (*needed, *optional)]
    if unknown:
        raise tool_error(f"The {parameter} `{value}` does not take {named(unknown)}.")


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
        from dba_plugin.dba_core.lib.general import BilledObjectError, DbaError
    except ImportError:
        general.log_event("dba tools not registered: the dba plugin is not installed")
        return

    gui = general.is_gui_mode()
    context = api_keys.CONTEXT_GUI if gui else api_keys.CONTEXT_MCP
    # the user grants agents access to a connection the extension's client created
    connection_kind = config.CONNECTION_KIND_GUI if gui else config.CONNECTION_KIND_MCP
    tool = tool_registrar(server)

    def _run(call):
        try:
            return call()
        except BilledObjectError as e:
            raise tool_error(f"{e} {BILLED_HINT}") from e
        except DbaError as e:
            raise tool_error(str(e)) from e

    from mcp.server.mcpserver import Context

    @tool(name="dba.get_vendor_info", read_only=True)
    def get_vendor_info(
        detail: str = "vendors",
        vendor_name: Optional[str] = None,
        object_type: Optional[str] = None,
        object_name: Optional[str] = None,
        project: Optional[str] = None,
        feature_set: Optional[str] = None,
        tags: Union[dict, list, str, None] = None,
    ) -> dict:
        """Reads what MariaDB can be deployed on: the vendors, what each offers to create, and the objects deployed there.

        Args:
            detail: What to read. vendors (the default) and object_types
                need nothing else; offers, settings and objects need
                vendor_name and object_type; status needs object_name too.
                vendors: the cloud vendors and the user's own container
                engine, each with name, feature_sets, object_types,
                api_key_projects (projects an API key is stored for) and
                api_key_required (one that needs a key and has none cannot
                be used yet).
                object_types: the standardized object types, such as vms or
                volumes, with their settings and the vendors supporting
                them; with vendor_name what that vendor supports and the
                operations on each.
                offers: what of a type can be created: for vms sizes with
                prices, locations and images; for managed_mariadb_services
                sizes, versions, topologies and locations.
                settings: every setting to create a type with, in groups:
                type, required, default, range, is_updatable, and the values
                to choose from, with the rules saying which go together.
                objects: the deployed objects of a type, each with id, name,
                status, location, labels and properties.
                status: the current status of one deployed object.
            vendor_name: A vendor's name, as detail vendors lists it.
            object_type: The standardized object type, such as vms.
            object_name: status: the object's name or id.
            project: offers, settings, objects, status: the project whose
                API key to use; the default one if omitted.
            feature_set: vendors: only those implementing ManagedService
                (managed MariaDB services), CoreCompute (VMs and
                infrastructure) or Containers.
            tags: objects: only those with these tags: {"key": "value"},
                ["key=value", "key"] or "key=value,key". A key alone matches
                any value.

        Returns:
            For vendors, object_types and objects an object holding the list
            under that name; else the answer itself.
        """
        _check_arguments("detail", detail, _INFO_DETAILS, {
            "vendor_name": vendor_name, "object_type": object_type, "object_name": object_name,
            "project": project, "feature_set": feature_set, "tags": tags})
        read = {
            "vendors": lambda: {"vendors": operations.list_vendors(feature_set, context)},
            "object_types": lambda: {"object_types": operations.object_support(vendor_name)},
            "offers": lambda: operations.object_info(vendor_name, object_type, project, context),
            "settings": lambda: operations.settings_info(vendor_name, object_type, project, context),
            "objects": lambda: {
                "objects": operations.list_objects(vendor_name, object_type, tags, project, context)},
            "status": lambda: operations.object_status(vendor_name, object_type, object_name, project, context),
        }
        return _run(read[detail])

    @tool(name="dba.change_vendor_object", starts_tasks=True, destructive=True)
    def change_vendor_object(
        ctx: Context,
        action: str,
        vendor_name: str,
        object_type: str,
        object_name: Optional[str] = None,
        settings: Optional[dict] = None,
        project: Optional[str] = None,
        dry_run: bool = False,
    ) -> dict:
        """Starts creating or deleting an object, such as a VM, at a vendor, as a background task - or checks the settings of one.

        An agent may create and delete only pay-per-use objects at their
        smallest, with no fixed charge, such as a MariaDB Cloud serverless
        service with the smallest storage size (it costs what it uses beyond
        the vendor's free allowance), unless the user allowed objects with
        fixed or larger costs. An agent cannot update an object: it checks
        the settings with dry_run, and the user applies them in the MariaDB
        extension.

        Args:
            action: create (needs settings), update (needs object_name and
                settings) or delete (needs object_name).
            vendor_name: The vendor.
            object_type: The standardized object type.
            object_name: update and delete: the object's name or id.
            settings: create: the object's settings, as
                dba.get_vendor_info lists them with detail settings; always
                name, and optionally labels and vendor_settings (merged into
                the vendor's own request as is). update: only those to
                change, each marked is_updatable; labels replace the
                object's labels.
            project: The project it is in, or to create it in.
            dry_run: create and update: only check the settings, also
                whether the sizes, locations, images and versions named are
                offered together and the objects named are deployed. Nothing
                is changed and no task started.

        Returns:
            With dry_run valid, errors and warnings: each problem a message
            and the keys of the settings it is about. Else the task_id and
            status of the task. Follow it with task.get: it ends once the
            object is ready to use, or gone, with the object as its result.
            For a MariaDB server created, such as a MariaDB Cloud service,
            the result's connection is the URI of the connection stored for
            it, which db.connect opens; its password is never shown.
            Deleting the server drops the connections stored for it;
            deleting a VM keeps the volumes attached to it. Cancelling the
            task stops the waiting, not the vendor.
        """
        _check_arguments("action", action, _CHANGE_ACTIONS, {
            "object_name": object_name, "settings": settings, "dry_run": dry_run or None})
        if dry_run:
            return _run(lambda: operations.validate_settings(
                vendor_name, object_type, settings, project, context, object_name))
        if action == "update" and not gui:
            raise tool_error("An agent cannot change a vendor object. Check the settings with `dry_run`; the user "
                             "applies them in the MariaDB extension.")
        owner = tasks.owner(general.get_client_identity(ctx))
        policy = _policy_args(gui, ctx)
        start = {
            "create": lambda: operations.create_object(
                vendor_name, object_type, settings, project, context, owner,
                on_ready=functools.partial(store_connection, connection_kind), **policy),
            "update": lambda: operations.update_object(
                vendor_name, object_type, object_name, settings, project, context, owner, **policy),
            "delete": lambda: operations.delete_object(
                vendor_name, object_type, object_name, project, context, owner,
                on_deleted=drop_connections, **policy),
        }
        return _run(start[action])

    _register_topology_tools(tool, gui, _run)

    # The names published in 26.12.2, kept for the extension alone until it
    # has moved to the two tools above. Nothing is to be added to them.

    @tool(name="dba.list_vendors", gui_only=True, read_only=True)
    def list_vendors(feature_set: Optional[str] = None) -> list:
        """Lists the cloud vendors MariaDB can be deployed on.

        Args:
            feature_set: Only vendors implementing this feature set:
                ManagedService (managed MariaDB services), CoreCompute
                (VMs and infrastructure to run MariaDB Server or Galera on)
                or Containers (the user's own container engine).

        Returns:
            One object per vendor: name, display_name, feature_sets,
            object_types, api_key_projects (projects an API key is stored
            for) and api_key_required (a vendor that needs a key and has
            none cannot be used yet; the container engine needs none).
        """
        return _run(lambda: operations.list_vendors(feature_set, context))

    @tool(name="dba.list_vendor_object_support", gui_only=True, read_only=True)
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

    @tool(name="dba.get_vendor_object_info", gui_only=True, read_only=True)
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

    @tool(name="dba.get_vendor_object_settings_info", gui_only=True, read_only=True)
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

    @tool(name="dba.validate_vendor_object_settings", gui_only=True, read_only=True)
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

    @tool(name="dba.list_vendor_objects", gui_only=True, read_only=True)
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

    @tool(name="dba.get_vendor_object_status", gui_only=True, read_only=True)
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

    @tool(name="dba.create_vendor_object", gui_only=True, starts_tasks=True)
    def create_vendor_object(
        ctx: Context,
        vendor_name: str,
        object_type: str,
        settings: dict,
        project: Optional[str] = None,
    ) -> dict:
        """Starts creating an object, such as a VM, at a vendor, as a background task.

        An agent may create only pay-per-use objects at their smallest, with no
        fixed charge, such as a MariaDB Cloud serverless service with the smallest
        storage size (it costs what it uses beyond the vendor's free allowance),
        unless the user allowed objects with fixed or larger costs.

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
                on_ready=functools.partial(store_connection, connection_kind),
                **_policy_args(gui, ctx),
            )
        )

    @tool(name="dba.delete_vendor_object", gui_only=True, starts_tasks=True)
    def delete_vendor_object(
        ctx: Context,
        vendor_name: str,
        object_type: str,
        object_name: str,
        project: Optional[str] = None,
    ) -> dict:
        """Starts deleting an object, such as a VM, at a vendor, as a background task.

        An agent may delete only pay-per-use objects, such as a MariaDB Cloud
        serverless service, unless the user allowed objects with fixed or larger
        costs.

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
                **_policy_args(gui, ctx),
            )
        )

    # the extension alone stores keys
    @tool(name="dba.set_api_key", gui_only=True)
    def set_api_key(
        vendor_name: str,
        key: str,
        project: Optional[str] = None,
        organization: Optional[str] = None,
        endpoint: Optional[str] = None,
        tls_ca_certificate: Optional[str] = None,
        tls_fingerprint: Optional[str] = None,
        address_range: Optional[str] = None,
    ) -> dict:
        """Stores a vendor's REST API key in the shell's secret store.

        Replaces the key stored before for that vendor and project, and the
        organization and endpoint stored with it. A vendor that checks keys
        (Proxmox VE) refuses one its API rejects, and nothing is stored.

        Args:
            vendor_name: The vendor.
            key: The API key.
            project: The project the key is for; the default one if omitted.
            organization: The id of the vendor's organization the key works
                in, for a vendor whose keys reach several (see
                supports_organization in dba.list_vendors). Omitted, the key
                works in its default organization.
            endpoint: For a vendor on the user's own machines (needs_endpoint
                in dba.list_vendors), the API's URL, such as
                https://192.0.2.10:8006 for Proxmox VE.
            tls_ca_certificate: With endpoint: the PEM certificate of the CA
                the API's certificate is signed by (a Proxmox cluster's
                /etc/pve/pve-root-ca.pem).
            tls_fingerprint: With endpoint, instead: the SHA-256 fingerprint
                of the API's own certificate, which is pinned. Without either,
                the system's CAs are trusted.
            address_range: With endpoint: the fixed IPv4 addresses the
                servers it creates may get, such as 192.0.2.230-239, reserved
                for them on the user's network. Without one, they get their
                addresses by DHCP.

        Returns:
            The vendor, project and secret store key, the organization and
            endpoint if one was stored, and what the vendor's API said of
            the key where it checks keys. Never the API key.
        """
        return _run(
            lambda: operations.set_api_key(
                vendor_name, key, project, context, organization, endpoint, tls_ca_certificate, tls_fingerprint,
                address_range,
            )
        )

    @tool(name="dba.update_vendor_object", gui_only=True, starts_tasks=True)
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
                vendor_name, object_type, object_name, settings, project, context, owner,
                **_policy_args(gui, ctx),
            )
        )


def _policy_args(gui: bool, ctx) -> dict:
    """The ``caller`` and ``policy`` of a dba call, for the plugin's policy:
    the extension's calls are a person's, every other client's an agent's;
    the default policy with the user's switch for billed objects, read at
    every call."""
    from dba_plugin.dba_core.lib.policy import AGENT, PERSON, Caller, DefaultPolicy

    return {
        "caller": Caller(kind=PERSON if gui else AGENT, user=general.get_client_identity(ctx).user),
        "policy": DefaultPolicy(allow_billed=config.get_dba_allow_billed_objects()),
    }


def _register_topology_tools(tool, gui: bool, run_dba) -> None:
    """Registers the four topology tools (dba_plugin/docs/topology-manager-contract.md,
    sections 4 to 8), for every client.

    Every call is checked by the dba plugin's policy: the extension's calls
    are a person's, every other client's an agent's. The default policy lets
    an agent do what a person can, except creating or deleting billed objects
    unless the user allowed it, and it puts an agent's delete to the user.
    Project file paths are authorized as msm's are. ``run_dba`` turns the
    plugin's refusals into tool errors, as for the vendor tools.
    """
    import anyio.from_thread
    import anyio.to_thread
    from mcp.server.mcpserver import Context

    from dba_plugin.dba_core.lib import api_keys, deployments
    from dba_plugin.dba_core.lib.packages import service as package_service

    # the vendor API keys of the client's kind, as the vendor tools use them
    context = api_keys.CONTEXT_GUI if gui else api_keys.CONTEXT_MCP

    def _owner(ctx):
        return tasks.owner(general.get_client_identity(ctx))

    def _ask(ctx):
        def ask(message: str) -> bool:
            return anyio.from_thread.run(general.confirm, ctx, message, "allow", "Allow it?")
        return ask

    async def _call(ctx, path, call, deployment_id=None):
        """Runs a call off the event loop, once its path is authorized. A
        deployment named by id is authorized by the project file its record
        names, so that an id reaches no further than a path would."""
        if path is None and deployment_id is not None:
            record = await anyio.to_thread.run_sync(
                lambda: run_dba(lambda: deployments.record_by_id(deployments.store_lib.FileStore(), deployment_id)))
            path = (record or {}).get("topology_path")
        await general.require_allowed_path(ctx, path)
        return await anyio.to_thread.run_sync(lambda: run_dba(call))

    @tool(name="dba.get_topology", read_only=True)
    async def get_topology(
        ctx: Context, topology_path: Optional[str] = None, detail: Optional[str] = None
    ) -> dict:
        """Reads a topology project file - the design of a MariaDB deployment - or what a topology is built from, the package repository included.

        A topology is a JSON file, <name>.topology.json: database sets (async
        replication or Galera), node groups with their components (mariadb,
        garbd, maxscale, rest_daemon, nginx, agent, monitoring, workbench),
        and targets - the container engine or a cloud vendor - to deploy it
        to. Change it with dba.edit_topology, never by writing the file.

        Args:
            topology_path: The project file. Not needed for detail options
                and the packages.
            detail: document (the default), options, packages or
                package_updates. packages lists the software packages
                (MariaDB Server, shell, monitoring and others) the package
                repository holds and can hold, with findings; with
                topology_path also needs: what its deployment takes and the
                platforms missing. package_updates lists newer releases
                published than it holds. options lists the
                set kinds, components with their settings, package sources,
                vendors with the settings a target takes, the actions of
                dba.run_action, its package_actions, and the edits of
                dba.edit_topology, each saying whether this version offers
                it yet.

        Returns:
            For document: path, hash (pass it as base_hash to change the
            file), document, validation (findings: code, path as a JSON
            pointer, message, severity, and targets where it concerns only
            those) and targets (per target: deployable, design_revision,
            deployed, and for a deployed one deployment_id and in_sync).
        """
        return await _call(ctx, topology_path, lambda: deployments.get_topology(
            topology_path, detail, **_policy_args(gui, ctx)))

    @tool(name="dba.edit_topology")
    async def edit_topology(
        ctx: Context,
        action: str,
        topology_path: str,
        name: Optional[str] = None,
        kind: Optional[str] = None,
        nodes: Optional[int] = None,
        version: Optional[str] = None,
        edits: Optional[list] = None,
        document: Optional[dict] = None,
        base_hash: Optional[str] = None,
        dry_run: bool = False,
    ) -> dict:
        """Creates a topology project file, or changes one.

        A file with validation errors is written all the same, so a design
        can be built up over several calls; it cannot be deployed until the
        errors are fixed.

        Args:
            action: create, edit or set. create writes a new file with one
                database set main, one group db of database nodes and a
                target local on the container engine. edit applies edits,
                in order and all or nothing. set replaces the whole document;
                the deployment records in it are kept as they are.
            topology_path: The project file; for create also the folder to
                create <name>.topology.json in.
            name: create: the topology's name (lowercase letters, digits,
                dashes; at most 20 characters).
            kind: create: the set's kind, galera (default) or async.
            nodes: create: the number of database nodes, 3 by default.
            version: create: the server series, such as 11.8, or an exact
                version; the newest series published for Linux by default
                (detail "options" lists them under package_sources).
            edits: edit: a list of edits, each an object with op and its
                members, for example {"op": "set_group", "group": "db",
                "count": 5} or {"op": "add_target", "target": "test",
                "vendor": "hetzner", "settings": {"location": "fsn1"}}.
                null as a value removes a key; an object merges into an
                object. dba.get_topology with detail options lists every op
                and its members.
            document: set: the whole document.
            base_hash: edit and set: the hash dba.get_topology gave. Needed
                when the file exists; a stale one is refused, then read the
                file again.
            dry_run: Answer what would be written, and write nothing.

        Returns:
            What dba.get_topology answers for the new document, with
            changed_targets (the targets whose design revision moved, so a
            deployment of them is out of step) and written.
        """
        return await _call(ctx, topology_path, lambda: deployments.edit_topology(
            action, topology_path, name=name, kind=kind, nodes=nodes, version=version, edits=edits,
            document=document, base_hash=base_hash, dry_run=dry_run, **_policy_args(gui, ctx)))

    @tool(name="dba.get_deployment", read_only=True)
    async def get_deployment(
        ctx: Context,
        topology_path: Optional[str] = None,
        target: Optional[str] = None,
        deployment_id: Optional[str] = None,
        vendor: Optional[str] = None,
        project: Optional[str] = None,
        detail: Optional[str] = None,
        component: Optional[str] = None,
        lines: Optional[int] = None,
        limit: Optional[int] = None,
        before: Optional[str] = None,
    ) -> dict:
        """Reads a deployment - one topology deployed to one target - or lists the deployments of this machine.

        Args:
            topology_path: The project file, with target.
            target: The target whose deployment is meant.
            deployment_id: Or the deployment's id.
            vendor: With project: where to look for a deployment by id.
            project: The vendor project.
            detail: status (the default): the state of the deployment, its
                sets, members, nodes and components; plan: what deploy would
                create, change and delete; resources: everything at the
                vendor carrying its label; history: the operations run;
                logs: the last lines of a component's log.
            component: logs: the component instance id, such as
                shop-test-db-1/mariadb.
            lines: logs: how many lines, 200 by default.
            limit: history: how many records, newest first; 50 by default.
            before: history: only records older than this record id.

        Returns:
            The answer of the detail asked for, with deployment_id and name
            (<topology>/<target>). A target not deployed has the state
            not_deployed. Without a deployment named: deployments, the list.
        """
        return await _call(ctx, topology_path, lambda: deployments.get_deployment(
            topology_path, target, deployment_id, vendor=vendor, project=project, detail=detail,
            component=component, lines=lines, limit=limit, before=before, **_policy_args(gui, ctx),
            context=context), deployment_id)

    @tool(name="dba.run_action", starts_tasks=True, destructive=True)
    async def run_action(
        ctx: Context,
        action: str,
        topology_path: Optional[str] = None,
        target: Optional[str] = None,
        deployment_id: Optional[str] = None,
        set: Optional[str] = None,  # noqa: A002 - the contract's name
        node: Optional[str] = None,
        component: Optional[str] = None,
        options: Optional[dict] = None,
        confirm: Optional[str] = None,
    ) -> dict:
        """Starts an action on a deployment, one of its database sets, a node or a component - or on the package repository - as a background task.

        Actions: deploy (create, change and delete what the file asks for;
        remove_nodes names the nodes to remove where a count went down),
        delete (deletes the deployment and everything carrying its label at
        the vendor; an agent's is put to the user first. It needs confirm
        and, on a cloud vendor, the option confirm_project: the vendor
        project. The data volumes are kept, and a later deploy of the target
        reuses them, unless the option delete_data is true and
        confirm_delete_data is the deployment's name again), switchover, failover, recover, start, stop, restart, kill (ends a
        node's or component's service without a clean shutdown, to simulate
        a failure), rebuild (wipes a member's data and seeds it again; an
        agent's is put to the user), upgrade (a rolling upgrade to the
        release the file asks for, within the series the members run; the
        version option picks a release of that series), benchmark (sysbench's
        OLTP workloads against a set from a client apart from its servers,
        results kept in the history; a set holding data needs the option
        allow_data and the user's yes), backup (the shell's dump of a set
        from a reader to an S3 bucket, run from a client apart from its
        servers; the option s3_target names a target the user stored with
        mcp setup --setDbaS3Target - never ask for its credentials - and the
        dump's location and figures are kept in the history), restore
        (the shell's load of a dump from an S3 bucket into a set's writer;
        without the option prefix the newest backup of the set in the
        history; schemas the set holds already are refused unless the option
        replace is given, which the user is asked about; the option users
        also loads the dump's accounts) and set_collection.
        dba.get_topology with detail options lists each with its scopes,
        options and whether this version offers it yet; dba.get_deployment's
        status lists those a set offers. One operation runs per deployment
        at a time.

        Package actions work on the package repository deployments install
        from, take no target, and list their options under package_actions
        of dba.get_topology's detail options: fetch_packages (downloads a
        release, such as {"product": "mariadb-server", "version": "11.8"} for the
        newest 11.8), add_packages (files of this machine), copy_packages (to
        a folder or S3 target, the way into a closed network),
        verify_packages and remove_packages. fetch_packages and copy_packages
        take topology_path instead of a product for all its deployment needs,
        and dry_run to see the size first.

        Args:
            action: The action.
            topology_path: The project file, with target. deploy and upgrade
                need it; fetch_packages and copy_packages take it alone.
            target: The target whose deployment is meant.
            deployment_id: Or the deployment's id.
            set: The database set; may be left out while there is one.
            node: The node, such as shop-test-db-2.
            component: The component instance id, such as
                shop-test-db-2/mariadb.
            options: The action's options, such as {"to": "shop-test-db-2"}.
            confirm: For a forced choice, and for rebuild: the name of the
                node chosen; for delete the deployment's name,
                <topology>/<target>.

        Returns:
            The task_id and status of the task. Follow it with task.get; its
            result is the deployment's status afterwards, with a summary; of
            a delete or a package action, what was done.
        """
        for path in package_service.local_paths(action, options):
            await general.require_allowed_path(ctx, path)
        return await _call(ctx, topology_path, lambda: deployments.run_action(
            action, topology_path, target, deployment_id, set_name=set, node=node, component=component,
            options=options, confirm=confirm, **_policy_args(gui, ctx), ask=_ask(ctx),
            context=context, owner=_owner(ctx)), deployment_id)
