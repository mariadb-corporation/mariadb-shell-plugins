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
# Translated from mariadb-operator,
# pkg/controller/galera/recovery_status_test.go, at the commit named in
# lib/cluster/operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT licence;
# see lib/cluster/operator/LICENSE.

"""Tests for a Galera recovery's status and its choice of bootstrap source.

The upstream cases are written compactly: a node's reading is
``(uuid, seqno, safe_to_bootstrap)`` for its state file and ``(uuid,
seqno)`` for its recovered position, ``U`` the cluster's UUID and ``Z`` the
all-zero one; the nodes are g0, g1 and g2, in that order.
"""

# cSpell:ignore MariaDB seqno seqnos

from datetime import datetime, timedelta, timezone

import pytest

from dba_plugin.dba_core.lib.cluster import galera_recovery_state as grs
from dba_plugin.dba_core.lib.cluster.galera_state import ZERO_UUID, Bootstrap, GaleraState
from dba_plugin.dba_core.lib.general import DbaError

U = "f7f695b6-5000-11ef-8b0d-87e9e0e7b347"
Z = ZERO_UUID
NODES = ["g0", "g1", "g2"]


def status(state=None, recovered=None) -> grs.RecoveryStatus:
    return grs.RecoveryStatus({n: GaleraState("2.1", *s) for n, s in (state or {}).items()},
                              {n: Bootstrap(*b) for n, b in (recovered or {}).items()})


# operator: pkg/controller/galera/recovery_status_test.go TestRecoveryStatusGetSet
def test_get_and_set():
    rs = grs.RecoveryStatus()
    states = {"g0": GaleraState("2.1", U, 3, False), "g1": GaleraState("2.1", U, 6, True),
              "g2": GaleraState("2.1", U, 1, True)}
    for node, state in states.items():
        rs.set_state(node, state)
    assert rs.state("g1") == states["g1"] and rs.state("foo-0") is None
    recovered = {"g0": Bootstrap(U, 2), "g1": Bootstrap(U, 3), "g2": Bootstrap(U, 9)}
    for node, bootstrap in recovered.items():
        rs.set_recovered(node, bootstrap)
    assert rs.recovered("g0") == recovered["g0"] and rs.recovered("foo-1") is None
    expected = {"state": {n: {"version": "2.1", "uuid": s.uuid, "seqno": s.seqno,
                              "safe_to_bootstrap": s.safe_to_bootstrap} for n, s in states.items()},
                "recovered": {n: {"uuid": b.uuid, "seqno": b.seqno} for n, b in recovered.items()}}
    assert rs.as_dict() == expected
    rs.set_nodes_restarted(True)
    assert rs.as_dict() == expected | {"nodes_restarted": True}


