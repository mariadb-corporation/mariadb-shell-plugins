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

Servers that :func:`serve` gives the nodes also replicate from each other,
in one GTID domain: ``CHANGE MASTER``, ``START``/``STOP``/``RESET
REPLICA``, the replication account, and a replica that copies its
primary's position whenever it is asked - so an engine's bootstrap,
switchover, failover and seed can run against them.
"""

# cSpell:ignore MariaDB mariadbd gtid xsi

import json
import re

from dba_plugin.dba_core.lib.access.base import Result
from dba_plugin.dba_core.lib.cluster import node_sql, server as server_lib
from dba_plugin.dba_core.lib.container import images
from dba_plugin.dba_core.tests import fake_tls

_SELECTED = re.compile(r"(@@global\.(\w+)|\d+)\s+AS\s+`?(\w+)`?", re.IGNORECASE)
_SET_GLOBAL = re.compile(r"SET GLOBAL (\w+) = '?([^']*)'?$", re.IGNORECASE)
_OPTION = re.compile(r"MASTER_(\w+) = ('(?:[^'\\]|\\.)*'|\w+)")
_ACCOUNT = re.compile(r"(CREATE USER IF NOT EXISTS|ALTER USER) '([^']*)'@'([^']*)'.*?PASSWORD\('((?:[^'\\]|\\.)*)'\)",
                      re.IGNORECASE)
# an account without a password (unix_socket), as the Galera state transfer's
_SOCKET_ACCOUNT = re.compile(r"^(?:CREATE USER IF NOT EXISTS|ALTER USER) '([^']*)'@'([^']*)'", re.IGNORECASE)
_HASH_OF = re.compile(r"FROM mysql\.global_priv WHERE User = '([^']*)' AND Host = '([^']*)'")
_SSL_TYPE = re.compile(r"\$\.ssl_type'\) AS ssl_type FROM mysql\.global_priv WHERE User = '([^']*)' AND Host = '([^']*)'")
_USER_COUNT = re.compile(r"COUNT\(\*\) AS n FROM mysql\.global_priv WHERE User = '([^']*)' AND Host = '([^']*)'",
                         re.IGNORECASE)
_GTID_WAIT = re.compile(r"MASTER_GTID_WAIT\('([^']*)'")
_BINLOG_GTID_POS = re.compile(r"BINLOG_GTID_POS\(")
_DATABASE = re.compile(r"(CREATE DATABASE|DROP DATABASE IF EXISTS) `([^`]*)`$", re.IGNORECASE)
_DROP_USER = re.compile(r"DROP USER IF EXISTS '([^']*)'@'([^']*)'$", re.IGNORECASE)
_LAST_ROW = re.compile(r"FROM `([^`]*)`\.`sbtest(\d+)` WHERE id = (\d+)", re.IGNORECASE)
# What sysbench reports after a run; the fake's figures.
SYSBENCH_REPORT = b"""SQL statistics:
    queries performed:
        read:                            140000
    transactions:                        5000   (83.31 per sec.)
    queries:                             100000 (1666.20 per sec.)
    ignored errors:                      2      (0.03 per sec.)
Latency (ms):
         min:                                    2.10
         avg:                                   12.00
         95th percentile:                       21.89
