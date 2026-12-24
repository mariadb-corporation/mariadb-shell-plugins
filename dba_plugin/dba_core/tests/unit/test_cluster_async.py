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

"""Tests for the async set's rules on node access alone: which member is
the writer, what keeps a member from replicating, the seed's commands."""

# cSpell:ignore MariaDB mbstream socat

import pytest

from dba_plugin.dba_core.lib.access.base import Result
from dba_plugin.dba_core.lib.access.fake import FakeAccess, FakeNodes, fake_node
from dba_plugin.dba_core.lib.cluster import async_provision, async_set, async_topology, engine, node_sql, tls
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.tests.fake_cloud import FakeTask
from dba_plugin.dba_core.tests.fake_server import FakeServer

NAMES = ["db-1", "db-2", "db-3"]
ADDRESSES = {"db-1": "10.0.0.1", "db-2": "10.0.0.2", "db-3": "10.0.0.3"}
REPL = async_topology.account("secret")


def nodes() -> engine.Nodes:
    fake = FakeNodes([fake_node(n, group="db", index=i, set="main", private_address=ADDRESSES[n])
                      for i, n in enumerate(NAMES, 1)])
    return engine.Nodes(fake.nodes, fake.access)


def replica(host="10.0.0.1", **fields) -> node_sql.ReplicaStatus:
    row = {"Slave_IO_Running": "Yes", "Slave_SQL_Running": "Yes", "Master_Host": host, "Master_Port": "3306",
           "Master_User": async_topology.REPLICATION_USER, "Using_Gtid": "Slave_Pos", "Last_IO_Errno": "0",
           "Last_SQL_Errno": "0", **fields}
    return node_sql.replica_status_of(row)


def reading(read_only=True, source=None, binlog="", answered=True):
    if not answered:
        return node_sql.MemberReading({"node": "x"}, error=DbaError("gone"))
    return node_sql.MemberReading({"node": "x", "state": "online"}, read_only=read_only, replica=source,
                                  gtid={"binlog_pos": binlog, "current_pos": binlog, "slave_pos": ""})


@pytest.mark.parametrize("readings, writer", [
    # the member with read_only off
    ({"db-1": reading(), "db-2": reading(False), "db-3": reading(source=replica("10.0.0.2"))}, "db-2"),
    # a primary that restarted read-only: the one the others replicate from
    ({"db-1": reading(binlog="0-10-5"), "db-2": reading(source=replica()), "db-3": reading(source=replica())},
     "db-1"),
    # the primary does not answer: a fresh member is not taken for it
    ({"db-1": reading(answered=False), "db-2": reading(source=replica()), "db-3": reading()}, None),
    # a new set: the first member, or the one holding transactions
    ({"db-1": reading(), "db-2": reading(), "db-3": reading()}, "db-1"),
    ({"db-1": reading(), "db-2": reading(binlog="0-11-1"), "db-3": reading()}, "db-2"),
    # a new set with a member that does not answer yet: no writer is guessed
    ({"db-1": reading(), "db-2": reading(answered=False), "db-3": reading()}, None),
])
def test_the_writer_is_read_from_the_members(readings, writer):
    assert async_set.writer_of("main", nodes(), NAMES, readings) == writer


@pytest.mark.parametrize("readings, message", [
    ({"db-1": reading(False), "db-2": reading(False), "db-3": reading()}, "`db-1` and `db-2` of `main` all take"),
    ({"db-1": reading(binlog="0-10-3"), "db-2": reading(binlog="0-11-2"), "db-3": reading()},
     "the engine cannot tell which is the primary"),
])
def test_an_unclear_writer_is_refused(readings, message):
    with pytest.raises(DbaError, match=message):
        async_set.writer_of("main", nodes(), NAMES, readings)


