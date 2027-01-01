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

"""A deployment's status (dba_plugin/docs/topology-manager-contract.md,
section 6.1), built in one place from what was read.

The provisioner reads the nodes at the vendor; the engine reads the sets'
members and the components on the nodes. Both hand what they read to
:func:`build`, which holds every rule of the answer: the state of a set and
how many failures it tolerates, the state of the deployment, the summaries.
Nothing here reaches a vendor or a node.

What the engine read is ``readings``::

    {"sets": {"main": {"kind": "galera",            # where the design lacks the set
                       "version": "11.8.10",
                       "members": [{"id", "node", "role", "state", "detail",
                                    "position", "view"}, ...],
                       "failover_candidates": 1}},   # async sets only
     "components": {"shop-test-db-1/mariadb": "running", ...},
     "endpoints": [...],
     "findings": [...]}

A set that was read and is not among the design's - the file is not at hand -
is reported too, of the ``kind`` its reading names; without one its state is
``unknown``. A set or component without a reading is ``unknown``. The readers
map what they read to the contract's words; the builder trusts them.
"""

# cSpell:ignore mysqlsh MariaDB garbd

from collections import Counter

from dba_plugin.dba_core.lib.general import as_dict, is_int
from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology import options as options_lib
from dba_plugin.dba_core.lib.topology.validation import WARNING
from dba_plugin.dba_core.lib.vendor import STATE_READY

# A member whose server runs, whether or not it serves.
_UP = frozenset({"online", "joining", "donor", "error"})
# Set states in which the set stops the deployment, and in which it works with less.
_DOWN = frozenset({"no_quorum", "unavailable"})
_DEGRADED = frozenset({"partial", "no_tolerance"})
_COMPONENT_DEGRADED = frozenset({"stopped", "failed", "missing"})
# A Galera set whose writer is gone: every member the engine started is read-only until one is given the writes.
_NO_WRITER = "None takes writes now: give a synced member the writes with the failover action."
_NOT_READ = "The state of the set could not be read."


def _members(count: int) -> str:
    return f"{count} member{'s' if count != 1 else ''}"


def set_state(kind: str, members: list, failover_candidates=None) -> tuple:
    """A set's state, the further member failures it tolerates (None where
    unknown) and its summary, from the states of its members.

    Galera: a member votes while it is in the primary view, arbiters
    included and whatever its state - a donor or a joiner is part of the
    primary component; the set accepts writes while an online database
    member is in it, and
    tolerates ``floor((votes - 1) / 2)`` failures; its summary counts a
    member as online only inside the primary view, and says where none
    of them takes writes, or several do. Async: the set accepts
    writes while its writer is online, and tolerates one failure per replica
    that passes the failover candidate check - ``failover_candidates``. An
    async set with several members taking writes is ``no_tolerance``: its
    data parts ways, and no failover can tell which is the primary. A
    set of one member is ``ok`` while it is online: it tolerates no
    failure, as its design asks.
    """
    if kind not in cat.KINDS or not members or any(m["state"] == "unknown" for m in members):
        return "unknown", None, _NOT_READ
    total = len(members)
    if kind == cat.KIND_GALERA:
        votes = [m for m in members if m.get("view") == "primary"]
        online = sum(m["state"] == "online" for m in votes)
        writable = any(m["role"] != "arbiter" and m["state"] == "online" for m in votes)
        complete = len(votes) == total and online == total
    else:
        online = sum(m["state"] == "online" for m in members)
        writable = bool(_writers(members))
        complete = online == total
    if not writable:
        up = sum(m["state"] in _UP for m in members)
        if up:
            return "no_quorum", 0, f"{up} of {_members(total)} are up, and none accepts writes."
        return "unavailable", 0, "No member is up."
    split = _split(kind, members)
    if split:
        return "no_tolerance", 0, (f"{' and '.join(f'`{n}`' for n in split)} all take writes, and their data parts "
                                   f"ways. {cat.SETTLE_SEVERAL_WRITERS}")
    if total == 1 and complete:
        # a set designed with one member: nothing can take over, by design
        return "ok", 0, "Its one member is online; the set has no other member to take over."
    if kind == cat.KIND_GALERA:
        tolerates = (len(votes) - 1) // 2
    elif is_int(failover_candidates):
        tolerates = failover_candidates
    else:
        return "unknown", None, "The failover candidates of the set could not be read."
    counted = f"{online} of {_members(total)} are online." if online < total else f"All {_members(total)} are online."
    state = "no_tolerance" if tolerates == 0 else "ok" if complete else "partial"
    if kind == cat.KIND_GALERA:
        taking = [m["node"] for m in votes if m["role"] == "writer"]   # a donor writes too
        if not taking:
            return state, tolerates, f"{counted} {_NO_WRITER}"
        if len(taking) > 1:
            return state, tolerates, (f"{counted} {' and '.join(f'`{n}`' for n in taking)} all take writes: the next "
                                      "deploy keeps one of them.")
    if tolerates == 0:
        return state, 0, f"{counted} Losing one {'more ' if online < total else ''}stops the set."
    lose = f"{tolerates} more" if online < total else str(tolerates)
    return state, tolerates, f"{counted} It keeps accepting writes after losing {lose}."


def _writers(members: list) -> list:
    """The nodes of the members that take writes."""
    return [m["node"] for m in members if m["role"] == "writer" and m["state"] == "online"]


