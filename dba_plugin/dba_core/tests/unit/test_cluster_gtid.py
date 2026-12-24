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
# Translated from mariadb-operator, pkg/replication/gtid_test.go, at the
# commit named in lib/cluster/operator/UPSTREAM. Copyright (c) 2023 MariaDB
# plc, MIT licence; see lib/cluster/operator/LICENSE.

"""Tests for GTIDs: parsing, comparing, merging by domain."""

# cSpell:ignore MariaDB

import pytest

from dba_plugin.dba_core.lib.cluster import gtid
from dba_plugin.dba_core.lib.cluster.gtid import Gtid
from dba_plugin.dba_core.lib.general import DbaError


# operator: pkg/replication/gtid_test.go TestParseGtid
@pytest.mark.parametrize("raw, domain, expected", [
    ("", 0, None),
    ("foo", 0, None),
    ("1-2", 0, None),
    ("1-2-3-4", 0, None),
    ("a-2-3", 0, None),
    ("1-b-3", 0, None),
    ("1-2-c", 0, None),
    ("0-0-0", 0, Gtid(0, 0, 0)),
    ("0-2001-48431", 0, Gtid(0, 2001, 48431)),
    ("0-4294967295-18446744073709551615", 0, Gtid(0, 4294967295, 18446744073709551615)),
    ("2-a-48438,0-2001-48431,1-2101-48436", 0, Gtid(0, 2001, 48431)),
    (",0-2002-48432", 0, Gtid(0, 2002, 48432)),
    ("0-2001-48431,0-2002-48432", 0, Gtid(0, 2001, 48431)),
    ("2-2201-48438,1-2101-48436,0-2001-48431", 0, Gtid(0, 2001, 48431)),
    ("0-2001-48431,2-2201-48438,1-2101-48436", 0, Gtid(0, 2001, 48431)),
    ("2-2201-48438,0-2001-48431,1-2101-48436", 0, Gtid(0, 2001, 48431)),
    ("2-2201-48438,1-2101-48436,0-2001-48431", 1, Gtid(1, 2101, 48436)),
    ("2-2201-48438,1-2101-48436,0-2001-48431", 5, None),
    # Not upstream: a single GTID of another domain is not the domain's.
    ("1-2101-48436", 0, None),
    # As upstream: a lone GTID is not trimmed, the parts of a list are, by Go's white space.
    (" 0-1-2", 0, None),
    (" 0-1-2 ,", 0, Gtid(0, 1, 2)),
    ("\x1c0-1-2,1-1-1", 0, None),
    ("\u30000-1-2\x85,1-1-1", 0, Gtid(0, 1, 2)),
])
def test_parse_for_domain(raw, domain, expected):
    if expected is None:
        with pytest.raises(DbaError):
            gtid.parse_for_domain(raw, domain)
    else:
        assert gtid.parse_for_domain(raw, domain) == expected


@pytest.mark.parametrize("raw", [
    "0-4294967296-1", "4294967296-0-1", "0-0-18446744073709551616", "+1-2-3", " 1-2-3", "1-2-3 ", "1_0-2-3",
    "-1-2", "\u00b2-2-3",
])
def test_parse_takes_what_the_server_writes_and_nothing_else(raw):
    with pytest.raises(DbaError):
        gtid.parse(raw)


# operator: pkg/replication/gtid_test.go TestParseRawGtidInMetaFile
@pytest.mark.parametrize("data, expected", [
    (b"", None),
    (b"mariadb-repl-bin.000003", None),
    (b"mariadb-repl-bin.000004 456", None),
    (b"mariadb-repl-bin.000001 335 0-10-9", "0-10-9"),
    (b"  mariadb-repl-bin.000002   123    1-2-3  \n", "1-2-3"),
    (b"bin\t12\t2-3-4", "2-3-4"),
    # As upstream: Go's white space, which has no \x1c to \x1f.
    (b"bin\x1c12 2-3-4", None),
    ("bin\u300012\x852-3-4".encode(), "2-3-4"),
])
def test_raw_gtid_in_binlog_info(data, expected):
    if expected is None:
        with pytest.raises(DbaError):
            gtid.raw_gtid_in_binlog_info(data)
    else:
        assert gtid.raw_gtid_in_binlog_info(data) == expected


# operator: pkg/replication/gtid_test.go TestMergeByDomain
@pytest.mark.parametrize("lists, expected", [
    ((), []),
    (([Gtid(0, 1, 6)], [Gtid(10, 2, 8)]), [Gtid(0, 1, 6), Gtid(10, 2, 8)]),
    (([Gtid(0, 1, 6)], [Gtid(0, 1, 3), Gtid(10, 2, 8)]), [Gtid(0, 1, 3), Gtid(10, 2, 8)]),
    (([Gtid(10, 2, 8), Gtid(0, 1, 6)],), [Gtid(0, 1, 6), Gtid(10, 2, 8)]),
])
def test_merge_by_domain(lists, expected):
    assert gtid.merge_by_domain(*lists) == expected


@pytest.mark.parametrize("a, b, less, greater, diff", [
    (Gtid(0, 1, 5), Gtid(0, 2, 9), True, False, 4),
    (Gtid(0, 1, 9), Gtid(0, 2, 5), False, True, -1),
    (Gtid(0, 1, 5), Gtid(0, 2, 5), False, False, -1),
    (Gtid(0, 1, 5), None, False, False, 0),
])
def test_compare_within_a_domain(a, b, less, greater, diff):
    assert (a.less_than(b), a.greater_than(b), a.diff(b)) == (less, greater, diff)


@pytest.mark.parametrize("compare", [Gtid.less_than, Gtid.greater_than, Gtid.diff])
def test_gtids_of_different_domains_are_not_compared(compare):
    with pytest.raises(DbaError, match="different domains"):
        compare(Gtid(0, 1, 5), Gtid(1, 1, 5))


def test_positions_and_text():
    assert str(Gtid(0, 2001, 48431)) == "0-2001-48431"
    assert gtid.parse_all("0-1-6, ,10-2-8") == [Gtid(0, 1, 6), Gtid(10, 2, 8)]
    assert gtid.to_position(Gtid(0, 1, 6), Gtid(10, 2, 8)) == "0-1-6,10-2-8"
    assert gtid.to_position() == ""
    assert gtid.filter_by_domain([Gtid(0, 1, 6), Gtid(10, 2, 8), Gtid(3, 1, 1)], 3, 10) == [Gtid(10, 2, 8),
                                                                                          Gtid(3, 1, 1)]
    assert gtid.parse_all(",\x85 0-1-6") == [Gtid(0, 1, 6)]
    for bad in ("", "0-1-6,foo", " 0-1-6", "\x1c0-1-6,"):
        with pytest.raises(DbaError):
            gtid.parse_all(bad)
