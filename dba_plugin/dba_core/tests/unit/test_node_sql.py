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

"""Tests for the engine's SQL on a node: the client command, the XML answer,
the errors, the quoting, the typed functions and the status readers.

The answers under ``node_sql/<series>/`` are what the ``mariadb`` client of
the Linux server packages 11.8.10, 12.3.4 and 13.2.1 wrote with the options
of ``node_sql.CLIENT_OPTIONS``: an async primary/replica pair and a
three-node Galera cluster, run in containers.
"""

# cSpell:ignore MariaDB wsrep gtid xsi Galera repl garbd Synced Desynced mariabackup

from pathlib import Path

import pytest

from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable, Result
from dba_plugin.dba_core.lib.access.fake import FakeAccess
from dba_plugin.dba_core.lib.cluster import node_sql as ns
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import status

ANSWERS = Path(__file__).parent / "node_sql"
SERIES = ("11.8", "12.3", "13.2")
COMMAND = ["mariadb", "--batch", "--xml", "--skip-print-query-on-error", "--binary-as-hex",
           "--default-character-set=utf8mb4"]


def answer(name: str, series: str = "13.2") -> bytes:
    return (ANSWERS / series / name).read_bytes()


def xml(statement: str, *rows) -> bytes:
    """One result set as the client writes it; a value None is NULL."""
    body = "".join("\n  <row>\n" + "".join(
        f'\t<field name="{k}" xsi:nil="true" />\n' if v is None else f'\t<field name="{k}">{v}</field>\n'
        for k, v in row.items()) + "  </row>\n" for row in rows)
    return (f'<?xml version="1.0"?>\n\n<resultset statement="{statement}" '
            f'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">{body}</resultset>\n').encode()


def node(name="db-1", *answers, stdin=None):
    """A FakeAccess on ``name`` answering one client call per answer, each
    checked to be the client command, as root, on the mariadb component."""
    access = FakeAccess({"name": name})
    for one in answers:
        match = {"argv": COMMAND, "as_root": True, "component": "mariadb"}
        if stdin is not None:
            match["stdin"] = stdin
        access.expect("run", answer=one, **match)
    return access


def sent(access, call: int = 0) -> str:
    """What a call got on stdin."""
    return access.calls[call][1]["stdin"].decode()


# --- The client and its answer ----------------------------------------------------------

def test_the_command_reads_stdin_and_answers_xml_as_root():
    access = node("db-1", xml("SELECT 1", {"1": "1"}), stdin=b"SELECT 1;\n")
    assert ns.execute(access, "SELECT 1") == [ns.ResultSet("SELECT 1", ("1",), [{"1": "1"}])]
    access.assert_done()
    assert access.calls[0][1]["timeout"] == ns.DEFAULT_TIMEOUT


def test_a_client_names_its_program_socket_and_option_file():
    client = ns.Client(program="/opt/mariadb/bin/mariadb", socket="/run/mysqld/mysqld.sock",
                       defaults_file="/etc/mysql/dba.cnf")
    assert client.argv() == ["/opt/mariadb/bin/mariadb", "--defaults-file=/etc/mysql/dba.cnf", *COMMAND[1:],
                             "--socket=/run/mysqld/mysqld.sock"]


def test_statements_end_with_a_semicolon_each_on_their_line():
    assert ns.script(["SELECT 1;", " SHOW STATUS "]) == b"SELECT 1;\nSHOW STATUS;\n"
    for wrong in ([], [""], "  ", [1]):
        with pytest.raises(DbaError, match="non-empty list"):
            ns.script(wrong)


def test_a_backslash_takes_no_backslash_escapes_out_of_the_session_first():
    text = ns.script("SELECT 'a\\\\b'").decode()
    assert text.splitlines()[0].startswith("SET SESSION sql_mode = TRIM(BOTH ',' FROM REPLACE(")
    assert "NO_BACKSLASH_ESCAPES" in text.splitlines()[0] and "\\" not in text.splitlines()[0]
    assert text.splitlines()[1] == "SELECT 'a\\\\b';"


@pytest.mark.parametrize("series", SERIES)
def test_every_series_answers_replica_status_completely(series):
    sets = ns.parse(answer("replica-status.xml", series))
    assert [s.statement for s in sets] == ["SHOW REPLICA STATUS",
                                           "SELECT @@global.gtid_current_pos AS gtid_current_pos"]
    row = sets[0].first()
    assert len(sets[0].columns) == {"11.8": 54, "12.3": 56, "13.2": 56}[series]  # 12.3 adds two
    assert row["Slave_IO_Running"] == "Yes" and row["SQL_Remaining_Delay"] is None
    assert row["Gtid_IO_Pos"] == sets[1].first()["gtid_current_pos"]


def test_null_empty_escapes_newlines_and_several_result_sets():
    sets = ns.parse(answer("multi.xml"))
    assert [s.statement for s in sets] == [sets[0].statement, "SELECT 2 AS two", "SELECT @x AS x"]
    assert sets[0].rows == [{"one": "1", "nothing": None, "empty": "", "special": "a<b>&\"'c",
                             "nl": "line1\nline2", "u": "u00e9"}]
    assert [s.rows for s in sets[1:]] == [[{"two": "2"}], [{"x": "1"}]]