# operator: pkg/controller/galera/recovery_status_test.go TestRecoveryStatusIsComplete
@pytest.mark.parametrize("nodes, state, recovered, complete", [
    ([], None, None, False),                                                                   # no status
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False)}, {"g0": (U, 1), "g1": (U, 1)}, False),  # missing pods
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False), "g2": (U, 1, True)}, None, True),      # safe to bootstrap
    (NODES, {"g0": (U, -1, False), "g1": (U, -1, False), "g2": (U, 1, True)}, None, True),
    (NODES, {"g0": (Z, -1, False), "g1": (Z, -1, False), "g2": (U, 1, True)},
     {"g0": (Z, -1), "g1": (Z, -1), "g2": (U, 1)}, True),                                     # with skipped pods
    (NODES, {"g0": (Z, -1, True), "g1": (Z, -1, True), "g2": (Z, -1, True)},
     {"g0": (Z, -1), "g1": (Z, -1), "g2": (Z, -1)}, False),                                   # only empty positions
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False)}, None, False),                         # partial state
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False), "g2": (U, 1, False)}, None, True),     # full state
    (NODES, None, {"g0": (U, 1), "g2": (U, 1)}, False),                                       # partially recovered
    (NODES, None, {"g0": (U, 1), "g1": (U, 1), "g2": (U, 1)}, True),                          # fully recovered
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False)}, {"g0": (U, 1)}, False),               # incomplete
    (NODES, {"g0": (U, 1, False), "g1": (U, -1, False)}, {"g2": (U, 1)}, False),              # incomplete seqnos
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False)}, {"g2": (U, 1)}, True),                # complete
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False)}, {"g1": (U, 1), "g2": (U, 1)}, True),  # with intersection
    (NODES, {"g0": (U, -1, False), "g1": (U, 1, False), "g2": (U, 1, False)},
     {"g0": (U, 1), "g1": (U, 1), "g2": (U, 1)}, True),                                       # fully complete
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False), "g2": (Z, -1, False)},
     {"g0": (U, 1), "g1": (U, 1), "g2": (Z, -1)}, True),                                      # some skipped
    (NODES, {"g0": (Z, -1, False), "g1": (Z, -1, False), "g2": (Z, -1, False)},
     {"g0": (Z, -1), "g1": (Z, -1), "g2": (Z, -1)}, False),                                   # all skipped
    (NODES, {"g0": (Z, -1, False), "g1": (Z, -1, False), "g2": (Z, -1, False)},
     {"g0": (U, 1), "g1": (U, 1), "g2": (U, 1)}, True),                                       # from all zero UUIDs
    (NODES, {"g0": (U, -1, False), "g1": (U, -1, False), "g2": (U, -1, False)},
     {"g0": (Z, 1), "g1": (Z, 1), "g2": (Z, 1)}, True),                                       # all zero UUIDs
    (NODES, {"g0": (U, -1, False), "g1": (U, -1, False), "g2": (U, -1, False)},
     {"g0": (Z, 0), "g1": (Z, 1), "g2": (Z, 1)}, True),                                       # and a zero seqno
])
def test_is_complete(nodes, state, recovered, complete):
    assert status(state, recovered).is_complete(nodes) is complete


# operator: pkg/controller/galera/recovery_status_test.go TestRecoveryStatusBootstrapSource
@pytest.mark.parametrize("nodes, state, recovered, force, source", [
    ([], None, None, None, None),                                                              # no status
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False)}, {"g0": (U, 1), "g1": (U, 1)}, None, None),  # missing pods
    (NODES, {"g0": (U, 1, True), "g1": (U, 1, False)}, {"g1": (U, 1), "g2": (U, 1)}, "g0",
     grs.BootstrapSource("g0")),                                                               # force bootstrap
    (NODES, {"g0": (U, 1, True), "g1": (U, 1, False)}, {"g1": (U, 1), "g2": (U, 1)}, "g5", None),
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, True)}, {"g0": (U, 1)}, None,
     grs.BootstrapSource("g1", Bootstrap(U, 1))),                                              # safe to bootstrap
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False)}, {"g0": (U, 1)}, None, None),          # incomplete recovery
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False)}, {"g2": (U, 1)}, None,
     grs.BootstrapSource("g2", Bootstrap(U, 1))),                                              # partially recovered
    (NODES, {"g0": (U, 4, False), "g1": (U, 8, False)}, {"g2": (U, 6)}, None,
     grs.BootstrapSource("g1", Bootstrap(U, 8))),
    (NODES, {"g0": (U, 4, True), "g1": (U, 8, False)}, {"g2": (U, 6)}, None,
     grs.BootstrapSource("g1", Bootstrap(U, 8))),                                              # ...and safe to bootstrap
    (NODES, {"g0": (Z, -1, False), "g1": (Z, -1, True), "g2": ("8489ec18-246a-11f1-b580-d6b7feec7abb", 9318958, True)},
     None, None, grs.BootstrapSource("g2", Bootstrap("8489ec18-246a-11f1-b580-d6b7feec7abb", 9318958))),  # issue 1701
    (NODES, {"g0": (U, 4, True), "g1": (Z, -1, False), "g2": (Z, -1, False)},
     {"g1": (Z, -1), "g2": (Z, -1)}, None, grs.BootstrapSource("g0", Bootstrap(U, 4))),      # with skipped pods
    (NODES, {"g0": (U, 1, False), "g1": (U, 1, False), "g2": (U, 1, False)},
     {"g0": (U, 1), "g1": (U, 1), "g2": (U, 1)}, None, grs.BootstrapSource("g2", Bootstrap(U, 1))),  # fully recovered
    (NODES, {"g0": (U, 3, False), "g1": (U, 6, False), "g2": (U, 1, False)},
     {"g0": (U, 2), "g1": (U, 3), "g2": (U, 9)}, None, grs.BootstrapSource("g2", Bootstrap(U, 9))),
    (NODES, {"g0": (U, 3, False), "g1": (U, 6, True), "g2": (U, 1, False)},
     {"g0": (U, 2), "g1": (U, 3), "g2": (U, 9)}, None, grs.BootstrapSource("g2", Bootstrap(U, 9))),
    (NODES, {"g0": (U, 3, False), "g1": (Z, -1, False), "g2": (Z, -1, False)},
     {"g0": (U, 3), "g1": (Z, -1), "g2": (Z, -1)}, None, grs.BootstrapSource("g0", Bootstrap(U, 3))),
    (NODES, {"g0": (U, -1, False), "g1": (U, -1, False), "g2": (U, -1, False)},
     {"g0": (Z, 1), "g1": (Z, 1), "g2": (Z, 1)}, None, grs.BootstrapSource("g2", Bootstrap(Z, 1))),  # zero UUIDs
    (NODES, {"g0": (U, -1, False), "g1": (U, -1, False), "g2": (U, -1, False)},
     {"g0": (Z, 0), "g1": (Z, 1), "g2": (Z, 1)}, None, grs.BootstrapSource("g2", Bootstrap(Z, 1))),
])
def test_bootstrap_source(nodes, state, recovered, force, source):
    rs = status(state, recovered)
    if source is None:
        with pytest.raises(DbaError):
            rs.bootstrap_source(nodes, force)
    else:
        assert rs.bootstrap_source(nodes, force) == source


