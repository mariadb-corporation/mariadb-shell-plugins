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
# Translated from mariadb-operator, pkg/controller/replication/switchover.go
# and semi_sync.go (https://github.com/mariadb-operator/mariadb-operator), at
# the commit named in operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT
# licence; see operator/LICENSE.

"""Moving the writer of an async set (analysis section 3.1, contract 7.1):
``switchover`` while the primary is up, ``failover`` once it is gone.
Neither runs by itself: a person or an agent starts them.

Each phase is a stage (:class:`.engine.Stages`). Upstream's phases, with
two differences:

* no ``FLUSH TABLES WITH READ LOCK`` on the old primary: each of the
  engine's SQL calls is its own client session, which would drop the lock
  at once. ``read_only`` stops the applications' writes; the engine's own
  account is the only one that may still write, and it does not.
* replicas are pointed at the new primary at their own position, not at
  the tip of its binary log: every member logs what it applies
  (:mod:`.async_topology`), so the new primary's log holds what they need.

A switchover that fails, or is cancelled, before the new primary takes
the writes is undone: the old primary is made the primary again and takes
the writes back (upstream's stale switchover). No member takes writes
until then, so nothing is lost either way. Once the new primary takes the
writes, every member replicates from it.
"""

# cSpell:ignore MariaDB

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.cluster import async_failover, async_topology, node_sql
from dba_plugin.dba_core.lib.general import DbaError

#: How long replicas get to apply the old primary's last transaction, and a
#: new primary its relay log.
SYNC_SECONDS = 30.0
_POLL_SECONDS = 1.0


# operator: pkg/controller/replication/switchover.go ReplicationReconciler.waitForReplicaSync
def wait_for_replicas(primary, replicas: dict, seconds: float = SYNC_SECONDS) -> bool:
    """Waits until every replica applied the primary's last transaction.

    Args:
        primary (NodeAccess): The primary, no longer taking writes.
        replicas (dict): The replicas' node access, by node name.
        seconds (float): How long each may take.

    Raises:
        DbaError: A replica did not catch up in time.
    """
    position = node_sql.gtid_positions(primary)["binlog_pos"]
    if not position:
        return False  # nothing was ever written: nothing to wait for
    behind = [name for name, done in zip(replicas, vendor_lib.parallel(
        *[lambda access=access: node_sql.wait_for_gtid(access, position, seconds) for access in replicas.values()]))
        if not done]
    if behind:
        raise DbaError(f"{', '.join(f'`{n}`' for n in behind)} did not apply the primary's last transaction "
                       f"({position}) within {seconds:g} seconds.")
    return True


# operator: pkg/controller/replication/switchover.go ReplicationReconciler.waitForNewPrimarySync
def wait_for_relay_log(access, task, seconds: float = SYNC_SECONDS) -> bool:
    """Waits until a replica applied every event it received.

    Raises:
        DbaError: It did not in time, or its positions cannot be read.
    """
    domain = node_sql.gtid_positions(access)["domain_id"] or 0
    waited = 0.0
    while True:
        status = node_sql.replica_status(access)
        if status is None or not status.gtid_io_pos or not async_failover.has_relay_log_events(
                status.gtid_io_pos, status.gtid_current_pos or "", domain):
            return waited > 0
        if waited >= seconds:
            raise DbaError(f"`{access.node['name']}` did not apply its relay log within {seconds:g} seconds.")
        task.sleep(_POLL_SECONDS)
        waited += _POLL_SECONDS


def wait_for_relay_logs(accesses: dict, task, seconds: float = SYNC_SECONDS) -> bool:
    """Lets every replica apply what it received, in parallel, before the
    failover check compares them: a replica that acknowledged the last
    transactions holds them in its relay log. One that does not finish in
    time is left as it is (the check rejects it)."""
    def one(access):
        try:
            return wait_for_relay_log(access, task, seconds)
        except DbaError:
            return False

    return any(vendor_lib.parallel(*[lambda access=access: one(access) for access in accesses.values()]))


