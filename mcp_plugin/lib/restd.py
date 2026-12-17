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

"""MariaDB REST Daemon (mariadb-restd) deployments.

A deployment is the directory ``mariadb-restd --setup -d <dir>`` writes: the
configuration, a keyring, a TLS certificate, and the daemon's log and run
folders. This module finds the mariadb-restd executable, sets a deployment
up, starts and stops its daemon and lists the deployments it knows of. The
MCP tools are in :mod:`mcp_plugin.lib.restd_functions`, and the sandbox tools
use it to have a sandbox's daemon follow the sandbox.

Deployments live in two places:

* ``<sandbox>/mariadb-restd`` for a sandbox's daemon, so it goes when the
  sandbox goes;
* ``~/.mariadb-restd/<host>_<port>`` for any other server (on Windows
  ``%APPDATA%\\MariaDB\\mariadb-restd``, beside the shell's own folder).

Three things about mariadb-restd decide how it is driven here:

* ``--setup`` has no option for a password. It asks for what the URI does not
  carry on stdout and reads the answer from stdin, a line each, so the admin
  password is written to the setup's own stdin - never onto its command line,
  where any user of the machine could read it. Without ``--jwt-secret`` it
  then asks for the secret that signs the daemon's JSON Web Tokens, which is
  as much a secret, so one is generated and written to stdin after the
  password rather than passed as that option. For a new deployment whose
  accounts the setup generates, these two are all it asks.
* The daemon does not detach. The ``start.sh`` the setup writes runs it with a
  plain ``&``, which leaves it the caller's terminal and output, and always
  exits 0 whether the daemon came up or not. It is started here as the
  shell's sandbox starts a server instead: in a session of its own, so it
  keeps running after the MCP server and VS Code are gone.
* It writes its pid file only once its plugins are loaded, and leaves it
  behind when it is killed, which would refuse every later start ("PID file
  ... found. Already running?"). A pid file whose process is gone is removed
  before a start.
"""

# cSpell:ignore mysqlsh MariaDB restd keyring setsid ROUTER

import collections
import configparser
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import time
import urllib.parse
from typing import Optional

from mcp_plugin.lib import config
from mcp_plugin.lib.tool_registrar import tool_error

# The executable, as the packages name it.
RESTD_NAME = "mariadb-restd"

# The lowest mariadb-restd a setup accepts when the caller names none, as
# the shell's ai-plugins launchers default MARIADB_SHELL_VERSION: an older
# one is passed over and the newest release installed. MARIADB_RESTD_VERSION
# overrides it, as MARIADB_SHELL_VERSION does the launchers' (the ai-plugins
# MCP configs set it beside MARIADB_SHELL_VERSION). Not set by hand:
# tools/update_version raises it to the newest rest-daemon release with each
# plugin release, as the ai-plugins /release raises the shell's floor.
DEFAULT_MINIMUM_VERSION = "26.12.0"


def minimum_version() -> str:
    """The lowest version to accept: MARIADB_RESTD_VERSION, else the default."""
    return (
        os.environ.get("MARIADB_RESTD_VERSION", "").strip().lstrip("vV")
        or DEFAULT_MINIMUM_VERSION
    )

# The folder a sandbox's deployment is in, inside the sandbox's own folder.
SANDBOX_DEPLOYMENT_DIR = "mariadb-restd"

# What this plugin records about a deployment, beside what --setup wrote: the
# server it was set up for, which the configuration only has as an address,
# and whether it belongs to a sandbox.
DEPLOYMENT_FILE = "deployment.json"

# The files --setup writes and the daemon keeps, relative to a deployment.
CONFIG_FILE = "mariadb-restd.conf"
PID_FILE = os.path.join("run", "mariadb-restd.pid")
LOG_FILE = os.path.join("log", "mariadb-restd.log")
# What the daemon writes to its console, mostly errors from before its
# configuration is read and its own log is open.
CONSOLE_LOG_FILE = os.path.join("log", "console.log")

# The metadata schema --setup serves when none is named.
DEFAULT_METADATA_SCHEMA = "mariadb_rest_service"

# The HTTPS port a new deployment's daemon is given - a sandbox's too - and
# the first one tried; the next free one is taken when it is in use.
DEFAULT_PORT = 8443
MAX_PORT = 65535

# Behind a TLS proxy (see :func:`proxy`): the public ports it serves when the
# environment names none, and how far above its public port a daemon listens.
DEFAULT_PROXY_PORTS = (DEFAULT_PORT, DEFAULT_PORT + 19)
DEFAULT_PROXY_PORT_OFFSET = 10000
# Where a server's administrator sets the proxy for every user: the MCP server
# is not always started with the user's environment (the MCP SDK's stdio client
# passes on only HOME, LOGNAME, PATH, SHELL, TERM and USER).
PROXY_FILE = "/etc/mariadb-restd/proxy.conf"
_PROXY_SETTINGS = (
    "MARIADB_RESTD_PROXY_HOST",
    "MARIADB_RESTD_PROXY_PORTS",
    "MARIADB_RESTD_PROXY_PORT_OFFSET",
)

# How long a setup, a start and a stop may take.
SETUP_TIMEOUT = 120
START_TIMEOUT = 30
STOP_TIMEOUT = 30

# How much of a log an error quotes.
_LOG_TAIL_LINES = 20

# Only accounts --setup generated are dropped with a deployment; an account
# the user named with --metadata-account is theirs.
_GENERATED_ACCOUNT = re.compile(r"^mariadb_restd_[A-Za-z0-9]+$")


