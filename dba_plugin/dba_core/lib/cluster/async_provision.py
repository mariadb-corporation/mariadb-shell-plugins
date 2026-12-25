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
# internal/controller/mariadb_controller_replica_recovery.go
# (https://github.com/mariadb-operator/mariadb-operator), at the commit named
# in operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT licence; see
# operator/LICENSE.

"""Seeding a replica of an async set with ``mariadb-backup`` (analysis
section 11): a new member of a set whose primary's binary logs no longer
reach back to an empty server, and a broken replica (the ``rebuild``
action, contract 7.1).

Upstream restores a ``PhysicalBackup`` object or a volume snapshot into the
pod's volume. Here the donor's backup streams straight to the member over
the set's private network: the member listens with ``socat`` and unpacks
with ``mbstream``, the donor runs ``mariadb-backup --backup --stream`` into
``socat``. Both run through node access, so containers and VMs are the
same to it. The member then prepares the backup, starts its server and
replicates from the backup's GTID position.

Where the set has TLS (contract 10.3) the copy runs over TLS with the
nodes' certificates (:mod:`.tls`), each end checking the other's against
the deployment's authorities, the donor also the member's name by the
address it connects to. Without TLS the copy is plain and unauthenticated,
which only containers - on the user's own machine - are allowed: on VMs a
seed without TLS is refused before anything is touched.

The data directory gets its marker (:data:`.server.INIT_MARKER`) only once
the backup is prepared; a seed that failed leaves a directory without it,
which the next seed - or deploy - empties again. The seeded member's binary
log then starts at the backup's position, which mariadb-backup does not
carry over.
Both sides of the copy run under ``timeout``, which ends their whole
pipeline, so that no copy left over from a failed seed writes into the
next one.
"""

# cSpell:ignore MariaDB mbstream socat pipefail

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.cluster import gtid as gtid_lib, node_sql, server, tls as tls_lib
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import catalogue as cat

#: The port a member being seeded receives the backup on.
SEED_PORT = 4444
#: How long a seed may take.
SEED_SECONDS = 3600
#: How long the member waits for the donor to connect.
ACCEPT_SECONDS = 180
#: How long the copy may go without a byte before it is given up.
IDLE_SECONDS = 600
#: How long the engine waits beyond a copy's own ``timeout``.
_GRACE_SECONDS = 30
#: How long a seeded replica gets to replicate without an error.
RECOVERED_SECONDS = 60.0
BACKUP = f"{server.SERVER_HOME}/bin/mariadb-backup"
MBSTREAM = f"{server.SERVER_HOME}/bin/mbstream"
# What mariadb-backup leaves beside the data: the GTID position it copied.
_BINLOG_INFO = ("mariadb_backup_binlog_info", "xtrabackup_binlog_info")


def _quoted(value: str) -> str:
    """A value the engine made, for a script: only safe characters."""
    if not value or not all(c.isalnum() or c in "._-:/" for c in value):
        raise DbaError(f"{value!r} cannot be passed to a node's command.")
    return value


def _failed(what: str, node: str, result) -> DbaError:
    return DbaError(f"{what} on `{node}` failed: " + server.tail(result.stderr or result.stdout, 4))


def _bounded(script: str, seconds: float) -> list:
    """A pipeline that ends - all of it - after ``seconds``."""
    return ["timeout", "-k", "10", str(int(seconds)), "bash", "-o", "pipefail", "-c", script]


def refusal(donor, access, tls: bool) -> None:
    """Refuses a seed that would copy a member's data in the clear outside
    the user's own machine: without TLS, only between containers.

    Raises:
        DbaError: It would.
    """
    if not tls and not (donor.is_container and access.is_container):
        raise DbaError(f"Seeding `{access.node['name']}` copies a member's data over the network, which on VMs runs "
                       "only over TLS: set the set's `tls` to `on` or `required` and deploy, then seed it again.")


def copy(donor, access, *, seconds: float = SEED_SECONDS, tls: bool = False) -> bool:
    """Streams a backup of the donor's server into the member's data
    directory: the member listens on :data:`SEED_PORT` of its address, the
    donor connects to it - over TLS with ``tls``.

    Args:
        donor (NodeAccess): The member to copy, its server running.
        access (NodeAccess): The member to seed, its server stopped.
        seconds (float): How long the copy may take.
        tls (bool): Over TLS with the nodes' certificates.
    """
    refusal(donor, access, tls)
    address = _quoted(access.node["private_address"])
    bind = access.listen_address()
    secure = f",{tls_lib.seed_options()}" if tls else ""
    listen = f"{'OPENSSL-LISTEN' if tls else 'TCP-LISTEN'}:{SEED_PORT},reuseaddr,accept-timeout={ACCEPT_SECONDS}" + (
        f",bind={_quoted(bind)}" if bind else "") + secure
    connect = f"{'OPENSSL' if tls else 'TCP'}:{address}:{SEED_PORT},retry={ACCEPT_SECONDS},interval=1{secure}"
    receive = _bounded(f"socat -u -T {IDLE_SECONDS} {listen} STDOUT | {MBSTREAM} -x -C {server.DATA_DIR}", seconds)
    send = _bounded(f"{BACKUP} --backup --stream=mbstream --target-dir=/tmp --user=root --socket={server.SOCKET} "
                    f"| socat -u -T {IDLE_SECONDS} STDIN {connect}", seconds)
    received, sent = vendor_lib.parallel(
        lambda: access.run(receive, as_root=True, timeout=seconds + _GRACE_SECONDS),
        lambda: donor.run(send, component=cat.MARIADB, as_root=True, timeout=seconds + _GRACE_SECONDS))
    if not sent.ok:
        raise _failed(f"Copying the data of `{donor.node['name']}`", donor.node["name"], sent)
    if not received.ok:
        raise _failed(f"Receiving the data of `{donor.node['name']}`", access.node["name"], received)
    return True