def _split(kind, members: list) -> list:
    """The members taking writes of an async set where several do - none
    of them is the writer then; else none."""
    writers = _writers(members) if kind == cat.KIND_ASYNC else []
    return writers if len(writers) > 1 else []


def _set(details: dict, reading: dict, vendor, capabilities=None, file=None) -> dict:
    kind = details.get("kind") or reading.get("kind")
    members = list(reading.get("members") or [])
    state, tolerates, summary = set_state(kind, members, reading.get("failover_candidates"))
    return {"kind": kind, "version": reading.get("version") or details.get("version"),
            "actions": options_lib.offered_actions(kind, vendor, capabilities, file) if kind in cat.KINDS else [],
            "state": state, "tolerates": tolerates,
            "summary": summary, "writer": _writer(kind, members),
            "members": members}


def _writer(kind, members: list):
    """The set's writer, an online one first; None where it has none, or
    several members of an async set take writes (:func:`_split`)."""
    if _split(kind, members):
        return None
    online = _writers(members)
    return online[0] if online else next((m["node"] for m in members if m["role"] == "writer"), None)


def _node(node, components: dict, os_updates: dict) -> dict:
    return {"name": node["name"], "group": node["group"], "state": node["state"],
            "private_address": node["private_address"], "public_address": node["public_address"],
            "components": [{"id": f"{node['name']}/{c}", "component": c,
                            "state": components.get(f"{node['name']}/{c}", "unknown")}
                           for c in node["components"]],
            "os_updates": os_updates.get(node["name"])}


def deployment_state(operation, sets: dict, nodes: list, findings: list) -> str:
    """The deployment's state: ``changing`` while an operation runs, ``down``
    while a set is, ``degraded`` while anything is missing or not ready,
    ``unknown`` while anything is not known - or nothing was read at all -
    else ``ok``."""
    if operation:
        return "changing"
    set_states = {s["state"] for s in sets.values()}
    component_states = {c["state"] for n in nodes for c in n["components"]}
    if set_states & _DOWN:
        return "down"
    if (findings or set_states & _DEGRADED or component_states & _COMPONENT_DEGRADED
            or any(n["state"] != STATE_READY for n in nodes)):
        return "degraded"
    if ("unknown" in set_states or "unknown" in component_states or not nodes
            or not (set_states or component_states)):
        return "unknown"
    return "ok"


def _answer(deployment_id, name: str, vendor, state: str, deployed_revision, file_revision, read_at: str,
            operation=None, sets=None, nodes=None, endpoints=None, findings=None) -> dict:
    """The answer's shape, every key of section 6.1 in it."""
    return {"deployment_id": deployment_id, "name": name, "vendor": vendor, "state": state,
            "design_revision": {"deployed": deployed_revision, "file": file_revision}, "read_at": read_at,
            "operation": operation, "sets": sets or {}, "links": [], "nodes": nodes or [],
            "endpoints": endpoints or [], "findings": findings or []}


def build(*, deployment_id, name: str, vendor, vendor_name: str, deployed_revision, file_revision,
          read_at: str, operation, nodes: list, group_counts=None, sets=None, readings=None,
          capabilities=None) -> dict:
    """The status of a deployment.

    Args:
        deployment_id (str): The deployment's id.
        name (str): ``<topology>/<target>``.
        vendor (str): The target's vendor.
        vendor_name (str): The vendor as messages name it.
        deployed_revision (str): The design revision last deployed.
        file_revision (str): The file's; None where the file is not at hand.
        read_at (str): When it was read.
        operation (dict): The running operation, or None.
        nodes (list): The nodes the provisioner read, as its ``Node``.
        group_counts (dict): Each group's node count the file asks for;
            None where the file is not at hand.
        sets (dict): The design's sets; None where the file is not at hand.
        readings (dict): What the engine read (see the module); None
            without the engine.
        capabilities: What the target's provisioner offers, for each
            set's ``actions``; None where it is not known.
    """
    readings = as_dict(readings)
    counts = Counter(node["group"] for node in nodes)
    findings = [{"severity": WARNING, "node": node["name"],
                 "message": f"{node['name']} is {node['state']} at {vendor_name}."}
                for node in nodes if node["state"] != STATE_READY]
    findings += [{"severity": WARNING, "group": group,
                  "message": f"The group `{group}` has {counts[group]} of {count} nodes. "
                             "Deploy to create the others."}
                 for group, count in as_dict(group_counts).items() if is_int(count) and counts[group] < count]
    findings += readings.get("findings") or []
    os_updates = as_dict(readings.get("os_updates"))
    read_sets = as_dict(readings.get("sets"))
    designed = as_dict(sets)
    set_entries = {set_name: _set(as_dict(designed.get(set_name)), as_dict(read_sets.get(set_name)), vendor,
                                  capabilities, sets is not None)
                   for set_name in dict.fromkeys([*designed, *read_sets])}
    components = as_dict(readings.get("components"))
    node_entries = [_node(node, components, os_updates) for node in nodes]
    return _answer(deployment_id, name, vendor, deployment_state(operation, set_entries, node_entries, findings),
                   deployed_revision, file_revision, read_at, operation, set_entries, node_entries,
                   list(readings.get("endpoints") or []), findings)


def not_deployed(name: str, vendor, file_revision, read_at: str) -> dict:
    """The status of a target that is not deployed."""
    return _answer(None, name, vendor, "not_deployed", None, file_revision, read_at)
