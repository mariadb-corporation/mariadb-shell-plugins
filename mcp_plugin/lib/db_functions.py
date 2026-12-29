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

"""MCP tools for working with database connections.

These tools expose the MariaDB Shell connection facilities over MCP:
listing the configured connections, opening a connection, listing the schemas
available on it and the objects within a schema, describing a single object,
running SQL statements on it and closing it again.

Only the connections configured via ``mcp.setup`` can be opened. Their URIs are
listed from, and their passwords read back from, the shell secret store (see
:mod:`mcp_plugin.lib.config`). The URI ``db.connect`` is called with is resolved
to the spelling it is configured under, so a client is not held to the exact one
- it only has to name the same connection (see
:func:`mcp_plugin.lib.config.normalize_connection_uri`), which among other
things means a URI with no scheme names the ``mariadb://`` one.

Open sessions are cached in-process, keyed by a UUID that ``db.connect``
returns. That UUID identifies the connection for the ``db.execute_sql`` and
``db.close`` tools. Connections are opened with ``shell.open_session`` so they
are independent of the shell's global session.

When the server is served over HTTP it is reachable by more than one client and
outlives the client that opened a connection, which is what the safeguards below
are there for. Over stdio the server talks to a single client, its own parent
process, for its entire lifetime, so the first two have little to do there - but
the third holds in both, and says so:

* A connection is bound to the client that opened it - both its peer address
  and its MCP session id (see
  :class:`mcp_plugin.lib.general.ClientIdentity`). Any other client is answered
  as if the connection did not exist, so a connection cannot be taken over by
  guessing its UUID. The session id is the part that carries the weight: it is
  a server-generated secret, whereas an address is shared by every client
  behind one NAT or reverse proxy and by every process on the machine on the
  default loopback bind. The check is a plain comparison of the two identities,
  not something switched on by the transport: over stdio a request has neither
  part, so the one client always matches itself, while over HTTP
  ``db.connect`` refuses to open a connection it cannot fully identify the
  client of.

  Note that this is not authentication: it binds a connection to whoever opened
  it, but any client that can reach the port can open one of its own on the
  stored credentials. See the README.
* A connection that has been unused for
  :data:`mcp_plugin.lib.general.SESSION_IDLE_TIMEOUT` seconds has its session
  closed by a background reaper, releasing the server-side connection. The
  connection itself stays valid: the next tool call that uses it transparently
  opens a new session, whereas ``db.close`` just drops it without reopening
  anything. As the session is a new one, anything that only lived in the old
  session - temporary tables, session variables, the current schema, an open
  transaction - is gone. The call that opens it says so: its result carries
  ``session_restarted: true``, because a client cannot otherwise tell, and the
  case that matters is silent - a ``COMMIT`` arriving on a session that never saw
  the ``START TRANSACTION`` succeeds and commits nothing at all.
* A connection stops existing altogether once it is
  :data:`mcp_plugin.lib.general.CONNECTION_MAX_LIFETIME` seconds old, however
  much it has been used in between. Recycling the session alone would leave the
  UUID valid for as long as the server runs: worth guessing indefinitely, and
  worth using indefinitely even after the connection it was opened on had been
  taken away. This one is applied when a connection is used, so it holds over
  stdio too, and by the reaper, so it also reaches the connections nobody comes
  back to. Both an expired connection and one that never existed are reported
  the same way, and the client's move is the same in either case: call
  ``db.connect`` again.

* There are only so many connections to be had:
  :data:`mcp_plugin.lib.general.MAX_CONNECTIONS_PER_CLIENT` for one client and
  :data:`mcp_plugin.lib.general.MAX_CONNECTIONS_TOTAL` altogether. Opening one
  costs a client one tool call and the server a database session, so without a
  limit a loop of ``db.connect`` calls would take the server's connections and
  this process's memory with it. Room is claimed before the session is opened,
  and under the lock that counts it, so a refused call costs the database
  nothing and a burst of concurrent calls cannot collectively overshoot.

A session can also die without anybody closing it: the server is restarted, the
connection is KILLed, or something between the two has an idle timeout shorter
than ours. The shell cannot tell - its ``is_open()`` reports whether a connection
handle exists on this side, which stays true for a connection the server has long
since dropped - so the failure has to be recognized from the error a statement
raises (see :data:`_CONNECTION_LOST_ERRORS`). The session is then discarded and
the next call opens a new one, which is what keeps a connection from failing every
call until it is closed.

Closing a connection - with ``db.close`` or by its expiring - is final, and that
takes a flag rather than a lock. A tool call resolves its connection out of the
cache and only then locks it, so a close can run entirely in between; without the
flag the call would find no session, open a fresh one on a record that is no
longer in the cache, and leave a server-side connection nothing can ever close
again. Tool calls do run concurrently: the SDK runs the sync db tools in worker
threads, and ``msm.deploy_schema`` awaits before working with its session.

In multi-tenant mode every request is made by an authenticated user (see
:mod:`mcp_plugin.lib.tenants`), and the user is part of what a connection is
bound to. A user lists and opens only their own connections - the ones kept in
their secret group - so a connection URI one user has configured names nothing
for another, and a connection one user opened is reported as not existing to
everyone else, on any address and any MCP session. A user also has a limit of
their own, :data:`mcp_plugin.lib.general.MAX_CONNECTIONS_PER_USER`, since they
can open as many MCP sessions as they like. A user who is removed or disabled
loses their open connections as soon as the server notices (see
:class:`mcp_plugin.lib.auth.UserDirectory`).

Removing a connection with ``mcp.setup``, or deleting the sandbox that
registered one with sandbox.run_action's ``delete``, therefore does revoke it: the URI is
checked again every time a session is opened - a first open and a reopen alike -
and no connection outlives its maximum lifetime.

What these safeguards do is written to stderr as it happens (see
:func:`mcp_plugin.lib.general.log_event`): a connection opened and the client it
was bound to, a use refused, a session closed for being idle, a connection
dropped, and any failure while closing one or during a reaper pass. The refusals
are the reason this
exists rather than being left to whoever reads the tool errors: a client using
somebody else's connection is answered as if that connection did not exist, so
the log is the only place the attempt can be seen at all.
"""

# cSpell:ignore mysqlsh MariaDB mcpserver uuid SCHEMATA datatype
# cSpell:ignore ISNULL IFNULL ARRAYAGG utf8mb3 kcu ORDINAL DTD

import asyncio
import bisect
import datetime
import os
import re
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from typing import Literal, NamedTuple, Optional, Union

import mysqlsh

from mcp_plugin.lib import config, general
from mcp_plugin.lib.tool_registrar import tool_error, tool_registrar

# Maps a connection UUID to its _Connection.
_sessions = {}

# Guards the _sessions dict itself; each connection has a lock of its own.
_sessions_lock = threading.Lock()

# How often the reaper looks for connections to drop or sessions to close.
_REAP_INTERVAL = 30

# The thread dropping expired connections and closing idle sessions. It belongs
# to the server: lib/server.start() starts it before serving over HTTP and stops
# it when serving ends. _reaper_lock guards the handle - deliberately not the
# cache lock, which the thread itself needs - and _reaper_stop is how it is asked
# to finish without waiting out the interval it is in.
_reaper = None
_reaper_lock = threading.Lock()
_reaper_stop = threading.Event()

# The client-side error codes that mean the connection to the server is gone
# rather than that a statement was wrong: CR_SERVER_GONE_ERROR,
# CR_SERVER_LOST and CR_SERVER_LOST_EXTENDED. A session that reports one of
# these is finished - nothing else can be run on it - so it is thrown away and
# the next call opens a new one (see use_session).
#
# Deliberately a short list of exactly the codes that mean this, not "any client
# error": throwing a working session away costs a reconnect, and a lost
# connection that first surfaces under some other code is caught on the next
# call anyway, which always reports CR_SERVER_GONE_ERROR.
_CONNECTION_LOST_ERRORS = (2006, 2013, 2055)

# Lists the schemas of a server, classified into system and user schemas. A
# server can hold several MRS metadata schemas: mariadb_rest_service with a
# prefix and a postfix (acme_mariadb_rest_service_eu). A schema is one when the
# shell would take it as one (its schema_name_parts() and the msm view): the
# name holds mariadb_rest_service once, the prefix starts with a letter or _,
# the postfix with _, both of letters, digits and _, and the schema holds MSM's
# msm_schema_version view. A user schema whose name merely contains the text
# stays a user schema.
_LIST_SCHEMAS_SQL = """
    SELECT s.SCHEMA_NAME as schema_name,
        CASE
            WHEN s.SCHEMA_NAME = 'mysql'
                OR (s.SCHEMA_NAME REGEXP
                        '(?-i)^([A-Za-z_][A-Za-z0-9_]*)?mariadb_rest_service(_[A-Za-z0-9_]*)?$'
                    AND s.SCHEMA_NAME NOT LIKE
                        '%mariadb\\_rest\\_service%mariadb\\_rest\\_service%'
                    AND EXISTS (SELECT 1 FROM INFORMATION_SCHEMA.VIEWS v
                        WHERE v.TABLE_SCHEMA = s.SCHEMA_NAME
                            AND v.TABLE_NAME = 'msm_schema_version'))
                THEN 'System Schema'
            WHEN s.SCHEMA_NAME = 'information_schema' THEN 'System Information Schema'
            ELSE 'User Schema'
        END AS schema_type,
        s.SCHEMA_COMMENT as schema_comment
    FROM INFORMATION_SCHEMA.SCHEMATA s
    ORDER BY schema_type, schema_name, CAST(schema_name AS BINARY)
"""
# Its ORDER BY columns, the name last: a page sorts by them again
# (_paged_listing). Every listing breaks a tie by the name's bytes, as names
# that differ only in case compare equal in the column's collation.
_LIST_SCHEMAS_SORT = ("schema_type", "schema_name")

# Lists the objects of a schema. Each object type is read from one
# INFORMATION_SCHEMA table, its _ObjectSource; types sharing a table (tables,
# views and sequences, functions and procedures) are told apart by a kind
# column and read together, so a listing reads each table once. A source
# holds the table, its name column, the column it is looked up by schema
# with, its kind column and its comment column (None where it has none).
#
# Every schema column is one the server can look the schema up by, so a
# listing reads that schema alone, never every schema of the server: the
# TRIGGERS table is looked up by EVENT_OBJECT_SCHEMA (the schema of the
# trigger's table, which is always the trigger's own), as TRIGGER_SCHEMA makes
# the server read the triggers of every table of every schema. Sequences are
# listed from INFORMATION_SCHEMA.TABLES, not SEQUENCES: that table opens every
# table of the schema to find its sequences, and servers before MariaDB 11.5
# do not have it, which would fail the whole listing. Their data types are
# looked up by name afterwards (_SEQUENCE_TYPES_SQL).
class _ObjectSource(NamedTuple):
    table: str
    name: str
    schema: str
    kind: Optional[str] = None
    comment: Optional[str] = None


_TABLES_SOURCE = _ObjectSource(
    "INFORMATION_SCHEMA.TABLES", "TABLE_NAME", "TABLE_SCHEMA", "TABLE_TYPE", comment="TABLE_COMMENT"
)
_ROUTINES_SOURCE = _ObjectSource(
    "INFORMATION_SCHEMA.ROUTINES", "ROUTINE_NAME", "ROUTINE_SCHEMA", "ROUTINE_TYPE"
)

# The object types, in the order a listing of several reads them: each with
# its source and, for a source holding several types, its kind column's
# values. Sequences and views have their own TABLE_TYPE, so they do not show
# up as tables; system-versioned tables are typed SYSTEM VERSIONED rather
# than BASE TABLE. _TABLE_TYPES lists the TABLE_TYPEs of a table.
_TABLE_KINDS = ("BASE TABLE", "SYSTEM VERSIONED")
_TABLE_TYPES = ", ".join(f"'{kind}'" for kind in _TABLE_KINDS)
_OBJECT_TYPES = {
    "table": (_TABLES_SOURCE, _TABLE_KINDS),
    "view": (_TABLES_SOURCE, ("VIEW",)),
    "function": (_ROUTINES_SOURCE, ("FUNCTION",)),
    "procedure": (_ROUTINES_SOURCE, ("PROCEDURE",)),
    "sequence": (_TABLES_SOURCE, ("SEQUENCE",)),
    "trigger": (_ObjectSource("INFORMATION_SCHEMA.TRIGGERS", "TRIGGER_NAME", "EVENT_OBJECT_SCHEMA"), ()),
    "event": (_ObjectSource("INFORMATION_SCHEMA.EVENTS", "EVENT_NAME", "EVENT_SCHEMA"), ()),
}


def _list_objects_sql(object_types: list, schema_name: str) -> tuple[str, list]:
    """The listing of one or more object types of a schema, in one query: a
    UNION ALL with one SELECT per source, each row with its name, type and
    comment (NULL where the source has none), sorted by name, then type.

    Returns:
        The query and its parameters.
    """
    sources = {}
    for object_type in object_types:
        source, kinds = _OBJECT_TYPES[object_type]
        sources.setdefault(source, {})[object_type] = kinds

    branches, params = [], []
    for source, types in sources.items():
        conditions = [f"{source.schema} = ?"]
        params.append(schema_name)
        if source.kind:
            kinds = [_sql_string(kind) for kinds in types.values() for kind in kinds]
            conditions.append(f"{source.kind} IN ({', '.join(kinds)})")

        if len(types) == 1:
            type_column = _sql_string(next(iter(types)))
        else:
            cases = " ".join(
                f"WHEN {_sql_string(kind)} THEN {_sql_string(object_type)}"
                for object_type, kinds in types.items()
                for kind in kinds
            )
            type_column = f"CASE {source.kind} {cases} END"
        branches.append(
            f"SELECT {source.name} AS name, {type_column} AS type, "
            f"{source.comment or 'NULL'} AS comment "
            f"FROM {source.table} WHERE {' AND '.join(conditions)}"
        )
    return " UNION ALL ".join(branches) + " ORDER BY name, CAST(name AS BINARY), type", params


def _sql_string(text: str) -> str:
    """A constant of the object sources as a SQL string literal (they hold
    no quotes)."""
    return f"'{text}'"


# The ORDER BY of every _list_objects_sql query, for its pages: what breaks a
# tie of two names with the same bytes is the type, as a function and a
# procedure, or a table and a trigger, may share a name, never two objects of
# one type.
_LIST_OBJECTS_SORT = ("name",)
_LIST_OBJECTS_TIE_BREAK = ("type",)

# The types whose listed objects carry their comment.
_COMMENTED_TYPES = ("table", "view")

# The value data types of a schema's sequences, looked up by name: the server
# then opens just those sequences. Takes the schema, then {names} placeholders
# for the names. INFORMATION_SCHEMA.SEQUENCES came with MariaDB 11.5; before,
# the query fails with _ER_UNKNOWN_TABLE and sequences have no data type.
_SEQUENCE_TYPES_SQL = """
    SELECT SEQUENCE_NAME AS name, DATA_TYPE AS datatype
    FROM INFORMATION_SCHEMA.SEQUENCES
    WHERE SEQUENCE_SCHEMA = ? AND SEQUENCE_NAME IN ({names})
"""
_ER_UNKNOWN_TABLE = 1109

# The most names db.list_objects takes in object_names.
_LIST_OBJECTS_NAMES_MAX = 1000

# Looks a single object up by schema and name, one query per object type. Takes
# the schema and object name as its two ? parameters and yields the object's
# comment, so it doubles as the existence check for db.get_object_details. Only
# triggers have no comment of their own in the INFORMATION_SCHEMA.
_OBJECT_BASIC_SQL = {
    "table": f"""
        SELECT TABLE_COMMENT as comment
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?
            AND TABLE_TYPE IN ({_TABLE_TYPES})
    """,
    "view": """
        SELECT TABLE_COMMENT as comment
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? AND TABLE_TYPE = 'VIEW'
    """,
    "function": """
        SELECT ROUTINE_COMMENT as comment
        FROM INFORMATION_SCHEMA.ROUTINES
        WHERE ROUTINE_SCHEMA = ? AND ROUTINE_NAME = ?
            AND ROUTINE_TYPE = 'FUNCTION'
    """,
    "procedure": """
        SELECT ROUTINE_COMMENT as comment
        FROM INFORMATION_SCHEMA.ROUTINES
        WHERE ROUTINE_SCHEMA = ? AND ROUTINE_NAME = ?
            AND ROUTINE_TYPE = 'PROCEDURE'
    """,
    "sequence": """
        SELECT TABLE_COMMENT as comment
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? AND TABLE_TYPE = 'SEQUENCE'
    """,
    "trigger": """
        SELECT NULL as comment
        FROM INFORMATION_SCHEMA.TRIGGERS
        WHERE EVENT_OBJECT_SCHEMA = ? AND TRIGGER_NAME = ?
    """,
    "event": """
        SELECT EVENT_COMMENT as comment
        FROM INFORMATION_SCHEMA.EVENTS
        WHERE EVENT_SCHEMA = ? AND EVENT_NAME = ?
    """,
}

# The type specific details of the objects that are described by a single row
# rather than by columns or parameters. Takes the schema and object name as its
# two ? parameters.
_OBJECT_DETAILS_SQL = {
    "sequence": """
        SELECT DATA_TYPE AS data_type, START_VALUE AS start_value,
            INCREMENT AS increment
        FROM INFORMATION_SCHEMA.SEQUENCES
        WHERE SEQUENCE_SCHEMA = ? AND SEQUENCE_NAME = ?
    """,
    "trigger": """
        SELECT EVENT_MANIPULATION AS event_manipulation,
            ACTION_TIMING AS action_timing,
            ACTION_ORIENTATION AS action_orientation,
            ACTION_ORDER AS action_order,
            EVENT_OBJECT_SCHEMA AS table_schema,
            EVENT_OBJECT_TABLE AS table_name,
            ACTION_CONDITION AS action_condition,
            ACTION_STATEMENT AS action_statement,
            DEFINER AS definer,
            CREATED AS created,
            SQL_MODE AS sql_mode
        FROM INFORMATION_SCHEMA.TRIGGERS
        WHERE EVENT_OBJECT_SCHEMA = ? AND TRIGGER_NAME = ?
    """,
    "event": """
        SELECT EVENT_TYPE AS event_type,
            EVENT_DEFINITION AS event_definition,
            EXECUTE_AT AS execute_at,
            INTERVAL_VALUE AS interval_value,
            INTERVAL_FIELD AS interval_field,
            STARTS AS starts,
            ENDS AS ends,
            STATUS AS status,
            ON_COMPLETION AS on_completion,
            LAST_EXECUTED AS last_executed,
            DEFINER AS definer,
            TIME_ZONE AS time_zone
        FROM INFORMATION_SCHEMA.EVENTS
        WHERE EVENT_SCHEMA = ? AND EVENT_NAME = ?
    """,
}

# The parameters of a stored function or procedure, in ordinal position order.
# Takes the schema, routine name and upper case routine type as its three ?
# parameters. A function's RETURNS clause is the row at ordinal position 0, with
# no name and no mode, so it is filtered out of the parameters and reported
# separately.
_ROUTINE_PARAMETERS_SQL = """
    SELECT ORDINAL_POSITION as position, PARAMETER_NAME as name,
        PARAMETER_MODE as mode, DTD_IDENTIFIER as datatype,
        PARAMETER_DEFAULT as parameter_default
    FROM INFORMATION_SCHEMA.PARAMETERS
    WHERE SPECIFIC_SCHEMA = ? AND SPECIFIC_NAME = ? AND ROUTINE_TYPE = ?
    ORDER BY ORDINAL_POSITION
"""

# The fields db.get_object_details and db.get_schema_columns report for a
# column, read from INFORMATION_SCHEMA.COLUMNS AS c.
_COLUMN_FIELDS = """
        c.COLUMN_NAME AS name,
        c.COLUMN_TYPE AS datatype,
        c.IS_NULLABLE = 'NO' AS not_null,
        c.COLUMN_KEY = 'PRI' AS is_primary,
        c.COLUMN_KEY = 'UNI' AS is_unique,
        c.GENERATION_EXPRESSION <> '' AS is_generated,
        IF(c.EXTRA = 'auto_increment', 'auto_inc',
            IF(c.COLUMN_KEY = 'PRI' AND c.DATA_TYPE = 'binary'
                    AND c.CHARACTER_MAXIMUM_LENGTH = 16,
                'rev_uuid', NULL)) AS id_generation,
        c.COLUMN_COMMENT AS comment,
        c.COLUMN_DEFAULT AS column_default,
        c.CHARACTER_SET_NAME AS charset,
        c.COLLATION_NAME collation
"""

