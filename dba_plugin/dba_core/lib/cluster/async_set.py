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
set of the kind ``async`` (topology-manager-analysis.md, sections 3.1, 4.3
and 11; contract section 7.1).

Every member gets the same configuration but its ``server_id``
(:mod:`.replication_config`): the binary log on, every member logging what
it applies (``log_slave_updates``), GTID strict mode, and - where the set
has more than one member - semi-sync with ``AFTER_SYNC``, every member
booting read-only and with the primary side off
(``semi_sync_boot_as_replica``), so that a restarted old primary never
takes writes by itself. The engine numbers the members
(:func:`.replication_config.server_ids`): an id a member's option file
holds is kept, one remembered for a node that does not answer is kept for
it, and a new member gets the lowest free one.

The writer is the member with ``read_only`` off; roles are read from the
nodes (:func:`writer_of`). Deploy keeps one and points every other member
at it (:mod:`.async_topology`): a new member replicates from an empty
start where the primary's binary logs reach back that far, else it is
seeded with ``mariadb-backup`` (:mod:`.async_provision`). Nothing moves the
writer by itself: ``switchover`` and ``failover`` (:data:`ACTIONS`), and the
node command ``rebuild`` (:func:`rebuild_member`), are started by a person or an agent.
"""

# cSpell:ignore MariaDB

import functools
import secrets
from typing import Optional

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.cluster import async_failover, async_provision, async_switchover, async_topology
from dba_plugin.dba_core.lib.cluster import engine as engine_lib, node_sql, replication_config, server, tls as tls_lib
from dba_plugin.dba_core.lib.general import DbaError, as_dict
from dba_plugin.dba_core.lib.topology import catalogue as cat

SEMI_SYNC_WAIT_POINT = "AFTER_SYNC"
# The options whose value in the option file is the start value only: at
# run time the engine keeps the writer's read_only off and semi-sync's
# primary side on the writer alone (async_topology), so a change in the
# file needs nothing on a running server.
BOOT_ONLY = frozenset({"read_only", "rpl_semi_sync_master_enabled"})


def _no_writer(set_name: str) -> dict:
    return {"what": "set", "name": set_name, "message": (
        f"The set `{set_name}` has no writer: its primary does not answer. Deploy points no member at a new "
        "one; promote a replica with the failover action, or bring the primary back and deploy again.")}


def _to_rebuild(set_name: str, node: str, detail) -> dict:
    return {"what": "member", "name": f"{node}/{cat.MARIADB}", "set": set_name, "message": (
        f"`{node}` cannot replicate from the primary ({detail or 'its replication failed'}): rebuild it with the "
        "rebuild action.")}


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
    # every member's binary log holds the set's history (async_topology)
    replication += "log_slave_updates=ON\n"
    return server.config_file(bind_address=bind_address, member_config=replication,
                              options=as_dict(spec.get("options")), tls_lines=tls_lib.server_lines(tls_lib.mode(spec)))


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
    differs from what the file asks for or its server does not run, ``join``
    for a new member."""
    members = nodes.members(set_name)
    names = {n["name"] for n in members}
    created = [n for n in new if n["name"] not in names]
    count = len(members) + len(created)
    changes = []
    for n in new:
        changes.append(engine_lib.change("install", f"{n['name']}/{cat.MARIADB}", set_name,
                                         "A new member: deploy sets up its server."))
        if count > 1:
            changes.append(engine_lib.change("join", f"{n['name']}/{cat.MARIADB}", set_name,
                                             "It replicates from the writer, seeded from a member where the "
                                             "writer's binary logs do not reach back to an empty server.",
                                             what="member"))
    replaced = {n["name"] for n in new}
    kept = [n for n in members if n["name"] not in replaced]
    if not kept:
        return changes, []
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
        elif current != (wanted := member_config(spec, access.listen_address(), ids[node["name"]], count)):
            changes.append(engine_lib.change("configure", name, set_name, _differs(state, current, wanted)))
        elif state != "running":
            changes.append(engine_lib.change("configure", name, set_name, f"Its server is {state}: deploy starts it."))
        elif server.restart_pending(access):
            changes.append(engine_lib.change("configure", name, set_name,
                                             "Its server runs an older configuration or service, which an earlier "
                                             "deploy wrote: deploy restarts it."))
        elif not access.starts_at_boot(cat.MARIADB):
            changes.append(engine_lib.change("configure", name, set_name, engine_lib.NOT_AT_BOOT))
    return changes, []