def test_an_empty_result_has_no_rows_and_no_columns():
    assert ns.parse(answer("primary-replica-status.xml")) == [ns.ResultSet("SHOW REPLICA STATUS")]
    assert ns.parse(b"") == []


def test_binary_values_come_as_hex_and_control_characters_through():
    assert ns.parse(answer("binary-hex.xml"))[0].rows == [{"t": "a", "bin": "0x00FF", "ctl": "x\x01y", "b2": "0x62"}]


def test_what_is_not_the_clients_xml_is_refused():
    with pytest.raises(DbaError, match="did not answer in XML"):
        ns.parse(b"mariadb: unknown option")
    with pytest.raises(DbaError, match="could not be read"):
        ns.parse(b'<?xml version="1.0"?>\n<resultset><row>')
    with pytest.raises(DbaError, match="where a <resultset> was expected"):
        ns.parse(b'<?xml version="1.0"?>\n<other/>')
    with pytest.raises(DbaError, match="document type"):
        ns.parse(b'<?xml version="1.0"?>\n<!DOCTYPE x [<!ENTITY a "b">]><resultset/>')


def test_a_failed_statement_is_an_sql_error_keeping_what_came_before():
    access = node("db-1", Result(1, answer("syntax-error.xml"), answer("syntax-error.stderr")))
    with pytest.raises(ns.SqlError) as raised:
        ns.execute(access, ["SELECT 1", "SELEC oops", "SELECT 2"])
    e = raised.value
    assert (e.code, e.state, e.line, e.node, e.exit_code) == (1064, "42000", 2, "db-1", 1)
    assert e.message.startswith("You have an error in your SQL syntax")
    assert [s.rows for s in e.result_sets] == [[{"1": "1"}]]
    assert str(e).startswith("MariaDB error 1064 (42000) on `db-1`: You have an error")
    assert not e.server_down


def test_a_server_that_does_not_answer_is_down():
    access = node("db-1", Result(1, b"", answer("no-server.stderr")))
    with pytest.raises(ns.SqlError) as raised:
        ns.execute(access, "SELECT 1")
    assert raised.value.code == 2002 and raised.value.line is None and raised.value.server_down


def test_a_client_that_did_not_run_is_an_sql_error_without_a_code():
    access = node("db-1", Result(127, b"", b"sh: 1: mariadb: not found\n"))
    with pytest.raises(ns.SqlError, match="The SQL client failed on `db-1`: sh: 1: mariadb: not found") as raised:
        ns.execute(access, "SELECT 1")
    assert raised.value.code is None
    assert "exit code 3" in str(ns.error(b"", exit_code=3))


def test_secrets_are_masked_in_errors():
    stderr = b"ERROR 1064 (42000) at line 1: ... near 's3cret' oops' at line 1\n"
    access = node("db-1", Result(1, b"", stderr))
    with pytest.raises(ns.SqlError) as raised:
        ns.execute(access, "CREATE USER x IDENTIFIED BY 's3cret' oops", secrets=["s3cret", None, ""])
    assert "s3cret" not in str(raised.value) and "****" in raised.value.message


def test_secrets_are_masked_as_literals_write_them_and_where_the_server_cut_them():
    secret = "pa'ss\\word-" + "x" * 90
    cut = "MASTER_PASSWORD = 'pa''ss\\\\word-" + "x" * 50
    stderr = f"ERROR 1064 (42000) at line 1: You have an error ... near '{cut}' at line 1\n".encode()
    access = node("db-1", Result(1, b"", stderr))
    with pytest.raises(ns.SqlError) as raised:
        ns.change_master(access, "10.0.0.1", "repl", secret)
    assert "pa''ss" not in str(raised.value) and "xxxxx" not in str(raised.value)
    assert "near '****' at line 1" in raised.value.message
    assert ns._mask("pa''ss\\\\word and pa'ss\\word", ["pa'ss\\word"]) == "**** and ****"


def test_error_lines_count_the_callers_statements_only():
    stderr = b"ERROR 1064 (42000) at line 3: You have an error\n"
    access = node("db-1", Result(1, b"", stderr))
    with pytest.raises(ns.SqlError) as raised:
        ns.execute(access, ["SELECT 'a\\\\b'", "SELEC oops"])
    assert raised.value.line == 2


def test_node_failures_pass_through():
    access = FakeAccess().expect("run", raises=NodeUnreachable("gone")).expect("run", raises=NodeTimeout("slow"))
    with pytest.raises(NodeUnreachable):
        ns.execute(access, "SELECT 1")
    with pytest.raises(NodeTimeout):
        ns.execute(access, "SELECT 1", timeout=5)
    assert access.calls[1][1]["timeout"] == 5


# --- Quoting ----------------------------------------------------------------------------

