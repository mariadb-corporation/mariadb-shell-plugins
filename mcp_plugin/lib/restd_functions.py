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

"""MCP tools for the MariaDB REST Daemon (mariadb-restd).

The daemon serves the REST services defined in a server's REST metadata.
``restd.run_action`` sets one up for a server and starts it - for a
sandbox in the sandbox's own folder, so that it follows the sandbox - and
starts, stops and deletes the deployments; ``restd.get_status`` lists them.
What a deployment is, and how its daemon is run, is in
:mod:`mcp_plugin.lib.restd`.

A daemon keeps running when the MCP server ends, as a sandbox's server does.
"""

# cSpell:ignore mysqlsh MariaDB restd

import json
import os
import re
from typing import Optional

from mcp_plugin.lib import db_functions, general, restd, restd_certs, restd_install
from mcp_plugin.lib.tool_registrar import check_arguments, tool_error, tool_registrar

# What each detail of restd.get_status needs, and what it takes besides.
_STATUS_DETAILS = {"deployments": ((), ()), "certificate": ((), ())}
# The same for each action of restd.run_action.
_ACTIONS = {
    "configure": (("connection_id",), ("password", "sandbox_port", "sandbox_dir", "port", "metadata_schema",
                                       "restd_path", "restd_version")),
    "start": (("directory",), ("restd_path",)),
    "stop": (("directory",), ()),
    "delete": (("directory",), ("connection_id", "drop_accounts")),
    "trust_certificate": ((), ()),
}

# The part of a metadata schema's name its roles are named after; the roles
# carry the schema's prefix and postfix around it.
_METADATA_BASE_NAME = restd.DEFAULT_METADATA_SCHEMA
_ROLES = ("meta_provider", "data_provider")


def _role_names(metadata_schema: str) -> list:
    """The roles of a metadata schema the daemon's account needs.

    ``acme_mariadb_rest_service_eu`` has ``acme_mariadb_rest_service_meta_provider_eu``,
    as CONFIGURE REST METADATA names them.
    """
    prefix, _, postfix = metadata_schema.partition(_METADATA_BASE_NAME)
    return [f"{prefix}{_METADATA_BASE_NAME}_{role}{postfix}" for role in _ROLES]


def _metadata_schemas(session) -> list:
    """The names of the REST metadata schemas the account can see."""
    row = session.run_sql("SHOW REST METADATA SCHEMAS FORMAT=JSON").fetch_one()
    schemas = json.loads(row[0]) if row and row[0] else []
    return [schema["schema_name"] for schema in schemas]


def _choose_metadata_schema(session, metadata_schema: Optional[str]) -> tuple:
    """Picks the metadata schema to serve.

    The one named, else the only one there is, else the default - which is
    then still to be created. Several and none named is refused: which of
    them a daemon serves is not a guess to make.

    Returns:
        tuple: The schema's name, and whether it exists.
    """
    existing = _metadata_schemas(session)
    if metadata_schema is not None:
        return metadata_schema, metadata_schema in existing
    if len(existing) == 1:
        return existing[0], True
    if not existing:
        return restd.DEFAULT_METADATA_SCHEMA, False

    raise tool_error(
        "The server has several REST metadata schemas: "
        + ", ".join(existing)
        + ". Pass metadata_schema to say which one the REST Daemon serves."
    )


def _parse_uri(uri: str) -> dict:
    """A connection URI's parts, as the shell parses it."""
    from mysqlsh.globals import shell

    return dict(shell.parse_uri(uri))


def _open_session(connection: dict, password: str):
    """Opens a session of its own on the connection, with this password."""
    from mysqlsh.globals import shell

    return shell.open_session({**connection, "password": password})


def _grants(session) -> list:
    return [row[0] for row in session.run_sql("SHOW GRANTS").fetch_all()]


_GRANT_ON = re.compile(r"^GRANT (?P<privileges>.+?) ON (?P<object>\S+) TO ")
_GRANT_ROLE = re.compile(r"^GRANT (?P<role>\S+) TO ")


def _server_of(deployment: dict) -> str:
    """The server a deployment serves, as a message names it."""
    if deployment.get("server_port") is None and deployment.get("socket"):
        return deployment["socket"]
    return f"{deployment.get('host')}:{deployment.get('server_port')}"