def _differs(state: str, current: Optional[str], wanted: str) -> str:
    """The plan's reason for a member whose option file differs."""
    online = server.online_options(current, wanted, BOOT_ONLY) if state == "running" else None
    if online:
        return ("Its configuration differs from what the file asks for in settings the server takes at run time: "
                "deploy sets them on the running server and writes the file, without a restart.")
    if online is not None:
        return ("Its configuration differs from what the file asks for in start values the engine keeps at run "
                "time itself: deploy writes the file, without a restart.")
    return "Its configuration differs from what the file asks for: deploy writes it and restarts the server."


def _online_options(access, content: str) -> Optional[dict]:
    """What a member's running server is given at run time for ``content``
    (:func:`.server.online_options`): empty where its file is as it is;
    None where only a restart gets it there."""
    current = server.read_config(access)
    return {} if current == content else server.online_options(current, content, BOOT_ONLY)


def _set_up(stages, access, content: str) -> None:
    """Sets up one member's server, stage by stage. A server that runs an
    older service is restarted, and one that runs an older option file
    too, unless every option that differs is one it takes at run time
    (:func:`.server.online_options`): those are set before the file is
    written, so a deploy failing in between finds the file still differing
    and sets them again. The restart is marked
    (:data:`.server.RESTART_PENDING`) before the define or the write that
    calls for it, so that a deploy failing in between still restarts it."""
    node = access.node["name"]
    running = access.service(cat.MARIADB, "status") == "running"
    stages.run(f"Define the server of {node}", lambda: server.define(access, running=running))
    online = _online_options(access, content) if running else None
    if online:
        stages.run(f"Set the changed options on the running server of {node}",
                   lambda: server.set_online(access, online))
    elif running and online is None:
        server.mark_restart(access, True)   # before the write: a deploy failing after it still restarts
    stages.run(f"Write the configuration of {node}", lambda: server.configure(access, content))
    stages.run(f"Initialize the data directory of {node}", lambda: server.initialize(access))
    started = stages.run(f"Start the server of {node}", lambda: server.start(access))
    # a running server goes on with an older option file, or service, until it restarts
    if not started and server.restart_pending(access):   # a start or restart takes the mark off
        stages.run(f"Restart the server of {node} with its new configuration", lambda: server.restart(access))
    if not started:   # set up before servers started at boot
        stages.run(f"Have the server of {node} start with its node", lambda: access.start_at_boot(cat.MARIADB))
    stages.run(f"Wait until the server of {node} answers", lambda: server.wait_ready(access, stages.task))


def _read(nodes, names: list) -> dict:
    """Each member's :class:`node_sql.MemberReading`, by node name."""
    return dict(zip(names, vendor_lib.parallel(
        *[lambda name=name: node_sql.read_member(nodes.access(name), cat.KIND_ASYNC) for name in names])))


def _answered(reading) -> bool:
    return reading.error is None and reading.read_only is not None


def _host(nodes, name: str) -> str:
    """A member's private address, where the other members reach it."""
    return nodes.node(name)["private_address"]


def _writers(set_name: str, names: list, readings: dict, settle: str) -> Optional[str]:
    """The one answering member with ``read_only`` off; None where none is.

    Raises:
        DbaError: Several are; ``settle`` says what to do.
    """
    found = [n for n in names if _answered(readings[n]) and readings[n].read_only is False]
    if len(found) > 1:
        raise DbaError(f"{' and '.join(f'`{n}`' for n in found)} of `{set_name}` all take writes. {settle}")
    return found[0] if found else None


def writer_of(set_name: str, nodes, names: list, readings: dict) -> Optional[str]:
    """The member that is, or is to be, the writer, read from the members.

    * The member with ``read_only`` off.
    * Else, where none is: the member the others replicate from, once it
      answers - a primary that restarted read-only.
    * Else, where no member replicates at all - a new set - the one member
      holding transactions, or the first.
    * None where the members replicate from one that does not answer: the
      primary is gone, and only a failover names a new one.

    Raises:
        DbaError: Several members take writes, or several hold
            transactions in a set where none replicates.
    """
    writer = _writers(set_name, names, readings, cat.SETTLE_SEVERAL_WRITERS)
    if writer is not None:
        return writer
    answered = [n for n in names if _answered(readings[n])]
    sources = {readings[n].replica.master_host for n in answered if readings[n].replica is not None}
    free = [n for n in answered if readings[n].replica is None]
    if sources:
        found = [n for n in free if _host(nodes, n) in sources]
        return found[0] if len(found) == 1 and len(sources) == 1 else None
    holding = [n for n in free if (readings[n].gtid or {}).get("binlog_pos")]
    if len(holding) > 1:
        raise DbaError(f"{' and '.join(f'`{n}`' for n in holding)} of `{set_name}` all hold transactions and none "
                       "replicates: the engine cannot tell which is the primary. Make one replicate from the other, "
                       "or rebuild all but one, then deploy again.")
    if holding:
        return holding[0]
    return free[0] if free and len(answered) == len(names) else None