def _promote(stages, new_name: str, accesses: dict, replicas: list, repl) -> None:
    """The phases a switchover and a failover share once the new primary is
    chosen and in step: configure it, point the replicas at it, arm
    semi-sync; then the caller gives it the writes."""
    new = accesses[new_name]
    # operator: pkg/controller/replication/switchover.go ReplicationReconciler.configureNewPrimary
    stages.run(f"Configure {new_name} as the primary", lambda: async_topology.configure_primary(new, repl))
    host = async_topology.host(new)
    # operator: pkg/controller/replication/switchover.go ReplicationReconciler.connectReplicasToNewPrimary
    # operator: pkg/controller/replication/switchover.go ReplicationReconciler.changePrimaryToReplica
    for name in replicas:
        stages.run(f"Point {name} at {new_name}",
                   lambda access=accesses[name]: async_topology.configure_replica(access, host, repl))
    # operator: pkg/controller/replication/semi_sync.go ReplicationReconciler.reconcileSemiSyncSwitchover
    stages.run(f"Arm semi-sync on {new_name}", lambda: async_topology.reconcile_semi_sync(
        {name: accesses[name] for name in [new_name, *replicas]}, new_name))


def _give_writes(stages, new_name: str, accesses: dict) -> None:
    # operator: pkg/controller/replication/semi_sync.go ReplicationReconciler.disableNewPrimaryReadOnly
    stages.run(f"Give {new_name} the writes", lambda: async_topology.ensure_read_only(accesses[new_name], False))


def _give_back(old_name: str, accesses: dict, others: list, repl) -> None:
    """Undoes a switchover that did not finish: the old primary is the
    primary again, the others replicate from it, it takes the writes.
    Best effort: what failed is the error to report, and the status shows
    what is left."""
    old = accesses[old_name]
    host = async_topology.host(old)
    try:
        async_topology.configure_primary(old, repl)
        for name in others:
            try:
                access = accesses[name]
                if async_topology.replica_problem(node_sql.replica_status(access), host, repl) is not None:
                    async_topology.configure_replica(access, host, repl)
            except DbaError:
                continue
        async_topology.reconcile_semi_sync({name: accesses[name] for name in [old_name, *others]}, old_name)
        async_topology.ensure_read_only(old, False)
    except DbaError:
        pass


# operator: pkg/controller/replication/switchover.go ReplicationReconciler.reconcileSwitchover
# operator: pkg/controller/replication/switchover.go ReplicationReconciler.reconcileStaleSwitchover
def switchover(stages, old_name: str, new_name: str, accesses: dict, replicas: list, repl) -> None:
    """Moves the writer from a primary that is up to one of its replicas.

    Args:
        stages (Stages): Where the phases run.
        old_name (str): The primary's node name.
        new_name (str): The replica to promote.
        accesses (dict): Every member's node access, by node name.
        replicas (list): The other replicas that answer, by node name.
        repl (Account): The replication account.

    Raises:
        DbaError: A phase failed; the old primary took the writes back.
    """
    old = accesses[old_name]
    # operator: pkg/controller/replication/switchover.go ReplicationReconciler.setPrimaryReadOnly
    stages.run(f"Stop the writes on {old_name}", lambda: async_topology.ensure_read_only(old, True))
    try:
        stages.run("Wait until the replicas applied every transaction", lambda: wait_for_replicas(
            old, {name: accesses[name] for name in [new_name, *replicas]}))
        _promote(stages, new_name, accesses, [*replicas, old_name], repl)
    except BaseException:
        _give_back(old_name, accesses, [new_name, *replicas], repl)
        raise
    _give_writes(stages, new_name, accesses)


def failover(stages, new_name: str, accesses: dict, replicas: list, repl) -> None:
    """Promotes a replica once the primary is gone. The old primary, when it
    comes back, starts read-only; the next deploy points it at the new
    primary, or it is rebuilt.

    Args:
        stages (Stages): Where the phases run.
        new_name (str): The replica to promote.
        accesses (dict): Every member's node access, by node name.
        replicas (list): The other replicas that answer, by node name.
        repl (Account): The replication account.
    """
    stages.run(f"Wait until {new_name} applied its relay log",
               lambda: wait_for_relay_log(accesses[new_name], stages.task))
    _promote(stages, new_name, accesses, replicas, repl)
    _give_writes(stages, new_name, accesses)
