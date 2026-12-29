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

"""MCP server lifecycle.

The MCP server is meant to be launched from the command line, e.g.

    mariadb-shell -- mcp start-server --port=8080

It builds an MCPServer, registers the requested function groups on it - the
database tools (see :mod:`mcp_plugin.lib.db_functions`) and/or the MariaDB
Schema Management tools (see :mod:`mcp_plugin.lib.msm_functions`), which can be
loaded independently - and serves it in the foreground using one of two
transports:

* ``streamable-http`` (default): served over HTTP on the configured host/port,
  on a uvicorn server configured here rather than by the SDK, so that the
  proxy-header handling that would let a client choose the peer address it is
  seen as stays off (see :func:`_serve_streamable_http`). Behind a reverse
  proxy, the proxies named with ``--trustedProxies`` are the only peers whose
  ``X-Forwarded-For`` header is believed (see :class:`TrustedProxyMiddleware`).
* ``stdio``: communicates over stdin/stdout; its lifetime is driven by the
  client. The real stdout is reserved for the JSON-RPC protocol and all other
  output is redirected to stderr (see :func:`_serve_stdio`).

The transport in use is recorded via
:func:`mcp_plugin.lib.general.set_active_transport` before serving starts. Over
HTTP the server is reachable by more than one client, so a database connection
is only opened for a client whose address can be determined (see
:mod:`mcp_plugin.lib.db_functions`); over stdio, where there is only ever the one
client that owns the server process, that does not apply. That an open connection
may only be used from the address it was opened from is not tied to the recorded
transport - it holds either way.

Serving over HTTP also owns the lifetime of the connection reaper, which closes
sessions that have fallen idle and drops connections that have reached their
maximum lifetime: :func:`start` starts it before serving and stops it when
serving ends, so the thread belongs to the server rather than to whichever tool
call happened to be the first to need it.

The shell's interactive mode is disabled before serving, so the wrapped ``msm``
plugin functions return their results instead of prompting for input.

``--gui`` is recorded the same way, via
:func:`mcp_plugin.lib.general.set_gui_mode`, and before the tools are built
rather than merely before serving: it decides which tools the server has, so it
cannot be settled any later. It says the client is the MariaDB VS Code
extension, which is the one client that is a user interface rather than an
autonomous agent - see that function for what it turns on and why the answer is
different for it.

Multi-tenant mode is not an option of this function but part of the
configuration (``mcp setup --multiTenant=true``, see
:mod:`mcp_plugin.lib.tenants`), read here and recorded with
:func:`mcp_plugin.lib.general.set_multi_tenant` before the tools are built. A
multi-tenant server only serves over HTTP, only the ``db`` group,
never ``--gui``, and only to requests carrying a user's bearer token, which the
SDK checks before any tool runs (see :mod:`mcp_plugin.lib.auth`).
"""

# cSpell:ignore mysqlsh MariaDB mcpserver streamable fdopen dup2 uvicorn starlette

import ipaddress
import logging
import os
import sys

import mysqlsh

# `db_functions` is imported here for the connection reaper that :func:`start`
# owns, not for the tool registration below - which resolves every group the
# same way, lazily. It costs nothing: `mcp_plugin.lib` imports it eagerly
# anyway, and unlike `migrator_functions` it pulls in no MCP SDK module at
# import time.
from mcp_plugin.lib import config, db_functions, general, setup_dba, tenants


# Maps a function group name to the (module, function) naming the callback that
# registers its tools. Resolved by :func:`_registrar` when a group is actually
# served, rather than imported here, because a tool module may import the MCP
# SDK at module scope: `migrator_functions` does, for ToolError. The shell
# imports this plugin eagerly, and pulling the SDK in that early binds
# `mcp.client.stdio.stdio_client`'s `errlog=sys.stderr` default to the shell's
# `mysqlsh.shell_stderr`, which has no usable `fileno()`. Measured: importing
# the plugin loads NO `mcp.*` module, and one `ToolError` import loads over a
# hundred of them, `mcp.client.stdio` included.
_FUNCTION_GROUP_REGISTRARS = {
    general.FUNCTION_GROUP_DB: ("db_functions", "register_db_tools"),
    general.FUNCTION_GROUP_MSM: ("msm_functions", "register_msm_tools"),
    general.FUNCTION_GROUP_REST: ("rest_functions", "register_rest_tools"),
    general.FUNCTION_GROUP_SANDBOX: ("sandbox_functions", "register_sandbox_tools"),
    general.FUNCTION_GROUP_MIGRATOR: ("migrator_functions", "register_migrator_tools"),
    general.FUNCTION_GROUP_UTIL: ("util_functions", "register_util_tools"),
    general.FUNCTION_GROUP_RESTD: ("restd_functions", "register_restd_tools"),
    general.FUNCTION_GROUP_SQL: ("sql_functions", "register_sql_tools"),
    general.FUNCTION_GROUP_DBA: ("dba_functions", "register_dba_tools"),
}


def _registrar(group):
    """Returns the registrar callback for one function group.

    Args:
        group (str): The function group name.

    Returns:
        The ``register_*_tools`` callable for that group.
    """
    import importlib

    module_name, function_name = _FUNCTION_GROUP_REGISTRARS[group]
    module = importlib.import_module(f"mcp_plugin.lib.{module_name}")

    return getattr(module, function_name)


