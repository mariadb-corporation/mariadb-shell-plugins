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
# Translated from mariadb-operator, pkg/controller/replication/config.go
# (https://github.com/mariadb-operator/mariadb-operator), at the commit named
# in operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT licence; see
# operator/LICENSE.

"""A member's server configuration in an async replication set
(analysis section 3.1).

Every member gets the same configuration but its ``server_id``, so that any
of them can become the primary: the binary log on, and with semi-sync the
replica side enabled everywhere. Whether a member acts as primary - its
read-only flag, the primary side of semi-sync - is the engine's to set at
run time; with ``semi_sync_boot_as_replica`` a member starts read-only and
unarmed, so that a restarted old primary never takes writes by itself.
"""

# cSpell:ignore MariaDB basename

import re
from typing import Optional

from dba_plugin.dba_core.lib.cluster.go_text import atoi
from dba_plugin.dba_core.lib.general import DbaError, is_int

# The server id of the member with index 0; upstream's default.
SERVER_ID_START = 10
SEMI_SYNC_WAIT_POINTS = ("AFTER_SYNC", "AFTER_COMMIT")
_MAX_32 = 2**32 - 1
_BASENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


# operator: pkg/statefulset/statefulset.go PodIndex
def node_index(name: str) -> int:
    """The index at the end of a node's name, ``shop-test-db-2`` -> 2.

    Args:
        name (str): The node's name.

    Raises:
        DbaError: The name does not end in ``-<digits>``, a number of 64 bits.
    """
    last = str(name).rsplit("-", 1)[-1]
    try:
        if "-" not in str(name) or not (last.isascii() and last.isdigit()):
            raise ValueError
        return atoi(last)
    except ValueError:
        raise DbaError(f"The node name {name!r} does not end in an index.") from None


# operator: pkg/controller/replication/config.go serverId
def server_id(index: int, start: int = SERVER_ID_START) -> int:
    """A member's ``server_id``: ``start`` plus its index. The index must be
    unique in the set - a node's index is not where the set spans groups.

    Args:
        index (int): The member's index in the set.
        start (int): The server id of index 0.

    Raises:
        DbaError: The result is not a valid server id (1 to 2^32-1).
    """
    if not is_int(index) or not is_int(start) or index < 0 or start < 0:
        raise DbaError("A member's index and the first server id are whole numbers of at least 0.")
    if not 1 <= start + index <= _MAX_32:
        raise DbaError(f"{start + index} is no server id: it is 1 to {_MAX_32}.")
    return start + index


def server_ids(members: list, existing: Optional[dict] = None, start: int = SERVER_ID_START) -> dict:
    """The engine numbers a set's members: each member's ``server_id``.

    Node indexes repeat where a set spans groups, so they cannot give the
    ids. A member keeps the id it has, so adding or removing a node never
    changes another member's id; a new member gets the lowest id from
    ``start`` that no member holds. Where two members hold the same id, the
    first in ``members`` keeps it and the other is numbered anew.

    ``existing`` must hold every id a member may still have - read from the
    nodes, and for a node that did not answer the id remembered for it - or
    a new member could be given the id of one that comes back.

    Args:
        members (list): The set's node names, in the design's order.
        existing (dict): The ids members hold, by node name; a node without
            one, or with ``None``, is numbered.
        start (int): The lowest id to give.

    Raises:
        DbaError: A node name is repeated, or no id is left.
    """
    if len(set(members)) != len(members):
        raise DbaError("A set's members are each named once.")
    existing = existing or {}
    ids, taken = {}, set()
    for member in members:
        held = existing.get(member)
        if is_int(held) and 1 <= held <= _MAX_32 and held not in taken:
            ids[member] = held
            taken.add(held)
    candidate = server_id(0, start)
    for member in members:
        if member in ids:
            continue
        while candidate in taken:
            candidate += 1
        ids[member] = server_id(candidate - start, start)
        taken.add(candidate)
    return {member: ids[member] for member in members}


def _whole(value, what: str, highest: int = _MAX_32) -> Optional[int]:
    if value is not None and (not is_int(value) or not 0 <= value <= highest):
        raise DbaError(f"{what} is a whole number from 0 to {highest}.")
    return value


def _flag(value, what: str) -> bool:
    if not isinstance(value, bool):
        raise DbaError(f"{what} is true or false.")
    return value


