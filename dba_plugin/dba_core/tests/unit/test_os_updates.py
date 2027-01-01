# Copyright (c) 2027, MariaDB plc.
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


"""The daily security updates of the nodes: who goes first, what is written on them, and how they are read."""

# cSpell:ignore MariaDB garbd

import re

import pytest

from dba_plugin.dba_core.lib import os_updates, vm_install
from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.access.fake import FakeAccess, FakeNodes, fake_node
from dba_plugin.dba_core.lib.cluster import engine

MEMBERS = [fake_node(f"db-{i}", group="db", index=i, set="main", private_address=f"10.0.0.{i}/24") for i in (1, 2)]


def reading(text, node=MEMBERS[0]):
    return os_updates.read(FakeAccess(node).expect("run", argv=lambda argv: argv[2] == os_updates._READ,
                                                   as_root=True, timeout=60, answer=text))


def test_the_last_member_of_a_set_goes_first():
    assert os_updates.first_of(MEMBERS)["name"] == "db-2"
    assert os_updates.first_of(MEMBERS[:1]) is None, "nobody to wait for"
    assert os_updates.first_of([MEMBERS[0], fake_node("db-2", set="main")]) is None, "not reached by the others"


@pytest.mark.parametrize("node, first, command, time", [
    (MEMBERS[0], MEMBERS[1], "mariadb-dba-os-updates 10.0.0.2 3306\n", "05:00"),
    (MEMBERS[1], MEMBERS[1], "mariadb-dba-os-updates \n", "01:00"),
    (MEMBERS[0], None, "mariadb-dba-os-updates \n", "05:00")])
def test_a_node_waits_for_the_first_of_its_set(monkeypatch, node, first, command, time):
    answers, scripts = [b"changed\n", b"changed\n"], []
    monkeypatch.setattr(vm_install, "install_os_packages",
                        lambda access, packages, *, task=None: scripts.append(packages) or True)
    access = FakeAccess(node)
    access.stub("run", answer=lambda call: scripts.append(call["argv"][2]) or answers.pop(0))
    assert os_updates.set_up(access, first)
    script, package, again = scripts
    assert package == ("unattended-upgrades",) and script == again
    assert script.index(os_updates._SETTINGS) < script.index("dpkg-query"), "Debian's own times are off before"
    assert command in script and f"OnCalendar=*-*-* {time}\n" in script
    assert script.index("result=waiting") < script.index("dpkg-query"), "one whose package fails is overdue some day"
    assert "/opt/mariadb/bin/mariadb --no-defaults" in script and "/dev/tcp" not in script, (
        "a bare connection counts against the server's max_connect_errors")
    assert "Persistent" not in script, "a set would update at once after an outage"
    assert not re.search("@[A-Z_]+@", script), "every placeholder is filled in"


def test_a_node_with_its_updates_set_up_is_asked_once():
    access = FakeAccess(MEMBERS[0]).expect("run", as_root=True, answer=b"")
    assert os_updates.set_up(access, MEMBERS[1]) is False


def test_what_a_node_says_of_its_updates():
    assert reading("result=ok\nupdated=1000\nsince=900\npending=0\nnow=2000\nreboot=yes\nrestart=mariadb manager\n") == {
        "result": "ok", "updated_at": 1000, "pending": 0, "restart": ["mariadb", "manager"], "reboot": True,
        "overdue": False}
    assert reading("result=waiting\nsince=1000\nnow=2000\n")["overdue"] is False, "the first run is still to come"
    late = 1000 + os_updates.OVERDUE_SECONDS + 1
    assert reading(f"result=waiting\nsince=1000\nnow={late}\n")["overdue"]
    assert reading(f"result=held\nupdated=1000\nsince=900\npending=3\nnow={late}\n")["overdue"]
    assert reading("off\n") is None
    assert os_updates.read(FakeAccess(MEMBERS[0]).expect("run", raises=NodeUnreachable("no route"))) is None


def test_only_updates_that_did_not_succeed_for_days_are_a_finding():
    entry = {"result": "failed", "overdue": False}
    assert os_updates.finding("db-1", entry) is None
    assert "journalctl -u mariadb-dba-os-updates.service" in os_updates.finding("db-1", {**entry, "overdue": True})


@pytest.mark.parametrize("state, asked", [("running", True), ("stopped", True), (NodeUnreachable("no route"), False)])
def test_a_node_that_just_did_not_answer_is_not_asked_for_its_updates(monkeypatch, state, asked):
    nodes, read = FakeNodes(MEMBERS[:1]), []
    answer = {"raises": state} if isinstance(state, Exception) else {"answer": state}
    nodes["db-1"].stub("service", **answer)
    entry = {"result": "failed", "overdue": True}
    monkeypatch.setattr(os_updates, "read", lambda access: read.append(access.node["name"]) or entry)
    readings = engine.read({}, engine.Nodes(nodes.nodes, nodes.access))
    assert read == (["db-1"] if asked else [])
    assert readings["os_updates"] == ({"db-1": entry} if asked else {})
    assert [finding["severity"] for finding in readings["findings"]] == (["warning"] if asked else [])
