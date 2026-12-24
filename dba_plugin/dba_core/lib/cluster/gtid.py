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
# Translated from mariadb-operator, pkg/replication/gtid.go
# (https://github.com/mariadb-operator/mariadb-operator), at the commit named
# in operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT licence; see
# operator/LICENSE.

"""MariaDB global transaction ids: ``<domain>-<server>-<sequence>``, and the
comma-separated positions that hold one per replication domain.

Positions are compared within one domain only: GTIDs of different domains
are not ordered, so comparing them raises.
"""

# cSpell:ignore MariaDB mariabackup

from dataclasses import dataclass
from typing import Optional

from dba_plugin.dba_core.lib.cluster.go_text import fields, trim_space
from dba_plugin.dba_core.lib.general import DbaError

_MAX_32 = 2**32 - 1
_MAX_64 = 2**64 - 1


@dataclass(frozen=True)
class Gtid:
    """One global transaction id.

    Args:
        domain_id (int): The replication domain, 0 to 2^32-1.
        server_id (int): The server that wrote the transaction, 0 to 2^32-1.
        sequence (int): Its sequence number within the domain, 0 to 2^64-1.
    """

    domain_id: int
    server_id: int
    sequence: int

    # operator: pkg/replication/gtid.go Gtid.String
    def __str__(self) -> str:
        return f"{self.domain_id}-{self.server_id}-{self.sequence}"

    def _comparable(self, other: "Gtid") -> None:
        if self.domain_id != other.domain_id:
            raise DbaError(f"The GTIDs {self} and {other} are of different domains "
                           f"({self.domain_id} and {other.domain_id}) and cannot be compared.")

    # operator: pkg/replication/gtid.go Gtid.LessThan
    def less_than(self, other: Optional["Gtid"]) -> bool:
        """Whether this GTID comes before ``other`` in their domain; False
        without one.

        Args:
            other (Gtid): The GTID to compare with, or None.

        Raises:
            DbaError: The two are of different domains.
        """
        if other is None:
            return False
        self._comparable(other)
        return self.sequence < other.sequence

    # operator: pkg/replication/gtid.go Gtid.GreaterThan
    def greater_than(self, other: Optional["Gtid"]) -> bool:
        """Whether this GTID comes after ``other`` in their domain; False
        without one.

        Args:
            other (Gtid): The GTID to compare with, or None.

        Raises:
            DbaError: The two are of different domains.
        """
        if other is None:
            return False
        self._comparable(other)
        return self.sequence > other.sequence

    # operator: pkg/replication/gtid.go Gtid.Diff
    def diff(self, other: Optional["Gtid"]) -> int:
        """How many transactions ``other`` is ahead of this GTID: -1 where
        it is not ahead, 0 without one.

        Args:
            other (Gtid): The GTID to compare with, or None.

        Raises:
            DbaError: The two are of different domains.
        """
        if other is None:
            return 0
        self._comparable(other)
        if other.sequence <= self.sequence:
            return -1
        return other.sequence - self.sequence


def _number(text: str, what: str, highest: int, raw: str) -> int:
    # strconv.ParseUint: ASCII digits only, no sign, no spaces, no underscores.
    if not (text.isascii() and text.isdigit()) or int(text) > highest:
        raise DbaError(f"The GTID {raw!r} has no valid {what}.")
    return int(text)


# operator: pkg/replication/gtid.go ParseGtid
def parse(raw: str) -> Gtid:
    """One GTID from its text, ``<domain>-<server>-<sequence>``.

    Args:
        raw (str): The text.

    Raises:
        DbaError: It is not a GTID.
    """
    if not isinstance(raw, str) or not raw:
        raise DbaError("A GTID was expected and none was given.")
    parts = raw.split("-")
    if len(parts) != 3:
        raise DbaError(f"The GTID {raw!r} is not <domain>-<server>-<sequence>.")
    return Gtid(_number(parts[0], "domain id", _MAX_32, raw), _number(parts[1], "server id", _MAX_32, raw),
                _number(parts[2], "sequence number", _MAX_64, raw))


# operator: pkg/replication/gtid.go ParseGtidWithDomainId
def parse_for_domain(raw: str, domain_id: int) -> Gtid:
    """The GTID of one domain in a position such as ``gtid_current_pos``,
    which holds one per domain, separated by commas. Parts that are empty or
    not GTIDs are skipped; where a domain appears twice, the first counts.

    A position without a comma is one GTID, not trimmed. Unlike upstream,
    a position of a single GTID of another domain is not taken for the
    domain asked for.

    Args:
        raw (str): The position.
        domain_id (int): The domain wanted.

    Raises:
        DbaError: The position has no GTID of that domain.
    """
    parts = raw.split(",") if isinstance(raw, str) and "," in raw else ()
    if not parts:
        found = parse(raw)
        if found.domain_id == domain_id:
            return found
    for part in parts:
        part = trim_space(part)
        if not part:
            continue
        try:
            gtid = parse(part)
        except DbaError:
            continue
        if gtid.domain_id == domain_id:
            return gtid
    raise DbaError(f"The position {raw!r} has no GTID of the domain {domain_id}.")


# operator: pkg/replication/gtid.go ParseRawGtidInMetaFile
def raw_gtid_in_binlog_info(data: bytes) -> str:
    """The GTID position in a backup's binary log file, one line of
    ``<binary log> <offset> <gtid position>`` (``mariadb_backup_binlog_info``
    of mariadb-backup), as text.

    Args:
        data (bytes): The file's content.

    Raises:
        DbaError: The file is empty or has fewer than three fields.
    """
    found = fields(data.decode("utf-8", "replace"))
    if not found:
        raise DbaError("The backup's binary log file is empty.")
    if len(found) < 3:
        raise DbaError("The backup's binary log file has no GTID position: it has fewer than three fields.")
    return found[2]


# operator: pkg/replication/gtid.go ParseAllGtids
def parse_all(raw: str) -> list:
    """Every GTID of a position, in its order; empty parts are skipped. A
    position without a comma is one GTID, not trimmed.

    Args:
        raw (str): The position, GTIDs separated by commas.

    Raises:
        DbaError: The position is empty, or a part is not a GTID.
    """
    if not isinstance(raw, str) or not raw:
        raise DbaError("A GTID position was expected and none was given.")
    if "," not in raw:
        return [parse(raw)]
    return [parse(part) for part in map(trim_space, raw.split(",")) if part]


# operator: pkg/replication/gtid.go FilterByDomain
def filter_by_domain(gtids, *domain_ids: int) -> list:
    """The GTIDs of the domains given, in their order.

    Args:
        gtids: The GTIDs.
        *domain_ids (int): The domains to keep.
    """
    keep = set(domain_ids)
    return [g for g in gtids if g.domain_id in keep]


# operator: pkg/replication/gtid.go GtidsToString
def to_position(*gtids: Gtid) -> str:
    """GTIDs as one position, separated by commas.

    Args:
        *gtids (Gtid): The GTIDs.
    """
    return ",".join(str(g) for g in gtids)


# operator: pkg/replication/gtid.go MergeByDomain
def merge_by_domain(*lists) -> list:
    """GTIDs merged by domain, a later GTID of a domain replacing an earlier
    one, sorted by domain.

    Args:
        *lists: Lists of GTIDs, in the order they are merged.
    """
    by_domain = {}
    for gtids in lists:
        for gtid in gtids or ():
            by_domain[gtid.domain_id] = gtid
    return [by_domain[d] for d in sorted(by_domain)]
