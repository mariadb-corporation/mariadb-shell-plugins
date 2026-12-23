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
# Translated from mariadb-operator, pkg/controller/galera/recovery_status.go
# (https://github.com/mariadb-operator/mariadb-operator), at the commit named
# in operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT licence; see
# operator/LICENSE.

"""What a Galera full-shutdown recovery has learned so far, and which node
it bootstraps the cluster from (analysis section 3.1).

The recovery reads every database node's ``grastate.dat``
(:func:`~.galera_state.parse_grastate`) and, where that does not tell, runs
``mariadbd --wsrep-recover`` (:func:`~.galera_state.parse_recovered_position`).
:class:`RecoveryStatus` keeps both per node; once it is complete,
:meth:`RecoveryStatus.bootstrap_source` names the node to start from by
these rules.

- A node marked safe to bootstrap with a valid sequence number is enough.
- A node with the all-zero UUID and sequence number -1 has no history and
  needs a full state transfer: it is skipped, and the status is not
  complete while every node is skipped.
- Otherwise every node needs a valid (0 or more) sequence number from its
  state file or its recovery, and the highest wins; on a tie the later
  node, and a recovered position over the state file's.

garbd has no position and is not one of the nodes here; it is started after
the bootstrap node (analysis section 16.2).
"""

# cSpell:ignore MariaDB grastate seqno wsrep mariadbd garbd

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from dba_plugin.dba_core.lib.cluster.galera_state import ZERO_UUID, Bootstrap, GaleraState
from dba_plugin.dba_core.lib.general import DbaError

# How long a bootstrap may take before the recovery starts over; upstream's default.
BOOTSTRAP_TIMEOUT = timedelta(minutes=10)


@dataclass(frozen=True)
class BootstrapSource:
    """The node to bootstrap from, and the position it has (None where a
    person forced the node).

    Args:
        node (str): The node's name.
        bootstrap (Bootstrap): Its position.
    """

    node: str
    bootstrap: Optional[Bootstrap] = None

    # operator: pkg/controller/galera/recovery_status.go bootstrapSource.String
    def __str__(self) -> str:
        if self.bootstrap is None:
            return f"node {self.node}"
        return f"node {self.node} at {self.bootstrap.uuid}:{self.bootstrap.seqno}"


# operator: pkg/controller/galera/recovery_status.go validSeqno
def valid_seqno(reading) -> bool:
    """Whether a reading has a sequence number to recover from (0 or more).

    Args:
        reading: A :class:`GaleraState`, a :class:`Bootstrap` or None.
    """
    return reading is not None and reading.seqno >= 0


# operator: pkg/controller/galera/recovery_status.go shouldSkipRecoverer
def should_skip(reading) -> bool:
    """Whether a reading says the node has no history (the all-zero UUID
    and sequence number -1): it needs a full state transfer, and tells
    nothing about the cluster's last position.

    Args:
        reading: A :class:`GaleraState`, a :class:`Bootstrap` or None.
    """
    return reading is not None and reading.uuid == ZERO_UUID and reading.seqno == -1