# --------------------------------------------------------------------------- #
# Where things are
# --------------------------------------------------------------------------- #
def deployments_root() -> str:
    """Returns the folder the deployments for servers other than sandboxes are in.

    ``~/.mariadb-restd``, and on Windows ``%APPDATA%\\MariaDB\\mariadb-restd``,
    the folder the shell keeps its own configuration beside.

    Returns:
        The absolute path, whether or not it exists yet.
    """
    if os.name == "nt":
        app_data = os.environ.get("APPDATA", "") or os.path.join(
            os.path.expanduser("~"), "AppData", "Roaming"
        )
        return os.path.join(app_data, "MariaDB", RESTD_NAME)

    return os.path.join(os.path.expanduser("~"), f".{RESTD_NAME}")


def _schema_suffix(metadata_schema: str) -> str:
    """What a deployment's folder name gets for its metadata schema.

    A daemon serves one server's REST metadata - whatever account a
    connection to it uses - so a server has one daemon, unless it has
    several metadata schemas: then each has a daemon of its own, and the
    one of the default schema keeps the plain name.
    """
    if metadata_schema == DEFAULT_METADATA_SCHEMA:
        return ""
    return "_" + re.sub(r"[^A-Za-z0-9_]", "-", metadata_schema)


def connection_deployment_dir(
    host: str, port: int, metadata_schema: str = DEFAULT_METADATA_SCHEMA
) -> str:
    """Returns the deployment folder for the server at host:port.

    Args:
        host (str): The server's host name or address.
        port (int): The server's port.
        metadata_schema (str): The REST metadata schema the daemon serves.

    Returns:
        ``<deployments root>/<host>_<port>``, with ``_<schema>`` for a
        metadata schema other than the default, and the characters a file
        name cannot hold (an IPv6 address's colons, say) replaced.
    """
    safe_host = re.sub(r"[^A-Za-z0-9._-]", "-", host) or "localhost"
    return os.path.join(
        deployments_root(),
        f"{safe_host}_{port}{_schema_suffix(metadata_schema)}",
    )


def socket_deployment_dir(
    socket_path: str, metadata_schema: str = DEFAULT_METADATA_SCHEMA
) -> str:
    """Returns the deployment folder for a server reached through a socket only.

    Args:
        socket_path (str): The server's socket or named pipe.
        metadata_schema (str): The REST metadata schema the daemon serves.

    Returns:
        ``<deployments root>/socket_<file name>_<hash>``: the file name to
        read, a hash of the whole path to tell `/tmp/mysql.sock` from
        `/var/run/mysqld/mysql.sock`, and ``_<schema>`` as for any server.
    """
    name = re.sub(r"[^A-Za-z0-9._-]", "-", os.path.basename(socket_path)) or "socket"
    digest = hashlib.sha256(socket_path.encode("utf-8")).hexdigest()[:8]
    return os.path.join(
        deployments_root(),
        f"socket_{name}_{digest}{_schema_suffix(metadata_schema)}",
    )


def server_deployment(
    connection: dict, reported_port: Optional[int], metadata_schema: str
) -> tuple:
    """Where the daemon of a connection's server goes, and what it records.

    A server is named by itself, not by how it is reached: through a
    socket, it is `localhost` and the port it says it listens on, so a TCP
    connection to it finds the same deployment - one daemon per server.
    Only a server that listens on no port (skip-networking) is named by
    its socket.

    Args:
        connection (dict): The connection, as ``shell.parse_uri`` gives it.
        reported_port (int): The server's ``@@port``, read through a socket
            connection; 0 or None where it listens on none.
        metadata_schema (str): The REST metadata schema the daemon serves.

    Returns:
        tuple: The folder, and the ``host``, ``server_port`` and ``socket``
        its deployment.json records.
    """
    socket_path = connection.get("socket") or None
    if socket_path is None:
        host = connection.get("host") or "localhost"
        port = connection.get("port") or 3306
        return connection_deployment_dir(host, port, metadata_schema), host, port, None
    if reported_port:
        return (
            connection_deployment_dir("localhost", reported_port, metadata_schema),
            "localhost",
            reported_port,
            socket_path,
        )
    return socket_deployment_dir(socket_path, metadata_schema), "localhost", None, socket_path


def sandbox_deployment_dir(
    sandbox_base_dir: str,
    sandbox_port: int,
    metadata_schema: str = DEFAULT_METADATA_SCHEMA,
) -> str:
    """Returns the deployment folder of a sandbox's daemon.

    Args:
        sandbox_base_dir (str): The folder the sandboxes are in.
        sandbox_port (int): The sandbox's port.
        metadata_schema (str): The REST metadata schema the daemon serves.

    Returns:
        ``<sandbox base>/<port>/mariadb-restd``, with ``_<schema>`` for a
        metadata schema other than the default.
    """
    return os.path.join(
        os.path.abspath(os.path.expanduser(sandbox_base_dir)),
        str(sandbox_port),
        SANDBOX_DEPLOYMENT_DIR + _schema_suffix(metadata_schema),
    )


def sandbox_deployment_dirs(sandbox_base_dir: str, sandbox_port: int) -> list:
    """The deployment folders of a sandbox: one per metadata schema served.

    Args:
        sandbox_base_dir (str): The folder the sandboxes are in.
        sandbox_port (int): The sandbox's port.

    Returns:
        list: The folders, sorted.
    """
    folder = os.path.join(
        os.path.abspath(os.path.expanduser(sandbox_base_dir)), str(sandbox_port)
    )
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return sorted(
        os.path.join(folder, name)
        for name in names
        if (name == SANDBOX_DEPLOYMENT_DIR
            or name.startswith(SANDBOX_DEPLOYMENT_DIR + "_"))
        and is_deployment(os.path.join(folder, name))
    )


def is_deployment(directory: str) -> bool:
    """Returns whether a folder holds a mariadb-restd deployment."""
    return os.path.isfile(os.path.join(directory, CONFIG_FILE))