def _password(nodes, names: list, writer: Optional[str]) -> tuple:
    """The replication account's password the members keep, and whether it
    is new: one the writer's account has, else a new one."""
    def kept(name):
        try:
            return async_topology.read_secret(nodes.access(name))
        except DbaError:
            return None

    found = {p for p in vendor_lib.parallel(*[lambda name=name: kept(name) for name in names]) if p}
    for password in sorted(found):
        if writer is None or node_sql.account_has_password(nodes.access(writer), async_topology.REPLICATION_USER,
                                                            async_topology.REPLICATION_HOST, password):
            return password, False
    return secrets.token_urlsafe(24), True


def _keep_secret(nodes, names: list, password: str) -> bool:
    changed = False
    for name in names:
        try:
            changed |= async_topology.keep_secret(nodes.access(name), password)
        except NodeUnreachable:
            continue
    return changed


def _join(stages, set_name: str, nodes, name: str, reading, writer: str, repl, renewed: bool,
          complete) -> Optional[dict]:
    """Points one member at the writer, as far as it needs: answers its
    ``not_applied`` entry where it needs a rebuild."""
    access, host = nodes.access(name), _host(nodes, writer)
    problem = async_topology.replica_problem(reading.replica, host, repl)
    if renewed and problem in (None, "stopped"):
        problem = "login"  # it would log in with the password it has
    step = f"Point {name} at {writer}"
    if problem is None:
        stages.run(step, lambda: False)
    elif problem == "stopped":
        stages.run(f"Start the replication of {name}", lambda: node_sql.start_replica(access) or True)
    elif problem in ("elsewhere", "login"):
        stages.run(step, lambda: async_topology.configure_replica(access, host, repl))
    elif problem == "broken":
        return _to_rebuild(set_name, name, reading.member.get("detail"))
    elif (reading.gtid or {}).get("binlog_pos") or (reading.gtid or {}).get("slave_pos"):
        # it holds transactions: a former primary, or a member reset by hand
        stages.run(step, lambda: async_topology.configure_replica(access, host, repl))
    elif complete():
        stages.run(step, lambda: async_topology.configure_replica(access, host, repl, reset_gtid_slave_pos=True))
    else:
        position = async_provision.seed(stages, nodes.access(writer), access, tls=repl.ssl is not None)
        stages.run(step, lambda: async_topology.configure_replica(
            access, host, repl, gtid_slave_pos=position or None, reset_gtid_slave_pos=not position))
    return None


def _failures(set_name: str, failed: dict, writer: Optional[str] = None) -> DbaError:
    return DbaError(" ".join(f"`{name}` of `{set_name}`: {e}" for name, e in failed.items())
                    + (f" The writer of `{set_name}` is {writer}." if writer else "")
                    + " Deploy again once it is fixed, or rebuild the member with the rebuild action.")