def server_instructions(
    function_groups, tool_name_separator=".", authenticated=False, scratch_dir=None
) -> str:
    """Returns the instructions the server hands every client at initialize.

    A client that honours them - Claude Code puts them in the system prompt
    of every session the server is connected to - learns before its first
    tool call that database work goes through these tools, not through the
    command-line clients run from a shell. That matters for more than style:
    a client run from a shell needs the password, on its command line or in
    an environment variable, where it ends up in the process list, in logs,
    and in the transcript the model provider sees. A connection opened
    through db.connect reads its password from the secret store, so the
    model never sees one.

    Only the groups being served are mentioned, under the names the tools
    are published with.

    Args:
        function_groups (list): The function groups the server serves.
        tool_name_separator (str): What separates a tool's group from its
            name in the published tool names.
        authenticated (bool): Whether the server authenticates its callers.
            Their connections then come from their sign-in or from the
            administrator, not from a setup they run themselves.
        scratch_dir (str): The scratch folder the tools may use without
            asking (see :mod:`mcp_plugin.lib.session_paths`), or None.

    Returns:
        str: The instructions, or an empty string when no rule applies.
    """
    from mcp_plugin.lib.tool_registrar import published_name

    # The separator is passed, not left to published_name: the one it falls
    # back to is only set once the server these instructions go into is built.
    def name(group, tool):
        return published_name(f"{group}.{tool}", tool_name_separator)

    # Only the groups that register tools are pointed at: util without db
    # registers none (see general.FUNCTION_GROUP_REQUIREMENTS).
    groups = general.served_function_groups(function_groups)
    serves_db = general.FUNCTION_GROUP_DB in groups
    rules = []
    if serves_db:
        rules.append(
            f"- Run SQL through {name('db', 'connect')}, "
            f"{name('db', 'execute_sql')} and "
            f"{name('db', 'execute_sql_script')}, not by running mariadb, "
            "mysql, mariadb-shell or mysqlsh from a shell: a client run "
            "from a shell needs the password on its command line or in its "
            "environment, where it leaks into the process list, logs and "
            "this conversation. The same goes for anything else one of "
            "these tools does. A command-line client is fine for what no "
            "tool here covers."
        )
        if authenticated:
            missing_server = (
                "If the server you need is not listed, it is not one this "
                "user can use here: their connections come from signing in "
                "or from the administrator of this MCP server, so ask them "
                "to sign in with that server's account or to have the "
                "administrator add it, then list the connections again."
            )
        else:
            missing_server = (
                "If the server you need is not listed, ask the user to add "
                "it themselves with `mariadb-shell -- mcp setup` "
                "(interactive) or its command-line options, then list the "
                "connections again."
            )
        rules.append(
            "- Never ask the user for a database password, and never put one "
            "in a command, a file or a reply. Only the connections "
            f"{name('db', 'list_connections')} lists can be opened; their "
            "passwords stay in the secret store. " + missing_server
        )
    if general.FUNCTION_GROUP_MSM in groups:
        rules.append(
            "- Work on MSM schema projects through the "
            f"{name('msm', '*')} tools, not by running "
            "`mariadb-shell -- msm ...` from a shell or editing a project's "
            "msm.project.json or Section 160 by hand: the shell commands skip "
            "the check on which projects the user lets LLMs work on, and the "
            "tools keep the schema snapshot, the diagrams and the next update "
            "script in step. Add, change and drop tables, other objects and "
            f"REST endpoints with {name('msm', 'set_schema_statements')}, "
            "which takes plain CREATE and DROP statements and keeps the ALTER a "
            "deployed server needs."
        )
    if general.FUNCTION_GROUP_SANDBOX in groups:
        if serves_db:
            stored = (
                " It is stored with the connection deploy registers, which "
                f"{name('db', 'connect')} opens like any other, so you never "
                "need it."
            )
        else:
            stored = ""
        rules.append(
            f"- For a local test server use {name('sandbox', 'deploy')} "
            "and leave its password out: it sets a random root password "
            f"of its own.{stored} Pass a password only when the user "
            "explicitly asks for a particular one. Clean up with "
            f"{name('sandbox', 'stop')} and {name('sandbox', 'delete')}."
        )
    if general.FUNCTION_GROUP_UTIL in groups:
        rules.append(
            "- Dump, load and copy data between servers with the "
            f"{name('util', '*')} tools, not by piping mariadb-dump into "
            "another client. Load CSV, TSV, JSON and other delimited data "
            f"files into a table with {name('util', 'import_table')}, not "
            f"with LOAD DATA through {name('db', 'execute_sql')}, "
            "mariadb-import or generated INSERT statements; export a table "
            f"to such a file with {name('util', 'export_table')}."
        )
    if general.FUNCTION_GROUP_DBA in groups and setup_dba.is_available():
        rules.append(
            "- Never ask the user for a cloud vendor's API key, and never put "
            "one in a command, a file or a reply. A vendor that "
            f"{name('dba', 'list_vendors')} reports with api_key_required and "
            "no api_key_projects has no key yet: ask the user to store one themselves with "
            "`mariadb-shell -- mcp setup --setDbaApiKey=<vendor> "
            "--dbaApiKeyStdin`. The same goes for the S3 credentials a "
            "deployment's backup writes with: the backup names an S3 target, "
            "and where none is stored the user stores one with `mariadb-shell "
            "-- mcp setup --setDbaS3Target=<name> --dbaS3Bucket=<bucket> "
            "--dbaS3AccessKeyId=<key id> --dbaApiKeyStdin`."
        )
        rules.append(
            "- Deployments install MariaDB and its companions from a package "
            f"repository: {name('dba', 'get_topology')} lists what it holds "
            "(detail packages) and newer releases (package_updates), and "
            f"{name('dba', 'change_deployment')} fetches, adds, copies, "
            "verifies and removes packages (fetch_packages and so on). Where "
            "it is and whether downloads are allowed is the user's to set, "
            "with `mariadb-shell -- mcp setup --setDbaPackageRepository=<path>` "
            "and `--dbaPackageDownloads`; never run that yourself."
        )
        rules.append(
            f"- {name('dba', 'create_vendor_object')} and "
            f"{name('dba', 'delete_vendor_object')} work only on pay-per-use "
            "objects at their smallest, with no fixed charge, such as a MariaDB "
            "Cloud serverless service with the smallest storage size - it costs "
            "what it uses beyond the vendor's free allowance, so say so when you "
            "create one - unless the user allowed objects with fixed or larger "
            "costs with `mariadb-shell -- mcp setup --allowDbaBilledObjects=true`; "
            "never run that yourself."
        )
        if serves_db:
            rules.append(
                "- A MariaDB server created with "
                f"{name('dba', 'create_vendor_object')} is stored as a connection: "
                "the finished task's result names it as connection, which "
                f"{name('db', 'connect')} opens without asking for a password."
            )

    if scratch_dir and groups:
        rules.append(
            f"- For dumps, exports and other files nobody asked to keep in a "
            f"particular place, use the scratch folder {scratch_dir}: every "
            "tool may read and write there without asking the user."
        )

    if not rules:
        return ""

    return "\n".join(
        [
            "This server is how you work with MariaDB servers. Rules for "
            "every session:",
            *rules,
        ]
    )


