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
# Translated from mariadb-operator, pkg/galera/recovery/recovery_test.go, at
# the commit named in lib/cluster/operator/UPSTREAM. Copyright (c) 2023
# MariaDB plc, MIT licence; see lib/cluster/operator/LICENSE.

"""Tests for a Galera node's state file and recovered position."""

# cSpell:ignore MariaDB grastate seqno wsrep mariadbd InnoDB liburing pclmulqdq ibtmp ubu

import pytest

from dba_plugin.dba_core.lib.cluster import galera_state as gs
from dba_plugin.dba_core.lib.cluster.galera_state import Bootstrap, GaleraState
from dba_plugin.dba_core.lib.general import DbaError

UUID = "05f061bd-02a3-11ee-857c-aa370ff6666b"

# What --wsrep-recover logs before the position (cut short; the upstream
# fixtures repeat many more such lines).
_START = """\
2023-06-04  8:24:23 0 [Note] Starting MariaDB 10.11.3-MariaDB-1:10.11.3+maria~ubu2204 source revision 0bb31039 as process 86033
2023-06-04  8:24:23 0 [Note] InnoDB: Compressed tables use zlib 1.2.11
2023-06-04  8:24:23 0 [Note] InnoDB: Using liburing
2023-06-04  8:24:23 0 [Note] InnoDB: Setting file './ibtmp1' size to 12.000MiB. Physically writing the file full; Please wait ...
2023-06-04  8:24:23 0 [Note] InnoDB: log sequence number 54530; transaction id 30
2023-06-04  8:24:23 0 [Warning] InnoDB: Skipping buffer pool dump/restore during wsrep recovery.
2023-06-04  8:24:23 0 [Note] Server socket created on IP: '0.0.0.0'.
"""
_GALERA_START = """\
2025-10-14 10:14:25 0 [Note] slave_connections_needed_for_purge changed to 0 because of Galera. Change it to 1 or higher if this Galera node is also Master in a normal replication setup
2025-10-14 10:14:26 server_audit: MariaDB Audit Plugin version 2.5.0 STARTED.
2025-10-14 10:14:26 server_audit: logging started to the file /var/lib/mysql/server_audit.log.
2025-10-14 10:14:26 0 [Note] Server socket created on IP: '::'.
"""


def recovered(position: str, start: str = _START, end: str = "Warning: Memory not freed: 280\n") -> str:
    return f"{start}2023-06-04  8:24:23 0 [Note] WSREP: Recovered position: {position}\n{end}"


# operator: pkg/galera/recovery/recovery_test.go TestGaleraStateMarshal
@pytest.mark.parametrize("state, expected", [
    (GaleraState("2.1", "foo", 1, False), None),
    (GaleraState("2.1", UUID, 1, False), f"version: 2.1\nuuid: {UUID}\nseqno: 1\nsafe_to_bootstrap: 0"),
    (GaleraState("2.1", UUID, 1, True), f"version: 2.1\nuuid: {UUID}\nseqno: 1\nsafe_to_bootstrap: 1"),
    (GaleraState("2.1", UUID, -1, False), f"version: 2.1\nuuid: {UUID}\nseqno: -1\nsafe_to_bootstrap: 0"),
])
def test_state_file_written(state, expected):
    if expected is None:
        with pytest.raises(DbaError):
            state.to_file()
    else:
        assert state.to_file() == expected.encode()


# operator: pkg/galera/recovery/recovery_test.go TestGaleraStateUnmarshal
@pytest.mark.parametrize("data, expected", [
    ("\n", None),
    (f"# GALERA saved state\nversion: 2.1\nuuid:    {UUID}\nseqno:   1\nsafe_to_bootstrap: 1",
     GaleraState("2.1", UUID, 1, True)),
    (f"# GALERA saved state\nversion: \t\t\t2.1\nuuid:  {UUID}\nseqno:   \t\t\t\t1\nsafe_to_bootstrap: \t\t\t1",
     GaleraState("2.1", UUID, 1, True)),
    ("# GALERA saved state\nversion: 2.1\nuuid:    foo\nseqno:   -1\nsafe_to_bootstrap: 1", None),
    (f"# GALERA saved state\nversion: 2.1\nuuid:    {UUID}\nseqno:   foo\nsafe_to_bootstrap: 1", None),
    (f"# GALERA saved state\nversion: 2.1\nuuid:    {UUID}\nseqno:   1\nsafe_to_bootstrap: true", None),
    (f"version: 2.1\nuuid: {UUID}\nseqno: 1\nsafe_to_bootstrap: 1", GaleraState("2.1", UUID, 1, True)),
    (f"version: 2.1\nuuid: {UUID}\nseqno: 1\nsafe_to_bootstrap: 0", GaleraState("2.1", UUID, 1, False)),
    (f"version: 2.1\nuuid: {UUID}\nseqno: -1\nsafe_to_bootstrap: 0", GaleraState("2.1", UUID, -1, False)),
    (f"version: 2.1\nuuid: {UUID}\nseqno: 1", None),
    (f"version: 2.1\nuuid: {UUID}\nsafe_to_bootstrap: 0", None),
    # Not upstream: safe_to_bootstrap is 0 or 1, and a number has no spaces inside.
    (f"version: 2.1\nuuid: {UUID}\nseqno: 1\nsafe_to_bootstrap: 2", None),
    (f"version: 2.1\nuuid: {UUID}\nseqno: 1 0\nsafe_to_bootstrap: 1", None),
    # As upstream: lines end at \n (\r\n too) only, Go's white space is trimmed, numbers have 64 bits.
    (f"version: 2.1\r\nuuid: {UUID}\r\nseqno:\u3000-0\x85\r\nsafe_to_bootstrap: +1\r\n",
     GaleraState("2.1", UUID, 0, True)),
    (f"version: 2.1\x1cuuid: {UUID}\nseqno: 1\nsafe_to_bootstrap: 1", None),
    (f"version: 2.1\nuuid: {UUID}\nseqno: 1\nsafe_to_bootstrap: 1\vseqno: 2", None),
    (f"version: 2.1\nuuid: {UUID}\nseqno: 9223372036854775808\nsafe_to_bootstrap: 1", None),
    (f"version: 2.1\nuuid: {UUID}\nseqno: -9223372036854775808\nsafe_to_bootstrap: 1",
     GaleraState("2.1", UUID, -2**63, True)),
])
def test_state_file_read(data, expected):
    if expected is None:
        with pytest.raises(DbaError):
            gs.parse_grastate(data.encode())
    else:
        assert gs.parse_grastate(data.encode()) == expected


