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

"""Tests that the operator port map (lib/cluster/operator/PORTMAP.json)
and the ``# operator:`` markers in the ported files agree, so that the
upstream check reports every Go function a file was translated from."""

# cSpell:ignore MariaDB

import json
import re
from pathlib import Path

import pytest

CORE = Path(__file__).resolve().parents[2]
OPERATOR = CORE / "lib" / "cluster" / "operator"
_MARKER = re.compile(r"^\s*# operator: (\S+) (\S+)\s*$", re.MULTILINE)


def port_map() -> dict:
    return json.loads((OPERATOR / "PORTMAP.json").read_text(encoding="utf-8"))


def markers(path: Path) -> dict:
    found = {}
    for go_file, function in _MARKER.findall(path.read_text(encoding="utf-8")):
        found.setdefault(go_file, []).append(function)
    return found


def test_the_pin_names_a_commit():
    pin = dict(line.split(": ", 1) for line in (OPERATOR / "UPSTREAM").read_text(encoding="utf-8").splitlines())
    assert re.fullmatch(r"[0-9a-f]{40}", pin["commit"]) and pin["repository"].startswith("https://")
    assert "MIT" in (OPERATOR / "LICENSE").read_text(encoding="utf-8")


@pytest.mark.parametrize("ported", sorted(port_map()["ports"]))
def test_markers_match_the_port_map(ported):
    path = CORE / ported
    assert path.is_file(), f"{ported} is in the port map but does not exist."
    mapped = port_map()["ports"][ported]
    found = markers(path)
    assert {f: sorted(fs) for f, fs in found.items()} == {f: sorted(fs) for f, fs in mapped.items()}
    assert all(len(set(fs)) == len(fs) for fs in found.values()), f"{ported} marks a function twice."


def test_every_mapped_file_is_watched_and_ported_files_say_where_from():
    pm = port_map()
    go_files = {f for mapped in pm["ports"].values() for f in mapped} | set(pm["not_ported"])
    assert all(any(f.startswith(folder + "/") for folder in pm["watch"]) for f in go_files)
    for ported in pm["ports"]:
        head = (CORE / ported).read_text(encoding="utf-8")[:2000]
        assert "mariadb-operator" in head and "MIT" in head, f"{ported} lacks the upstream notice."
    ported_functions = {(f, fn) for mapped in pm["ports"].values() for f, fns in mapped.items() for fn in fns}
    left_out = {(f, fn) for f, entry in pm["not_ported"].items() for fn in entry.get("functions", ())}
    assert not ported_functions & left_out


def test_every_module_of_the_package_with_markers_is_mapped():
    for path in (CORE / "lib" / "cluster").rglob("*.py"):
        if markers(path):
            assert path.relative_to(CORE).as_posix() in port_map()["ports"]
