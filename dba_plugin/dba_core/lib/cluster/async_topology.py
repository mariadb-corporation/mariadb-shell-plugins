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
# Translated from mariadb-operator, pkg/controller/replication/topology.go,
# semi_sync.go and controller.go
# (https://github.com/mariadb-operator/mariadb-operator), at the commit named
# in operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT licence; see
# operator/LICENSE.

"""Who replicates from whom in an async set (analysis section 3.1): a
member made the primary, a member pointed at the primary, and semi-sync
armed on the primary only.

Upstream works on Kubernetes pods through SQL connections; here each step
takes the member's node access and runs its SQL through :mod:`.node_sql`.
Unlike upstream, every member logs what it applies (``log_slave_updates``,
:func:`.async_set.member_config`), so every member's binary log holds the
set's history: a replica is pointed at a new primary at its own position,
and a new member set up from an empty server replicates from the start.

The replication account's password is kept on the members, in
:data:`SECRET_FILE` (readable by root only, as a replica keeps it in its
``master.info`` anyway); never in a record or the project file.
"""

# cSpell:ignore MariaDB

from dataclasses import dataclass
from typing import Optional

from dba_plugin.dba_core.lib.cluster import node_sql, server, tls as tls_lib
from dba_plugin.dba_core.lib.general import DbaError

#: The account replicas log in to the primary with.
REPLICATION_USER = "dba_replication"
#: Where replicas connect from: the set's members, on its private network.
REPLICATION_HOST = "%"
#: Where each member keeps the replication account's password.
SECRET_FILE = f"{server.DATA_DIR}/.dba-replication"
#: A replica's I/O errors that ask for a new ``CHANGE MASTER``: its login
#: was refused (the password changed).
_LOGIN_ERRORS = frozenset({1045})
#: Errors no new ``CHANGE MASTER`` repairs: the primary no longer has what
#: the replica needs, or the replica diverged. Such a replica is rebuilt.
REBUILD_IO_ERRORS = frozenset({1236})


@dataclass(frozen=True)
class Account:
    """The replication account, and the set's ``tls`` setting: with TLS
    replicas connect over TLS checking the primary's certificate (and show
    their own); ``required`` makes the account log in over TLS only."""

    user: str
    host: str
    password: str
    tls: str = tls_lib.OFF

    @property
    def ssl(self) -> Optional[dict]:
        """``CHANGE MASTER``'s TLS files; None without TLS."""
        return dict(tls_lib.FILES) if self.tls != tls_lib.OFF else None

    @property
    def require_ssl(self) -> bool:
        return self.tls == tls_lib.REQUIRED


def account(password: str, tls: str = tls_lib.OFF) -> Account:
    """The set's replication account with its password."""
    return Account(REPLICATION_USER, REPLICATION_HOST, password, tls)


def read_secret(access) -> Optional[str]:
    """The replication password a member keeps; None where it keeps none.

    Raises:
        NodeUnreachable: The node does not answer.
    """
    data = server.read_file(access, SECRET_FILE)
    return (data or b"").decode("utf-8", "replace").strip() or None


def keep_secret(access, password: str) -> bool:
    """Writes the replication password on a member where it differs."""
    if read_secret(access) == password:
        return False
    access.put_file(SECRET_FILE, password.encode("utf-8") + b"\n", mode=0o600)
    return True


def host(access) -> str:
    """Where the other members reach a member: its node's private address."""
    return access.node["private_address"]


def ensure_read_only(access, enabled: bool) -> bool:
    """Turns ``read_only`` on or off where it is not already."""
    if node_sql.read_only(access) is enabled:
        return False
    node_sql.set_read_only(access, enabled)
    return True


def stop_replicating(access) -> bool:
    """Makes a member replicate from no one: its replication stopped and
    forgotten. Answers whether it replicated."""
    if node_sql.replica_status(access) is None:
        return False
    node_sql.stop_replica(access)
    node_sql.reset_replica(access, forget=True)
    binlog = node_sql.gtid_positions(access)["binlog_pos"]
    if binlog:
        node_sql.set_gtid_slave_pos(access, binlog)   # see _own_history
    else:
        node_sql.reset_gtid_slave_pos(access)
    return True


def _own_history(access) -> bool:
    """Makes a member that replicates from no one count what its binary log
    holds as applied: ``gtid_slave_pos`` set to ``gtid_binlog_pos``. Else
    ``gtid_current_pos`` - what mariadb-backup records and a replica asks
    for - leaves out each domain whose last transaction another server
    wrote. Answers whether it set anything."""
    positions = node_sql.gtid_positions(access)
    binlog = positions["binlog_pos"]
    if not binlog or set(positions["current_pos"].split(",")) == set(binlog.split(",")):
        return False
    node_sql.set_gtid_slave_pos(access, binlog)
    return True


# operator: pkg/controller/replication/topology.go singleClusterTopology.ConfigurePrimary
def configure_primary(access, repl: Account) -> bool:
    """Makes a member fit to be the primary: it replicates from no one and
    has the replication account. Leaves ``read_only`` and semi-sync to the
    caller (upstream does the same).

    Returns:
        bool: Whether anything changed.
    """
    changed = stop_replicating(access) or _own_history(access)
    # the account as reconcileReplUserSql (node_sql.ensure_replication_account) makes it
    if (not node_sql.account_has_password(access, repl.user, repl.host, repl.password)
            or node_sql.account_requires_ssl(access, repl.user, repl.host) is not repl.require_ssl):
        node_sql.ensure_replication_account(access, repl.user, repl.host, repl.password,
                                            require_ssl=repl.require_ssl)
        changed = True
    return changed