"""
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
        data (list): The entries of its data directory, two levels deep.
        status (dict): Its global status variables, by lower-case name;
            ``SHOW GLOBAL STATUS LIKE 'wsrep%'`` answers those of Galera.
        users (dict): Its accounts, ``(user, host)`` -> password hash
            (None for an account without a password).
        on_set: Called with a variable's name and value after ``SET GLOBAL``;
            what it answers (an error's ``(code, message)``) is the answer.
        retry_later (bool): A replica that failed to connect tries again
            only once its replication is started again, as a real one waits
            ``MASTER_CONNECT_RETRY``; off, it connects whenever asked.
    """

    def __init__(self, version: str = "11.8.10-MariaDB", **variables):
        self.up = True
        self.initialized = False
        self.data = []
        self.replica = None
        self.master = None          # the CHANGE MASTER options, by lower-case name
        self.replicating = False
        self.io_pos = ""            # what the replica last received
        self.users = {}             # (user, host) -> password hash
        self.require_ssl = set()    # the accounts that log in over TLS only
        self.ssl_reloads = 0        # FLUSH SSL
        self.upgraded = None        # the version mariadb-upgrade last brought the system tables to
        self.schemas = set()        # CREATE DATABASE
        self.user_data = []         # the schemas holding tables, besides the system's
        self.loaded = {}            # schema -> the dump's prefix a load brought it from, replicated
        self.benchmark_tables = None   # (tables, rows each) sysbench loaded
        self.peers = lambda: []     # the other members of its Galera cluster, which get what it writes
        self.binlog_start = ""      # BINLOG_GTID_POS of the first binary log
        self.resolve = lambda host: None   # a primary's address -> its FakeServer, while it answers
        self.statements = []
        self.status = {}
        self.on_set = None
        self.retry_later = False
        self.retrying = False       # waiting to connect again (retry_later)
        self.variables = {"version": version, "read_only": "0", "server_id": "1", "gtid_domain_id": "0",
                          "gtid_strict_mode": "1", "gtid_current_pos": "", "gtid_binlog_pos": "",
                          "gtid_binlog_state": "", "gtid_slave_pos": "", "rpl_semi_sync_master_enabled": "0",
                          "innodb_buffer_pool_size": "134217728", "max_connections": "151"}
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
        if upper.startswith(("SET SESSION SQL_MODE", "SET SESSION LOCK_WAIT_TIMEOUT")):
            return None
        if upper == "FLUSH SSL":
            self.ssl_reloads += 1
            return None
        found = _SET_GLOBAL.match(text)
        if found:
            name, value = found.group(1).lower(), found.group(2)
            self.variables[name] = {"ON": "1", "OFF": "0"}.get(value.upper(), value)
            if name == "gtid_binlog_state":   # a new binary log starting from it
                self.variables["gtid_binlog_pos"] = self.binlog_start = value
            # on_set may refuse the statement, answering (error code, message)
            return self.on_set(name, value) if self.on_set is not None else None
        if upper == "RESET MASTER":
            self.variables.update(gtid_binlog_pos="", gtid_binlog_state="")
            self.binlog_start = ""
            return None
        if upper == "SHOW GLOBAL STATUS LIKE 'WSREP%'":
            return xml(text, [{"Variable_name": k, "Value": v} for k, v in sorted(self.status.items())
                              if k.startswith("wsrep")])
        if "INFORMATION_SCHEMA.WSREP_" in upper:
            return node_sql.ER_UNKNOWN_TABLE, "Unknown table 'WSREP_MEMBERSHIP' in information_schema"
        account = _SOCKET_ACCOUNT.match(text)
        if account and not _ACCOUNT.match(text):
            self.users.setdefault((account.group(1), account.group(2)), None)
            return None
        count = _USER_COUNT.search(text)
        if count:
            self.sync()   # a replica has the account once it applied what its primary logged
            return xml(text, [{"n": int((count.group(1), count.group(2)) in self.users)}])
        found = _DATABASE.match(text)
        if found:
            name = found.group(2)
            if upper.startswith("CREATE"):
                if name in self.schemas:
                    return 1007, f"Can't create database '{name}'; database exists"
                self.replicated(lambda server: server.schemas.add(name))
            else:
                self.replicated(lambda server: (server.schemas.discard(name),
                                                setattr(server, "benchmark_tables", None)))
            return None
        found = _DROP_USER.match(text)
        if found:
            key = (found.group(1), found.group(2))
            self.replicated(lambda server: server.users.pop(key, None))
            return None
        if "FROM INFORMATION_SCHEMA.SCHEMATA" in upper:
            self.sync()   # a replica applies what its primary logged while it is looked at
            name = re.search(r"schema_name = '([^']*)'", text).group(1)
            return xml(text, [{"n": int(name in self.schemas)}])
        if "FROM INFORMATION_SCHEMA.TABLES" in upper:
            return xml(text, [{"name": name} for name in self.schemas_with_tables()])
        found = _LAST_ROW.findall(text)
        if found:
            self.sync()
            if self.benchmark_tables is None or any(int(t) > self.benchmark_tables[0] for _, t, _ in found):
                return 1146, f"Table '{found[0][0]}.sbtest{found[0][1]}' doesn't exist"
            return xml(text, [{"n": sum(int(row) <= self.benchmark_tables[1] for _, _, row in found)}])
        if upper == "SHOW REPLICA STATUS":
            self.sync()
            row = self.replica if self.replica is not None else self.replica_row()
            return xml(text, [row] if row else [])
        replication = self._replication(text, upper)
        if replication is not None:
            return replication
        if upper.startswith("SELECT ") and "GTID" in upper and "@@GLOBAL" in upper:
            self.sync()
        if upper.startswith("SELECT "):
            row = {}
            for whole, variable, alias in _SELECTED.findall(text):
                row[alias] = self.variables.get(variable.lower()) if variable else whole
            return xml(text, [row]) if row else False
        return False

    def schemas_with_tables(self) -> list:
        """The schemas holding tables, besides the system's: its own and
        those a load brought."""
        return sorted({*self.user_data, *self.loaded})

    # --- replication ---------------------------------------------------------------

    @staticmethod
    def seq(position: str) -> int:
        """The sequence number of a domain-0 position; 0 for none."""
        return int(position.rsplit("-", 1)[1]) if position else 0

    def replicated(self, change) -> None:
        """A change it logs: made on it and on its Galera peers; a replica
        gets it as it syncs."""
        for server in [self, *self.peers()]:
            change(server)
        self.write()

    def write(self) -> None:
        """A transaction of its own: logged under its server id."""
        position = f"0-{self.variables['server_id']}-{max(self.seq(self.variables['gtid_current_pos']), self.seq(self.variables['gtid_binlog_pos'])) + 1}"
        self.variables.update(gtid_binlog_pos=position, gtid_current_pos=position, gtid_binlog_state=position)

    def _primary(self):
        """The primary it replicates from and why it cannot: (server, errno)."""
        primary = self.resolve(self.master["host"])
        if primary is None or self.retrying:
            self.retrying = self.retry_later
            return None, 2003
        if primary.users.get((self.master["user"], "%")) != node_sql.native_password_hash(self.master["password"]):
            return primary, 1045
        if (self.master["user"], "%") in primary.require_ssl and self.master.get("ssl") != "1":
            return primary, 1045
        if self.seq(self.variables["gtid_current_pos"]) > self.seq(primary.variables["gtid_binlog_pos"]):
            return primary, 1236
        return primary, 0

    def sync(self) -> None:
        """A replica applies what its primary logged since it last looked."""
        if self.master is None or not self.replicating:
            return
        primary, errno = self._primary()
        if errno == 0:
            self.io_pos = primary.variables["gtid_binlog_pos"]
        if errno == 0 and self.seq(primary.variables["gtid_binlog_pos"]) > self.seq(self.variables["gtid_current_pos"]):
            position = primary.variables["gtid_binlog_pos"]
            self.variables.update(gtid_current_pos=position, gtid_slave_pos=position, gtid_binlog_pos=position,
                                  gtid_binlog_state=position)
            self.users = dict(primary.users)
            self.require_ssl = set(primary.require_ssl)
            self.schemas, self.benchmark_tables = set(primary.schemas), primary.benchmark_tables
            self.loaded = dict(primary.loaded)

    def replica_row(self):
        if self.master is None:
            return None
        primary, errno = self._primary() if self.replicating else (None, 0)
        io = "No" if not self.replicating or errno == 1236 else "Connecting" if errno else "Yes"
        errors = {2003: "error connecting to master", 1045: "Access denied for user",
                  1236: "Got fatal error 1236 from master when reading data from binary log"}
        return {"Slave_IO_Running": io, "Slave_SQL_Running": "Yes" if self.replicating else "No",
                "Last_IO_Errno": str(errno), "Last_IO_Error": errors.get(errno, ""), "Last_SQL_Errno": "0",
                "Last_SQL_Error": "", "Seconds_Behind_Master": "0" if io == "Yes" else None,
                "Master_Host": self.master["host"], "Master_Port": self.master.get("port", "3306"),
                "Master_User": self.master["user"], "Using_Gtid": self.master.get("use_gtid", "Current_Pos"),
                "Gtid_IO_Pos": self.io_pos or self.variables["gtid_current_pos"],
                "Slave_SQL_Running_State": "Slave has read all relay log",
                "Master_SSL_Allowed": "Yes" if self.master.get("ssl") == "1" else "No",
                "Master_SSL_CA_File": self.master.get("ssl_ca", ""), "Master_SSL_Cert": self.master.get("ssl_cert", ""),
                "Master_SSL_Verify_Server_Cert": "Yes" if self.master.get("ssl_verify_server_cert") == "1" else "No"}

    def boot(self, config: str) -> None:
        """What a (re)started server takes from its option file."""
        found = re.search(r"^server_id=(\d+)$", config, re.MULTILINE)
        if found:
            self.variables["server_id"] = found.group(1)
        self.variables["read_only"] = "1" if "\nread_only=ON\n" in config else "0"
        self.variables["rpl_semi_sync_master_enabled"] = "0" if "rpl_semi_sync_master_enabled=OFF" in config else (
            "1" if "rpl_semi_sync_master_enabled=ON" in config else "0")
        self.replicating = self.master is not None
        self.retrying = False

    def _replication(self, text: str, upper: str):
        if upper in ("STOP REPLICA", "STOP ALL REPLICAS"):
            self.sync()
            self.replicating = self.retrying = False
            return ""
        if upper == "START REPLICA":
            if self.master is None:
                return False
            self.replicating, self.retrying = True, False
            return ""
        if upper == "RESET REPLICA ALL":
            self.master, self.replicating = None, False
            return ""
        if upper.startswith("CHANGE MASTER"):
            options = {k.lower(): v.strip("'") for k, v in _OPTION.findall(text)}
            if options.pop("demote_to_slave", None) == "1":
                if self.seq(self.variables["gtid_binlog_pos"]) > self.seq(self.variables["gtid_slave_pos"]):
                    self.variables["gtid_slave_pos"] = self.variables["gtid_binlog_pos"]
            options["use_gtid"] = {"slave_pos": "Slave_Pos", "current_pos": "Current_Pos"}.get(
                options.get("use_gtid"), "Current_Pos")
            # options left out keep what they were, as the server does
            kept = {k: v for k, v in (self.master or {}).items() if k.startswith("ssl")}
            self.master = {**kept, **options}
            return ""
        found = _SSL_TYPE.search(text)
        if found:
            key = (found.group(1), found.group(2))
            return xml(text, [{"ssl_type": "1" if key in self.require_ssl else "0"}] if key in self.users else [])
        found = _ACCOUNT.match(text)
        if found:
            key = (found.group(2), found.group(3))
            hashed = node_sql.native_password_hash(found.group(4).replace("\\'", "'"))

            def change(server):
                if found.group(1).upper().startswith("ALTER") or key not in server.users:
                    server.users[key] = hashed
                if upper.endswith(" REQUIRE SSL"):
                    server.require_ssl.add(key)
                elif upper.endswith(" REQUIRE NONE"):
                    server.require_ssl.discard(key)

            self.replicated(change)
            return ""
        if upper.startswith("GRANT "):
            self.write()
            return ""
        found = _HASH_OF.search(text)
        if found:
            hashed = self.users.get((found.group(1), found.group(2)))
            return xml(text, [{"hash": hashed}] if hashed else [])
        if upper == "SHOW BINARY LOGS":
            return xml(text, [{"Log_name": "mariadb-bin.000001", "File_size": "330"}])
        if _BINLOG_GTID_POS.search(text):
            return xml(text, [{"position": self.binlog_start}])
        found = _GTID_WAIT.search(text)
        if found:
            self.sync()
            done = self.seq(self.variables["gtid_current_pos"]) >= self.seq(found.group(1))
            return xml(text, [{"waited": "0" if done else "-1"}])
        return None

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
    (``find``) and ``mariadb-install-db``, and a ``mariadb-backup`` seed
    from another node's server; its marker is a file of the node's
    container. The servers reach each other by their nodes' addresses. A
    server whose option file turns Galera on answers as a synced member of
    one primary component; ``grastate.dat`` is read and removed on the
    node's files, and ``--wsrep-recover`` finds that state. Answers the
    servers by node name, made as the nodes are first asked."""
    servers = _Servers()
    booted = {}
    seeds = {}

    def node_of(container) -> str:
        name = container["Name"].lstrip("/").removesuffix("-mariadb")
        return re.sub(r"-mariadb-offline-[0-9a-f]+$", "", name)

    def component(name):
        return docker.by_name(f"{name}-mariadb") if hasattr(docker, "by_name") else None

    def answering(name) -> bool:
        details = component(name)
        found = servers.get(name)
        return bool(details and details["State"]["Status"] == "running" and found and found.initialized and found.up)

    def resolve(host):
        for details in docker.containers.values():
            name = details["Name"].lstrip("/")
            networks = (details.get("NetworkSettings") or {}).get("Networks") or {}
            if any(n.get("IPAddress") == host for n in networks.values()) and answering(name):
                return servers[name]
        return None

    def of(container) -> FakeServer:
        name = node_of(container)
        if name not in servers:
            servers[name] = found = FakeServer(version)
            found.resolve = resolve
            found.peers = lambda: [s for s in servers.values() if s is not found and found.variables.get("wsrep_on")
                                   == "1" and s.variables.get("wsrep_on") == "1" and s.up and s.initialized]
        return servers[name]

    def data_files(container) -> dict:
        return docker.by_name(node_of(container))["files"]

    def sysbench(container, script: str, stdin: bytes):
        """sysbench 1.0 as it is: it ends with 0 also where it could not
        connect, saying FATAL."""
        hosts = re.search(r"--mysql-host=(\S+)", script).group(1).split(",")
        targets = [resolve(host) for host in hosts]
        if any(target is None for target in targets):
            return 0, b"FATAL: unable to connect to MySQL server on host\n", b""
        if "--mysql-ssl=on" in script and not all(f"/tmp/{name}" in container["files"]
                                                  for name in ("client-key.pem", "client-cert.pem", "cacert.pem")):
            return 0, b"FATAL: error 2026: TLS/SSL error: No such file or directory (2)\n", b""
        password = (stdin or b"").decode("utf-8").strip()
        for target in targets:
            target.sync()   # a replica has the account once it applied what its primary logged
        if any(t.users.get(("dba_benchmark", "%")) != node_sql.native_password_hash(password) for t in targets):
            return 0, b"FATAL: error 1045: Access denied for user 'dba_benchmark'@'%'\n", b""
        tables = int(re.search(r"--tables=(\d+)", script).group(1))
        rows = int(re.search(r"--table-size=(\d+)", script).group(1))
        servers.sysbench_runs.append((re.search(r"exec sysbench (\S+)", script).group(1), hosts,
                                      script.rsplit(" ", 1)[-1]))
        if script.endswith(" prepare"):
            targets[0].replicated(lambda server: setattr(server, "benchmark_tables", (tables, rows)))
            return 0, b"Creating table 'sbtest1'...\n", b""
        return 0, SYSBENCH_REPORT, b""

    class Refused(Exception):
        """What the shell answers where it fails, as its JSON lines say it."""

        def __init__(self, *texts):
            super().__init__(texts[-1])
            self.answer = 1, b"".join(json.dumps({"error": text + "\n"}).encode() + b"\n" for text in texts), b""

    def output(lines):
        return 0, b"".join(json.dumps(line).encode() + b"\n" for line in lines), b""

    def shell_session(container, argv, stdin):
        """What the shell's dump utilities do first: the password read from
        stdin, a login to the server the URI names - over TLS with the CA
        file where it is asked to - and the credentials file it is given
        read. ``(server, options, run)``: ``run`` the fields the fake's
        ``dumps`` and ``loads`` keep of every run.

        Raises:
            Refused: It failed.
        """
        options = dict(arg.split("=", 1) for arg in argv if arg.startswith("--") and "=" in arg)
        folder = (container.get("Config") or {}).get("WorkingDir") or "/"

        def path(name):   # relative names are the working directory's
            return name if name.startswith("/") else f"{folder.rstrip('/')}/{name}"

        user, _, host_port = options["--uri"].partition("@")
        host = host_port.rsplit(":", 1)[0]
        target = resolve(host)
        if target is None:
            raise Refused(f"MySQL Error 2003 (HY000): Can't connect to MySQL server on '{host}:3306'")
        if options.get("--ssl-mode") and path(options.get("--ssl-ca", "")) not in container["files"]:
            raise Refused(f"MySQL Error 2026: SSL connection error: Error while reading file {options['--ssl-ca']}")
        target.sync()
        password = (stdin or b"").decode("utf-8").strip()
        if target.users.get((user, "%")) != node_sql.native_password_hash(password):
            raise Refused(f"DBError 1045 (28000): Access denied for user '{user}'@'{host}' (using password: YES)")
        credentials = (container["files"].get(path(options["--s3CredentialsFile:str"])) or {}).get("data", b"")
        if b"aws_secret_access_key = " not in credentials:
            raise Refused("Failed to read the credentials file")
        run = {"host": host, "prefix": argv[argv.index("util") + 2], "bucket": options["--s3BucketName:str"],
               "endpoint": options.get("--s3EndpointOverride:str"), "tls": bool(options.get("--ssl-mode")),
               "threads": int(options["--threads"]), "credentials": credentials}
        return target, options, run

    def dump(container, argv, stdin):
        """The shell's util.dumpInstance to S3: the dump keeps the schemas
        the server holds tables in."""
        target, _, run = shell_session(container, argv, stdin)
        servers.dumps.append({**run, "schemas": target.schemas_with_tables()})
        return output([{"info": "Locking instance for backup\n"}, {"status": "Dump duration: 00:00:01s\n"},
                       {"status": f"Schemas dumped: {len(target.user_data)}\n"},
                       {"status": f"Tables dumped: {len(target.user_data)}\n"}, {"status": "Rows written: 2\n"},
                       {"status": "Bytes written: 17 bytes\n"}])

    def load(container, argv, stdin):
        """The shell's util.loadDump from S3 of a dump the fake wrote (or
        one put in ``servers.dumps``): it refuses schemas the server holds
        tables in already unless it drops them (``dropExistingObjects``),
        and the server logs what it loads."""
        target, options, run = shell_session(container, argv, stdin)
        prefix = run["prefix"]
        found = next((d for d in reversed(servers.dumps) if (d["bucket"], d["prefix"]) == (run["bucket"], prefix)),
                     None)
        if found is None:
            raise Refused(f"Util.loadDump: Cannot open file '{prefix}/@.json': Not Found (404)")
        replace = options.get("--dropExistingObjects:bool") == "true"
        users = options["--loadUsers:bool"] == "true"
        existing = sorted(set(found["schemas"]) & set(target.schemas_with_tables()))
        if existing and not replace:
            raise Refused(*[f"ERROR: Schema `{name}` already contains a table named `t1`" for name in existing],
                          "Util.loadDump: Duplicate objects found in destination database (MYSQLSH 53021)")
        servers.loads.append({**run, "users": users,
                              "exclude_users": json.loads(options.get("--excludeUsers:json", "null")),
                              "replace": replace, "progress": options.get("--progressFile:str")})
        if replace:
            target.user_data = [name for name in target.user_data if name not in existing]
        target.replicated(lambda server: server.loaded.update({name: prefix for name in found["schemas"]}))
        count = len(found["schemas"])
        lines = [{"info": f"Loading DDL and Data from '{prefix}' using {options['--threads']} threads.\n"}]
        lines.append({"info": f"{count} chunks (2 rows, 17 bytes) for {count} tables in {count} schemas were loaded "
                              "in 1 sec (avg throughput 17.00 B/s, 2.00 rows/s)\n"} if count else
                     {"info": "No data loaded.\n"})
        if users:
            lines.append({"info": "3 accounts were loaded\n"})
        lines += [{"info": "Total duration: 1 sec\n"}, {"info": "0 warnings were reported during the load.\n"}]
        return output(lines)

    def shell(container, argv, stdin):
        try:
            return (dump if "dump-instance" in argv else load)(container, argv, stdin)
        except Refused as e:
            return e.answer

    def commands(container, argv, stdin, user):
        if argv[:2] == ["sh", "-c"] and "exec sysbench " in argv[2]:
            return sysbench(container, argv[2], stdin)
        if argv[:1] == ["mariadb-shell"] and ("dump-instance" in argv or "load-dump" in argv):
            return shell(container, argv, stdin)
        if argv == ["nproc"]:
            return 0, b"4\n", b""
        found = of(container)
        answer = fake_tls.run(container["files"], argv, stdin)
        if answer is not None:
            return answer
        if argv[:1] == ["timeout"]:   # a bounded pipeline: what it runs
            argv = argv[argv.index("bash"):]
        if argv[:1] == ["mariadb"]:
            if container["State"]["Status"] != "running" or not found.initialized:
                return 1, b"", NO_SERVER
            starts = (container["Id"], container["State"].get("Starts", 0))   # a container made again boots
            config = (container["files"].get(server_lib.CONFIG_FILE) or {}).get("data", b"")
            if booted.get(node_of(container)) != starts:
                booted[node_of(container)] = starts
                found.boot(config.decode())
                # a server runs the release of the node image it started from
                release = images.release_of((container.get("Config") or {}).get("Image"))
                if release:
                    found.variables["version"] = f"{release}-MariaDB"
            if b"wsrep_on=ON" in config:
                found.variables["wsrep_on"] = "1"
                found.status = {"wsrep_cluster_status": "Primary", "wsrep_local_state_comment": "Synced",
                                "wsrep_cluster_state_uuid": GALERA_UUID, "wsrep_last_committed": "0",
                                "wsrep_ready": "ON", "wsrep_connected": "ON"}
            return found.run(stdin or b"")
        if argv[:2] == ["find", server_lib.DATA_DIR] and "-printf" in argv:
            return 0, "".join(f"{entry}\n" for entry in found.data).encode(), b""
        if argv[:2] == ["find", server_lib.DATA_DIR] and "-delete" in argv:
            found.data, found.initialized = [], False
            files = data_files(container)
            for path in [p for p in files if p.startswith(server_lib.DATA_DIR + "/")]:
                del files[path]
            return 0, b"", b""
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
            found.data = list(INSTALLED)
            return 0, b"Installing MariaDB/MySQL system tables\n", b""
        if argv[:2] == ["chown", "-R"]:
            return 0, b"", b""
        if argv[:1] == [f"{server_lib.SERVER_HOME}/bin/mariadb-upgrade"]:
            if container["State"]["Status"] != "running":
                return 1, b"", NO_SERVER
            version = found.variables["version"]
            if found.upgraded == version:
                return 0, f"This installation of MariaDB is already upgraded to {version}.\n".encode(), b""
            found.upgraded = version
            return 0, b"Phase 1/8: Checking and upgrading mysql database\n", b""
        if argv[:3] == ["bash", "-o", "pipefail"]:
            script = argv[-1]
            if "OPENSSL" in script and not fake_tls.holds_tls(container["files"]):
                return 1, b"", b"socat: E SSL_CTX_use_certificate_file(): error:No such file or directory\n"
            if "--backup" in script:   # the donor sends to the address it names
                address = re.search(r"(?:TCP|OPENSSL):([0-9.]+):", script).group(1)
                seeds[address] = found
                return 0, b"", b""
            return 0, b"", b""         # the member receives
        if argv[:1] == [f"{server_lib.SERVER_HOME}/bin/mariadb-backup"] and "--prepare" in argv:
            networks = (docker.by_name(node_of(container)).get("NetworkSettings") or {}).get("Networks") or {}
            donor = next((seeds.pop(n["IPAddress"]) for n in networks.values() if n.get("IPAddress") in seeds), None)
            if donor is None:
                return 1, b"", b"mariadb-backup: no backup in /var/lib/mysql\n"
            found.initialized, found.data = True, list(INSTALLED)
            found.users, found.require_ssl = dict(donor.users), set(donor.require_ssl)
            position = donor.variables["gtid_binlog_pos"]
            found.variables.update(gtid_current_pos=position, gtid_slave_pos=position, gtid_binlog_pos="",
                                   gtid_binlog_state="")
            found.master, found.replicating = None, False
            data_files(container)[f"{server_lib.DATA_DIR}/mariadb_backup_binlog_info"] = {
                "data": f"mariadb-bin.000001\t330\t{position}\n".encode(), "mode": 0o640, "uid": 0, "gid": 0}
            return 0, b"completed OK!\n", b""
        return None

    docker.commands = commands
    return servers


class _Servers(dict):
    """:func:`serve`'s servers by node name, with the ``sysbench_runs`` the
    benchmark's client made: ``(script, hosts, command)`` in order, the
    ``dumps`` the backup's client wrote and the ``loads`` the restore's
    client ran."""

    def __init__(self):
        super().__init__()
        self.sysbench_runs = []
        self.dumps = []
        self.loads = []