def build_mcp_server(
    function_groups, auth=None, tool_name_separator=".", scratch_dir=None, client_roots=False
):
    """Builds and configures the MariaDB MCP server.

    The host and port are not part of the server itself; they are transport
    options passed when the server is served (see :func:`start`).

    Args:
        function_groups (list): The function groups whose tools should be
            registered on the server.
        auth: The :class:`mcp_plugin.lib.auth.AuthBundle` to authenticate every
            request with (see :func:`mcp_plugin.lib.auth.build_auth`), or None
            for a server that does not authenticate. An authenticating server
            also lists each caller only the tools their token grants.
        tool_name_separator (str): What separates a tool's group from its name
            in the names the tools are published under (see
            :func:`mcp_plugin.lib.config.get_tool_name_separator`).
        scratch_dir (str): The scratch folder the instructions name, or None.
        client_roots (bool): Whether the client's roots are allowed paths for
            this run (a stdio single-tenant server; see
            :mod:`mcp_plugin.lib.session_paths`).

    Returns:
        The configured MCPServer instance.
    """
    # Imported lazily so that the plugin can be loaded even when the optional
    # `mcp` dependency is not available.
    from mcp.server.mcpserver import MCPServer

    server_class, server_kwargs = MCPServer, {}
    if auth is not None:
        from mcp_plugin.lib.auth import scoped_server_class

        server_class, server_kwargs = scoped_server_class(), auth.server_kwargs()
    server = server_class(
        "MariaDB MCP Server",
        # None, not "", when no rule applies: no instructions are sent then.
        instructions=server_instructions(
            function_groups, tool_name_separator, authenticated=auth is not None,
            scratch_dir=scratch_dir,
        )
        or None,
        **server_kwargs,
    )
    if client_roots:
        from mcp_plugin.lib import session_paths

        server.middleware.append(session_paths.RootsMiddleware())
    # The full list of enabled groups is handed to every registrar, so a group
    # can leave out the tools that depend on another group not being served.
    from mcp_plugin.lib import tool_registrar

    tool_registrar.use_tool_name_separator(server, tool_name_separator)
    for group in function_groups:
        if group in _FUNCTION_GROUP_REGISTRARS:
            _registrar(group)(server, function_groups)
    # The groups other shell plugins offer (see extension_functions); start()
    # has refused any name that is neither one of those nor a built-in group.
    from mcp_plugin.lib import extension_functions

    extension_functions.register_extension_tools(server, function_groups)
    # The task tools, once a registered tool of any group starts tasks
    if tool_registrar.starts_tasks(server):
        from mcp_plugin.lib import task_functions

        task_functions.register_task_tools(server)
    tool_registrar.finish_tool_names(server)

    return server


