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
#
# The statements are translated from mariadb-operator, pkg/sql/sql.go and
# pkg/sql/error.go (https://github.com/mariadb-operator/mariadb-operator), at
# commit 42cd9893. Copyright (c) 2023 MariaDB plc, MIT licence; see
# operator/LICENSE.

"""The engine's SQL on a node (dba_plugin/docs/topology-manager-contract.md,
section 10.1).

The only place that builds the client command and reads its answer. SQL
runs through the ``mariadb`` client on the node itself, as root over
:meth:`NodeAccess.run <dba_plugin.dba_core.lib.access.base.NodeAccess.run>`;
the local ``root`` account is authenticated by the Unix socket, so there is
no database password to store or pass. The statements go in on stdin - so a
secret in one never reaches a command line - and the answer comes back as
the client's ``--xml`` output: one document per result set, NULL marked,
every value escaped, the same for ``SHOW`` and ``SELECT``. A failed
statement ends the call (the client stops at the first error); its exit
code and its ``ERROR <code> (<state>)`` line become a :class:`SqlError`,
which keeps the result sets read before it.

The engine calls the typed functions (:func:`replica_status`,
:func:`global_status`, :func:`change_master`, ...), so the transport can
change without touching it. Every value that goes into a statement is
quoted here: :func:`identifier`, :func:`literal`, :func:`account`. Literals
are written for the server's default ``sql_mode``; a call whose statements
hold a backslash first takes ``NO_BACKSLASH_ESCAPES`` out of its session's
``sql_mode``, so they mean the same whatever the server's ``sql_mode`` is.

The status readers (:func:`read_member`, :func:`set_reading`,
:func:`arbiter_members`) map what a node answers to the words of contract
section 6.1, in the shape :func:`dba_plugin.dba_core.lib.topology.status.build`
takes as ``readings``.

What the live servers answered (the fixtures of ``tests/unit/node_sql``):
the client prints the failing statement on stderr unless told not to
(``--skip-print-query-on-error``, so a secret in it stays out of the error);
binary values are raw bytes unless ``--binary-as-hex``; control characters
in a value are written as they are, which XML 1.0 does not allow, so the
parser carries them through itself; a Galera node outside the primary
component answers ``SHOW`` and ``information_schema`` but refuses tables
(error 1047).
"""

# cSpell:ignore MariaDB mariabackup wsrep gtid GTIDs xsi semi sst repl Galera
# cSpell:ignore unix_socket varchar Synced Desynced garbd

import hashlib
import re
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from typing import Optional

from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.general import DbaError, is_int
# operator: pkg/sql/sql.go parseBool
from dba_plugin.dba_core.lib.settings_fields import as_bool, as_int  # noqa: F401 (also the engine's)
from dba_plugin.dba_core.lib.topology import catalogue as cat

# --- The client -------------------------------------------------------------------------

#: The options every call runs the client with, after a ``--defaults-file``.
CLIENT_OPTIONS = ("--batch", "--xml", "--skip-print-query-on-error", "--binary-as-hex",
                  "--default-character-set=utf8mb4")
#: Seconds a call may take where the caller names no timeout.
DEFAULT_TIMEOUT = 60.0


@dataclass(frozen=True)
class Client:
    """How the ``mariadb`` client is run on a node.

    Args:
        program (str): The client: a name on the node's PATH or an absolute path.
        socket (str): The server's Unix socket; the client's default
            (its option files') without one.
        defaults_file (str): An option file read in place of the default ones.
    """

    program: str = "mariadb"
    socket: Optional[str] = None
    defaults_file: Optional[str] = None

    def argv(self) -> list:
        """The command that reads statements on stdin and answers in XML."""
        argv = [self.program]
        if self.defaults_file:
            argv.append(f"--defaults-file={self.defaults_file}")  # must come first
        argv += CLIENT_OPTIONS
        if self.socket:
            argv.append(f"--socket={self.socket}")
        return argv


#: The client on the PATH, talking to the server its option files name.
LOCAL = Client()

# Client errors (2xxx) that say the server is not there to answer.
CR_CONNECTION_ERROR = 2002   # no server at the socket
CR_CONN_HOST_ERROR = 2003
CR_SERVER_GONE_ERROR = 2006
CR_SERVER_LOST = 2013
SERVER_DOWN_CODES = frozenset({CR_CONNECTION_ERROR, CR_CONN_HOST_ERROR, CR_SERVER_GONE_ERROR, CR_SERVER_LOST})
# Server errors the functions here look for.
# operator: pkg/sql/error.go SQLConnectionNotExists
ER_MASTER_CONNECTION_NOT_EXISTS = 1617   # no replica connection of that name
# operator: pkg/sql/error.go SQLNonexistingGrant
ER_NONEXISTING_GRANT = 1141
# operator: pkg/sql/error.go SQLUnknownSystemVariable
ER_UNKNOWN_SYSTEM_VARIABLE = 1193
# operator: pkg/sql/error.go IsGtidSlavePosNoValueForDomain
ER_GTID_SLAVE_POS_NO_DOMAIN = 1948       # gtid_slave_pos cleared while the binary log has the domain
ER_UNKNOWN_TABLE = 1109                  # an information_schema table of a plugin not loaded
ER_UNKNOWN_COM_ERROR = 1047              # a Galera node not in the primary component refuses tables


class SqlError(DbaError):
    """A statement failed on the node, or the client could not run it.

    Attributes:
        code (int): The MariaDB error number; None where the client gave none
            (it could not be started, say).
        state (str): The SQLSTATE; None without one.
        message (str): The error's text, secrets the call named masked.
        line (int): The line of the statements the error was raised on; None
            without one.
        node (str): The node's name.
        exit_code (int): The client's exit code.
        result_sets (list): The :class:`ResultSet` read before the error.
    """

    def __init__(self, message: str, *, code: Optional[int] = None, state: Optional[str] = None,
                 line: Optional[int] = None, node: Optional[str] = None, exit_code: Optional[int] = None,
                 result_sets: Optional[list] = None):
        self.code = code
        self.state = state
        self.message = message
        self.line = line
        self.node = node
        self.exit_code = exit_code
        self.result_sets = list(result_sets or [])
        where = f" on `{node}`" if node else ""
        if code is None:
            super().__init__(f"The SQL client failed{where}: {message}")
        else:
            super().__init__(f"MariaDB error {code}{f' ({state})' if state else ''}{where}: {message}")

    @property
    def server_down(self) -> bool:
        """Whether the server was not there to answer (stopped, or lost on the way)."""
        return self.code in SERVER_DOWN_CODES


@dataclass(frozen=True)
class ResultSet:
    """One result set of a call.

    Args:
        statement (str): The statement that produced it, as the client echoed it.
        columns (tuple): The column names in order; empty where there are no rows
            (the client names columns only in rows).
        rows (list): One dict per row, column name to its text, None for NULL. A
            column name used twice keeps the later value.
    """

    statement: str
    columns: tuple = ()
    rows: list = field(default_factory=list)

    def first(self) -> Optional[dict]:
        """The first row, or None."""
        return self.rows[0] if self.rows else None


# --- Quoting ----------------------------------------------------------------------------

def identifier(name: str) -> str:
    """A schema, table or column name quoted with backticks.

    Args:
        name (str): The name; not empty, no NUL.
    """
    if not isinstance(name, str) or not name or "\0" in name:
        raise DbaError(f"{name!r} is no SQL identifier.")
    return "`" + name.replace("`", "``") + "`"


_LITERAL_ESCAPES = {"\\": "\\\\", "'": "''", "\0": "\\0", "\x1a": "\\Z"}


