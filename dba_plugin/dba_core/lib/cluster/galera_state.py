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
# Translated from mariadb-operator, pkg/galera/recovery/recovery.go
# (https://github.com/mariadb-operator/mariadb-operator), at the commit named
# in operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT licence; see
# operator/LICENSE.

"""What a stopped Galera node says about its last position: its
``grastate.dat``, and the position ``mariadbd --wsrep-recover`` writes to
the log when the file does not tell (analysis section 3.1).

A full-shutdown recovery reads both on every node and bootstraps from the
furthest one (:mod:`.galera_recovery_state`). Both kinds of reading have a
``uuid`` and a ``seqno`` and are ordered by the sequence number alone.
"""

# cSpell:ignore MariaDB grastate seqno wsrep mariadbd

import uuid as uuid_lib
from dataclasses import dataclass
from typing import Optional

from dba_plugin.dba_core.lib.cluster.go_text import atoi, scan_lines, trim_space
from dba_plugin.dba_core.lib.general import DbaError

# The state file in a Galera node's data directory.
GRASTATE_FILE = "grastate.dat"
# The cluster UUID of a node without local history: it needs a full state transfer.
ZERO_UUID = "00000000-0000-0000-0000-000000000000"
# The configuration that makes a node start a new cluster (bootstrap).
BOOTSTRAP_CONFIG = '[galera]\nwsrep_new_cluster="ON"'

_RECOVERED = "WSREP: Recovered position: "


def _uuid(value: str, what: str) -> str:
    try:
        canonical = str(uuid_lib.UUID(value))
    except ValueError:
        canonical = None
    if canonical != value.lower():
        raise DbaError(f"{what} has no valid UUID: {value!r}.")
    return value


def _integer(value: str, what: str) -> int:
    try:
        return atoi(value)
    except ValueError:
        raise DbaError(f"{what} has no valid {value!r}: a whole number of 64 bits was expected.") from None


# operator: pkg/galera/recovery/recovery.go GaleraState.Compare
# operator: pkg/galera/recovery/recovery.go Bootstrap.Compare
def compare(reading, other) -> int:
    """-1, 0 or 1 as ``reading``'s sequence number is below, equal to or
    above ``other``'s; 1 without ``other``.

    Args:
        reading: A :class:`GaleraState` or :class:`Bootstrap`.
        other: Another, or None.
    """
    if other is None or reading.seqno > other.seqno:
        return 1
    return -1 if reading.seqno < other.seqno else 0


@dataclass(frozen=True)
class GaleraState:
    """A node's ``grastate.dat``.

    Args:
        version (str): The file's format version.
        uuid (str): The cluster's state UUID; :data:`ZERO_UUID` without history.
        seqno (int): The last committed sequence number; -1 while the node
            ran or did not shut down cleanly.
        safe_to_bootstrap (bool): Whether this node was the last to leave the
            cluster, so it may start a new one.
    """

    version: str
    uuid: str
    seqno: int
    safe_to_bootstrap: bool

    def compare(self, other) -> int:
        """See :func:`compare`.

        Args:
            other: A :class:`GaleraState`, :class:`Bootstrap` or None.
        """
        return compare(self, other)

    # operator: pkg/galera/recovery/recovery.go GaleraState.Marshal
    def to_file(self) -> bytes:
        """The file's content, as Galera writes it.

        Raises:
            DbaError: The UUID is not valid.
        """
        _uuid(self.uuid, "The Galera state")
        return (f"version: {self.version}\nuuid: {self.uuid}\nseqno: {self.seqno}\n"
                f"safe_to_bootstrap: {1 if self.safe_to_bootstrap else 0}").encode("utf-8")


# operator: pkg/galera/recovery/recovery.go GaleraState.Unmarshal
# operator: pkg/galera/recovery/recovery.go parseBool
def parse_grastate(data: bytes) -> GaleraState:
    """A node's ``grastate.dat`` from its content.

    Args:
        data (bytes): The file's content.

    Raises:
        DbaError: A value is not valid, or one of version, uuid, seqno and
            safe_to_bootstrap is missing.
    """
    values = {}
    for line in scan_lines(data.decode("utf-8", "replace")):
        parts = line.split(":")
        if len(parts) != 2:
            continue
        key, value = trim_space(parts[0]), trim_space(parts[1])
        if key == "version":
            values[key] = value
        elif key == "uuid":
            values[key] = _uuid(value, "The Galera state file")
        elif key == "seqno":
            values[key] = _integer(value, "The Galera state file's seqno")
        elif key == "safe_to_bootstrap":
            flag = _integer(value, "The Galera state file's safe_to_bootstrap")
            if flag not in (0, 1):
                raise DbaError(f"The Galera state file's safe_to_bootstrap is {flag}, not 0 or 1.")
            values[key] = flag == 1
    missing = [k for k in ("version", "uuid", "seqno", "safe_to_bootstrap") if k not in values]
    if missing:
        raise DbaError(f"The Galera state file is not complete: it has no {', '.join(missing)}.")
    return GaleraState(**values)


@dataclass(frozen=True)
class Bootstrap:
    """A position a node can bootstrap a cluster from: the one
    ``--wsrep-recover`` found, or the one a bootstrap source was chosen at.

    Args:
        uuid (str): The cluster's state UUID.
        seqno (int): The sequence number.
    """

    uuid: str
    seqno: int

    def compare(self, other) -> int:
        """See :func:`compare`.

        Args:
            other: A :class:`GaleraState`, :class:`Bootstrap` or None.
        """
        return compare(self, other)

    # operator: pkg/galera/recovery/recovery.go Bootstrap.Validate
    def validate(self) -> None:
        """Checks that a cluster can start from this position.

        Raises:
            DbaError: The UUID is not valid or is :data:`ZERO_UUID`, or the
                sequence number is negative.
        """
        _uuid(self.uuid, "The bootstrap position")
        if self.uuid == ZERO_UUID:
            raise DbaError("The bootstrap position has no history: its UUID is all zeros.")
        if self.seqno < 0:
            raise DbaError(f"The bootstrap position has no valid sequence number: {self.seqno}.")


# operator: pkg/galera/recovery/recovery.go parseSeqno
def _recovered_seqno(raw: str) -> int:
    # Newer servers add the GTID position: `<seqno>,<gtid>` or `<gtid>,<seqno>`.
    if "," not in raw:
        return _integer(raw, "The recovered position's sequence number")
    for part in raw.split(","):
        try:
            return _integer(trim_space(part), "")
        except DbaError:
            continue
    raise DbaError(f"The recovered position has no sequence number: {raw!r}.")


# operator: pkg/galera/recovery/recovery.go Bootstrap.Unmarshal
def parse_recovered_position(text: str) -> Bootstrap:
    """The position ``mariadbd --wsrep-recover`` wrote to its log: the
    last ``WSREP: Recovered position: <uuid>:<seqno>`` line.

    Args:
        text (str): The log.

    Raises:
        DbaError: There is no such line, or its UUID or sequence number is
            not valid.
    """
    found: Optional[Bootstrap] = None
    for line in scan_lines(text):
        parts = line.split(_RECOVERED)
        if len(parts) != 2:
            continue
        parts = parts[1].split(":")
        if len(parts) != 2:
            continue
        found = Bootstrap(_uuid(trim_space(parts[0]), "The recovered position"),
                          _recovered_seqno(trim_space(parts[1])))
    if found is None:
        raise DbaError("The server's recovery did not report a position.")
    return found
