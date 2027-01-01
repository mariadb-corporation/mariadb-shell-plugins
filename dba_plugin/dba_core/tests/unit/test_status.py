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

"""Tests for the status builder: the set states, the deployment state and
the answer built from what the provisioner and the engine read."""

# cSpell:ignore mysqlsh MariaDB garbd

import pytest

from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology import status


def member(node, state="online", role="reader", view="primary", component=cat.MARIADB):
    return {"id": f"{node}/{component}", "node": node, "role": role, "state": state, "detail": None,
            "position": None, "view": view}


def galera(*states, arbiter=None):
    """Galera members db-1.. in the states given (db-1 the writer), and a garbd arbiter in ``arbiter``."""
    members = [member(f"db-{i}", state, "writer" if i == 1 else "reader",
                      "primary" if state == "online" else None)
               for i, state in enumerate(states, 1)]
    if arbiter:
        members.append(member("mgmt-1", arbiter, "arbiter", "primary" if arbiter == "online" else None, cat.GARBD))
    return members


@pytest.mark.parametrize("states, arbiter, expected", [
    (("online", "online", "online"), None, ("ok", 1)),
    (("online", "online", "online", "online", "online"), None, ("ok", 2)),
    (("online", "online", "online", "online", "unreachable"), None, ("partial", 1)),
    (("online", "unreachable"), "online", ("no_tolerance", 0)),
    (("online", "online", "unreachable"), None, ("no_tolerance", 0)),
    (("online", "online"), "online", ("ok", 1)),
    (("offline", "offline"), "online", ("no_quorum", 0)),
    (("joining", "unreachable", "unreachable"), None, ("no_quorum", 0)),
    (("unreachable", "offline", "unreachable"), None, ("unavailable", 0)),
    (("online", "unknown", "online"), None, ("unknown", None)),
])
def test_galera_set_states(states, arbiter, expected):
    state, tolerates, summary = status.set_state(cat.KIND_GALERA, galera(*states, arbiter=arbiter))
    assert (state, tolerates) == expected and summary


def test_galera_summaries_match_the_contract():
    assert status.set_state(cat.KIND_GALERA, galera("online", "unreachable", arbiter="online"))[2] == (
        "2 of 3 members are online. Losing one more stops the set.")
    assert status.set_state(cat.KIND_GALERA, galera("online", "online", "online"))[2] == (
        "All 3 members are online. It keeps accepting writes after losing 1.")


def test_a_galera_summary_says_where_none_or_several_take_writes():
    members = galera("unreachable", "online", "online")
    assert status.set_state(cat.KIND_GALERA, members) == ("no_tolerance", 0, (
        "2 of 3 members are online. None takes writes now: give a synced member the writes with the failover action."))
    members = galera("online", "online", "online")
    members[2]["role"] = "writer"
    assert status.set_state(cat.KIND_GALERA, members) == ("ok", 1, (
        "All 3 members are online. `db-1` and `db-3` all take writes: the next deploy keeps one of them."))
    members = galera("donor", "online", "online")
    members[0]["view"] = "primary"
    assert "None takes writes" not in status.set_state(cat.KIND_GALERA, members)[2], "a donor takes writes"


def test_a_galera_member_outside_the_primary_view_does_not_vote():
    members = galera("online", "online", "online")
    for m in members[1:]:
        m["view"] = "non_primary"
    assert status.set_state(cat.KIND_GALERA, members) == (
        "no_tolerance", 0, "1 of 3 members are online. Losing one more stops the set.")
    for m in members:
        m["view"] = "non_primary"
    assert status.set_state(cat.KIND_GALERA, members)[0] == "no_quorum"


def test_a_donor_and_a_joiner_in_the_primary_view_vote():
    members = galera("online", "donor", "joining")
    for m in members[1:]:
        m["view"] = "primary"
    assert status.set_state(cat.KIND_GALERA, members)[:2] == ("partial", 1)
    members[0]["state"] = "offline"
    assert status.set_state(cat.KIND_GALERA, members)[0] == "no_quorum", "no online member takes writes"