def literal(value) -> str:
    """A value as an SQL literal: strings quoted for the default ``sql_mode``
    (``NO_BACKSLASH_ESCAPES`` off - :func:`execute` takes care of that),
    whole numbers as they are, ``True``/``False`` as ``1``/``0``, None as ``NULL``.

    Args:
        value: The value.
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if is_int(value):
        return str(value)
    if not isinstance(value, str):
        raise DbaError(f"{value!r} cannot be written as an SQL literal.")
    return "'" + "".join(_LITERAL_ESCAPES.get(c, c) for c in value) + "'"


def account(user: str, host: str = "%") -> str:
    """An account name, ``'user'@'host'``.

    Args:
        user (str): The user name; not empty.
        host (str): The host it may connect from: a name, an address or a pattern.
    """
    if not isinstance(user, str) or not user:
        raise DbaError("An account has a user name.")
    if not isinstance(host, str) or not host:
        raise DbaError("An account has a host, `%` for any.")
    return f"{literal(user)}@{literal(host)}"


_VARIABLE = re.compile(r"[a-z_][a-z0-9_]*", re.IGNORECASE)
_PRIVILEGE = re.compile(r"[A-Z]+( [A-Z]+)*")
_GTID_POS = re.compile(r"(\d+-\d+-\d+(\s*,\s*\d+-\d+-\d+)*)?")


def _variable(name: str) -> str:
    if not isinstance(name, str) or not _VARIABLE.fullmatch(name):
        raise DbaError(f"{name!r} is no system variable name.")
    return name.lower()


def _gtid(value: str, what: str) -> str:
    if not isinstance(value, str) or not _GTID_POS.fullmatch(value.strip()):
        raise DbaError(f"{what} is a list of GTIDs (`0-1-42,1-2-7`), not {value!r}.")
    return value.strip()


def _connection(name: str) -> str:
    """A replica connection name after ``START REPLICA`` and the like; the
    default connection is the empty name and written as nothing."""
    if name is None or name == "":
        return ""
    if not isinstance(name, str) or len(name) > 64:
        raise DbaError(f"{name!r} is no replica connection name.")
    return " " + literal(name)


# --- Running statements -----------------------------------------------------------------

# Takes NO_BACKSLASH_ESCAPES out of the session's sql_mode, whatever its place in the list.
_DEFAULT_ESCAPES = ("SET SESSION sql_mode = TRIM(BOTH ',' FROM REPLACE(CONCAT(',', @@SESSION.sql_mode, ','), "
                    "',NO_BACKSLASH_ESCAPES,', ','))")
_ERROR = re.compile(r"^ERROR (\d+)(?: \(([0-9A-Z]{5})\))?(?: at line (\d+))?: (.*)$", re.MULTILINE)


def script(statements) -> bytes:
    """The client's stdin for one statement or a list of them.

    Args:
        statements: A statement, or a list of them; without the closing ``;``.
    """
    if isinstance(statements, str):
        statements = [statements]
    if not statements or not all(isinstance(s, str) and s.strip() for s in statements):
        raise DbaError("Statements are a non-empty list of SQL strings.")
    statements = [s.strip().rstrip(";").rstrip() for s in statements]
    if any("\\" in s for s in statements):
        statements.insert(0, _DEFAULT_ESCAPES)
    return "".join(f"{s};\n" for s in statements).encode("utf-8")


def execute(access, statements, *, client: Client = LOCAL, timeout: Optional[float] = None,
            secrets=()) -> list:
    """Runs statements on a node's server in one client call.

    Args:
        access (NodeAccess): The node.
        statements: A statement, or a list of them run in order in one session.
        client (Client): How the client is run.
        timeout (float): Seconds; :data:`DEFAULT_TIMEOUT` without one.
        secrets: Strings to mask in an error's message (passwords in the
            statements).

    Returns:
        A list of :class:`ResultSet`, one per statement that returns rows
        (``SET``, ``CHANGE MASTER`` and the like return none).

    Raises:
        SqlError: A statement failed, or the client did not run.
        NodeUnreachable: The node could not be reached.
        NodeTimeout: The call did not end in time.
    """
    stdin = script(statements)
    result = access.run(client.argv(), stdin=stdin, timeout=timeout or DEFAULT_TIMEOUT,
                        component=cat.MARIADB, as_root=True)
    node = access.node.get("name")
    try:
        result_sets = parse(result.stdout)
    except DbaError:
        if result.ok:
            raise
        result_sets = []
    if not result.ok:
        failure = error(result.stderr, exit_code=result.exit_code, node=node, secrets=secrets,
                        result_sets=result_sets)
        if failure.line is not None and stdin.startswith(_DEFAULT_ESCAPES.encode()):
            failure.line = max(failure.line - 1, 1)  # counted in the caller's statements
        raise failure
    return result_sets


def query(access, statement: str, **kwargs) -> list:
    """The rows of one statement's result set.

    Args:
        access (NodeAccess): The node.
        statement (str): One statement that returns rows.
        **kwargs: ``client``, ``timeout``, ``secrets`` as for :func:`execute`.

    Returns:
        The rows, as :class:`ResultSet` has them.
    """
    result_sets = execute(access, statement, **kwargs)
    return result_sets[0].rows if result_sets else []


# The part of a syntax error that quotes the statement; the server cuts it at 80 characters, so a
# secret in it may be only partly there.
_NEAR = re.compile(r"near '.*' at line (\d+)", re.DOTALL)


def _mask(text: str, secrets) -> str:
    secrets = [s for s in secrets or () if s]
    if not secrets:
        return text
    text = _NEAR.sub(r"near '****' at line \1", text)
    for secret in secrets:
        # as given, and as a literal writes it (quotes doubled, backslashes escaped)
        for form in (secret, literal(secret)[1:-1]):
            text = text.replace(form, "****")
    return text


def error(stderr: bytes, *, exit_code: Optional[int] = None, node: Optional[str] = None, secrets=(),
          result_sets=None) -> SqlError:
    """The :class:`SqlError` of a failed client call, from its stderr.

    Args:
        stderr (bytes): What the client wrote on stderr.
        exit_code (int): Its exit code.
        node (str): The node's name, for the message.
        secrets: Strings to mask in the message.
        result_sets (list): The result sets read before the error.
    """
    text = _mask(stderr.decode("utf-8", errors="replace"), secrets)
    found = _ERROR.search(text)
    if found:
        return SqlError(found.group(4).strip(), code=int(found.group(1)), state=found.group(2),
                        line=int(found.group(3)) if found.group(3) else None, node=node, exit_code=exit_code,
                        result_sets=result_sets)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    message = lines[-1] if lines else f"it ended with exit code {exit_code} and no message"
    return SqlError(message, node=node, exit_code=exit_code, result_sets=result_sets)


# --- Reading the XML --------------------------------------------------------------------

_XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
_DOCUMENT_START = re.compile(r"<\?xml[^>]*\?>")
# Characters XML 1.0 does not allow, which the client writes as they are: carried through the
# parser as private-use characters and turned back after.
_NOT_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_CARRIED = 0xF700
_CARRIED_BACK = re.compile("[\uF700-\uF71F]")


def _carry(text: str) -> str:
    return _NOT_XML.sub(lambda m: chr(_CARRIED + ord(m.group())), text)


def _uncarry(text):
    return None if text is None else _CARRIED_BACK.sub(lambda m: chr(ord(m.group()) - _CARRIED), text)


def parse(stdout: bytes) -> list:
    """The result sets of the client's ``--xml`` output.

    Args:
        stdout (bytes): What the client wrote: one XML document per result set.

    Returns:
        A list of :class:`ResultSet`.

    Raises:
        DbaError: The output is not what the client writes.
    """
    text = _carry(stdout.decode("utf-8", errors="replace"))
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise DbaError("The SQL client's answer holds a document type, which it never writes.")
    starts = [m.start() for m in _DOCUMENT_START.finditer(text)]
    if not starts:
        if text.strip():
            raise DbaError(f"The SQL client did not answer in XML: {text.strip()[:200]!r}")
        return []
    result_sets = []
    for start, end in zip(starts, starts[1:] + [len(text)]):
        try:
            root = ElementTree.fromstring(text[start:end])
        except ElementTree.ParseError as e:
            raise DbaError(f"The SQL client's XML answer could not be read: {e}") from e
        if root.tag != "resultset":
            raise DbaError(f"The SQL client answered <{root.tag}> where a <resultset> was expected.")
        columns, rows = [], []
        for row in root.iter("row"):
            values = {}
            for item in row.iter("field"):
                name = _uncarry(item.get("name"))
                values[name] = None if item.get(_XSI_NIL) == "true" else _uncarry(item.text or "")
                if not rows and name not in columns:
                    columns.append(name)
            rows.append(values)
        result_sets.append(ResultSet(_uncarry(root.get("statement") or "").strip(), tuple(columns), rows))
    return result_sets


# --- Values -----------------------------------------------------------------------------

def _onoff(value) -> str:
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    return literal(value)


# --- Variables and status ---------------------------------------------------------------

def _show(access, what: str, names, like: Optional[str], kwargs) -> dict:
    statement = f"SHOW GLOBAL {what}"
    if names is not None:
        names = [_variable(n) for n in names]
        if not names:
            return {}
        statement += f" WHERE Variable_name IN ({', '.join(literal(n) for n in names)})"
    elif like is not None:
        statement += f" LIKE {literal(like)}"
    return _by_name(query(access, statement, **kwargs))


def _by_name(rows: list) -> dict:
    """``SHOW ... VARIABLES``/``STATUS`` rows as lower-case name to value."""
    return {row["Variable_name"].lower(): row["Value"] for row in rows}


def _value(sets: list, index: int, name: str) -> Optional[str]:
    """A value of the first row of the result set at ``index``; None without one."""
    row = sets[index].first() if len(sets) > index else None
    return row.get(name) if row else None


def global_variables(access, names=None, *, like: Optional[str] = None, **kwargs) -> dict:
    """Global system variables (``SHOW GLOBAL VARIABLES``).

    Args:
        access (NodeAccess): The node.
        names: The variables to read; all without them. A name the server
            does not know is left out of the answer.
        like (str): A ``LIKE`` pattern in place of ``names``.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.

    Returns:
        A dict, lower-case variable name to its value as text.
    """
    return _show(access, "VARIABLES", names, like, kwargs)


def global_status(access, names=None, *, like: Optional[str] = None, **kwargs) -> dict:
    """Global status variables (``SHOW GLOBAL STATUS``).

    Args:
        access (NodeAccess): The node.
        names: The variables to read; all without them. A name the server
            does not know is left out of the answer.
        like (str): A ``LIKE`` pattern in place of ``names``.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.

    Returns:
        A dict, lower-case variable name to its value as text.
    """
    return _show(access, "STATUS", names, like, kwargs)


# operator: pkg/sql/sql.go SystemVariable
def system_variable(access, name: str, **kwargs) -> Optional[str]:
    """One global system variable's value (``@@global.<name>``).

    Args:
        access (NodeAccess): The node.
        name (str): The variable.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.

    Returns:
        Its value as text; None for NULL.

    Raises:
        SqlError: Also for a variable the server does not know (1193).
    """
    name = _variable(name)
    row = query(access, f"SELECT @@global.{name} AS {identifier(name)}", **kwargs)
    return row[0][name] if row else None


# operator: pkg/sql/sql.go SetSystemVariable
def set_global(access, name: str, value, **kwargs) -> None:
    """Sets a global system variable.

    Args:
        access (NodeAccess): The node.
        name (str): The variable.
        value: True/False (``ON``/``OFF``), a whole number or a string.
        **kwargs: ``client``, ``timeout``, ``secrets`` as for :func:`execute`.
    """
    execute(access, f"SET GLOBAL {_variable(name)} = {_onoff(value)}", **kwargs)


def set_globals(access, values: dict, **kwargs) -> None:
    """Sets global system variables in one client call, in order; a value
    of None sets a variable's default.

    Args:
        access (NodeAccess): The node.
        values (dict): The values by variable, as for :func:`set_global`.
        **kwargs: ``client``, ``timeout``, ``secrets`` as for :func:`execute`.
    """
    execute(access, [f"SET GLOBAL {_variable(name)} = {'DEFAULT' if value is None else _onoff(value)}"
                     for name, value in values.items()], **kwargs)


# operator: pkg/sql/sql.go GetReadOnly
def read_only(access, **kwargs) -> Optional[bool]:
    """Whether the server refuses writes (``read_only``). The engine keeps
    the writer of a set the only member with it off.

    Args:
        access (NodeAccess): The node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    return as_bool(system_variable(access, "read_only", **kwargs))


