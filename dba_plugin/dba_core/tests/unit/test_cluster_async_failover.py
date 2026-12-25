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

"""Tests for the failover candidate check of async sets. Upstream has no
unit tests of its own for failover.go and relay_log.go (it tests them
against a cluster), so these are new."""

# cSpell:ignore MariaDB

import pytest

from dba_plugin.dba_core.lib.cluster import async_failover as af
from dba_plugin.dba_core.lib.cluster.gtid import Gtid
from dba_plugin.dba_core.lib.general import DbaError


def replica(node, applied="0-10-42", received=None, **changes) -> dict:
    reading = {"node": node, "ready": True, "io_running": True, "sql_running": True, "gtid_domain_id": 0,
               "gtid_io_pos": received or applied, "gtid_current_pos": applied}
    return reading | changes


@pytest.mark.parametrize("received, applied, domain, want", [
    ("0-10-42", "0-10-42", 0, False),
    ("0-10-43", "0-10-42", 0, True),
    ("0-10-41", "0-10-42", 0, False),            # applied ahead of received: unexpected, no events
    ("1-20-7,0-10-43", "0-10-43,1-20-5", 0, False),
    ("1-20-7,0-10-43", "0-10-43,1-20-5", 1, True),
    (None, "0-10-42", 0, DbaError),
    ("0-10-42", "", 0, DbaError),
    ("1-20-7", "0-10-42", 0, DbaError),          # no GTID of the domain
])
def test_relay_log_events(received, applied, domain, want):
    if want is DbaError:
        with pytest.raises(DbaError):
            af.has_relay_log_events(received, applied, domain)
    else:
        assert af.has_relay_log_events(received, applied, domain) is want


@pytest.mark.parametrize("changes, reason", [
    ({"ready": False}, "does not answer"),
    ({"io_running": False}, "IO thread"),
    ({"sql_running": None}, "SQL thread"),
    ({"gtid_domain_id": None}, "domain"),
    ({"gtid_io_pos": "0-10-50"}, "relay log"),
    ({"gtid_io_pos": None}, "received position"),
    ({"gtid_current_pos": "foo", "gtid_io_pos": "0-10-1"}, "no GTID of the domain"),
])
def test_what_keeps_a_replica_from_being_a_candidate(changes, reason):
    with pytest.raises(DbaError, match=reason):
        af.candidate_position(replica("db-2", **changes))


def test_the_furthest_advanced_candidate_is_promoted():
    replicas = [replica("db-3", "0-10-40"), replica("db-2", "0-10-42"), replica("db-4", "0-10-45", ready=False),
                replica("db-5", "0-10-41", received="0-10-44")]
    found, rejected = af.candidates(replicas)
    assert found == [{"node": "db-2", "position": Gtid(0, 10, 42)}, {"node": "db-3", "position": Gtid(0, 10, 40)}]
    assert set(rejected) == {"db-4", "db-5"}
    assert af.promotion_candidate(replicas) == "db-2"


def test_on_a_tie_the_first_by_name_wins_and_other_domains_are_passed_over():
    assert af.promotion_candidate([replica("db-3", "0-11-42"), replica("db-2", "0-10-42")]) == "db-2"
    assert af.furthest_advanced([{"node": "a", "position": Gtid(0, 1, 5)}, {"node": "b", "position": Gtid(1, 1, 9)},
                                 {"node": "c", "position": None}])["node"] == "a"
    assert af.furthest_advanced([]) is None


def test_no_candidate_says_why_of_each_replica():
    with pytest.raises(DbaError) as e:
        af.promotion_candidate([replica("db-2", io_running=False), replica("db-3", ready=False)])
    assert str(e.value) == ("No replica can become the primary. `db-2`: Its replication IO thread is not running. "
                            "`db-3`: Its server does not answer.")
    with pytest.raises(DbaError, match="No replica can become the primary.$"):
        af.promotion_candidate([])
