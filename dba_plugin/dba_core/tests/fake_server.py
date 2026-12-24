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
variables and constants, ``SET GLOBAL``, ``SHOW REPLICA STATUS``, in the
client's ``--xml`` form; a statement it does not know is a syntax error,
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
        data (list): The entries of its data directory, two levels deep.
    """

    def __init__(self, version: str = "11.8.10-MariaDB", **variables):
        self.up = True
        self.initialized = False
        self.data = []
        self.replica = None
        self.statements = []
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
            return None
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


# What mariadb-install-db leaves in a data directory, as find lists it.
INSTALLED = ("aria_log.00000001", "aria_log_control", "ibdata1", "ib_logfile0", "ib_buffer_pool", "mysql",
             "mysql/db.MAD", "mysql/innodb_table_stats.ibd", "mysql/gtid_slave_pos.ibd", "performance_schema",
             "sys", "sys/sys_config.ibd")


def serve(docker, version: str = "11.8.10-MariaDB") -> dict:
    """Gives every node of the fake container engine a server: its client
    calls in the ``mariadb`` component's container, its data directory
    (``find``) and ``mariadb-install-db``; its marker is a file of the
    node's container. Answers the servers by node
    name, made as the nodes are first asked."""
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
            return found.run(stdin or b"")
        if argv[:2] == ["find", server_lib.DATA_DIR] and "-printf" in argv:
            return 0, "".join(f"{entry}\n" for entry in found.data).encode(), b""
        if argv[:2] == ["find", server_lib.DATA_DIR] and "-delete" in argv:
            found.data, found.initialized = [], False
            return 0, b"", b""
        if argv[:1] == [server_lib.INSTALL_DB]:
            found.initialized = True
            found.data = list(INSTALLED)
            return 0, b"Installing MariaDB/MySQL system tables\n", b""
        return None

    docker.commands = commands
    return servers