def start(
    host: str,
    port: int,
    transport: str,
    function_groups,
    allowed_hosts=(),
    gui: bool = False,
    ssl_certfile=None,
    ssl_keyfile=None,
    max_connections=None,
    public_url=None,
    trusted_proxies=None,
    tool_name_separator=None,
) -> None:
    """Builds and serves the MCP server using the given transport.

    Disables the shell's interactive mode and then serves the MCP server in the
    foreground, blocking for the lifetime of the server.

    Args:
        host (str): The host address to bind to (streamable-http only).
        port (int): The TCP port to listen on (streamable-http only).
        transport (str): The MCP transport to use, either "streamable-http" or
            "stdio".
        function_groups (list): The function groups whose tools should be
            exposed by the server.
        allowed_hosts: Additional Host header values to accept (streamable-http
            only), for a server reachable under a name that cannot be derived
            from the bind address (see :func:`_transport_security_settings`).
        gui (bool): Whether to serve for the MariaDB VS Code extension, which
            widens what a client may do (see
            :func:`mcp_plugin.lib.general.set_gui_mode`).
        ssl_certfile (str): A PEM certificate (chain) to serve HTTPS with,
            together with ssl_keyfile (streamable-http only).
        ssl_keyfile (str): The private key of ssl_certfile.
        max_connections (int): The most database connections the server holds
            open at once, for all clients together, or None for
            :data:`mcp_plugin.lib.general.MAX_CONNECTIONS_TOTAL`.
        public_url (str): The URL clients reach the MCP endpoint at, for OAuth
            (see :mod:`mcp_plugin.lib.oauth_config`), or None for the
            configured one.
        trusted_proxies: The addresses and networks of the reverse proxies
            whose ``X-Forwarded-For`` header names the client (streamable-http
            only, see :class:`TrustedProxyMiddleware`), as a list or a
            comma-separated string, or None to take every client address from
            the TCP peer.
        tool_name_separator (str): What separates a tool's group from its
            name for this server only, or None (see
            :func:`resolve_tool_name_separator`).

    Returns:
        None
    """
    from mcp_plugin.lib import extension_functions

    multi_tenant = tenants.is_multi_tenant()
    # The groups the loaded shell plugins offer, read once: every plugin is
    # loaded before a server starts.
    extension_groups = extension_functions.available_groups()
    if function_groups is None:
        function_groups = list(
            general.MULTI_TENANT_FUNCTION_GROUPS
            if multi_tenant
            else general.DEFAULT_FUNCTION_GROUPS
        )
        if not multi_tenant:
            function_groups += _default_extension_groups(extension_groups)

    if transport not in general.SUPPORTED_TRANSPORTS:
        raise mysqlsh.Error(
            f"Unsupported transport '{transport}'. Supported transports are: "
            f"{', '.join(general.SUPPORTED_TRANSPORTS)}."
        )

    if not function_groups:
        raise mysqlsh.Error(
            "At least one function group must be enabled. Supported function "
            f"groups are: {', '.join(general.SUPPORTED_FUNCTION_GROUPS)}."
        )

    unknown_groups = [
        group
        for group in function_groups
        if group not in _FUNCTION_GROUP_REGISTRARS and group not in extension_groups
    ]
    if unknown_groups:
        offered = (
            f" The loaded plugins offer the extension group(s): "
            f"{', '.join(extension_groups)}."
            if extension_groups
            else " No loaded plugin offers an extension group."
        )
        raise mysqlsh.Error(
            f"Unknown function group(s): {', '.join(unknown_groups)}. Supported "
            f"function groups are: {', '.join(general.SUPPORTED_FUNCTION_GROUPS)}."
            + offered
        )

    if bool(ssl_certfile) != bool(ssl_keyfile):
        raise mysqlsh.Error(
            "Give both --sslCertfile and --sslKeyfile to serve HTTPS, or neither."
        )
    if ssl_certfile and transport != general.TRANSPORT_STREAMABLE_HTTP:
        raise mysqlsh.Error("--sslCertfile and --sslKeyfile only apply to --transport=streamable-http.")

    trusted_proxies = parse_trusted_proxies(trusted_proxies)
    if trusted_proxies and transport != general.TRANSPORT_STREAMABLE_HTTP:
        raise mysqlsh.Error("--trustedProxies only applies to --transport=streamable-http.")

    if max_connections is not None:
        max_connections = int(max_connections)
        if max_connections < 1:
            raise mysqlsh.Error("max_connections must be at least 1.")
        general.MAX_CONNECTIONS_TOTAL = max_connections

    if multi_tenant:
        _check_multi_tenant(transport, function_groups, gui)

    tool_name_separator = resolve_tool_name_separator(tool_name_separator, gui)

    # Disable interactive mode so the wrapped msm functions return their
    # results instead of prompting for input.
    mysqlsh.globals.shell.options.useWizards = False

    # Recorded before anything is served: the transport decides whether the
    # database connections are bound to the client that opened them and closed
    # when they fall idle (see mcp_plugin.lib.db_functions).
    general.set_active_transport(transport)

    # Recorded before the tools are built, because it decides which of them
    # exist: the connection-management tools are served in GUI mode only, and a
    # server cannot change what it advertises once a client has asked.
    general.set_gui_mode(gui)

    # The same for multi-tenant mode: it decides who may call a tool at all.
    general.set_multi_tenant(multi_tenant)

    auth = None
    if multi_tenant:
        from mcp_plugin.lib import auth as auth_module
        from mcp_plugin.lib import oauth_config

        if public_url:
            public_url = oauth_config.normalize_public_url(public_url)
        auth = auth_module.build_auth(public_url=public_url)
        if auth.public_url:
            # The name clients dial the server by, which a proxy in front of it
            # makes impossible to derive from the bind address.
            allowed_hosts = list(allowed_hosts) + [
                oauth_config.public_url_host(auth.public_url)
            ]

    # A single-tenant server allows two kinds of path without asking, for
    # this run only: a scratch folder, and over stdio the client's roots (see
    # session_paths). In GUI mode every path is allowed already.
    scratch_dir, client_roots = None, False
    if not multi_tenant and not gui:
        from mcp_plugin.lib import session_paths

        scratch_dir = session_paths.create_scratch_dir()
        client_roots = transport == general.TRANSPORT_STDIO
        general.log_event(f"server: the scratch folder is {scratch_dir}")

    mcp_server = build_mcp_server(
        function_groups=function_groups,
        auth=auth,
        tool_name_separator=tool_name_separator,
        scratch_dir=scratch_dir,
        client_roots=client_roots,
    )

    if transport == general.TRANSPORT_STDIO:
        _serve_stdio(mcp_server)
    else:
        if multi_tenant:
            _warn_if_tokens_travel_in_clear(host, port, bool(ssl_certfile))
        else:
            _warn_if_reachable_from_the_network(host, port)
        _warn_if_gui_mode_over_http(gui, host, port)
        if trusted_proxies:
            general.log_event(
                "server: the client address is taken from X-Forwarded-For on "
                "requests from the trusted proxies "
                f"{', '.join(str(network) for network in trusted_proxies)}"
            )

        # The reaper that closes idle sessions and drops expired connections
        # belongs to the server, and this is where a server begins and ends. It
        # used to be started by the first db.connect, which made a thread nobody
        # stopped the side effect of a tool call.
        provider = auth.provider if auth is not None else None
        if provider is not None:
            # The built-in authorization server: its grants' login connections
            # are looked up through it, and its sweeper ends expired grants.
            provider.activate()
            provider.start_sweeper()

        db_functions.start_connection_reaper()
        try:
            _serve_streamable_http(
                mcp_server,
                host,
                port,
                allowed_hosts,
                ssl_certfile=ssl_certfile,
                ssl_keyfile=ssl_keyfile,
                auth=auth,
                trusted_proxies=trusted_proxies,
            )
        finally:
            db_functions.stop_connection_reaper()
            if provider is not None:
                provider.stop_sweeper()
                provider.deactivate()


def _default_extension_groups(available) -> list:
    """The extension groups a server serves when no groups were named.

    Those of the ``extensionGroups`` setting (``mcp setup
    --extensionGroups``) that a loaded plugin offers. One that none does - a
    plugin removed since - is left out with a line in the log rather than
    stopping the server, as nobody named it for this run.

    Args:
        available (dict): The extension groups the loaded plugins offer.

    Returns:
        list: The groups to serve.
    """
    served = []
    for group in config.get_extension_groups():
        if group in available:
            served.append(group)
        else:
            general.log_event(
                f"server: extension group {group} not served: no loaded "
                "plugin offers it"
            )

    return served