# operator: pkg/sql/sql.go EnableReadOnly
# operator: pkg/sql/sql.go DisableReadOnly
def set_read_only(access, enabled: bool, **kwargs) -> None:
    """Turns ``read_only`` on or off.

    Args:
        access (NodeAccess): The node.
        enabled (bool): On (the node refuses writes) or off (the writer).
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    set_global(access, "read_only", bool(enabled), **kwargs)


# --- Semi-synchronous replication -------------------------------------------------------

# operator: pkg/sql/sql.go IsSemiSyncMasterEnabled
def semi_sync_master_enabled(access, **kwargs) -> Optional[bool]:
    """Whether the primary side of semi-synchronous replication is on.

    Args:
        access (NodeAccess): The node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    return as_bool(system_variable(access, "rpl_semi_sync_master_enabled", **kwargs))


# operator: pkg/sql/sql.go EnableSemiSyncMaster
# operator: pkg/sql/sql.go DisableSemiSyncMaster
def set_semi_sync_master(access, enabled: bool, **kwargs) -> None:
    """Turns the primary side of semi-synchronous replication on or off.
    Off also releases the sessions waiting for an acknowledgment.

    Args:
        access (NodeAccess): The node.
        enabled (bool): On or off.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    set_global(access, "rpl_semi_sync_master_enabled", bool(enabled), **kwargs)


def set_semi_sync_replica(access, enabled: bool, **kwargs) -> None:
    """Turns the replica side of semi-synchronous replication on or off; it
    applies when the replica's I/O thread starts next.

    Args:
        access (NodeAccess): The node.
        enabled (bool): On or off.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    set_global(access, "rpl_semi_sync_slave_enabled", bool(enabled), **kwargs)


# operator: pkg/sql/sql.go SemiSyncMasterClients
def semi_sync_master_clients(access, **kwargs) -> Optional[int]:
    """How many replicas are connected as semi-synchronous replicas, able to acknowledge.

    Args:
        access (NodeAccess): The node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    return as_int(global_status(access, ["rpl_semi_sync_master_clients"], **kwargs)
                  .get("rpl_semi_sync_master_clients"))


# --- GTID -------------------------------------------------------------------------------

_GTID_VARIABLES = ("gtid_current_pos", "gtid_binlog_pos", "gtid_binlog_state", "gtid_slave_pos",
                   "gtid_domain_id", "gtid_strict_mode")
_GTID_SELECT = "SELECT " + ", ".join(f"@@global.{v} AS {v}" for v in _GTID_VARIABLES)
_CURRENT_POS = "SELECT @@global.gtid_current_pos AS gtid_current_pos"


def _gtid_positions(row: dict) -> dict:
    return {"current_pos": row.get("gtid_current_pos") or "", "binlog_pos": row.get("gtid_binlog_pos") or "",
            "binlog_state": row.get("gtid_binlog_state") or "", "slave_pos": row.get("gtid_slave_pos") or "",
            "domain_id": as_int(row.get("gtid_domain_id")), "strict_mode": as_bool(row.get("gtid_strict_mode"))}


# operator: pkg/sql/sql.go GtidCurrentPos
# operator: pkg/sql/sql.go GtidBinlogPos
# operator: pkg/sql/sql.go GtidBinlogState
# operator: pkg/sql/sql.go GtidDomainId
# operator: pkg/sql/sql.go GtidStrictMode
def gtid_positions(access, **kwargs) -> dict:
    """The server's GTID positions and settings, in one call.

    Args:
        access (NodeAccess): The node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.

    Returns:
        ``current_pos``, ``binlog_pos``, ``binlog_state``, ``slave_pos``
        (text, empty where there is none), ``domain_id`` (int) and
        ``strict_mode`` (bool).
    """
    rows = query(access, _GTID_SELECT, **kwargs)
    return _gtid_positions(rows[0] if rows else {})


# operator: pkg/sql/sql.go SetGtidSlavePos
def set_gtid_slave_pos(access, gtid: str, **kwargs) -> None:
    """Sets where a replica starts (``gtid_slave_pos``); its replication must be stopped.

    Args:
        access (NodeAccess): The node.
        gtid (str): The position, one GTID per domain; not empty.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    gtid = _gtid(gtid, "`gtid`")
    if not gtid:
        raise DbaError("The replica position to set is empty; reset_gtid_slave_pos clears it.")
    execute(access, f"SET GLOBAL gtid_slave_pos = {literal(gtid)}", **kwargs)


# operator: pkg/sql/sql.go ResetGtidSlavePos
def reset_gtid_slave_pos(access, **kwargs) -> None:
    """Clears ``gtid_slave_pos``.

    Args:
        access (NodeAccess): The node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    execute(access, "SET GLOBAL gtid_slave_pos = ''", **kwargs)


# operator: pkg/sql/sql.go EnableGtidStrictMode
# operator: pkg/sql/sql.go DisableGtidStrictMode
def set_gtid_strict_mode(access, enabled: bool, **kwargs) -> None:
    """Turns ``gtid_strict_mode`` on or off.

    Args:
        access (NodeAccess): The node.
        enabled (bool): On or off.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    set_global(access, "gtid_strict_mode", bool(enabled), **kwargs)


# operator: pkg/sql/sql.go ResetMaster
def reset_master(access, **kwargs) -> None:
    """Deletes the binary logs and starts a new one (``RESET MASTER``). Only
    for a primary no replica reads from; the server refuses it otherwise
    (error 4243).

    Args:
        access (NodeAccess): The node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    execute(access, "RESET MASTER", **kwargs)


# operator: pkg/sql/sql.go ResetBinlogState
# operator: pkg/sql/sql.go SetBinlogState
def reset_binlog_state(access, binlog_state: str, **kwargs) -> None:
    """Resets the binary log and sets its GTID state, in one call: the state
    can only be set on an empty binary log (error 1956).

    Args:
        access (NodeAccess): The node.
        binlog_state (str): The new ``gtid_binlog_state``; not empty.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    binlog_state = _gtid(binlog_state, "`binlog_state`")
    if not binlog_state:
        raise DbaError("The binary log state to set is empty.")
    execute(access, ["RESET MASTER", f"SET GLOBAL gtid_binlog_state = {literal(binlog_state)}"], **kwargs)