def deploy(stages, set_name: str, spec: dict, nodes, remembered: dict, keep) -> list:
    """Sets up the set's members and keeps its replication; answers its
    ``not_applied`` entries.

    A member that fails does not stop the others: the writer is armed again
    with the members that work, and the deploy then fails naming the
    member, which the next deploy completes.

    Args:
        stages (Stages): Where the stages run.
        set_name (str): The set.
        spec (dict): The set, as the design has it.
        nodes (Nodes): The deployment's nodes.
        remembered (dict): The server ids given before, by node.
        keep: Called with the server ids once they are given.

    Raises:
        DbaError: A member could not be set up, or the set has no writer it
            can tell.
    """
    members = nodes.members(set_name)
    if not members:
        return []
    names = [n["name"] for n in members]
    ids = server_ids(names, nodes, remembered)
    keep(ids)
    not_applied = []
    tls = tls_lib.enabled(spec)
    if tls:
        tls_lib.ensure(stages, nodes, members, tls_lib.reload_server)
    if len(members) == 1:
        access = nodes.access(names[0])
        _set_up(stages, access, member_config(spec, access.listen_address(), ids[names[0]], 1))
        # a member left alone by a scale down may still replicate from a removed one
        # and semi-sync's primary side goes off with no one to acknowledge (BOOT_ONLY)
        stages.run(f"Make {names[0]} the writer of `{set_name}`", lambda: async_topology.stop_replicating(access)
                   | async_topology.arm_semi_sync(access, False) | async_topology.ensure_read_only(access, False))
        return not_applied
    failed = {}   # the members that failed, with what failed
    for node in members:
        access = nodes.access(node)
        try:
            _set_up(stages, access, member_config(spec, access.listen_address(), ids[node["name"]], len(members)))
        except DbaError as e:
            failed[node["name"]] = e
    readings = _read(nodes, names)
    writer = writer_of(set_name, nodes, names, readings)
    if writer is None:
        if failed:
            raise _failures(set_name, failed)
        return not_applied + [_no_writer(set_name)]
    password, renewed = _password(nodes, names, writer)
    repl = async_topology.account(password, tls_lib.mode(spec))
    primary = nodes.access(writer)
    stages.run(f"Configure {writer} as the primary of `{set_name}`",
               lambda: async_topology.configure_primary(primary, repl))

    @functools.cache
    def reaches_back() -> bool:
        return node_sql.binary_logs_complete(primary)

    for name in async_topology.configuration_order(names, writer)[1:]:
        if name in failed:
            continue
        try:
            entry = _join(stages, set_name, nodes, name, readings[name], writer, repl, renewed, reaches_back)
        except DbaError as e:
            failed[name] = e
            continue
        if entry:
            not_applied.append(entry)
    stages.run(f"Keep the replication account on the members of `{set_name}`",
               lambda: _keep_secret(nodes, names, password))
    _arm_writer(stages, set_name, nodes, names, readings, writer)
    if failed:
        raise _failures(set_name, failed, writer)
    return not_applied


def _arm_writer(stages, set_name: str, nodes, names: list, readings: dict, writer: str) -> None:
    """Gives the writer semi-sync's primary side - the other members that
    answer, none - and then the writes."""
    stages.run(f"Arm semi-sync on {writer}", lambda: async_topology.reconcile_semi_sync(
        {n: nodes.access(n) for n in names if _answered(readings[n])}, writer))
    stages.run(f"Make {writer} the writer of `{set_name}`",
               lambda: async_topology.ensure_read_only(nodes.access(writer), False))


def _replica_facts(reading) -> Optional[dict]:
    """What the failover check reads of a replica (:mod:`.async_failover`)."""
    if reading.read_only is not True or reading.replica is None:
        return None
    gtid = reading.gtid or {}
    return {"node": reading.member["node"], "ready": True, "io_running": reading.replica.io_running,
            "sql_running": reading.replica.sql_running, "gtid_domain_id": gtid.get("domain_id"),
            "gtid_io_pos": reading.replica.gtid_io_pos, "gtid_current_pos": gtid.get("current_pos")}


def read_members(set_name: str, nodes, components: dict, kind: str = cat.KIND_ASYNC) -> list:
    """Each member's :class:`node_sql.MemberReading`, in member order; a
    member whose server does not run is read without asking it."""
    def one(node):
        state = components.get(f"{node['name']}/{cat.MARIADB}")
        if state == "running":
            return node_sql.read_member(nodes.access(node), kind)
        if state is None:
            try:
                state = nodes.access(node).service(cat.MARIADB, "status")
            except DbaError as e:
                return node_sql.MemberReading(node_sql.failed_member(node["name"], e), error=e)
            if state == "running":
                return node_sql.read_member(nodes.access(node), kind)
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


# --- Actions ---------------------------------------------------------------------------


def _members_read(set_name: str, nodes) -> tuple:
    names = [n["name"] for n in nodes.members(set_name)]
    if len(names) < 2:
        raise DbaError(f"The set `{set_name}` has {len(names)} member{'s' if len(names) != 1 else ''}: there is no "
                       "replica to move the writer to.")
    return names, _read(nodes, names)


def _writer_answering(set_name: str, names: list, readings: dict) -> Optional[str]:
    return _writers(set_name, names, readings, "Deploy says how to settle it.")


def _repl_account(nodes, names: list, writer: Optional[str], spec: dict):
    password, _ = _password(nodes, names, writer)
    return async_topology.account(password, tls_lib.mode(spec))