def resolve_tool_name_separator(separator, gui: bool) -> str:
    """What separates a tool's group from its name on the server being started.

    A separator given to the server wins, for that server process only. Without
    one a --gui server keeps the dotted names, whatever mcp setup
    --toolNameSeparator saved: the MariaDB VS Code extension, its only client,
    calls them by those names. Any other server uses the saved setting.

    Args:
        separator (str): The separator given to the server, or None.
        gui (bool): Whether the server serves the MariaDB VS Code extension.

    Returns:
        One of :data:`mcp_plugin.lib.config.TOOL_NAME_SEPARATORS`.

    Raises:
        mysqlsh.Error: If the separator given is not one of them.
    """
    if separator is not None:
        config.check_tool_name_separator(separator, "--toolNameSeparator")
        return separator
    return "." if gui else config.get_tool_name_separator()


def _check_multi_tenant(transport: str, function_groups, gui: bool) -> None:
    """Refuses to start a multi-tenant server in a way it cannot serve.

    Args:
        transport (str): The transport asked for.
        function_groups (list): The function groups asked for.
        gui (bool): Whether GUI mode was asked for.

    Returns:
        None

    Raises:
        mysqlsh.Error: If anything asked for is not available to tenants, or
            there is nobody to serve.
    """
    if transport != general.TRANSPORT_STREAMABLE_HTTP:
        raise mysqlsh.Error(
            "This server is configured for multi-tenant mode, which serves "
            "authenticated users over HTTP only: stdio has no request to carry "
            "a user's credentials. Use --transport=streamable-http, or turn "
            "multi-tenant mode off with mcp setup --multiTenant=false."
        )

    if gui:
        raise mysqlsh.Error(
            "--gui cannot be used in multi-tenant mode: it hands the client "
            "every local file and the connection list, which is for a single "
            "user's own editor."
        )

    from mcp_plugin.lib import extension_functions

    refused = [
        group
        for group in function_groups
        if group not in general.MULTI_TENANT_FUNCTION_GROUPS
    ]
    if refused:
        # One message for every group refused, each kind with its reason
        extensions = extension_functions.extension_groups_in(refused)
        built_in = [group for group in refused if group not in extensions]
        reasons = []
        if built_in:
            reasons.append(
                f"The function group(s) {', '.join(built_in)} are not available in "
                "multi-tenant mode, as they run local servers and long jobs on this "
                "machine, work on SQL files on the developer's own machine, or use "
                "the server's own cloud vendor API keys."
            )
        if extensions:
            reasons.append(
                f"The extension group(s) {', '.join(extensions)} are not available "
                "in multi-tenant mode: their tools come from other shell plugins, "
                "which are not written to keep one user's work from another's."
            )
        raise mysqlsh.Error(
            " ".join(reasons)
            + " Available groups: "
            + f"{', '.join(general.MULTI_TENANT_FUNCTION_GROUPS)}."
        )

    tenants.require_secret_groups()

    users = tenants.read_users()
    if not any(
        not record.get("disabled", False) for record in users.values()
    ) and not _users_are_created_at_sign_in():
        raise mysqlsh.Error(
            "Multi-tenant mode is on, but there is no enabled user to serve. "
            "Add one with mcp setup --addUser."
        )


def _users_are_created_at_sign_in() -> bool:
    """Returns whether the OAuth mode served creates users when they sign in.

    Such a server has somebody to serve before ``users.json`` has anyone in
    it: the first sign-in, which needs the server running, adds the first user.
    """
    from mcp_plugin.lib import oauth_config

    mode = oauth_config.get_mode()
    if mode == oauth_config.OAUTH_MODE_NONE:
        return False

    provision = oauth_config.get_oauth_settings()[mode].get("autoProvision") or {}

    return bool(provision.get("enabled"))


def _warn_if_tokens_travel_in_clear(host: str, port: int, tls: bool) -> None:
    """Warns when a multi-tenant server would take API keys over plain HTTP.

    Every request carries the user's bearer token, so a server reachable from
    other machines without TLS hands those tokens to anyone on the path. A
    warning and not a refusal: TLS is often terminated by a reverse proxy in
    front of the server, which this cannot see.

    Args:
        host (str): The host the server is about to bind to.
        port (int): The port the server is about to listen on.
        tls (bool): Whether the server serves HTTPS itself.

    Returns:
        None
    """
    if tls or general.is_loopback_host(host):
        return

    print(
        f"\nWARNING: the multi-tenant MariaDB MCP server is about to listen on "
        f"{host}:{port} over plain HTTP.\n"
        "         Every request carries a user's API key or access token, which "
        "anyone on the network\n"
        "         path can read. Serve HTTPS with --sslCertfile and --sslKeyfile, "
        "or put a TLS-terminating\n"
        "         reverse proxy in front of the server.\n",
        file=sys.stderr,
        flush=True,
    )


def _warn_if_reachable_from_the_network(host: str, port: int) -> None:
    """Warns when the server is about to be exposed beyond this machine.

    The MCP server has no authentication of its own: any client that can reach
    the port can list the configured connections and open one, using the
    credentials kept in the shell's secret store. Binding to loopback - the
    default - is what keeps that to clients on this machine. Binding anywhere
    else hands the same access to the network, which is worth saying out loud
    rather than leaving to be discovered.

    Written to stderr, which is where the shell's own diagnostics go and which
    keeps it clear of anything a client reads.

    Args:
        host (str): The host the server is about to bind to.
        port (int): The port the server is about to listen on.

    Returns:
        None
    """
    if general.is_loopback_host(host):
        return

    print(
        f"\nWARNING: the MariaDB MCP server is about to listen on {host}:{port}, "
        "which is reachable from other machines.\n"
        "         The server has NO AUTHENTICATION: anyone who can reach this "
        "port can list the\n"
        "         configured database connections and open them, using the "
        "stored credentials.\n"
        "         Bind to 127.0.0.1 (the default) and put a tunnel or an "
        "authenticating proxy in\n"
        "         front of it if it has to be reachable remotely.\n",
        file=sys.stderr,
        flush=True,
    )