# The columns of a table or view, in ordinal position order. Takes the schema
# and object name as its two ? parameters. The INFORMATION_SCHEMA columns are
# collated explicitly so comparing them against the parameters cannot fail with
# an illegal mix of collations.
_OBJECT_COLUMNS_SQL = f"""
    SELECT
{_COLUMN_FIELDS}    FROM INFORMATION_SCHEMA.COLUMNS AS c
    WHERE c.TABLE_SCHEMA COLLATE utf8mb3_general_ci = ?
        AND c.TABLE_NAME COLLATE utf8mb3_general_ci = ?
    ORDER BY c.ORDINAL_POSITION
"""

# The lookups of db.get_schema_columns. Each reads one information_schema
# table and names the schema by plain equality, so the server opens the tables
# of that schema only: a join between two information_schema tables, a NOT IN,
# or a COLLATE that changes the column's collation makes it open every table on
# the server. Each takes the schema as its one ? parameter; _schema_lookup()
# adds the table's name, which narrows what is opened to that table.

# The tables and views of a schema, in db.list_objects' order.
_SCHEMA_OBJECTS_SQL = f"""
    SELECT TABLE_NAME AS name,
        IF(TABLE_TYPE = 'VIEW', 'view', 'table') AS type,
        TABLE_COMMENT AS comment
    FROM INFORMATION_SCHEMA.TABLES
    WHERE TABLE_SCHEMA = ?
        AND TABLE_TYPE IN ({_TABLE_TYPES}, 'VIEW')
    ORDER BY TABLE_NAME, CAST(TABLE_NAME AS BINARY)
"""

# The columns of the tables and views of a schema. Sorted by
# _SCHEMA_COLUMNS_ORDER, each table's columns in ordinal position order.
_SCHEMA_COLUMNS_SQL = f"""
    SELECT c.TABLE_NAME AS table_name, c.ORDINAL_POSITION AS position,
{_COLUMN_FIELDS}    FROM INFORMATION_SCHEMA.COLUMNS AS c
    WHERE c.TABLE_SCHEMA = ?"""
_SCHEMA_COLUMNS_ORDER = "table_name, position"

# The key columns of a schema's tables, _SCHEMA_KEY_COLUMNS_SQL, follow
# _KEY_COLUMNS below.

# The most tables db.get_schema_columns looks up one by one, as one UNION ALL
# query; more, or all of the schema, and it reads the whole schema instead.
_TABLE_LOOKUPS_MAX = 100

# The lookups db.get_object_details builds a table's constraints and its foreign
# key relationships from. Each reads ONE information_schema table and names the
# schema (and the table) by plain equality, which is what lets the server open
# just those tables: a join between two information_schema tables, a NOT IN, or
# a COLLATE that changes the column's collation makes it open every table on the
# server instead, which costs 100 ms and more on a server with a few hundred
# tables. (A COLLATE utf8mb3_general_ci, the column's own, does no harm.) The
# rows are joined and grouped in Python by _table_relations().

# The schemas that can hold foreign keys pointing at a table: every schema but
# the ones the server's own tables live in, which have none. A list of schemas
# not worth searching, not the system schemas _LIST_SCHEMAS_SQL reports.
_USER_SCHEMAS_SQL = """
    SELECT SCHEMA_NAME AS name
    FROM INFORMATION_SCHEMA.SCHEMATA
    WHERE SCHEMA_NAME NOT IN
        ('information_schema', 'performance_schema', 'mysql', 'sys')
"""

# The KEY_COLUMN_USAGE columns every key lookup below returns, one row per
# column of a PRIMARY, UNIQUE or FOREIGN KEY. Its `side` tells the caller which
# lookup a row came from.
_KEY_COLUMNS = """
        k.CONSTRAINT_SCHEMA AS constraint_schema,
        k.CONSTRAINT_NAME AS constraint_name,
        k.TABLE_SCHEMA AS table_schema, k.TABLE_NAME AS table_name,
        k.COLUMN_NAME AS column_name, k.ORDINAL_POSITION AS position,
        k.REFERENCED_TABLE_SCHEMA AS referenced_schema,
        k.REFERENCED_TABLE_NAME AS referenced_table,
        k.REFERENCED_COLUMN_NAME AS referenced_column
"""

# The key columns of a schema's tables - primary, unique and foreign - for
# db.get_schema_columns. A primary key is always named PRIMARY, which no other
# key may be, so the names tell the keys apart without a lookup in
# TABLE_CONSTRAINTS. Sorted by _SCHEMA_KEY_COLUMNS_ORDER, each key's columns in
# the order it lists them.
_SCHEMA_KEY_COLUMNS_SQL = f"""
    SELECT {_KEY_COLUMNS}
    FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE AS k
    WHERE k.TABLE_SCHEMA = ?"""
_SCHEMA_KEY_COLUMNS_ORDER = "table_name, constraint_name, position"

# The key columns of one table. Takes the schema and table name as its two ?
# parameters.
_TABLE_KEY_COLUMNS_SQL = f"""
    SELECT 'own' AS side, {_KEY_COLUMNS}
    FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE AS k
    WHERE k.TABLE_SCHEMA = ? AND k.TABLE_NAME = ?
"""

# The foreign key columns of one schema that point at a table. Takes the schema
# searched, then the referenced table's schema and name, as its three ?
# parameters. Run once per schema: only equality on TABLE_SCHEMA keeps the
# server from opening the tables of every schema.
_INCOMING_KEY_COLUMNS_SQL = f"""
    SELECT 'incoming' AS side, {_KEY_COLUMNS}
    FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE AS k
    WHERE k.TABLE_SCHEMA = ? AND k.REFERENCED_TABLE_SCHEMA = ?
        AND k.REFERENCED_TABLE_NAME = ?
"""

# The columns of one table with their place in it and whether they belong to
# its primary key. Takes the schema and table name as its two ? parameters.
_TABLE_COLUMN_KEYS_SQL = """
    SELECT c.TABLE_SCHEMA AS table_schema, c.TABLE_NAME AS table_name,
        c.COLUMN_NAME AS column_name, c.ORDINAL_POSITION AS position,
        c.COLUMN_KEY = 'PRI' AS is_primary
    FROM INFORMATION_SCHEMA.COLUMNS AS c
    WHERE c.TABLE_SCHEMA = ? AND c.TABLE_NAME = ?
"""

# The constraints of one table, by name. Takes the schema and table name as its
# two ? parameters.
_TABLE_CONSTRAINTS_SQL = """
    SELECT tc.CONSTRAINT_NAME AS constraint_name,
        tc.CONSTRAINT_TYPE AS constraint_type
    FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS AS tc
    WHERE tc.TABLE_SCHEMA = ? AND tc.TABLE_NAME = ?
    ORDER BY tc.CONSTRAINT_NAME
"""


class _ConnectionClosed(Exception):
    """Raised when a connection is asked for a session after it was closed.

    Internal to this module. :func:`use_session` turns it into the error an
    unknown connection id gets, which is what a closed connection is by then -
    the caller lost a race with ``db.close`` or with the connection expiring, and
    the answer is the same as if the id had never been handed out.
    """


class _Connection:
    """A database connection opened with ``db.connect``.

    Holds the open shell session together with what is needed to police its
    use: the URI it was opened from and the connection list it came out of, so
    a session closed for being idle can be opened again, the address of the
    client that opened it, the time it was last used and the time it was opened
    - the first bounding the life of its session, the second the life of the
    connection itself.

    The lock is held for as long as a tool works with the session. That keeps
    the idle reaper from closing a session out from under a running statement,
    and serializes the tool calls that share a connection - a shell session
    cannot run two statements at once anyway.
    """

    def __init__(self, uri: str, client, kind=None):
        self.uri = uri
        # Normalized on the way in, so the stored identity and the one a later
        # request is compared against are always in the same form.
        self.client = general.normalize_client_identity(client)
        # The grant a login connection belongs to (see open_session), or None
        # for a connection configured with mcp.setup.
        self.grant_id = None
        # Which of the two connection lists the URI was resolved in (see
        # mcp_plugin.lib.config). Kept for the life of the connection because
        # the URI alone no longer identifies one: the password is read under
        # this kind, and so is the re-validation every reopened session does.
        self.kind = config.normalize_connection_kind(kind)
        self.session = None
        self.opened_at = time.monotonic()
        self.last_used = self.opened_at
        # Set once the connection is over, and never unset. Not the same as
        # having no session: a session closed for being idle is opened again,
        # while a closed connection is never usable again. See close().
        self.closed = False
        # True only while a tool call that had to open a new session is running,
        # so that the call can report it. Belongs to the CALL, not to the
        # connection: use_session assigns it on the way in and clears it on the
        # way out, under the lock, so a later call cannot read it and report a
        # restart of its own that never happened.
        self.session_restarted = False
        self.lock = threading.RLock()

    @property
    def mcp_user_id(self):
        """The user whose secret group the URI was resolved in, or None.

        None for the generic group. The password is read there, and so is the
        re-validation every reopened session does. It is the identity's user,
        which is what the connection is bound to anyway - one value, read under
        the name each caller means.
        """
        return self.client.user

    def is_accessible_from(self, client) -> bool:
        """Returns whether the given client may use this connection.

        A connection may be used by the client that opened it and by no other:
        same peer address, same MCP session. That is one equality of the whole
        :class:`mcp_plugin.lib.general.ClientIdentity`, deliberately NOT
        conditional on the transport in use. Reading the active transport here
        would make the check fail open in every setting that does not go through
        :func:`mcp_plugin.lib.server.start`: :func:`build_mcp_server` is public,
        so an embedder can serve the tools itself, and the transport global is
        never reset when a server stops. The safeguard would then be silently
        off with nothing reporting it.

        The two parts answer different attacks. The address alone is weak: it
        is not a secret, it is shared by every client behind one NAT or reverse
        proxy, and it is shared by every process on the machine when the server
        is bound to loopback as it is by default. The MCP session id is a
        server-generated secret the client must have been told, so it is what
        actually keeps one client off another's connection - including when the
        two are indistinguishable by address.

        The equality covers stdio without needing to know it is stdio. There, a
        request has neither a peer address nor a session id, so a connection is
        opened with an empty identity and every later request presents an empty
        identity too - the single client always matches itself. And the two
        modes cannot bleed into each other: over HTTP ``db.connect`` refuses to
        open a connection it cannot fully identify the client of, so a request
        carrying an identity never meets a connection opened without one.

        Args:
            client (ClientIdentity): The identity of the requesting client, as
                returned by :func:`mcp_plugin.lib.general.get_client_identity`.

        Returns:
            True if the connection may be used by that client.
        """
        return general.normalize_client_identity(client) == self.client

    def has_expired(self, max_lifetime: float) -> bool:
        """Returns whether this connection has reached the end of its life.

        Counted from when the connection was opened and not affected by use:
        that is the point of it. An idle connection has its session recycled and
        goes on living, so without a limit that use cannot postpone, a UUID
        handed out once would stay worth guessing, and worth using, for as long
        as the server runs - including after the connection it was opened on was
        removed with ``mcp.setup``.

        Args:
            max_lifetime (float): The lifetime after which a connection is over,
                in seconds.

        Returns:
            True if the connection may no longer be used.
        """
        return time.monotonic() - self.opened_at >= max_lifetime

    def open_session(self):
        """Opens the session, or returns the one already open.

        The closed flag is checked here, under the lock, and that is what makes
        closing a connection final. A caller resolves a connection out of the
        cache and only then takes its lock, so a ``db.close`` (or an expiry drop)
        can run entirely in between: it takes the record out of the cache and
        closes the session, and this method would otherwise find no session and
        open a fresh one - on a record nothing can reach any more, so nothing
        would ever close it again, while the caller went on working on a
        connection its client had been told was closed.

        Raises:
            _ConnectionClosed: If the connection has been closed. Holding the
                lock across the close would not be enough on its own; the racing
                caller would simply open its new session afterwards.

        Returns:
            The open shell session.
        """
        with self.lock:
            if self.closed:
                raise _ConnectionClosed()

            if self.session is None:
                self.session = self.open_new_session()

            return self.session

    def open_new_session(self):
        """Opens a new session on the connection, as its own is opened: the
        URI still configured (or the sign-in's grant still alive) and the
        user's default role applied. The caller owns it and closes it.

        Raises:
            _ConnectionClosed: If the connection has been closed (``db.close``
                or an expiry drop): closing it ends every new session too.
        """
        if self.closed:
            raise _ConnectionClosed()
        if self.grant_id is not None:
            return _open_login_session(self.uri, self.mcp_user_id, self.grant_id)
        return _open_session(self.uri, self.kind, self.mcp_user_id)

    def close(self) -> None:
        """Ends the connection for good, closing its session.

        The flag goes up first and under the lock, so that from this moment on
        nothing can open a session on this connection - including a call that
        already holds the record and is waiting for the lock. The session is then
        closed outside the lock, as closing it is a round trip to the server and
        nobody has anything to wait for: every use of this connection from here
        on is refused.

        Returns:
            None
        """
        with self.lock:
            self.closed = True

        self.close_session()

    def close_session(self) -> None:
        """Closes the session, if one is open.

        Leaves the connection itself usable, unless :meth:`close` has ended it:
        this is also how a session that has merely been idle for too long is
        recycled.

        Returns:
            None
        """
        with self.lock:
            session = self.session
            self.session = None

        if session is not None:
            try:
                session.close()
            except Exception as error:  # noqa: BLE001 - connection may be gone
                # The session is dropped either way - it is of no use to anyone
                # once it is out of the connection - but a server-side session
                # that could not be closed is worth knowing about rather than
                # swallowing.
                general.log_event(
                    f"db: closing the session of '{self.uri}' failed, dropping "
                    f"it anyway: {error}"
                )

    def close_session_if_idle(self, timeout: float) -> bool:
        """Closes the session if it has not been used for ``timeout`` seconds.

        Never waits for the lock: a connection another thread is working with
        is by definition not idle.

        Args:
            timeout (float): The idle time after which to close, in seconds.

        Returns:
            True if a session was closed.
        """
        if not self.lock.acquire(blocking=False):
            return False

        try:
            if (
                self.session is None
                or time.monotonic() - self.last_used < timeout
            ):
                return False

            self.close_session()

            return True
        finally:
            self.lock.release()


def _open_session(uri: str, kind=None, mcp_user_id=None):
    """Opens a shell session for one of the configured connection URIs.

    The URI is checked against the configured connections here, on every open
    and not only in ``db.connect``, because a connection can be taken away while
    a UUID for it is still live: an operator can remove it with ``mcp.setup``,
    the extension can remove it with ``db.delete_connection``, and
    a sandbox's ``delete`` removes the one its ``deploy`` registered.
    Without this check, a session reopened after an idle period would come back
    on a URI that is no longer configured - the stored password is read again on
    every open, so the connection would keep working and removing it would not
    revoke anything.

    The check is made in the connection list the URI was resolved in, and in
    that one only: a connection deleted from the GUI list is revoked even where
    the MCP list happens to name the same server, which it would not be if any
    list holding the URI counted.

    Args:
        uri (str): The connection URI, as configured via ``mcp.setup`` or
            ``db.add_connection``.
        kind: The connection list it belongs to, or None for the MCP list (see
            :mod:`mcp_plugin.lib.config`).
        mcp_user_id: The user whose connection it is, in multi-tenant mode, or
            None for the generic group. A user removed with ``mcp.setup`` has
            no group any more, so this is also what refuses their reopen.

    Returns:
        The open shell session.
    """
    session = _open_shell_session(uri, _configured_password(uri, kind, mcp_user_id))
    if mcp_user_id is not None:
        _apply_default_role(session, mcp_user_id)

    return session


def _configured_password(uri: str, kind, mcp_user_id) -> str:
    """The stored password of a URI that is still a configured connection.

    The check every open of a session makes; see :func:`_open_session`.

    Args:
        uri (str): The connection URI, as configured.
        kind: The connection list it belongs to, or None for the MCP list.
        mcp_user_id: The user whose connection it is, or None.

    Returns:
        str: The password.
    """
    kind = config.normalize_connection_kind(kind)

    # The list is read from the secret store on each call, so it reflects what
    # is configured now rather than what was configured when db.connect ran. The
    # stored spellings, because this URI is one: it came from find_connection,
    # and it is the key the password is about to be read under.
    if uri not in config.list_stored_connection_uris(kind, mcp_user_id):
        raise tool_error(
            f"'{uri}' is no longer a configured connection. Use "
            "db.list_connections to see the configured connections and "
            "db.connect to open one of them."
        )

    return config.get_connection_password(uri, kind, mcp_user_id)


def _with_password(uri: str, password: str) -> dict:
    """The connection data of a URI, with a password."""
    connection_data = dict(mysqlsh.globals.shell.parse_uri(uri))
    connection_data["password"] = password

    return connection_data


def _open_shell_session(uri: str, password: str):
    """Opens a session on a URI with a password; independent of the shell's own."""
    return mysqlsh.globals.shell.open_session(_with_password(uri, password))


def _open_login_session(uri: str, mcp_user_id: str, grant_id: str):
    """Opens a session on the connection a sign-in to this server produced.

    The built-in authorization server (see :mod:`mcp_plugin.lib.oauth_builtin`)
    keeps the account and password a user signed in with as a connection of the
    grant the sign-in created, and only for as long as that grant lives. This
    is the counterpart of :func:`_open_session`'s check that a URI is still
    configured: the grant has to be alive, on every open and every reopen.

    Args:
        uri (str): The connection URI, as the grant has it.
        mcp_user_id (str): The user it belongs to.
        grant_id (str): The grant it belongs to.

    Returns:
        The open shell session.
    """
    from mcp_plugin.lib import oauth_builtin

    credentials = oauth_builtin.login_credentials(mcp_user_id, grant_id)
    if credentials is None or credentials[0] != uri:
        raise tool_error(
            f"'{uri}' is no longer available: the sign-in it came from has ended. "
            "Sign in again."
        )

    session = _open_shell_session(uri, credentials[1])
    _apply_default_role(session, mcp_user_id)

    return session


def quote_identifier(name: str) -> str:
    """Returns a name quoted as a MariaDB identifier."""
    return "`" + str(name).replace("`", "``") + "`"


def _apply_default_role(session, mcp_user_id: str) -> None:
    """Runs a newly opened session of a user under their default role.

    The role an administrator set for the user (see
    :func:`mcp_plugin.lib.tenants.set_default_role`) - otherwise nothing is
    run, and the session has whatever the server's own ``DEFAULT ROLE`` for
    the account gives it. Applied on every open, the transparent reopen after
    an idle period included, since a new session starts without it.

    Least privilege only holds where the account's own grants are minimal:
    MariaDB adds them to the active role's.

    Args:
        session: The open shell session.
        mcp_user_id (str): The user it was opened for.

    Returns:
        None
    """
    from mcp_plugin.lib import tenants

    role = tenants.get_default_role(mcp_user_id)
    if not role:
        return

    try:
        session.run_sql(f"SET ROLE {quote_identifier(role)}")
    except Exception as error:  # noqa: BLE001 - reported, session discarded
        try:
            session.close()
        except Exception:  # noqa: BLE001 - it is being thrown away anyway
            pass
        raise tool_error(
            f"Your sessions run under the role '{role}', which could not be set "
            f"on this connection: {error}. Ask the administrator to grant it to "
            "the account, or to change your default role with mcp.setup."
        ) from error


def _is_connection_lost(error) -> bool:
    """Returns whether an error means the session's server connection is gone.

    Told apart from an ordinary SQL error by the error code, which is the only
    thing that distinguishes them: both arrive as a ``mysqlsh.DBError``, one
    carrying a client-side code from :data:`_CONNECTION_LOST_ERRORS` and the
    other a server-side one. Anything without a code at all - an error raised on
    our own side of the call - is not one of these.

    Args:
        error (BaseException): The error a tool call raised.

    Returns:
        True if the session it was raised on cannot be used again.
    """
    return getattr(error, "code", None) in _CONNECTION_LOST_ERRORS


def _no_such_connection(connection_id: str) -> Exception:
    """Returns the error a client gets for a connection it may not use.

    The same error for both cases - an id that was never handed out, and one
    that belongs to another client - built in one place so the two answers
    cannot drift apart. A client able to tell them apart could use the
    difference to find out which UUIDs are live connections.

    Args:
        connection_id (str): The UUID the client named.

    Returns:
        The error to raise.
    """
    return tool_error(
        f"No open connection found for id '{connection_id}'. "
        "Open one first with db.connect."
    )