# operator: pkg/sql/sql.go WaitForReplicaGtid
def wait_for_gtid(access, gtid: str, seconds: float, **kwargs) -> bool:
    """Waits until a replica has applied a position (``MASTER_GTID_WAIT``).

    Args:
        access (NodeAccess): The replica.
        gtid (str): The position.
        seconds (float): How long the server waits.
        **kwargs: ``client`` as for :func:`execute`; the call's timeout is
            ``seconds`` and a margin.

    Returns:
        True once reached, False where the server gave up waiting.
    """
    gtid = _gtid(gtid, "`gtid`")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds < float("inf"):
        raise DbaError("`seconds` is a positive number.")
    kwargs.setdefault("timeout", seconds + DEFAULT_TIMEOUT)
    rows = query(access, f"SELECT MASTER_GTID_WAIT({literal(gtid)}, {float(seconds)!r}) AS waited", **kwargs)
    waited = as_int(rows[0]["waited"]) if rows else None
    if waited == 0:
        return True
    if waited == -1:
        return False
    raise DbaError(f"MASTER_GTID_WAIT answered {waited!r} on `{access.node.get('name')}`.")


# --- Replication ------------------------------------------------------------------------

def _thread_running(value) -> Optional[bool]:
    # operator: pkg/sql/sql.go parseThreadRunning
    text = (value or "").strip().lower()
    if text == "connecting":
        return True
    if text == "preparing":
        return False
    return as_bool(text)


@dataclass(frozen=True)
class ReplicaStatus:
    """A replica connection's state (``SHOW REPLICA STATUS``).

    Args:
        connection (str): The connection's name; empty for the default one.
        io_state (str): ``Slave_IO_Running``: ``Yes``, ``No``,
            ``Connecting`` or ``Preparing``.
        sql_state (str): ``Slave_SQL_Running``: ``Yes`` or ``No``.
        io_running (bool): Whether the I/O thread runs (``Connecting``
            counts, as for the operator).
        sql_running (bool): Whether the SQL thread runs.
        last_io_errno (int): The I/O thread's last error, 0 for none.
        last_io_error (str): Its text.
        last_sql_errno (int): The SQL thread's last error, 0 for none.
        last_sql_error (str): Its text.
        seconds_behind (int): ``Seconds_Behind_Master``; None while a thread
            does not run - never take it for 0.
        master_host (str): The primary it replicates from.
        master_port (int): Its port.
        using_gtid (str): ``No``, ``Slave_Pos`` or ``Current_Pos``.
        gtid_io_pos (str): The position the I/O thread has read to.
        sql_running_state (str): What the SQL thread does.
        gtid_current_pos (str): The server's ``gtid_current_pos``, read in the same call.
        fields (dict): Every column as the server answered it.
    """

    connection: str
    io_state: Optional[str]
    sql_state: Optional[str]
    io_running: Optional[bool]
    sql_running: Optional[bool]
    last_io_errno: Optional[int]
    last_io_error: Optional[str]
    last_sql_errno: Optional[int]
    last_sql_error: Optional[str]
    seconds_behind: Optional[int]
    master_host: Optional[str]
    master_port: Optional[int]
    using_gtid: Optional[str]
    gtid_io_pos: Optional[str]
    sql_running_state: Optional[str]
    gtid_current_pos: Optional[str] = None
    fields: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def running(self) -> bool:
        """Whether both threads run (operator: ``IsReplicationRunning``)."""
        return bool(self.io_running and self.sql_running)


# The row mapping of the operator's ReplicaStatus, marked at replica_status.
def replica_status_of(row: dict, gtid_current_pos: Optional[str] = None) -> ReplicaStatus:
    """A :class:`ReplicaStatus` from one row of ``SHOW REPLICA STATUS`` or
    ``SHOW ALL REPLICAS STATUS``.

    Args:
        row (dict): The row.
        gtid_current_pos (str): The server's ``gtid_current_pos``, where read.
    """
    def text(*names):
        return next((row[n] for n in names if n in row), None)

    return ReplicaStatus(
        connection=text("Connection_name") or "",
        io_state=text("Slave_IO_Running", "Replica_IO_Running"),
        sql_state=text("Slave_SQL_Running", "Replica_SQL_Running"),
        io_running=_thread_running(text("Slave_IO_Running", "Replica_IO_Running")),
        sql_running=_thread_running(text("Slave_SQL_Running", "Replica_SQL_Running")),
        last_io_errno=as_int(text("Last_IO_Errno")),
        last_io_error=text("Last_IO_Error") or None,
        last_sql_errno=as_int(text("Last_SQL_Errno")),
        last_sql_error=text("Last_SQL_Error") or None,
        seconds_behind=as_int(text("Seconds_Behind_Master", "Seconds_Behind_Source")),
        master_host=text("Master_Host", "Source_Host") or None,
        master_port=as_int(text("Master_Port", "Source_Port")),
        using_gtid=text("Using_Gtid") or None,
        gtid_io_pos=text("Gtid_IO_Pos") or None,
        sql_running_state=text("Slave_SQL_Running_State", "Slave_SQL_State", "Replica_SQL_Running_State") or None,
        gtid_current_pos=gtid_current_pos or None,
        fields=dict(row))


# operator: pkg/sql/sql.go ReplicaStatus
# operator: pkg/sql/sql.go IsReplicationReplica
def replica_status(access, connection: str = "", **kwargs) -> Optional[ReplicaStatus]:
    """A replica connection's state, and the server's ``gtid_current_pos``, in one call.

    Args:
        access (NodeAccess): The node.
        connection (str): The connection; the default one without it.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.

    Returns:
        The :class:`ReplicaStatus`; None where the node replicates from no
        one (no rows). A named connection that does not exist raises
        :class:`SqlError` 1617.
    """
    sets = execute(access, [f"SHOW REPLICA{_connection(connection)} STATUS", _CURRENT_POS], **kwargs)
    row = sets[0].first() if sets else None
    return replica_status_of(row, _value(sets, 1, "gtid_current_pos")) if row else None


def all_replicas_status(access, **kwargs) -> list:
    """Every replica connection's state (``SHOW ALL REPLICAS STATUS``).

    Args:
        access (NodeAccess): The node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.

    Returns:
        A list of :class:`ReplicaStatus`, empty where there is no connection.
    """
    sets = execute(access, ["SHOW ALL REPLICAS STATUS", _CURRENT_POS], **kwargs)
    pos = _value(sets, 1, "gtid_current_pos")
    return [replica_status_of(row, pos) for row in (sets[0].rows if sets else [])]