def test_state_file_round_trip():
    state = GaleraState("2.1", UUID, 42, True)
    assert gs.parse_grastate(state.to_file()) == state


# operator: pkg/galera/recovery/recovery_test.go TestBootstrapValidate
@pytest.mark.parametrize("bootstrap, valid", [
    (Bootstrap("foo", 1), False),
    (Bootstrap(gs.ZERO_UUID, 1), False),
    (Bootstrap(UUID, 1), True),
    (Bootstrap(UUID, 0), True),
    (Bootstrap(UUID, -1), False),
])
def test_bootstrap_validate(bootstrap, valid):
    if valid:
        bootstrap.validate()
    else:
        with pytest.raises(DbaError):
            bootstrap.validate()


# operator: pkg/galera/recovery/recovery_test.go TestBootstrapUnmarshal
@pytest.mark.parametrize("text, expected", [
    ("\n", None),
    (_START, None),
    ("2023-06-04  8:24:23 0 [Note] WSREP: Recovered position: foo:1", None),
    ("2023-06-04  8:24:23 0 [Note] WSREP: Recovered position: 15d9a0ef-02b1-11ee-9499-decd8e34642e:bar", None),
    (recovered("15d9a0ef-02b1-11ee-9499-decd8e34642e:1"), Bootstrap("15d9a0ef-02b1-11ee-9499-decd8e34642e", 1)),
    (recovered("808ffebd-a7f3-11f0-b6b4-b3b81fce961a:48451,201-2001-48431", _GALERA_START,
               "2025-10-14 10:14:26 server_audit: STOPPED\n"),
     Bootstrap("808ffebd-a7f3-11f0-b6b4-b3b81fce961a", 48451)),
    (recovered("808ffebd-a7f3-11f0-b6b4-b3b81fce961a:201-2001-48431,48451", _GALERA_START,
               "2025-10-14 10:14:26 server_audit: STOPPED\n"),
     Bootstrap("808ffebd-a7f3-11f0-b6b4-b3b81fce961a", 48451)),
    (recovered("15d9a0ef-02b1-11ee-9499-decd8e34642e:1") + recovered("0794bb7b-0614-41cd-8301-4fe1d55a1f60:2")
     + recovered("08dd3b99-ac6b-46f8-84bd-8cb8f9f949b0:3", end="Warning: Memory not freed: 280\t\n"),
     Bootstrap("08dd3b99-ac6b-46f8-84bd-8cb8f9f949b0", 3)),
    (recovered("808ffebd-a7f3-11f0-b6b4-b3b81fce961a:48451,201-2001-48431", _GALERA_START)
     + recovered("808ffebd-a7f3-11f0-b6b4-b3b81fce961b:48452,201-2001-48431", _GALERA_START)
     + recovered("808ffebd-a7f3-11f0-b6b4-b3b81fce961c:48453,201-2001-48431", _GALERA_START),
     Bootstrap("808ffebd-a7f3-11f0-b6b4-b3b81fce961c", 48453)),
    # As upstream: lines end at \n only, and a sequence number has 64 bits.
    (recovered(f"{UUID}:1").replace("\n", "\x1c") + recovered(f"{UUID}:2").replace("\n", "\u2028"), None),
    (recovered(f"{UUID}:1") + recovered(f"{UUID}:2").replace("\n", "\r\n"), Bootstrap(UUID, 2)),
    (recovered(f"{UUID}:9223372036854775808"), None),
    (recovered(f"{UUID}:9223372036854775808,5"), Bootstrap(UUID, 5)),
])
def test_recovered_position(text, expected):
    if expected is None:
        with pytest.raises(DbaError):
            gs.parse_recovered_position(text)
    else:
        assert gs.parse_recovered_position(text) == expected


@pytest.mark.parametrize("a, b, expected", [
    (Bootstrap(UUID, 1), Bootstrap(UUID, 2), -1),
    (GaleraState("2.1", UUID, 3, False), Bootstrap(gs.ZERO_UUID, 3), 0),
    (Bootstrap(UUID, 4), GaleraState("2.1", UUID, -1, False), 1),
    (Bootstrap(UUID, -1), None, 1),
])
def test_compare_by_sequence_number(a, b, expected):
    assert a.compare(b) == expected
