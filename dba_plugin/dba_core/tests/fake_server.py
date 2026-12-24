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

"""A MariaDB server as the engine's SQL meets it, for the engine's tests.

:class:`FakeServer` answers what :mod:`...lib.cluster.node_sql` sends the
``mariadb`` client on a node, as the client would: ``SELECT`` of global
variables and constants, ``SET GLOBAL``, ``SHOW REPLICA STATUS``, a Galera
node's ``SHOW GLOBAL STATUS LIKE 'wsrep%'`` and the accounts the engine
makes, in the client's ``--xml`` form; a statement it does not know is a syntax error,
and a server that is down answers as the client does without one. It
plugs into a :class:`FakeAccess` (:meth:`FakeServer.expect_on`,
:meth:`FakeServer.stub_on`) and into the fake container engine
(:func:`serve`), where it also stands for the data directory a node's
``mariadb-install-db`` initializes.
"""

# cSpell:ignore MariaDB mariadbd gtid xsi

import re

from dba_plugin.dba_core.lib.access.base import Result
from dba_plugin.dba_core.lib.cluster import node_sql, server as server_lib

_SELECTED = re.compile(r"(@@global\.(\w+)|\d+)\s+AS\s+`?(\w+)`?", re.IGNORECASE)
_SET_GLOBAL = re.compile(r"SET GLOBAL (\w+) = '?([^']*)'?$", re.IGNORECASE)
_ACCOUNT = re.compile(r"^(?:CREATE USER IF NOT EXISTS|ALTER USER|GRANT .* TO) '([^']*)'@'([^']*)'", re.IGNORECASE)
_USER_COUNT = re.compile(r"FROM mysql\.global_priv WHERE User = '([^']*)' AND Host = '([^']*)'", re.IGNORECASE)
GALERA_UUID = "6b1f0c58-0000-4000-8000-0000000000aa"
NO_SERVER = b"ERROR 2002 (HY000): Can't connect to local server through socket '/run/mysqld/mysqld.sock' (2)\n"


def xml(statement: str, rows) -> str:
    body = "".join("\n  <row>\n" + "".join(
        f'\t<field name="{k}" xsi:nil="true" />\n' if v is None else f'\t<field name="{k}">{v}</field>\n'
        for k, v in row.items()) + "  </row>\n" for row in rows)
    return (f'<?xml version="1.0"?>\n\n<resultset statement="{statement}" '
            f'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">{body}</resultset>\n')


class FakeServer:
    """One server.

    Args:
        version (str): What ``@@version`` answers.
        **variables: Global variables to set, by name.

    Attributes:
        up (bool): Whether it answers.
        variables (dict): Its global variables, as text.
        replica (dict): Its ``SHOW REPLICA STATUS`` row; None where it
            replicates from no one.
        statements (list): Every statement it was sent.
        initialized (bool): Whether its data directory has system tables.
        status (dict): Its global status variables, by lower-case name;
            ``SHOW GLOBAL STATUS LIKE 'wsrep%'`` answers those of Galera.
        users (set): Its accounts, as ``(user, host)``.
        on_set: Called with a variable's name and value after ``SET GLOBAL``;
            what it answers (an error's ``(code, message)``) is the answer.
    """

    def __init__(self, version: str = "11.8.10-MariaDB", **variables):
        self.up = True
        self.initialized = False
        self.replica = None
        self.statements = []
        self.status = {}
        self.users = set()
        self.on_set = None
        self.variables = {"version": version, "read_only": "0", "server_id": "1", "gtid_domain_id": "0",
                          "gtid_strict_mode": "1", "gtid_current_pos": "", "gtid_binlog_pos": "",
                          "gtid_binlog_state": "", "gtid_slave_pos": ""}
        self.variables.update({k: str(v) for k, v in variables.items()})

    def run(self, stdin: bytes) -> tuple:
        """The client's exit code, stdout and stderr for what it read."""
        if not self.up:
            return 1, b"", NO_SERVER
        out = []
        statements = [s for s in stdin.decode("utf-8").split(";\n") if s.strip()]
        for line, statement in enumerate(statements, 1):
            self.statements.append(statement)
            answer = self._answer(statement)
            if answer is False:
                return 1, "".join(out).encode(), (
                    f"ERROR 1064 (42000) at line {line}: You have an error in your SQL syntax\n").encode()
            if isinstance(answer, tuple):
                code, message = answer
                return 1, "".join(out).encode(), f"ERROR {code} (42S02) at line {line}: {message}\n".encode()
            if answer is not None:
                out.append(answer)
        return 0, "".join(out).encode(), b""

    def _answer(self, statement: str):
        text = statement.strip()
        upper = text.upper()
        if upper.startswith("SET SESSION SQL_MODE"):
            return None
        found = _SET_GLOBAL.match(text)
        if found:
            name, value = found.group(1).lower(), found.group(2)
            self.variables[name] = {"ON": "1", "OFF": "0"}.get(value.upper(), value)
            # on_set may refuse the statement, answering (error code, message)
            return self.on_set(name, value) if self.on_set is not None else None
        if upper == "SHOW GLOBAL STATUS LIKE 'WSREP%'":
            return xml(text, [{"Variable_name": k, "Value": v} for k, v in sorted(self.status.items())
                              if k.startswith("wsrep")])
        if "INFORMATION_SCHEMA.WSREP_" in upper:
            return node_sql.ER_UNKNOWN_TABLE, "Unknown table 'WSREP_MEMBERSHIP' in information_schema"
        account = _ACCOUNT.match(text)
        if account:
            self.users.add((account.group(1), account.group(2)))
            return None
        count = _USER_COUNT.search(text)
        if count:
            return xml(text, [{"n": int((count.group(1), count.group(2)) in self.users)}])
        if upper == "SHOW REPLICA STATUS":
            return xml(text, [self.replica] if self.replica else [])
        if upper.startswith("SELECT "):
            row = {}
            for whole, variable, alias in _SELECTED.findall(text):
                row[alias] = self.variables.get(variable.lower()) if variable else whole
            return xml(text, [row]) if row else False
        return False

    def answer(self, call: dict) -> Result:
        """A :class:`FakeAccess` answer: the client's run on this server."""
        code, out, err = self.run(call.get("stdin") or b"")
        return Result(code, out, err)

    def stub_on(self, access) -> "FakeServer":
        """Answers every client call on the node's access from now on."""
        access.stub("run", argv=node_sql.LOCAL.argv(), component="mariadb", as_root=True, answer=self.answer)
        return self