@pytest.mark.parametrize("value, quoted", [
    ("plain", "'plain'"), ("it's", "'it''s'"), ("a\\b", "'a\\\\b'"), ("nul\0", "'nul\\0'"), ("^Z\x1a", "'^Z\\Z'"),
    ("%_", "'%_'"), ("", "''"), (None, "NULL"), (True, "1"), (False, "0"), (42, "42"), (-1, "-1"),
])
def test_literals(value, quoted):
    assert ns.literal(value) == quoted


def test_what_is_no_literal_or_identifier_is_refused():
    for value in (1.5, b"x", ["x"]):
        with pytest.raises(DbaError, match="cannot be written"):
            ns.literal(value)
    for name in ("", "a\0b", None):
        with pytest.raises(DbaError, match="no SQL identifier"):
            ns.identifier(name)


def test_identifiers_and_accounts():
    assert ns.identifier("we`ird name") == "`we``ird name`"
    assert ns.account("repl", "10.0.0.%") == "'repl'@'10.0.0.%'"
    assert ns.account("o'brien") == "'o''brien'@'%'"
    with pytest.raises(DbaError, match="user name"):
        ns.account("")
    with pytest.raises(DbaError, match="has a host"):
        ns.account("repl", "")


# --- Variables, status, GTIDs -----------------------------------------------------------

def test_variables_by_name_case_insensitive_unknown_left_out():
    access = node("db-1", answer("some-variables.xml"))
    variables = ns.global_variables(access, ["read_only", "GTID_CURRENT_POS", "gtid_domain_id", "server_id", "nope"])
    assert variables == {"gtid_current_pos": "", "gtid_domain_id": "0", "read_only": "OFF", "server_id": "1"}
    assert sent(access) == ("SHOW GLOBAL VARIABLES WHERE Variable_name IN "
                            "('read_only', 'gtid_current_pos', 'gtid_domain_id', 'server_id', 'nope');\n")
    assert ns.global_variables(FakeAccess(), []) == {}
    with pytest.raises(DbaError, match="no system variable name"):
        ns.global_variables(FakeAccess(), ["x; DROP"])


@pytest.mark.parametrize("series", SERIES)
def test_galera_status_by_pattern(series):
    access = node("db-2", answer("n2-wsrep-status.xml", series))
    variables = ns.global_status(access, like="wsrep%")
    assert sent(access) == "SHOW GLOBAL STATUS LIKE 'wsrep%';\n"
    assert len(variables) == 74
    assert variables["wsrep_cluster_status"] == "Primary" and variables["wsrep_local_state_comment"] == "Synced"


def test_one_variable_and_read_only():
    access = node("db-1", xml("x", {"read_only": "1"}), xml("x", {"read_only": "0"}), xml("x"))
    assert ns.read_only(access) is True
    assert sent(access) == "SELECT @@global.read_only AS `read_only`;\n"
    assert ns.read_only(access) is False
    assert ns.system_variable(access, "read_only") is None


def test_setting_globals():
    access = node("db-1", *[b""] * 5)
    ns.set_read_only(access, True)
    ns.set_read_only(access, False)
    ns.set_global(access, "max_connections", 500)
    ns.set_global(access, "wsrep_provider_options", "gcache.size=1G")
    ns.set_semi_sync_master(access, True)
    assert [sent(access, i) for i in range(5)] == [
        "SET GLOBAL read_only = ON;\n", "SET GLOBAL read_only = OFF;\n", "SET GLOBAL max_connections = 500;\n",
        "SET GLOBAL wsrep_provider_options = 'gcache.size=1G';\n",
        "SET GLOBAL rpl_semi_sync_master_enabled = ON;\n"]


def test_semi_sync():
    access = node("db-1", xml("x", {"rpl_semi_sync_master_enabled": "1"}),
                  xml("x", {"Variable_name": "Rpl_semi_sync_master_clients", "Value": "2"}), b"")
    assert ns.semi_sync_master_enabled(access) is True
    assert ns.semi_sync_master_clients(access) == 2
    ns.set_semi_sync_replica(access, False)
    assert sent(access, 2) == "SET GLOBAL rpl_semi_sync_slave_enabled = OFF;\n"


def test_gtid_positions_in_one_call():
    access = node("db-1", answer("gtid.xml"))
    assert ns.gtid_positions(access) == {"current_pos": "", "binlog_pos": "", "binlog_state": "", "slave_pos": "",
                                         "domain_id": 0, "strict_mode": False}
    assert sent(access).startswith("SELECT @@global.gtid_current_pos AS gtid_current_pos, @@global.gtid_binlog_pos")


def test_gtid_changes():
    access = node("db-1", *[b""] * 4)
    ns.set_gtid_slave_pos(access, "0-1-42, 1-2-7")
    ns.reset_gtid_slave_pos(access)
    ns.reset_binlog_state(access, "0-1-42")
    ns.set_gtid_strict_mode(access, True)
    assert [sent(access, i) for i in range(4)] == [
        "SET GLOBAL gtid_slave_pos = '0-1-42, 1-2-7';\n", "SET GLOBAL gtid_slave_pos = '';\n",
        "RESET MASTER;\nSET GLOBAL gtid_binlog_state = '0-1-42';\n", "SET GLOBAL gtid_strict_mode = ON;\n"]
    for wrong in ("0-1", "x'; DROP", 7):
        with pytest.raises(DbaError, match="list of GTIDs"):
            ns.set_gtid_slave_pos(FakeAccess(), wrong)
    with pytest.raises(DbaError, match="empty"):
        ns.set_gtid_slave_pos(FakeAccess(), "")
    with pytest.raises(DbaError, match="empty"):
        ns.reset_binlog_state(FakeAccess(), " ")


