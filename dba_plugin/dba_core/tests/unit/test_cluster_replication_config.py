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
# Translated from mariadb-operator, pkg/controller/replication/config_test.go,
# at the commit named in lib/cluster/operator/UPSTREAM. Copyright (c) 2023
# MariaDB plc, MIT licence; see lib/cluster/operator/LICENSE.

"""Tests for an async replication member's configuration file.

Upstream reads its inputs from environment variables, so its tests also
cover texts that are no number or flag; here the inputs are typed, and
those cases check that a value of the wrong type is refused.
"""

# cSpell:ignore MariaDB basename

import pytest

from dba_plugin.dba_core.lib.cluster import replication_config as rc
from dba_plugin.dba_core.lib.general import DbaError

_HEAD = "[mariadb]\nlog_bin\nlog_basename=mariadb\n"


# operator: pkg/controller/replication/config_test.go TestNewReplicationConfig
@pytest.mark.parametrize("args, want", [
    ({"gtid_strict_mode": "foo"}, None),
    ({"semi_sync": "foo"}, None),
    ({"semi_sync": True, "semi_sync_master_timeout": "foo"}, None),
    ({"server_id": "foo"}, None),
    ({"sync_binlog": "foo"}, None),
    ({}, _HEAD + "server_id=10\n"),
    ({"semi_sync": True}, _HEAD + "rpl_semi_sync_master_enabled=ON\nrpl_semi_sync_slave_enabled=ON\nserver_id=10\n"),
    ({"gtid_strict_mode": True, "semi_sync": True, "semi_sync_master_wait_point": "AFTER_SYNC", "sync_binlog": 1},
     _HEAD + "gtid_strict_mode\nrpl_semi_sync_master_enabled=ON\nrpl_semi_sync_slave_enabled=ON\n"
             "rpl_semi_sync_master_wait_point=AFTER_SYNC\nserver_id=10\nsync_binlog=1\n"),
    ({"gtid_strict_mode": True, "semi_sync": True, "semi_sync_master_timeout": 5000, "sync_binlog": 1},
     _HEAD + "gtid_strict_mode\nrpl_semi_sync_master_enabled=ON\nrpl_semi_sync_slave_enabled=ON\n"
             "rpl_semi_sync_master_timeout=5000\nserver_id=10\nsync_binlog=1\n"),
    ({"semi_sync": True, "semi_sync_master_wait_no_slave": False},
     _HEAD + "rpl_semi_sync_master_enabled=ON\nrpl_semi_sync_slave_enabled=ON\n"
             "rpl_semi_sync_master_wait_no_slave=OFF\nserver_id=10\n"),
    ({"semi_sync": True, "semi_sync_master_wait_no_slave": True},
     _HEAD + "rpl_semi_sync_master_enabled=ON\nrpl_semi_sync_slave_enabled=ON\n"
             "rpl_semi_sync_master_wait_no_slave=ON\nserver_id=10\n"),
    ({"gtid_domain_id": 1}, _HEAD + "gtid_domain_id=1\nserver_id=10\n"),
    ({"server_id": rc.server_id(2, 100)}, _HEAD + "server_id=102\n"),
    ({"gtid_strict_mode": True, "gtid_domain_id": 1, "server_id": 100, "semi_sync": True,
      "semi_sync_master_timeout": 5000, "semi_sync_master_wait_point": "AFTER_SYNC",
      "semi_sync_master_wait_no_slave": False, "sync_binlog": 1},
     _HEAD + "gtid_strict_mode\ngtid_domain_id=1\nrpl_semi_sync_master_enabled=ON\nrpl_semi_sync_slave_enabled=ON\n"
             "rpl_semi_sync_master_timeout=5000\nrpl_semi_sync_master_wait_point=AFTER_SYNC\n"
             "rpl_semi_sync_master_wait_no_slave=OFF\nserver_id=100\nsync_binlog=1\n"),
    ({"semi_sync": True, "semi_sync_boot_as_replica": True},
     _HEAD + "read_only=ON\nrpl_semi_sync_master_enabled=OFF\nrpl_semi_sync_slave_enabled=ON\nserver_id=10\n"),
    ({"gtid_strict_mode": True, "gtid_domain_id": 1, "server_id": 100, "semi_sync": True,
      "semi_sync_master_timeout": 5000, "semi_sync_master_wait_point": "AFTER_SYNC",
      "semi_sync_master_wait_no_slave": True, "semi_sync_boot_as_replica": True, "sync_binlog": 1},
     _HEAD + "gtid_strict_mode\ngtid_domain_id=1\nread_only=ON\nrpl_semi_sync_master_enabled=OFF\n"
             "rpl_semi_sync_slave_enabled=ON\nrpl_semi_sync_master_timeout=5000\n"
             "rpl_semi_sync_master_wait_point=AFTER_SYNC\nrpl_semi_sync_master_wait_no_slave=ON\nserver_id=100\n"
             "sync_binlog=1\n"),
    ({"semi_sync": True, "semi_sync_boot_as_replica": False},
     _HEAD + "rpl_semi_sync_master_enabled=ON\nrpl_semi_sync_slave_enabled=ON\nserver_id=10\n"),
    ({"semi_sync": True, "semi_sync_boot_as_replica": "foo"}, None),
    ({"semi_sync": False, "semi_sync_boot_as_replica": True}, _HEAD + "server_id=10\n"),
    # Not upstream: values the server would not take.
    ({"semi_sync": True, "semi_sync_master_wait_point": "AFTER_LUNCH"}, None),
    ({"server_id": 0}, None),
    ({"log_basename": "my logs"}, None),
    ({"sync_binlog": -1}, None),
])
def test_config_file(args, want):
    args = {"log_basename": "mariadb", "server_id": rc.server_id(rc.node_index("mariadb-0"))} | args
    if want is None:
        with pytest.raises(DbaError):
            rc.config_file(**args)
    else:
        assert rc.config_file(**args) == want