# operator: pkg/controller/replication/topology.go singleClusterTopology.ConfigureReplica
def configure_replica(access, primary_host: str, repl: Account, *, gtid_slave_pos: Optional[str] = None,
                      reset_gtid_slave_pos: bool = False, port: int = server.PORT) -> bool:
    """Points a member at the primary and starts replicating: read-only,
    ``CHANGE MASTER`` with GTID, ``START REPLICA``.

    Args:
        access (NodeAccess): The member.
        primary_host (str): The primary's private address.
        repl (Account): The replication account.
        gtid_slave_pos (str): Where to start: a seeded member's backup position.
        reset_gtid_slave_pos (bool): Start from the beginning of the primary's
            binary log: a member set up from an empty server.
        port (int): The primary's port.
    """
    node_sql.stop_replica(access)
    if gtid_slave_pos:
        node_sql.set_gtid_slave_pos(access, gtid_slave_pos)
    elif reset_gtid_slave_pos:
        node_sql.reset_gtid_slave_pos(access)
    node_sql.set_read_only(access, True)
    change_master(access, primary_host, repl, port=port)
    node_sql.start_replica(access)
    return True


# operator: pkg/controller/replication/topology.go singleClusterTopology.changeMaster
# operator: pkg/controller/replication/topology.go demoteToSlaveSupported
def change_master(access, primary_host: str, repl: Account, *, port: int = server.PORT) -> None:
    """``CHANGE MASTER`` to the primary. A member whose binary log holds
    transactions - a former primary, or a replica logging what it applied -
    is demoted (``MASTER_DEMOTE_TO_SLAVE``): what it logged counts as
    applied. Every version the engine deploys (10.10 and later) has it."""
    binlog_pos = node_sql.gtid_positions(access)["binlog_pos"]
    node_sql.change_master(access, primary_host, repl.user, repl.password, port=port, demote=bool(binlog_pos),
                           ssl=repl.ssl)


def replica_problem(status, primary_host: str, repl: Account, port: int = server.PORT) -> Optional[str]:
    """What keeps a member from replicating from the primary, as one of:

    * None - it replicates from it, or is connecting to it;
    * ``none`` - it replicates from no one;
    * ``elsewhere`` - from another server, as another account, or not over
      TLS checking the primary's certificate where the set has TLS;
    * ``login`` - the primary refuses its login;
    * ``stopped`` - its threads were stopped without an error;
    * ``broken`` - an error no ``CHANGE MASTER`` repairs: it is rebuilt.

    Args:
        status (ReplicaStatus): Its ``SHOW REPLICA STATUS``; None for none.
        primary_host (str): The primary's private address.
        repl (Account): The replication account.
        port (int): The primary's port.
    """
    if status is None:
        return "none"
    if (status.master_host != primary_host or (status.master_port or port) != port
            or status.fields.get("Master_User", repl.user) != repl.user or status.using_gtid in (None, "No")
            or (repl.ssl is not None and not _over_tls(status))):
        return "elsewhere"
    if status.last_sql_errno or (status.last_io_errno in REBUILD_IO_ERRORS):
        return "broken"
    if status.last_io_errno in _LOGIN_ERRORS:
        return "login"
    if status.sql_running is False or (status.io_state or "").lower() in ("no", ""):
        return "stopped"
    return None


def _over_tls(status) -> bool:
    """Whether a replica connects over TLS with the node's files, checking
    the primary's certificate."""
    fields = status.fields
    return (fields.get("Master_SSL_Allowed") == "Yes" and fields.get("Master_SSL_Verify_Server_Cert") == "Yes"
            and fields.get("Master_SSL_CA_File") == tls_lib.CA_FILE
            and fields.get("Master_SSL_Cert") == tls_lib.CERT_FILE)


# operator: pkg/controller/replication/semi_sync.go ReplicationReconciler.reconcileSemiSyncInPod
def arm_semi_sync(access, primary: bool) -> bool:
    """Semi-sync's primary side on the primary, off everywhere else; the
    replica side stays on everywhere, from the option file."""
    if node_sql.semi_sync_master_enabled(access) is primary:
        return False
    node_sql.set_semi_sync_master(access, primary)
    return True


# operator: pkg/controller/replication/semi_sync.go ReplicationReconciler.reconcileSemiSync
def reconcile_semi_sync(accesses: dict, primary: str) -> bool:
    """Arms semi-sync's primary side on the primary and disarms it on the
    other members. A member that does not answer is passed over; the
    primary must answer.

    Args:
        accesses (dict): The members' node access, by node name.
        primary (str): The primary's node name.

    Returns:
        bool: Whether anything changed.
    """
    changed = False
    for name, access in accesses.items():
        try:
            changed |= arm_semi_sync(access, name == primary)
        except DbaError:
            if name == primary:
                raise
    return changed


# operator: pkg/controller/replication/controller.go ReplicationReconciler.replicationPodIndexes
def configuration_order(members: list, primary: str) -> list:
    """The order members are configured in: the primary first."""
    return [primary] + [m for m in members if m != primary]