# operator: pkg/controller/replication/config.go onOff
def _on_off(value: Optional[bool]) -> Optional[str]:
    return None if value is None else ("ON" if value else "OFF")


# operator: pkg/controller/replication/config.go NewReplicationConfig
# operator: pkg/controller/replication/config.go gtidDomainID
# operator: pkg/controller/replication/config.go serverIDStartIndex
def config_file(*, log_basename: str, server_id: int, gtid_strict_mode: bool = False,
                gtid_domain_id: Optional[int] = None, semi_sync: bool = False,
                semi_sync_boot_as_replica: bool = False, semi_sync_master_timeout: Optional[int] = None,
                semi_sync_master_wait_point: Optional[str] = None,
                semi_sync_master_wait_no_slave: Optional[bool] = None, sync_binlog: Optional[int] = None) -> str:
    """The replication configuration of one member, as an option file. An
    option given as None is left out, so the server's default applies.

    Args:
        log_basename (str): The base name of the binary and relay logs, the
            same on every member, so that the logs keep their names whatever
            the host is called.
        server_id (int): The member's ``server_id`` (:func:`server_id`).
        gtid_strict_mode (bool): Set ``gtid_strict_mode``.
        gtid_domain_id (int): The member's ``gtid_domain_id``.
        semi_sync (bool): Enable semi-synchronous replication.
        semi_sync_boot_as_replica (bool): With semi-sync, start read-only
            and with the primary side off, for the engine to arm the primary.
        semi_sync_master_timeout (int): ``rpl_semi_sync_master_timeout``, in
            milliseconds.
        semi_sync_master_wait_point (str): ``AFTER_SYNC`` or ``AFTER_COMMIT``.
        semi_sync_master_wait_no_slave (bool): ``rpl_semi_sync_master_wait_no_slave``.
        sync_binlog (int): ``sync_binlog``.

    Returns:
        The file's content, ending in a line break.

    Raises:
        DbaError: A value is not valid.
    """
    if not isinstance(log_basename, str) or not _BASENAME.fullmatch(log_basename):
        raise DbaError(f"{log_basename!r} is no log base name: letters, digits, `-` and `_`.")
    if not is_int(server_id) or not 1 <= server_id <= _MAX_32:
        raise DbaError(f"{server_id!r} is no server id: it is 1 to {_MAX_32}.")
    _flag(gtid_strict_mode, "`gtid_strict_mode`")
    _whole(gtid_domain_id, "`gtid_domain_id`")
    _flag(semi_sync, "`semi_sync`")
    _flag(semi_sync_boot_as_replica, "`semi_sync_boot_as_replica`")
    _whole(semi_sync_master_timeout, "`semi_sync_master_timeout`")
    if semi_sync_master_wait_point is not None and semi_sync_master_wait_point not in SEMI_SYNC_WAIT_POINTS:
        raise DbaError(f"`semi_sync_master_wait_point` is one of {', '.join(SEMI_SYNC_WAIT_POINTS)}.")
    if semi_sync_master_wait_no_slave is not None:
        _flag(semi_sync_master_wait_no_slave, "`semi_sync_master_wait_no_slave`")
    _whole(sync_binlog, "`sync_binlog`")
    lines = ["[mariadb]", "log_bin", f"log_basename={log_basename}"]
    if gtid_strict_mode:
        lines.append("gtid_strict_mode")
    if gtid_domain_id is not None:
        lines.append(f"gtid_domain_id={gtid_domain_id}")
    if semi_sync:
        if semi_sync_boot_as_replica:
            lines += ["read_only=ON", "rpl_semi_sync_master_enabled=OFF"]
        else:
            lines.append("rpl_semi_sync_master_enabled=ON")
        lines.append("rpl_semi_sync_slave_enabled=ON")
        optional = [("rpl_semi_sync_master_timeout", semi_sync_master_timeout),
                    ("rpl_semi_sync_master_wait_point", semi_sync_master_wait_point),
                    ("rpl_semi_sync_master_wait_no_slave", _on_off(semi_sync_master_wait_no_slave))]
        lines += [f"{key}={value}" for key, value in optional if value is not None]
    lines.append(f"server_id={server_id}")
    if sync_binlog is not None:
        lines.append(f"sync_binlog={sync_binlog}")
    return "\n".join(lines) + "\n"