def _drop_connection(connection_id: str, reason: str) -> None:
    """Ends a connection for good: out of the cache, session closed.

    The lock order is the one used everywhere else - the cache lock is taken and
    released before the connection's own lock is - so this can be called from
    the reaper thread and from a tool call alike.

    Args:
        connection_id (str): The UUID of the connection to drop.
        reason (str): What is being recorded as the reason, for the log.

    Returns:
        None
    """
    with _sessions_lock:
        connection = _sessions.pop(connection_id, None)

    if connection is None:
        return

    general.log_event(
        f"db: dropped a connection on '{connection.uri}' ({connection.kind}) "
        f"for {general.describe_client(connection.client)} - {reason}"
    )

    # Waits for a tool call that is still running on the session, unlike the
    # idle pass: the connection is already out of the cache, so nothing new can
    # reach it and there is nothing to be gained by leaving its session open.
    # close() rather than close_session(): this connection is over, and a call
    # that resolved it just before it left the cache must be refused rather than
    # served with a new session nothing would ever close.
    connection.close()


def _claim_connection_slot(connection_id: str, connection) -> None:
    """Puts a new connection into the cache, if there is room for one.

    The counting and the insertion happen under one hold of the cache lock, and
    before the session behind the connection is opened. Both matter: a check made
    and then released would let a burst of concurrent ``db.connect`` calls each
    see room and collectively overshoot the limits, and a slot claimed only after
    the session was opened would mean the server had already paid for a
    connection it is about to refuse.

    Connections that have reached their maximum lifetime are not counted. They
    are on their way out - the reaper drops them, and so does using one - so they
    must not keep a client out of a slot they no longer hold.

    Args:
        connection_id (str): The UUID the new connection is to be known by.
        connection (_Connection): The connection to make room for.

    Returns:
        None
    """
    total_limit = general.MAX_CONNECTIONS_TOTAL
    client_limit = general.MAX_CONNECTIONS_PER_CLIENT
    user_limit = general.MAX_CONNECTIONS_PER_USER
    lifetime = general.CONNECTION_MAX_LIFETIME
    user = connection.client.user

    with _sessions_lock:
        total = 0
        for_client = 0
        for_user = 0
        for existing in _sessions.values():
            if existing.has_expired(lifetime):
                continue

            total += 1
            if existing.client == connection.client:
                for_client += 1
            if user is not None and existing.client.user == user:
                for_user += 1

        if (
            for_client < client_limit
            and total < total_limit
            and (user is None or for_user < user_limit)
        ):
            _sessions[connection_id] = connection

            return

    # Refused, which is logged, so it is done with the lock released.
    if for_client >= client_limit:
        general.log_event(
            f"db.connect: REFUSED - {general.describe_client(connection.client)} "
            f"already holds the maximum of {client_limit} open connections"
        )

        raise tool_error(
            f"There are already {for_client} open connections for this client, "
            f"which is the maximum of {client_limit}. Close the ones that are "
            "no longer needed with db.close before opening another."
        )

    if user is not None and for_user >= user_limit:
        general.log_event(
            f"db.connect: REFUSED - {general.describe_client(connection.client)} "
            f"is a user who already holds the maximum of {user_limit} open "
            "connections"
        )

        raise tool_error(
            f"You already have {for_user} open connections, which is the "
            f"maximum of {user_limit}. Close the ones that are no longer needed "
            "with db.close before opening another."
        )

    general.log_event(
        f"db.connect: REFUSED - the server holds the maximum of {total_limit} "
        f"open connections ({general.describe_client(connection.client)} asked "
        "for another)"
    )

    raise tool_error(
        f"The server already has {total} open database connections, which is "
        f"the maximum of {total_limit}. Close the ones that are no longer "
        "needed with db.close, or try again later."
    )


def _get_connection(connection_id: str, client):
    """Looks a connection up, checking that it is still valid and whose it is.

    A connection that exists but belongs to another client is reported exactly
    like one that does not exist, so the error cannot be used to tell valid
    connection ids from invalid ones. Because of that, the refusal is recorded
    on the server: the client is told nothing, so the log is the only place an
    attempt to use somebody else's connection is visible.

    A connection past :data:`mcp_plugin.lib.general.CONNECTION_MAX_LIFETIME` is
    dropped here and reported as not existing, which is exactly what it is from
    that moment on. Enforcing it here rather than only in the reaper is what
    makes the lifetime hold in every mode the tools can be served in: the reaper
    only runs over HTTP, while a sandbox's ``delete`` can revoke a connection over
    stdio just as well.

    Args:
        connection_id (str): The UUID returned by ``db.connect``.
        client (ClientIdentity): The identity of the requesting client.

    Returns:
        The :class:`_Connection`.
    """
    with _sessions_lock:
        connection = _sessions.get(connection_id)

    if connection is not None and connection.has_expired(
        general.CONNECTION_MAX_LIFETIME
    ):
        _drop_connection(
            connection_id,
            f"reached its maximum lifetime of "
            f"{general.CONNECTION_MAX_LIFETIME:g}s",
        )
        connection = None

    if connection is None:
        raise _no_such_connection(connection_id)

    if not connection.is_accessible_from(client):
        general.log_event(
            f"db: REFUSED use of a connection on '{connection.uri}' "
            f"({connection.kind}) bound to "
            f"{general.describe_client(connection.client)} by a request from "
            f"{general.describe_client(client)}"
        )

        raise _no_such_connection(connection_id)

    return connection