def _promoting_facts(reading) -> Optional[dict]:
    """A member a failover or switchover left half done - read-only, holding
    transactions, replicating from no one - as a failover candidate at its
    own position, so that a failover run again can finish with it where it
    is the furthest ahead."""
    gtid = reading.gtid or {}
    if not _answered(reading) or reading.read_only is not True or reading.replica is not None \
            or not gtid.get("binlog_pos"):
        return None
    return {"node": reading.member["node"], "ready": True, "io_running": True, "sql_running": True,
            "gtid_domain_id": gtid.get("domain_id"), "gtid_io_pos": gtid.get("current_pos"),
            "gtid_current_pos": gtid.get("current_pos")}


# The actions take what engine.act passes every one of them, used or not:
# (stages, set_name, spec, nodes, *, node, options, confirm).


def _not_replicating(nodes, names: list, readings: dict, writer: str, spec: dict, tolerated=(None,)) -> list:
    """The answering members that do not replicate from the writer, beyond
    the replication problems ``tolerated`` (:func:`.async_topology.replica_problem`;
    the account's password plays no part in it)."""
    repl, host = async_topology.account("", tls_lib.mode(spec)), _host(nodes, writer)
    return [n for n in names if n != writer and _answered(readings[n])
            and async_topology.replica_problem(readings[n].replica, host, repl) not in tolerated]


def _switch(stages, set_name: str, spec: dict, nodes, to: Optional[str] = None) -> tuple:
    """Moves the writer to ``to``, or to the furthest advanced failover
    candidate, while every member is up; answers the old and the new writer."""
    names, readings = _members_read(set_name, nodes)
    down = [n for n in names if not _answered(readings[n])]
    if down:
        raise DbaError(f"A switchover moves the writer with every member up, and {', '.join(f'`{n}`' for n in down)} "
                       "does not answer. Bring it back, or use failover where the primary is gone.")
    writer = _writer_answering(set_name, names, readings)
    if writer is None:
        raise DbaError(f"The set `{set_name}` has no writer to move: deploy makes the primary the writer again, or "
                       "promote a replica with the failover action where it is gone.")
    lagging = _not_replicating(nodes, names, readings, writer, spec)
    if lagging:
        raise DbaError(f"{', '.join(f'`{n}`' for n in lagging)} does not replicate from `{writer}`; deploy or rebuild "
                       "it before a switchover.")
    password, _ = _password(nodes, names, writer)
    repl = async_topology.account(password, tls_lib.mode(spec))
    replicas = [n for n in names if n != writer]
    to = engine_lib.member(set_name, names, to, "to")
    if to == writer:
        raise DbaError(f"`{to}` is the writer of `{set_name}` already.")
    if to is None:
        to = async_failover.promotion_candidate([f for f in map(_replica_facts, readings.values()) if f])
    accesses = {n: nodes.access(n) for n in names}
    async_switchover.switchover(stages, writer, to, accesses, [n for n in replicas if n != to], repl)
    stages.run(f"Keep the replication account on the members of `{set_name}`",
               lambda: _keep_secret(nodes, names, password))
    return writer, to


def switchover(stages, set_name: str, spec: dict, nodes, *, options=None, confirm=None) -> str:
    """Moves the writer to a replica while every member is up: ``to``, or
    the furthest advanced failover candidate."""
    writer, to = _switch(stages, set_name, spec, nodes, as_dict(options).get("to"))
    return f"The writer of `{set_name}` moved from {writer} to {to}."