# operator: pkg/sql/sql.go HasConnectedReplicas
def has_connected_replicas(access, **kwargs) -> bool:
    """Whether a replica reads this server's binary log (a ``Binlog Dump``
    thread in the process list).

    Args:
        access (NodeAccess): The node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    return any(row.get("Command") in ("Binlog Dump", "Binlog Dump GTID")
               for row in query(access, "SHOW PROCESSLIST", **kwargs))


_USE_GTID = ("current_pos", "slave_pos", "no")


# operator: pkg/sql/sql.go ChangeMaster
# operator: pkg/sql/sql.go buildChangeMasterQuery
def change_master_statement(host: str, user: str, password: str, *, port: int = 3306, connection: str = "",
                            use_gtid: str = "current_pos", retry_seconds: Optional[int] = None,
                            demote: bool = False, ssl: Optional[dict] = None) -> str:
    """The ``CHANGE MASTER`` statement of :func:`change_master`; it holds the password.

    Args:
        host (str): The primary's address.
        user (str): The replication account.
        password (str): Its password.
        port (int): The primary's port.
        connection (str): The replica connection; the default one without it.
        use_gtid (str): ``current_pos``, ``slave_pos`` or ``no``; ``demote``
            sets ``slave_pos``.
        retry_seconds (int): Seconds between connection attempts.
        demote (bool): Turn a former primary into a replica of the new one
            (``MASTER_DEMOTE_TO_SLAVE``): its own transactions count as applied.
        ssl (dict): ``cert``, ``key`` and ``ca`` paths on the node, to
            replicate over TLS checking the primary's certificate.
    """
    if not isinstance(host, str) or not host:
        raise DbaError("`host` must be provided.")
    if not isinstance(user, str) or not user or not isinstance(password, str) or not password:
        raise DbaError("The replication account's user and password must be provided.")
    if not is_int(port) or not 0 < port < 65536:
        raise DbaError(f"{port!r} is no port.")
    if use_gtid not in _USE_GTID:
        raise DbaError(f"`use_gtid` is one of {', '.join(_USE_GTID)}, not {use_gtid!r}.")
    options = []
    if ssl is not None:
        if not isinstance(ssl, dict) or not all(isinstance(ssl.get(k), str) and ssl[k] for k in ("cert", "key", "ca")):
            raise DbaError("`ssl` names the `cert`, `key` and `ca` paths on the node.")
        options += ["MASTER_SSL = 1", f"MASTER_SSL_CERT = {literal(ssl['cert'])}",
                    f"MASTER_SSL_KEY = {literal(ssl['key'])}", f"MASTER_SSL_CA = {literal(ssl['ca'])}",
                    "MASTER_SSL_VERIFY_SERVER_CERT = 1"]
    options += [f"MASTER_HOST = {literal(host)}", f"MASTER_PORT = {port}", f"MASTER_USER = {literal(user)}",
                f"MASTER_PASSWORD = {literal(password)}"]
    if retry_seconds is not None:
        if not is_int(retry_seconds) or retry_seconds < 1:
            raise DbaError("`retry_seconds` is a positive number.")
        options.append(f"MASTER_CONNECT_RETRY = {retry_seconds}")
    if demote:
        options += ["MASTER_USE_GTID = slave_pos", "MASTER_DEMOTE_TO_SLAVE = 1"]
    else:
        options.append(f"MASTER_USE_GTID = {use_gtid}")
    return f"CHANGE MASTER{_connection(connection)} TO " + ", ".join(options)


def change_master(access, host: str, user: str, password: str, *, port: int = 3306, connection: str = "",
                  use_gtid: str = "current_pos", retry_seconds: Optional[int] = None, demote: bool = False,
                  ssl: Optional[dict] = None, **kwargs) -> None:
    """Points a replica at a primary (``CHANGE MASTER TO``); its replication
    must be stopped. The password goes on stdin and is masked in errors.

    Args:
        access (NodeAccess): The replica.
        host (str): The primary's address.
        user (str): The replication account.
        password (str): Its password.
        port (int): The primary's port.
        connection (str): The replica connection; the default one without it.
        use_gtid (str): ``current_pos``, ``slave_pos`` or ``no``.
        retry_seconds (int): Seconds between connection attempts.
        demote (bool): Turn a former primary into a replica of the new one.
        ssl (dict): ``cert``, ``key`` and ``ca`` paths on the node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    statement = change_master_statement(host, user, password, port=port, connection=connection,
                                        use_gtid=use_gtid, retry_seconds=retry_seconds, demote=demote, ssl=ssl)
    execute(access, statement, secrets=[password], **kwargs)


# operator: pkg/sql/sql.go StartSlave
def start_replica(access, connection: str = "", **kwargs) -> None:
    """Starts a replica connection's threads.

    Args:
        access (NodeAccess): The replica.
        connection (str): The connection; the default one without it.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    execute(access, f"START REPLICA{_connection(connection)}", **kwargs)


# operator: pkg/sql/sql.go StopSlave
def stop_replica(access, connection: str = "", **kwargs) -> None:
    """Stops a replica connection's threads.

    Args:
        access (NodeAccess): The replica.
        connection (str): The connection; the default one without it.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    execute(access, f"STOP REPLICA{_connection(connection)}", **kwargs)


# operator: pkg/sql/sql.go StopAllSlaves
def stop_all_replicas(access, **kwargs) -> None:
    """Stops every replica connection.

    Args:
        access (NodeAccess): The replica.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    execute(access, "STOP ALL REPLICAS", **kwargs)


# operator: pkg/sql/sql.go ResetSlave
def reset_replica(access, connection: str = "", *, forget: bool = True, **kwargs) -> None:
    """Resets a replica connection, which must be stopped.

    Args:
        access (NodeAccess): The replica.
        connection (str): The connection; the default one without it.
        forget (bool): Also forget the primary and the connection (``ALL``).
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    execute(access, f"RESET REPLICA{_connection(connection)}{' ALL' if forget else ''}", **kwargs)


def binary_logs_complete(access, **kwargs) -> bool:
    """Whether the server's binary logs still hold every transaction since
    it was set up: the first one starts at an empty GTID position, so a
    replica set up from an empty server can replicate everything from it.

    Args:
        access (NodeAccess): The node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    logs = query(access, "SHOW BINARY LOGS", **kwargs)
    if not logs:
        return False
    first = logs[0].get("Log_name")
    rows = query(access, f"SELECT BINLOG_GTID_POS({literal(first)}, 4) AS position", **kwargs)
    return bool(rows) and rows[0].get("position") == ""


# --- Accounts ---------------------------------------------------------------------------

def native_password_hash(password: str) -> str:
    """The ``mysql_native_password`` hash of a password, as the server keeps it."""
    return "*" + hashlib.sha1(hashlib.sha1(password.encode("utf-8")).digest()).hexdigest().upper()


def account_has_password(access, user: str, host: str, password: str, **kwargs) -> bool:
    """Whether an account exists and logs in with this password - compared
    by its hash, so the password never reaches the node.

    Args:
        access (NodeAccess): The node.
        user (str): The user.
        host (str): Its host.
        password (str): The password.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    account(user, host)
    rows = query(access, "SELECT JSON_VALUE(Priv, '$.authentication_string') AS hash FROM mysql.global_priv "
                         f"WHERE User = {literal(user)} AND Host = {literal(host)}", **kwargs)
    return bool(rows) and rows[0].get("hash") == native_password_hash(password)


def account_requires_ssl(access, user: str, host: str, **kwargs) -> Optional[bool]:
    """Whether an account logs in only over TLS (``REQUIRE SSL`` or more);
    None where there is no such account.

    Args:
        access (NodeAccess): The node.
        user (str): The user.
        host (str): Its host.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    account(user, host)
    rows = query(access, "SELECT JSON_VALUE(Priv, '$.ssl_type') AS ssl_type FROM mysql.global_priv "
                         f"WHERE User = {literal(user)} AND Host = {literal(host)}", **kwargs)
    if not rows:
        return None
    return (rows[0].get("ssl_type") or "0") not in ("0", "")


#: What a replica's account needs on the primary.
REPLICATION_PRIVILEGES = ("REPLICATION SLAVE",)
#: What the ``mariabackup`` state transfer's account needs on the donor
#: (``mariadb-backup --backup --galera-info``).
SST_PRIVILEGES = ("RELOAD", "PROCESS", "LOCK TABLES", "BINLOG MONITOR")


def _authentication(password: Optional[str], unix_socket: bool) -> str:
    """The ``IDENTIFIED VIA`` clause. The node's bundled client has no
    ``ed25519``/``parsec``/``caching_sha2_password`` plugin (analysis 6.5), so
    a password account uses ``mysql_native_password``."""
    methods = []
    if unix_socket:
        methods.append("unix_socket")
    if password is not None:
        if not isinstance(password, str) or not password:
            raise DbaError("A password is a non-empty string.")
        methods.append(f"mysql_native_password USING PASSWORD({literal(password)})")
    return " IDENTIFIED VIA " + " OR ".join(methods) if methods else ""


def _max_connections(max_connections) -> str:
    if max_connections is None:
        return ""
    if not is_int(max_connections) or max_connections < 0:
        raise DbaError("`max_connections` is a whole number, 0 for no limit.")
    return f" WITH MAX_USER_CONNECTIONS {max_connections}"


# operator: pkg/sql/sql.go CreateUser
def create_user_statement(user: str, host: str = "%", *, password: Optional[str] = None,
                          unix_socket: bool = False, require_ssl: bool = False,
                          max_connections: Optional[int] = None) -> str:
    """``CREATE USER IF NOT EXISTS``; an account without a password or socket
    login is created locked, as the operator does.

    Args:
        user (str): The user.
        host (str): Where it may connect from.
        password (str): Its password (``mysql_native_password``).
        unix_socket (bool): The node's OS user of the same name may log in
            through the socket.
        require_ssl (bool): Only over TLS.
        max_connections (int): Its most connections at once; 0 for no limit.
    """
    statement = f"CREATE USER IF NOT EXISTS {account(user, host)}{_authentication(password, unix_socket)}"
    if require_ssl:
        statement += " REQUIRE SSL"
    statement += _max_connections(max_connections)
    if password is None and not unix_socket and not require_ssl:
        statement += " ACCOUNT LOCK PASSWORD EXPIRE"
    return statement


# operator: pkg/sql/sql.go AlterUser
def alter_user_statement(user: str, host: str = "%", *, password: Optional[str] = None,
                         unix_socket: bool = False, require_ssl: Optional[bool] = None,
                         max_connections: Optional[int] = None) -> str:
    """``ALTER USER`` with what is given; the arguments are those of
    :func:`create_user_statement`.

    Args:
        user (str): The user.
        host (str): Where it may connect from.
        password (str): Its password.
        unix_socket (bool): Socket login.
        require_ssl (bool): Only over TLS (``REQUIRE SSL``), or also without it
            (``REQUIRE NONE``); left as it is without a value.
        max_connections (int): Its most connections at once.
    """
    require = "" if require_ssl is None else " REQUIRE SSL" if require_ssl else " REQUIRE NONE"
    return (f"ALTER USER {account(user, host)}{_authentication(password, unix_socket)}"
            f"{require}{_max_connections(max_connections)}")


def _privileges(privileges) -> str:
    if isinstance(privileges, str):
        privileges = [privileges]
    privileges = [p.strip().upper() for p in privileges or () if isinstance(p, str)]
    if not privileges or not all(_PRIVILEGE.fullmatch(p) for p in privileges):
        raise DbaError("Privileges are names like `SELECT` or `REPLICATION SLAVE`.")
    return ", ".join(privileges)


# operator: pkg/sql/sql.go escapeWildcard
def _on(database: str, table: str) -> str:
    return ".".join("*" if name == "*" else identifier(name) for name in (database, table))


# operator: pkg/sql/sql.go Grant
def grant_statement(privileges, user: str, host: str = "%", *, database: str = "*", table: str = "*",
                    grant_option: bool = False) -> str:
    """``GRANT``.

    Args:
        privileges: A privilege or a list of them.
        user (str): The user.
        host (str): Its host.
        database (str): The database; ``*`` for all.
        table (str): The table; ``*`` for all.
        grant_option (bool): Also ``WITH GRANT OPTION``.
    """
    return (f"GRANT {_privileges(privileges)} ON {_on(database, table)} TO {account(user, host)}"
            f"{' WITH GRANT OPTION' if grant_option else ''}")


# operator: pkg/sql/sql.go UserExists
def user_exists(access, user: str, host: str = "%", **kwargs) -> bool:
    """Whether an account exists.

    Args:
        access (NodeAccess): The node.
        user (str): The user.
        host (str): Its host.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    account(user, host)
    rows = query(access, f"SELECT COUNT(*) AS n FROM mysql.global_priv WHERE User = {literal(user)} "
                         f"AND Host = {literal(host)}", **kwargs)
    return bool(rows and as_int(rows[0]["n"]))