# --------------------------------------------------------------------------- #
# Finding the executable
# --------------------------------------------------------------------------- #
def install_prefix() -> str:
    """Returns the folder mariadb-restd's install script unpacks releases into.

    The same layout as the shell's install script: one folder per version,
    ``~/.local/share/mariadb-restd/<version>``, and
    ``%LOCALAPPDATA%\\Programs\\mariadb-restd\\<version>`` on Windows.
    ``MARIADB_RESTD_PREFIX`` moves it, as ``MARIADB_SHELL_PREFIX`` does the
    shell's. Resolved as the extension resolves the shell's (its
    ``installPrefix``): ``LOCALAPPDATA`` is taken as set, and only one that is
    not set at all falls back to ``~/AppData/Local``.

    Returns:
        The path, whether or not it exists yet.
    """
    override = os.environ.get("MARIADB_RESTD_PREFIX", "")
    if override:
        return override

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data is None:
            local_app_data = os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(local_app_data, "Programs", RESTD_NAME)

    # Not general.get_data_home(): the install script ignores XDG_DATA_HOME,
    # and this has to find what it installed.
    return os.path.join(os.path.expanduser("~"), ".local", "share", RESTD_NAME)


def _binary_name() -> str:
    return f"{RESTD_NAME}.exe" if os.name == "nt" else RESTD_NAME


# How long `mariadb-restd --version` may take.
VERSION_PROBE_TIMEOUT = 10

# mariadb-restd versions are always <year>.<month>.<patch>, such as 26.10.1.
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_TAGGED_VERSION = re.compile(r"\bVer\s+v?(\d+\.\d+\.\d+)", re.IGNORECASE)