def failover(stages, set_name: str, spec: dict, nodes, *, options=None, confirm=None) -> str:
    """Promotes a replica once the primary is gone: ``to`` where it passes
    the failover check (or is confirmed), else the furthest advanced
    candidate - after every replica applied what it received. Refused while
    a writer answers, and while the primary the replicas replicate from
    answers again read-only (deploy makes it the writer), unless confirmed.
    Run again, it finishes a failover or switchover left half done."""
    options = as_dict(options)
    names, readings = _members_read(set_name, nodes)
    writer = _writer_answering(set_name, names, readings)
    if writer is not None:
        raise DbaError(f"`{writer}` is the writer of `{set_name}` and answers: move the writer with the switchover "
                       "action.")
    to = engine_lib.member(set_name, names, options.get("to"), "to")
    answered = [n for n in names if _answered(readings[n])]
    sources = {readings[n].replica.master_host for n in answered if readings[n].replica is not None}
    back = [n for n in answered if readings[n].replica is None and _host(nodes, n) in sources]
    if back and (to is None or confirm != to):
        raise DbaError(f"`{back[0]}`, the primary the replicas replicate from, answers again: deploy makes it the "
                       "writer again, losing nothing. To promote another member anyway, name it in `to` and pass "
                       "it as `confirm`.")
    replicas = {n: nodes.access(n) for n in answered if readings[n].replica is not None}
    if stages.run("Wait until the replicas applied what they received",
                  lambda: async_switchover.wait_for_relay_logs(replicas, stages.task)):
        readings = _read(nodes, names)
    facts = [f for f in map(_replica_facts, readings.values()) if f]
    facts += [f for f in map(_promoting_facts, readings.values()) if f and f["node"] not in sources]
    found, rejected = async_failover.candidates(facts)
    if to is None:
        to = async_failover.promotion_candidate(facts)
    elif to not in {c["node"] for c in found}:
        why = rejected.get(to) or "It does not answer, or it is not a replica."
        if confirm != to:
            raise DbaError(f"`{to}` is no failover candidate: {why} Promoting it may lose transactions; to do it "
                           f"anyway, pass `confirm`: \"{to}\".")
        if not _answered(readings[to]):
            raise DbaError(f"`{to}` does not answer; it cannot become the primary.")
    others = [n for n in names if n != to and _answered(readings[n])
              and (readings[n].replica is not None or n in back or _promoting_facts(readings[n]))]
    password, _ = _password(nodes, names, to)
    repl = async_topology.account(password, tls_lib.mode(spec))
    async_switchover.failover(stages, to, {n: nodes.access(n) for n in names}, others, repl)
    stages.run(f"Keep the replication account on the members of `{set_name}`",
               lambda: _keep_secret(nodes, [to, *others], password))
    left = [n for n in names if n != to and n not in others]
    return (f"{to} is the writer of `{set_name}`."
            + (f" {', '.join(left)} {'is' if len(left) == 1 else 'are'} left out: deploy points "
               f"{'it' if len(left) == 1 else 'them'} at {to} once back, or rebuild "
               f"{'it' if len(left) == 1 else 'them'}." if left else ""))


def _rebuild(stages, set_name: str, spec: dict, nodes, node: str, donor: Optional[str]) -> str:
    """Wipes a replica's data, seeds it from ``donor`` - an online replica,
    else the writer - and points it at the writer."""
    names = [n["name"] for n in nodes.members(set_name)]
    engine_lib.member(set_name, names, node, "node")
    readings = _read(nodes, names)
    writer = _writer_answering(set_name, names, readings)
    if writer is None:
        raise DbaError(f"The set `{set_name}` has no writer that answers; a rebuilt member would have none to "
                       "replicate from. Promote a replica with the failover action first.")
    if node == writer:
        raise DbaError(f"`{node}` is the writer of `{set_name}`; move the writer with the switchover action before "
                       "rebuilding it.")
    donor = engine_lib.member(set_name, names, donor, "donor")
    if donor == node:
        raise DbaError(f"`{node}` cannot be seeded from itself.")
    if donor is None:
        online = [n for n in names if n not in (node, writer) and readings[n].member.get("state") == "online"]
        donor = online[0] if online else writer
    elif not _answered(readings[donor]):
        raise DbaError(f"The donor `{donor}` does not answer.")
    repl = _repl_account(nodes, names, writer, spec)
    access = nodes.access(node)
    position = async_provision.seed(stages, nodes.access(donor), access, tls=repl.ssl is not None)
    stages.run(f"Keep the replication account on {node}", lambda: async_topology.keep_secret(access, repl.password))
    stages.run(f"Point {node} at {writer}", lambda: async_topology.configure_replica(
        access, _host(nodes, writer), repl, gtid_slave_pos=position or None, reset_gtid_slave_pos=not position))
    stages.run(f"Wait until {node} replicates", lambda: async_provision.wait_recovered(access, stages.task))
    return f"{node} was seeded from {donor} and replicates from {writer}."


#: The run_action actions on a set of this kind, each
#: ``f(stages, set_name, spec, nodes, *, options, confirm) -> summary``.
ACTIONS = {"switchover": switchover, "failover": failover}


# --- Hooks of the node commands and of removing nodes ------------------------------------


def remove_member(stages, set_name: str, spec: dict, node: dict, nodes) -> None:
    """A member leaving its set before its node is deleted: a replica stops
    replicating and forgets its primary. (Removing the writer is refused
    before: switch over first.) A member that does not answer has nothing
    to stop."""
    access = nodes.access(node)

    def leave():
        try:
            return async_topology.stop_replicating(access)
        except (NodeUnreachable, node_sql.SqlError):
            return False

    stages.run(f"Make {node['name']} leave `{set_name}`", leave)