def test_waiting_for_a_position():
    access = node("db-2", xml("x", {"waited": "0"}), answer("gtid-wait.xml"), xml("x", {"waited": None}))
    assert ns.wait_for_gtid(access, "0-1-5", 10) is True
    assert sent(access) == "SELECT MASTER_GTID_WAIT('0-1-5', 10.0) AS waited;\n"
    assert access.calls[0][1]["timeout"] == 10 + ns.DEFAULT_TIMEOUT
    assert ns.wait_for_gtid(access, "0-1-100", 1) is False
    with pytest.raises(DbaError, match="answered None"):
        ns.wait_for_gtid(access, "0-1-100", 1)
    for seconds in (0, float("inf"), float("nan")):
        with pytest.raises(DbaError, match="positive"):
            ns.wait_for_gtid(access, "0-1-100", seconds)


# --- Replication ------------------------------------------------------------------------

@pytest.mark.parametrize("series", SERIES)
def test_a_running_replica(series):
    access = node("db-2", answer("replica-status.xml", series))
    status_ = ns.replica_status(access)
    assert sent(access) == "SHOW REPLICA STATUS;\nSELECT @@global.gtid_current_pos AS gtid_current_pos;\n"
    assert status_.running and status_.io_state == "Yes" and status_.sql_state == "Yes"
    assert (status_.last_io_errno, status_.last_sql_errno, status_.seconds_behind) == (0, 0, 0)
    assert (status_.master_host, status_.master_port, status_.using_gtid) == ("127.0.0.1", 3306, "Slave_Pos")
    assert status_.gtid_io_pos == status_.gtid_current_pos == "0-1-5"
    assert status_.fields["Master_User"] == "repl"


def test_replica_errors():
    io = ns.replica_status(node("db-2", answer("replica-status-io-error.xml")))
    assert io.io_state == "Connecting" and io.io_running is True and io.last_io_errno == 2003
    assert io.seconds_behind is None, "a NULL Seconds_Behind_Master is never 0"
    assert "Connection refused" in io.last_io_error
    sql = ns.replica_status(node("db-2", answer("replica-status-sql-error.xml")))
    assert sql.sql_running is False and not sql.running and sql.last_sql_errno == 1062


def test_a_server_replicating_from_no_one_has_no_replica_status():
    assert ns.replica_status(node("db-1", answer("primary-replica-status.xml"))) is None


def test_named_connections_are_literals():
    access = node("db-2", xml("x"), *[b""] * 3)
    assert ns.replica_status(access, connection="it's") is None
    ns.start_replica(access, "east")
    ns.stop_replica(access)
    ns.reset_replica(access, "east", forget=False)
    assert [sent(access, i).splitlines()[0] for i in range(4)] == [
        "SHOW REPLICA 'it''s' STATUS;", "START REPLICA 'east';", "STOP REPLICA;", "RESET REPLICA 'east';"]
    with pytest.raises(DbaError, match="no replica connection name"):
        ns.start_replica(FakeAccess(), "x" * 65)


def test_all_replicas_and_connected_replicas():
    replicas = ns.all_replicas_status(node("db-2", answer("all-replicas-status.xml")))
    assert len(replicas) == 1 and replicas[0].connection == "" and replicas[0].running
    assert replicas[0].sql_running_state.startswith("Slave has read all relay log")
    assert ns.has_connected_replicas(node("db-1", answer("processlist.xml")))
    assert not ns.has_connected_replicas(node("db-1", xml("SHOW PROCESSLIST", {"Command": "Query"})))
    access = node("db-1", b"")
    ns.stop_all_replicas(access)
    assert sent(access) == "STOP ALL REPLICAS;\n"


def test_change_master_keeps_the_password_off_the_command_line():
    password = "pa'ss\\word"
    access = node("db-2", b"")
    ns.change_master(access, "10.0.0.2", "repl", password, retry_seconds=5)
    call = access.calls[0][1]
    assert password not in " ".join(call["argv"])
    assert sent(access).splitlines() == [
        ns.script("x\\").decode().splitlines()[0],
        "CHANGE MASTER TO MASTER_HOST = '10.0.0.2', MASTER_PORT = 3306, MASTER_USER = 'repl', "
        "MASTER_PASSWORD = 'pa''ss\\\\word', MASTER_CONNECT_RETRY = 5, MASTER_USE_GTID = current_pos;"]


def test_change_master_masks_the_password_in_its_error():
    access = node("db-2", Result(1, b"", b"ERROR 1064 (42000) at line 1: near 'pw-1' at line 1\n"))
    with pytest.raises(ns.SqlError) as raised:
        ns.change_master(access, "10.0.0.2", "repl", "pw-1")
    assert "pw-1" not in str(raised.value)