def create_user(access, user: str, host: str = "%", *, password: Optional[str] = None, unix_socket: bool = False,
                require_ssl: bool = False, max_connections: Optional[int] = None, **kwargs) -> None:
    """Creates an account where there is none; see :func:`create_user_statement`.

    Args:
        access (NodeAccess): The node.
        user (str): The user.
        host (str): Its host.
        password (str): Its password; on stdin, masked in errors.
        unix_socket (bool): Socket login.
        require_ssl (bool): Only over TLS.
        max_connections (int): Its most connections at once.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    execute(access, create_user_statement(user, host, password=password, unix_socket=unix_socket,
                                          require_ssl=require_ssl, max_connections=max_connections),
            secrets=[password], **kwargs)


def alter_user(access, user: str, host: str = "%", *, password: Optional[str] = None, unix_socket: bool = False,
               require_ssl: Optional[bool] = None, max_connections: Optional[int] = None, **kwargs) -> None:
    """Changes an account; see :func:`alter_user_statement`.

    Args:
        access (NodeAccess): The node.
        user (str): The user.
        host (str): Its host.
        password (str): Its new password; on stdin, masked in errors.
        unix_socket (bool): Socket login.
        require_ssl (bool): Only over TLS, or also without; left as it is without a value.
        max_connections (int): Its most connections at once.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    execute(access, alter_user_statement(user, host, password=password, unix_socket=unix_socket,
                                         require_ssl=require_ssl, max_connections=max_connections),
            secrets=[password], **kwargs)


# operator: pkg/sql/sql.go DropUser
def drop_user(access, user: str, host: str = "%", **kwargs) -> None:
    """Drops an account where there is one.

    Args:
        access (NodeAccess): The node.
        user (str): The user.
        host (str): Its host.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    execute(access, f"DROP USER IF EXISTS {account(user, host)}", **kwargs)


def grant(access, privileges, user: str, host: str = "%", *, database: str = "*", table: str = "*",
          grant_option: bool = False, **kwargs) -> None:
    """Grants privileges; see :func:`grant_statement`.

    Args:
        access (NodeAccess): The node.
        privileges: A privilege or a list of them.
        user (str): The user.
        host (str): Its host.
        database (str): The database; ``*`` for all.
        table (str): The table; ``*`` for all.
        grant_option (bool): Also ``WITH GRANT OPTION``.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    execute(access, grant_statement(privileges, user, host, database=database, table=table,
                                    grant_option=grant_option), **kwargs)


# operator: pkg/sql/sql.go Revoke
# operator: pkg/sql/sql.go hasAllPrivileges
# operator: pkg/sql/error.go IgnoreNonExistingGrant
def revoke(access, privileges, user: str, host: str = "%", *, database: str = "*", table: str = "*",
           grant_option: bool = False, **kwargs) -> None:
    """Revokes privileges; a grant that is not there is no error.

    Args:
        access (NodeAccess): The node.
        privileges: A privilege or a list of them.
        user (str): The user.
        host (str): Its host.
        database (str): The database; ``*`` for all.
        table (str): The table; ``*`` for all.
        grant_option (bool): Also the grant option.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    names = _privileges(privileges)
    if grant_option and names in ("ALL", "ALL PRIVILEGES"):
        # MariaDB takes ALL PRIVILEGES with GRANT OPTION only in this form, without ON.
        statement = f"REVOKE ALL PRIVILEGES, GRANT OPTION FROM {account(user, host)}"
    else:
        statement = (f"REVOKE {names}{', GRANT OPTION' if grant_option else ''} ON {_on(database, table)} "
                     f"FROM {account(user, host)}")
    try:
        execute(access, statement, **kwargs)
    except SqlError as e:
        if e.code != ER_NONEXISTING_GRANT:
            raise


# operator: pkg/controller/replication/user_sql.go reconcileReplUserSql
def ensure_account(access, user: str, host: str, privileges, *, password: Optional[str] = None,
                   unix_socket: bool = False, require_ssl: bool = False, max_connections: Optional[int] = None,
                   **kwargs) -> None:
    """Creates or updates an account and grants it privileges, in one call:
    the account ends up with this authentication whether or not it existed.

    Args:
        access (NodeAccess): The node.
        user (str): The user.
        host (str): Its host.
        privileges: The global privileges it gets (on ``*.*``).
        password (str): Its password; on stdin, masked in errors.
        unix_socket (bool): Socket login.
        require_ssl (bool): Only over TLS.
        max_connections (int): How many connections it may have at a time.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    if password is None and not unix_socket:
        raise DbaError(f"The account `{user}` needs a password or a socket login.")
    options = {"password": password, "unix_socket": unix_socket, "require_ssl": require_ssl,
               "max_connections": max_connections}
    execute(access, [create_user_statement(user, host, **options), alter_user_statement(user, host, **options),
                     grant_statement(privileges, user, host)], secrets=[password], **kwargs)


def ensure_replication_account(access, user: str, host: str, password: str, *, require_ssl: bool = False,
                               **kwargs) -> None:
    """The account replicas log in to the primary with
    (:data:`REPLICATION_PRIVILEGES`); every member gets it, since any may
    become the primary.

    Args:
        access (NodeAccess): The node.
        user (str): The user.
        host (str): Where replicas connect from (the set's private network).
        password (str): Its password.
        require_ssl (bool): Only over TLS (contract 10.3, ``tls: required``).
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    ensure_account(access, user, host, REPLICATION_PRIVILEGES, password=password, require_ssl=require_ssl,
                   **kwargs)


def ensure_sst_account(access, user: str, *, password: Optional[str] = None, unix_socket: bool = False,
                       **kwargs) -> None:
    """The account the ``mariabackup`` state transfer reads the donor with
    (:data:`SST_PRIVILEGES`), local to the node.

    Args:
        access (NodeAccess): The node.
        user (str): The user, in ``wsrep_sst_auth``.
        password (str): Its password.
        unix_socket (bool): Socket login for the OS user the server runs as.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    ensure_account(access, user, "localhost", SST_PRIVILEGES, password=password, unix_socket=unix_socket,
                   **kwargs)