# operator: pkg/controller/galera/recovery_status_test.go TestRecoveryStatusPodsRestarted
def test_nodes_restarted():
    rs = grs.RecoveryStatus()
    assert not rs.nodes_restarted()
    rs.set_nodes_restarted(True)
    assert rs.nodes_restarted()
    rs.reset_bootstrap()
    assert not rs.nodes_restarted()


def test_bootstrap_and_its_timeout():
    rs = grs.RecoveryStatus()
    started = datetime(2027, 1, 12, 9, 0, tzinfo=timezone.utc)
    assert not rs.is_bootstrapping() and not rs.bootstrap_timed_out(now=started + timedelta(hours=1))
    rs.set_bootstrapping("g1", now=started)
    assert rs.is_bootstrapping() and rs.bootstrap_node() == "g1"
    assert not rs.bootstrap_timed_out(now=started + timedelta(minutes=10))
    assert rs.bootstrap_timed_out(now=started + timedelta(minutes=10, seconds=1))
    assert rs.bootstrap_timed_out(timedelta(seconds=3), now=started + timedelta(seconds=4))
    rs.reset_bootstrap()
    assert not rs.is_bootstrapping()


def test_the_status_survives_its_json():
    rs = status({"g0": (U, 3, False)}, {"g1": (U, 4)})
    rs.set_bootstrapping("g1", now=datetime(2027, 1, 12, 9, 0, tzinfo=timezone.utc))
    rs.set_nodes_restarted(False)
    again = grs.RecoveryStatus.from_dict(rs.as_dict())
    assert again.as_dict() == rs.as_dict() and again.bootstrap_node() == "g1"
    assert str(again.bootstrap_source(["g0", "g1"])) == f"node g1 at {U}:4"
    with pytest.raises(DbaError):
        grs.RecoveryStatus.from_dict({"state": {"g0": {"uuid": U}}})


def test_skip_and_valid_seqno():
    assert grs.should_skip(Bootstrap(Z, -1)) and not grs.should_skip(Bootstrap(Z, 0))
    assert not grs.should_skip(None) and not grs.valid_seqno(None)
    assert grs.valid_seqno(Bootstrap(U, 0)) and not grs.valid_seqno(GaleraState("2.1", U, -1, True))