def test_an_arbiter_alone_does_not_accept_writes():
    assert status.set_state(cat.KIND_GALERA, galera("offline", "offline", arbiter="online"))[0] == "no_quorum"


def async_set(*states):
    return [member(f"db-{i}", state, "writer" if i == 1 else "reader", None) for i, state in enumerate(states, 1)]


def test_async_set_states_follow_the_failover_candidates():
    assert status.set_state(cat.KIND_ASYNC, async_set("online", "online", "online"), 2)[:2] == ("ok", 2)
    assert status.set_state(cat.KIND_ASYNC, async_set("online", "online", "unreachable"), 1)[:2] == ("partial", 1)
    assert status.set_state(cat.KIND_ASYNC, async_set("online", "online"), 0)[:2] == ("no_tolerance", 0)
    assert status.set_state(cat.KIND_ASYNC, async_set("offline", "online"))[:2] == ("no_quorum", 0)
    assert status.set_state(cat.KIND_ASYNC, async_set("unreachable", "unreachable"))[:2] == ("unavailable", 0)
    assert status.set_state(cat.KIND_ASYNC, async_set("online", "online"))[:2] == ("unknown", None), (
        "without the candidates read, what it tolerates is not known")


def node(name, group="db", state="ready", components=("mariadb",)):
    return {"name": name, "group": group, "state": state, "private_address": "10.0.0.2",
            "public_address": None, "components": list(components)}


def build(nodes, readings=None, operation=None, counts=None, kind=cat.KIND_GALERA):
    return status.build(deployment_id="dp-1", name="shop/test", vendor="hetzner", vendor_name="Hetzner",
                        deployed_revision="a", file_revision="a", read_at="2027-01-12T09:14:03Z",
                        operation=operation, nodes=nodes, group_counts=counts or {"db": len(nodes)},
                        sets={"main": {"kind": kind, "version": "11.8"}}, readings=readings)


def writers(kind, members, candidates=None):
    """The status of a set whose members are ``members``: its entry, and the deployment's state."""
    answer = build([node(m["node"]) for m in members],
                   {"sets": {"main": {"members": members, "failover_candidates": candidates}},
                    "components": {f"{m['node']}/mariadb": "running" for m in members}}, kind=kind)
    return answer["sets"]["main"], answer["state"]


def test_an_async_set_with_two_members_taking_writes_has_no_tolerance_and_no_writer():
    members = async_set("online", "online", "online")
    members[1] = member("db-2", "online", "writer", None)
    main, state = writers(cat.KIND_ASYNC, members, 1)
    assert (main["state"], main["tolerates"], main["writer"], state) == ("no_tolerance", 0, None, "degraded"), (
        "the candidates count for nothing while two take writes")
    assert "`db-1` and `db-2` all take writes" in main["summary"]
    assert main["summary"].endswith(cat.SETTLE_SEVERAL_WRITERS)


def test_an_async_set_names_its_one_writer_and_a_galera_set_takes_writes_on_every_member():
    main, _ = writers(cat.KIND_ASYNC, async_set("online", "online"), 1)
    assert (main["state"], main["writer"]) == ("ok", "db-1")
    main, _ = writers(cat.KIND_GALERA, [member(f"db-{i}", role="writer") for i in (1, 2, 3)])
    assert (main["state"], main["writer"]) == ("ok", "db-1"), "several writers are no split in a Galera set"


def test_without_readings_sets_and_components_are_unknown():
    answer = build([node("db-1"), node("db-2"), node("db-3")])
    assert answer["state"] == "unknown" and answer["findings"] == []
    main = answer["sets"]["main"]
    assert (main["state"], main["tolerates"], main["version"]) == ("unknown", None, "11.8")
    assert main["actions"] == ["deploy", "switchover", "failover", "recover", "start", "stop", "restart", "kill",
                               "rebuild", "upgrade", "benchmark", "backup", "restore", "set_collection",
                               "update_os", "delete"], "what a galera set offers"
    assert {c["state"] for n in answer["nodes"] for c in n["components"]} == {"unknown"}


