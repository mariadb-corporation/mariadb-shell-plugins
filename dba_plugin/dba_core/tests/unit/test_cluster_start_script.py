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


"""The server's start script (:data:`.cluster.server.START_SCRIPT`), run in
a local ``sh`` with a stand-in ``mariadbd`` that logs its calls: a Galera
member that crashed is started at the position its recovery found."""

# cSpell:ignore mariadbd grastate seqno

import subprocess

import pytest

from dba_plugin.dba_core.lib.cluster import server

UUID = "8f3c2a8e-1b2c-11ef-9a4b-0242ac120002"

# Logs its arguments; asked to recover, writes what the test gives it to stderr.
_STAND_IN = """#!/bin/sh
echo "$*" >> "$(dirname "$0")/calls"
case " $* " in *" --wsrep-recover "*) cat "$(dirname "$0")/recovers" >&2 2>/dev/null; exit "${RECOVER_EXIT:-0}";; esac
"""


def _start(tmp_path, grastate=None, recovers="", exit_code=0) -> list:
    """Runs the start script over ``tmp_path`` as the data directory; the
    stand-in's calls, one argument string each."""
    if grastate is not None:
        (tmp_path / "grastate.dat").write_text(grastate)
    (tmp_path / "recovers").write_text(recovers)
    program = tmp_path / "mariadbd"
    program.write_text(_STAND_IN)
    program.chmod(0o755)
    script = server.START_SCRIPT.replace(server.DATA_DIR, str(tmp_path))
    assert script != server.START_SCRIPT
    subprocess.run(["sh", "-c", script, "mariadbd", str(program)], check=True, timeout=30,
                   env={"PATH": "/usr/bin:/bin", "RECOVER_EXIT": str(exit_code)})
    return (tmp_path / "calls").read_text().splitlines()


def _grastate(seqno: int) -> str:
    return f"# GALERA saved state\nversion: 2.1\nuuid:    {UUID}\nseqno:   {seqno}\nsafe_to_bootstrap: 0\n"


def test_the_command_runs_the_script_with_the_server_as_its_arguments():
    assert server.SERVICE_COMMAND == ["/bin/sh", "-c", server.START_SCRIPT, "mariadbd", server.MARIADBD]
    assert "\n" not in server.START_SCRIPT, "a service unit takes one line"


@pytest.mark.parametrize("grastate", [None, _grastate(42)], ids=["no Galera state", "a clean stop"])
def test_a_server_that_stopped_cleanly_starts_as_it_is(tmp_path, grastate):
    assert _start(tmp_path, grastate, f"WSREP: Recovered position: {UUID}:7\n") == [""]


@pytest.mark.parametrize("line", [
    f"2026-12-25 17:00:01 0 [Note] WSREP: Recovered position: {UUID}:41",
    f"2026-12-25 17:00:01 0 [Note] WSREP: Recovered position: {UUID}:41,0-1-41",
], ids=["position", "position and GTID"])
def test_a_crashed_member_starts_at_the_position_its_recovery_found(tmp_path, line):
    recovers = f"[Note] InnoDB: Starting crash recovery\nWSREP: Recovered position: {UUID}:3\n{line}\n"
    assert _start(tmp_path, _grastate(-1), recovers) == [
        "--wsrep-recover --disable-log-error", f"--wsrep-start-position={UUID}:41"]


@pytest.mark.parametrize("recovers,exit_code", [
    ("[ERROR] Aborting\n", 1),
    (f"WSREP: Recovered position: {UUID}:-1\n", 0),
    ("WSREP: Recovered position: 00000000:5\n", 0),
], ids=["a failed recovery", "no position", "no UUID"])
def test_a_crashed_member_without_a_recovered_position_starts_as_it_is(tmp_path, recovers, exit_code):
    assert _start(tmp_path, _grastate(-1), recovers, exit_code) == ["--wsrep-recover --disable-log-error", ""]