def test_change_master_demotes_and_uses_tls():
    statement = ns.change_master_statement("db-1", "repl", "pw", port=3307, connection="a", demote=True,
                                           ssl={"cert": "/etc/dba/tls/node.crt", "key": "/etc/dba/tls/node.key",
                                                "ca": "/etc/dba/tls/ca.crt"})
    assert statement == (
        "CHANGE MASTER 'a' TO MASTER_SSL = 1, MASTER_SSL_CERT = '/etc/dba/tls/node.crt', "
        "MASTER_SSL_KEY = '/etc/dba/tls/node.key', MASTER_SSL_CA = '/etc/dba/tls/ca.crt', "
        "MASTER_SSL_VERIFY_SERVER_CERT = 1, MASTER_HOST = 'db-1', MASTER_PORT = 3307, MASTER_USER = 'repl', "
        "MASTER_PASSWORD = 'pw', MASTER_USE_GTID = slave_pos, MASTER_DEMOTE_TO_SLAVE = 1")


@pytest.mark.parametrize("kwargs, message", [
    ({"host": ""}, "host"), ({"password": ""}, "user and password"), ({"port": 0}, "no port"),
    ({"use_gtid": "CurrentPos"}, "use_gtid"), ({"ssl": {"cert": "/c"}}, "cert"),
    ({"retry_seconds": 0}, "retry_seconds"),
])
def test_change_master_refuses_what_is_missing(kwargs, message):
    arguments = {"host": "db-1", "user": "repl", "password": "pw", **kwargs}
    with pytest.raises(DbaError, match=message):
        ns.change_master_statement(arguments.pop("host"), arguments.pop("user"), arguments.pop("password"),
                                   **arguments)


# --- Accounts ---------------------------------------------------------------------------

def test_account_statements():
    assert ns.create_user_statement("repl", "10.0.0.%", password="pw", max_connections=10) == (
        "CREATE USER IF NOT EXISTS 'repl'@'10.0.0.%' IDENTIFIED VIA mysql_native_password USING PASSWORD('pw') "
        "WITH MAX_USER_CONNECTIONS 10")
    assert ns.create_user_statement("sst", "localhost", password="pw", unix_socket=True, require_ssl=True) == (
        "CREATE USER IF NOT EXISTS 'sst'@'localhost' IDENTIFIED VIA unix_socket OR mysql_native_password "
        "USING PASSWORD('pw') REQUIRE SSL")
    assert ns.create_user_statement("app") == "CREATE USER IF NOT EXISTS 'app'@'%' ACCOUNT LOCK PASSWORD EXPIRE"
    assert ns.alter_user_statement("app", "%", unix_socket=True) == "ALTER USER 'app'@'%' IDENTIFIED VIA unix_socket"
    assert ns.alter_user_statement("app", require_ssl=True) == "ALTER USER 'app'@'%' REQUIRE SSL"
    assert ns.alter_user_statement("app", require_ssl=False) == "ALTER USER 'app'@'%' REQUIRE NONE"
    assert ns.grant_statement(["replication slave"], "repl", "%") == "GRANT REPLICATION SLAVE ON *.* TO 'repl'@'%'"
    assert ns.grant_statement("SELECT", "app", database="sh`op", table="*", grant_option=True) == (
        "GRANT SELECT ON `sh``op`.* TO 'app'@'%' WITH GRANT OPTION")
    for wrong in ([], ["SELECT; DROP"], "1"):
        with pytest.raises(DbaError, match="Privileges"):
            ns.grant_statement(wrong, "app")
    with pytest.raises(DbaError, match="non-empty"):
        ns.create_user_statement("app", password="")
    with pytest.raises(DbaError, match="whole number"):
        ns.create_user_statement("app", password="pw", max_connections=-1)


def test_ensure_account_creates_or_updates_and_grants_in_one_call():
    access = node("db-1", b"", b"")
    ns.ensure_replication_account(access, "repl", "10.0.0.%", "pw")
    assert sent(access).splitlines() == [
        "CREATE USER IF NOT EXISTS 'repl'@'10.0.0.%' IDENTIFIED VIA mysql_native_password USING PASSWORD('pw');",
        "ALTER USER 'repl'@'10.0.0.%' IDENTIFIED VIA mysql_native_password USING PASSWORD('pw') REQUIRE NONE;",
        "GRANT REPLICATION SLAVE ON *.* TO 'repl'@'10.0.0.%';"]
    ns.ensure_sst_account(access, "sst", unix_socket=True)
    assert sent(access, 1).splitlines()[-1] == (
        "GRANT RELOAD, PROCESS, LOCK TABLES, BINLOG MONITOR ON *.* TO 'sst'@'localhost';")
    with pytest.raises(DbaError, match="needs a password or a socket login"):
        ns.ensure_sst_account(access, "sst")


