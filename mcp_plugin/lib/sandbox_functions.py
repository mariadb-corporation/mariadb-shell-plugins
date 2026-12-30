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

"""MCP tools for working with local MariaDB sandbox instances.

These tools wrap the shell's ``sandbox`` global object, which deploys and
manages self-contained server instances under ``<sandboxDir>/<port>`` for local
testing and development.

Sandbox instances are only meant to run on the local machine and are not
accessible from external networks.

Path arguments are authorized through
:func:`mcp_plugin.lib.general.require_allowed_path`, which may ask the user - via
MCP elicitation - to trust a path that is not yet allowed.

A sandbox can have a MariaDB REST Daemon, set up with ``restd.run_action``
in ``<sandboxDir>/<port>/mariadb-restd``. It follows the sandbox: started after
it, stopped before it, and stopped before the sandbox's folder is deleted with
it (see :mod:`mcp_plugin.lib.restd`). That holds whether or not the restd group
is served, so a daemon is never left running on a deleted folder.

Two tools serve all of it, as clients limit how many may be active at once:
``sandbox.get_info`` reads and ``sandbox.run_action`` changes.

A sandbox normally runs whatever server binary is on the PATH. The action
``deploy`` can be asked for a particular version instead, and the detail
``available_versions`` says which ones can be had; both are served
by :mod:`mcp_plugin.lib.sandbox_servers`, which is also what downloads a version
this machine does not have yet.
"""

# cSpell:ignore mysqlsh MariaDB mcpserver sandboxlib mariadbd openssl

import contextlib
import os
import secrets
import string
from typing import Optional

from mcp_plugin.lib import config, general, restd, sandbox_servers
from mcp_plugin.lib.tool_registrar import check_arguments, register_with_gui_argument, tool_error, tool_registrar

# How a resolved server's origin reads in the message a deploy answers
# with. Worth saying: "downloaded now" is the difference between a deploy that
# took two seconds and one that took two minutes, and only the server knows
# which happened.
_SERVER_SOURCE_DESCRIPTIONS = {
    sandbox_servers.SOURCE_PATH: "found on the PATH",
    sandbox_servers.SOURCE_INSTALLED: "already downloaded",
    sandbox_servers.SOURCE_DOWNLOADED: "downloaded now",
}


# Letters and digits only: the password must survive a connection URI, an
# option file and a shell command line unquoted, and 24 of them carry about
# 140 bits.
_GENERATED_PASSWORD_ALPHABET = string.ascii_letters + string.digits
_GENERATED_PASSWORD_LENGTH = 24


def _generate_password() -> str:
    """A random root password for a sandbox whose caller passed none."""
    return "".join(
        secrets.choice(_GENERATED_PASSWORD_ALPHABET)
        for _ in range(_GENERATED_PASSWORD_LENGTH)
    )


def _is_listening(port: int) -> bool:
    """Returns True if something accepts TCP connections on localhost:port.

    The same check the shell's sandbox makes to decide whether an instance is
    running, so a status reported here agrees with what the actions stop and
    delete will find.
    """
    return restd.is_listening(port)


# What each detail of sandbox.get_info needs, and what it takes besides.
_INFO_DETAILS = {
    "instances": ((), ("port", "sandbox_dir")),
    "instance": (("port",), ("sandbox_dir", "mariadbd_path")),
    "available_versions": ((), ("series",)),
}
# The same for each action of sandbox.run_action, of what not every action takes.
_ACTIONS = {
    "deploy": ((), ("password", "mariadbd_path", "timeout", "server_version", "allow_root_from", "server_id", "ssl",
                    "openssl_path", "mariadbd_options", "mcp_access")),
    "start": ((), ("mariadbd_path", "timeout")),
    "stop": ((), ("password", "timeout")),
    "kill": ((), ()),
    "delete": ((), ()),
}

# The lines of sandbox.run_action's description only a --gui server gives.
# Which list a sandbox's connection goes into is a choice only the MariaDB
# VS Code extension can make: its own list exists for it alone. Without
# --gui the function keeps the shared list, which is where an agent's
# sandbox has to go for the agent to open it.
_MCP_ACCESS_DOC = """            mcp_access: deploy: whether the connection registered for the
                instance goes into the shared MCP connection list, which every
                MCP client on this machine can open (the default), or into the
                MariaDB VS Code extension's own list only.
"""