def serve(docker, version: str = "11.8.10-MariaDB") -> dict:
    """Gives every node of the fake container engine a server: its client
    calls in the ``mariadb`` component's container, its data directory
    (``test -d``) and ``mariadb-install-db``. A server whose option file
    turns Galera on answers as a synced member of one primary component;
    ``grastate.dat`` is read and removed on the node's files, and
    ``--wsrep-recover`` finds that state. Answers the
    servers by node name, made as the nodes are first asked."""
    servers = {}

    def of(container) -> FakeServer:
        name = container["Name"].lstrip("/")
        for suffix in ("-mariadb",):
            name = name.removesuffix(suffix)
        name = re.sub(r"-mariadb-offline-[0-9a-f]+$", "", name)
        return servers.setdefault(name, FakeServer(version))

    def commands(container, argv, stdin, user):
        found = of(container)
        if argv[:1] == ["mariadb"]:
            if container["State"]["Status"] != "running" or not found.initialized:
                return 1, b"", NO_SERVER
            config = container["files"].get(server_lib.CONFIG_FILE, {}).get("data", b"")
            if b"wsrep_on=ON" in config:
                found.variables["wsrep_on"] = "1"
                found.status = {"wsrep_cluster_status": "Primary", "wsrep_local_state_comment": "Synced",
                                "wsrep_cluster_state_uuid": GALERA_UUID, "wsrep_last_committed": "0",
                                "wsrep_ready": "ON", "wsrep_connected": "ON"}
            return found.run(stdin or b"")
        if argv[:1] == ["cat"] and argv[1].endswith("/grastate.dat"):
            there = container["files"].get(argv[1])
            return (0, there["data"], b"") if there else (1, b"", b"No such file or directory\n")
        if argv[:2] == ["rm", "-f"]:
            for path in argv[2:]:
                container["files"].pop(path, None)
            return 0, b"", b""
        if argv == ["test", "-d", f"{server_lib.DATA_DIR}/mysql"]:
            return (0 if found.initialized else 1), b"", b""
        if argv[:1] == [server_lib.MARIADBD] and "--wsrep-recover" in argv:
            # a server that ran is at the one cluster state every fake member shares
            position = f"{GALERA_UUID}:0" if found.initialized else f"{'0' * 8}-0000-0000-0000-{'0' * 12}:-1"
            return 0, b"", f"[Note] WSREP: Recovered position: {position}\n".encode()
        if argv[:1] == [server_lib.INSTALL_DB]:
            found.initialized = True
            return 0, b"Installing MariaDB/MySQL system tables\n", b""
        return None

    docker.commands = commands
    return servers