def readings(*states, components="running"):
    return {"sets": {"main": {"version": "11.8.10", "members": galera(*states)}},
            "components": {f"db-{i}/mariadb": components for i in range(1, len(states) + 1)}}


def test_with_the_engine_the_deployment_is_ok_down_or_degraded():
    nodes = [node("db-1"), node("db-2"), node("db-3")]
    ok = build(nodes, readings("online", "online", "online"))
    assert ok["state"] == "ok" and ok["sets"]["main"]["writer"] == "db-1"
    assert ok["sets"]["main"]["version"] == "11.8.10"
    assert build(nodes, readings("unreachable", "offline", "unreachable"))["state"] == "down"
    assert build(nodes, readings("online", "online", "unreachable"))["state"] == "degraded"
    assert build(nodes, readings("online", "online", "online", components="stopped"))["state"] == "degraded"
    assert build(nodes, readings("online", "online", "online"), operation={"action": "restart"})["state"] == "changing"


def test_a_set_the_engine_could_not_read_is_unknown():
    answer = build([node("db-1")], {"sets": {}, "components": {"db-1/mariadb": "running"}})
    assert answer["sets"]["main"]["state"] == "unknown" and answer["state"] == "unknown"


def test_a_set_read_without_the_file_is_reported():
    read = readings("unreachable", "offline", "unreachable")
    answer = status.build(deployment_id="dp-1", name="shop/test", vendor="hetzner", vendor_name="Hetzner",
                          deployed_revision="a", file_revision=None, read_at="2027-01-12T09:14:03Z",
                          operation=None, nodes=[node("db-1"), node("db-2"), node("db-3")], readings=read)
    assert answer["sets"]["main"]["state"] == "unknown" and answer["state"] == "unknown", "its kind is not known"
    assert answer["sets"]["main"]["actions"] == []
    read["sets"]["main"]["kind"] = cat.KIND_GALERA
    answer = status.build(deployment_id="dp-1", name="shop/test", vendor="hetzner", vendor_name="Hetzner",
                          deployed_revision="a", file_revision=None, read_at="2027-01-12T09:14:03Z",
                          operation=None, nodes=[node("db-1"), node("db-2"), node("db-3")], readings=read)
    assert answer["sets"]["main"]["state"] == "unavailable" and answer["state"] == "down"


def test_a_set_without_a_kind_is_offered_no_actions():
    answer = status.build(deployment_id="dp-1", name="shop/test", vendor="hetzner", vendor_name="Hetzner",
                          deployed_revision="a", file_revision="a", read_at="2027-01-12T09:14:03Z",
                          operation=None, nodes=[node("db-1")], sets={"main": {}})
    assert answer["sets"]["main"]["actions"] == [] and answer["sets"]["main"]["state"] == "unknown"


def test_nothing_read_is_not_ok():
    answer = status.build(deployment_id="dp-1", name="shop/test", vendor="hetzner", vendor_name="Hetzner",
                          deployed_revision="a", file_revision=None, read_at="2027-01-12T09:14:03Z",
                          operation=None, nodes=[node("db-1", components=())])
    assert answer["state"] == "unknown"


def test_nodes_not_ready_or_missing_are_findings():
    answer = build([node("db-1", state="stopped")], counts={"db": 2})
    assert answer["state"] == "degraded"
    assert [f["message"] for f in answer["findings"]] == [
        "db-1 is stopped at Hetzner.", "The group `db` has 1 of 2 nodes. Deploy to create the others."]


def test_not_deployed():
    answer = status.not_deployed("shop/test", "hetzner", "a", "2027-01-12T09:14:03Z")
    assert answer["state"] == "not_deployed" and answer["design_revision"] == {"deployed": None, "file": "a"}