# operator: pkg/controller/replication/config_test.go TestGtidDomainID
@pytest.mark.parametrize("value, valid", [
    (None, True), (0, True), (42, True), (999999, True), ("foo", False), (3.14, False), (" 42 ", False),
    (True, False), (-1, False), (2**32, False),
])
def test_gtid_domain_id(value, valid):
    if valid:
        rc.config_file(log_basename="mariadb", server_id=10, gtid_domain_id=value)
    else:
        with pytest.raises(DbaError):
            rc.config_file(log_basename="mariadb", server_id=10, gtid_domain_id=value)


# operator: pkg/controller/replication/config_test.go TestServerIDStartIndex
@pytest.mark.parametrize("start, valid", [(0, True), (100, True), (999999, True), ("foo", False), (3.14, False),
                                          (" 10 ", False)])
def test_server_id_start(start, valid):
    if valid:
        assert rc.server_id(1, start) == start + 1
    else:
        with pytest.raises(DbaError):
            rc.server_id(1, start)


# operator: pkg/controller/replication/config_test.go TestServerID
@pytest.mark.parametrize("name, start, want", [
    ("mariadb-0", 10, 10), ("mariadb-1", 10, 11), ("mariadb-2", 10, 12), ("mariadb-0", 100, 100),
    ("mariadb-1", 100, 101), ("mariadb-5", 0, 5), ("mariadb-99", 10, 109), ("foo", 10, None),
    ("mariadb", 10, None),
    # Not upstream: our node names, and server id 0, which replicas refuse.
    ("shop-test-db-3", 10, 13), ("db-x", 10, None), ("mariadb-0", 0, None),
])
def test_server_id(name, start, want):
    if want is None:
        with pytest.raises(DbaError):
            rc.server_id(rc.node_index(name), start)
    else:
        assert rc.server_id(rc.node_index(name), start) == want


@pytest.mark.parametrize("name, want", [
    ("db-007", 7), ("db-9223372036854775807", 9223372036854775807),
    # As upstream's Atoi: no index past 64 bits.
    ("db-9223372036854775808", None),
])
def test_node_index(name, want):
    if want is None:
        with pytest.raises(DbaError):
            rc.node_index(name)
    else:
        assert rc.node_index(name) == want


def test_server_ids_number_a_new_set_from_start():
    assert rc.server_ids(["a-db-1", "a-db-2", "b-db-1"]) == {"a-db-1": 10, "a-db-2": 11, "b-db-1": 12}
    assert rc.server_ids(["a-db-1", "b-db-1"], start=100) == {"a-db-1": 100, "b-db-1": 101}


def test_server_ids_keep_what_members_hold():
    held = {"a-db-1": 10, "a-db-2": 11, "b-db-1": 12}
    # a node added to the first group does not move the second group's ids
    assert rc.server_ids(["a-db-1", "a-db-2", "a-db-3", "b-db-1"], held) == {
        "a-db-1": 10, "a-db-2": 11, "a-db-3": 13, "b-db-1": 12}
    # a removed member's id is free again; nobody else's changes
    assert rc.server_ids(["a-db-1", "b-db-1", "b-db-2"], {"a-db-1": 10, "b-db-1": 12}) == {
        "a-db-1": 10, "b-db-1": 12, "b-db-2": 11}


def test_server_ids_number_a_repeated_or_invalid_id_anew():
    assert rc.server_ids(["x-1", "x-2", "x-3"], {"x-1": 10, "x-2": 10, "x-3": None}) == {
        "x-1": 10, "x-2": 11, "x-3": 12}
    assert rc.server_ids(["x-1", "x-2"], {"x-1": 0, "x-2": "11"}) == {"x-1": 10, "x-2": 11}
    assert rc.server_ids(["x-1"], {"x-1": True}) == {"x-1": 10}


def test_server_ids_refuse_repeated_members_and_running_out():
    with pytest.raises(DbaError, match="named once"):
        rc.server_ids(["x-1", "x-1"])
    with pytest.raises(DbaError, match="no server id"):
        rc.server_ids(["x-1", "x-2"], {"x-1": 2**32 - 1}, start=2**32 - 1)