def _refuse_on_the_event_loop() -> None:
    """Refuses to hand out a session on the thread that runs the event loop.

    Working with a connection means holding its lock for as long as the work
    takes, and that lock is a plain thread lock. On a worker thread - which is
    where the SDK runs every synchronous tool body - waiting for it costs the
    caller its own turn and nobody else anything. On the thread driving the
    event loop it costs everybody: the whole server stops answering, on every
    transport, until the statement holding the lock finishes. Measured, not
    supposed: a coroutine blocking on a lock a worker thread held for 0.6s let
    zero other tasks run in that time.

    So async tool code must hand session work to a worker thread
    (``anyio.to_thread.run_sync``) rather than do it inline, and this makes that
    a rule instead of a comment - the failure it prevents is invisible until a
    statement happens to be slow and a second call happens to want the same
    connection.

    The check asks whether an asyncio loop is running on THIS thread, which is
    what the MCP server and uvicorn run on. It would not recognize a trio
    backend; nothing here uses one.

    Returns:
        None
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # No loop on this thread: a worker thread, or an ordinary synchronous
        # caller such as the tests. Both are exactly right.
        return

    raise RuntimeError(
        "A database session was requested on the thread running the MCP "
        "server's event loop. Session work blocks, and blocking here stops "
        "the server answering every other client, so async tool code has to "
        "run it on a worker thread with anyio.to_thread.run_sync."
    )


def connection_credentials(connection_id: str, client) -> tuple:
    """The URI and the password of a connection opened with ``db.connect``.

    For a utility that runs in a MariaDB Shell process of its own, which
    connects by itself (see :mod:`mcp_plugin.lib.util_process`). The same
    check applies as on every open of a session: the URI must still be a
    configured connection.

    A connection opened with the account a user signed in with is refused:
    its sessions are opened only while the sign-in's grant lives, and under
    the user's default role, neither of which a process of its own would
    keep to. Such connections exist only in multi-tenant mode, which serves
    no utilities; this is the guard for the day it would.

    Args:
        connection_id (str): The UUID returned by ``db.connect``.
        client (ClientIdentity): The identity of the requesting client.

    Returns:
        tuple: The URI, as configured, and its stored password.
    """
    connection = _get_connection(connection_id, client)

    if connection.grant_id is not None:
        raise tool_error(
            "A connection opened with the account a user signed in with "
            "cannot be used by a utility."
        )

    return connection.uri, _configured_password(
        connection.uri, connection.kind, connection.mcp_user_id
    )


def session_opener(connection_id: str, client):
    """:meth:`_Connection.open_new_session` of a connection opened with
    ``db.connect``, for work that needs sessions of its own (a background
    task). Resolved here, so a wrong or foreign connection fails the call.

    Args:
        connection_id (str): The UUID returned by ``db.connect``.
        client (ClientIdentity): The identity of the requesting client.

    Returns:
        A function without arguments that returns a new open shell session,
        which its caller closes; once the connection is closed, it raises
        the error an unknown connection id gets.
    """
    connection = _get_connection(connection_id, client)

    def open_session():
        try:
            return connection.open_new_session()
        except _ConnectionClosed:
            raise _no_such_connection(connection_id) from None

    return open_session


def connection_data(connection_id: str, client) -> dict:
    """The connection data of a connection, with its password.

    For the target of a copy, which the utility connects to by itself; see
    :func:`connection_credentials`.

    Args:
        connection_id (str): The UUID returned by ``db.connect``.
        client (ClientIdentity): The identity of the requesting client.

    Returns:
        dict: The connection data, as ``shell.parse_uri`` gives it, plus the
        stored password.
    """
    return _with_password(*connection_credentials(connection_id, client))


@contextmanager
def use_session(connection_id: str, client=None):
    """Yields the session of a connection opened with ``db.connect``.

    The public entry point for the other tool modules, which work on the
    connections this one hands out but have no cache of their own. The session
    is opened again if it had been closed for being idle - which re-checks that
    its URI is still a configured connection - and stays reserved for the caller
    for the duration of the ``with`` block. A connection past its maximum
    lifetime is reported as not existing, whoever asks for it.

    This is also where a session that has died is noticed: a statement failing
    because the connection to the server is gone throws the session away, so the
    connection recovers on the next call rather than failing on the same dead
    session until it is closed.

    Two rules for callers, both about the connection's lock, which is held for
    the whole ``with`` block:

    * **Never enter it on the event-loop thread.** Async tool code has to hand
      the block to a worker thread; entering it here is refused outright (see
      :func:`_refuse_on_the_event_loop`).
    * **Never await inside the block.** The lock belongs to a THREAD, not to a
      task, so it would not stop a second coroutine on that same thread - it
      would let it straight in (measured: an RLock held across an await is
      re-acquired by the next coroutine, reentrantly). Two tool calls would then
      work with one shell session at the same time, which is the one thing the
      lock exists to prevent. Anything that has to await - an elicitation, say -
      belongs before the block, as ``msm.deploy_schema`` does with its path
      checks.

    Args:
        connection_id (str): The UUID returned by ``db.connect``.
        client (ClientIdentity): The identity of the requesting client, as
            returned by :func:`mcp_plugin.lib.general.get_client_identity`. It
            must be the identity the connection was opened with, or the
            connection is reported as not existing. Over stdio that is empty on
            both sides; over HTTP a connection is never opened without a full
            identity, so an empty one never reaches a connection there.

    Yields:
        The open shell session.
    """
    _refuse_on_the_event_loop()

    connection = _get_connection(connection_id, client)

    with connection.lock:
        # Whether THIS call is the one that has to open a new session, which is
        # what the caller needs to be told: everything that only lived in the
        # previous session is gone, and a COMMIT arriving on the new one would
        # otherwise report success having committed nothing.
        restarted = connection.session is None

        try:
            session = connection.open_session()
        except _ConnectionClosed:
            # Closed between being looked up and being locked: by then it is a
            # connection that does not exist, and it is answered as one.
            raise _no_such_connection(connection_id) from None

        connection.session_restarted = restarted

        try:
            yield session
        except Exception as error:  # noqa: BLE001 - re-raised below
            if _is_connection_lost(error):
                # The session is finished: a restarted server, a KILL, or a
                # network device with an idle timeout shorter than ours has
                # taken the connection away, and the shell has no way of
                # noticing by itself - its is_open() only reports whether a
                # handle exists locally, and that stays true for a dead
                # connection. Throwing it away here is what keeps the
                # connection usable: the next call opens a new session, instead
                # of every call until db.close failing on the same corpse.
                #
                # The failed call is NOT retried. It may have run in part, and
                # anything it had open - a transaction above all - is gone with
                # the connection, so the client is told and decides.
                general.log_event(
                    "db: the server connection of a connection on "
                    f"'{connection.uri}' ({connection.kind}) was lost "
                    f"({getattr(error, 'code', '?')}); its session is "
                    "discarded and the next call opens a new one"
                )
                connection.close_session()

            raise
        finally:
            # Cleared here, and assigned (not just set) on the way in: either
            # alone would keep the next CALL from reading a restart of its own,
            # and clearing it is what also keeps a reader outside a call - a
            # future one; there is none today - from finding a stale True.
            connection.session_restarted = False
            connection.last_used = time.monotonic()


def _close_idle_sessions() -> int:
    """Closes the sessions of all connections that have been idle too long.

    The connections themselves are kept, so they can be used again: the next
    tool call opens a new session for them.

    Returns:
        The number of sessions that were closed.
    """
    timeout = general.SESSION_IDLE_TIMEOUT
    with _sessions_lock:
        connections = list(_sessions.items())

    closed = 0
    for connection_id, connection in connections:
        if not connection.close_session_if_idle(timeout):
            continue

        closed += 1
        # Recorded because the connection outlives its session: a later tool
        # call on it runs on a new server session, and this line is what says
        # when the old one went away.
        general.log_event(
            "db: closed the idle session of a connection on "
            f"'{connection.uri}' ({connection.kind}) for "
            f"{general.describe_client(connection.client)} after "
            f"{timeout:g}s unused; the connection stays valid and opens a new "
            "session when it is used again"
        )

    return closed


def _drop_expired_connections() -> int:
    """Drops every connection that has reached its maximum lifetime.

    The counterpart of the check made when a connection is used: this one
    reaches the connections nobody comes back to, so an abandoned one does not
    hold its record - and, until the idle pass gets to it, a server-side
    connection - for the rest of the server's life.

    Returns:
        The number of connections that were dropped.
    """
    lifetime = general.CONNECTION_MAX_LIFETIME
    with _sessions_lock:
        expired = [
            connection_id
            for connection_id, connection in _sessions.items()
            if connection.has_expired(lifetime)
        ]

    for connection_id in expired:
        _drop_connection(
            connection_id, f"reached its maximum lifetime of {lifetime:g}s"
        )

    return len(expired)


def _reap_connections() -> None:
    """Ends what has outlived its welcome, for as long as the server runs.

    Two limits, on two different things: a connection past its maximum lifetime
    is dropped altogether, and one whose session has merely been idle for too
    long keeps its place and loses its session.

    Closing a session from this thread is safe, and not the special case it looks
    like. The MCP SDK runs a sync tool body with ``anyio.to_thread.run_sync``, so
    a session is opened on an anyio worker thread and used from whichever worker
    thread the next call lands on - the event-loop thread never touches it. What
    makes it safe rather than merely usual is that the MariaDB Connector/C the
    shell links has ``mysql_thread_init()`` and ``mysql_thread_end()`` as empty
    functions, so there is no per-thread client state to be missing, and
    ``Session_impl::close()`` is a ``mysql_close()`` with no thread-affine state
    of its own. The invariant that does matter is one thread at a time per
    session, which is what the connection's lock is for. See
    ``tests/unit/test_db_threading.py``, which pins this against a real server.

    Returns:
        None
    """
    # Waiting on the stop signal rather than sleeping, so that stopping the
    # reaper does not have to wait out an interval it is in the middle of.
    while not _reaper_stop.wait(_REAP_INTERVAL):
        try:
            _drop_expired_connections()
            _close_idle_sessions()
        except Exception as error:  # noqa: BLE001 - reaper must never die
            # Swallowed, so one bad pass cannot end the thread and leave the
            # two limits quietly not being applied any more - but reported, for
            # the same reason.
            general.log_event(
                "db: a connection reaper pass failed, the reaper keeps "
                f"running: {type(error).__name__}: {error}"
            )


def start_connection_reaper() -> None:
    """Starts the connection reaper.

    Called by :func:`mcp_plugin.lib.server.start` when it is about to serve over
    HTTP, which is the only place that knows a server is beginning. It used to be
    started by the first ``db.connect`` instead, which made a server-lifetime
    thread the side effect of a tool call: nothing ever stopped it, a second
    server in the same process silently kept the first one's thread, and the
    thread was spawned while the connection cache's own lock was held - the lock
    the new thread then wants.

    Over stdio it is not started at all. The one client owns the server process,
    so a connection it abandons outlives it by nothing, and the maximum lifetime
    does not depend on the reaper anyway: it is applied whenever a connection is
    used, in every transport (see :func:`_get_connection`). An embedder serving
    the tools itself without going through ``server.start`` gets no reaper, which
    is what it got before this too.

    Returns:
        None
    """
    global _reaper

    with _reaper_lock:
        if _reaper is not None and _reaper.is_alive():
            return

        # Cleared before starting as well as after stopping, so a reaper that
        # once outlived its join cannot leave the next one told to stop.
        _reaper_stop.clear()

        # A daemon thread: it only ever closes sessions and drops connection
        # records, so it must not keep the process alive when the server stops.
        # Spawned under a lock of its own, not the cache lock - the thread wants
        # the cache lock, and starting it while holding that was an oddity worth
        # not having.
        _reaper = threading.Thread(
            target=_reap_connections,
            name="mcp-db-connection-reaper",
            daemon=True,
        )
        _reaper.start()


def stop_connection_reaper() -> None:
    """Stops the connection reaper, if one is running.

    Called when serving ends, so the thread belongs to the server that started
    it rather than to the process. Without this, a shell that serves twice keeps
    the first server's thread for the life of the shell, and a stopped server
    leaves something waking every interval for nothing.

    Returns:
        None
    """
    global _reaper

    with _reaper_lock:
        reaper, _reaper = _reaper, None

    if reaper is None:
        return

    _reaper_stop.set()
    # It waits on the signal, so this returns as soon as it notices, rather
    # than at the end of the interval it happened to be in.
    reaper.join(timeout=_REAP_INTERVAL)
    _reaper_stop.clear()


def _session_was_restarted(connection_id: str) -> bool:
    """Returns whether the tool call in progress had to open a new session.

    Only meaningful inside a :func:`use_session` block, which is where it is
    read: outside one it is False, so a caller that asks at the wrong moment is
    told nothing rather than something untrue.

    Args:
        connection_id (str): The UUID of the connection being used.

    Returns:
        True if this call opened a new session for the connection.
    """
    with _sessions_lock:
        connection = _sessions.get(connection_id)

    return connection is not None and connection.session_restarted


def _unique_column_labels(columns) -> list:
    """Returns the labels of a result's columns, made unique.

    Two columns can perfectly well carry the same label - ``SELECT a.id, b.id
    FROM a JOIN b``, or any query that aliases two expressions the same way - and
    a row is handed to the client as a dict. Without this the second column would
    land on the first one's key: its value dropped, and the ``columns`` list
    still naming both, so the loss looks like something the client did.

    The first column with a label keeps it; a later one gets ``_2``, ``_3`` and so
    on, checked against every label already emitted, so the suffix cannot land on
    a column that really is called ``id_2``. Where a duplicate label comes before
    a column genuinely named that way round, the genuine one is the one that
    moves - first come, first served, and deterministic either way.

    A qualified name would read better than a suffix, but there is nothing to
    build one from: ``get_table_name()``, ``get_table_label()`` and
    ``get_column_name()`` all come back empty for an aliased or computed column
    (measured on this build), so the rule would hold for some queries and not
    others.

    Args:
        columns: The column metadata objects from ``result.get_columns()``.

    Returns:
        One label per column, in order, no two the same.
    """
    labels = []
    taken = set()

    for column in columns:
        label = column.get_column_label()

        if label in taken:
            suffix = 2
            while f"{label}_{suffix}" in taken:
                suffix += 1
            label = f"{label}_{suffix}"

        taken.add(label)
        labels.append(label)

    return labels


def _column_metadata(column) -> dict:
    """Reads a result column's type and flags, as the shell reports them.

    Nothing is worked out from them: the type is the name of the column's
    ``mysql.Type`` constant (``INT``, ``STRING``, ``BYTES``, ``JSON``,
    ``GEOMETRY``, ...) and the flags are the words ``get_flags()`` gives
    (``NOT_NULL``, ``PRI_KEY``, ``BLOB``, ``BINARY``, ...), so what a client
    makes of them - a BLOB is ``BYTES`` with the ``BLOB`` flag - is the
    client's to decide.

    Args:
        column: One column's metadata, from ``result.get_columns()``.

    Returns:
        A dict with the column's type and flags.
    """
    return {
        "type": column.get_type().data,
        "flags": column.get_flags().split(),
    }


def _read_result_set(
    result, column_metadata: bool = False, grid: bool = False
) -> dict:
    """Reads the result set a result is on now: its columns and every row.

    Args:
        result: The result object returned by ``session.run_sql``, on a
            result set that has data.
        column_metadata (bool): Whether to report each column's metadata too.
        grid (bool): Whether to read the rows as the cells of a text grid.

    Returns:
        A dict with the column labels (columns) and the rows (rows), each row
        a dict keyed by those labels, and - when asked for - each column's
        metadata in the same order (column_metadata).

        For a grid, columns are the labels as the server sent them, each row
        is a list of cell texts, and align_right says which columns are
        numeric.
    """
    metadata = result.get_columns()
    if grid:
        # What each cell needs of its column, read once per column rather
        # than once per cell, as every read is a call into the shell.
        grid_columns = [_GridColumn.of(column) for column in metadata]
        output = {
            "columns": [column.get_column_label() for column in metadata],
            # Made from the values the shell returned, before anything is
            # converted for JSON: a binary value is still bytes here, and a
            # BIT column still knows its length.
            "rows": [
                [
                    _grid_cell(value, column)
                    for value, column in zip(row, grid_columns)
                ]
                for row in result.fetch_all()
            ],
            "align_right": [column.numeric for column in grid_columns],
        }
    else:
        output = _read_json_rows(result, metadata)
    if column_metadata:
        output["column_metadata"] = [
            _column_metadata(column) for column in metadata
        ]

    return output


def _read_json_rows(result, metadata) -> dict:
    """Reads a result set's rows for JSON, each a dict keyed by its label.

    Args:
        result: The result object, on a result set that has data.
        metadata: The result set's columns, from ``result.get_columns()``.

    Returns:
        A dict with the column labels, made unique (columns), and the rows.
    """
    columns = _unique_column_labels(metadata)
    # Read from the shell once per column, and only for one that has a
    # temporal value at all.
    fractional_digits = {}
    rows = []
    for row in result.fetch_all():
        item = {}
        # Read by POSITION, not by label. Asking for a field by name cannot
        # reach the second of two columns that share one - it answers with
        # the first every time - so a value would be lost before there was
        # anything to key it on.
        for index, column in enumerate(columns):
            value = row[index]
            # Values that are not natively JSON-serializable have to be
            # converted, as the tool result is returned as JSON. The shell
            # hands decimals back as text already; binary data comes as hex,
            # DATETIME, TIMESTAMP and TIME values as the server writes them,
            # and anything else the shell might return in a type of its own
            # falls back to its text form rather than failing to serialize.
            if isinstance(value, (bytes, bytearray)):
                value = value.hex()
            elif isinstance(
                value, (datetime.datetime, datetime.time, datetime.timedelta)
            ):
                # As the server writes it, with the column's fractional
                # digits, so that every value of a column has one form - a
                # TIME outside one day comes from a shell that can fetch it
                # as a timedelta, whose str() says "-1 day, 11:59:59.75".
                if index not in fractional_digits:
                    fractional_digits[index] = metadata[
                        index
                    ].get_fractional_digits()
                value = _time_text(value, fractional_digits[index])
            elif value is not None and not isinstance(
                value, (bool, int, float, str)
            ):
                value = str(value)
            item[column] = value
        rows.append(item)

    return {"columns": columns, "rows": rows}


def _serialize_result(
    result,
    session_restarted: bool = False,
    statement_index: Optional[int] = None,
    execution_time: Optional[float] = None,
    column_metadata: bool = False,
    grid: bool = False,
) -> dict:
    """Serializes a shell SQL result into a JSON-friendly dict.

    Args:
        result: The result object returned by ``session.run_sql``.
        session_restarted (bool): Whether this statement ran on a session that
            had to be opened for it, which the caller is told about because
            nothing that only lived in the previous session survived.
        statement_index (int): Which statement of a script this is, counting
            only the non-empty ones from 0. Left out for a single statement,
            where there is nothing to count.
        execution_time (float): How long this statement took, in seconds.
        column_metadata (bool): Whether each result set reports its columns'
            metadata too.
        grid (bool): Whether the rows are read as the cells of a text grid,
            see ``_read_result_set``.

    Returns:
        A dict with the statement's result sets (result_sets, a list - empty
        for a statement that returned none) and execution metadata.
    """
    output = {
        "affected_items_count": result.affected_items_count,
    }

    if statement_index is not None:
        output["statement_index"] = statement_index

    if execution_time is not None:
        # Rounded to microseconds: the extra digits a float carries are
        # noise from the clock, not measurement.
        output["execution_time"] = round(execution_time, 6)

    # Present only when it happened. A field that is almost always false is a
    # field a client learns to skip.
    if session_restarted:
        output["session_restarted"] = True

    # A statement can return several result sets - a CALL returns one per
    # SELECT the procedure runs, then a status that carries none - and every
    # one of them is read. Reading only the first would drop the rest
    # without a word.
    result_sets = []
    while True:
        if result.has_data():
            result_sets.append(_read_result_set(result, column_metadata, grid))
        next_result = getattr(result, "next_result", None)
        if next_result is None or not next_result():
            break
    output["result_sets"] = result_sets

    # Counted and read only NOW, after the rows above have been fetched. This
    # is mysql_warning_count, which for a statement that returns a result set
    # is not final until that set has been consumed - asking before the fetch
    # answered 0 for every SELECT, however many warnings it went on to report.
    output["warnings_count"] = result.warnings_count
    warnings = _serialize_warnings(result)
    if warnings:
        output["warnings"] = warnings

    return output


def _serialize_warnings(result) -> list:
    """Reads the warnings a statement produced off its result.

    Only called once the result set has been consumed, since the warnings are
    not all there before it has been.

    Args:
        result: The result object returned by ``session.run_sql``.

    Returns:
        One dict per warning, each with level, code and message. Empty where
        the statement produced none, or where the shell serving this session
        is too old to report them.
    """
    # A shell that does not have get_warnings still has warnings_count, so the
    # count is reported either way and only the texts go missing.
    reader = getattr(result, "get_warnings", None)
    if reader is None:
        return []

    # Read by ATTRIBUTE. A warning comes back as a shell Row, the same type a
    # query result row is, and subscripting one takes the sequence path - so
    # warning["level"] is an index, and raises rather than naming the field.
    warnings = []
    for warning in reader() or []:
        warnings.append({
            "level": warning.level,
            "code": warning.code,
            "message": warning.message,
        })

    return warnings


def _abbreviate(text: str, limit: int = 2000) -> str:
    """Shortens a statement for reporting it back.

    A failing statement is echoed so the caller can see what broke, but a
    generated script can hold a single statement of any size, and the whole
    of one would swamp the result.

    Args:
        text (str): The statement text.
        limit (int): The longest text to return, before the marker.

    Returns:
        The text, truncated with a marker if it was too long.
    """
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped

    return stripped[:limit] + "... (truncated)"


def _in_transaction(session) -> Optional[bool]:
    """Whether the session has a transaction open.

    By the shell's ClassicSession.in_transaction(), which sends no query
    after a statement that succeeded (its help says when it does). A
    transaction is open from START TRANSACTION, or from the first statement
    on a transactional table under autocommit=0, until COMMIT or ROLLBACK.

    Args:
        session: The open shell session.

    Returns:
        True or False, or None when it cannot be read - on a closed or
        lost session, say. None settles nothing: a transaction is rolled back
        only when it is known that the script opened it.
    """
    try:
        return bool(session.in_transaction())
    except (mysqlsh.DBError, mysqlsh.Error, RuntimeError):
        # A server or connection error, or "Not connected." (a RuntimeError).
        # Anything else - a shell without in_transaction() - is a bug that
        # must not quietly switch the rollback off.
        return None


def _settle_transaction(session, open_before: Optional[bool], client) -> dict:
    """Rolls back the transaction a failed script left open, if it opened it.

    Called once a statement has failed inside a transaction. A statement
    that fails inside a transaction does not end it: the
    statements before it stay pending and their locks stay held, on a
    session that is kept for the next call - where the next DDL would
    commit them implicitly. So a transaction the script opened is rolled
    back. One that was already open when the script started belongs to the
    caller, who opened it in an earlier call and may still finish it; it is
    left open and reported.

    Args:
        session: The open shell session the script ran on.
        open_before: Whether a transaction was open before the script's
            first statement, None if that could not be read.
        client: The client's identity, for the log.

    Returns:
        The keys for the script's last entry: transaction_rolled_back,
        transaction_open or rollback_error. Empty when nothing is open.
    """
    # open_before first: when it is unknown, nothing is asked of a session
    # that is most likely gone.
    open_now = None if open_before is None else _in_transaction(session)
    if open_now is None:
        general.log_event(
            "db.execute_sql_script: could not tell whether a transaction "
            f"is open for {general.describe_client(client)}; left as it is"
        )
        return {}

    if not open_now:
        # Committed or rolled back by the script, implicitly by a DDL, or by
        # the server itself - a deadlock rolls the whole transaction back.
        return {}

    if open_before:
        return {"transaction_open": True}

    try:
        session.run_sql("ROLLBACK")
    except Exception as error:  # noqa: BLE001
        # An XA transaction in the ACTIVE state refuses a plain ROLLBACK.
        general.log_event(
            "db.execute_sql_script: could not roll back the transaction a "
            f"failed script opened for {general.describe_client(client)}: "
            f"{error}"
        )
        return {"rollback_error": str(error)}

    general.log_event(
        "db.execute_sql_script: rolled back the transaction a failed script "
        f"opened for {general.describe_client(client)}"
    )
    return {"transaction_rolled_back": True}


def _is_comment_only(statement: str) -> bool:
    """Whether a split-out statement holds nothing but a line comment.

    The shell's splitter returns a whole-line ``--`` or ``#`` comment as a
    statement of its own, so ``-- a note`` before a query is two statements
    there, not one. That is deliberate on its side - the interactive shell
    needs comment lines surfaced as units to echo them - but the comment
    carries no SQL, and the server accepts one as a query rather than
    rejecting it, so running it produces a result for a statement nobody
    wrote.

    Only a comment that OPENS a statement is split out this way, and the
    range the splitter returns for one ends at that line, so a statement
    beginning with a line comment is a statement that is nothing else. A
    comment inside a statement (``SELECT 1 -- note`` and the line after it)
    stays with it, and ``/* ... */`` in any of its forms - including the
    ``/*!...*/`` and ``/*+...*/`` ones, which DO carry SQL - is never split
    out at all.

    Args:
        statement (str): One statement as the splitter returned it.

    Returns:
        True if it is only a line comment, and so nothing to run.
    """
    stripped = statement.lstrip()
    if stripped.startswith("#"):
        return True

    # `--` opens a comment only when whitespace or the end of the text
    # follows it; `1--2` is a subtraction of a negative.
    return stripped.startswith("--") and (
        len(stripped) == 2 or stripped[2].isspace()
    )


def _top_level_words(statement: str) -> list:
    """The keywords and names of a statement, each with its nesting depth.

    Strings, quoted identifiers and comments are stepped over - a LIMIT in
    a string or a comment is not the statement's - and a word inside
    parentheses is reported at the depth it sits at, so a subquery's own
    LIMIT can be told from the statement's. Executable ``/*!...*/`` and
    ``/*+...*/`` comments are stepped over too: what they hold is for the
    server to decide, and reading into them is not needed to find the
    clauses that matter here.

    Args:
        statement (str): One SQL statement.

    Returns:
        A list of (WORD, depth) tuples in order, the words upper-cased.
    """
    words = []
    depth = 0
    index = 0
    length = len(statement)
    while index < length:
        char = statement[index]
        if char in "'\"`":
            # A quote ends at its unescaped twin; a doubled quote is one
            # quote inside the string, and a backslash escapes the next
            # character except in an identifier.
            index += 1
            while index < length:
                if char != "`" and statement[index] == "\\":
                    index += 2
                    continue
                if statement[index] == char:
                    if index + 1 < length and statement[index + 1] == char:
                        index += 2
                        continue
                    break
                index += 1
            index += 1
        elif char == "#" or (
            statement.startswith("--", index)
            and (index + 2 == length or statement[index + 2].isspace())
        ):
            end = statement.find("\n", index)
            index = length if end == -1 else end + 1
        elif statement.startswith("/*", index):
            end = statement.find("*/", index + 2)
            index = length if end == -1 else end + 2
        elif char == "(":
            depth += 1
            index += 1
        elif char == ")":
            depth = max(0, depth - 1)
            index += 1
        elif char.isalpha() or char == "_":
            start = index
            while index < length and (
                statement[index].isalnum() or statement[index] in "_$"
            ):
                index += 1
            words.append((statement[start:index].upper(), depth))
        else:
            index += 1

    return words


# A SELECT with one of these at its top level either limits itself already
# or cannot take a LIMIT at its end: LIMIT has to come before a locking
# clause, a PROCEDURE clause or a trailing INTO, and appending one after
# them is a syntax error. FETCH and OFFSET are the standard spelling of a
# LIMIT the statement already has.
_UNLIMITABLE_WORDS = {"LIMIT", "FETCH", "OFFSET", "INTO", "PROCEDURE", "LOCK"}

# What makes a WITH statement something other than a query.
_NOT_A_QUERY_WORDS = {"INSERT", "UPDATE", "DELETE", "REPLACE"}


def _limit_statement(
    statement: str, limit: Optional[int], offset: Optional[int] = None
) -> Optional[str]:
    """Adds a LIMIT to a SELECT that has none of its own.

    Only a query that can take one at its end is changed: a SELECT, a
    parenthesized one, or a WITH that ends in one. Left alone - so run as
    written - are every other statement, a SELECT that already limits
    itself (LIMIT, FETCH FIRST, OFFSET), and one whose top level has a
    clause a LIMIT would have to come before: INTO (a SELECT that fills
    variables or writes a file returns no rows to page through anyway),
    PROCEDURE, and the locking clauses FOR UPDATE, FOR SHARE and LOCK IN
    SHARE MODE. A FOR elsewhere - FOR SYSTEM_TIME on a system-versioned
    table - does not count.

    The LIMIT goes on a line of its own, so a trailing ``--`` comment
    cannot swallow it.

    Args:
        statement (str): One SQL statement.
        limit (int): The most rows to return, or None to leave it alone.
        offset (int): How many rows to skip first, or None for none.

    Returns:
        The statement with its LIMIT, or None when it is left as it is.
    """
    if limit is None:
        return None

    words = _top_level_words(statement)
    if not words or words[0][0] not in ("SELECT", "WITH"):
        return None

    top = [word for word, depth in words if depth == 0]
    if _UNLIMITABLE_WORDS.intersection(top):
        return None
    for position, word in enumerate(top[:-1]):
        if word == "FOR" and top[position + 1] in ("UPDATE", "SHARE"):
            return None
    if words[0][0] == "WITH" and (
        "SELECT" not in top or _NOT_A_QUERY_WORDS.intersection(top)
    ):
        return None

    clause = f"LIMIT {limit}"
    if offset:
        clause += f" OFFSET {offset}"

    return f"{statement.rstrip()}\n{clause}"


# The server's "syntax error": nothing ran, so a statement refused with it
# can be sent again without its LIMIT and not take effect twice.
_SYNTAX_ERROR = 1064


def _run_limited(session, statement: str, params: list, limit, offset=None):
    """Runs a statement with a LIMIT of one more row than asked for.

    The extra row is how the result can say whether there is another page:
    it is taken off again by :func:`_page_result`. A statement a LIMIT
    cannot be added to runs as written. So does one the server refuses with
    a syntax error once it has one - a form ``_limit_statement`` did not
    know to leave alone - since that error means nothing was run.

    Args:
        session: The open session.
        statement (str): The statement.
        params (list): The values for its ? placeholders.
        limit (int): The rows asked for, or None for no limit.
        offset (int): The rows to skip first, or None.

    Returns:
        The shell's result, and whether the limit was applied.
    """
    limited = _limit_statement(
        statement, None if limit is None else limit + 1, offset
    )
    if limited is None:
        return session.run_sql(statement, params), False

    try:
        return session.run_sql(limited, params), True
    except Exception as error:  # noqa: BLE001
        if getattr(error, "code", None) != _SYNTAX_ERROR:
            raise

    return session.run_sql(statement, params), False


def _page_result(serialized: dict, limit: int) -> dict:
    """Cuts a limited result back to the rows asked for.

    It was fetched with one row more than the limit, and whether that row
    came back is what ``has_more_pages`` says; the row itself is dropped,
    so a client sees exactly the rows it asked for. Only a SELECT is
    limited, and a SELECT returns one result set, so that is the one cut.

    Args:
        serialized (dict): The result, as ``_serialize_result`` made it.
        limit (int): The rows asked for.

    Returns:
        The same dict, its result set cut back and carrying
        ``has_more_pages``.
    """
    result_sets = serialized.get("result_sets")
    if not result_sets:
        return serialized

    first = result_sets[0]
    has_more = len(first["rows"]) > limit
    if has_more:
        first["rows"] = first["rows"][:limit]
    first["has_more_pages"] = has_more

    return serialized


# The values of the output_format argument of db.execute_sql and
# db.execute_sql_script: the rows as JSON, or as the text grid the mariadb
# client prints.
OutputFormat = Literal["json", "table"]


def _escape_code(code: int) -> str:
    """Returns how the grid writes a character that would break its line."""
    named = {0: "\\0", 9: "\\t", 10: "\\n", 13: "\\r", 92: "\\\\"}
    if code in named:
        return named[code]

    return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"


# Characters that would break a grid line or act on the terminal it is shown
# in: every control character (C0, DEL, C1 - ESC among them), the Unicode
# line and paragraph separators, and the bidirectional embeddings, overrides
# and isolates, which would reorder the rest of the line. A newline, carriage return, tab and NUL are
# written as the mariadb client writes them in its batch output, the others
# as \xNN or \uNNNN - and the backslash itself as \\, so that a value holding
# a backslash and an n still reads apart from one holding a newline.
_GRID_ESCAPES = {
    code: _escape_code(code)
    for code in [
        *range(0x20),
        *range(0x7F, 0xA0),
        0x5C,
        0x2028,
        0x2029,
        *range(0x202A, 0x202F),
        *range(0x2066, 0x206A),
    ]
}

# Characters a terminal draws in no cell of their own: combining marks (Mn,
# Me) and format characters (Cf) such as the zero width joiner and the
# variation selectors' kin.
_ZERO_WIDTH_CATEGORIES = ("Mn", "Me", "Cf")

# The f format is kept for a decimal point at most this many places from the
# first digit, as the server's my_gcvt does (MAX_DECPT_FOR_F_FORMAT, DBL_DIG).
_MAX_DECPT_FOR_F_FORMAT = 15


def _display_width(text: str) -> int:
    """Returns how many terminal cells a text takes up.

    A wide character - most of Chinese, Japanese and Korean - takes two, and
    a combining mark or format character none, so that a grid holding them
    still lines up.

    Args:
        text (str): The text to measure.

    Returns:
        The number of cells.
    """
    # Most cells are ASCII - numbers, dates, hex - and isascii() is a flag
    # check, which spares a large grid two lookups per character.
    if text.isascii():
        return len(text)

    return sum(
        0 if unicodedata.category(character) in _ZERO_WIDTH_CATEGORIES
        else 2 if unicodedata.east_asian_width(character) in "WF"
        else 1
        for character in text
    )


def _double_text(value: float) -> str:
    """Returns a FLOAT or DOUBLE value as the server writes it as text.

    The server's ``my_gcvt`` with its field width (FLOATING_POINT_BUFFER,
    room for every digit): the shortest digits that read back as the value,
    in fixed notation unless the decimal point is more than 15 places from
    them, then as ``1e16``, ``1.5e-20``. Python's shortest repr has the same
    digits; only where they go differs (``1e+16``, ``1e-05``, ``123456.0``).

    Args:
        value (float): The value, as the shell returned it.

    Returns:
        The text.
    """
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    mantissa, _, exponent = repr(abs(value)).partition("e")
    whole, _, fraction = mantissa.partition(".")
    whole = whole.lstrip("0")
    # Where the decimal point is, counted from the first significant digit:
    # after it for 123.4 (3), before it for 0.001 (-2).
    if whole:
        decpt = len(whole)
    else:
        decpt = len(fraction.lstrip("0")) - len(fraction)
    decpt += int(exponent or 0)
    digits = (whole + fraction).strip("0")

    if decpt > -_MAX_DECPT_FOR_F_FORMAT and (
        decpt <= _MAX_DECPT_FOR_F_FORMAT or len(digits) > decpt
    ):
        if decpt <= 0:
            return f"{sign}0.{'0' * -decpt}{digits}"
        if decpt < len(digits):
            return f"{sign}{digits[:decpt]}.{digits[decpt:]}"
        return f"{sign}{digits}{'0' * (decpt - len(digits))}"

    rest = f".{digits[1:]}" if len(digits) > 1 else ""
    return f"{sign}{digits[0]}{rest}e{decpt - 1}"


def _time_text(value, fractional_digits: int) -> str:
    """Returns a DATETIME, TIMESTAMP or TIME value as the server writes it.

    With as many digits after the seconds as the column has - DATETIME(3)
    writes 00:00:00.000 - and none for a column without them. A TIME that is
    no time of day - negative, or 24 hours or more, which a shell with that
    fix returns as a timedelta - is written as the server writes it too:
    -838:59:59, -00:30:00, 24:00:00.

    Args:
        value: The value, a datetime, a time or a timedelta.
        fractional_digits (int): The column's fractional seconds precision.

    Returns:
        The text.
    """
    if isinstance(value, datetime.timedelta):
        sign = "-" if value < datetime.timedelta(0) else ""
        microseconds = abs(value) // datetime.timedelta(microseconds=1)
        seconds, microsecond = divmod(microseconds, 1_000_000)
        minutes, second = divmod(seconds, 60)
        hours, minute = divmod(minutes, 60)
        text = f"{sign}{hours:02d}:{minute:02d}:{second:02d}"
    elif isinstance(value, datetime.datetime):
        text = value.isoformat(" ", "seconds")
        microsecond = value.microsecond
    else:
        text = value.isoformat("seconds")
        microsecond = value.microsecond
    if 0 < fractional_digits <= 6:
        text += "." + f"{microsecond:06d}"[:fractional_digits]
    elif fractional_digits > 6 and microsecond:
        # A precision no temporal column has - NOT_FIXED_DEC, from an
        # expression the server could not type exactly: keep every digit
        # rather than drop the fraction the value does have.
        text += "." + f"{microsecond:06d}"

    return text


# The fractional digits the server reports for a FLOAT or DOUBLE that has no
# fixed number of them (NOT_FIXED_DEC): written by my_gcvt, not my_fcvt.
_NOT_FIXED_DEC = 31


class _GridColumn(NamedTuple):
    """What a grid cell needs to know of its column."""

    kind: str
    length: int
    fractional_digits: int
    zerofill: bool
    numeric: bool

    @classmethod
    def of(cls, column) -> "_GridColumn":
        """Reads it off a column of ``result.get_columns()``."""
        flags = column.get_flags().split()
        return cls(
            column.get_type().data,
            column.get_length(),
            column.get_fractional_digits(),
            "ZEROFILL" in flags,
            "NUM" in flags,
        )


def _grid_cell(value, column: _GridColumn) -> str:
    """Returns a value as the mariadb client shows it in a grid.

    With ``--binary-as-hex``, as for a tool the hex is the only safe way to
    show bytes: binary values as 0x and upper-case hex, a BIT value as the
    bytes of its column, so BIT(16) shows 5 as 0x0005.

    Args:
        value: The value as the shell returned it.
        column (_GridColumn): What the cell needs of its column.

    Returns:
        The cell's text.
    """
    if value is None:
        return "NULL"
    if isinstance(value, (bytes, bytearray)):
        return "0x" + value.hex().upper()
    if column.kind == "BIT":
        size = max(1, (column.length + 7) // 8)
        return "0x" + value.to_bytes(size, "big").hex().upper()
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (datetime.datetime, datetime.time, datetime.timedelta)):
        return _time_text(value, column.fractional_digits)
    if isinstance(value, float):
        # A FLOAT(M,D) or DOUBLE(M,D) - or ROUND(x, D) - is written with
        # exactly D digits after the point, 1.50 and not 1.5.
        if 0 < column.fractional_digits < _NOT_FIXED_DEC:
            text = f"{value:.{column.fractional_digits}f}"
        else:
            text = _double_text(value)
    else:
        text = str(value).translate(_GRID_ESCAPES)
    if column.zerofill:
        # The server pads a ZEROFILL column - an integer, DECIMAL, FLOAT or
        # DOUBLE - to its display width, and the shell's value has lost the
        # zeros.
        text = text.zfill(column.length)

    return text


def _text_grid(columns: list, rows: list, align_right: list) -> str:
    """Draws a result set as the grid the mariadb client prints.

    Numeric columns are right aligned and every other one left aligned, as
    the client does, by the NUM flag the server sets on a numeric column.
    A result set without rows still shows its header.

    Args:
        columns (list): The column labels, as the server sent them.
        rows (list): The rows, each a list of cell texts.
        align_right (list): Which columns are right aligned.

    Returns:
        The grid, its lines joined by newlines.
    """
    # Each cell with its width, measured once for the column widths and the
    # padding both. A label is escaped as a value is: an alias can hold a
    # newline too.
    header = []
    for label in columns:
        text = label.translate(_GRID_ESCAPES)
        header.append((text, _display_width(text)))
    widths = [text_width for _, text_width in header]
    cells = []
    for row in rows:
        measured = []
        for index, text in enumerate(row):
            text_width = _display_width(text)
            widths[index] = max(widths[index], text_width)
            measured.append((text, text_width))
        cells.append(measured)

    def line(texts, right_aligned):
        padded = []
        for (text, text_width), width, right in zip(texts, widths, right_aligned):
            padding = " " * (width - text_width)
            padded.append(padding + text if right else text + padding)

        return "| " + " | ".join(padded) + " |"

    border = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    lines = [border, line(header, [False] * len(columns)), border]
    lines.extend(line(row, align_right) for row in cells)
    if cells:
        lines.append(border)

    return "\n".join(lines)


def _shape_result(
    result,
    limited: bool,
    limit: Optional[int],
    output_format: str,
    column_metadata: bool,
    **serialize_args,
) -> dict:
    """Serializes a statement's result, cut to its page, in the format asked for.

    For table, each result set's columns and rows are replaced by the grid
    (table) and the number of rows in it (row_count). The grid is drawn after
    the page is cut, so the row fetched to tell whether there is more is
    never in it.

    Args:
        result: The result object returned by ``session.run_sql``.
        limited (bool): Whether the statement ran with the paging limit.
        limit (int): The rows asked for, when limited.
        output_format (str): json or table.
        column_metadata (bool): Whether each result set reports its columns'
            metadata too.
        **serialize_args: The rest of ``_serialize_result``'s arguments.

    Returns:
        The serialized result.
    """
    table = output_format == "table"
    serialized = _serialize_result(
        result, column_metadata=column_metadata, grid=table, **serialize_args
    )
    if limited:
        serialized = _page_result(serialized, limit)
    if table:
        for result_set in serialized["result_sets"]:
            rows = result_set.pop("rows")
            result_set["table"] = _text_grid(
                result_set.pop("columns"), rows, result_set.pop("align_right")
            )
            result_set["row_count"] = len(rows)

    return serialized


def read_sql_input(
    user, text, file_path, source_dir, text_name: str, inline_name: str
) -> tuple:
    """Returns the SQL a tool was given, inline or by file, and its folder.

    Exactly one of text and file_path; a file_path must be allowed, and its
    own folder is where its SOURCE paths are taken from. source_dir is that
    folder for inline text: allowed, a folder, and refused with a file.

    Line breaks come back as "\\n" whichever way the SQL came: a file read
    in text mode is so already, and inline text is made so - "\\r\\n" and
    a lone "\\r" alike, as msm, the language server and editors count a
    line - so that a SOURCE directive is found wherever it starts a line.

    Args:
        user: The calling user, in multi-tenant mode.
        text (str): The SQL given inline, or None.
        file_path (str): The file it is in instead, or None.
        source_dir (str): The folder of inline SQL, or None.
        text_name (str): The tool's argument for inline SQL, for errors.
        inline_name (str): What to call inline SQL in an error.

    Returns:
        The SQL, the folder its relative SOURCE paths are taken from (or
        None), and what to call it in an error: the file, or inline_name.

    Raises:
        ToolError: For input that is missing, doubled or not allowed.
    """
    if (text is None) == (file_path is None):
        raise tool_error(f"Provide exactly one of '{text_name}' or 'file_path'.")
    if file_path is not None:
        if source_dir is not None:
            raise tool_error(
                f"'source_dir' goes with '{text_name}': the SOURCE paths of a "
                "file are relative to the file's own folder."
            )
        refusal = general.path_refusal(file_path, user)
        if refusal is not None:
            raise tool_error(refusal)
        with open(file_path, "r", encoding="utf-8") as script_file:
            text = script_file.read()
        # As msm takes them relative to development/.
        return text, os.path.dirname(os.path.abspath(file_path)), file_path

    text = text.replace("\r\n", "\n").replace("\r", "\n")

    if source_dir is not None:
        refusal = general.path_refusal(source_dir, user)
        if refusal is not None:
            raise tool_error(refusal)
        if not os.path.isdir(source_dir):
            raise tool_error(f"'source_dir' {source_dir!r} is no folder.")
        source_dir = os.path.abspath(source_dir)
    return text, source_dir, inline_name


def allowed_include(path: str, user) -> str:
    """Resolves a file a SOURCE directive names, if the caller may read it.

    Symlinks and ``..`` are resolved first, and the result checked with the
    same rule as file_path.

    Args:
        path (str): The file, as the directive's path resolves.
        user: The calling user, in multi-tenant mode.

    Returns:
        The resolved path - the one to read.

    Raises:
        ValueError: For a path that may not be read.
    """
    resolved = os.path.realpath(path)
    refusal = general.path_refusal(resolved, user)
    if refusal is not None:
        raise ValueError(refusal)
    return resolved


def _read_allowed_include(path: str, user) -> tuple:
    """Reads a file a SOURCE directive names, if the caller may read it.

    Resolved - symlinks too - and checked with the same rule as file_path;
    the resolved path is the one read, so a link swapped in after the check
    is not followed.

    Args:
        path (str): The file, as the directive's path resolves.
        user: The calling user, in multi-tenant mode.

    Returns:
        The resolved path and the file's content.

    Raises:
        ValueError: For a path that cannot or may not be read.
    """
    resolved = allowed_include(path, user)
    if not os.path.isfile(resolved):
        raise ValueError(f"`{resolved}` is not a file that exists.")
    with open(resolved, "r", encoding="utf-8") as include_file:
        return resolved, include_file.read()


def expand_sources(
    script: str, base_dir: Optional[str], where: str, user,
    consequence: str = "Nothing was run.",
):
    """Expands the MSM SOURCE directives of a script, before anything runs.

    msm_plugin's implementation (msm_plugin.lib.source), so a script runs
    with what prepare_release would put in its place. Every directive is
    resolved, checked and read here, and a nested SOURCE - which msm would
    leave in place, to fail halfway through the script - is refused.

    Args:
        script (str): The script as given.
        base_dir (str): The folder relative paths are taken from, or None.
        where (str): What to call the script in an error: "the script" or
            the file it was read from.
        user: The calling user, in multi-tenant mode.
        consequence (str): What a refusal ends on: what did not happen.

    Returns:
        The expanded script and its segments, or None for a script without
        a directive.

    Raises:
        ToolError: For a directive that cannot be expanded, naming its line
            and its file.
    """
    try:
        from msm_plugin.lib import source
    except ImportError:
        if re.search(r"^[ \t]*SOURCE\s", script, re.MULTILINE):
            raise tool_error(
                f"{where} holds a SOURCE directive, and expanding one needs "
                f"msm_plugin, which this shell does not have. {consequence}"
            ) from None
        return None

    if not source.contains_source_directive(script):
        return None
    try:
        return source.expand_source_directives(
            script,
            base_dir,
            lambda path: _read_allowed_include(path, user),
            allow_nested=False,
        )
    except source.SourceError as error:
        raise tool_error(
            f"SOURCE '{error.path}' on line {error.line} of {where}: "
            f"{error.reason} {consequence}"
        ) from None


def _piece_starts(text: str, pieces: list) -> list:
    """Returns where each piece the splitter returned starts in the text.

    A piece is a stretch of the text as written, so each is found after the
    one before it.

    Args:
        text (str): The text that was split.
        pieces (list): Its pieces, in order.

    Returns:
        One offset per piece.
    """
    starts = []
    position = 0
    for piece in pieces:
        found = text.find(piece, position)
        start = found if found >= 0 else position
        starts.append(start)
        position = start + len(piece)

    return starts


def _place_statements(
    script: str, written: list, expansion: tuple, statements: list
) -> list:
    """Says where each statement of an expanded script was written.

    Its statement_index is the one of the caller's own script - the text
    before expansion, as a caller that split it for itself numbers it - so
    every statement a SOURCE directive brought in has the directive's index.
    One that starts in an included file also says which file and line.

    Args:
        script (str): The script as given.
        written (list): Its non-empty pieces, split as the expanded one was.
        expansion (tuple): The expanded script and its segments.
        statements (list): The non-empty pieces of the expanded script.

    Returns:
        One (statement_index, source) per statement, source being None or a
        dict with file and line.
    """
    from msm_plugin.lib import source

    expanded, segments = expansion
    written_starts = _piece_starts(script, written)
    places = []
    for start in _piece_starts(expanded, statements):
        origin, file, line, _ = source.locate(expanded, segments, start)
        index = max(0, bisect.bisect_right(written_starts, origin) - 1)
        places.append((index, {"file": file, "line": line} if file else None))

    return places


def _check_paging(limit: Optional[int], offset: Optional[int] = None) -> None:
    """Refuses a limit or offset that is not a whole number of rows.

    Args:
        limit (int): The limit asked for, or None.
        offset (int): The offset asked for, or None.

    Raises:
        ToolError: If either is not a non-negative integer, or there is
            an offset without a limit.
    """
    for name, value in (("limit", limit), ("offset", offset)):
        # bool is an int to Python and a JSON true is no row count.
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise tool_error(
                f"'{name}' must be a non-negative integer, not {value!r}."
            )
    if offset is not None and limit is None:
        raise tool_error("An 'offset' needs a 'limit' to go with it.")


def _check_page_limit(limit: Optional[int], offset: int) -> None:
    """Refuses paging a listing can not go by: see _check_paging(), and a
    limit of 0, as a page of none never ends a "short page is the last"
    loop."""
    # An offset of 0 is the default, not an offset asked for.
    _check_paging(limit, offset or None)
    if limit == 0:
        raise tool_error("'limit' must be at least 1, not 0.")


def _query_rows(session, sql: str, params: Optional[list] = None) -> list:
    """Runs a query and returns just its rows.

    Args:
        session: The open shell session to run the query on.
        sql: The query to run.
        params: The parameters to bind to the ? placeholders, in order.

    Returns:
        A list with one dict per row, empty when the query matched nothing.
    """
    result = session.run_sql(sql, params if params is not None else [])

    result_sets = _serialize_result(result)["result_sets"]

    return result_sets[0]["rows"] if result_sets else []


def _union_rows(session, lookups: list, order: str = "") -> list:
    """Runs lookups that return the same columns as one UNION ALL query.

    One round trip instead of one per lookup. Each lookup keeps its own WHERE,
    so each still names its tables by equality.

    Args:
        session: The open shell session to run the query on.
        lookups: (sql, params) pairs, the sql without an ORDER BY.
        order: The ORDER BY columns of the whole result, by their aliases;
            "" for none.

    Returns:
        The rows of all lookups, empty when there are none.
    """
    if not lookups:
        return []

    return _query_rows(
        session,
        " UNION ALL ".join(sql for sql, _ in lookups)
        + (f" ORDER BY {order}" if order else ""),
        [param for _, params in lookups for param in params],
    )


def _name_key(*names: str) -> tuple:
    """The key two information_schema names are equal under.

    The information_schema compares names with utf8mb3_general_ci, so the joins
    done in Python ignore case as the joins in SQL did.
    """
    return tuple(name.casefold() for name in names)


def _name_max(names) -> Optional[str]:
    """MAX() over names as the information_schema orders them; NULLs ignored."""
    names = [name for name in names if name is not None]

    return max(names, key=str.casefold) if names else None


def _table_relations(session, schema_name: str, table_name: str) -> tuple:
    """Looks up a table's constraints and its foreign key relationships.

    Every query names its tables by equality (see _USER_SCHEMAS_SQL above), so
    the server opens this table and the tables whose foreign keys point at it,
    plus, to find those, every table of the user schemas once: one key lookup
    per schema, never one per row as a join would.

    Args:
        session: The open shell session to run the queries on.
        schema_name: The table's schema.
        table_name: The table's name.

    Returns:
        The constraints and the references, as _assemble_constraints() and
        _assemble_references() build them.
    """
    schemas = [row["name"] for row in _query_rows(session, _USER_SCHEMAS_SQL)]
    # A table in a schema the list leaves out, mysql say, may still reference
    # itself or be referenced from its own schema.
    if _name_key(schema_name) not in {_name_key(schema) for schema in schemas}:
        schemas.append(schema_name)
    key_rows = _union_rows(
        session,
        [(_TABLE_KEY_COLUMNS_SQL, [schema_name, table_name])]
        + [
            (_INCOMING_KEY_COLUMNS_SQL, [schema, schema_name, table_name])
            for schema in schemas
        ],
    )
    own = [row for row in key_rows if row["side"] == "own"]
    incoming = [row for row in key_rows if row["side"] == "incoming"]

    # The other tables whose foreign keys point at this one: a self-reference
    # is in own already.
    referencing = {_name_key(schema_name, table_name): None}
    for row in incoming:
        referencing.setdefault(
            _name_key(row["table_schema"], row["table_name"]),
            [row["table_schema"], row["table_name"]],
        )
    others = [names for names in referencing.values() if names is not None]
    column_rows = _union_rows(
        session,
        [(_TABLE_COLUMN_KEYS_SQL, names) for names in [[schema_name, table_name]] + others],
    )
    referencing_keys = own + _union_rows(
        session, [(_TABLE_KEY_COLUMNS_SQL, names) for names in others]
    )
    constraint_rows = _query_rows(
        session, _TABLE_CONSTRAINTS_SQL, [schema_name, table_name]
    )

    return (
        _assemble_constraints(constraint_rows, own),
        _assemble_references(own, incoming, column_rows, referencing_keys),
    )


def _assemble_constraints(constraint_rows: list, key_rows: list) -> list:
    """A table's constraints, one entry per constrained column.

    A constraint without key columns, a CHECK, gets one entry with no column.
    The entries are in constraint name order, each constraint's columns in key
    order.

    Args:
        constraint_rows: _TABLE_CONSTRAINTS_SQL's rows for the table.
        key_rows: _TABLE_KEY_COLUMNS_SQL's rows for the same table.

    Returns:
        Dicts with constraint_name, constraint_type and column_name.
    """
    columns = {
        _name_key(group[0]["constraint_name"]): group
        for group in _group_rows(key_rows, lambda row: _name_key(row["constraint_name"]))
    }
    entries = []
    for constraint in constraint_rows:
        name = constraint["constraint_name"]
        for row in columns.get(_name_key(name)) or [{"column_name": None}]:
            entries.append(
                {
                    "constraint_name": name,
                    "constraint_type": constraint["constraint_type"],
                    "column_name": row["column_name"],
                }
            )

    return entries


def _group_rows(rows: list, key) -> list:
    """Groups rows by key, keeping first-seen order, each group in key order."""
    groups = {}
    for row in rows:
        groups.setdefault(key(row), []).append(row)

    return [
        sorted(group, key=lambda row: row["position"]) for group in groups.values()
    ]


def _assemble_references(
    own: list, incoming: list, column_rows: list, referencing_keys: list
) -> list:
    """A table's foreign key relationships, in both directions.

    The references pointing from the table to other tables are n:1. Those
    pointing from other tables to it are 1:1 when the referencing table's
    primary key, with each column that is itself a foreign key column read as
    the column it references, lies within this table's primary key, and 1:n
    otherwise. An incoming reference is left out when either table has no
    primary key.

    A reference's columns are in the order the FOREIGN KEY lists them, not the
    order of the table: for FOREIGN KEY (b, a) REFERENCES parent (x, y) the
    table's order would read "a, b" and map a->y, b->x, which gives the key
    back inside out.

    Args:
        own: _TABLE_KEY_COLUMNS_SQL's rows for the table.
        incoming: _INCOMING_KEY_COLUMNS_SQL's rows for the table, from every
            schema.
        column_rows: _TABLE_COLUMN_KEYS_SQL's rows for the table and for every
            table in incoming.
        referencing_keys: _TABLE_KEY_COLUMNS_SQL's rows for every table in
            incoming, this one included.

    Returns:
        One dict per foreign key, ordered by position: position (the place of
        its last column in the table, plus 100 for an outgoing and 1000 for an
        incoming one), name (the table at the other end), ref_column_names,
        reference_mapping, and the table_schema and table_name of the table
        referenced.
    """
    tables = {}
    for row in column_rows:
        table = tables.setdefault(
            _name_key(row["table_schema"], row["table_name"]),
            {
                "schema": row["table_schema"],
                "table": row["table_name"],
                "positions": {},
                "primary": [],
            },
        )
        if row["is_primary"]:
            table["primary"].append(row["column_name"])
        table["positions"][_name_key(row["column_name"])] = row["position"]

    def in_table(group: list) -> tuple:
        """The table a group's rows belong to, and the rows of its columns.

        Only the columns COLUMNS shows count, as with the inner join to COLUMNS
        the old query made: a user may see a key column there without seeing
        the column itself.
        """
        table = tables.get(
            _name_key(group[0]["table_schema"], group[0]["table_name"])
        )
        if table is None:
            return None, []

        return table, [
            row
            for row in group
            if _name_key(row["column_name"]) in table["positions"]
        ]

    def position(table: dict, rows: list) -> int:
        return max(table["positions"][_name_key(row["column_name"])] for row in rows)

    # The rows of one foreign key share its name and the table it references.
    def constraint(row: dict) -> str:
        return f"{row['constraint_schema']}.{row['constraint_name']}"

    references = []
    for group in _group_rows(
        [row for row in own if row["referenced_table"] is not None],
        lambda row: _name_key(row["constraint_name"]),
    ):
        table, rows = in_table(group)
        if not rows:
            continue
        referenced_table = rows[0]["referenced_table"]
        references.append(
            {
                "position": position(table, rows) + 100,
                "name": referenced_table,
                "ref_column_names": ", ".join(row["column_name"] for row in rows),
                "reference_mapping": {
                    "kind": "n:1",
                    "constraint": constraint(rows[0]),
                    "to_many": False,
                    "referenced_schema": rows[0]["referenced_schema"],
                    "referenced_table": referenced_table,
                    "column_mapping": [
                        {"base": row["column_name"], "ref": row["referenced_column"]}
                        for row in rows
                    ],
                },
                "table_schema": table["schema"],
                "table_name": table["table"],
            }
        )

    # Each primary key column of a referencing table, as the column it points
    # at when it is a foreign key column itself.
    key_columns = {}
    for row in referencing_keys:
        key_columns.setdefault(
            _name_key(row["table_schema"], row["table_name"], row["column_name"]),
            [],
        ).append(row)

    def primary_key(table: dict) -> list:
        entries = []
        for column in table["primary"]:
            rows = key_columns.get(
                _name_key(table["schema"], table["table"], column), []
            )
            if not rows:
                continue
            referenced = [
                _name_max(row[field] for row in rows)
                for field in (
                    "referenced_schema",
                    "referenced_table",
                    "referenced_column",
                )
            ]
            entries.append(
                ".".join(referenced)
                if None not in referenced
                else f"{table['schema']}.{table['table']}.{column}"
            )

        return entries

    # Every incoming row points at this table; none counts if it has no
    # primary key.
    target = incoming and tables.get(
        _name_key(incoming[0]["referenced_schema"], incoming[0]["referenced_table"])
    )
    target_key = {
        f"{target['schema']}.{target['table']}.{column}"
        for column in (target["primary"] if target else [])
    }
    for group in _group_rows(
        incoming if target_key else [],
        lambda row: _name_key(
            row["constraint_name"], row["table_schema"], row["table_name"]
        ),
    ):
        source, rows = in_table(group)
        if not rows:
            continue
        source_key = primary_key(source)
        if not source_key:
            continue
        one_to_one = set(source_key) <= target_key
        references.append(
            {
                "position": position(source, rows) + 1000,
                "name": source["table"],
                "ref_column_names": ", ".join(row["column_name"] for row in rows),
                "reference_mapping": {
                    "kind": "1:1" if one_to_one else "1:n",
                    "constraint": constraint(rows[0]),
                    "to_many": not one_to_one,
                    "referenced_schema": source["schema"],
                    "referenced_table": source["table"],
                    "column_mapping": [
                        {"base": row["referenced_column"], "ref": row["column_name"]}
                        for row in rows
                    ],
                },
                "table_schema": rows[0]["referenced_schema"],
                "table_name": rows[0]["referenced_table"],
            }
        )

    return sorted(references, key=lambda reference: reference["position"])


def _schema_lookup(
    session, sql: str, order: str, schema_name: str, table_names: Optional[list]
) -> list:
    """Runs one of the _SCHEMA_*_SQL lookups, sorted by its order.

    Args:
        session: The open shell session to run the query on.
        sql: The lookup.
        order: Its ORDER BY columns.
        schema_name: The schema to look in.
        table_names: Look up just these tables, one UNION ALL branch each so
            the server opens only them; None for every table of the schema.

    Returns:
        The rows found.
    """
    if table_names is None:
        return _union_rows(session, [(sql, [schema_name])], order)

    return _union_rows(
        session,
        [(f"{sql} AND TABLE_NAME = ?", [schema_name, name]) for name in table_names],
        order,
    )


def _schema_columns(
    session,
    schema_name: str,
    object_names: Optional[list],
    limit: Optional[int],
    offset: int,
) -> dict:
    """Describes the tables and views of a schema, as db.get_schema_columns.

    Three queries, each naming the schema by equality (see _SCHEMA_OBJECTS_SQL
    above). For a few of its objects, a page or the ones named, the columns
    and keys are looked up table by table, so the server opens just those
    tables; for most or all of them, schema by schema. The rows are matched up
    in Python, ignoring case as the information_schema compares names.

    Args:
        session: The open shell session to run the queries on.
        schema_name: The schema to describe.
        object_names: Only these tables and views, or None for all of them.
        limit: The most objects to describe, None for all.
        offset: The objects to skip first.

    Returns:
        The schema's name (schema) and its objects (objects), plus
        has_more_pages when a limit was given.
    """
    every_object = _query_rows(session, _SCHEMA_OBJECTS_SQL, [schema_name])
    objects = every_object
    if object_names is not None:
        wanted = {_name_key(name) for name in object_names}
        objects = [entry for entry in objects if _name_key(entry["name"]) in wanted]

    result = {"schema": schema_name}
    if limit is not None:
        result["has_more_pages"] = len(objects) > offset + limit
        objects = objects[offset : offset + limit]
    if not objects:
        # Nothing to look up.
        return {**result, "objects": []}

    table_names = (
        [entry["name"] for entry in objects]
        if len(objects) < len(every_object) and len(objects) <= _TABLE_LOOKUPS_MAX
        else None
    )

    # The objects by their exact name, and by their name ignoring case where
    # that is unambiguous: a server with case-sensitive table names may hold
    # both `T` and `t` in one schema, which must stay two objects. Ambiguity is
    # judged over the whole schema, not just the objects described: a page may
    # hold `T` but not `t`, whose rows the whole-schema lookup still returns.
    name_counts = {}
    for entry in every_object:
        name = _name_key(entry["name"])
        name_counts[name] = name_counts.get(name, 0) + 1
    described = {}
    folded = {}
    for entry in objects:
        entry = dict(entry)
        entry["columns"] = []
        if entry["type"] == "table":
            entry["keys"] = []
            entry["foreign_keys"] = []
        described[entry["name"]] = entry
        name = _name_key(entry["name"])
        if name_counts.get(name, 0) == 1:
            folded[name] = entry

    def described_as(table_name: str) -> Optional[dict]:
        entry = described.get(table_name)

        return entry if entry is not None else folded.get(_name_key(table_name))

    for row in _schema_lookup(
        session, _SCHEMA_COLUMNS_SQL, _SCHEMA_COLUMNS_ORDER, schema_name, table_names
    ):
        entry = described_as(row.pop("table_name"))
        if entry is not None:
            del row["position"]
            entry["columns"].append(row)

    # One group per key, in the order the rows come: by table, then by name.
    # The rows of one key carry its table's and its own name exactly alike.
    for rows in _group_rows(
        _schema_lookup(
            session,
            _SCHEMA_KEY_COLUMNS_SQL,
            _SCHEMA_KEY_COLUMNS_ORDER,
            schema_name,
            table_names,
        ),
        lambda row: (
            row["table_name"],
            row["constraint_name"],
            row["referenced_table"] is None,
        ),
    ):
        key = rows[0]
        entry = described_as(key["table_name"])
        if entry is None or entry["type"] != "table":
            continue
        columns = [row["column_name"] for row in rows]
        if key["referenced_table"] is None:
            entry["keys"].append(
                {
                    "name": key["constraint_name"],
                    "type": "PRIMARY KEY"
                    if key["constraint_name"] == "PRIMARY"
                    else "UNIQUE",
                    "columns": columns,
                }
            )
        else:
            entry["foreign_keys"].append(
                {
                    "name": key["constraint_name"],
                    "columns": columns,
                    "referenced_schema": key["referenced_schema"],
                    "referenced_table": key["referenced_table"],
                    "referenced_columns": [row["referenced_column"] for row in rows],
                }
            )

    for entry in described.values():
        if entry["type"] == "table":
            # The primary key first, the unique keys after it by name.
            entry["keys"].sort(key=lambda key: key["type"] != "PRIMARY KEY")

    result["objects"] = list(described.values())

    return result


# The LIKE escape character of a name prefix. Not a backslash: under the
# NO_BACKSLASH_ESCAPES sql_mode the literal '\\' would be two characters.
_PREFIX_ESCAPE = "!"


def _like_prefix(text: str) -> str:
    """A LIKE pattern matching names that start with the text as written:
    its %, _ and escape characters taken literally."""
    for character in (_PREFIX_ESCAPE, "%", "_"):
        text = text.replace(character, _PREFIX_ESCAPE + character)
    return text + "%"


def _paged_listing(
    sql: str,
    params: list,
    sort_columns: tuple[str, ...],
    limit: Optional[int],
    offset: int,
    condition: str = "",
    name_prefix: Optional[str] = None,
    tie_break: tuple[str, ...] = (),
    names: Optional[list] = None,
) -> tuple[str, list]:
    """A listing query, filtered and cut to one page when asked to.

    The listing's own query is kept as it is and wrapped in a derived table,
    so a filter on one of its computed columns applies before the LIMIT. A
    derived table's ORDER BY is not kept, so the wrapper sorts again, by the
    listing's sort columns and then by the name's bytes: names that differ
    only in case compare equal in the server's collation, and pages must not
    overlap or skip a row. Without a limit and a filter the query goes out
    unchanged.

    A name prefix is matched with LIKE on LOWER() of both sides, so it ignores
    case whatever the column's collation and lower_case_table_names; its %
    and _ are taken literally.

    Args:
        sql: The listing query.
        params: Its parameters.
        sort_columns: The listing's ORDER BY columns, the name last.
        limit: The page size, None for every row.
        offset: The rows to skip, 0 or more.
        condition: A condition on the derived table's columns (alias
            `listing`), or "".
        name_prefix: Keep only names starting with this text; None or ""
            for all.
        tie_break: The columns that order rows whose names have the same
            bytes, after them.
        names: Keep only these names, ignoring case; None or [] for all.

    Returns:
        The query and its parameters.
    """
    _check_page_limit(limit, offset)
    if name_prefix is not None and not isinstance(name_prefix, str):
        raise tool_error(f"'name_prefix' must be text, not {name_prefix!r}.")

    columns = [f"listing.{column}" for column in sort_columns]
    name = columns[-1]
    conditions = [condition] if condition else []
    params = list(params)
    if name_prefix:
        conditions.append(f"LOWER({name}) LIKE LOWER(?) ESCAPE '{_PREFIX_ESCAPE}'")
        params.append(_like_prefix(name_prefix))
    if names:
        conditions.append(f"LOWER({name}) IN ({', '.join(['LOWER(?)'] * len(names))})")
        params.extend(names)
    if limit is None and not conditions:
        return sql, params

    where = f"WHERE {' AND '.join(conditions)} " if conditions else ""
    order = [*columns, f"CAST({name} AS BINARY)", *(f"listing.{column}" for column in tie_break)]
    paged = f"SELECT * FROM ({sql}) AS listing {where}ORDER BY {', '.join(order)}"
    if limit is None:
        return paged, params
    return paged + " LIMIT ? OFFSET ?", params + [limit, offset]


def _normalize_object_type(object_type: str, also: str = "") -> str:
    """Validates a database object type and normalizes it to lower case.

    Args:
        object_type (str): The object type to check, matched case-insensitively.
        also (str): What the refusal adds to the supported types, such as
            " or all".

    Returns:
        The normalized object type.
    """
    normalized = object_type.strip().lower()
    if normalized not in _OBJECT_TYPES:
        raise tool_error(
            f"'{object_type}' is not a supported object type. Supported "
            f"types are: {', '.join(_OBJECT_TYPES)}{also}."
        )

    return normalized


def _listing_object_types(object_type) -> tuple[list, bool]:
    """The object types db.list_objects is asked for.

    Args:
        object_type: One type, "all", or a list of types (the SDK has
            checked it is a text or a list of texts).

    Returns:
        The types in _OBJECT_TYPES order, without repeats, and whether the
        rows carry their type: for "all" or a list, not for one type.
    """
    entries = [object_type] if isinstance(object_type, str) else object_type
    if not entries:
        raise tool_error("'object_type' must be an object type, \"all\" or a non-empty list of them.")

    wanted = set()
    for entry in entries:
        if entry.strip().lower() == "all":
            wanted.update(_OBJECT_TYPES)
        else:
            wanted.add(_normalize_object_type(entry, " or all"))
    typed = not isinstance(object_type, str) or object_type.strip().lower() == "all"
    return [name for name in _OBJECT_TYPES if name in wanted], typed


def _sequence_types(session, schema_name: str, rows: list) -> dict:
    """The value data types of the sequences among listed objects, by name;
    empty when there are none or the server does not report them."""
    names = [row["name"] for row in rows if row["type"] == "sequence"]
    if not names:
        return {}
    sql = _SEQUENCE_TYPES_SQL.format(names=", ".join(["?"] * len(names)))
    try:
        found = _query_rows(session, sql, [schema_name, *names])
    except Exception as error:
        if getattr(error, "code", None) != _ER_UNKNOWN_TABLE:
            raise
        return {}
    return {row["name"]: row["datatype"] for row in found}


def _object_row(row: dict, typed: bool, sequence_types: dict) -> dict:
    """A listed object with the columns its type has: its name, its type when
    asked for, the comment of a table or view, the data type of a sequence
    where the server reports it."""
    shaped = {"name": row["name"]}
    if typed:
        shaped["type"] = row["type"]
    if row["type"] in _COMMENTED_TYPES:
        shaped["comment"] = row["comment"]
    elif row["type"] == "sequence" and row["name"] in sequence_types:
        shaped["datatype"] = sequence_types[row["name"]]
    return shaped


def _drop_connections_on(uri: str, kind: str, mcp_user_id=None) -> int:
    """Ends every open connection that was opened on one configured connection.

    Called when that connection is deleted, so that deleting it takes effect at
    once rather than at the next time a session happens to be reopened. Without
    this a UUID handed out before the deletion goes on working for as long as
    its session lives - which for a connection in steady use is until it reaches
    CONNECTION_MAX_LIFETIME.

    Args:
        uri (str): The configured connection URI, as it is stored.
        kind (str): The connection list it was stored in.
        mcp_user_id: The user it was stored for, or None for the generic
            group: the same URI in another user's group is another connection.

    Returns:
        How many open connections were dropped.
    """
    with _sessions_lock:
        connection_ids = [
            connection_id
            for connection_id, connection in _sessions.items()
            if connection.uri == uri
            and connection.kind == kind
            and connection.mcp_user_id == mcp_user_id
        ]

    for connection_id in connection_ids:
        _drop_connection(
            connection_id, f"its connection '{uri}' ({kind}) was deleted"
        )

    return len(connection_ids)


def drop_connections_of_inactive_users(active_user_ids) -> int:
    """Ends every open connection of a user who is no longer active.

    Called by the server whenever it notices that the users changed (see
    :class:`mcp_plugin.lib.auth.UserDirectory`): a user removed or disabled
    with ``mcp.setup`` is refused from their next request on, and this is what
    also releases the database connections they still held, rather than leaving
    them to the idle timeout. Connections that belong to no user - a
    single-tenant server's - are never touched.

    Args:
        active_user_ids: The ids of the users who exist and are not disabled.

    Returns:
        How many open connections were dropped.
    """
    active = set(active_user_ids)
    with _sessions_lock:
        connection_ids = [
            connection_id
            for connection_id, connection in _sessions.items()
            if connection.mcp_user_id is not None
            and connection.mcp_user_id not in active
        ]

    for connection_id in connection_ids:
        _drop_connection(connection_id, "its user was removed or disabled")

    return len(connection_ids)


def drop_connections_of_grant(grant_id) -> int:
    """Ends every open connection made from one grant's login connection.

    Called when the grant ends - revoked, expired, its client removed - which is
    also when its password is deleted, so the connections it opened go with it.

    Args:
        grant_id (str): The grant.

    Returns:
        How many open connections were dropped.
    """
    with _sessions_lock:
        connection_ids = [
            connection_id
            for connection_id, connection in _sessions.items()
            if connection.grant_id == grant_id
        ]

    for connection_id in connection_ids:
        _drop_connection(connection_id, "the sign-in it came from ended")

    return len(connection_ids)


def _login_connection(principal):
    """Returns the URI of the login connection a principal's grant holds.

    Args:
        principal: The :class:`mcp_plugin.lib.general.Principal`, or None.

    Returns:
        The URI, or None when the principal did not sign in to this server's
        own authorization server, or the grant has ended.
    """
    if principal is None or not principal.grant_id:
        return None

    from mcp_plugin.lib import oauth_builtin

    # The URI alone, from the cached grant: the password is read from the
    # secret store only when the session is opened.
    return oauth_builtin.login_connection_uri(principal.mcp_user_id, principal.grant_id)


def _register_connection_management_tools(tool) -> None:
    """Registers the connection tools a server started with ``--gui`` serves.

    Only in GUI mode, which is what makes the connection list writable at all:
    everywhere else it is curated with ``mcp.setup``, deliberately out of reach
    of the clients that use it, so that a client cannot give itself credentials
    for a server nobody configured. The extension is not such a client - it is
    the user interface the user is entering those credentials into (see
    :func:`mcp_plugin.lib.general.set_gui_mode`).

    ``db.test_connection`` is here for the same reason and not only for
    symmetry: it opens a session to whatever host and credentials it is handed,
    which is an outbound connection primitive that has nothing to do with the
    configured connections. Given to an autonomous client it would be a way to
    try passwords against any reachable server, so it exists only where the
    client is the user's own editor.

    These tools take the connection list to work on as a ``kind``, because the
    extension works with both: the shared ``mcp`` list, which every MCP client
    sees and ``mcp.setup`` curates, and the ``gui`` list, which is the
    extension's own. It defaults to ``mcp``, so a call that does not say means
    the same list every other caller means.

    Args:
        tool: The registrar decorator factory to register with.

    Returns:
        None
    """

    @tool(name="db.list_connections", read_only=True)
    def list_connections(kind: str = config.DEFAULT_CONNECTION_KIND) -> list:
        """Lists the configured database connections of one kind.

        Args:
            kind: Which list of connections to return. "mcp" (the default) is
                the shared list that mcp.setup curates and every MCP client can
                open; "gui" is the list the MariaDB VS Code extension manages
                for itself with db.add_connection and db.delete_connection;
                "all" returns both in one call, the "mcp" list first.

        Returns:
            One entry per connection, each an object with the connection
            "uri" - which can be passed to db.connect - the "path" of the
            folder it is filed in ("/" for the top level, for example
            "/Sandboxes/note_app" for a nested folder), the "kind" of the
            list it is in, "mcp" or "gui", and the "caption" and "color" to
            show it with, each "" for none.
        """
        return config.list_connections_with_details(kind)

    @tool(name="db.add_connection")
    def add_connection(
        uri: str,
        password: str = "",
        kind: str = config.DEFAULT_CONNECTION_KIND,
        verify: bool = True,
        path: str = None,
        caption: str = None,
        color: str = None,
    ) -> str:
        """Stores a database connection and its password.

        The password goes into the operating system's secret store rather than
        into any file, and the URI is stored normalized, which is the spelling
        db.list_connections then reports.

        Storing a connection that is already in that list updates its password
        rather than failing, so this is safe to call again.

        Args:
            uri: The connection URI to store, for example
                mariadb://user@host:3306. A URI with no scheme is stored as
                mariadb://, which requires TLS and verifies the server
                certificate like the mariadb client; give mysql:// for a
                MySQL server, whose self-signed certificate a mariadb://
                connection cannot verify, and mariadb+ssh:// to reach the
                server through an SSH tunnel. It
                must NOT carry a password - normalization strips one, so it
                would be stored without a password at all; pass it as the
                password argument instead.
            password: The password to store. An empty string is stored as an
                empty password, which is what a server with no password for
                that account wants.
            kind: Which list to store it in. "mcp" (the default) is the shared
                list that every MCP client can open; "gui" is the list the
                MariaDB VS Code extension manages for itself.
            verify: Whether to open a session with the credentials first and
                store them only if that works, which is the default. Pass false
                to store a connection to a server that is not up yet.
            path: The folder to file the connection in, such as "/Sandboxes"
                or "/Sandboxes/note_app" for a folder inside another. "/" or
                leaving it out means the top level, except that a connection
                already stored keeps its folder when this is left out. A '/'
                separates folders, so a folder name cannot contain one.
            caption: A name to show for the connection instead of its URI, one
                line of at most 100 characters. Left out, a connection already
                stored keeps its caption; "" removes it.
            color: The color to show the connection in: red, orange, yellow,
                green, blue or purple. Left out, a connection already stored
                keeps its color; "" removes it.

        Returns:
            The normalized connection URI the connection was stored under.
        """
        kind = config.normalize_connection_kind(kind)
        # Checked before anything is verified or written, so a bad detail
        # costs nothing.
        folder = None if path is None else config.normalize_connection_path(path)
        caption = (
            None if caption is None else config.normalize_connection_caption(caption)
        )
        color = None if color is None else config.normalize_connection_color(color)

        # Refused rather than used or quietly dropped, as mcp.setup refuses it:
        # normalization strips a password out of the URI, so using it would
        # mean storing a connection with no password at all.
        parsed = config.parse_connection_uri(uri)
        if parsed is not None and parsed.get("password"):
            raise tool_error(
                "The connection URI carries a password. Give the URI without "
                "it and pass the password as the 'password' argument."
            )

        normalized = config.normalize_connection_uri(uri)
        if normalized is None:
            raise tool_error(f"'{uri}' is not a valid connection URI.")

        # Checked before verifying, which would be wasted on a connection the
        # secret store cannot hold. store_connection checks again; this only
        # makes it fail first.
        config.check_connection_key_length(normalized, kind)

        if verify:
            # The same check mcp.setup makes, through the same function: a
            # connection has to be accepted on identical terms however it was
            # added. Imported here rather than at module scope to keep the
            # setup modules out of the import graph of the tools.
            from mcp_plugin.lib import setup_cli

            try:
                setup_cli.verify_connection(normalized, password)
            except Exception as error:  # noqa: BLE001 - surface the shell's text
                raise tool_error(
                    f"Could not connect to '{normalized}': {error}. The "
                    "connection was not stored. Pass verify false to store it "
                    "anyway."
                ) from error

        # Asked before storing, since storing is what makes it true.
        replaced = normalized in config.list_stored_connection_uris(kind)

        config.store_connection(normalized, password, kind, folder, caption, color)

        # Any other spelling of the same connection goes, which is how a
        # connection configured before the scheme was kept moves onto its new
        # key instead of ending up configured twice over. What was open on the
        # old key is closed, as it is for a deletion: that key is gone.
        superseded = config.drop_superseded_spellings(normalized, kind)
        dropped = sum(
            _drop_connections_on(old_uri, kind) for old_uri in superseded
        )
        replaced = replaced or bool(superseded)

        general.log_event(
            f"db.add_connection: {'updated' if replaced else 'stored'} "
            f"'{normalized}' ({kind})"
            + (
                f", superseding {', '.join(superseded)} and dropping "
                f"{dropped} open connection(s)"
                if superseded
                else ""
            )
        )

        return normalized

    @tool(name="db.update_connection")
    def update_connection(
        uri: str,
        new_uri: str = None,
        kind: str = config.DEFAULT_CONNECTION_KIND,
        new_kind: str = None,
        password: str = None,
        new_path: str = None,
        new_caption: str = None,
        new_color: str = None,
    ) -> str:
        """Re-keys a configured connection, keeping its password.

        An editor needs this because a connection is keyed by its URI and by
        which list it is in, so changing the host, the port, the user or the
        MCP checkbox means storing it under a new key. Doing that with
        db.add_connection would mean knowing the password, and nothing can read
        one back - deliberately, since a tool that returned a stored password
        would hand every secret to any client that can call it. This moves the
        secret without anybody seeing it.

        Every connection open on the old key is closed, as it is by
        db.delete_connection: the connection it was opened on no longer exists
        under that name.

        Args:
            uri: The connection to change, as it is configured now.
            new_uri: The URI to move it to. Left out, the URI does not change.
                It must not carry a password.
            kind: Which list it is in now. "mcp" (the default) or "gui".
            new_kind: The list to move it to, which is how the MCP access
                checkbox is applied to a connection that already exists. Left
                out, the list does not change.
            password: A new password. Left out, the stored one is kept - which
                is the point of this tool.
            new_path: The folder to move it to, such as "/Sandboxes"; "/" is
                the top level. Left out, it stays in the folder it is in,
                including when it moves to the other list.
            new_caption: The caption to show it with; "" removes it. Left out,
                it keeps its caption, as it keeps its folder.
            new_color: The color to show it in (red, orange, yellow, green,
                blue or purple); "" removes it. Left out, it keeps its color.

        Returns:
            The URI the connection is now configured under.
        """
        kind = config.normalize_connection_kind(kind)
        target_kind = config.normalize_connection_kind(
            kind if new_kind is None else new_kind
        )
        # Checked before anything is resolved or written.
        changes = {
            field: normalize(value)
            for field, value, normalize in (
                ("path", new_path, config.normalize_connection_path),
                ("caption", new_caption, config.normalize_connection_caption),
                ("color", new_color, config.normalize_connection_color),
            )
            if value is not None
        }

        configured_uri = config.resolve_connection_uri(uri, kind)
        if configured_uri is None:
            configured = config.list_connection_uris(kind)
            raise tool_error(
                f"'{uri}' is not a configured '{kind}' connection. Configured "
                f"connections: {', '.join(configured) or 'none'}."
            )

        if new_uri is None:
            target_uri = configured_uri
        else:
            parsed = config.parse_connection_uri(new_uri)
            if parsed is not None and parsed.get("password"):
                raise tool_error(
                    "The connection URI carries a password. Give the URI "
                    "without it and pass the password as the 'password' "
                    "argument."
                )

            target_uri = config.normalize_connection_uri(new_uri)
            if target_uri is None:
                raise tool_error(
                    f"'{new_uri}' is not a valid connection URI."
                )

        current = config.get_connection_details(configured_uri, kind)
        # What it keeps where nothing else was asked for - including across a
        # move to the other list, which is a checkbox and not a re-filing.
        target = {**current, **changes}

        if target_uri == configured_uri and target_kind == kind:
            if password is None and target == current:
                # Nothing to do, and saying so beats rewriting what is there.
                return configured_uri

            if password is not None:
                config.store_connection(configured_uri, password, kind)
            if target != current:
                # How it is shown is not in the secret store, so re-filing it
                # leaves the password where it is.
                config.set_connection_details(configured_uri, kind, **changes)

            general.log_event(
                "db.update_connection: "
                + (
                    "replaced the password of "
                    if password is not None
                    else "changed the details of "
                )
                + f"'{configured_uri}' ({kind})"
                + (
                    f" in '{target['path'] or config.ROOT_CONNECTION_PATH}'"
                    if target["path"] != current["path"]
                    else ""
                )
            )

            return configured_uri

        # Read here and never returned: this is the one place the stored
        # password is touched, and it goes straight back into the store.
        moved_password = (
            config.get_connection_password(configured_uri, kind)
            if password is None
            else password
        )

        # Written before the old one is removed, so a failure leaves the
        # connection configured somewhere rather than nowhere. Storing may have
        # taken the old key with it, where the new URI is another spelling of
        # the same connection - a connection configured before the scheme was
        # kept and saved again under it is exactly that - and deleting a secret
        # that is not there raises, so it only goes if it survived.
        config.store_connection(target_uri, moved_password, target_kind, **target)
        superseded = config.drop_superseded_spellings(target_uri, target_kind)
        if target_kind != kind or configured_uri not in superseded:
            config.delete_connection(configured_uri, kind)

        dropped = _drop_connections_on(configured_uri, kind)
        dropped += sum(
            _drop_connections_on(old_uri, target_kind)
            for old_uri in superseded
            if old_uri != configured_uri
        )

        general.log_event(
            f"db.update_connection: moved '{configured_uri}' ({kind}) to "
            f"'{target_uri}' ({target_kind}), dropping {dropped} open "
            "connection(s)"
        )

        return target_uri

    @tool(name="db.test_connection")
    def test_connection(uri: str, password: str = None) -> str:
        """Checks that a URI and password open a session, storing nothing.

        This is what an editor's "Test Connection" button needs: whether the
        credentials work has to be answerable BEFORE the connection is stored,
        and db.connect cannot answer it because it only opens connections that
        are already configured.

        The session is closed again immediately and nothing is written, so a
        failed test leaves no trace and a successful one still requires
        db.add_connection.

        Args:
            uri: The connection URI to try, for example
                mariadb://user@host:3306. A URI with no scheme is read as
                mariadb://; a MySQL server needs mysql://, as with
                db.add_connection, which also says why. It must not carry a
                password either.
            password: The password to try. Left out, the password already
                stored for this connection is used - which is what lets an
                editor test a connection the user has not retyped the password
                for. The URI must then name a configured connection.

        Returns:
            A message saying the connection was opened.
        """
        parsed = config.parse_connection_uri(uri)
        if parsed is not None and parsed.get("password"):
            raise tool_error(
                "The connection URI carries a password. Give the URI without "
                "it and pass the password as the 'password' argument."
            )

        normalized = config.normalize_connection_uri(uri)
        if normalized is None:
            raise tool_error(f"'{uri}' is not a valid connection URI.")

        if password is None:
            # Read here and used here; like db.update_connection this is a
            # place the stored secret is touched without ever being returned.
            found = config.find_connection(normalized)
            if found is None:
                raise tool_error(
                    f"'{uri}' is not a configured connection, so there is no "
                    "stored password to test it with. Pass the password to "
                    "test a connection that does not exist yet."
                )

            configured_uri, kind = found
            password = config.get_connection_password(configured_uri, kind)

        # The same check db.add_connection and mcp.setup make, so a test that
        # passes cannot be followed by a store that fails for a reason the
        # test would have caught.
        from mcp_plugin.lib import setup_cli

        try:
            setup_cli.verify_connection(normalized, password)
        except Exception as error:  # noqa: BLE001 - surface the shell's text
            raise tool_error(
                f"Could not connect to '{normalized}': {error}"
            ) from error

        general.log_event(f"db.test_connection: opened '{normalized}' and closed it")

        return f"Connected to '{normalized}' successfully."

    @tool(name="db.delete_connection")
    def delete_connection(
        uri: str, kind: str = config.DEFAULT_CONNECTION_KIND
    ) -> str:
        """Deletes a stored database connection and its password.

        Every connection open on it is closed as well, so the deletion takes
        effect at once and the UUIDs db.connect handed out for it stop working.

        Args:
            uri: The connection to delete. It does not have to be spelled
                exactly as db.list_connections reports it, only name the same
                connection.
            kind: Which list to delete it from. "mcp" (the default) is the
                shared list that every MCP client can open; "gui" is the list
                the MariaDB VS Code extension manages for itself. A connection
                is only deleted from the list named here, even where the other
                list holds the same URI.

        Returns:
            The connection URI that was deleted, as it was stored.
        """
        kind = config.normalize_connection_kind(kind)

        configured_uri = config.resolve_connection_uri(uri, kind)
        if configured_uri is None:
            configured = config.list_connection_uris(kind)
            raise tool_error(
                f"'{uri}' is not a configured '{kind}' connection. Configured "
                f"connections: {', '.join(configured) or 'none'}."
            )

        config.delete_connection(configured_uri, kind)
        dropped = _drop_connections_on(configured_uri, kind)

        general.log_event(
            f"db.delete_connection: deleted '{configured_uri}' ({kind}), "
            f"dropping {dropped} open connection(s)"
        )

        return configured_uri


def register_db_tools(server, function_groups=()) -> None:
    """Registers the database connection tools on the given server.

    Which tools those are depends on GUI mode: a server started with ``--gui``
    also serves ``db.add_connection`` and ``db.delete_connection``, and its
    ``db.list_connections`` takes the connection list to report (see
    :func:`_register_connection_management_tools`). GUI mode is read once, here,
    because it decides what the server ADVERTISES - so it has to be settled
    before a client asks.

    Args:
        server: The MCPServer instance to register the tools on.
        function_groups (list): All function groups being served. Unused here,
            as none of the db tools depend on another group.

    Returns:
        None
    """
    from mcp.server.mcpserver import Context

    tool = tool_registrar(server)

    if general.is_gui_mode():
        _register_connection_management_tools(tool)
    else:
        @tool(name="db.list_connections", read_only=True)
        def list_connections(ctx: Context) -> list:
            """Lists the configured database connection URIs.

            These are the only servers that can be reached, and their
            passwords stay in the secret store. When the server needed is not
            listed, ask the user to have it added to the connections this MCP
            server has configured for them; never ask for its password or
            connect to it some other way.

            Returns:
                The list of connection URIs configured via mcp.setup. Any of
                these can be passed to db.connect.
            """
            # In multi-tenant mode the calling user's own; otherwise the user
            # is None and this is the one list there is.
            uris = config.list_connection_uris(
                mcp_user_id=general.get_client_identity(ctx).user
            )
            # A user who signed in to this server with their MariaDB account
            # has that connection too, for as long as the sign-in lasts.
            login_uri = _login_connection(general.get_principal(ctx))
            if login_uri is not None and login_uri not in uris:
                uris = [login_uri] + uris

            return uris

    @tool(name="db.connect")
    def connect(ctx: Context, uri: str) -> str:
        """Opens a configured database connection and caches it.

        The connection is usable until db.close, or until it expires a few
        hours after it was opened; then call this tool again for a new UUID.
        Its database session is closed after a while unused and reopened by
        the next call, so temporary tables, session variables, the current
        schema and an open transaction do not survive an idle period (the
        next result then carries session_restarted: true). Over HTTP only
        the client that opened a connection can use it. Only a limited
        number can be open at a time: close the ones no longer needed.

        Args:
            uri: A connection URI, as returned by db.list_connections. A
                left-out scheme (mariadb://) or default port still names the
                same connection; a default schema, connection option or
                other scheme the configured connection does not name does
                not.

        Returns:
            The UUID identifying the open connection. Pass it to
            db.execute_sql and db.close.
        """
        # Resolved to the spelling the connection is configured under, which is
        # the key the password is read under and the URI everything from here on
        # works with: the session is opened on it, it is re-validated against
        # the configuration on every open, and it is what the log says. The list
        # it was found in comes back with it and is kept for the same reason -
        # in GUI mode there are two, and the URI alone does not say which.
        # The connection belongs to the client that opens it. Without the peer
        # address and something that tells clients sharing an address apart to
        # bind it to, there is no way to keep another client from using it, so
        # serving over HTTP requires the address and either the MCP session id
        # or an authenticated user - and in multi-tenant mode always the user,
        # whose connections are the only ones it may look among.
        #
        # The user is enough on its own because MCP 2026-07-28 has no sessions:
        # a client on that revision never sends a session id, and on a
        # multi-tenant server it is the verified user that separates clients
        # anyway (the session id only ever separated one user's own clients).
        # On a server that does not authenticate, the session id stays required.
        #
        # An authenticated user's connection is bound to the user and their
        # authorization, not to the address or session at all (see
        # general.Principal.authorization): a gateway opens a new session per
        # tool call.
        client = general.get_client_identity(ctx)
        if (
            general.is_http_transport()
            and client.user is None
            and (client.address is None or client.session_id is None)
        ) or (general.is_multi_tenant() and client.user is None):
            general.log_event(
                "db.connect: REFUSED to open a connection for a request that "
                f"could not be fully identified ({general.describe_client(client)}"
                + (", no MCP session" if client.session_id is None else "")
                + ")"
            )

            if client.address is not None and not general.is_multi_tenant():
                # Deliberately refused rather than bound to the address alone
                # (the user's decision): on a server that does not authenticate,
                # the session id was what told local clients apart, and MCP
                # 2026-07-28 has none.
                raise tool_error(
                    "This client uses MCP without sessions (protocol revision "
                    "2026-07-28), and this server does not authenticate its "
                    "clients, so a connection opened over HTTP could not be "
                    "bound to this client. Connect over stdio, or have the "
                    "server run in multi-tenant mode (mcp setup "
                    "--multiTenant=true), where every client signs in."
                )

            raise tool_error(
                "The client could not be identified, so the connection cannot "
                "be bound to it. Over HTTP a connection can only be opened by a "
                "client whose address the server can determine, on an MCP "
                "session (protocol revisions before 2026-07-28) or as an "
                "authenticated user of a multi-tenant server."
            )

        # The connection the client signed in with comes first: it is the
        # user's own account, where a configured one may be another.
        principal = general.get_principal(ctx)
        login_uri = _login_connection(principal)
        normalized = config.normalize_connection_uri(uri)
        if login_uri is not None and normalized is not None and (
            normalized == config.normalize_connection_uri(login_uri)
        ):
            connection = _Connection(login_uri, client)
            connection.grant_id = principal.grant_id
            configured_uri, kind = login_uri, "login"
        else:
            found = config.find_connection(uri, mcp_user_id=client.user)
            if found is None:
                raise tool_error(
                    f"'{uri}' is not a configured connection. Use "
                    "db.list_connections to list the available connections, or "
                    "configure it with mcp.setup."
                )

            configured_uri, kind = found

            connection = _Connection(configured_uri, client, kind)
        connection_id = str(uuid.uuid4())

        # Room is claimed before the session is opened, so a call that is going
        # to be refused for being over the limit does not cost the database a
        # connection on the way to being told so.
        _claim_connection_slot(connection_id, connection)

        try:
            # Opened right away, so a bad password or an unreachable server is
            # reported by db.connect rather than by the first tool using it.
            connection.open_session()
        except Exception:
            # The slot goes back: nothing was handed out, so nothing may be left
            # holding a place in the cache.
            with _sessions_lock:
                _sessions.pop(connection_id, None)

            raise

        # The line every later one about this connection refers back to: which
        # client it was bound to, and which stored credentials it was opened on.
        general.log_event(
            f"db.connect: opened a connection on '{configured_uri}' ({kind}) for "
            f"{general.describe_client(client)}"
        )

        return connection_id

    @tool(name="db.list_schemas", read_only=True)
    def list_schemas(
        ctx: Context,
        connection_id: str,
        limit: Optional[int] = None,
        offset: int = 0,
        include_system_schemas: bool = True,
        name_prefix: Optional[str] = None,
    ) -> list:
        """Lists the database schemas available on an open connection.

        Args:
            connection_id: The UUID returned by db.connect.
            limit: Return at most this many schemas (1 or more), for listing a
                server with many schemas page by page. Leave it out for all.
            offset: Skip this many schemas first (0 or more; needs limit).
                The next page starts at offset + limit; a page shorter than
                limit is the last one.
            include_system_schemas: False lists only the schemas classified
                as User Schema, filtered before the limit applies. Defaults to
                True.
            name_prefix: List only the schemas whose name starts with this
                text, ignoring case and accents (as the server's collation
                compares them: "cafe" also finds café); % and _ are taken
                literally, not as wildcards. Filtered before the limit applies. Leave it out, or
                pass "", for all.

        Returns:
            A list with one dict per schema, holding its name (schema_name), its
            classification as a system or user schema (schema_type) and its
            comment (schema_comment), sorted by schema_type, then schema_name.
            Only the schemas the connection's account has access to are listed.
        """
        sql, params = _paged_listing(
            _LIST_SCHEMAS_SQL,
            [],
            _LIST_SCHEMAS_SORT,
            limit,
            offset,
            "" if include_system_schemas else "listing.schema_type = 'User Schema'",
            name_prefix,
        )
        with use_session(connection_id, general.get_client_identity(ctx)) as session:
            return _query_rows(session, sql, params)

    @tool(name="db.list_objects", read_only=True)
    def list_objects(
        ctx: Context,
        connection_id: str,
        schema_name: str,
        object_type: Union[str, list[str]] = "table",
        limit: Optional[int] = None,
        offset: int = 0,
        name_prefix: Optional[str] = None,
        object_names: Optional[list[str]] = None,
    ) -> list:
        """Lists the objects of a database schema, of one type or of several.

        Args:
            connection_id: The UUID returned by db.connect.
            schema_name: The schema to list the objects of, as returned by
                db.list_schemas.
            object_type: The type of object to list: table, view, function,
                procedure, sequence, trigger or event. Defaults to table.
                "all", or a list of types such as ["table", "view"], lists
                objects of all or of those types in one call, each row then
                carrying its type.
            limit: Return at most this many objects (1 or more), for listing a
                schema with many objects page by page. Leave it out for all.
            offset: Skip this many objects first (0 or more; needs limit).
                The next page starts at offset + limit; a page shorter than
                limit is the last one.
            name_prefix: List only the objects whose name starts with this
                text, ignoring case and accents (as the server's collation
                compares them: "cafe" also finds café); % and _ are taken
                literally, not as wildcards. Filtered before the limit applies. Leave it out, or
                pass "", for all.
            object_names: List only the objects with these names, ignoring
                case, to learn which of them the schema holds (at most
                1000 names). Filtered before the limit applies. Leave it out
                for all.

        Returns:
            A list with one dict per object, always holding its name (name).
            Tables and views additionally carry their comment (comment) and
            sequences their value data type (datatype), on MariaDB 11.5 and
            later. One type is sorted by
            name; "all" or a list of types adds each object's type (type,
            spelled as in object_type) and sorts by name, then type. Only the
            objects the connection's account has access to are listed; an
            unknown schema yields an empty list.
        """
        object_types, typed = _listing_object_types(object_type)
        if object_names is not None and len(object_names) > _LIST_OBJECTS_NAMES_MAX:
            raise tool_error(
                f"'object_names' holds {len(object_names)} names, more "
                f"than the {_LIST_OBJECTS_NAMES_MAX} one call takes."
            )

        sql, params = _list_objects_sql(object_types, schema_name)
        sql, params = _paged_listing(
            sql,
            params,
            _LIST_OBJECTS_SORT,
            limit,
            offset,
            name_prefix=name_prefix,
            tie_break=_LIST_OBJECTS_TIE_BREAK,
            names=object_names,
        )
        # No names asked for lists none, once the page and prefix are checked.
        if object_names == []:
            return []

        with use_session(connection_id, general.get_client_identity(ctx)) as session:
            rows = _query_rows(session, sql, params)
            sequence_types = _sequence_types(session, schema_name, rows)
        return [_object_row(row, typed, sequence_types) for row in rows]

    @tool(name="db.get_object_details", read_only=True)
    def get_object_details(
        ctx: Context,
        connection_id: str,
        schema_name: str,
        object_name: str,
        object_type: str = "table",
    ) -> dict:
        """Describes a database object in detail.

        Args:
            connection_id: The UUID returned by db.connect.
            schema_name: The schema holding the object, as returned by
                db.list_schemas.
            object_name: The name of the object, as returned by db.list_objects.
            object_type: The type of the object: table, view, function,
                procedure, sequence, trigger or event. Defaults to table.

        Returns:
            A dict describing the object. It always holds the object itself
            (basic: its schema, name, type and comment), plus what applies to
            its type:

            - a table adds its columns in ordinal position order (columns), its
              constraints, one entry per constrained column (constraints), and
              its foreign key relationships in both directions (references) -
              those pointing from this table to other tables (n:1) as well as
              those pointing from other tables to this one (1:1 or 1:n)
            - a view adds its columns (columns)
            - a function or procedure adds its parameters in ordinal position
              order, each with its name, mode, data type and default
              (parameters), and, for a function, the data type it returns
              (returns)
            - a sequence, trigger or event adds the properties of its type
              (details)
        """
        normalized = _normalize_object_type(object_type)
        object_id = [schema_name, object_name]

        with use_session(connection_id, general.get_client_identity(ctx)) as session:
            basic = _query_rows(session, _OBJECT_BASIC_SQL[normalized], object_id)
            if not basic:
                raise tool_error(
                    f"No {normalized} '{object_name}' found in schema "
                    f"'{schema_name}'. Use db.list_objects to list the "
                    f"{normalized}s of a schema."
                )

            details = {
                "basic": {
                    "schema": schema_name,
                    "name": object_name,
                    "type": normalized,
                    "comment": basic[0].get("comment"),
                }
            }

            if normalized in ("table", "view"):
                details["columns"] = _query_rows(
                    session, _OBJECT_COLUMNS_SQL, object_id
                )

            if normalized == "table":
                details["constraints"], details["references"] = _table_relations(
                    session, schema_name, object_name
                )
            elif normalized in ("function", "procedure"):
                rows = _query_rows(
                    session,
                    _ROUTINE_PARAMETERS_SQL,
                    object_id + [normalized.upper()],
                )
                # Ordinal position 0 is the RETURNS clause of a function, the
                # parameters proper start at 1. A procedure returns nothing.
                returns = [row for row in rows if row["position"] == 0]
                details["parameters"] = [
                    {
                        key: row[key]
                        for key in (
                            "name",
                            "mode",
                            "datatype",
                            "parameter_default",
                        )
                    }
                    for row in rows
                    if row["position"] != 0
                ]
                details["returns"] = returns[0]["datatype"] if returns else None
            elif normalized in _OBJECT_DETAILS_SQL:
                rows = _query_rows(
                    session, _OBJECT_DETAILS_SQL[normalized], object_id
                )
                details["details"] = rows[0] if rows else {}

            return details

    @tool(name="db.get_schema_columns", read_only=True)
    def get_schema_columns(
        ctx: Context,
        connection_id: str,
        schema_name: str,
        object_names: Optional[list[str]] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> dict:
        """Describes the tables and views of a schema in one call.

        For reading a whole schema's columns and keys at once, as code
        completion needs them, rather than one db.get_object_details call per
        table. Its cost follows the size of the schema, not of the server:
        for a page or a few named objects only the tables described have
        their columns and keys read, though the schema's list of tables and
        views is always read in full.

        Args:
            connection_id: The UUID returned by db.connect.
            schema_name: The schema to describe, as returned by
                db.list_schemas.
            object_names: Describe only these tables and views, ignoring case,
                for refreshing a few after a change. Names the schema does not
                hold are left out. Leave it out for all of them.
            limit: Describe at most this many objects (1 or more), for a schema
                with many objects page by page. Leave it out for all.
            offset: Skip this many objects first (0 or more; needs limit).
                The next page starts at offset + limit.

        Returns:
            A dict with the schema's name (schema) and its tables and views
            (objects), sorted by name as db.list_objects sorts them. Each object
            holds its name, type (table or view), comment and its columns in
            ordinal position order, as db.get_object_details reports them. A
            table also holds:

            - keys: its primary key first, then its unique keys by name, each
              with its name, type (PRIMARY KEY or UNIQUE) and columns in key
              order
            - foreign_keys: the foreign keys it holds, by name, each with its
              name, columns, referenced_schema, referenced_table and
              referenced_columns, both column lists in key order

            Foreign keys of other tables that point at a table are not listed;
            those within the schema are in the foreign_keys of the tables that
            hold them. With a limit, has_more_pages says whether objects follow
            the page. Only the objects the connection's account has access to
            are described; an unknown schema yields no objects.
        """
        _check_page_limit(limit, offset)

        with use_session(connection_id, general.get_client_identity(ctx)) as session:
            return _schema_columns(session, schema_name, object_names, limit, offset)

    @tool(name="db.execute_sql")
    def execute_sql(
        ctx: Context,
        connection_id: str,
        sql: str,
        params: Optional[list] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        column_metadata: bool = False,
        output_format: OutputFormat = "json",
    ) -> dict:
        """Executes a SQL statement on an open connection.

        Use this instead of running the mariadb client or mariadb-shell from a
        shell, which would need the password on its command line.

        Args:
            connection_id: The UUID returned by db.connect.
            sql: The SQL statement to run. May contain ? placeholders.
            params: The parameters to bind to the ? placeholders, in order.
            limit: The most rows to return: a SELECT with no LIMIT of its
                own gets one, which is how to page through a large result.
                A SELECT that limits itself or has a clause a LIMIT would
                precede (INTO, FOR UPDATE, FOR SHARE, LOCK IN SHARE MODE,
                PROCEDURE), and any other statement, runs as written.
            offset: Rows to skip before the first one returned, for the
                pages after the first. Needs a limit.
            column_metadata: Whether each result set also reports its
                columns' metadata. Off by default.
            output_format: json (the default) gives columns and rows to
                work with. table gives the text grid the mariadb client
                prints (table) and its row_count: use it to show a result
                to the user as it is, without redrawing it.

        Returns:
            A dict with result_sets: one dict per result set, in order
            (none for a statement without rows, one per SELECT a called
            procedure runs), each with columns (the labels) and rows keyed
            by them; a repeated label is keyed label_2, label_3 and so on.
            Binary values are hex text; DATETIME, TIMESTAMP and TIME values
            are as the server writes them, with the column's fractional
            seconds.

            With output_format table, each result set has table and
            row_count instead: the grid the mariadb client prints with
            --binary-as-hex, with a backslash, newline, carriage return, tab
            or NUL inside a value written \\\\, \\n, \\r, \\t or \\0 and any
            other control character as \\xNN, so that every row stays on one
            line.

            With column_metadata true, each result set also has
            column_metadata: one dict per column with its type (INT,
            STRING, BYTES, DATETIME, ...) and flags (NOT_NULL, PRI_KEY,
            UNSIGNED, AUTO_INCREMENT, ...).

            warnings_count is how many warnings the statement produced, and
            warnings (only when there were any) lists them with level, code
            and message.

            session_restarted: true means the statement ran on a newly
            opened session, the previous one closed for being idle or lost:
            temporary tables, session variables, the current schema and any
            open transaction are gone, so a COMMIT or ROLLBACK reported next
            to this flag did nothing. Start the work again.

            has_more_pages is present where the limit was added: true when
            rows exist past the ones returned (ask for the next page with
            offset + limit), false on the last page.
        """
        _check_paging(limit, offset)

        with use_session(connection_id, general.get_client_identity(ctx)) as session:
            result, limited = _run_limited(
                session, sql, params if params is not None else [], limit, offset
            )

            return _shape_result(
                result,
                limited,
                limit,
                output_format,
                column_metadata,
                session_restarted=_session_was_restarted(connection_id),
            )

    @tool(name="db.execute_sql_script")
    def execute_sql_script(
        ctx: Context,
        connection_id: str,
        sql_script: Optional[str] = None,
        file_path: Optional[str] = None,
        stop_on_error: bool = True,
        limit: Optional[int] = None,
        column_metadata: bool = False,
        ansi_quotes: bool = False,
        report_sql_mode: bool = False,
        output_format: OutputFormat = "json",
        source_dir: Optional[str] = None,
        rollback_on_error: bool = True,
    ) -> list:
        """Executes a multi-statement SQL script on an open connection.

        The script is split into statements run in order. Use db.execute_sql
        for a single parameterized statement, and this instead of
        `mariadb < script.sql` or `mariadb-shell --sql -f` from a shell,
        which would need the password on the command line.

        Give the script inline (sql_script) or as a file (file_path);
        exactly one. A file_path must be within the directories allowed via
        mcp.setup, and so must every file a SOURCE directive includes.

        MSM SOURCE directives are expanded first, as MariaDB Schema
        Management does, so a project's development script runs with its
        section files. A directive is a line of its own,
        SOURCE '<path>'[<start>:<end>]; with an optional comment, replaced
        by the selected part of the file: the whole file without a slice,
        else from start to end as character offsets with Python slice
        semantics ([100:200], [-50:]) or as line numbers lnN (from 1, end
        line included, ln-1 the last: [ln3:ln10]). It works anywhere, inside
        a procedure body too; one level only. A relative path is relative to
        file_path's folder, or to source_dir for an inline script (without
        it, an inline script can use only absolute paths). A
        directive that cannot be expanded fails the call before any
        statement runs.

        Args:
            connection_id: The UUID returned by db.connect.
            sql_script: One or more semicolon-separated SQL statements.
            file_path: A .sql file to read the script from instead.
            stop_on_error: True (the default) runs no further statements
                once one fails. False runs every statement and reports each
                failure, for a script of independent statements.
            limit: The most rows any one SELECT returns, as db.execute_sql's
                limit; use db.execute_sql with an offset for the pages after
                the first.
            column_metadata: As for db.execute_sql. Off by default.
            ansi_quotes: Split the script with "..." read as a quoted
                identifier, as the server does when its sql_mode has
                ANSI_QUOTES. Only matters where a backslash ends a
                double-quoted identifier. Off by default.
            report_sql_mode: Whether the last entry also reports ansi_quotes
                and the session's sql_mode after the script. Off by default.
            output_format: As for db.execute_sql: json (the default) or
                table.
            source_dir: The folder relative SOURCE paths of an inline
                sql_script are taken from. Must be within the allowed
                directories. Not with file_path, whose own folder is used.
            rollback_on_error: True (the default) rolls back a transaction
                the script opened when one of its statements fails. False
                leaves it open, for a caller that manages its transactions
                itself. Finding out after a failure clears the session's
                warnings, so with stop_on_error false a SHOW WARNINGS right
                after a failed statement shows none unless this is false.

        Returns:
            A list with one entry per statement that ran: its
            statement_index (position in the script, counting the non-empty
            statements from 0), execution_time (seconds), and result_sets,
            warnings_count and warnings as db.execute_sql returns them.
            Statements a SOURCE directive brought in share the directive's
            statement_index and carry source: the included file and the
            line the statement starts on in it. A statement that is only a
            -- or # comment is not run and has no entry, but keeps its
            statement_index.

            IMPORTANT: a failing statement does NOT raise. Its entry carries
            error (the message) and statement (the text that failed) instead
            of result sets, so check every entry for an error key. With
            stop_on_error true the statements after the failure have no
            entries. Statements that ran outside a transaction have taken
            effect. After a statement fails inside a transaction the script
            opened (START TRANSACTION, or any statement under autocommit=0),
            that transaction is rolled back if the script did not end it,
            and the LAST entry carries
            transaction_rolled_back: true, or rollback_error when the
            rollback failed. A transaction that was already open before the
            script is left open, and the last entry carries
            transaction_open: true. With rollback_on_error false none of
            this is done.

            session_restarted: true on the FIRST entry means the script ran
            on a newly opened session (the previous one closed for being
            idle or lost): temporary tables, session variables, the current
            schema and any open transaction are gone. has_more_pages on a
            result set is as for db.execute_sql. With report_sql_mode the
            LAST entry also carries ansi_quotes and sql_mode.
        """
        _check_paging(limit)
        client = general.get_client_identity(ctx)
        sql_script, source_dir, where = read_sql_input(
            client.user, sql_script, file_path, source_dir, "sql_script", "the script"
        )

        def split(script):
            return [
                piece
                for piece in mysqlsh.mysql.split_script(
                    script, {"ansiQuotes": ansi_quotes}
                )
                if piece.strip() != ""
            ]

        # Expanded before it is split, never per statement: a directive can
        # sit inside a routine body. And before the session is used, so a
        # directive that cannot be expanded is refused with nothing run.
        expansion = expand_sources(sql_script, source_dir, where, client.user)

        with use_session(connection_id, client) as session:
            restarted = _session_was_restarted(connection_id)
            statements = split(expansion[0] if expansion else sql_script)
            places = expansion and _place_statements(
                sql_script, split(sql_script), expansion, statements
            )
            # Read before the first statement, because only then can a
            # failure tell the transaction the script opened from one the
            # caller opened in an earlier call. A reopened session has none.
            open_before = (
                rollback_on_error and not restarted and _in_transaction(session)
            )
            # Whether a failure left a transaction open - or where that
            # could not be read, so the settling logs it. A failure outside
            # one leaves nothing to roll back, even when the script opens a
            # transaction later on and leaves it open on purpose.
            failed_in_transaction = False
            results = []
            for position, statement in enumerate(statements):
                index, source = places[position] if places else (position, None)
                # A whole-line comment is one of these, and running it would
                # report a result for a statement nobody wrote. It keeps its
                # index all the same: a caller that split the script for
                # itself pairs results with statements by this number, and
                # renumbering would move every result after the comment onto
                # the wrong statement.
                if _is_comment_only(statement):
                    continue

                started = time.perf_counter()
                try:
                    result, limited = _run_limited(session, statement, [], limit)
                except Exception as error:  # noqa: BLE001
                    # Reported rather than raised, because what already ran
                    # matters: statements outside a transaction have taken
                    # effect, and a caller
                    # that only sees "it failed" cannot tell how far it got
                    # or which statement to fix.
                    general.log_event(
                        "db.execute_sql_script: statement "
                        f"{index} failed for "
                        f"{general.describe_client(client)}: {error}"
                    )
                    failure = {
                        "statement_index": index,
                        "execution_time": round(
                            time.perf_counter() - started, 6
                        ),
                        "statement": _abbreviate(statement),
                        "error": str(error),
                    }
                    # The first entry says the session was reopened, failed
                    # or not: a statement that failed for it - on a temporary
                    # table that went with the old session, say - is where
                    # the caller most needs to know.
                    if restarted and not results:
                        failure["session_restarted"] = True
                    if source:
                        failure["source"] = source
                    results.append(failure)
                    # Once known, not asked again: after an error reply the
                    # shell has to ask the server.
                    if (
                        rollback_on_error
                        and not failed_in_transaction
                        and _in_transaction(session) is not False
                    ):
                        failed_in_transaction = True

                    if stop_on_error:
                        break

                    continue

                shaped = _shape_result(
                    result,
                    limited,
                    limit,
                    output_format,
                    column_metadata,
                    # On the first result only: one session was opened,
                    # once, before any of these statements ran.
                    session_restarted=restarted and not results,
                    statement_index=index,
                    execution_time=time.perf_counter() - started,
                )
                if source:
                    shaped["source"] = source
                results.append(shaped)
                # A transaction the failure was in that the script has since
                # ended leaves nothing to settle - and one it opens after
                # that is meant to stay open. Read from this statement's
                # reply, no query.
                if failed_in_transaction and _in_transaction(session) is False:
                    failed_in_transaction = False

            # Settled before sql_mode is read, so that read does not run
            # inside the transaction about to be rolled back.
            if failed_in_transaction:
                results[-1].update(
                    _settle_transaction(session, open_before, client)
                )

            if report_sql_mode and results:
                results[-1]["ansi_quotes"] = ansi_quotes
                try:
                    results[-1]["sql_mode"] = str(
                        session.run_sql("SELECT @@sql_mode").fetch_one()[0]
                    )
                except Exception as error:  # noqa: BLE001
                    # The script's results are what was asked for; a mode
                    # that cannot be read leaves the caller where it was.
                    general.log_event(
                        "db.execute_sql_script: could not read sql_mode "
                        f"for {general.describe_client(client)}: {error}"
                    )

            return results

    @tool(name="db.close")
    def close(ctx: Context, connection_id: str) -> None:
        """Closes an open database connection.

        Args:
            connection_id: The UUID returned by db.connect.

        Returns:
            None
        """
        connection = _get_connection(
            connection_id, general.get_client_identity(ctx)
        )

        with _sessions_lock:
            _sessions.pop(connection_id, None)

        # Ends the connection, closing its session if one is open - a session
        # already closed for being idle is not opened again just to close it.
        # This also settles what happens to a tool call that resolved this
        # connection a moment ago and is about to lock it: it is refused, rather
        # than opening a new session on a connection that is no longer in the
        # cache and that nothing would ever close.
        connection.close()