def rebuild_member(stages, set_name: str, spec: dict, node: dict, nodes, donor: Optional[str]) -> None:
    """Wipes a replica's data and seeds it again from ``donor`` (an online
    replica, else the writer, without it)."""
    _rebuild(stages, set_name, spec, nodes, node["name"], donor)


# --- Hooks of a set's start and restart (commands.run_sets) -------------------------------


def _wait_replicating(stages, nodes, name: str, writer: str) -> None:
    """Waits until a member that (re)started replicates from the writer. One
    that came up before its primary retries its connection only after
    ``MASTER_CONNECT_RETRY`` (60 seconds): its replication is started again
    at once."""
    access = nodes.access(name)

    def wait():
        status = node_sql.replica_status(access)
        if status is not None and status.io_state != "Yes" and not status.last_sql_errno:
            node_sql.stop_replica(access)
            node_sql.start_replica(access)
        return async_provision.wait_recovered(access, stages.task, after="its start")

    stages.run(f"Wait until {name} replicates from {writer}", wait)


def _restart(stages, nodes, name: str, writer: Optional[str] = None) -> None:
    """Restarts a member's server and waits until it answers - and, given
    the ``writer``, until it replicates from it."""
    access = nodes.access(name)
    stages.run(f"Restart mariadb on {name}", lambda: server.restart(access))
    stages.run(f"Wait until the server of {name} answers", lambda: server.wait_ready(access, stages.task))
    if writer is not None:
        _wait_replicating(stages, nodes, name, writer)


def _after_start(stages, set_name: str, nodes, names: list, started: set, strict: bool = True) -> tuple:
    """What a set of several members needs once some of its servers
    (``started``) started: a started writer - every member boots read-only
    - takes the writes again, and the replicas of a started writer, or the
    started replicas, replicate from it again at once. Answers the writer
    (None where the primary is gone: failover) and the replicas among
    those that replicate from no one, which deploy points at it. Without
    ``strict``, a writer that cannot be told (several take writes, or hold
    transactions while none replicates) is left to deploy, which refuses
    it naming the fix: answers None.
    """
    readings = _read(nodes, names)
    try:
        writer = writer_of(set_name, nodes, names, readings)
    except DbaError:
        if strict:
            raise
        return None, []
    if writer is None:
        return None, []
    if writer in started:
        _arm_writer(stages, set_name, nodes, names, readings, writer)
    replicas = [n for n in names if n != writer and (writer in started or n in started)]
    idle = [n for n in replicas if readings[n].replica is None]
    for name in replicas:
        if name not in idle and _answered(readings[name]):
            _wait_replicating(stages, nodes, name, writer)
    return writer, idle


def node_started(stages, set_name: str, spec: dict, node: dict, nodes) -> None:
    """A member a node command started (``commands.run``): the primary -
    the one the others replicate from - booted read-only, so it takes the
    writes again, and its replicas replicate again at once rather than
    after their ``MASTER_CONNECT_RETRY``; a replica waits until it
    replicates. Nothing in a set of one, where the primary is gone
    (failover), or where the writer cannot be told (deploy names the fix):
    the server runs."""
    names = [n["name"] for n in nodes.members(set_name)]
    if len(names) > 1:
        _after_start(stages, set_name, nodes, names, {node["name"]}, strict=False)


def check_set_command(action: str, set_name: str, spec: dict, nodes) -> Optional[str]:
    """The refusal of a set's command (``commands.check_sets``): a rolling
    ``restart`` of a set with several members moves the writer by a
    switchover, so its writer must answer and every member that answers
    replicate from it. A member that does not answer is started by it. The
    upgrade action is checked as the rolling restart it is."""
    names = [n["name"] for n in nodes.members(set_name)]
    if action != "restart" or len(names) < 2:
        return None
    readings = _read(nodes, names)
    try:
        writer = _writer_answering(set_name, names, readings)
    except DbaError as e:
        return str(e)
    if writer is None:
        return (f"`{set_name}` has no writer that answers, and its rolling restart moves the writer by a switchover: "
                "deploy makes the primary the writer again, or promote a replica with the failover action first.")
    # a stopped replica's restart starts its replication
    lagging = _not_replicating(nodes, names, readings, writer, spec, tolerated=(None, "stopped"))
    if lagging:
        return (f"{', '.join(f'`{n}`' for n in lagging)} does not replicate from `{writer}`: deploy or rebuild it "
                f"before a rolling restart of `{set_name}`.")
    return None