def test_user_functions():
    access = node("db-1", xml("x", {"n": "1"}), xml("x", {"n": "0"}), *[b""] * 4)
    assert ns.user_exists(access, "repl", "%") is True
    assert sent(access) == "SELECT COUNT(*) AS n FROM mysql.global_priv WHERE User = 'repl' AND Host = '%';\n"
    assert ns.user_exists(access, "nobody") is False
    ns.create_user(access, "app", "%", password="pw")
    ns.alter_user(access, "app", "%", password="pw2")
    ns.grant(access, ["SELECT", "INSERT"], "app", database="shop")
    ns.drop_user(access, "app")
    assert [sent(access, i) for i in range(2, 6)] == [
        "CREATE USER IF NOT EXISTS 'app'@'%' IDENTIFIED VIA mysql_native_password USING PASSWORD('pw');\n",
        "ALTER USER 'app'@'%' IDENTIFIED VIA mysql_native_password USING PASSWORD('pw2');\n",
        "GRANT SELECT, INSERT ON `shop`.* TO 'app'@'%';\n", "DROP USER IF EXISTS 'app'@'%';\n"]


def test_revoking_a_grant_that_is_not_there_is_no_error():
    missing = Result(1, b"", b"ERROR 1141 (42000) at line 1: There is no such grant defined for user 'app'\n")
    access = node("db-1", missing, b"", Result(1, b"", b"ERROR 1045 (28000): Access denied\n"))
    ns.revoke(access, "SELECT", "app")
    ns.revoke(access, ["ALL PRIVILEGES"], "app", grant_option=True)
    assert sent(access) == "REVOKE SELECT ON *.* FROM 'app'@'%';\n"
    assert sent(access, 1) == "REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'app'@'%';\n"
    with pytest.raises(ns.SqlError, match="1045"):
        ns.revoke(access, "SELECT", "app", database="shop", grant_option=True)
    assert sent(access, 2) == "REVOKE SELECT, GRANT OPTION ON `shop`.* FROM 'app'@'%';\n"


def test_the_state_transfer_account():
    access = node("db-1", b"")
    ns.set_wsrep_sst_auth(access, "sst", "pw")
    assert sent(access) == "SET GLOBAL wsrep_sst_auth = 'sst:pw';\n"
    with pytest.raises(DbaError, match="without `:`"):
        ns.set_wsrep_sst_auth(access, "a:b", "pw")


# --- Galera -----------------------------------------------------------------------------

def wsrep_answers(series="13.2", status_name="n2-wsrep-status.xml", info_name="n1-wsrep-info.xml",
                  wsrep_on="1") -> bytes:
    return answer(status_name, series) + xml("x", {"wsrep_on": wsrep_on}) + answer(info_name, series)


@pytest.mark.parametrize("series", SERIES)
def test_wsrep_status_with_the_wsrep_info_tables(series):
    access = node("db-2", wsrep_answers(series))
    wsrep = ns.wsrep_status(access)
    assert sent(access).splitlines() == [
        "SHOW GLOBAL STATUS LIKE 'wsrep%';", "SELECT @@global.wsrep_on AS wsrep_on;",
        "SELECT * FROM information_schema.WSREP_MEMBERSHIP ORDER BY `INDEX`;",
        "SELECT * FROM information_schema.WSREP_STATUS;"]
    assert (wsrep.on, wsrep.view, wsrep.local_state, wsrep.ready, wsrep.connected) == (
        True, "primary", "Synced", True, True)
    assert (wsrep.cluster_size, wsrep.last_committed) == (3, 3) and wsrep.local_index in (0, 1, 2)
    assert wsrep.position == f"{wsrep.cluster_state_uuid}:3"
    assert wsrep.provider_version.startswith("26.4.")
    assert sorted(m["NAME"] for m in wsrep.membership) == ["node1", "node2", "node3"]
    assert wsrep.info["CLUSTER_STATUS"] == "primary" and wsrep.info["NODE_STATUS"] == "synced"


def test_wsrep_status_without_the_wsrep_info_plugin():
    stdout = answer("n2-wsrep-status.xml") + xml("x", {"wsrep_on": "1"})
    access = node("db-2", Result(1, stdout, answer("no-wsrep-info.stderr")))
    wsrep = ns.wsrep_status(access)
    assert wsrep.view == "primary" and wsrep.membership is None and wsrep.info is None
    access = node("db-2", Result(1, b"", answer("no-wsrep-info.stderr")))
    with pytest.raises(ns.SqlError, match="1109"):
        ns.wsrep_status(access, info=False)


def test_a_node_alone_is_outside_the_primary_component():
    wsrep = ns.wsrep_status(node("db-1", wsrep_answers(status_name="alone-n1-wsrep-status.xml",
                                                       info_name="alone-n1-wsrep-info.xml")))
    assert (wsrep.view, wsrep.local_state, wsrep.ready, wsrep.cluster_size) == (
        "non_primary", "Initialized", False, 1)
    assert wsrep.info["CLUSTER_STATUS"] == "non-primary"


def test_a_server_without_galera():
    wsrep = ns.wsrep_status_of({"wsrep_cluster_status": "Disconnected", "wsrep_cluster_conf_id": "-1",
                                "wsrep_last_committed": "-1"}, "0")
    assert (wsrep.on, wsrep.view, wsrep.position) == (False, "disconnected", None)


# --- Status readers ---------------------------------------------------------------------