def parse_version(text: str) -> Optional[tuple]:
    """The first x.y.z version in text, such as '26.10.1' or 'v26.10.1'.

    Returns:
        (major, minor, patch) as ints, or None if the text holds no version.
    """
    match = _VERSION.search((text or "").strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def parse_version_output(output: str) -> Optional[tuple]:
    """The version `mariadb-restd --version` printed.

    It prints ``MariaDB REST Daemon  Ver 26.10.1 for Darwin on arm64 (...)``.
    As the extension reads the shell's (``parseShellVersionOutput``): the
    ``Ver`` marker first, since the rest of the line carries other versions,
    and else the first version anywhere in it.
    """
    tagged = _TAGGED_VERSION.search(output or "")
    return parse_version(tagged.group(1) if tagged else output)


def format_version(version: tuple) -> str:
    """A version tuple back in its major.minor.patch form."""
    return ".".join(str(part) for part in version)


def require_version(text: Optional[str], source: str) -> Optional[str]:
    """A version given as text, such as '26.10.1' or 'v26.10.1', as x.y.z.

    Args:
        text (str): What was given; None or blank for nothing.
        source (str): What gave it, for the error: 'restd_version',
            'MARIADB_RESTD_TAG'.

    Returns:
        The version without its 'v', or None if nothing was given.

    Raises:
        ToolError: If it is not <major>.<minor>.<patch>.
    """
    version = (text or "").strip().lstrip("vV")
    if not version:
        return None
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise tool_error(f"{source} has to be <major>.<minor>.<patch>, not '{text}'.")
    return version


def first_line(text: str) -> str:
    """The first line of a message: an error's headline, a command's answer."""
    return (text or "").strip().split("\n")[0]


def _ignore(_message: str) -> None:
    """A log nobody wants."""


def _version_output(executable: str, log) -> Optional[str]:
    """Runs `<executable> --version`.

    Returns:
        What it printed, stdout and stderr together, or None if it could not
        be run, failed or hung - and then log says which.
    """
    probe = f'"{executable} --version"'
    try:
        completed = subprocess.run(
            [executable, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=VERSION_PROBE_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        log(f"{probe}: not found.")
        return None
    except PermissionError:
        log(f"{probe}: not executable (EACCES).")
        return None
    except subprocess.TimeoutExpired:
        log(f"{probe}: gave no answer within {VERSION_PROBE_TIMEOUT}s and was stopped.")
        return None
    except OSError as error:
        log(f"{probe} failed: {error}")
        return None

    if completed.returncode != 0:
        detail = first_line(completed.stderr)
        log(
            f"{probe} failed: exit code {completed.returncode}"
            + (f" - {detail}" if detail else "")
        )
        return None

    return (completed.stdout or "") + (completed.stderr or "")


def restd_version(executable: str, log=_ignore) -> Optional[tuple]:
    """What `mariadb-restd --version` reports, or None if it says nothing usable."""
    output = _version_output(executable, log)
    return None if output is None else parse_version_output(output)


def _probe(executable: str, minimum: tuple, log) -> Optional[str]:
    """Probes an executable, as the extension's locator probes the shell.

    Returns:
        Why it is not used, or None if it is new enough.
    """
    output = _version_output(executable, log)
    if output is None:
        return "could not be run"

    version = parse_version_output(output)
    if version is None:
        return f'printed no version that could be read ("{first_line(output)}")'

    if version < minimum:
        return (
            f"is {format_version(version)}, older than the "
            f"{format_version(minimum)} required"
        )

    return None


def _installations(log) -> tuple:
    """The releases the install script unpacked, as the extension lists the
    shell's (``listInstallations``): only the folders below the prefix that
    name a version are its; anything else there is something it did not put
    there.

    Returns:
        (prefix, [(folder, version)] newest first).
    """
    prefix = install_prefix()
    try:
        # Not the dot-folders: the install locks live there too.
        entries = sorted(
            name for name in os.listdir(prefix)
            if not name.startswith(".") and os.path.isdir(os.path.join(prefix, name))
        )
    except OSError:
        entries = []
    log(
        f"Local installations in {prefix}: {', '.join(entries)}"
        if entries else f"No local installations in {prefix}."
    )

    installations = []
    for name in entries:
        version = parse_version(name)
        if version is not None:
            installations.append((name, version))
    installations.sort(key=lambda entry: entry[1], reverse=True)

    return prefix, installations


def _is_executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def find_restd(
    restd_path: Optional[str] = None,
    minimum_version: Optional[str] = None,
    log=_ignore,
) -> Optional[str]:
    """Finds the mariadb-restd executable.

    As the extension finds the shell (its ``locateShell``): on the PATH, then
    among the releases the install script unpacked, newest first. On Windows
    the install script's links are ``.cmd`` forwarders, which cannot be
    started detached the way the daemon has to be, so the real ``.exe`` is
    looked for there.

    A link is fine: mariadb-restd resolves its own path to find its plugins
    and libraries, and a link leads it to the real one.

    Args:
        restd_path (str): An executable to use instead, or a folder holding
            it. Not searched any further when given.
        minimum_version (str): The lowest version to accept, such as
            '26.10.1'. Every place is then tried in turn, and an executable
            that reports an older version, or none, is passed over; a release
            whose folder names an older version is not even run. Not applied
            to restd_path.
        log (callable): Told, one line at a time, what was looked at and why
            it was passed over, as the extension logs its search for the
            shell.

    Returns:
        The absolute path of the executable, or None if there is none.

    Raises:
        ToolError: If restd_path is given and holds no executable.
    """
    if restd_path:
        candidate = os.path.abspath(os.path.expanduser(restd_path))
        if os.path.isdir(candidate):
            for inner in (
                os.path.join(candidate, _binary_name()),
                os.path.join(candidate, "bin", _binary_name()),
            ):
                if _is_executable(inner):
                    return inner
        elif _is_executable(candidate):
            return candidate
        raise tool_error(f"There is no {RESTD_NAME} executable at '{restd_path}'.")

    minimum_version = require_version(minimum_version, "The minimum version")
    minimum = None if minimum_version is None else parse_version(minimum_version)

    name = _binary_name()
    log(f"Looking for {name} on the PATH: {os.environ.get('PATH', '')}")
    found = shutil.which(name)
    if found is None:
        log(f"  {name} is not on the PATH.")
    else:
        found = os.path.abspath(found)
        problem = None if minimum is None else _probe(found, minimum, log)
        if problem is None:
            return found
        log(f"  {name} on the PATH ({found}) {problem}; not used.")

    prefix, installations = _installations(log)
    for folder, version in installations:
        if minimum is not None and version < minimum:
            log(f"  {folder} is older than {format_version(minimum)}; not used.")
            continue

        binary = os.path.join(prefix, folder, "bin", name)
        if not os.path.isfile(binary):
            log(f"  {folder} has no {binary}; not used.")
            continue

        # The folder's name is only a hint: what the binary reports wins.
        problem = None if minimum is None else _probe(binary, minimum, log)
        if problem is None:
            return binary
        log(f"  {binary} {problem}; not used.")

    return None


def searched_places() -> str:
    """Says where find_restd looks, for the error that it found nothing."""
    return f"the PATH, {install_prefix()}"


# --------------------------------------------------------------------------- #
# Ports
# --------------------------------------------------------------------------- #
def is_listening(port: int) -> bool:
    """Returns True if something accepts TCP connections on localhost:port."""
    try:
        with socket.create_connection(("localhost", port), timeout=1.0):
            return True
    except OSError:
        return False


def _can_bind(port: int) -> bool:
    """Returns True if a listening socket could be opened on every interface."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        # On Windows SO_REUSEADDR would let the probe share a port another
        # program is listening on, so it is set on POSIX only, where it just
        # ignores the connections still in TIME_WAIT.
        if os.name != "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("0.0.0.0", port))
        except OSError:
            return False

    return True


def is_port_free(port: int, taken=()) -> bool:
    """Returns whether a daemon could be given the port.

    Args:
        port (int): The port.
        taken: Ports to count as used although nothing listens on them: those
            of the deployments whose daemons are stopped.

    Returns:
        True if it is a port, not in taken, and nothing uses it.
    """
    return (
        0 < port <= MAX_PORT
        and port not in taken
        and not is_listening(port)
        and _can_bind(port)
    )


def choose_port(taken=()) -> int:
    """Picks the port for a new deployment's daemon: the first free one
    from 8443 up, for a sandbox's daemon as for any other.

    Behind a TLS proxy (:func:`proxy`), the daemon port of the first of the
    proxy's public ports whose daemon port is free.

    Args:
        taken: Ports to count as used; see :func:`is_port_free`.

    Returns:
        The port the daemon listens on.

    Raises:
        ToolError: If no port from 8443 up is free, or none of the proxy's.
    """
    proxied = proxy()
    if proxied is None:
        first, last = DEFAULT_PORT, MAX_PORT
        error = f"No free port was found from {DEFAULT_PORT} up."
    else:
        first = proxied["first"] + proxied["offset"]
        last = proxied["last"] + proxied["offset"]
        error = (
            f"None of the ports {proxied['first']}-{proxied['last']} the TLS "
            "proxy serves is free."
        )

    for port in range(first, last + 1):
        if is_port_free(port, taken):
            return port

    raise tool_error(error)


# --------------------------------------------------------------------------- #
# Behind a TLS proxy
# --------------------------------------------------------------------------- #
def proxy(strict: bool = True) -> Optional[dict]:
    """Says whether the daemons are served through a TLS proxy, and how.

    On a server several users share, such as the MariaDB Cloud Workbench's, a
    daemon cannot serve a certificate browsers trust: the key of the server's
    own certificate has to stay out of the users' reach, and the local CA of
    :mod:`mcp_plugin.lib.restd_certs` is trusted by no browser but the
    server's own. A proxy (nginx) answers there on public ports with the
    server's certificate and passes each request on, unencrypted, to a daemon
    that listens on the loopback only, on the public port plus an offset.

    The host has to be outside the cookie domain of whatever else the server
    serves (a sibling name, not the site's own name or one below it): any user
    can listen on a stopped daemon's port, so the content under that host is
    not the site's.

    The environment says so, or else :data:`PROXY_FILE` with the same names, a
    ``NAME=value`` line each:

    * ``MARIADB_RESTD_PROXY_HOST``: the host name the proxy serves; set, it
      turns this on;
    * ``MARIADB_RESTD_PROXY_PORTS``: the public ports, ``<first>-<last>`` or
      one port, 8443-8462 when not set;
    * ``MARIADB_RESTD_PROXY_PORT_OFFSET``: how far above its public port a
      daemon listens, 10000 when not set.

    Args:
        strict (bool): Whether settings that are not what they have to be
            raise. False gives None for them, as if there were no proxy: for
            reading a deployment that exists, which a wrong setting must not
            hide from the status, a stop or a delete.

    Returns:
        dict: ``host``, the ``first`` and ``last`` public port and the
        ``offset``; None when the daemons serve HTTPS themselves.

    Raises:
        ToolError: If strict and the host, the ports or the offset are not
            what they have to be.
    """
    try:
        return _read_proxy()
    except ValueError as error:
        if strict:
            raise tool_error(str(error)) from None
        return None


def _proxy_settings() -> dict:
    """The TLS proxy's three settings, by name.

    From the environment when it names a host; else from :data:`PROXY_FILE`,
    lines of ``NAME=value`` with ``#`` comments. Never a mix of the two.
    """
    if os.environ.get("MARIADB_RESTD_PROXY_HOST", "").strip():
        return {name: os.environ.get(name, "") for name in _PROXY_SETTINGS}

    settings = {}
    try:
        with open(PROXY_FILE, encoding="utf-8") as file:
            for line in file:
                name, separator, value = line.strip().partition("=")
                if separator and name.strip() in _PROXY_SETTINGS:
                    settings[name.strip()] = value
    except OSError:
        pass
    return settings


def _read_proxy() -> Optional[dict]:
    """Reads the TLS proxy's settings; see :func:`proxy`.

    Raises:
        ValueError: With the message for the setting that is wrong.
    """
    settings = _proxy_settings()
    host = settings.get("MARIADB_RESTD_PROXY_HOST", "").strip()
    if not host:
        return None
    # A host name or a bracketed IPv6 address, as it goes into an https URL:
    # a scheme, a port or a path would make one no browser can open.
    if re.fullmatch(r"[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\]", host) is None:
        raise ValueError(
            f"MARIADB_RESTD_PROXY_HOST has to be a host name, not '{host}'."
        )

    ports = settings.get("MARIADB_RESTD_PROXY_PORTS", "").strip()
    offset = settings.get("MARIADB_RESTD_PROXY_PORT_OFFSET", "").strip()
    first, last = DEFAULT_PROXY_PORTS
    if ports:
        match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", ports)
        if match is None:
            raise ValueError(
                "MARIADB_RESTD_PROXY_PORTS has to be <first>-<last> or one "
                f"port, not '{ports}'."
            )
        first, last = int(match.group(1)), int(match.group(2) or match.group(1))
        if not 0 < first <= last <= MAX_PORT:
            raise ValueError(
                f"MARIADB_RESTD_PROXY_PORTS has to be ports from 1 to {MAX_PORT}, "
                f"the first not above the last, not '{ports}'."
            )
    if offset and not offset.isdigit():
        raise ValueError(
            f"MARIADB_RESTD_PROXY_PORT_OFFSET has to be a number, not '{offset}'."
        )
    offset = int(offset) if offset else DEFAULT_PROXY_PORT_OFFSET
    # The daemon ports above the public ones, where the proxy itself listens,
    # and all of them ports.
    if offset <= last - first:
        raise ValueError(
            f"MARIADB_RESTD_PROXY_PORT_OFFSET has to be above {last - first}, so "
            f"that no daemon listens on one of the proxy's ports {first}-{last}, "
            f"not {offset}."
        )
    if last + offset > MAX_PORT:
        raise ValueError(
            f"The TLS proxy's ports {first}-{last} with the offset {offset} "
            f"do not fit below {MAX_PORT + 1}."
        )

    return {"host": host, "first": first, "last": last, "offset": offset}


def proxied_port(public: int) -> int:
    """The port a daemon listens on to be served on a public port.

    The port itself when there is no TLS proxy.

    Raises:
        ToolError: If the proxy does not serve the public port.
    """
    proxied = proxy()
    if proxied is None:
        return public
    if not proxied["first"] <= public <= proxied["last"]:
        raise tool_error(
            f"Port {public} is not one of the ports {proxied['first']}-"
            f"{proxied['last']} the TLS proxy serves."
        )
    return public + proxied["offset"]


def public_port(port: int) -> Optional[int]:
    """The public port the TLS proxy serves a daemon's port on, or None.

    None as well when the proxy's settings are wrong: what is read about a
    deployment does not fail on them (see :func:`proxy`).
    """
    proxied = proxy(strict=False)
    if proxied is None:
        return None
    public = port - proxied["offset"]
    return public if proxied["first"] <= public <= proxied["last"] else None


# --------------------------------------------------------------------------- #
# A deployment's files
# --------------------------------------------------------------------------- #
def _read_config(directory: str) -> configparser.ConfigParser:
    """Reads a deployment's configuration, a router-style INI file."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read(os.path.join(directory, CONFIG_FILE), encoding="utf-8")
    return parser


def read_deployment(directory: str) -> dict:
    """Reads what a deployment's files say about it.

    Args:
        directory (str): The deployment's folder.

    Returns:
        dict: ``directory``, ``port`` (the daemon's), ``url``,
        ``public_port`` (the port a TLS proxy serves the daemon on, None
        without one), ``metadata_schema``, ``accounts`` (the server accounts
        the daemon uses), ``rest_daemon_id``, ``log_path``, and what
        deployment.json holds: ``host`` and ``server_port`` of the server,
        ``connection_uri`` and ``sandbox_port`` (None when it is not a
        sandbox's). Behind a TLS proxy the ``url`` is the proxy's address.
    """
    config = _read_config(directory)
    port = config.getint("http_server", "port", fallback=DEFAULT_PORT)
    ssl = config.get("http_server", "ssl", fallback="1").lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    # The daemon's section and account options; a deployment written before
    # restd 26.10.0 has the old names ([mysql_rest_service], mysql_user, ...).
    service = (
        "mariadb_rest_service"
        if config.has_section("mariadb_rest_service")
        else "mysql_rest_service"
    )
    accounts = []
    for option in ("metadata_user", "data_user", "mysql_user", "mysql_user_data_access"):
        account = config.get(service, option, fallback="")
        if account and account not in accounts:
            accounts.append(account)

    logging_folder = config.get(
        "DEFAULT", "logging_folder", fallback=os.path.join(directory, "log")
    )

    recorded = {}
    try:
        with open(os.path.join(directory, DEPLOYMENT_FILE), encoding="utf-8") as file:
            recorded = json.load(file)
    except (OSError, ValueError):
        pass

    host, server_port = recorded.get("host"), recorded.get("server_port")
    if host is None:
        # Set up by hand: the configuration has the server's address.
        destination = config.get(service, "mysql_read_write_destinations", fallback="")
        first = destination.split(",")[0].strip()
        if first:
            host, _, port_text = first.rpartition(":")
            if not host:
                host, port_text = first, "3306"
            host = host.strip("[]")
            server_port = int(port_text) if port_text.isdigit() else None

    # A daemon behind a TLS proxy serves plain HTTP; one set up before the
    # proxy came serves HTTPS itself, and keeps its own address.
    public = None if ssl else public_port(port)
    if public is not None:
        url = f"https://{proxy()['host']}:{public}"
    else:
        url = f"{'https' if ssl else 'http'}://localhost:{port}"

    return {
        "directory": directory,
        "port": port,
        "url": url,
        "public_port": public,
        "metadata_schema": config.get(
            service, "metadata_schema", fallback=DEFAULT_METADATA_SCHEMA
        ),
        "accounts": accounts,
        "rest_daemon_id": config.get(service, "rest_daemon_id", fallback=None),
        "log_path": os.path.join(logging_folder, os.path.basename(LOG_FILE)),
        "host": host,
        "server_port": server_port,
        "connection_uri": recorded.get("connection_uri"),
        "socket": recorded.get("socket"),
        "sandbox_port": recorded.get("sandbox_port"),
    }


def deployment_dirs(sandbox_base_dir: Optional[str] = None) -> list:
    """Lists the folders of every deployment this plugin knows of.

    Those of the sandboxes in sandbox_base_dir, and those in the deployments
    root, sorted by path.

    Args:
        sandbox_base_dir (str): The folder the sandboxes are in, or None to
            leave the sandboxes out.

    Returns:
        list: The deployment folders.
    """
    root = deployments_root()
    try:
        names = os.listdir(root)
    except OSError:
        names = []
    found = [
        os.path.join(root, name)
        for name in names
        if is_deployment(os.path.join(root, name))
    ]

    if sandbox_base_dir:
        base = os.path.abspath(os.path.expanduser(sandbox_base_dir))
        try:
            names = os.listdir(base)
        except OSError:
            names = []
        for name in names:
            if name.isdigit():
                found += sandbox_deployment_dirs(base, int(name))

    return sorted(found)


def taken_ports(sandbox_base_dir: Optional[str] = None) -> set:
    """The daemon ports of every known deployment, running or not."""
    ports = set()
    for directory in deployment_dirs(sandbox_base_dir):
        try:
            ports.add(read_deployment(directory)["port"])
        except (configparser.Error, ValueError):
            continue
    return ports


# --------------------------------------------------------------------------- #
# The process
# --------------------------------------------------------------------------- #
def _read_pid(directory: str) -> Optional[int]:
    try:
        with open(os.path.join(directory, PID_FILE), encoding="utf-8") as file:
            return int(file.read().strip())
    except (OSError, ValueError):
        return None


# The daemons this server started, by pid: only these are its children, and
# only these does it reap - another pid could be any child of this process,
# a task's say, whose own Popen would then never learn how it ended.
_started: dict = {}


def _is_alive(pid: int) -> bool:
    """Returns whether a process is still running."""
    started = _started.get(pid)
    if started is not None:
        # A daemon this server started and that has exited is its zombie
        # until it is reaped, and a zombie still answers signal 0.
        if started.poll() is None:
            return True
        del _started[pid]
        return False

    if os.name == "nt":
        import ctypes

        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

    return True


def _command_line(pid: int) -> Optional[list]:
    """A process's command line, or None where it cannot be read.

    Linux keeps the arguments apart (/proc/<pid>/cmdline); ps, which macOS
    needs, joins them with spaces, so there it is one string: an argument
    holding a space could not be told from two.
    """
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        try:
            size = wintypes.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(
                handle, 0, buffer, ctypes.byref(size)
            ):
                return None
            # The image only: enough to tell a daemon from what reused its pid.
            return [buffer.value]
        finally:
            kernel32.CloseHandle(handle)

    try:
        with open(f"/proc/{pid}/cmdline", "rb") as file:
            raw = file.read()
        return [argument.decode("utf-8", "replace") for argument in raw.split(b"\0") if argument]
    except OSError:
        pass
    try:
        completed = subprocess.run(
            ["ps", "-ww", "-o", "args=", "-p", str(pid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return [completed.stdout.strip()]


def _is_daemon(pid: int, directory: str) -> bool:
    """Whether a live process is this deployment's daemon, rather than what
    reused the pid a killed one left in its pid file.

    It runs this deployment's configuration file, or - where only the
    executable can be told - is a mariadb-restd. A process whose command
    line cannot be read at all is taken at its word.
    """
    if pid in _started:
        return True
    arguments = _command_line(pid)
    if arguments is None:
        return True
    config = os.path.realpath(os.path.join(directory, CONFIG_FILE))
    if os.name == "nt":
        return os.path.basename(arguments[0]).lower().startswith(RESTD_NAME)
    if any(os.path.realpath(argument) == config for argument in arguments):
        return True
    # A command line ps joined: the daemon is started with the configuration
    # file last, after -c, so all that follows the last " -c " is its path.
    _, found, rest = " ".join(arguments).rpartition(" -c ")
    return bool(found) and os.path.realpath(rest) == config


def running_pid(directory: str) -> Optional[int]:
    """Returns the pid of a deployment's daemon if it is running, else None.

    A pid file whose process is gone, or is not this daemon - the pid was
    used again after the daemon was killed - is removed: it is stopped.
    """
    pid = _read_pid(directory)
    if pid is None:
        return None
    if not _is_alive(pid) or not _is_daemon(pid, directory):
        _remove_pid_file(directory)
        return None
    return pid


def _remove_pid_file(directory: str) -> None:
    try:
        os.remove(os.path.join(directory, PID_FILE))
    except FileNotFoundError:
        pass


def _tail(path: str, lines: int = _LOG_TAIL_LINES) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as file:
            return "".join(collections.deque(file, maxlen=lines)).strip()
    except OSError:
        return ""


def status(directory: str) -> dict:
    """Reports a deployment and whether its daemon is running.

    Args:
        directory (str): The deployment's folder.

    Returns:
        dict: What :func:`read_deployment` reports, without the accounts and
        the daemon's id, plus ``status`` ('running' or 'stopped') and ``pid``.
    """
    report = read_deployment(directory)
    del report["accounts"], report["rest_daemon_id"]
    pid = running_pid(directory)
    report["status"] = "running" if pid is not None else "stopped"
    report["pid"] = pid
    return report


def _spawn_detached(args: list, env: dict, console_path: str) -> subprocess.Popen:
    """Starts a process that outlives this one, its output going to a file.

    As the shell's sandbox starts a server: a session of its own on POSIX, so
    no signal for this process's group reaches it; on Windows a hidden console
    of its own (CREATE_NO_WINDOW rather than DETACHED_PROCESS, which would
    make a console program open a visible one).
    """
    os.makedirs(os.path.dirname(console_path), exist_ok=True)
    with open(console_path, "ab") as console:
        kwargs = {
            "stdin": subprocess.DEVNULL,
            "stdout": console,
            "stderr": subprocess.STDOUT,
            "env": env,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            ) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        return subprocess.Popen(args, **kwargs)


def start(restd: Optional[str], directory: str, timeout: float = START_TIMEOUT) -> dict:
    """Starts a deployment's daemon, unless it is running already.

    Started detached, so that it keeps running when the MCP server ends, and
    waited for until it accepts connections on its port.

    Args:
        restd (str): The mariadb-restd executable, or None to find it.
        directory (str): The deployment's folder.
        timeout (float): Seconds to wait for the daemon to listen.

    Returns:
        dict: The deployment's :func:`status`.

    Raises:
        ToolError: If the folder is no deployment, there is no executable, or
            the daemon exits or does not listen in time; the error quotes the
            end of its logs.
    """
    if not is_deployment(directory):
        raise tool_error(f"'{directory}' is no {RESTD_NAME} deployment.")

    if running_pid(directory) is not None:
        return status(directory)

    # Left by a daemon that was killed; mariadb-restd would refuse to start.
    _remove_pid_file(directory)

    if restd is None:
        restd = find_restd()
        if restd is None:
            raise tool_error(
                f"{RESTD_NAME} was not found in {searched_places()}."
            )

    deployment = read_deployment(directory)
    if is_listening(deployment["port"]):
        raise tool_error(
            f"Port {deployment['port']} is in use by another program, so the "
            f"REST Daemon of '{directory}' cannot listen on it."
        )

    os.makedirs(os.path.join(directory, "run"), exist_ok=True)
    env = dict(os.environ)
    # How the start script the setup writes says where the pid file goes;
    # ROUTER_PID is the name a daemon older than 26.10.0 reads.
    env["MARIADB_RESTD_PID"] = os.path.join(directory, PID_FILE)
    env["ROUTER_PID"] = env["MARIADB_RESTD_PID"]

    console_path = os.path.join(directory, CONSOLE_LOG_FILE)
    process = _spawn_detached(
        [restd, "-c", os.path.join(directory, CONFIG_FILE)], env, console_path
    )
    _started[process.pid] = process

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        exit_code = process.poll()
        if exit_code is not None:
            raise tool_error(
                f"The REST Daemon of '{directory}' exited with code "
                f"{exit_code} at start.\n{_failure_log(directory, deployment)}"
            )
        # Up once it listens and has written its pid file, which may come a
        # moment after the port: reported before it, it would be stopped.
        if is_listening(deployment["port"]) and _read_pid(directory) is not None:
            return status(directory)
        time.sleep(0.2)

    # Neither up nor gone: it is not left half started.
    _terminate(process.pid, STOP_TIMEOUT)
    _remove_pid_file(directory)
    raise tool_error(
        f"The REST Daemon of '{directory}' did not listen on port "
        f"{deployment['port']} within {timeout:g} seconds.\n"
        f"{_failure_log(directory, deployment)}"
    )


def _failure_log(directory: str, deployment: dict) -> str:
    """The ends of a daemon's console output and log, for an error."""
    parts = []
    for path in (os.path.join(directory, CONSOLE_LOG_FILE), deployment["log_path"]):
        tail = _tail(path)
        if tail:
            parts.append(f"{path}:\n{tail}")
    return "\n".join(parts) or "It wrote nothing to its logs."


def _terminate(pid: int, timeout: float) -> None:
    """Asks a process to end, and kills it if it does not in time."""
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        return

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_alive(pid):
            return
        time.sleep(0.1)

    try:
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    except (ProcessLookupError, OSError):
        return

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _is_alive(pid):
        time.sleep(0.1)


def stop(directory: str, timeout: float = STOP_TIMEOUT) -> dict:
    """Stops a deployment's daemon, unless it is stopped already.

    It is asked to end, waited for, and killed if it does not end in time.

    Args:
        directory (str): The deployment's folder.
        timeout (float): Seconds to wait for it to end before killing it.

    Returns:
        dict: The deployment's :func:`status`.

    Raises:
        ToolError: If the folder is no deployment.
    """
    if not is_deployment(directory):
        raise tool_error(f"'{directory}' is no {RESTD_NAME} deployment.")

    pid = running_pid(directory)
    if pid is not None:
        _terminate(pid, timeout)

    # It removes the file itself when it ends cleanly, but not when killed.
    _remove_pid_file(directory)
    return status(directory)


def delete_directory(directory: str) -> None:
    """Stops a deployment's daemon and deletes the deployment's folder.

    Args:
        directory (str): The deployment's folder.
    """
    if is_deployment(directory):
        stop(directory)

    # Windows can hold on to a file of a process that has only just ended.
    for attempt in range(5):
        try:
            shutil.rmtree(directory)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.5)


# --------------------------------------------------------------------------- #
# The setup
# --------------------------------------------------------------------------- #
def _setup_uri(user: str, host: str, port: int) -> str:
    """The account URI --setup takes, without a password."""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{urllib.parse.quote(user, safe='')}@{host}:{port}"


def setup(
    restd: str,
    directory: str,
    connection: dict,
    password: str,
    port: int,
    metadata_schema: str = DEFAULT_METADATA_SCHEMA,
    record: Optional[dict] = None,
    timeout: float = SETUP_TIMEOUT,
    certificate: Optional[dict] = None,
) -> str:
    """Runs ``mariadb-restd --setup`` into a folder.

    Args:
        restd (str): The mariadb-restd executable.
        directory (str): The deployment's folder; it must not exist yet, or
            be empty.
        connection (dict): The admin account's connection data, as
            ``shell.parse_uri`` gives it: ``user``, ``host``, ``port`` and
            perhaps ``socket``.
        password (str): The admin account's password, written to the
            setup's stdin, as is a JWT secret generated for the daemon.
        port (int): The port the daemon will listen on.
        metadata_schema (str): The REST metadata schema it will serve.
        record (dict): What to keep in the deployment's deployment.json.
        timeout (float): Seconds the setup may take.
        certificate (dict): The HTTPS certificate to serve, its `cert` and
            `key` paths (see :mod:`mcp_plugin.lib.restd_certs`); the setup
            makes one of its own when None. Behind a TLS proxy
            (:func:`proxy`) the daemon serves plain HTTP on the loopback
            instead, and this is not used.

    Returns:
        str: What the setup printed.

    Raises:
        ToolError: If the setup fails; the error quotes what it printed.
    """
    host = connection.get("host") or "localhost"
    command = [
        restd,
        "--setup",
        _setup_uri(connection.get("user") or "root", host, connection.get("port") or 3306),
        "--directory",
        directory,
        f"--conf-set-option=http_server.port={port}",
    ]
    if connection.get("socket"):
        command += ["--socket", connection["socket"]]
    if metadata_schema != DEFAULT_METADATA_SCHEMA:
        command += ["--metadata-schema", metadata_schema]
    if proxy() is not None:
        # The proxy has the certificate and reaches the daemon on the
        # loopback; nothing else does.
        command += [
            "--conf-set-option=http_server.bind_address=127.0.0.1",
            "--conf-set-option=http_server.ssl=0",
        ]
    elif certificate is not None:
        command += [
            f"--conf-set-option=http_server.ssl_cert={certificate['cert']}",
            f"--conf-set-option=http_server.ssl_key={certificate['key']}",
        ]

    # --setup creates the deployment's folder but not the one it is in, the
    # first time ~/.mariadb-restd itself.
    os.makedirs(os.path.dirname(os.path.abspath(directory)), exist_ok=True)

    try:
        completed = subprocess.run(
            command,
            # The password, then the JWT secret the setup asks for after it:
            # neither goes on the command line, which every user can read.
            input=f"{password}\n{secrets.token_hex(32)}\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise tool_error(
            f"{RESTD_NAME} --setup did not finish within {timeout:g} seconds."
        ) from error
    except OSError as error:
        raise tool_error(f"{RESTD_NAME} could not be run: {error}") from error

    # The password prompt is part of stdout, and says nothing.
    output = "\n".join(
        part.strip() for part in (completed.stdout, completed.stderr) if part.strip()
    )
    if completed.returncode != 0:
        raise tool_error(
            f"{RESTD_NAME} --setup failed (exit code {completed.returncode}).\n"
            f"{output}"
        )

    config.write_json_file(os.path.join(directory, DEPLOYMENT_FILE), record or {})
    return output


def generated_accounts(deployment: dict) -> list:
    """The server accounts --setup created for a deployment, to drop with it."""
    return [
        account
        for account in deployment["accounts"]
        if _GENERATED_ACCOUNT.match(account)
    ]