def _warn_if_gui_mode_over_http(gui: bool, host: str, port: int) -> None:
    """Warns when GUI mode is being served to anything but a local extension.

    GUI mode is a statement about who the client is: the MariaDB VS Code
    extension, which owns the shell process it started and talks to it over
    stdio. Served over HTTP that assumption is simply not checked - the server
    has no authentication (see :func:`_warn_if_reachable_from_the_network`), so
    every client that reaches the port gets what the extension was meant to
    get: read and write access to every file this user can read and write, and
    the ability to add connections to the list an MCP client may open.

    It is a warning and not a refusal, because there are legitimate reasons to
    serve a GUI-mode server over loopback - driving it from a tool that cannot
    speak stdio, or watching the traffic while developing the extension - and
    refusing would take those away to prevent a configuration nobody arrives at
    by accident. Written to stderr, like the bind warning above it.

    Args:
        gui (bool): Whether GUI mode was asked for.
        host (str): The host the server is about to bind to.
        port (int): The port the server is about to listen on.

    Returns:
        None
    """
    if not gui:
        return

    print(
        f"\nWARNING: the MariaDB MCP server is about to serve --gui over HTTP "
        f"on {host}:{port}.\n"
        "         --gui is meant for the MariaDB VS Code extension, which "
        "speaks to the server over\n"
        "         stdio and owns the process. Over HTTP there is NO "
        "AUTHENTICATION, so every client\n"
        "         that can reach this port gets full access to this user's "
        "files and can add\n"
        "         connections to the list any MCP client may open. Use "
        "--transport=stdio unless you\n"
        "         mean exactly this.\n",
        file=sys.stderr,
        flush=True,
    )


# The MCP SDK's loggers whose INFO messages print an MCP session ID ("Created
# new transport with session ID: ...", "Terminating session: ..."), which
# is what a client sends in its Mcp-Session-Id header.
_SECRET_BEARING_LOGGERS = (
    "mcp.server.streamable_http",
    "mcp.server.streamable_http_manager",
)


