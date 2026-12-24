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

The data directory gets its marker (:data:`.server.INIT_MARKER`) only once
the backup is prepared; a seed that failed leaves a directory without it,
which the next seed empties again.
"""

# cSpell:ignore MariaDB mbstream socat pipefail

import time

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.cluster import gtid as gtid_lib, node_sql, server
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import catalogue as cat

#: The port a member being seeded receives the backup on.
SEED_PORT = 4444
#: How long a seed may take.
SEED_SECONDS = 3600
#: How long the member waits for the donor to connect.
ACCEPT_SECONDS = 180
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
    text = (result.stderr or result.stdout or b"").decode("utf-8", "replace").strip().splitlines()
    return DbaError(f"{what} on `{node}` failed: " + (" ".join(text[-4:]) or f"exit code {result.exit_code}"))


def stop(access) -> bool:
    """Stops the member's server, for its data directory to be replaced."""
    if access.service(cat.MARIADB, "status") != "running":
        return False
    access.service(cat.MARIADB, "stop")
    return True


def empty(access) -> bool:
    """Empties the member's data directory, its marker first."""
    for argv in (["rm", "-f", server.INIT_MARKER],
                 ["find", server.DATA_DIR, "-mindepth", "1", "-not", "-name", "lost+found", "-delete"]):
        result = access.run(argv, as_root=True)
        if not result.ok:
            raise _failed("Emptying the data directory", access.node["name"], result)
    return True


def copy(donor, access, *, seconds: float = SEED_SECONDS) -> bool:
    """Streams a backup of the donor's server into the member's data
    directory: the member listens on :data:`SEED_PORT` of its address, the
    donor connects to it.

    Args:
        donor (NodeAccess): The member to copy, its server running.
        access (NodeAccess): The member to seed, its server stopped.
        seconds (float): How long the copy may take.
    """
    address = _quoted(access.node["private_address"])
    bind = access.listen_address()
    listen = f"TCP-LISTEN:{SEED_PORT},reuseaddr,accept-timeout={ACCEPT_SECONDS}" + (
        f",bind={_quoted(bind)}" if bind and bind != "0.0.0.0" else "")
    receive = ["bash", "-o", "pipefail", "-c",
               f"socat -u {listen} STDOUT | {MBSTREAM} -x -C {server.DATA_DIR}"]
    send = ["bash", "-o", "pipefail", "-c",
            f"{BACKUP} --backup --stream=mbstream --target-dir=/tmp --user=root --socket={server.SOCKET} "
            f"| socat -u STDIN TCP:{address}:{SEED_PORT},retry={ACCEPT_SECONDS},interval=1"]
    received, sent = vendor_lib.parallel(
        lambda: access.run(receive, as_root=True, timeout=seconds),
        lambda: donor.run(send, component=cat.MARIADB, as_root=True, timeout=seconds))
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
    position = None
    for name in _BINLOG_INFO:
        try:
            data = access.get_file(f"{server.DATA_DIR}/{name}")
        except NodeUnreachable:
            raise
        except DbaError:
            continue
        # a donor that never wrote has a binary log position and no GTID
        position = gtid_lib.raw_gtid_in_binlog_info(data) if len(data.split()) >= 3 else ""
        break
    if position is None:
        raise DbaError(f"The backup copied to `{node}` names no GTID position ({' or '.join(_BINLOG_INFO)}).")
    server.mark_initialized(access)
    return position


# operator: internal/controller/mariadb_controller_replica_recovery.go MariaDBReconciler.ensureReplicaRecovered
def wait_recovered(access, seconds: float = RECOVERED_SECONDS) -> bool:
    """Waits until a seeded replica replicates without an error.

    Raises:
        DbaError: It still has an error after ``seconds``.
    """
    deadline = time.monotonic() + seconds
    while True:
        status = node_sql.replica_status(access)
        if status is not None and not status.last_io_errno and not status.last_sql_errno and status.sql_running:
            return True
        if time.monotonic() >= deadline:
            detail = (status.last_sql_error or status.last_io_error) if status else "It replicates from no one."
            raise DbaError(f"`{access.node['name']}` does not replicate after its seed: {detail}")
        time.sleep(1.0)


# operator: internal/controller/mariadb_controller_replica_recovery.go MariaDBReconciler.reconcileReplicasToRecover
def seed(stages, donor, access) -> str:
    """Replaces a member's data with a copy of the donor's, stage by stage,
    and starts its server; answers the backup's GTID position, where the
    member starts replicating.

    Args:
        stages (Stages): Where the stages run.
        donor (NodeAccess): The member to copy.
        access (NodeAccess): The member to seed.
    """
    node, source = access.node["name"], donor.node["name"]
    stages.run(f"Stop the server of {node}", lambda: stop(access))
    stages.run(f"Empty the data directory of {node}", lambda: empty(access))
    stages.run(f"Copy the data of {source} to {node}", lambda: copy(donor, access))
    position = []
    stages.run(f"Prepare the copied data on {node}", lambda: position.append(prepare(access)) or True)
    stages.run(f"Start the server of {node}", lambda: server.start(access))
    stages.run(f"Wait until the server of {node} answers", lambda: server.wait_ready(access, stages.task))
    return position[0]
