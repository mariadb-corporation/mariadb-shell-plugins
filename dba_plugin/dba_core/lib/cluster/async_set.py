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

"""An async replication set on its nodes: what :mod:`.engine` runs for a
set of the kind ``async`` (topology-manager-analysis.md, sections 3.1 and
4.3).

Every member gets the same configuration but its ``server_id``
(:mod:`.replication_config`): the binary log on, GTID strict mode, and -
where the set has more than one member - semi-sync with ``AFTER_SYNC``,
every member booting read-only and with the primary side off
(``semi_sync_boot_as_replica``), so that a restarted old primary never
takes writes by itself. The engine numbers the members
(:func:`.replication_config.server_ids`): an id a member's option file
holds is kept, one remembered for a node that does not answer is kept for
it, and a new member gets the lowest free one.

The writer is the member with ``read_only`` off; the engine keeps one.
This version sets up a set of one member: a server that is its own writer.
"""

# cSpell:ignore MariaDB

from typing import Optional

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.cluster import async_failover, engine as engine_lib, node_sql
from dba_plugin.dba_core.lib.cluster import replication_config, server
from dba_plugin.dba_core.lib.general import DbaError, as_dict
from dba_plugin.dba_core.lib.topology import catalogue as cat

SEMI_SYNC_WAIT_POINT = "AFTER_SYNC"


def _replication_later(set_name: str, count: int) -> dict:
    return {"what": "set", "name": set_name, "message": (
        f"The set `{set_name}` has {count} members, and replication between members comes with a later version: "
        "deploy sets up a set of one member only.")}


def _without_tls(set_name: str, spec: dict) -> list:
    """The ``not_applied`` entry of a set asking for TLS (contract 10.3),
    which this version does not set up yet."""
    if (spec.get("tls") or "on") == "off":
        return []
    return [{"what": "tls", "name": set_name, "message": (
        f"The set `{set_name}` asks for TLS `{spec.get('tls') or 'on'}`, which comes with a later version: its "
        "servers run without certificates.")}]


def member_config(spec: dict, bind_address, server_id: int, members: int) -> str:
    """The whole option file of one member.

    Args:
        spec (dict): The set, as the design has it.
        bind_address (str): Where it listens: its node access's
            ``listen_address()``.
        server_id (int): Its ``server_id``.
        members (int): How many members the set has.
    """
    semi_sync = members > 1
    replication = replication_config.config_file(
        log_basename=server.LOG_BASENAME, server_id=server_id, gtid_strict_mode=True, semi_sync=semi_sync,
        semi_sync_boot_as_replica=semi_sync,
        semi_sync_master_wait_point=SEMI_SYNC_WAIT_POINT if semi_sync else None)
    return server.config_file(bind_address=bind_address, member_config=replication,
                              options=as_dict(spec.get("options")))


def server_ids(names: list, nodes, remembered: dict) -> dict:
    """The members' server ids: those their option files hold, those
    remembered for members that do not answer, the lowest free ones for
    the others.

    Args:
        names (list): The members' node names.
        nodes (Nodes): The deployment's nodes.
        remembered (dict): The ids given before, by node.
    """
    def held(name):
        try:
            return server.server_id_of(server.read_config(nodes.access(name)))
        except NodeUnreachable:
            return remembered.get(name)

    existing = dict(zip(names, vendor_lib.parallel(*[lambda name=name: held(name) for name in names])))
    return replication_config.server_ids(names, existing)


def plan(set_name: str, spec: dict, nodes, new: list) -> tuple:
    """What deploy would do on the set's members: ``install`` where a
    member's server is not set up, ``configure`` where its option file
    differs from what the file asks for or its server does not run."""
    members = nodes.members(set_name)
    names = {n["name"] for n in members}
    created = [n for n in new if n["name"] not in names]
    count = len(members) + len(created)
    if count > 1:
        return [], [_replication_later(set_name, count)]
    not_applied = _without_tls(set_name, spec) if count else []
    changes = [engine_lib.change("install", f"{n['name']}/{cat.MARIADB}", set_name,
                                 "A new member: deploy sets up its server.") for n in new]
    replaced = {n["name"] for n in new}
    kept = [n for n in members if n["name"] not in replaced]
    if not kept:
        return changes, not_applied
    ids = server_ids([n["name"] for n in kept], nodes, {})
    for node in kept:
        name = f"{node['name']}/{cat.MARIADB}"
        access = nodes.access(node)
        try:
            state = access.service(cat.MARIADB, "status")
            current = server.read_config(access)
        except NodeUnreachable:
            changes.append(engine_lib.change("configure", name, set_name,
                                             f"{node['name']} does not answer; deploy sets up its server once it does."))
            continue
        if state == "missing":
            changes.append(engine_lib.change("install", name, set_name, "Its server is not set up yet."))
        elif current != member_config(spec, access.listen_address(), ids[node["name"]], count):
            changes.append(engine_lib.change("configure", name, set_name,
                                             "Its configuration differs from what the file asks for: deploy writes it "
                                             "and restarts the server."))
        elif state != "running":
            changes.append(engine_lib.change("configure", name, set_name, f"Its server is {state}: deploy starts it."))
    return changes, not_applied