def prepare(access) -> str:
    """Makes the copied backup a data directory the server starts on: the
    backup prepared, owned by the server's user, marked. Answers the GTID
    position the backup was taken at ('' where the donor had written
    nothing yet)."""
    node = access.node["name"]
    for argv in ([BACKUP, "--prepare", f"--target-dir={server.DATA_DIR}", "--use-memory=64M"],
                 ["rm", "-f", server.INIT_MARKER],
                 ["chown", "-R", f"{server.SERVER_USER}:{server.SERVER_USER}", server.DATA_DIR]):
        result = access.run(argv, as_root=True, timeout=SEED_SECONDS)
        if not result.ok:
            raise _failed(f"`{argv[0].rsplit('/', 1)[-1]}`", node, result)
    data = next((d for d in (server.read_file(access, f"{server.DATA_DIR}/{n}") for n in _BINLOG_INFO)
                 if d is not None), None)
    if data is None:
        raise DbaError(f"The backup copied to `{node}` names no GTID position ({' or '.join(_BINLOG_INFO)}).")
    server.mark_initialized(access)
    # a donor that never wrote has a binary log position and no GTID
    return gtid_lib.raw_gtid_in_binlog_info(data) if len(data.split()) >= 3 else ""


# operator: internal/controller/mariadb_controller_replica_recovery.go MariaDBReconciler.ensureReplicaRecovered
def wait_recovered(access, task, seconds: float = RECOVERED_SECONDS, after: str = "its seed") -> bool:
    """Waits until a seeded replica - or one ``after`` something else -
    replicates without an error.

    Raises:
        DbaError: It still has an error after ``seconds``.
    """
    waited = 0.0
    while True:
        status = node_sql.replica_status(access)
        if status is not None and not status.last_io_errno and not status.last_sql_errno and status.sql_running:
            return True
        if waited >= seconds:
            detail = (status.last_sql_error or status.last_io_error) if status else "It replicates from no one."
            raise DbaError(f"`{access.node['name']}` does not replicate after {after}: {detail}")
        task.sleep(1.0)
        waited += 1.0


# operator: internal/controller/mariadb_controller_replica_recovery.go MariaDBReconciler.reconcileReplicasToRecover
def seed(stages, donor, access, *, tls: bool = False) -> str:
    """Replaces a member's data with a copy of the donor's, stage by stage,
    and starts its server; answers the backup's GTID position, where the
    member starts replicating.

    Args:
        stages (Stages): Where the stages run.
        donor (NodeAccess): The member to copy.
        access (NodeAccess): The member to seed.
        tls (bool): Copy over TLS; without it only between containers.

    Raises:
        DbaError: A seed without TLS outside containers, refused before the
            member's server is stopped; or a stage failed.
    """
    refusal(donor, access, tls)
    node, source = access.node["name"], donor.node["name"]
    position = None

    def prepared():
        nonlocal position
        position = prepare(access)
        if not position and node_sql.gtid_positions(donor)["binlog_pos"]:
            raise DbaError(f"The copy of `{source}` names no GTID position though `{source}` holds transactions: "
                           f"`{node}` would not know where to replicate from. Rebuild it from another member.")
        return True

    stages.run(f"Stop the server of {node}", lambda: server.stop(access))
    stages.run(f"Empty the data directory of {node}", lambda: server.empty_data_dir(access))
    stages.run(f"Copy the data of {source} to {node}" + (" over TLS" if tls else ""),
               lambda: copy(donor, access, tls=tls))
    stages.run(f"Prepare the copied data on {node}", prepared)
    stages.run(f"Start the server of {node}", lambda: server.start(access))
    stages.run(f"Wait until the server of {node} answers", lambda: server.wait_ready(access, stages.task))
    stages.run(f"Start the binary log of {node} at the copied position", lambda: _binlog_from(access, position))
    return position


def _binlog_from(access, position: str) -> bool:
    """Starts a seeded member's binary log at the backup's position, which
    mariadb-backup does not copy: so that, made the primary, it serves the
    other members from their positions, and its binary logs tell they do
    not reach back to an empty server. Done once: while the log is empty."""
    if not position or node_sql.gtid_positions(access)["binlog_pos"]:
        return False
    node_sql.reset_binlog_state(access, position)
    return True