# operator: pkg/sql/sql.go ChangeWsrepSSTAuth
def set_wsrep_sst_auth(access, user: str, password: str = "", **kwargs) -> None:
    """Sets the state transfer's account (``wsrep_sst_auth``, ``user:password``).

    Args:
        access (NodeAccess): The node.
        user (str): The user.
        password (str): Its password; empty for a socket login.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    if not isinstance(user, str) or not user or ":" in user:
        raise DbaError("The state transfer's user is a name without `:`.")
    execute(access, f"SET GLOBAL wsrep_sst_auth = {literal(f'{user}:{password}')}", secrets=[password], **kwargs)


# --- Galera -----------------------------------------------------------------------------

@dataclass(frozen=True)
class WsrepStatus:
    """A Galera node's view of itself and its cluster.

    Args:
        on (bool): ``wsrep_on``: whether the server runs as a Galera node.
        cluster_status (str): ``wsrep_cluster_status``: ``Primary``,
            ``non-Primary`` or ``Disconnected``.
        local_state (str): ``wsrep_local_state_comment``: ``Synced``,
            ``Donor/Desynced``, ``Joining``, ``Joined``, ``Initialized``, ...
        ready (bool): ``wsrep_ready``: whether it accepts queries.
        connected (bool): ``wsrep_connected``.
        cluster_size (int): ``wsrep_cluster_size``.
        local_index (int): ``wsrep_local_index``, its place in the membership.
        cluster_state_uuid (str): The cluster's state.
        last_committed (int): ``wsrep_last_committed``, the node's position
            in that state.
        provider_version (str): The Galera library's version.
        membership (list): The rows of ``information_schema.WSREP_MEMBERSHIP``
            (``INDEX``, ``UUID``, ``NAME``, ``ADDRESS``); None without the
            ``wsrep_info`` plugin.
        info (dict): The row of ``information_schema.WSREP_STATUS``
            (``NODE_STATUS``, ``CLUSTER_STATUS``, ...); None without the plugin.
        variables (dict): Every ``wsrep%`` status variable as answered.
    """

    on: Optional[bool]
    cluster_status: Optional[str]
    local_state: Optional[str]
    ready: Optional[bool]
    connected: Optional[bool]
    cluster_size: Optional[int]
    local_index: Optional[int]
    cluster_state_uuid: Optional[str]
    last_committed: Optional[int]
    provider_version: Optional[str]
    membership: Optional[list] = None
    info: Optional[dict] = None
    variables: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def view(self) -> Optional[str]:
        """The member's view in the contract's words: ``primary``,
        ``non_primary`` or ``disconnected``; None where not known."""
        return _VIEWS.get((self.cluster_status or "").lower())

    @property
    def synced(self) -> bool:
        """Whether the member is synced in the primary component."""
        return self.view == "primary" and (self.local_state or "").lower() == "synced"

    @property
    def position(self) -> Optional[str]:
        """``<cluster state uuid>:<last committed>``, as status shows it."""
        if not self.cluster_state_uuid or self.last_committed is None or self.last_committed < 0:
            return None
        return f"{self.cluster_state_uuid}:{self.last_committed}"


_VIEWS = {"primary": "primary", "non-primary": "non_primary", "disconnected": "disconnected"}
_WSREP_INFO = ["SELECT * FROM information_schema.WSREP_MEMBERSHIP ORDER BY `INDEX`",
               "SELECT * FROM information_schema.WSREP_STATUS"]
# What wsrep_status reads; the wsrep_info plugin's tables come last, so a call without the
# plugin still has the rest.
_WSREP = ["SHOW GLOBAL STATUS LIKE 'wsrep%'", "SELECT @@global.wsrep_on AS wsrep_on"] + _WSREP_INFO


def wsrep_status_of(variables: dict, wsrep_on=None, membership=None, info=None) -> WsrepStatus:
    """A :class:`WsrepStatus` from what was read.

    Args:
        variables (dict): The ``wsrep%`` status variables, lower-case names.
        wsrep_on: The ``wsrep_on`` system variable's value, where read.
        membership (list): The ``WSREP_MEMBERSHIP`` rows, where read.
        info (dict): The ``WSREP_STATUS`` row, where read.
    """
    def value(name):
        return variables.get(name) or None

    on = as_bool(wsrep_on) if wsrep_on is not None else as_bool(value("wsrep_on"))
    return WsrepStatus(on=on, cluster_status=value("wsrep_cluster_status"),
                       local_state=value("wsrep_local_state_comment"), ready=as_bool(value("wsrep_ready")),
                       connected=as_bool(value("wsrep_connected")), cluster_size=as_int(value("wsrep_cluster_size")),
                       local_index=as_int(value("wsrep_local_index")),
                       cluster_state_uuid=value("wsrep_cluster_state_uuid"),
                       last_committed=as_int(value("wsrep_last_committed")),
                       provider_version=value("wsrep_provider_version"), membership=membership, info=info,
                       variables=dict(variables))


# operator: pkg/sql/sql.go GaleraClusterSize
# operator: pkg/sql/sql.go GaleraClusterStatus
# operator: pkg/sql/sql.go GaleraLocalState
def wsrep_status(access, *, info: bool = True, **kwargs) -> WsrepStatus:
    """A Galera node's state, with ``wsrep_info``'s tables where the plugin
    is loaded, in one call.

    Args:
        access (NodeAccess): The node.
        info (bool): Also read ``WSREP_MEMBERSHIP`` and ``WSREP_STATUS``.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    return _wsrep_of(_execute_wsrep(access, _WSREP if info else _WSREP[:-len(_WSREP_INFO)], **kwargs))


# It takes two locks, each waited for this long at most: together less than DEFAULT_TIMEOUT.
STOP_WRITES_SECONDS = 20


def stop_writes(access, **kwargs) -> WsrepStatus:
    """Turns ``read_only`` on at a Galera node, which waits for the commits
    under way, and answers its state right after: its position is then the
    last it committed for a client. One call, since no member takes writes
    until another is given them. The server itself gives up the wait after
    :data:`STOP_WRITES_SECONDS`: one that went on after the call timed out
    would turn ``read_only`` on later, unseen.

    Args:
        access (NodeAccess): The node.
        **kwargs: ``client``, ``timeout`` as for :func:`execute`.
    """
    return _wsrep_of(execute(access, [f"SET SESSION lock_wait_timeout = {STOP_WRITES_SECONDS}",
                                      f"SET GLOBAL read_only = {_onoff(True)}", *_WSREP[:-len(_WSREP_INFO)]],
                             **kwargs))


def _execute_wsrep(access, statements: list, **kwargs) -> list:
    """:func:`execute` for statements ending in :data:`_WSREP`: without the
    ``wsrep_info`` plugin (error 1109) the call keeps what was read before
    its tables."""
    try:
        return execute(access, statements, **kwargs)
    except SqlError as e:
        read = len(statements) - len(_WSREP_INFO)
        if not (statements[-len(_WSREP_INFO):] == _WSREP_INFO and e.code == ER_UNKNOWN_TABLE
                and len(e.result_sets) >= read):
            raise
        return e.result_sets


def _wsrep_of(sets: list) -> WsrepStatus:
    """The :class:`WsrepStatus` of the result sets of :data:`_WSREP`."""
    return wsrep_status_of(_by_name(sets[0].rows) if sets else {}, _value(sets, 1, "wsrep_on"),
                           sets[2].rows if len(sets) > 2 else None, sets[3].first() if len(sets) > 3 else None)


# --- Status readers (contract 6.1) ------------------------------------------------------

# Member states of contract 6.1.
ONLINE, JOINING, DONOR, ERROR, OFFLINE, UNREACHABLE, UNKNOWN = (
    "online", "joining", "donor", "error", "offline", "unreachable", "unknown")
WRITER, READER, ARBITER = "writer", "reader", "arbiter"
#: A replica this far behind its primary is catching up (``joining``), not ``online``.
CATCHING_UP_SECONDS = 60

_VERSION = re.compile(r"(\d+\.\d+\.\d+)")


@dataclass(frozen=True)
class MemberReading:
    """What one database member answered, and its status entry.

    Args:
        member (dict): The member entry of contract 6.1 (``id``, ``node``,
            ``role``, ``state``, ``detail``, ``position``, ``view``).
        version (str): The server's version, ``major.minor.patch``.
        read_only (bool): Its ``read_only``.
        gtid (dict): Its GTID positions, as :func:`gtid_positions`.
        replica (ReplicaStatus): Its default replica connection (async).
        wsrep (WsrepStatus): Its Galera state (Galera).
        error (Exception): Why it could not be read.
    """

    member: dict
    version: Optional[str] = None
    read_only: Optional[bool] = None
    gtid: Optional[dict] = None
    replica: Optional[ReplicaStatus] = None
    wsrep: Optional[WsrepStatus] = None
    error: Optional[Exception] = None


def _entry(node: str, component: str, role: str, state: str, detail=None, position=None, view=None) -> dict:
    return {"id": f"{node}/{component}", "node": node, "role": role, "state": state, "detail": detail,
            "position": position, "view": view}


