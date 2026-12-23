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
# Translated from mariadb-operator, pkg/controller/replication/failover.go
# and relay_log.go (https://github.com/mariadb-operator/mariadb-operator), at
# the commit named in operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT
# licence; see operator/LICENSE.

"""Which replica of an async set may become its primary
(analysis section 3.1, contract section 6.1 ``tolerates``).

A replica is a failover candidate while its server answers, both its
replication threads run, and its relay log holds no event it has not
applied - so promoting it loses nothing it received. Of the candidates, the
one furthest ahead in the set's GTID domain is promoted.

The engine reads each replica (``SHOW REPLICA STATUS``, ``gtid_current_pos``
and ``gtid_domain_id``) and hands what it read here as a dict::

    {"node": "shop-test-db-2", "ready": True, "io_running": True,
     "sql_running": True, "gtid_domain_id": 0,
     "gtid_io_pos": "0-10-42", "gtid_current_pos": "0-10-42"}

``ready`` is whether the server answered at all; a value that could not be
read is None.
"""

# cSpell:ignore MariaDB

from typing import Optional

from dba_plugin.dba_core.lib.cluster import gtid as gtid_lib
from dba_plugin.dba_core.lib.general import DbaError


# operator: pkg/controller/replication/relay_log.go HasRelayLogEvents
def has_relay_log_events(gtid_io_pos: Optional[str], gtid_current_pos: Optional[str], domain_id: int) -> bool:
    """Whether a replica received events it has not applied yet: its IO
    position is ahead of its applied position in the domain. An applied
    position ahead of the received one (not expected) counts as none.

    Args:
        gtid_io_pos (str): ``Gtid_IO_Pos`` of ``SHOW REPLICA STATUS``.
        gtid_current_pos (str): ``gtid_current_pos``.
        domain_id (int): The set's GTID domain (``gtid_domain_id``).

    Raises:
        DbaError: A position is missing or has no GTID of the domain.
    """
    if not gtid_io_pos:
        raise DbaError("The replica's received position (Gtid_IO_Pos) is not known.")
    if not gtid_current_pos:
        raise DbaError("The replica's applied position (gtid_current_pos) is not known.")
    received = gtid_lib.parse_for_domain(gtid_io_pos, domain_id)
    applied = gtid_lib.parse_for_domain(gtid_current_pos, domain_id)
    if received == applied:
        return False
    return received.greater_than(applied)


# operator: pkg/controller/replication/failover.go FailoverHandler.findCandidates
def candidate_position(replica: dict) -> gtid_lib.Gtid:
    """A replica's applied position in its domain, if it is a failover
    candidate.

    Args:
        replica (dict): What was read from the replica (see the module).

    Raises:
        DbaError: It is not a candidate; the message says why.
    """
    if not replica.get("ready"):
        raise DbaError("Its server does not answer.")
    if not replica.get("io_running"):
        raise DbaError("Its replication IO thread is not running.")
    if not replica.get("sql_running"):
        raise DbaError("Its replication SQL thread is not running.")
    domain_id = replica.get("gtid_domain_id")
    if domain_id is None:
        raise DbaError("Its GTID domain is not known.")
    if has_relay_log_events(replica.get("gtid_io_pos"), replica.get("gtid_current_pos"), domain_id):
        raise DbaError("Its relay log holds events it has not applied yet.")
    return gtid_lib.parse_for_domain(replica["gtid_current_pos"], domain_id)


def candidates(replicas) -> tuple:
    """The failover candidates among a set's replicas, sorted by node name,
    and why each other replica is none.

    Args:
        replicas: What was read from each replica (see the module).

    Returns:
        ``(candidates, rejected)``: a list of ``{"node", "position"}`` (a
        :class:`~.gtid.Gtid`) and a dict of node name to reason.
    """
    found, rejected = [], {}
    for replica in replicas:
        try:
            found.append({"node": replica["node"], "position": candidate_position(replica)})
        except DbaError as e:
            rejected[replica["node"]] = str(e)
    return sorted(found, key=lambda c: c["node"]), rejected


# operator: pkg/controller/replication/failover.go FailoverHandler.furthestAdvancedCandidate
def furthest_advanced(found) -> Optional[dict]:
    """The candidate furthest ahead; on a tie the first, and one of another
    domain than the first is passed over.

    Args:
        found: Candidates as :func:`candidates` answers them.
    """
    furthest = None
    for candidate in found:
        if candidate.get("position") is None:
            continue
        if furthest is None:
            furthest = candidate
            continue
        try:
            if candidate["position"].greater_than(furthest["position"]):
                furthest = candidate
        except DbaError:
            continue
    return furthest


# operator: pkg/controller/replication/failover.go FailoverHandler.FurthestAdvancedReplica
# operator: pkg/controller/replication/failover.go getCandidateNames
def promotion_candidate(replicas) -> str:
    """The replica to promote: the furthest advanced failover candidate.

    Args:
        replicas: What was read from each replica (see the module).

    Raises:
        DbaError: No replica is a candidate; the message says why of each.
    """
    found, rejected = candidates(replicas)
    furthest = furthest_advanced(found)
    if furthest is None:
        reasons = " ".join(f"`{node}`: {reason}" for node, reason in sorted(rejected.items()))
        raise DbaError(f"No replica can become the primary. {reasons}".strip())
    return furthest["node"]