def start_set(stages, set_name: str, spec: dict, nodes) -> Optional[str]:
    """Starts a set's servers, then gives the writes back to its primary:
    every member of a set with several boots read-only, and the primary is
    the one the others replicate from (:func:`writer_of`).

    Raises:
        DbaError: A server did not answer, or the set has no writer it can
            tell - its primary is gone: failover.
    """
    members = nodes.members(set_name)
    names = [n["name"] for n in members]
    for name in names:
        access = nodes.access(name)
        stages.run(f"Start mariadb on {name}", lambda: server.start(access) or access.start_at_boot(cat.MARIADB))
    for name in names:
        access = nodes.access(name)
        stages.run(f"Wait until the server of {name} answers", lambda: server.wait_ready(access, stages.task))
    if len(names) < 2:
        return None
    writer, idle = _after_start(stages, set_name, nodes, names, set(names))
    if writer is None:
        raise DbaError(_no_writer(set_name)["message"])
    if idle:
        return f"{', '.join(f'`{n}`' for n in idle)} replicates from no one: deploy points it at {writer}."
    return None


def restart_set(stages, set_name: str, spec: dict, nodes, step=None, pending=None) -> Optional[str]:
    """Restarts a set's servers one at a time: the replicas, then a
    switchover to the best of them, then the old writer, which replicates
    from the new one. A set of one member restarts it. Answers where the
    writer went.

    Runs once :func:`check_set_command` allowed it (``commands.check_sets``).

    Args:
        step: ``step(name, writer)`` in place of a member's restart - the
            upgrade's, which ends with the member answering and replicating
            from ``writer`` where there is one.
        pending: ``pending(name)``: whether a member is to be taken; every
            member without it. The writer stays where it is once it is not.

    Raises:
        DbaError: A member did not come back; run again, it restarts every
            member again (or those still pending).
    """
    step = step or (lambda name, writer: _restart(stages, nodes, name, writer))
    pending = pending or (lambda name: True)
    names = [n["name"] for n in nodes.members(set_name)]
    if len(names) < 2:
        for name in names:
            if pending(name):
                step(name, None)
        return None
    writer = _writer_answering(set_name, names, _read(nodes, names))
    for name in names:
        if name != writer and pending(name):
            step(name, writer)
    if not pending(writer):
        return None
    _, new = _switch(stages, set_name, spec, nodes)
    step(writer, new)
    return f"The writer of `{set_name}` moved from {writer} to {new}."


def _start(stages, nodes, name: str, writer: Optional[str] = None) -> None:
    """Starts a member's server and waits until it answers - and, given
    the ``writer``, until it replicates from it."""
    access = nodes.access(name)
    stages.run(f"Start mariadb on {name}", lambda: server.start(access))
    stages.run(f"Wait until the server of {name} answers", lambda: server.wait_ready(access, stages.task))
    if writer is not None:
        _wait_replicating(stages, nodes, name, writer)


def upgrade_set(stages, set_name: str, spec: dict, nodes, upgrade) -> Optional[str]:
    """Takes a set's members to a new release (:class:`.upgrade.Upgrade`)
    as its rolling restart takes them (:func:`restart_set`), a member that
    runs the release already passed over, so a run that failed halfway is
    completed. A set of one member is stopped while it changes. Answers
    where the writer went."""
    return restart_set(stages, set_name, spec, nodes, pending=upgrade.pending,
                       step=lambda name, writer: upgrade.member(stages, nodes.access(name),
                                                                lambda: _start(stages, nodes, name, writer)))


def client_targets(set_name: str, spec: dict, nodes) -> tuple:
    """The writer a client apart from the servers writes to - the answering
    member with ``read_only`` off - and the members that serve reads: the
    writer and every replica that replicates from it (one that does not
    would never get what the client writes, nor be in step for a dump).

    Raises:
        DbaError: No member, or several, take writes.
    """
    names = [n["name"] for n in nodes.members(set_name)]
    readings = _read(nodes, names)
    writer = _writers(set_name, names, readings, cat.SETTLE_SEVERAL_WRITERS)
    if writer is None:
        raise DbaError(f"No member of `{set_name}` takes writes: start the set, or deploy, first.")
    stale = set(_not_replicating(nodes, names, readings, writer, spec))
    return writer, [n for n in names if _answered(readings[n]) and n not in stale]
