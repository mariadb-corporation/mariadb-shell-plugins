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

A sandbox can have a MariaDB REST Daemon, set up with ``restd.configure_restd``
in ``<sandboxDir>/<port>/mariadb-restd``. It follows the sandbox: started after
it, stopped before it, and stopped before the sandbox's folder is deleted with
it (see :mod:`mcp_plugin.lib.restd`). That holds whether or not the restd group
is served, so a daemon is never left running on a deleted folder.

A sandbox normally runs whatever server binary is on the PATH. ``sandbox.deploy``
can be asked for a particular version instead, and
``sandbox.list_available_versions`` says which ones can be had; both are served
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
from mcp_plugin.lib.tool_registrar import register_with_gui_argument, tool_error, tool_registrar

# How a resolved server's origin reads in the message sandbox.deploy answers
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
    running, so a status reported here agrees with what sandbox.stop and
    sandbox.delete will find.
    """
    return restd.is_listening(port)


# The lines of sandbox.deploy's description only a --gui server gives.
# Which list a sandbox's connection goes into is a choice only the MariaDB
# VS Code extension can make: its own list exists for it alone. Without
# --gui the function keeps the shared list, which is where an agent's
# sandbox has to go for the agent to open it.
_MCP_ACCESS_DOC = """            mcp_access: Whether the connection registered for the instance
                goes into the shared MCP connection list, which every MCP
                client on this machine can open (the default), or into the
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

    # Sync, and with no ``ctx``: it touches no path and asks the user nothing,
    # so it needs neither the request context nor a coroutine. It reads one
    # small file that ships with the plugin.
    @tool(name="sandbox.list_available_versions", read_only=True)
    def list_available_versions(series: Optional[str] = None) -> list:
        """Lists the MariaDB server versions sandbox.deploy can be asked for.

        By default one version per release series - the latest patch release of
        each. Pass a series to see every release published below it instead.

        Only versions with a package built for this machine's platform are
        listed. A version that is listed can always be deployed: if it is not
        on this machine already, sandbox.deploy downloads it.

        Args:
            series: A major.minor version (for example '11.8') to list its
                patch releases, or a major version (for example '11') to list
                every release under it. Leave empty to list the latest patch
                release of every series.

        Returns:
            The versions as 'major.minor.patch' strings, oldest first.
        """
        return sandbox_servers.available_versions(series)

    async def deploy(
        ctx: Context,
        port: int,
        password: Optional[str] = None,
        sandbox_dir: Optional[str] = None,
        allow_root_from: Optional[str] = None,
        server_id: Optional[int] = None,
        ssl: bool = False,
        openssl_path: Optional[str] = None,
        server_version: Optional[str] = None,
        mariadbd_path: Optional[str] = None,
        mariadbd_options: Optional[list] = None,
        timeout: Optional[int] = None,
        mcp_access: bool = True,
    ) -> str:
        """Deploys a new MariaDB sandbox instance on localhost.

        A plain standalone instance of the server on the PATH, at
        mariadbd_path or of the requested server_version is started with a
        random root password and left running. It is registered as a
        connection that db.connect opens, its root password kept in the
        secret store: work with it through the db.* tools, never by running
        the mariadb client or mariadb-shell from a shell.

        Args:
            port: The port the new instance will listen on.
            password: Leave this out: a random root password is generated,
                stored with the connection and never shown, and db.connect
                opens the instance without it. Pass one only when the user
                explicitly asks for a particular root password, and never
                repeat it in a command, a file or a reply. Never pass an
                empty string unless the user explicitly asks: root then has
                no password, and with the default allow_root_from anyone who
                can reach the port logs in.
            sandbox_dir: Path to deploy in. Leave empty for the default
                sandbox path.
            allow_root_from: Host pattern for a remote root account to create.
                Defaults to '%'. Set to an empty string to skip creating it.
            server_id: server_id value for the instance.
            ssl: Whether to generate certificates and enable TLS. Defaults
                to False, so that openssl is not needed.
            openssl_path: Path to the openssl executable or its directory.
                It is run, so it must lie within the allowed paths.
            server_version: The MariaDB server version to run: '11.8.9',
                '11.8' (the latest patch release of that series) or '11'
                (the latest release of that major version). The server on
                the PATH is used when it satisfies the request, else a copy
                already downloaded, else the package is downloaded first
                (a few hundred megabytes). sandbox.list_available_versions
                lists the versions on offer. Leave empty for the server on
                the PATH. Not with mariadbd_path.
            mariadbd_path: Path to the mariadbd binary or its
                installation directory. It is run, so it must lie within
                the allowed paths.
            mariadbd_options: Additional server options for the [mysqld]
                section, as 'option=value' strings.
            timeout: Seconds to wait for the instance to start. Defaults to 60.
{gui_argument_doc}

        Returns:
            A message confirming the deployment, naming the server version it
            runs when one was requested.
        """
        await general.require_allowed_path(ctx, sandbox_dir)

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
        await general.require_allowed_executable(ctx, mariadbd_path)
        if ssl:
            # Only run when certificates are generated.
            await general.require_allowed_executable(ctx, openssl_path)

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
                ssl=ssl,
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
                if mcp_access
                else config.CONNECTION_KIND_GUI
            ),
            path=config.SANDBOX_CONNECTION_PATH,
        )

        if resolved is None:
            return f"Sandbox instance deployed and started on port {port}."

        message = (
            f"Sandbox instance deployed and started on port {port}, running "
            f"MariaDB {resolved.version} "
            f"({_SERVER_SOURCE_DESCRIPTIONS[resolved.source]})."
        )
        if resolved.mariadbd_path is not None:
            # sandbox.start takes no server_version, and the server this
            # instance was built with is not the one on the PATH - so say what
            # it takes to start this instance again after it is stopped.
            #
            # sandbox.stop needs no such help since shell 26.9.2: it no
            # longer depends on a server being on the PATH.
            message += (
                " To start it again later, pass "
                f"mariadbd_path='{resolved.mariadbd_path}' to sandbox.start."
            )

        return message

    register_with_gui_argument(
        tool, "sandbox.deploy", deploy, "mcp_access", _MCP_ACCESS_DOC
    )

    @tool(name="sandbox.start")
    async def start(
        ctx: Context,
        port: int,
        sandbox_dir: Optional[str] = None,
        mariadbd_path: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> dict:
        """Starts an existing MariaDB sandbox instance on localhost.

        Its REST Daemons, if it has any, are started after it.

        Args:
            port: The port of the instance to start.
            sandbox_dir: Path where the instance is located.
            mariadbd_path: Path to the mariadbd binary or its
                installation directory. It is run, so it must lie within
                the allowed paths.
            timeout: Seconds to wait for the instance to start. Defaults to 60.

        Returns:
            'message', confirming the instance was started, and 'restd', one
            entry per REST Daemon of the sandbox: its 'directory', 'port',
            'url', 'status' and 'log_path', and 'error' where it did not
            start (the instance is started all the same).
        """
        await general.require_allowed_path(ctx, sandbox_dir)
        await general.require_allowed_executable(ctx, mariadbd_path)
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
        # message says why, and restd.start_restd can try again.
        outcomes = _follow_restd(
            port, sandbox_dir, lambda restd_dir: restd.start(None, restd_dir)
        )
        for outcome in outcomes:
            if outcome["error"] is None:
                message += f" Its REST Daemon serves {outcome['url']}."
            else:
                message += f" Its REST Daemon did not start: {outcome['error']}"

        return {"message": message, "restd": outcomes}

    @tool(name="sandbox.stop")
    async def stop(
        ctx: Context,
        port: int,
        sandbox_dir: Optional[str] = None,
        password: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> dict:
        """Gracefully stops a running sandbox instance on localhost.

        Its REST Daemons, if it has any, are stopped before it.

        Args:
            port: The port of the instance to stop.
            sandbox_dir: Path where the instance is located.
            password: Leave this out: the root password stored when the
                instance was deployed is used (on Windows, to request the
                shutdown).
            timeout: Seconds to wait for the instance to stop. Defaults to 60.

        Returns:
            'message', confirming the instance was stopped, and 'restd', one
            entry per REST Daemon of the sandbox, as sandbox.start has them.
        """
        await general.require_allowed_path(ctx, sandbox_dir)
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

    @tool(name="sandbox.kill")
    async def kill(ctx: Context, port: int, sandbox_dir: Optional[str] = None) -> dict:
        """Forcefully kills the process of a running sandbox instance.

        Use sandbox.stop for a graceful shutdown.

        Args:
            port: The port of the instance to kill.
            sandbox_dir: Path where the instance is located.

        Returns:
            'message', confirming the instance was killed, and 'restd', one
            entry per REST Daemon of the sandbox, as sandbox.start has them.
        """
        await general.require_allowed_path(ctx, sandbox_dir)
        outcomes = _follow_restd(port, sandbox_dir, restd.stop)
        sandbox.kill(port, _options(sandboxDir=sandbox_dir))
        return {
            "message": f"Sandbox instance on port {port} killed.",
            "restd": outcomes,
        }

    @tool(name="sandbox.delete")
    async def delete(ctx: Context, port: int, sandbox_dir: Optional[str] = None) -> dict:
        """Deletes an existing sandbox instance on localhost.

        The instance must be stopped before it can be deleted. Its REST
        Daemon, if it has one, is stopped and deleted with it.

        Args:
            port: The port of the instance to delete.
            sandbox_dir: Path where the instance is located.

        Returns:
            'message', confirming the instance was deleted, and 'restd', one
            entry per REST Daemon deleted with it, as sandbox.start has them.
        """
        await general.require_allowed_path(ctx, sandbox_dir)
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

    # Sync, and with no ctx or sandbox_dir: it only ever looks in the default
    # sandbox path, so there is no path to authorize and nothing to ask.
    @tool(name="sandbox.list_instances", read_only=True)
    def list_instances(port: Optional[int] = None) -> list:
        """Lists the sandbox instances deployed in the default sandbox path.

        Instances deployed with an explicit sandbox_dir are not listed.

        Listing every instance asks each one for its version and probes its
        port, so pass a port to look at that one instance alone - after
        starting, stopping or deploying it, say.

        Args:
            port: The port of the one instance to report. Leave empty to list
                every instance.

        Returns:
            One object per instance, ordered by port, each with its 'port', its
            server 'version' as major.minor.patch (None if it cannot be
            determined) and its 'status', 'running' or 'stopped'. With a port,
            a list of that one instance, or an empty list when there is no
            sandbox on it.
        """
        # The shell has no listing of its own, so its layout is read directly:
        # an instance is a <sandboxDir>/<port> directory holding a my.cnf, the
        # same test sandbox.version applies. The boilerplate data directory
        # the shell keeps beside the instances has no numeric name.
        base_dir = os.path.abspath(
            os.path.expanduser(shell.options["sandboxDir"])
        )

        def is_instance(name: str) -> bool:
            return name.isdigit() and os.path.isfile(
                os.path.join(base_dir, name, "my.cnf")
            )

        if port is not None:
            # A list either way, so a caller reads one answer the way it
            # reads all of them. No directory is walked: the one asked about
            # is the only one looked at.
            ports = [port] if is_instance(str(port)) else []
        else:
            try:
                entries = os.listdir(base_dir)
            except FileNotFoundError:
                return []
            ports = sorted(int(entry) for entry in entries if is_instance(entry))

        return [
            {
                "port": port,
                "version": sandbox.version(port, {"sandboxDir": base_dir}),
                "status": "running" if _is_listening(port) else "stopped",
            }
            for port in ports
        ]

    @tool(name="sandbox.vendor", read_only=True)
    async def vendor(
        ctx: Context,
        port: int,
        sandbox_dir: Optional[str] = None,
        mariadbd_path: Optional[str] = None,
    ) -> Optional[str]:
        """Reports the server vendor ('MariaDB' or 'MySQL') of a sandbox.

        Args:
            port: The port of the existing sandbox to report the vendor of.
            sandbox_dir: Path where the instance is located.
            mariadbd_path: Path to the mariadbd/mysqld binary or its
                installation directory. It is run, so it must lie within
                the allowed paths.

        Returns:
            "MariaDB", "MySQL", or None if the vendor cannot be determined.
        """
        await general.require_allowed_path(ctx, sandbox_dir)
        await general.require_allowed_executable(ctx, mariadbd_path)
        return sandbox.vendor(
            port,
            _options(sandboxDir=sandbox_dir, mariadbdPath=mariadbd_path),
        )

    @tool(name="sandbox.version", read_only=True)
    async def version(
        ctx: Context,
        port: int,
        sandbox_dir: Optional[str] = None,
        mariadbd_path: Optional[str] = None,
    ) -> Optional[str]:
        """Reports the server version of a sandbox.

        Args:
            port: The port of the existing sandbox to report the version of.
            sandbox_dir: Path where the instance is located.
            mariadbd_path: Path to the mariadbd binary or its
                installation directory. It is run, so it must lie within
                the allowed paths.

        Returns:
            The version as major.minor.patch, or None if it cannot be
            determined.
        """
        await general.require_allowed_path(ctx, sandbox_dir)
        await general.require_allowed_executable(ctx, mariadbd_path)
        return sandbox.version(
            port,
            _options(sandboxDir=sandbox_dir, mariadbdPath=mariadbd_path),
        )