def async_member(node: str, *, read_only: Optional[bool], replica: Optional[ReplicaStatus],
                 gtid_current_pos: Optional[str] = None, component: str = cat.MARIADB) -> dict:
    """An async set's member entry from what its server answered.

    The writer is the member with ``read_only`` off (analysis 4.3) and is
    ``online`` while it answers. A reader is ``online`` while both
    replication threads run and it is less than :data:`CATCHING_UP_SECONDS`
    behind; ``joining`` while it connects or catches up; ``error`` where a
    thread stopped, with the error as ``detail``, or where it replicates from
    no one.

    Args:
        node (str): The node's name.
        read_only (bool): Its ``read_only``.
        replica (ReplicaStatus): Its replica connection; None for none.
        gtid_current_pos (str): Its position.
        component (str): The component the member is.
    """
    position = gtid_current_pos or (replica.gtid_current_pos if replica else None) or None
    if read_only is False:
        return _entry(node, component, WRITER, ONLINE, position=position)
    if replica is None:
        return _entry(node, component, READER, ERROR, "It replicates from no primary.", position)
    errors = [e for e in (replica.last_io_error, replica.last_sql_error) if e]
    io = (replica.io_state or "").lower()
    if replica.sql_running is False or io in ("no", ""):
        detail = errors[-1] if errors else "Replication is stopped."
        return _entry(node, component, READER, ERROR, detail, position)
    if io == "connecting":
        if replica.last_io_errno:
            return _entry(node, component, READER, ERROR, replica.last_io_error, position)
        return _entry(node, component, READER, JOINING, "Connecting to the primary.", position)
    if io == "preparing":
        return _entry(node, component, READER, JOINING, "Preparing to replicate.", position)
    if replica.seconds_behind is not None and replica.seconds_behind >= CATCHING_UP_SECONDS:
        return _entry(node, component, READER, JOINING, f"{replica.seconds_behind} seconds behind the primary.",
                      position)
    return _entry(node, component, READER, ONLINE, None, position)


def galera_member(node: str, wsrep: WsrepStatus, *, read_only: Optional[bool],
                  component: str = cat.MARIADB) -> dict:
    """A Galera set's member entry from its node's view.

    ``view`` is what the node reports about its cluster. In the primary
    component it is ``online`` when synced, ``donor`` while it gives a state
    transfer and ``joining`` while it receives one; outside it, or with
    Galera off, ``error`` (it left the cluster). The writer is the member
    with ``read_only`` off (analysis 4.3); the engine keeps one.

    Args:
        node (str): The node's name.
        wsrep (WsrepStatus): Its state.
        read_only (bool): Its ``read_only``.
        component (str): The component the member is.
    """
    role = WRITER if read_only is False else READER
    view = wsrep.view
    local = (wsrep.local_state or "").lower()
    if wsrep.on is False:
        return _entry(node, component, role, ERROR, "Galera is off on the server.", None, "disconnected")
    if view != "primary":
        detail = f"Outside the primary component ({wsrep.cluster_status or 'no view'}, {wsrep.local_state or '?'})."
        return _entry(node, component, role, ERROR, detail, wsrep.position, view)
    if local == "synced":
        state = ONLINE
    elif local.startswith("donor") or local == "desynced":
        state = DONOR
    elif local.startswith("join"):
        state = JOINING
    else:
        state = ERROR
    return _entry(node, component, role, state, wsrep.local_state, wsrep.position, view)


def failed_member(node: str, failure: Exception, *, component: str = cat.MARIADB) -> dict:
    """The member entry of a node that could not be read: ``unreachable``
    where the node does not answer, ``offline`` where it does and its server
    does not, ``unknown`` otherwise.

    Args:
        node (str): The node's name.
        failure (Exception): What reading it raised.
        component (str): The component the member is.
    """
    if isinstance(failure, NodeUnreachable):
        return _entry(node, component, READER, UNREACHABLE, None)
    if isinstance(failure, SqlError) and failure.server_down:
        return _entry(node, component, READER, OFFLINE, "The server does not answer.")
    if isinstance(failure, NodeTimeout):
        return _entry(node, component, READER, UNKNOWN, "The node did not answer in time.")
    return _entry(node, component, READER, UNKNOWN, str(failure))


def stopped_member(node: str, state: str, *, component: str = cat.MARIADB) -> MemberReading:
    """The reading of a member whose server's service does not run - a
    component state of contract 6.1 other than ``running`` - read without
    asking the server: ``offline``, or ``unknown`` where its state is.

    Args:
        node (str): The node's name.
        state (str): The component's state.
        component (str): The component the member is.
    """
    if state == "unknown":
        return MemberReading(_entry(node, component, READER, UNKNOWN, "Its server's state could not be read."))
    detail = "Its server is not set up." if state == "missing" else f"Its server is {state}."
    return MemberReading(_entry(node, component, READER, OFFLINE, detail))


_MEMBER_SELECT = "SELECT @@global.version AS version, @@global.read_only AS read_only"


def read_member(access, kind: str, *, component: str = cat.MARIADB, client: Client = LOCAL,
                timeout: Optional[float] = None) -> MemberReading:
    """Reads a database member in one call and maps it to its status entry;
    never raises for a node or server that does not answer.

    Args:
        access (NodeAccess): The member's node.
        kind (str): The set's kind, ``async`` or ``galera``.
        component (str): The component the member is.
        client (Client): How the client is run.
        timeout (float): Seconds.
    """
    node = access.node.get("name")
    galera = kind == cat.KIND_GALERA
    statements = [_MEMBER_SELECT, _GTID_SELECT] + (_WSREP if galera else ["SHOW REPLICA STATUS"])
    try:
        sets = _execute_wsrep(access, statements, client=client, timeout=timeout)
    except DbaError as e:  # also NodeUnreachable, NodeTimeout and SqlError
        return MemberReading(failed_member(node, e, component=component), error=e)
    first = sets[0].first() or {}
    found = _VERSION.search(first.get("version") or "")
    read_only = as_bool(first.get("read_only"))
    gtid = _gtid_positions(sets[1].first() or {}) if len(sets) > 1 else None
    version = found.group(1) if found else None
    current = gtid["current_pos"] if gtid else None
    if galera:
        wsrep = _wsrep_of(sets[2:])
        return MemberReading(galera_member(node, wsrep, read_only=read_only, component=component), version,
                             read_only, gtid, wsrep=wsrep)
    row = sets[2].first() if len(sets) > 2 else None
    replica = replica_status_of(row, current) if row else None
    return MemberReading(async_member(node, read_only=read_only, replica=replica, gtid_current_pos=current,
                                      component=component), version, read_only, gtid, replica)


def arbiter_members(readings: list, arbiters: dict) -> list:
    """The member entries of a Galera set's arbiters (``garbd``), from the
    database members' views: an arbiter is ``online`` in the view of the
    first member in the primary component that lists it by name (the
    engine sets ``wsrep_node_name`` to the node's name), and ``unknown``
    where no member in the primary component could be read.

    Args:
        readings (list): The database members' :class:`MemberReading`.
        arbiters (dict): Each arbiter's node name to its component id
            (``<node>/garbd``).
    """
    primary = [r.wsrep for r in readings if r.wsrep and r.wsrep.view == "primary" and r.wsrep.membership is not None]
    entries = []
    for node, member_id in sorted(arbiters.items()):
        component = member_id.split("/", 1)[1] if "/" in member_id else cat.GARBD
        if not primary:
            entries.append(_entry(node, component, ARBITER, UNKNOWN, "No member in the primary component was read."))
        elif any(row.get("NAME") == node for row in primary[0].membership):
            entries.append(_entry(node, component, ARBITER, ONLINE, None, None, "primary"))
        else:
            entries.append(_entry(node, component, ARBITER, UNREACHABLE,
                                  "Not in the primary component's membership."))
    return entries


def set_reading(readings: list, *, arbiters: Optional[list] = None,
                failover_candidates: Optional[int] = None) -> dict:
    """A set's entry in :func:`~dba_plugin.dba_core.lib.topology.status.build`'s
    ``readings["sets"]``.

    Args:
        readings (list): The database members' :class:`MemberReading`.
        arbiters (list): The arbiters' member entries (:func:`arbiter_members`).
        failover_candidates (int): For an async set, how many replicas pass
            the failover candidate check (``cluster.async_failover``); None
            where it was not made.

    Returns:
        ``{"version", "members", "failover_candidates"}``; ``version`` is the
        lowest any member runs, None where none was read.
    """
    versions = [r.version for r in readings if r.version]
    return {"version": min(versions, key=lambda v: tuple(map(int, v.split(".")))) if versions else None,
            "members": [r.member for r in readings] + list(arbiters or []),
            "failover_candidates": failover_candidates}