class RecoveryStatus:
    """A recovery's readings per node and its bootstrap, safe to update
    from several threads.

    Args:
        state (dict): Node name to :class:`GaleraState`.
        recovered (dict): Node name to :class:`Bootstrap`.
        bootstrap (dict): ``{"node", "time"}`` while a node bootstraps.
        nodes_restarted (bool): Whether the other nodes were restarted.
    """

    # operator: pkg/controller/galera/recovery_status.go newRecoveryStatus
    def __init__(self, state: Optional[dict] = None, recovered: Optional[dict] = None,
                 bootstrap: Optional[dict] = None, nodes_restarted: Optional[bool] = None):
        self._state = dict(state or {})
        self._recovered = dict(recovered or {})
        self._bootstrap = dict(bootstrap) if bootstrap else None
        self._nodes_restarted = nodes_restarted
        self._lock = threading.RLock()

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.galeraRecoveryStatus
    def as_dict(self) -> dict:
        """The status as JSON values, for :meth:`from_dict` to read back
        (the engine keeps it between the stages of a recovery)."""
        with self._lock:
            answer = {"state": {n: {"version": s.version, "uuid": s.uuid, "seqno": s.seqno,
                                    "safe_to_bootstrap": s.safe_to_bootstrap} for n, s in self._state.items()},
                      "recovered": {n: {"uuid": b.uuid, "seqno": b.seqno} for n, b in self._recovered.items()}}
            if self._bootstrap:
                answer["bootstrap"] = {"node": self._bootstrap["node"],
                                       "time": self._bootstrap["time"].isoformat()}
            if self._nodes_restarted is not None:
                answer["nodes_restarted"] = self._nodes_restarted
            return answer

    @classmethod
    def from_dict(cls, value: dict) -> "RecoveryStatus":
        """A status from what :meth:`as_dict` answered.

        Args:
            value (dict): The status as JSON values.

        Raises:
            DbaError: It is not such a status.
        """
        try:
            bootstrap = value.get("bootstrap")
            return cls({n: GaleraState(**s) for n, s in (value.get("state") or {}).items()},
                       {n: Bootstrap(**b) for n, b in (value.get("recovered") or {}).items()},
                       {"node": bootstrap["node"], "time": datetime.fromisoformat(bootstrap["time"])}
                       if bootstrap else None,
                       value.get("nodes_restarted"))
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            raise DbaError(f"The Galera recovery status cannot be read: {e}") from None

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.setState
    def set_state(self, node: str, state: GaleraState) -> None:
        """Keeps a node's state file.

        Args:
            node (str): The node's name.
            state (GaleraState): What its ``grastate.dat`` says.
        """
        with self._lock:
            self._state[node] = state

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.state
    def state(self, node: str) -> Optional[GaleraState]:
        """A node's state file, None where it was not read.

        Args:
            node (str): The node's name.
        """
        with self._lock:
            return self._state.get(node)

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.setRecovered
    def set_recovered(self, node: str, bootstrap: Bootstrap) -> None:
        """Keeps the position a node's recovery found.

        Args:
            node (str): The node's name.
            bootstrap (Bootstrap): The position ``--wsrep-recover`` logged.
        """
        with self._lock:
            self._recovered[node] = bootstrap

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.recovered
    def recovered(self, node: str) -> Optional[Bootstrap]:
        """The position a node's recovery found, None where it did not run.

        Args:
            node (str): The node's name.
        """
        with self._lock:
            return self._recovered.get(node)

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.resetBootstrap
    def reset_bootstrap(self) -> None:
        """Forgets the bootstrap and the restart of the other nodes, to start
        them over."""
        with self._lock:
            self._bootstrap = None
            self._nodes_restarted = None

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.setBootstrapping
    def set_bootstrapping(self, node: str, now: Optional[datetime] = None) -> None:
        """Notes that a node bootstraps the cluster, from now.

        Args:
            node (str): The node's name.
            now (datetime): The time it started; the current time without one.
        """
        with self._lock:
            self._bootstrap = {"node": node, "time": now or datetime.now(timezone.utc)}

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.isBootstrapping
    def is_bootstrapping(self) -> bool:
        """Whether a node was noted to bootstrap the cluster."""
        with self._lock:
            return self._bootstrap is not None

    def bootstrap_node(self) -> Optional[str]:
        """The node noted to bootstrap the cluster, if any."""
        with self._lock:
            return self._bootstrap["node"] if self._bootstrap else None

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.bootstrapTimeout
    def bootstrap_timed_out(self, timeout: timedelta = BOOTSTRAP_TIMEOUT, now: Optional[datetime] = None) -> bool:
        """Whether a bootstrap has been running longer than ``timeout``.

        Args:
            timeout (timedelta): How long a bootstrap may take.
            now (datetime): The current time; the clock's without one.
        """
        with self._lock:
            if not self._bootstrap or not self._bootstrap.get("time"):
                return False
            return (now or datetime.now(timezone.utc)) > self._bootstrap["time"] + timeout

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.setPodsRestarted
    def set_nodes_restarted(self, restarted: bool) -> None:
        """Notes whether the other nodes were restarted after the bootstrap.

        Args:
            restarted (bool): Whether they were.
        """
        with self._lock:
            self._nodes_restarted = bool(restarted)

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.podsRestarted
    def nodes_restarted(self) -> bool:
        """Whether the other nodes were noted as restarted."""
        with self._lock:
            return bool(self._nodes_restarted)

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.isComplete
    def is_complete(self, nodes) -> bool:
        """Whether enough is known to choose a bootstrap source: a node safe
        to bootstrap with a valid sequence number, or a valid sequence number
        for every node that is not skipped, and not all of them skipped.

        Args:
            nodes: The names of the set's database nodes, in index order.
        """
        nodes = list(nodes)
        if not nodes:
            return False
        with self._lock:
            skipped = 0
            complete = True
            for node in nodes:
                state, recovered = self._state.get(node), self._recovered.get(node)
                if state is not None and state.safe_to_bootstrap and valid_seqno(state):
                    return True
                if should_skip(recovered):
                    skipped += 1
                    continue
                if valid_seqno(state) or valid_seqno(recovered):
                    continue
                complete = False
            return complete and skipped != len(nodes)

    # operator: pkg/controller/galera/recovery_status.go recoveryStatus.bootstrapSource
    def bootstrap_source(self, nodes, force_node: Optional[str] = None) -> BootstrapSource:
        """The node to bootstrap the cluster from: the one with the highest
        sequence number, from its state file or its recovery.

        Args:
            nodes: The names of the set's database nodes, in index order.
            force_node (str): A node a person chose to bootstrap from,
                whatever its position.

        Raises:
            DbaError: ``force_node`` is none of the nodes, the status is not
                complete, or no node has a position to bootstrap from.
        """
        nodes = list(nodes)
        if force_node is not None:
            if force_node in nodes:
                return BootstrapSource(force_node)
            raise DbaError(f"The node `{force_node}` to bootstrap from is not one of the set's nodes.")
        if not self.is_complete(nodes):
            raise DbaError("The recovery has not read enough of the nodes to choose one to bootstrap from.")
        with self._lock:
            source, source_node = None, None
            for node in nodes:
                state, recovered = self._state.get(node), self._recovered.get(node)
                if should_skip(state) or should_skip(recovered):
                    continue
                if valid_seqno(state) and state.compare(source) >= 0:
                    source, source_node = state, node
                if valid_seqno(recovered) and recovered.compare(source) >= 0:
                    source, source_node = recovered, node
        if source is None:
            raise DbaError("No node has a position to bootstrap the cluster from.")
        return BootstrapSource(source_node, Bootstrap(source.uuid, source.seqno))