def register_sandbox_tools(server, function_groups=()) -> None:
    """Registers the sandbox management tools on the given server.

    Args:
        server: The MCPServer instance to register the tools on.
        function_groups (list): All function groups being served. Unused here,
            as none of the sandbox tools depend on another group.

    Returns:
        None
    """
    from mcp.server.mcpserver import Context
    from mysqlsh.globals import sandbox, shell

    tool = tool_registrar(server)

    def _options(**pairs) -> dict:
        """Builds an options dict, dropping keys whose value is None."""
        return {key: value for key, value in pairs.items() if value is not None}

    def _restd_dirs(port: int, sandbox_dir: Optional[str]) -> list:
        """The folders of the sandbox's REST Daemons: one per metadata schema."""
        base_dir = sandbox_dir or shell.options["sandboxDir"]
        return restd.sandbox_deployment_dirs(base_dir, port)

    def _follow_restd(port: int, sandbox_dir: Optional[str], act) -> list:
        """Does the same to each of a sandbox's REST Daemons.

        A daemon that fails is reported, not raised: the sandbox's own
        change goes on either way.

        Returns:
            list: Per daemon, what restd.status reports of it, plus 'error'
            (None where it worked).
        """
        outcomes = []
        for restd_dir in _restd_dirs(port, sandbox_dir):
            outcome = {"directory": restd_dir}
            try:
                outcome.update(act(restd_dir))
                outcome["error"] = None
            except Exception as error:  # noqa: BLE001 - reported, not fatal
                with contextlib.suppress(Exception):
                    outcome.update(restd.status(restd_dir))
                outcome["error"] = str(error)
            outcomes.append(outcome)
        return outcomes

    def _sandbox_connection_uri(port: int) -> str:
        """Returns the connection URI for the root account of a sandbox.

        Spelled as it normalizes, scheme included, so that the key deploy
        stores is the one everything else resolves to.
        """
        return f"{config.DEFAULT_CONNECTION_SCHEME}://root@127.0.0.1:{port}"

    def _stored_root_password(port: int) -> Optional[str]:
        """The root password deploy stored for a sandbox, or None.

        None when the instance has no registered connection - deployed by
        hand, or its connection deleted since - and the shell then does
        without one, as it always did. Also None when the lookup fails, for
        example because the connection is configured twice under two
        spellings: the password is a convenience, never a reason to fail.
        """
        # deploy always stores a secret, "" included, so one that cannot be
        # read was deleted from the store since. The shell then does without
        # a password, as for a sandbox deployed by hand.
        with contextlib.suppress(Exception):
            found = config.find_connection(
                _sandbox_connection_uri(port),
                kinds=config.SUPPORTED_CONNECTION_KINDS,
            )
            if found is not None:
                return config.get_connection_password(*found)
        return None

    # The actions. Paths and executables are authorized by run_action.

    def _deploy(
        port, sandbox_dir, password, allow_root_from, server_id, ssl, openssl_path, server_version, mariadbd_path,
        mariadbd_options, timeout, mcp_access,
    ) -> dict:
        """Deploys an instance, on the server found or downloaded where a
        version was asked for, and registers its connection."""
        # Generated here, not by the agent: a password the agent made up sits
        # in its tool call, and so in the transcript and the client's logs.
        # "" is kept: it is the explicit request for a root without one.
        if password is None:
            password = _generate_password()

        resolved = None
        if server_version is not None:
            resolved = sandbox_servers.resolve(server_version)
            mariadbd_path = resolved.mariadbd_path

        sandbox.deploy(
            port,
            _options(
                password=password,
                sandboxDir=sandbox_dir,
                allowRootFrom=allow_root_from,
                serverId=server_id,
                ssl=bool(ssl),
                opensslPath=openssl_path,
                mariadbdPath=mariadbd_path,
                mariadbdOptions=mariadbd_options,
                timeout=timeout,
            ),
        )

        # Register the instance as a configured connection so it shows up in
        # db.list_connections and can be opened with db.connect. The root
        # password deploy set, given or generated, is stored with it. It is filed in the
        # Sandboxes folder, which only the VS Code extension shows; to an agent
        # the folder is invisible.
        #
        # Into the shared MCP list unless the extension asked otherwise: an
        # agent deploying a sandbox has to be able to open it, and without
        # --gui there is no other list to put it in.
        config.store_connection(
            _sandbox_connection_uri(port),
            password,
            kind=(
                config.CONNECTION_KIND_MCP
                if mcp_access is not False
                else config.CONNECTION_KIND_GUI
            ),
            path=config.SANDBOX_CONNECTION_PATH,
        )

        if resolved is None:
            return {"message": f"Sandbox instance deployed and started on port {port}.", "restd": []}

        message = (
            f"Sandbox instance deployed and started on port {port}, running "
            f"MariaDB {resolved.version} "
            f"({_SERVER_SOURCE_DESCRIPTIONS[resolved.source]})."
        )
        if resolved.mariadbd_path is not None:
            # The action start takes no server_version, and the server this
            # instance was built with is not the one on the PATH - so say what
            # it takes to start this instance again after it is stopped.
            #
            # Stopping needs no such help since shell 26.9.2: it no
            # longer depends on a server being on the PATH.
            message += (
                " To start it again later, pass "
                f"mariadbd_path='{resolved.mariadbd_path}' to the action start."
            )

        return {"message": message, "restd": []}

    def _start(port, sandbox_dir, mariadbd_path, timeout) -> dict:
        """Starts an instance, and its REST Daemons after it."""
        sandbox.start(
            port,
            _options(
                sandboxDir=sandbox_dir,
                mariadbdPath=mariadbd_path,
                timeout=timeout,
            ),
        )
        message = f"Sandbox instance on port {port} started."

        # After the server: the daemon reads the REST metadata as it starts.
        # A daemon that does not come up leaves the sandbox started; the
        # message says why, and restd.run_action can start it again.
        outcomes = _follow_restd(
            port, sandbox_dir, lambda restd_dir: restd.start(None, restd_dir)
        )
        for outcome in outcomes:
            if outcome["error"] is None:
                message += f" Its REST Daemon serves {outcome['url']}."
            else:
                message += f" Its REST Daemon did not start: {outcome['error']}"

        return {"message": message, "restd": outcomes}

    def _stop(port, sandbox_dir, password, timeout) -> dict:
        """Stops an instance, and its REST Daemons before it."""
        # The shell signals a POSIX server to stop and shuts any other down
        # over the client protocol, as root. Only then is the secret store
        # read: elsewhere the shell would ignore the password.
        if password is None and os.name != "posix":
            password = _stored_root_password(port)
        # Before the server, which it would otherwise keep reconnecting to.
        # A daemon that will not stop does not keep the server running.
        outcomes = _follow_restd(port, sandbox_dir, restd.stop)
        sandbox.stop(
            port,
            _options(
                sandboxDir=sandbox_dir,
                password=password,
                timeout=timeout,
            ),
        )
        return {
            "message": f"Sandbox instance on port {port} stopped.",
            "restd": outcomes,
        }

    def _kill(port, sandbox_dir) -> dict:
        """Kills an instance's process, after stopping its REST Daemons."""
        outcomes = _follow_restd(port, sandbox_dir, restd.stop)
        sandbox.kill(port, _options(sandboxDir=sandbox_dir))
        return {
            "message": f"Sandbox instance on port {port} killed.",
            "restd": outcomes,
        }

    def _delete(port, sandbox_dir) -> dict:
        """Deletes a stopped instance with its REST Daemons and connection."""
        # The daemon's folder is inside the sandbox's, so deleting the sandbox
        # deletes it - but a running daemon would be left serving from a
        # folder that is gone, and on Windows would keep the delete from
        # finishing. Not while the server runs, though: then the delete is
        # refused, and the daemon is left as it was.
        outcomes = []
        if not _is_listening(port):
            outcomes = _follow_restd(port, sandbox_dir, restd.stop)
        sandbox.delete(port, _options(sandboxDir=sandbox_dir))

        # Remove the connection registered for this instance by deploy, if any,
        # from whichever list it went into - the shared one, or the extension's
        # own when it was deployed without MCP access. Resolved rather than
        # compared: an instance deployed before the scheme was kept is stored
        # under the spelling of that day.
        for kind in config.SUPPORTED_CONNECTION_KINDS:
            uri = config.resolve_connection_uri(
                _sandbox_connection_uri(port), kind
            )
            if uri is not None:
                config.delete_connection(uri, kind)

        return {
            "message": f"Sandbox instance on port {port} deleted.",
            "restd": outcomes,
        }

    async def run_action(
        ctx: Context,
        action: str,
        port: int,
        sandbox_dir: Optional[str] = None,
        password: Optional[str] = None,
        server_version: Optional[str] = None,
        mariadbd_path: Optional[str] = None,
        mariadbd_options: Optional[list] = None,
        allow_root_from: Optional[str] = None,
        server_id: Optional[int] = None,
        ssl: Optional[bool] = None,
        openssl_path: Optional[str] = None,
        timeout: Optional[int] = None,
        mcp_access: Optional[bool] = None,
    ) -> dict:
        """Deploys, starts, stops, kills or deletes a MariaDB sandbox instance: a local server for development and tests.

        A deployed instance is a plain standalone server on localhost with a
        random root password, left running. It is registered as a connection
        that db.connect opens, its root password kept in the secret store:
        work with it through the db.* tools, never by running the mariadb
        client or mariadb-shell from a shell.

        Args:
            action: deploy: creates an instance and starts it.
                start: starts a stopped one, then its REST Daemons if it has
                any.
                stop: shuts one down gracefully, its REST Daemons first.
                kill: ends its process at once; prefer stop.
                delete: deletes a stopped instance with its data, its REST
                Daemons and its connection.
            port: The port of the instance.
            sandbox_dir: The folder it is in, or to deploy it in. Leave empty
                for the default sandbox path.
            password: deploy, stop. Leave this out: a deploy generates a
                random root password, stored with the connection and never
                shown, and db.connect and stop work without it. Pass one only
                when the user explicitly asks for a particular root password,
                and never repeat it in a command, a file or a reply. Never
                pass an empty string unless the user explicitly asks: root
                then has no password, and with the default allow_root_from
                anyone who can reach the port logs in.
            server_version: deploy: the MariaDB server version to run:
                '11.8.9', '11.8' (the latest patch release of that series) or
                '11' (the latest release of that major version). The server on
                the PATH is used when it satisfies the request, else a copy
                already downloaded, else the package is downloaded first (a
                few hundred megabytes). sandbox.get_info lists the versions on
                offer. Leave empty for the server on the PATH. Not with
                mariadbd_path.
            mariadbd_path: deploy, start: path to the mariadbd binary or its
                installation directory. It is run, so it must lie within the
                allowed paths.
            mariadbd_options: deploy: additional server options for the
                [mysqld] section, as 'option=value' strings.
            allow_root_from: deploy: host pattern for a remote root account to
                create. Defaults to '%'. Set to an empty string to skip
                creating it.
            server_id: deploy: server_id value for the instance.
            ssl: deploy: whether to generate certificates and enable TLS.
                Defaults to false, so that openssl is not needed.
            openssl_path: deploy: path to the openssl executable or its
                directory. It is run, so it must lie within the allowed paths.
            timeout: deploy, start, stop: seconds to wait. Defaults to 60.
{gui_argument_doc}

        Returns:
            'message', confirming what was done - for a deploy naming the
            server version where one was requested - and 'restd', one entry
            per REST Daemon of the sandbox: its 'directory', 'port', 'url',
            'status' and 'log_path', and 'error' where the daemon failed (the
            action on the instance is done all the same).
        """
        check_arguments("action", action, _ACTIONS, {
            "password": password, "server_version": server_version, "mariadbd_path": mariadbd_path,
            "mariadbd_options": mariadbd_options, "allow_root_from": allow_root_from, "server_id": server_id,
            "ssl": ssl, "openssl_path": openssl_path, "timeout": timeout, "mcp_access": mcp_access})
        # Both name the server to run, so honouring both is impossible and
        # silently preferring one would deploy a version the client did not ask
        # for and has no way of noticing.
        if server_version is not None and mariadbd_path is not None:
            raise tool_error(
                "server_version and mariadbd_path cannot be combined: both say "
                "which server to run. Pass server_version to have the right "
                "one found or downloaded, or mariadbd_path to use a specific "
                "binary."
            )
        await general.require_allowed_path(ctx, sandbox_dir)
        await general.require_allowed_executable(ctx, mariadbd_path)
        if ssl:
            # Only run when certificates are generated.
            await general.require_allowed_executable(ctx, openssl_path)

        run = {
            "deploy": lambda: _deploy(
                port, sandbox_dir, password, allow_root_from, server_id, ssl, openssl_path, server_version,
                mariadbd_path, mariadbd_options, timeout, mcp_access),
            "start": lambda: _start(port, sandbox_dir, mariadbd_path, timeout),
            "stop": lambda: _stop(port, sandbox_dir, password, timeout),
            "kill": lambda: _kill(port, sandbox_dir),
            "delete": lambda: _delete(port, sandbox_dir),
        }
        return run[action]()

    register_with_gui_argument(
        tool, "sandbox.run_action", run_action, "mcp_access", _MCP_ACCESS_DOC, destructive=True
    )

    def _instance_ports(base_dir: str, port: Optional[int]) -> list:
        """The ports with an instance in a sandbox path: all, or the one asked about."""
        # The shell has no listing of its own, so its layout is read directly:
        # an instance is a <sandboxDir>/<port> directory holding a my.cnf, the
        # same test the shell's sandbox.version applies. The boilerplate data
        # directory the shell keeps beside the instances has no numeric name.
        def is_instance(name: str) -> bool:
            return name.isdigit() and os.path.isfile(
                os.path.join(base_dir, name, "my.cnf")
            )

        # No directory is walked for one port: it alone is looked at.
        if port is not None:
            return [port] if is_instance(str(port)) else []
        try:
            entries = os.listdir(base_dir)
        except FileNotFoundError:
            return []
        return sorted(int(entry) for entry in entries if is_instance(entry))

    @tool(name="sandbox.get_info", read_only=True)
    async def get_info(
        ctx: Context,
        detail: str = "instances",
        port: Optional[int] = None,
        sandbox_dir: Optional[str] = None,
        mariadbd_path: Optional[str] = None,
        series: Optional[str] = None,
    ) -> dict:
        """Reads the MariaDB sandbox instances deployed on this machine, or the server versions one can be deployed with.

        Args:
            detail: What to read.
                instances (the default): the instances in the sandbox path,
                ordered by port, each with its port, its server version as
                major.minor.patch (null if it cannot be determined) and its
                status, running or stopped. Each one is asked for its version,
                so pass a port to look at that one alone.
                instance: the one on port, with its vendor (MariaDB or MySQL,
                null if it cannot be determined) too.
                available_versions: the MariaDB versions the action deploy of
                sandbox.run_action can be asked for on this platform, oldest
                first: the latest patch release of every series, or with
                series every release below it. One that is not on this machine
                yet is downloaded by the deploy. maturity gives, for those of
                them that are a Preview or RC of MariaDB's next release, that
                word ({"13.2.1": "RC"}); the others are GA. A bare major
                version deploys a Preview or RC only when that major has
                nothing else.
            port: instances, instance: the port of the one to report.
            sandbox_dir: instances, instance: the folder to look in. Leave
                empty for the default sandbox path; an instance deployed with
                a sandbox_dir is found only there.
            mariadbd_path: instance: path to the mariadbd binary or its
                installation directory. It is run, so it must lie within the
                allowed paths.
            series: available_versions: a major.minor version (for example
                '11.8') or a major version (for example '11').

        Returns:
            An object holding the answer under the detail's name: a list, or
            for instance an object. A port without a sandbox is an empty list,
            or null for instance.
        """
        check_arguments("detail", detail, _INFO_DETAILS, {
            "port": port, "sandbox_dir": sandbox_dir, "mariadbd_path": mariadbd_path, "series": series})
        if detail == "available_versions":
            versions = sandbox_servers.available_versions(series)
            return {detail: versions, "maturity": sandbox_servers.version_maturity(versions)}

        await general.require_allowed_path(ctx, sandbox_dir)
        await general.require_allowed_executable(ctx, mariadbd_path)
        base_dir = os.path.abspath(
            os.path.expanduser(sandbox_dir or shell.options["sandboxDir"])
        )
        options = _options(sandboxDir=base_dir, mariadbdPath=mariadbd_path)

        def read() -> list:
            return [
                {
                    "port": found,
                    "version": sandbox.version(found, options),
                    "status": "running" if _is_listening(found) else "stopped",
                }
                for found in _instance_ports(base_dir, port)
            ]

        # In a thread, as it starts a server binary per instance.
        import anyio.to_thread

        instances = await anyio.to_thread.run_sync(read)
        if detail == "instances":
            return {detail: instances}
        if not instances:
            return {detail: None}
        return {detail: {**instances[0], "vendor": sandbox.vendor(port, options)}}