@pytest.mark.parametrize("status, problem", [
    (replica(), None),
    (replica(Slave_IO_Running="Connecting", Last_IO_Errno="2003"), None),  # the primary is down: wait
    (None, "none"),
    (replica("10.0.0.9"), "elsewhere"),
    (replica(Master_User="someone"), "elsewhere"),
    (replica(Using_Gtid="No"), "elsewhere"),
    (replica(Slave_IO_Running="Connecting", Last_IO_Errno="1045"), "login"),
    (replica(Slave_IO_Running="No", Slave_SQL_Running="No"), "stopped"),
    (replica(Slave_IO_Running="No", Last_IO_Errno="1236"), "broken"),
    (replica(Slave_SQL_Running="No", Last_SQL_Errno="1062"), "broken"),
])
def test_what_keeps_a_member_from_replicating(status, problem):
    assert async_topology.replica_problem(status, "10.0.0.1", REPL) == problem


def test_every_member_logs_what_it_applies_and_only_a_set_of_several_has_semi_sync():
    one = async_set.member_config({}, "0.0.0.0", 10, 1)
    three = async_set.member_config({}, "0.0.0.0", 10, 3)
    assert "log_slave_updates=ON" in one and "log_slave_updates=ON" in three
    assert "rpl_semi_sync" not in one and "read_only=ON" not in one
    assert "rpl_semi_sync_master_wait_point=AFTER_SYNC" in three and "read_only=ON" in three


def test_the_primary_is_configured_first():
    assert async_topology.configuration_order(NAMES, "db-2") == ["db-2", "db-1", "db-3"]


def test_the_seed_streams_over_tls_from_the_donor_to_the_member_on_its_private_address():
    donor = FakeAccess(fake_node("db-1", private_address="10.0.0.1"))
    member = FakeAccess(fake_node("db-2", private_address="10.0.0.2"))
    files = (f"cert={tls.CERT_FILE},key={tls.KEY_FILE},cafile={tls.CA_FILE},verify=1")
    member.expect("run", as_root=True, component=None, answer=0,
                  argv=lambda argv: argv[:9] == ["timeout", "-k", "10", "3600", "bash", "-o", "pipefail", "-c",
                                                 argv[-1]]
                  and ("socat -u -T 600 OPENSSL-LISTEN:4444,reuseaddr,accept-timeout=180,bind=10.0.0.2,"
                       f"{files} STDOUT") in argv[-1]
                  and "/opt/mariadb/bin/mbstream -x -C /var/lib/mysql" in argv[-1])
    donor.expect("run", as_root=True, component="mariadb", answer=0,
                 argv=lambda argv: argv[0] == "timeout" and "--backup --stream=mbstream" in argv[-1]
                 and f"OPENSSL:10.0.0.2:4444,retry=180,interval=1,{files}" in argv[-1])
    assert async_provision.copy(donor, member, tls=True) is True
    donor.assert_done()
    member.assert_done()


def test_a_plain_seed_runs_between_containers_only():
    donor = FakeAccess(fake_node("db-1", private_address="10.0.0.1"))
    member = FakeAccess(fake_node("db-2", private_address="10.0.0.2"))
    donor.is_container = member.is_container = True
    member.expect("run", answer=0, argv=lambda argv: "TCP-LISTEN:4444" in argv[-1] and "OPENSSL" not in argv[-1])
    donor.expect("run", answer=0, argv=lambda argv: "TCP:10.0.0.2:4444" in argv[-1])
    assert async_provision.copy(donor, member) is True
    member.assert_done()


def test_a_seed_without_tls_is_refused_on_vms_before_anything_is_touched():
    donor = FakeAccess(fake_node("db-1", private_address="10.0.0.1"))
    member = FakeAccess(fake_node("db-2", private_address="10.0.0.2"))
    stages = engine.Stages(FakeTask())
    with pytest.raises(DbaError, match="Seeding `db-2` copies a member's data over the network, which on VMs runs "
                                       "only over TLS: set the set's `tls` to `on` or `required`"):
        async_provision.seed(stages, donor, member)
    assert stages.records == [] and member.calls == [] and donor.calls == [], "its server was not even stopped"
    with pytest.raises(DbaError, match="only over TLS"):
        async_provision.copy(donor, member)
    member.is_container = True   # one end on a VM is enough to refuse
    with pytest.raises(DbaError, match="only over TLS"):
        async_provision.seed(stages, donor, member)