class _AccessLogWithoutQueryStrings(logging.Filter):
    """Drops the query string from the request path of uvicorn's access log.

    uvicorn logs each request as ``'%s - "%s %s HTTP/%s" %d'``, with the path
    and its query string as one argument, so an OAuth authorization request's
    ``client_id`` and ``state``, or a token passed in a URL, would be printed.
    The paths themselves hold no secrets, and the rest of the line - the peer
    address and the status, which the documentation points to for setting up
    trusted proxies and for refused requests - is kept.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                arg.split("?", 1)[0]
                if isinstance(arg, str) and arg.startswith("/")
                else arg
                for arg in record.args
            )
        return True


def _silence_secret_bearing_logs() -> None:
    """Keeps secrets out of what the HTTP server prints.

    The SDK logs at INFO to the console by default, and the messages of
    :data:`_SECRET_BEARING_LOGGERS` name each session's ID; their warnings and
    errors still print. uvicorn's access log keeps its lines without their
    query strings (:class:`_AccessLogWithoutQueryStrings`). Call it after
    creating the ``uvicorn.Config``, which configures uvicorn's loggers.

    Returns:
        None
    """
    for name in _SECRET_BEARING_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    access_logger = logging.getLogger("uvicorn.access")
    if not any(
        isinstance(f, _AccessLogWithoutQueryStrings) for f in access_logger.filters
    ):
        access_logger.addFilter(_AccessLogWithoutQueryStrings())


def _serve_streamable_http(
    mcp_server,
    host: str,
    port: int,
    allowed_hosts=(),
    ssl_certfile=None,
    ssl_keyfile=None,
    auth=None,
    trusted_proxies=(),
) -> None:
    """Serves the MCP server over streamable-http on our own uvicorn server.

    This is what ``MCPServer.run(transport="streamable-http")`` does, with two
    deliberate differences: uvicorn's proxy-header handling is turned OFF, and
    the transport's DNS-rebinding protection is configured explicitly rather
    than left to the SDK to guess at (see
    :func:`_transport_security_settings`).

    Uvicorn enables ``ProxyHeadersMiddleware`` by default, and that middleware
    overwrites the ASGI ``client`` entry - the peer address the connection
    binding in :mod:`mcp_plugin.lib.db_functions` relies on - with the value of
    the ``X-Forwarded-For`` header whenever the immediate peer is one of
    ``forwarded_allow_ips`` (``127.0.0.1`` by default). As this server binds to
    loopback by default, every request would qualify, and any client could pick
    the address it is seen as simply by sending the header. The SDK's own
    ``run()`` builds its ``uvicorn.Config`` internally and exposes no way to
    turn that off, so the app is served here instead.

    Do not swap this for the ``FORWARDED_ALLOW_IPS`` environment variable: what
    an empty trust list means is uvicorn-version-dependent, whereas
    ``proxy_headers=False`` keeps the middleware from being installed at all.

    Nothing the server prints may hand out a secret, so uvicorn's access log
    shows paths without their query strings and the SDK's session messages are
    silenced (see :func:`_silence_secret_bearing_logs`).

    Behind a reverse proxy the header is the only place the client's address
    is to be found, so for the proxies named with ``--trustedProxies``, and for
    them alone, it is read by :class:`TrustedProxyMiddleware` instead: ours,
    because it trusts nobody unless told to, and outermost, so that everything
    that reads the peer address - the connection binding, the throttles and
    the allowed client networks - sees the same one.

    Args:
        mcp_server: The MCPServer instance to serve.
        host (str): The host address to bind to.
        port (int): The TCP port to listen on.
        allowed_hosts: Additional Host header values to accept, for a server
            reachable under a name this cannot derive from the bind address.
        ssl_certfile (str): The certificate to serve HTTPS with, or None.
        ssl_keyfile (str): Its private key, or None.
        auth: The :class:`mcp_plugin.lib.auth.AuthBundle` the server
            authenticates with, whose routes and middleware are added (see
            :func:`mcp_plugin.lib.auth.customize_app`) and whose refused
            tokens are throttled (see
            :class:`mcp_plugin.lib.auth.AuthFailureThrottle`), or None.
        trusted_proxies: The networks (see :func:`parse_trusted_proxies`)
            whose ``X-Forwarded-For`` header is believed; empty for none.

    Returns:
        None
    """
    import anyio
    import uvicorn

    starlette_app = mcp_server.streamable_http_app(
        host=host,
        transport_security=_transport_security_settings(host, port, allowed_hosts),
    )
    add_landing_page(starlette_app)

    app = starlette_app
    if auth is not None:
        from mcp_plugin.lib.auth import AuthFailureThrottle, customize_app

        app = AuthFailureThrottle(customize_app(starlette_app, auth))

    if trusted_proxies:
        app = TrustedProxyMiddleware(app, trusted_proxies)

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=mcp_server.settings.log_level.lower(),
        proxy_headers=False,
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
    )
    _silence_secret_bearing_logs()

    anyio.run(uvicorn.Server(config).serve)


def parse_trusted_proxies(trusted_proxies) -> list:
    """Returns the trusted proxies given with ``--trustedProxies`` as networks.

    Args:
        trusted_proxies: IP addresses and CIDR networks, IPv4 or IPv6, as a
            list or a comma-separated string, or None.

    Returns:
        The ``ipaddress`` networks, a single address as one of its own; empty
        when there are none.

    Raises:
        mysqlsh.Error: If an entry is not an address or network, or is a
            network of every address - whose header any client could write.
    """
    if not trusted_proxies:
        return []
    if isinstance(trusted_proxies, str):
        trusted_proxies = trusted_proxies.split(",")

    entries = [str(entry).strip() for entry in trusted_proxies if str(entry).strip()]

    networks = []
    invalid = []
    for entry in entries:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            invalid.append(entry)

    if invalid:
        raise mysqlsh.Error(
            f"--trustedProxies takes IP addresses and networks (such as "
            f"192.0.2.3 or 192.0.2.0/24); not: {', '.join(invalid)}."
        )

    everyone = [str(network) for network in networks if network.prefixlen == 0]
    if everyone:
        raise mysqlsh.Error(
            f"--trustedProxies cannot trust every address ({', '.join(everyone)}): "
            "any client could then choose the address it is seen as with an "
            "X-Forwarded-For header. Name the reverse proxies themselves."
        )

    return networks


class TrustedProxyMiddleware:
    """ASGI middleware taking the client address from trusted proxies' headers.

    Behind a reverse proxy every request arrives from the proxy, and the
    client it came from is only named in the ``X-Forwarded-For`` header the
    proxy adds. Anyone can send that header, so it is only believed when the
    TCP peer is one of the trusted proxies, and of what it says only the part
    those proxies wrote: read from the right, each trusted proxy names the hop
    before it, and the first address that is not a trusted proxy is the
    client. An entry that is not an IP address - ``unknown``, an obfuscated
    name, an address with a port - ends the search with the request left as
    it arrived, seen as coming from the proxy: guessing past it would be
    believing something no trusted proxy vouched for. If every entry is a
    trusted proxy the leftmost is the client.

    Only ``X-Forwarded-For`` is read. ``Forwarded``, ``X-Real-IP`` and
    ``X-Forwarded-Proto`` are ignored, as is the scheme: nothing here depends
    on it.

    The request's ``client`` is replaced in a copy of the ASGI scope, with
    port 0 as the client's own port is not known; the scope the server handed
    in is never changed.
    """

    def __init__(self, app, networks):
        """Wraps an ASGI app.

        Args:
            app: The ASGI app to serve.
            networks (list): The trusted proxies' ``ipaddress`` networks (see
                :func:`parse_trusted_proxies`).
        """
        self.app = app
        self.networks = list(networks)

    def trusted(self, address) -> bool:
        """Returns whether an address is one of the trusted proxies.

        The same matching as ``--allowedClientNetworks``
        (:func:`mcp_plugin.lib.oauth_config.address_allowed`): an IPv4-mapped
        address is the IPv4 address it maps, and loopback matches a loopback
        network of either IP version. Unlike there, no networks trust nobody.
        """
        from mcp_plugin.lib import oauth_config

        return bool(self.networks) and oauth_config.address_allowed(
            general.normalize_client_address(str(address)), self.networks
        )

    def client_address(self, scope):
        """Returns the client address a request was forwarded for.

        Args:
            scope (dict): The ASGI scope of an HTTP or WebSocket request.

        Returns:
            The client's IP address as a string, or None when the request is
            to be left as it arrived.
        """
        peer = (scope.get("client") or (None,))[0]
        try:
            peer = ipaddress.ip_address(peer)
        except ValueError:
            return None
        if not self.trusted(peer):
            return None

        values = [
            value.decode("latin-1")
            for name, value in scope.get("headers") or ()
            if name.lower() == b"x-forwarded-for"
        ]
        if not values:
            return None

        entries = [entry.strip() for entry in ",".join(values).split(",")]
        client = None
        for entry in reversed(entries):
            try:
                client = ipaddress.ip_address(entry)
            except ValueError:
                return None
            if not self.trusted(client):
                break

        # The first address that is not a trusted proxy or, when every hop is
        # one, the leftmost, as far back as the chain goes.
        mapped = getattr(client, "ipv4_mapped", None)

        return str(mapped or client)

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            address = self.client_address(scope)
            if address is not None:
                scope = dict(scope)
                scope["client"] = (address, 0)

        await self.app(scope, receive, send)
def add_landing_page(starlette_app) -> None:
    """Serves a landing page at ``/``, where the SDK's app answers Not Found.

    Also serves ``/favicon.svg`` and ``/favicon.ico``, which the landing page
    and the sign-in pages link. Appended after the app's own routes, so an MCP
    endpoint served at ``/`` keeps the path.

    Args:
        starlette_app: The app ``streamable_http_app()`` built.

    Returns:
        None
    """
    from starlette.routing import Route

    from mcp_plugin.lib.oauth_builtin import icon, landing_page

    starlette_app.router.routes.extend([
        Route("/", endpoint=landing_page, methods=["GET"]),
        Route("/favicon.svg", endpoint=icon, methods=["GET"]),
        Route("/favicon.ico", endpoint=icon, methods=["GET"]),
    ])


def _dialable_host_names(host: str) -> list:
    """Returns the names a client can reach a server bound to ``host`` by.

    These become the allowed values of the Host header. Which spelling a client
    dials is its own choice, so all of them have to be accepted: a loopback
    server answers to ``127.0.0.1``, ``localhost`` and ``[::1]`` alike.

    Args:
        host (str): The host the server binds to.

    Returns:
        The list of host names, without ports.
    """
    if general.is_wildcard_host(host):
        # Bound to every interface: reachable at loopback and under this
        # machine's own name and addresses. A name that merely resolves here -
        # a DNS alias, or the name of a proxy in front - cannot be derived and
        # has to be named with the allowed_hosts option.
        import socket

        names = list(general.LOOPBACK_HOST_NAMES)
        for name in (socket.gethostname(), socket.getfqdn()):
            if name and name not in names:
                names.append(name)

        try:
            for info in socket.getaddrinfo(socket.gethostname(), None):
                address = info[4][0]
                # An IPv6 address is bracketed in a Host header.
                if ":" in address:
                    address = f"[{address}]"
                if address not in names:
                    names.append(address)
        except OSError:
            # Unresolvable hostname: the loopback names and the hostname
            # itself are all that can be offered.
            pass

        return names

    if general.is_loopback_host(host):
        # Every loopback spelling reaches the same server, whichever one it was
        # bound with. This also covers the addresses beyond 127.0.0.1 in
        # 127.0.0.0/8, which a client still reaches as one of these three.
        return list(general.LOOPBACK_HOST_NAMES)

    # A specific address or name: exactly that, bracketing a bare IPv6 address
    # as a Host header would carry it.
    host = host.strip()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"

    return [host]


def _transport_security_settings(host: str, port: int, allowed_hosts=()):
    """Builds the DNS-rebinding protection for the host being bound.

    Without this the protection is decided by the SDK, and the way it decides
    is worth not depending on: ``streamable_http_app`` turns it on only when no
    settings are passed AND the host is exactly one of ``"127.0.0.1"``,
    ``"localhost"`` or ``"::1"``. It is a case-sensitive comparison of literal
    strings, so ``LOCALHOST``, ``[::1]`` or any other address in 127.0.0.0/8
    silently serves with NO Host or Origin validation at all - and so does
    every non-loopback bind, which is where it would matter most. Passing
    settings explicitly takes that decision away from a string match.

    What it protects against: the server has no authentication (see
    :func:`_warn_if_reachable_from_the_network`), so a page in a browser that
    can reach it could otherwise drive the database tools. It cannot read the
    responses cross-origin, but a DNS-rebinding attack removes even that limit
    by resolving the attacker's own name to the address the server is on, which
    makes the page same-origin with it. Validating the Host header defeats
    that: the browser sends the name the page was loaded from, which is not one
    the server answers to.

    Requests without an Origin header stay allowed, as that is every non-browser
    client - a browser sets Origin on the POSTs the MCP transport makes.

    Args:
        host (str): The host the server binds to.
        port (int): The port the server listens on.
        allowed_hosts: Additional Host header values to accept, for a server
            reachable under a name that cannot be derived from the bind
            address - through a proxy, a port forward or a DNS alias.

    Returns:
        The TransportSecuritySettings to serve with.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    names = _dialable_host_names(host)

    hosts = []
    origins = []
    for name in names:
        # Both the bare name, as sent when the port is the scheme's default,
        # and the name at the port actually being served.
        for value in (name, f"{name}:{port}"):
            if value not in hosts:
                hosts.append(value)

        # Any port, since a browser page served from this same host is as
        # trusted as any other local client - and no more.
        for scheme in ("http", "https"):
            origins.extend((f"{scheme}://{name}", f"{scheme}://{name}:*"))

    for name in allowed_hosts or ():
        name = str(name).strip()
        if not name or name in hosts:
            continue
        hosts.append(name)
        # An entry may already carry a port; offer both forms as an origin.
        for scheme in ("http", "https"):
            origins.extend((f"{scheme}://{name}", f"{scheme}://{name}:*"))

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def _serve_stdio(mcp_server) -> None:
    """Serves the MCP server over stdio, protecting the JSON-RPC stream.

    In stdio mode the JSON-RPC messages are exchanged over the process stdout.
    Any other output produced while a tool runs (shell progress messages,
    Python prints, or C-level writes to file descriptor 1) would corrupt that
    stream. To prevent this, the real stdout is duplicated and handed to the
    MCP transport, then file descriptor 1 and Python's ``sys.stdout`` are
    redirected to stderr for the lifetime of the server so stray output can
    never reach the client.

    Args:
        mcp_server: The MCPServer instance to serve.

    Returns:
        None
    """
    import io

    import anyio
    from mcp.server.stdio import stdio_server

    # Reserve the real stdout (fd 1) for the protocol.
    protocol_fd = os.dup(1)
    protocol_stream = io.TextIOWrapper(
        os.fdopen(protocol_fd, "wb"), encoding="utf-8"
    )

    # Redirect fd 1 (C-level writes) and Python's sys.stdout to stderr so that
    # any output produced while serving cannot corrupt the protocol stream.
    saved_sys_stdout = sys.stdout
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    async def _run():
        # stdio_server does not close the stream we pass in.
        async with stdio_server(stdout=anyio.wrap_file(protocol_stream)) as (
            read_stream,
            write_stream,
        ):
            await mcp_server._lowlevel_server.run(
                read_stream,
                write_stream,
                mcp_server._lowlevel_server.create_initialization_options(),
            )

    try:
        anyio.run(_run)
    finally:
        # Restore fd 1 from the reserved copy, then restore sys.stdout and
        # release the reserved stream (which closes protocol_fd).
        os.dup2(protocol_fd, 1)
        sys.stdout = saved_sys_stdout
        protocol_stream.close()