def member_answers(read_only="0", version="11.8.10-MariaDB-log", tail=b"") -> bytes:
    return xml("x", {"version": version, "read_only": read_only}) + answer("gtid.xml") + tail


def test_an_async_writer_and_its_replicas():
    writer = ns.read_member(node("db-1", member_answers("0", tail=answer("primary-replica-status.xml"))), "async")
    assert writer.member == {"id": "db-1/mariadb", "node": "db-1", "role": "writer", "state": "online",
                             "detail": None, "position": None, "view": None}
    assert writer.version == "11.8.10" and writer.read_only is False and writer.replica is None
    access = node("db-2", member_answers("1", "12.3.4-MariaDB", answer("replica-status.xml")))
    reader = ns.read_member(access, "async")
    assert sent(access).splitlines()[-1] == "SHOW REPLICA STATUS;"
    assert reader.member["role"] == "reader" and reader.member["state"] == "online"
    assert reader.version == "12.3.4" and reader.replica.running


@pytest.mark.parametrize("name, state, detail", [
    ("replica-status-io-error.xml", "error", "error connecting to master"),
    ("replica-status-sql-error.xml", "error", "Error 'Duplicate entry"),
    ("primary-replica-status.xml", "error", "It replicates from no primary."),
])
def test_async_readers_that_do_not_replicate(name, state, detail):
    reading = ns.read_member(node("db-2", member_answers("1", tail=answer(name))), "async")
    assert reading.member["state"] == state and reading.member["detail"].startswith(detail)


def test_async_reader_states_from_the_threads():
    def replica(**kwargs):
        base = dict(connection="", io_state="Yes", sql_state="Yes", io_running=True, sql_running=True,
                    last_io_errno=0, last_io_error=None, last_sql_errno=0, last_sql_error=None, seconds_behind=0,
                    master_host="db-1", master_port=3306, using_gtid="Slave_Pos", gtid_io_pos="0-1-5",
                    sql_running_state=None, gtid_current_pos="0-1-5")
        return ns.ReplicaStatus(**{**base, **kwargs})

    def state(**kwargs):
        entry = ns.async_member("db-2", read_only=True, replica=replica(**kwargs))
        return entry["state"], entry["detail"]

    assert state() == ("online", None)
    assert state(seconds_behind=ns.CATCHING_UP_SECONDS) == ("joining", "60 seconds behind the primary.")
    assert state(io_state="Connecting") == ("joining", "Connecting to the primary.")
    assert state(io_state="Preparing", io_running=False) == ("joining", "Preparing to replicate.")
    assert state(io_state="No", io_running=False) == ("error", "Replication is stopped.")
    assert ns.async_member("db-2", read_only=True, replica=replica())["position"] == "0-1-5"


@pytest.mark.parametrize("series", SERIES)
def test_galera_members(series):
    access = node("db-2", member_answers("1") + wsrep_answers(series))
    reading = ns.read_member(access, "galera")
    assert sent(access).splitlines()[2:] == [
        "SHOW GLOBAL STATUS LIKE 'wsrep%';", "SELECT @@global.wsrep_on AS wsrep_on;",
        "SELECT * FROM information_schema.WSREP_MEMBERSHIP ORDER BY `INDEX`;",
        "SELECT * FROM information_schema.WSREP_STATUS;"]
    assert reading.member == {"id": "db-2/mariadb", "node": "db-2", "role": "reader", "state": "online",
                              "detail": "Synced", "position": reading.wsrep.position, "view": "primary"}


def test_a_galera_member_without_wsrep_info_is_still_read():
    stdout = member_answers("0") + answer("n2-wsrep-status.xml") + xml("x", {"wsrep_on": "1"})
    reading = ns.read_member(node("db-1", Result(1, stdout, answer("no-wsrep-info.stderr"))), "galera")
    assert reading.member["role"] == "writer" and reading.member["state"] == "online"
    assert reading.wsrep.membership is None


@pytest.mark.parametrize("local_state, state", [
    ("Synced", "online"), ("Donor/Desynced", "donor"), ("Joining: receiving State Transfer", "joining"),
    ("Joined", "joining"), ("Initialized", "error"),
])
def test_galera_member_states(local_state, state):
    wsrep = ns.wsrep_status_of({"wsrep_cluster_status": "Primary", "wsrep_local_state_comment": local_state}, "ON")
    assert ns.galera_member("db-1", wsrep, read_only=True)["state"] == state


def test_a_galera_member_outside_the_primary_component_or_with_galera_off():
    alone = ns.read_member(node("db-1", member_answers("0") + wsrep_answers(
        status_name="alone-n1-wsrep-status.xml", info_name="alone-n1-wsrep-info.xml")), "galera")
    assert alone.member["state"] == "error" and alone.member["view"] == "non_primary"
    assert alone.member["detail"] == "Outside the primary component (non-Primary, Initialized)."
    off = ns.galera_member("db-1", ns.wsrep_status_of({}, "OFF"), read_only=False)
    assert (off["state"], off["view"], off["role"]) == ("error", "disconnected", "writer")