def test_rebuilding_a_member_on_vms_without_tls_is_refused(monkeypatch):
    nodes = engine.Nodes([fake_node(f"db-{i}", private_address=f"10.0.0.{i}", set="main", group="db", index=i)
                              for i in (1, 2)], lambda node: FakeAccess(node).stub("run", answer=0))
    monkeypatch.setattr(async_set, "_read", lambda nodes, names: {n: reading(read_only=n != "db-1") for n in names})
    monkeypatch.setattr(async_set, "_password", lambda *args: ("secret", False))
    stages = engine.Stages(FakeTask())
    with pytest.raises(DbaError, match="Seeding `db-2` .* only over TLS"):
        async_set.rebuild_member(stages, "main", {"kind": "async", "tls": "off"}, nodes.node("db-2"), nodes, None)
    assert not [r for r in stages.records if r["name"].startswith("Stop")]


def test_a_failed_copy_says_where_it_failed():
    donor = FakeAccess(fake_node("db-1", private_address="10.0.0.1"))
    member = FakeAccess(fake_node("db-2", private_address="10.0.0.2"))
    member.expect("run", answer=Result(1, b"", b"socat: accept timed out\n"))
    donor.expect("run", answer=Result(0))
    with pytest.raises(DbaError, match="Receiving the data of `db-1` on `db-2` failed: socat: accept timed out"):
        async_provision.copy(donor, member, tls=True)


@pytest.mark.parametrize("content, position", [
    (b"mariadb-bin.000003\t389\t0-10-42\n", "0-10-42"),
    (b"mariadb-bin.000001\t330\n", ""),  # the donor never wrote
])
def test_the_prepared_backup_names_where_the_member_starts(content, position):
    member = FakeAccess(fake_node("db-2", private_address="10.0.0.2"))
    member.stub("run", answer=0)
    member.expect("get_file", path="/var/lib/mysql/mariadb_backup_binlog_info", answer=content)
    member.expect("put_file", path="/var/lib/mysql/.dba-initialized", owner="mysql")
    assert async_provision.prepare(member) == position


def test_a_member_starts_from_the_backup_position_or_from_the_start():
    member = FakeAccess(fake_node("db-2"))
    FakeServer().stub_on(member)
    async_topology.configure_replica(member, "10.0.0.1", REPL, gtid_slave_pos="0-10-42")
    statements = b"".join(call.get("stdin") or b"" for method, call in member.calls if method == "run").decode()
    assert "SET GLOBAL gtid_slave_pos = '0-10-42'" in statements
    assert "MASTER_USE_GTID = current_pos" in statements and "START REPLICA" in statements


def test_a_primary_counts_its_binary_log_as_applied():
    # its last transaction came from another server, and gtid_slave_pos was cleared:
    # gtid_current_pos, which mariadb-backup records, would miss the domain
    member = FakeAccess(fake_node("db-1"))
    server = FakeServer()
    server.variables.update(gtid_binlog_pos="0-12-9", gtid_binlog_state="0-10-8,0-12-9", gtid_current_pos="",
                            gtid_slave_pos="")
    server.stub_on(member)
    assert async_topology.configure_primary(member, REPL) is True
    assert server.variables["gtid_slave_pos"] == "0-12-9"


def test_the_offered_actions_are_those_the_kind_carries_out():
    from dba_plugin.dba_core.lib.topology import catalogue as cat, options
    offered = options.offered_actions(cat.KIND_ASYNC)
    assert set(engine.actions(cat.KIND_ASYNC)) == {"switchover", "failover"} <= set(offered)
    assert "switchover" not in options.offered_actions(cat.KIND_GALERA), "galera has no switchover yet"