def _schema_pattern_matches(pattern: str, schema: str) -> bool:
    """Whether a schema-level grant's database covers a schema.

    The server reads it as a LIKE pattern: `_` and `%` are wildcards, and
    `\\_`, `\\%` - how a grant on a name with underscores is usually
    written, so that they are not - are the characters themselves.
    """
    expression = ""
    escaped = False
    for char in pattern:
        if escaped:
            expression += re.escape(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "%":
            expression += ".*"
        elif char == "_":
            expression += "."
        else:
            expression += re.escape(char)
    return re.fullmatch(expression, schema, re.IGNORECASE | re.DOTALL) is not None


def _missing_privileges(grants: list, metadata_schema: str) -> list:
    """What the account lacks of what ``mariadb-restd --setup`` needs.

    The setup registers the daemon in the metadata, creates an account and
    grants it the metadata schema's roles, so it needs SELECT, INSERT and
    UPDATE on the schema, CREATE USER with the GRANT OPTION, and both roles
    WITH ADMIN OPTION. Read from SHOW GRANTS, which lists what the active role
    gives as well; ALL PRIVILEGES on everything WITH GRANT OPTION covers it
    all, as it does for root.

    Args:
        grants (list): The lines of SHOW GRANTS.
        metadata_schema (str): The metadata schema.

    Returns:
        list: What is missing, as text; empty when nothing is.
    """
    # name -> privileges, for the global level and the schema's; the roles
    # held WITH ADMIN OPTION
    on_global, on_schema, roles = set(), set(), set()
    global_grant_option = False
    for grant in grants:
        text = " ".join(grant.replace("`", "").split())
        privileges_grant = _GRANT_ON.match(text)
        if privileges_grant:
            privileges = {
                privilege.strip().upper()
                for privilege in privileges_grant["privileges"].split(",")
            }
            target = privileges_grant["object"].lower()
            if target == "*.*":
                on_global |= privileges
                global_grant_option |= text.upper().endswith("WITH GRANT OPTION")
            elif target.endswith(".*") and _schema_pattern_matches(
                target[:-2], metadata_schema
            ):
                on_schema |= privileges
            continue
        role_grant = _GRANT_ROLE.match(text)
        if role_grant and text.upper().endswith("WITH ADMIN OPTION"):
            roles.add(role_grant["role"].lower())

    if "ALL PRIVILEGES" in on_global and global_grant_option:
        return []

    missing = []
    if "CREATE USER" not in on_global and "ALL PRIVILEGES" not in on_global:
        missing.append("CREATE USER on *.*")
    if not global_grant_option:
        missing.append("the GRANT OPTION on *.*")

    held = on_global | on_schema
    for privilege in ("SELECT", "INSERT", "UPDATE"):
        if privilege not in held and "ALL PRIVILEGES" not in held:
            missing.append(f"{privilege} on {metadata_schema}.*")

    for role in _role_names(metadata_schema):
        if role.lower() not in roles:
            missing.append(f"the role {role} WITH ADMIN OPTION")

    return missing


def register_restd_tools(server, function_groups=()) -> None:
    """Registers the REST Daemon tools on the given server.

    Starting, stopping, listing and deleting deployments works on their
    folders; the action configure sets one up for a connection opened with
    db.connect, so it is refused where the db group is not served.

    Args:
        server: The MCPServer instance to register the tools on.
        function_groups (list): All function groups being served.

    Returns:
        None
    """
    import anyio.to_thread
    from mcp.server.mcpserver import Context
    from mysqlsh.globals import shell

    tool = tool_registrar(server)

    def _sandbox_base_dir(sandbox_dir: Optional[str] = None) -> str:
        return os.path.abspath(
            os.path.expanduser(sandbox_dir or shell.options["sandboxDir"])
        )

    async def _require_deployment_access(ctx, directory: str) -> str:
        """Authorizes a deployment folder a tool is to work on.

        One the server lists - a sandbox's in the default sandbox path, or
        one in the deployments root, where the action configure puts them
        without asking - needs no allowed path: refusing what the server
        made itself would only have the agent ask the user to trust a
        folder they never chose. Any other folder is checked as every
        path argument is.

        Returns:
            The folder as it was authorized - `~` expanded, made absolute -
            which is what the tool then works on.
        """
        resolved = os.path.abspath(os.path.expanduser(directory))
        if resolved in restd.deployment_dirs(_sandbox_base_dir()):
            return resolved
        await general.require_allowed_path(ctx, directory)
        return resolved

    def _deployments() -> list:
        """The deployments of the sandboxes in the default sandbox path and
        those set up for other servers."""
        return [
            restd.status(directory)
            for directory in restd.deployment_dirs(_sandbox_base_dir())
        ]

    def _certificate() -> dict:
        """Whether this system trusts the daemons' certificate, as the system
        itself says: one that is stored but not trusted is not trusted."""
        if restd.proxy() is not None:
            return {"exists": False, "trusted": True, "ca_path": None, "proxied": True}

        ca_path = restd_certs.ca_path()
        exists = os.path.isfile(ca_path)
        return {
            "exists": exists,
            "trusted": exists and restd_certs.is_trusted(),
            "ca_path": ca_path,
            "proxied": False,
        }

    @tool(name="restd.get_status", read_only=True)
    def get_status(detail: str = "deployments") -> dict:
        """Lists the MariaDB REST Daemons set up on this machine, or says whether the system trusts their certificate.

        Args:
            detail: What to read.
                deployments (the default): every deployment, running or not,
                of the sandboxes in the default sandbox path and of other
                servers: its directory, the host and server_port of the
                server it serves, its own port and url, status (running or
                stopped), pid (null when stopped), log_path, metadata_schema,
                connection_uri (the connection it was set up with), socket
                (the server's, where it was set up through one, else null)
                and sandbox_port (null when it is not a sandbox's).
                certificate: exists (whether the first setup made it),
                trusted, ca_path (the local certificate authority's
                certificate) and proxied (whether a TLS proxy, see
                MARIADB_RESTD_PROXY_HOST, serves the daemons with the
                server's own certificate, which is trusted). Makes nothing.

        Returns:
            An object holding the answer under the detail's name.
        """
        check_arguments("detail", detail, _STATUS_DETAILS, {})
        return {detail: _deployments() if detail == "deployments" else _certificate()}

    # The actions. The arguments are checked and the paths authorized by run_action.

    async def _start(directory, restd_path) -> dict:
        def work():
            executable = restd.find_restd(restd_path)
            return restd.start(executable, directory)

        deployment = await anyio.to_thread.run_sync(work)
        return {"message": f"The REST Daemon serves {deployment['url']}.", "deployment": deployment}

    async def _stop(directory) -> dict:
        deployment = await anyio.to_thread.run_sync(lambda: restd.stop(directory))
        return {"message": f"The REST Daemon in '{directory}' is stopped.", "deployment": deployment}

    async def _trust(ctx) -> dict:
        """Adds the local certificate authority to the user's own store."""
        if restd.proxy() is not None:
            return {"message": "A TLS proxy serves the REST Daemons, with the server's own certificate.",
                    "certificate": {"trusted": True, "changed": False, "ca_path": None}}

        def trusted():
            restd_certs.ensure()
            return restd_certs.is_trusted()

        if await anyio.to_thread.run_sync(trusted):
            return {"message": "This system trusts the REST Daemons' certificate already.",
                    "certificate": {"trusted": True, "changed": False, "ca_path": restd_certs.ca_path()}}
        # A trusted root is the user's to grant; Linux asks nothing itself.
        if not general.is_gui_mode() and not await _confirm_trust(ctx):
            raise tool_error("The certificate was not trusted: the user did not confirm.")

        return {"message": "This system now trusts the REST Daemons' certificate.",
                "certificate": await anyio.to_thread.run_sync(restd_certs.trust)}

    async def _delete(ctx, directory, connection_id, drop_accounts) -> dict:
        """Stops the daemon, drops its account and registration and deletes
        the deployment's folder."""
        if not restd.is_deployment(directory):
            raise tool_error(f"'{directory}' is no {restd.RESTD_NAME} deployment.")

        client = general.get_client_identity(ctx)

        def work():
            deployment = restd.read_deployment(directory)
            notes = []
            if drop_accounts is not False:
                if connection_id is None:
                    raise tool_error(
                        "Pass the connection_id of a connection to "
                        f"{_server_of(deployment)} to "
                        "drop the REST Daemon's account with, or "
                        "drop_accounts=False to delete the folder only."
                    )
                notes = _drop_server_objects(deployment, connection_id, client)

            restd.delete_directory(directory)
            return " ".join([f"Deleted the REST Daemon deployment '{directory}'."] + notes)

        return {"message": await anyio.to_thread.run_sync(work)}

    def _drop_server_objects(deployment, connection_id, client) -> list:
        """Drops a deployment's account and registration; says what failed."""
        notes = []
        schema = db_functions.quote_identifier(deployment["metadata_schema"])
        with db_functions.use_session(connection_id, client) as session:
            for account in restd.generated_accounts(deployment):
                # A generated name is letters, digits and _, safe to quote so.
                session.run_sql(f"DROP USER IF EXISTS '{account}'@'%'")
            if deployment["rest_daemon_id"]:
                try:
                    session.run_sql(
                        f"DELETE FROM {schema}.rest_daemon WHERE id = ?",
                        [deployment["rest_daemon_id"]],
                    )
                except Exception as error:  # noqa: BLE001 - reported, not fatal
                    notes.append(
                        "Its registration in the REST metadata was kept: "
                        f"{error}"
                    )
        return notes

    _configure = _configure_action(anyio, _sandbox_base_dir)

    @tool(name="restd.run_action", destructive=True)
    async def run_action(
        ctx: Context,
        action: str,
        directory: Optional[str] = None,
        connection_id: Optional[str] = None,
        password: Optional[str] = None,
        sandbox_port: Optional[int] = None,
        sandbox_dir: Optional[str] = None,
        port: Optional[int] = None,
        metadata_schema: Optional[str] = None,
        restd_path: Optional[str] = None,
        restd_version: Optional[str] = None,
        drop_accounts: Optional[bool] = None,
    ) -> dict:
        """Sets up, starts, stops or deletes a MariaDB REST Daemon, which serves a server's REST services.

        Args:
            action: configure: sets a daemon up for a server and starts it:
                configures the REST metadata if the server has none, installs
                mariadb-restd if it cannot be found, and creates the
                deployment (an account of its own on the server, a keyring, a
                TLS certificate and its configuration). The daemon keeps
                running after the MCP server ends. A sandbox's deployment is
                in the sandbox's folder and follows the sandbox's start, stop
                and delete; any other is in ~/.mariadb-restd/<host>_<port>.
                start: starts a deployment's daemon; nothing is done when it
                runs already.
                stop: stops it; one that does not end within 30 seconds is
                killed.
                delete: stops it, drops the server account the setup created
                for it with its registration in the REST metadata, and deletes
                the deployment's folder.
                trust_certificate: has this system trust the local certificate
                authority of the one certificate all daemons on this machine
                serve, so that browsers accept their https://localhost
                addresses. It is added to the user's own store, and the user
                is asked to confirm.
            directory: start, stop, delete: the deployment's folder, as
                restd.get_status lists it.
            connection_id: configure, delete: a connection to the server,
                opened with db.connect. To configure, its account needs CREATE
                USER WITH GRANT OPTION, SELECT, INSERT and UPDATE on the
                metadata schema and its roles WITH ADMIN OPTION, or the
                privileges to create the metadata. To delete, it drops the
                account, so it is needed unless drop_accounts is false.
            password: configure: the account's password. The connection's
                stored one when empty.
            sandbox_port: configure: the port of the sandbox the server is,
                for a sandbox's daemon.
            sandbox_dir: configure: path the sandbox is in. The default
                sandbox path when empty.
            port: configure: the port the daemon serves HTTPS on. The first
                free one from 8443 up when empty. Behind a TLS proxy
                (MARIADB_RESTD_PROXY_HOST), one of the proxy's public ports.
            metadata_schema: configure: the REST metadata schema to serve.
                Needed only when the server has several.
            restd_path: configure, start: the mariadb-restd executable to run,
                or its folder. It is run, so it must lie within the allowed
                paths. Found on the PATH or among the installed releases when
                empty.
            restd_version: configure: the lowest mariadb-restd version to use,
                such as '26.10.1'. An installed one that is older is passed
                over, and when none is new enough, exactly this release is
                installed. When empty, the lowest is MARIADB_RESTD_VERSION or
                a built-in default, and the newest release is installed,
                stable preferred. Not applied to restd_path.
            drop_accounts: delete: whether to drop the account and the
                registration (the default). Pass false to delete the folder
                only, when the server is gone or will be.

        Returns:
            'message', saying what was done; 'deployment', its status as
            restd.get_status reports it (null after delete and
            trust_certificate); and 'certificate', for trust_certificate:
            'trusted', 'changed' (whether it was added now) and 'ca_path'
            (null behind a TLS proxy). configure adds 'installed' (whether
            mariadb-restd was installed for it) and 'setup_output', what the
            setup printed; 'install_output', what the search for mariadb-restd
            and the install logged, when none was found at first; and
            'install_warning' when the one used is not the one wanted: older
            than the lowest version, or not this install's.
        """
        check_arguments("action", action, _ACTIONS, {
            "directory": directory, "connection_id": connection_id, "password": password,
            "sandbox_port": sandbox_port, "sandbox_dir": sandbox_dir, "port": port,
            "metadata_schema": metadata_schema, "restd_path": restd_path, "restd_version": restd_version,
            "drop_accounts": drop_accounts})
        if action == "configure" and general.FUNCTION_GROUP_DB not in function_groups:
            raise tool_error(
                "The action `configure` sets a daemon up for a connection opened with the db tools, which this "
                "server does not serve: start it with the function group db as well."
            )
        if directory is not None:
            directory = await _require_deployment_access(ctx, directory)
        if sandbox_dir is not None:
            await general.require_allowed_path(ctx, sandbox_dir)
        await general.require_allowed_executable(ctx, restd_path)

        run = {
            "configure": lambda: _configure(
                ctx, connection_id, password, sandbox_port, sandbox_dir, port, metadata_schema, restd_path,
                restd_version),
            "start": lambda: _start(directory, restd_path),
            "stop": lambda: _stop(directory),
            "delete": lambda: _delete(ctx, directory, connection_id, drop_accounts),
            "trust_certificate": lambda: _trust(ctx),
        }
        return {"deployment": None, "certificate": None, **await run[action]()}


async def _confirm_trust(ctx) -> bool:
    """Asks the user, via MCP elicitation, whether to trust the local CA."""
    return await general.confirm(
        ctx,
        "Have this system trust the local certificate authority of the "
        "MariaDB REST Daemons, so that browsers accept their "
        f"https://localhost addresses? ({restd_certs.certs_dir()})",
        "trust",
        "Trust the REST Daemons' local certificate authority?",
    )


async def _confirm_install(ctx, minimum: str, pinned: Optional[str]) -> bool:
    """Asks the user, via MCP elicitation, whether to install mariadb-restd."""
    release = f"release {pinned}" if pinned else "latest release"
    return await general.confirm(
        ctx,
        f"The MariaDB REST Daemon (mariadb-restd) {minimum} or newer is not "
        f"installed. Download and install its {release} into "
        f"{restd.install_prefix()}?",
        "install",
        f"Download and install the mariadb-restd {release}?",
    )


def _install(tag: Optional[str], minimum: str, strict: bool, lines: list) -> tuple:
    """Installs mariadb-restd, then finds the one to use.

    Strict, as the VS Code extension installs the shell: one install, and
    what is found afterwards has to be new enough. Else as the ai-plugins
    launchers install the shell (their step 4 and after): the install takes
    its turn first (restd_install.InstallTurn) and, having waited for another,
    looks again, since that one has usually put a good enough mariadb-restd
    in place; after installing, the version decides, not the installer's exit
    status, as another install may have finished meanwhile; and failing that,
    an older mariadb-restd is used with a warning rather than refused - the
    newest published release is the best that can be had, or after a failed
    install the only one there is.

    Args:
        tag (str): The release to install ('v26.11.0'), or None for the
            newest.
        minimum (str): The lowest version wanted.
        strict (bool): Whether an older mariadb-restd is refused.
        lines (list): The log, continued: what the turn, the install and the
            search afterwards did.

    Returns:
        (executable, whether this install put it there, a warning or None).
        Not this install's: one another install put in place, before or
        meanwhile, or the older one that was there all along.

    Raises:
        ToolError: When there is nothing usable afterwards: the install's own
        error, if it failed.
    """
    failure = None
    installed = False
    turn = None if strict else restd_install.InstallTurn(restd.install_prefix(), lines.append)
    try:
        if turn is None:
            lines.append(restd_install.install(tag))
            installed = True
        elif not turn.take():
            failure = tool_error(
                f"No {restd.RESTD_NAME} was installed: another install did not "
                "finish in time (MARIADB_RESTD_LOCK_WAIT)."
            )
        else:
            meanwhile = turn.waited and restd.find_restd(None, minimum, lines.append)
            if meanwhile:
                lines.append(f"Using {meanwhile}, installed meanwhile.")
                return meanwhile, False, None
            try:
                lines.append(restd_install.install(tag, on_start=turn.add_installer))
                installed = True
            except Exception as error:  # noqa: BLE001 - the version decides below
                failure = error
                lines.append(str(error))
    finally:
        if turn is not None:
            turn.release()

    executable = restd.find_restd(None, minimum, lines.append)
    if executable is not None:
        if failure is None:
            return executable, installed, None
        return executable, False, (
            f"The {restd.RESTD_NAME} install failed "
            f"({restd.first_line(str(failure))}); using {executable}, which "
            "another install put in place."
        )

    if not strict:
        executable = restd.find_restd()
        if executable is not None:
            version = restd.restd_version(executable)
            found = restd.format_version(version) if version else "of unknown version"
            if failure is None:
                warning = (
                    f"The installed {restd.RESTD_NAME} {found} is below the "
                    f"required {minimum}; using it anyway."
                )
            else:
                warning = (
                    f"No {restd.RESTD_NAME} {minimum} or newer could be installed "
                    f"({restd.first_line(str(failure))}); using the {found} one at "
                    f"{executable} anyway."
                )
            return executable, installed, warning
        if failure is not None:
            # Advice the agent's user can act on; the extension's passes no
            # restd_path, which is why a strict install's error carries none.
            head, newline, rest = str(failure).partition("\n")
            raise tool_error(
                f"{head} Install {restd.RESTD_NAME} and put it on the PATH, or "
                f"pass restd_path.{newline}{rest}"
            )

    raise tool_error(
        f"{restd.RESTD_NAME} was installed, but none {minimum} or newer was "
        "found afterwards.\n" + "\n".join(lines)
    )


def _configure_action(anyio, sandbox_base_dir):
    """Returns the action configure of restd.run_action."""

    async def configure(
        ctx, connection_id, password, sandbox_port, sandbox_dir, port, metadata_schema, restd_path, restd_version,
    ) -> dict:
        # The same two ways the shell is installed. A version given is pinned
        # as the extension pins the shell: the release tag it names is the one
        # installed, strictly. Without one, as the ai-plugins launchers: a
        # lowest version (MARIADB_RESTD_VERSION, else a default) and the newest
        # release installed - or the one MARIADB_RESTD_TAG names, as the Hermes
        # launchers pin the shell's with MARIADB_SHELL_TAG, the floor staying
        # MARIADB_RESTD_VERSION.
        pinned = restd.require_version(restd_version, "restd_version")
        strict = pinned is not None
        minimum = pinned or restd.require_version(
            restd.minimum_version(), "MARIADB_RESTD_VERSION"
        )
        tag = pinned or restd.require_version(
            os.environ.get("MARIADB_RESTD_TAG"), "MARIADB_RESTD_TAG"
        )

        client = general.get_client_identity(ctx)
        base_dir = sandbox_base_dir(sandbox_dir)

        def prepare():
            uri, stored_password = db_functions.connection_credentials(
                connection_id, client
            )
            connection = _parse_uri(uri)
            secret = stored_password if password is None else password
            if sandbox_port is not None and connection.get("port") != sandbox_port:
                raise tool_error(
                    f"The connection is to port {connection.get('port')}, not "
                    f"to the sandbox on port {sandbox_port}."
                )

            # Opened with the password given rather than the connection's own
            # session: that password is the one the setup gets, so it is the
            # one that has to work.
            try:
                session = _open_session(connection, secret)
            except Exception as error:  # noqa: BLE001 - reported with its cause
                raise tool_error(
                    f"Could not connect as {connection.get('user')}: {error}"
                ) from error
            try:
                schema, exists = _choose_metadata_schema(session, metadata_schema)
                # Through a socket, the server says which port it is, so a
                # daemon is the server's however it is reached.
                reported_port = None
                if connection.get("socket"):
                    reported_port = int(
                        session.run_sql("SELECT @@port").fetch_one()[0] or 0
                    )
            finally:
                session.close()

            return uri, connection, secret, schema, exists, reported_port

        (
            uri, connection, secret, schema, exists, reported_port
        ) = await anyio.to_thread.run_sync(prepare)

        # What the search looked at and why it passed it over, then what the
        # install did: what the extension logs of the shell's, for the errors
        # below and install_output.
        lines = []
        executable = await anyio.to_thread.run_sync(
            restd.find_restd, restd_path, None if restd_path else minimum,
            lines.append,
        )
        installed = False
        install_output = None
        install_warning = None
        if executable is None:
            if not general.is_gui_mode() and not await _confirm_install(
                ctx, minimum, tag
            ):
                raise tool_error(
                    f"{restd.RESTD_NAME} {minimum} or newer was not found, and "
                    "was not installed. Install it, or pass restd_path.\n"
                    + "\n".join(lines)
                )
            executable, installed, install_warning = await anyio.to_thread.run_sync(
                _install, f"v{tag}" if tag else None, minimum, strict, lines
            )
            install_output = "\n".join(lines)

        def work():
            # One daemon per server and metadata schema, whatever account
            # the connection uses, and however it reaches the server.
            directory, host, server_port, socket_path = restd.server_deployment(
                connection, reported_port, schema
            )
            if sandbox_port is not None:
                directory = restd.sandbox_deployment_dir(
                    base_dir, sandbox_port, schema
                )
            if restd.is_deployment(directory):
                raise tool_error(
                    f"There is a REST Daemon deployment in '{directory}' "
                    "already. Delete it with the action delete first."
                )

            session = _open_session(connection, secret)
            try:
                if not exists:
                    statement = "CONFIGURE REST METADATA"
                    if schema != restd.DEFAULT_METADATA_SCHEMA:
                        statement += f" SCHEMA {db_functions.quote_identifier(schema)}"
                    session.run_sql(statement + " ENABLED")
                missing = _missing_privileges(_grants(session), schema)
            finally:
                session.close()
            if missing:
                raise tool_error(
                    f"The account {connection.get('user')} cannot set up a "
                    "REST Daemon. It lacks " + "; ".join(missing) + "."
                )

            if port is None:
                daemon_port = restd.choose_port(restd.taken_ports(base_dir))
            else:
                # Behind a TLS proxy the port named is the public one.
                daemon_port = restd.proxied_port(port)
                if not restd.is_port_free(daemon_port, restd.taken_ports(base_dir)):
                    raise tool_error(f"Port {port} is in use.")

            # The one certificate every daemon here serves, made by the
            # first setup: trusted once, it is trusted for all of them.
            # Behind a TLS proxy the proxy has the server's own instead.
            certificate = None if restd.proxy() is not None else restd_certs.ensure()
            output = restd.setup(
                executable,
                directory,
                connection,
                secret,
                daemon_port,
                schema,
                certificate=certificate,
                record={
                    "connection_uri": uri,
                    "host": host,
                    "server_port": server_port,
                    # A server reached through a socket is matched on it.
                    "socket": socket_path,
                    "sandbox_port": sandbox_port,
                    "created": general.utc_timestamp(),
                },
            )
            deployment = restd.start(executable, directory)
            report = {
                "message": f"Set up a REST Daemon that serves {deployment['url']}.",
                "deployment": deployment,
                "installed": installed,
                "setup_output": output,
            }
            if install_output is not None:
                report["install_output"] = install_output
            if install_warning:
                report["install_warning"] = install_warning
            return report

        return await anyio.to_thread.run_sync(work)

    return configure