@pytest.mark.parametrize("failure, state", [
    (NodeUnreachable("gone"), "unreachable"), (NodeTimeout("slow"), "unknown"),
    (Result(1, b"", answer("no-server.stderr")), "offline"),
    (Result(1, b"", b"ERROR 1045 (28000): Access denied for user 'root'@'localhost'\n"), "unknown"),
    (Result(0, b"garbage"), "unknown"),
])
def test_a_member_that_cannot_be_read(failure, state):
    access = FakeAccess({"name": "db-3"})
    if isinstance(failure, Exception):
        access.expect("run", raises=failure)
    else:
        access.expect("run", answer=failure)
    reading = ns.read_member(access, "galera")
    assert reading.member["state"] == state and reading.member["role"] == "reader"
    assert reading.error is not None and reading.version is None


def test_arbiters_are_read_from_the_primary_components_membership():
    synced = ns.read_member(node("node1", member_answers("0") + wsrep_answers(info_name="two-n1-wsrep-info.xml")),
                            "galera")
    entries = ns.arbiter_members([synced], {"node2": "node2/garbd", "mgmt-1": "mgmt-1/garbd"})
    assert [(e["node"], e["role"], e["state"], e["view"]) for e in entries] == [
        ("mgmt-1", "arbiter", "unreachable", None), ("node2", "arbiter", "online", "primary")]
    unknown = ns.arbiter_members([], {"mgmt-1": "mgmt-1/garbd"})
    assert unknown[0]["state"] == "unknown" and unknown[0]["id"] == "mgmt-1/garbd"


def test_set_readings_feed_the_status_builder():
    readings = [
        ns.read_member(node("db-1", member_answers("0", "12.3.4-MariaDB") + wsrep_answers()), "galera"),
        ns.read_member(node("db-2", member_answers("1", "11.8.10-MariaDB") + wsrep_answers()), "galera"),
        ns.read_member(FakeAccess({"name": "db-3"}).expect("run", raises=NodeUnreachable("gone")), "galera"),
    ]
    reading = ns.set_reading(readings)
    assert reading["version"] == "11.8.10" and reading["failover_candidates"] is None
    built = status.build(
        deployment_id="dp-1", name="shop/test", vendor="hetzner", vendor_name="Hetzner", deployed_revision="r",
        file_revision="r", read_at="now", operation=None,
        nodes=[{"name": f"db-{i}", "group": "db", "state": "ready", "private_address": None, "public_address": None,
                "components": ["mariadb"]} for i in (1, 2, 3)],
        sets={"main": {"kind": "galera", "version": "11.8"}}, readings={"sets": {"main": reading}})
    main = built["sets"]["main"]
    assert (main["state"], main["tolerates"], main["writer"], main["version"]) == (
        "no_tolerance", 0, "db-1", "11.8.10")
    assert [m["state"] for m in main["members"]] == ["online", "online", "unreachable"]


def test_an_async_set_reading_carries_its_failover_candidates():
    writer = ns.read_member(node("db-1", member_answers("0", tail=answer("primary-replica-status.xml"))), "async")
    reader = ns.read_member(node("db-2", member_answers("1", tail=answer("replica-status.xml"))), "async")
    reading = ns.set_reading([writer, reader], failover_candidates=1)
    assert reading["failover_candidates"] == 1
    state, tolerates, _ = status.set_state("async", reading["members"], reading["failover_candidates"])
    assert (state, tolerates) == ("ok", 1)
    assert ns.set_reading([])["version"] is None


def test_values():
    assert [ns.as_bool(v) for v in ("ON", "yes", "1", "OFF", "No", "0", "", None, "maybe")] == [
        True, True, True, False, False, False, None, None, None]
    assert [ns.as_int(v) for v in ("3", " -1 ", "", None, "x")] == [3, -1, None, None, None]


def test_an_account_password_is_compared_by_its_hash():
    assert ns.native_password_hash("secret") == "*14E65567ABDB5135D0CFD9A70B3032C179A49EE7"
    statement = ("SELECT JSON_VALUE(Priv, '$.authentication_string') AS hash FROM mysql.global_priv "
                 "WHERE User = 'repl' AND Host = '%'")
    access = node("db-1", xml(statement, {"hash": "*14E65567ABDB5135D0CFD9A70B3032C179A49EE7"}))
    assert ns.account_has_password(access, "repl", "%", "secret") is True
    assert b"secret" not in access.calls[0][1]["stdin"], "the password never reaches the node"
    assert ns.account_has_password(node("db-1", xml(statement)), "repl", "%", "secret") is False


def test_whether_the_binary_logs_reach_back_to_an_empty_server():
    logs = xml("SHOW BINARY LOGS", {"Log_name": "mariadb-bin.000003", "File_size": "330"})
    start = "SELECT BINLOG_GTID_POS('mariadb-bin.000003', 4) AS position"
    assert ns.binary_logs_complete(node("db-1", logs, xml(start, {"position": ""}))) is True
    assert ns.binary_logs_complete(node("db-1", logs, xml(start, {"position": "0-10-7"}))) is False
    assert ns.binary_logs_complete(node("db-1", xml("SHOW BINARY LOGS"))) is False