def _set_up(stages, access, content: str) -> None:
    """Sets up one member's server, stage by stage."""
    node = access.node["name"]
    stages.run(f"Define the server of {node}", lambda: server.define(access))
    configured = stages.run(f"Write the configuration of {node}", lambda: server.configure(access, content))
    stages.run(f"Initialize the data directory of {node}", lambda: server.initialize(access))
    started = stages.run(f"Start the server of {node}", lambda: server.start(access))
    if configured and not started:
        stages.run(f"Restart the server of {node} with its new configuration", lambda: server.restart(access))
    stages.run(f"Wait until the server of {node} answers", lambda: server.wait_ready(access, stages.task))


def _make_writer(access) -> bool:
    """Lifts ``read_only`` on the member that is to take writes."""
    if node_sql.read_only(access) is False:
        return False
    node_sql.set_read_only(access, False)
    return True


def deploy(stages, set_name: str, spec: dict, nodes, remembered: dict, keep) -> list:
    """Sets up the set's members; answers its ``not_applied`` entries.

    Args:
        stages (Stages): Where the stages run.
        set_name (str): The set.
        spec (dict): The set, as the design has it.
        nodes (Nodes): The deployment's nodes.
        remembered (dict): The server ids given before, by node.
        keep: Called with the server ids once they are given.
    """
    members = nodes.members(set_name)
    if not members:
        return []
    if len(members) > 1:
        return [_replication_later(set_name, len(members))]
    names = [n["name"] for n in members]
    ids = server_ids(names, nodes, remembered)
    keep(ids)
    [node] = members
    access = nodes.access(node)
    _set_up(stages, access, member_config(spec, access.listen_address(), ids[node["name"]], len(members)))
    stages.run(f"Make {node['name']} the writer of `{set_name}`", lambda: _make_writer(access))
    return _without_tls(set_name, spec)


def _replica_facts(reading) -> Optional[dict]:
    """What the failover check reads of a replica (:mod:`.async_failover`)."""
    if reading.read_only is not True or reading.replica is None:
        return None
    gtid = reading.gtid or {}
    return {"node": reading.member["node"], "ready": True, "io_running": reading.replica.io_running,
            "sql_running": reading.replica.sql_running, "gtid_domain_id": gtid.get("domain_id"),
            "gtid_io_pos": reading.replica.gtid_io_pos, "gtid_current_pos": gtid.get("current_pos")}


def read_members(set_name: str, nodes, components: dict) -> list:
    """Each member's :class:`node_sql.MemberReading`, in member order; a
    member whose server does not run is read without asking it."""
    def one(node):
        state = components.get(f"{node['name']}/{cat.MARIADB}")
        if state == "running":
            return node_sql.read_member(nodes.access(node), cat.KIND_ASYNC)
        if state is None:
            try:
                state = nodes.access(node).service(cat.MARIADB, "status")
            except DbaError as e:
                return node_sql.MemberReading(node_sql.failed_member(node["name"], e), error=e)
            if state == "running":
                return node_sql.read_member(nodes.access(node), cat.KIND_ASYNC)
        return node_sql.stopped_member(node["name"], state)

    members = nodes.members(set_name)
    return vendor_lib.parallel(*[lambda node=node: one(node) for node in members])


def read(set_name: str, nodes, components: dict) -> dict:
    """The set's reading for the status (:func:`node_sql.set_reading`),
    with its failover candidates: the replicas that pass the check."""
    readings = read_members(set_name, nodes, components)
    replicas = [facts for facts in map(_replica_facts, readings) if facts]
    found, _ = async_failover.candidates(replicas)
    return node_sql.set_reading(readings, failover_candidates=len(found))
