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
# The bootstrap and recovery follow mariadb-operator,
# pkg/controller/galera/recovery.go, controller.go, cmd/init/galera.go and
# pkg/agent/handler/galera/galera.go
# (https://github.com/mariadb-operator/mariadb-operator), at the commit named
# in operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT licence; see
# operator/LICENSE.

"""A Galera set on its nodes: what :mod:`.engine` runs for a set of the
kind ``galera`` (topology-manager-analysis.md, sections 3.1, 4.3, 6.5 and
14).

Every member gets the same configuration but its own addresses and
``server_id`` (:mod:`.galera_config`): the provider of the server package,
the members' private addresses as the cluster address, the ``mariabackup``
state transfer reading the donor as the server's own operating system user
over the Unix socket, and ``read_only`` on at boot, so that a restarted
member never takes writes by itself: the engine keeps one writer, the
member with ``read_only`` off (analysis 4.3).

``deploy`` compares what runs and completes it, each stage safe to repeat;
there is no monitor, so a person or an agent deploys again to repair:

* a member that does not run is started - one at a time, each waited for
  until it is synced - and joins by an incremental state transfer where its
  position allows (its position is recovered first after a crash, as the
  operator's init does), else by a full one;
* no member in a primary component, some running outside one: the quorum
  is re-formed on the most advanced of them (``pc.bootstrap``), unless a
  stopped member is further on, in which case the whole set is recovered;
* no member running: a set that never ran is bootstrapped from its first
  member; one that ran is recovered as the operator does
  (:mod:`.galera_recovery_state`): ``grastate.dat`` of every member, where
  that does not tell ``mariadbd --wsrep-recover``, and a bootstrap from the
  most advanced member, marked safe to bootstrap, with ``wsrep_new_cluster``
  in its option file only until it is synced.

Re-forming the quorum on survivors is safe only where no other member can
be running in a primary component of its own: it is done only when every
member was read - each either answers from outside a primary component or
its server is known not to run - and never past a stopped member with a
later position or another cluster state. Otherwise deploy stops and says
why; a person decides.
"""

# cSpell:ignore MariaDB mariadbd wsrep grastate seqno mariabackup gcache galera

import time
from dataclasses import dataclass
from typing import Callable, Optional

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.access.base import CONTAINER_BIND_ADDRESS, NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.cluster import async_set, engine as engine_lib, galera_arbiter, galera_config, galera_state
from dba_plugin.dba_core.lib.cluster import node_sql
from dba_plugin.dba_core.lib.cluster import server, tls as tls_lib
from dba_plugin.dba_core.lib.cluster.galera_recovery_state import RecoveryStatus, should_skip
from dba_plugin.dba_core.lib.general import DbaError, as_dict
from dba_plugin.dba_core.lib.provider import LABEL_DEPLOYMENT
from dba_plugin.dba_core.lib.topology import catalogue as cat

GRASTATE = f"{server.DATA_DIR}/{galera_state.GRASTATE_FILE}"
# What a Galera node that ran keeps in its data directory besides grastate.dat.
GALERA_CACHE = f"{server.DATA_DIR}/galera.cache"
# What a state transfer that broke off leaves behind (cmd/init/galera.go).
SST_LEFTOVERS = (f"{server.DATA_DIR}/wsrep_sst.pid", f"{server.DATA_DIR}/sst_in_progress")
# The account the mariabackup state transfer reads the donor with: the
# server's own operating system user, over the Unix socket, so no password
# is written anywhere.
SST_USER = server.SERVER_USER
# The format version of a state file the engine writes where there was none.
GRASTATE_VERSION = "2.1"
# How long a member may take to be synced after its start (a full state
# transfer included), and its position's recovery.
SYNC_SECONDS = 900
# The same for an arbitrator's vote; it needs no state transfer.
ARBITER_SECONDS = 60
# evs.inactive_timeout's default (PT15S) and a margin: how long a running member may still count a killed one
STALE_VIEW_SECONDS = 30
RECOVER_SECONDS = 600
# How long a new writer may take to apply what the old one committed; no member takes writes meanwhile.
APPLY_SECONDS = 30
_APPLY_POLL_SECONDS = 0.2
# The gcache of a member on a container: the containers share the user's machine.
CONTAINER_GCACHE = "32M"
# pc.bootstrap as the variable of the wsrep_provider plugin, and the error of
# a server without that plugin.
PC_BOOTSTRAP = "wsrep_provider_pc_bootstrap"
UNKNOWN_VARIABLE = 1193
# The options whose value in the option file matters at the start only, so
# that a change in them needs nothing on a running member: the members to
# join (a running member knows the set's view), the bootstrap flag, and
# read_only, which keep_writer sets at run time.
BOOT_ONLY = frozenset({"wsrep_cluster_address", "wsrep_new_cluster", "read_only"})


# Loads the membership table, where the status sees an arbitrator.
MEMBERSHIP_OPTION = "plugin_load_add=wsrep_info"


def _membership(arbiters: list, takes_part: bool, current: Optional[str]) -> bool:
    """Whether a member of a set with ``arbiters`` loads the membership
    table: a new one always, one with an option file (``current``) that lacks
    it only once an arbitrator takes part (:func:`.galera_arbiter.takes_part`).
    Adding the option restarts the member, which the vote of an arbitrator
    that is left out may be missing for."""
    return bool(arbiters) and (current is None or takes_part or MEMBERSHIP_OPTION in current.splitlines())


def cluster_name(set_name: str, node: dict) -> str:
    """``wsrep_cluster_name``: the set's name and its deployment's id, so
    that a member never joins another deployment's cluster."""
    deployment = (node.get("labels") or {}).get(LABEL_DEPLOYMENT)
    return f"{set_name}-{deployment}" if deployment else set_name


def _address(node: dict) -> str:
    address = node.get("private_address")
    if not address:
        raise DbaError(f"`{node['name']}` has no private address yet, which a Galera member needs.")
    return address


def member_config(set_name: str, spec: dict, node: dict, server_id: int, members: list, container: bool,
                  membership: bool = False) -> str:
    """The whole option file of one member.

    Args:
        set_name (str): The set.
        spec (dict): The set, as the design has it.
        node (dict): The member's node.
        server_id (int): Its ``server_id``.
        members (list): The set's member nodes, this one and the arbitrators
            included.
        membership (bool): Whether the member loads ``wsrep_info``, whose
            membership table is where the status sees an arbitrator
            (:func:`_membership`).
        container (bool): Whether the node is a container
            (:attr:`NodeAccess.is_container`): it listens where
            :meth:`NodeAccess.listen_address` says, with a small gcache.
    """
    tls = tls_lib.mode(spec)
    galera = galera_config.config_file(
        cluster_name=cluster_name(set_name, node), members=[_address(m) for m in members], node_name=node["name"],
        node_address=_address(node), provider=galera_config.provider_path(server.SERVER_HOME),
        sst_method=galera_config.SST_MARIABACKUP, bind_address=None,
        provider_options={"gcache.size": CONTAINER_GCACHE} if container else None,
        tls=tls, tls_files=tls_lib.FILES)
    member = (galera + f"\n[mariadb]\nserver_id={server_id}\nlog_basename={server.LOG_BASENAME}\nread_only=ON\n")
    if membership:
        member += f"{MEMBERSHIP_OPTION}\n"
    return server.config_file(bind_address=CONTAINER_BIND_ADDRESS if container else node.get("private_address"),
                              member_config=member, options=as_dict(spec.get("options")),
                              tls_lines=tls_lib.server_lines(tls))


def bootstrap_config(content: str) -> str:
    """A member's option file while it bootstraps the cluster."""
    return content + "\n" + galera_state.BOOTSTRAP_CONFIG + "\n"


def _own_config(access) -> Optional[str]:
    """A member's own option file, also where a bootstrap that was cut off
    left :func:`bootstrap_config` on the node: it must neither be put back
    nor be read by a boot."""
    content = server.read_config(access)
    return content and content.removesuffix(bootstrap_config(""))


def _reload(access) -> None:
    """A running member takes its new TLS files; where its provider cannot
    reload them, it is marked for the rolling restart."""
    if not tls_lib.reload_galera(access):
        server.mark_restart(access, True)


# --- What the members say -----------------------------------------------------------------


@dataclass
class Member:
    """A member as deploy found it: its service's state and, where its
    server answered, its Galera state."""

    node: dict
    access: object
    state: str
    wsrep: Optional[node_sql.WsrepStatus] = None
    started: bool = False   # started or restarted by this deploy: it read its new configuration

    def refresh(self) -> None:
        """Reads its Galera state again, after the deploy started it."""
        self.state, self.started = "running", True
        self.wsrep = _wsrep(self.access)

    @property
    def name(self) -> str:
        return self.node["name"]

    @property
    def running(self) -> bool:
        return self.state == "running"

    @property
    def silent(self) -> bool:
        """Its server runs, but does not answer."""
        return self.running and self.wsrep is None

    @property
    def primary(self) -> bool:
        return self.wsrep is not None and self.wsrep.view == "primary"

    @property
    def synced(self) -> bool:
        return self.wsrep is not None and self.wsrep.synced


UNREACHABLE = "unreachable"


def _survey(nodes, members: list, *, unreachable: bool = False) -> list:
    """Each member's :class:`Member`, side by side; with ``unreachable``,
    one whose node does not answer is in the state :data:`UNREACHABLE`, and
    one whose server hangs is :attr:`Member.silent`.

    Raises:
        NodeUnreachable: A node does not answer, without ``unreachable``.
        NodeTimeout: A node or server does not answer in time, without it.
    """
    def one(node):
        access = nodes.access(node)
        try:
            state = access.service(cat.MARIADB, "status")
        except (NodeUnreachable, NodeTimeout):
            if not unreachable:
                raise
            return Member(node, access, UNREACHABLE)
        wsrep = None
        if state == "running":
            try:
                wsrep = _wsrep_if_up(access)
            except NodeTimeout:
                if not unreachable:
                    raise
        return Member(node, access, state, wsrep)

    return vendor_lib.parallel(*[lambda node=node: one(node) for node in members])


def _check_left_out(set_name: str, nodes, members: list, survey: list, gone: list) -> None:
    """Whether a repair may go on without the members ``gone`` (user
    decision 2026-12-26): where a member that answers is in a primary
    component, which is the set's history; or where those that answer hold
    a majority of the set's votes and none of them left the primary
    component cleanly, so no member left out formed or kept a primary
    component of its own after them.

    Raises:
        DbaError: Neither holds.
    """
    if not gone or any(m.primary for m in survey):
        return
    # a running arbitrator is no vote for those that answer: it may be in a primary component with one left out
    total = len(members) + len(nodes.members(set_name, cat.GARBD))
    if 2 * len(survey) <= total:
        raise DbaError(f"{_not_answering(gone)}, and no member of `{set_name}` that answers is in a primary "
                       f"component: the {len(survey)} that answer hold no majority of the set's {total} votes, so "
                       "one left out could be further on. Bring it back, or remove it from the set, and run again.")
    # a clean stop shrinks the primary component: those left - one alone, even - go on committing without it
    stopped = [m for m in survey if not m.running]
    states = vendor_lib.parallel(*[lambda m=m: _grastate(m.access) for m in stopped])
    clean = [m.name for m, state in zip(stopped, states)
             if state is not None and state.seqno >= 0 and not state.safe_to_bootstrap]
    if clean:
        raise DbaError(f"{_not_answering(gone)}, and {', '.join(f'`{n}`' for n in clean)} of `{set_name}` left the "
                       "primary component cleanly: the members that went on after it could be further on, one left "
                       "out too. Bring it back, or remove it from the set, and run again.")


def _answering(stages, set_name: str, nodes, members: list, among: Optional[list] = None) -> tuple:
    """The members that answer, surveyed (those of ``among``, else of
    ``members``) and their view settled (:func:`_await_view`), and the
    nodes of those that do not, where a repair may go on without them
    (:func:`_check_left_out`)."""
    found = _survey(nodes, members if among is None else among, unreachable=True)
    survey = [m for m in found if m.state != UNREACHABLE]
    answering = {m.name for m in survey}
    gone = [n for n in members if n["name"] not in answering]
    _check_left_out(set_name, nodes, members, survey, gone)
    _await_view(stages, set_name, nodes, survey)
    return survey, gone


def _not_answering(gone: list) -> str:
    """``gone`` named, and that they do not answer."""
    names = ", ".join(f"`{n['name']}`" for n in gone)
    return f"{names} {'does' if len(gone) == 1 else 'do'} not answer"


def _left_out(set_name: str, gone: list) -> list:
    """The ``not_applied`` entries of the members a repair went on without."""
    return [{"what": "component", "name": f"{n['name']}/{cat.MARIADB}", "message": (
        f"{_not_answering([n])}: `{set_name}` was set up without it. A later deploy brings it in once it "
        "answers.")} for n in gone]


def _wsrep(access) -> node_sql.WsrepStatus:
    return node_sql.wsrep_status(access, info=False, timeout=30)


def _wsrep_if_up(access) -> Optional[node_sql.WsrepStatus]:
    """A member's Galera state; None where its server is not there to answer."""
    try:
        return _wsrep(access)
    except node_sql.SqlError as e:
        if not e.server_down:
            raise
        return None


def _reread(members: list, read: Callable = _wsrep) -> None:
    """Reads the Galera state of running ``members`` again, side by side."""
    for member, wsrep in zip(members, vendor_lib.parallel(*[lambda m=m: read(m.access) for m in members])):
        member.wsrep = wsrep


# operator: pkg/controller/galera/recovery.go GaleraReconciler.ensurePodSynced
def wait_synced(access, task, seconds: float = SYNC_SECONDS) -> bool:
    """Waits until a member answers and is synced in the primary component,
    then gives its data directory the marker again where a full state
    transfer removed it (the joiner's SST script empties the directory but
    for its own files). True, for a stage.

    Raises:
        DbaError: Its server stopped, or it was not synced in time.
    """
    server.wait_ready(access, task, seconds, until=lambda a: _wsrep(a).synced, what="reach the synced state")
    if not server.initialized(access):
        server.mark_initialized(access)
    return True


def _grastate(access) -> Optional[galera_state.GaleraState]:
    """A member's ``grastate.dat``; None where it has none.

    Raises:
        NodeUnreachable: The node does not answer.
        DbaError: The file cannot be read as a Galera state.
    """
    result = access.run(["cat", GRASTATE], as_root=True)
    if not result.ok:
        if b"No such file" in result.stderr:
            return None
        raise DbaError(f"{GRASTATE} of `{access.node['name']}` cannot be read: {server.tail(result.stderr or result.stdout)}")
    if not result.stdout.strip():
        return None
    return galera_state.parse_grastate(result.stdout)


# operator: cmd/init/galera.go hasGaleraState
def _ran_galera(access, state: Optional[galera_state.GaleraState]) -> bool:
    """Whether a member's data directory has a Galera history: a state file
    (``state``) with a cluster in it, or the cache a running node keeps."""
    if state is not None and not should_skip(state):
        return True
    return access.run(["test", "-e", GALERA_CACHE], as_root=True).ok


def _recover_position(access) -> galera_state.Bootstrap:
    """The position ``mariadbd --wsrep-recover`` finds in a stopped
    member's data (the operator's recovery job).

    Raises:
        DbaError: It failed or reported no position.
    """
    result = access.run_offline(cat.MARIADB, [server.MARIADBD, f"--user={server.SERVER_USER}", "--wsrep-recover"],
                                as_root=True, timeout=RECOVER_SECONDS)
    text = (result.stdout + result.stderr).decode("utf-8", "replace")
    try:
        return galera_state.parse_recovered_position(text)
    except DbaError as e:
        tail = " / ".join(text.strip().splitlines()[-5:]) or "no output"
        raise DbaError(f"The position of `{access.node['name']}` could not be recovered: {e} It ends: {tail}") from e


def _write_grastate(access, state: galera_state.GaleraState) -> None:
    access.put_file(GRASTATE, state.to_file() + b"\n", mode=0o660,
                    owner=f"{server.SERVER_USER}:{server.SERVER_USER}")


# operator: cmd/init/galera.go cleanupPreviousSST
def _clean_up_sst(access) -> None:
    """Removes what a state transfer that broke off left behind."""
    access.run(["rm", "-f", *SST_LEFTOVERS], as_root=True)


def _last_position(access, state: Optional[galera_state.GaleraState]) -> Optional[galera_state.Bootstrap]:
    """A stopped member's last position: its state file's (``state``)
    where that has one, else what ``--wsrep-recover`` finds; None for a
    member without history."""
    if should_skip(state):
        return None
    if state is not None and state.seqno >= 0:
        return galera_state.Bootstrap(state.uuid, state.seqno)
    found = _recover_position(access)
    return None if should_skip(found) else found


def _position(member: Member) -> Optional[galera_state.Bootstrap]:
    """A member's last position: a running one's as its server tells (None
    where it does not), a stopped one's as :func:`_last_position` finds it
    - kept in its state file where it was recovered, so that its join does
    not recover it again; None for a member without history."""
    if member.running:
        position = member.wsrep is not None and member.wsrep.position
        return galera_state.Bootstrap(member.wsrep.cluster_state_uuid, member.wsrep.last_committed) if position else None
    state = _grastate(member.access)
    found = _last_position(member.access, state)
    if state is not None:
        _keep_position(member.access, state, found)
    return found


def _prepare_join(access) -> None:
    """What a stopped member needs before it joins: the leftovers of a
    broken state transfer gone and, after a crash (a state file with no
    position), its position recovered into the state file, so that it can
    join by an incremental transfer (what the service's start does with
    ``--wsrep-recover`` on a restart the engine does not make:
    :data:`.server.START_SCRIPT`)."""
    _clean_up_sst(access)
    state = _grastate(access)
    if state is None or should_skip(state) or state.seqno >= 0:
        return
    _keep_position(access, state, _last_position(access, state))


def _keep_position(access, state: galera_state.GaleraState, found: Optional[galera_state.Bootstrap]) -> None:
    """Writes the position ``--wsrep-recover`` found into a crashed member's
    state file (``state``, with none), so that it is not recovered again."""
    if state.seqno < 0 and found is not None and found.uuid == state.uuid and found.seqno >= 0:
        _write_grastate(access, galera_state.GaleraState(state.version, state.uuid, found.seqno,
                                                         state.safe_to_bootstrap))


# --- The steps ------------------------------------------------------------------------------


# operator: pkg/controller/galera/recovery.go GaleraReconciler.enableBootstrapWithSource
# operator: pkg/agent/handler/galera/galera.go GaleraHandler.EnableBootstrap
# operator: pkg/agent/handler/galera/galera.go GaleraHandler.setSafeToBootstrap
# operator: pkg/controller/galera/controller.go GaleraReconciler.disableBootstrap
def bootstrap(access, task, content: str, position: Optional[galera_state.Bootstrap] = None) -> bool:
    """Starts a new primary component on a stopped member: its state file
    marked safe to bootstrap (at ``position`` where the recovery found
    one), ``wsrep_new_cluster`` in its option file only until its server
    answers (the server reads it at its start), then its own option file
    again - also where the start failed, so that the service never
    bootstraps again by itself; a bootstrap whose option file cannot be put
    back fails.

    Args:
        access (NodeAccess): The member's node.
        task: The task, for waiting.
        content (str): The member's option file.
        position (Bootstrap): The position to start from; the state file's
            without one, and none for a set that never ran.
    """
    if position is not None:
        position.validate()
    state = _grastate(access)
    if state is None and position is not None:
        # a recovered position without a state file: written, so that the
        # cluster keeps its state and the others can join incrementally
        _write_grastate(access, galera_state.GaleraState(GRASTATE_VERSION, position.uuid, position.seqno, True))
    elif state is not None:
        uuid, seqno = (position.uuid, position.seqno) if position else (state.uuid, state.seqno)
        if not state.safe_to_bootstrap or (uuid, seqno) != (state.uuid, state.seqno):
            _write_grastate(access, galera_state.GaleraState(state.version, uuid, seqno, True))
    _clean_up_sst(access)
    return _start_once(access, task, bootstrap_config(content), content)


def _start_once(access, task, once: str, content: str) -> bool:
    """Starts a stopped member with the option file ``once``, puts its own
    (``content``) back as soon as its server answers - which has read
    ``once`` by then - and waits until it is synced. Puts it back also where
    the start failed; fails where it cannot be put back after a start, so
    that a deploy that says it succeeded never leaves ``once`` behind for
    the service's next start. The server starts with its node only from then
    on: a boot must never read ``once``, which may bootstrap."""
    access.stay_down_at_boot(cat.MARIADB)   # a server that ended by itself is still enabled
    server.configure(access, once)
    try:
        server.start(access, at_boot=False)
        server.wait_ready(access, task, SYNC_SECONDS)
    except BaseException:
        try:
            server.configure(access, content)
        except DbaError:
            pass  # the error that ended the start is the one to report; deploy writes it again
        raise
    server.configure(access, content)
    access.start_at_boot(cat.MARIADB)
    return wait_synced(access, task)


def join(access, task) -> bool:
    """Starts a stopped member, which joins the primary component, and
    waits until it is synced."""
    _prepare_join(access)
    server.start(access)
    return wait_synced(access, task)


def rejoin(access, task) -> bool:
    """Restarts a member that runs outside the primary component, so that
    it joins it again, and waits until it is synced."""
    server.restart(access)
    return wait_synced(access, task)


def reform_quorum(access, task) -> bool:
    """Makes the component a member runs in the primary one
    (``pc.bootstrap``) and waits until it is synced.

    A server that loads Galera as the ``wsrep_provider`` plugin (11.x)
    takes the option only as its own variable, and refuses a change of
    ``wsrep_provider_options``; an older one knows only the latter."""
    try:
        node_sql.set_global(access, PC_BOOTSTRAP, True)
    except node_sql.SqlError as e:
        if e.code != UNKNOWN_VARIABLE:
            raise
        node_sql.set_global(access, "wsrep_provider_options", "pc.bootstrap=YES")
    return wait_synced(access, task)


def ensure_sst_account(access) -> bool:
    """The account the state transfer reads a donor with; replicated to
    every member, so set up once on a member of the primary component."""
    if node_sql.user_exists(access, SST_USER, "localhost"):
        return False
    node_sql.ensure_sst_account(access, SST_USER, unix_socket=True)
    return True


def _read_only(members: list) -> list:
    return vendor_lib.parallel(*[lambda m=m: node_sql.read_only(m.access) for m in members])


def _taking_writes(survey: list) -> list:
    """The members whose server answers with ``read_only`` off, whether or
    not they are in the primary component."""
    answering = [m for m in survey if m.wsrep is not None]
    return [m for m, read_only in zip(answering, _read_only(answering)) if read_only is False]


def _one_writer(set_name: str, taking: list) -> Optional[Member]:
    """The writer: the one of the members ``taking`` writes
    (:func:`_taking_writes`) that is in the primary component; None where
    none is.

    Raises:
        DbaError: Several are.
    """
    writers = [m for m in taking if m.primary]
    if len(writers) > 1:
        raise DbaError(f"{' and '.join(f'`{w.name}`' for w in writers)} of `{set_name}` all take writes. "
                       f"{cat.SETTLE_SEVERAL_WRITERS}")
    return writers[0] if writers else None


def keep_writer(members: list, preferred: Optional[Member] = None) -> bool:
    """Keeps one writer: the member with ``read_only`` off; where none is,
    ``preferred`` (the writer before a rolling restart) or else the first
    member; ``read_only`` on for every other."""
    states = _read_only(members)
    writers = [m for m, ro in zip(members, states) if ro is False]
    writer = writers[0] if writers else preferred or members[0]
    changed = False
    for member, ro in zip(members, states):
        wanted = member is not writer
        if ro is not wanted:
            node_sql.set_read_only(member.access, wanted)
            changed = True
    return changed


def _applied(access, position: Optional[int], task) -> None:
    """Waits until a member is synced in the primary component and applied
    the write sets up to ``position``: one that left it since may be at that
    position too, but takes no writes.

    Raises:
        DbaError: It did not within :data:`APPLY_SECONDS`.
    """
    # not server.wait_ready: its polls are a second apart, and no member takes writes meanwhile
    deadline = time.monotonic() + APPLY_SECONDS
    while True:
        wsrep = _wsrep(access)
        behind = position is not None and (wsrep.last_committed or 0) < position
        if wsrep.synced and not behind:
            return
        if time.monotonic() >= deadline:
            if not behind:
                raise DbaError(f"`{access.node['name']}` is no longer synced in the primary component, and was not "
                               f"again within {APPLY_SECONDS} seconds.")
            raise DbaError(f"`{access.node['name']}` did not apply the old writer's last transaction ({position}) "
                           f"within {APPLY_SECONDS} seconds.")
        task.sleep(_APPLY_POLL_SECONDS)


def _move_writes(stages, set_name: str, old: Member, new: Member) -> None:
    """Moves the writes between two synced members, as one stage: the old
    writer read-only first, so that no two take writes, then the new one
    once it applied everything the old one committed. Where that fails, or
    is canceled, the old writer takes the writes back.

    Raises:
        DbaError: A step failed.
    """
    def move():
        undo = [(old, False)]
        try:
            _applied(new.access, node_sql.stop_writes(old.access).last_committed, stages.task)
            undo.insert(0, (new, True))   # from here on it may have the writes, whatever its answer
            node_sql.set_read_only(new.access, False)
        except BaseException:
            # best effort, each on its own: what failed first is the error to report
            for member, enabled in undo:
                try:
                    node_sql.set_read_only(member.access, enabled)
                except DbaError:
                    pass
            raise
        return True

    stages.run(f"Move the writes of `{set_name}` from {old.name} to {new.name}", move)


# --- Forming the primary component ------------------------------------------------------------


def _stop(stages, member: Member, why: str) -> None:
    def stop():
        member.access.service(cat.MARIADB, "stop")
        return True

    stages.run(f"Stop the server of {member.name}, {why}", stop)
    member.state, member.wsrep = "stopped", None


def _recheck(nodes, set_name: str, survey: list) -> None:
    """Reads every member again right before a bootstrap or ``pc.bootstrap``,
    which must not act on what changed since deploy looked: a member that
    started meanwhile (a restart policy, a person) or a primary component
    that formed again by itself.

    Raises:
        DbaError: Something changed; deploy again.
    """
    for before, now in zip(survey, _survey(nodes, [m.node for m in survey])):
        if now.primary or now.running != before.running:
            raise DbaError(f"{before.name} of `{set_name}` changed while deploy prepared to form its primary "
                           f"component (now {now.state}" + (", in a primary component" if now.primary else "")
                           + "): nothing was bootstrapped; deploy again to see the set as it is.")


# Appended where deploy, start and recover refuse to choose between members: how a person chooses.
CHOOSE_HINT = (" To bootstrap from a member you choose, run the `recover` action with its name in `from` and in "
               "`confirm`.")


def _most_advanced(set_name: str, survivors: list, stopped: list) -> Optional[Member]:
    """The survivor to re-form the quorum on: the most advanced one, where
    no stopped member is further on; None where one is, so that the set must
    be recovered as a whole.

    Raises:
        DbaError: Members disagree about the cluster's history: a person
            decides.
    """
    best = max(survivors, key=_seqno)
    uuid = best.wsrep.cluster_state_uuid
    for member in survivors:
        if member.wsrep.cluster_state_uuid != uuid:
            raise DbaError(f"The members of `{set_name}` outside a primary component are of different cluster states "
                           f"({best.name}: {uuid}, {member.name}: {member.wsrep.cluster_state_uuid}); deploy does not "
                           "choose between them." + CHOOSE_HINT)
    positions = dict(zip([m.name for m in stopped], vendor_lib.parallel(
        *[lambda m=m: _last_position(m.access, _grastate(m.access)) for m in stopped])))
    for name, position in positions.items():
        if position is None:
            continue
        if position.uuid != uuid:
            raise DbaError(f"{name} of `{set_name}` was stopped in another cluster state ({position.uuid}) than its "
                           f"running members ({uuid}); deploy does not choose between them." + CHOOSE_HINT)
        if position.seqno > _seqno(best):
            return None
    return best


def _seqno(member: Member) -> int:
    last = member.wsrep.last_committed
    return -1 if last is None else last


def _reform(stages, nodes, set_name: str, survivors: list, survey: list, best: Member) -> str:
    """Re-forms the quorum on ``best``, a survivor; answers how."""
    _recheck(nodes, set_name, survey)
    stages.run(f"Re-form the quorum of `{set_name}` on {best.name}", lambda: reform_quorum(best.access, stages.task))
    # those of its component are in the primary one now; restarting the others is left to _complete
    _reread(survivors)
    return f"The quorum of `{set_name}` was re-formed on {best.name}."


# operator: pkg/controller/galera/recovery.go GaleraReconciler.reconcileRecovery
# operator: pkg/controller/galera/recovery.go GaleraReconciler.recoverCluster
# operator: pkg/controller/galera/recovery.go GaleraReconciler.getGaleraState
# operator: pkg/controller/galera/recovery.go GaleraReconciler.recoverGaleraState
# operator: cmd/init/galera.go configureGaleraBootstrap
def _recover(stages, nodes, set_name: str, members: list, configs: dict, fresh: set,
             forced: Optional[Member] = None, at: Optional[galera_state.Bootstrap] = None) -> Member:
    """Bootstraps a set none of whose members runs: from its first member
    where none has a Galera history, else from the most advanced one -
    from ``forced``, a member a person chose, at its own last position
    without asking the others. The member it bootstrapped from.

    Args:
        fresh (set): The members whose data directory this deploy
            initialized: no history there. Any other member without a state
            file or cache is asked ``--wsrep-recover`` before the set counts
            as new, so that data the files do not tell of is never
            overwritten by a new cluster.
        at (Bootstrap): ``forced``'s last position, as :func:`_position`
            read it; None where it has no history.

    Raises:
        DbaError: The members are of different cluster states, or one
            changed meanwhile: a person decides, or deploy again.
    """
    if forced is not None:
        _recheck(nodes, set_name, members)
        stages.run(f"Bootstrap `{set_name}` from {forced.name}, as chosen"
                   + (f", at {at.uuid}:{at.seqno}" if at else ", which has no history"),
                   lambda: bootstrap(forced.access, stages.task, configs[forced.name], at))
        return forced
    names = [m.name for m in members]
    status = RecoveryStatus()
    states = vendor_lib.parallel(*[lambda m=m: _grastate(m.access) for m in members])

    def history(member, state):
        if _ran_galera(member.access, state):
            return True
        if member.name in fresh:
            return False
        found = _last_position(member.access, state)
        if found is not None:
            status.set_recovered(member.name, found)
        return found is not None

    if not any(vendor_lib.parallel(*[lambda m=m, s=s: history(m, s) for m, s in zip(members, states)])):
        first = members[0]
        _recheck(nodes, set_name, members)
        stages.run(f"Bootstrap the new cluster `{set_name}` on {first.name}",
                   lambda: bootstrap(first.access, stages.task, configs[first.name]))
        return first
    for member, state in zip(members, states):
        if state is not None:
            status.set_state(member.name, state)
    try:
        source = status.bootstrap_source(names)
    except DbaError:
        source = None
    if source is None:
        def recover(member):
            status.set_recovered(member.name, _recover_position(member.access))

        stages.run(f"Recover the last positions of `{set_name}`",
                   lambda: vendor_lib.parallel(*[lambda m=m: recover(m) for m in members]) and True)
        source = status.bootstrap_source(names)
    _same_history(set_name, names, status)
    member = next(m for m in members if m.name == source.node)
    _recheck(nodes, set_name, members)
    stages.run(f"Bootstrap `{set_name}` from {source}",
               lambda: bootstrap(member.access, stages.task, configs[member.name], source.bootstrap))
    return member


def _same_history(set_name: str, names: list, status: RecoveryStatus) -> None:
    """Refuses members of different cluster states: the most advanced of
    one says nothing about the other, and a bootstrap from it would have
    the others' data overwritten by full state transfers.

    Raises:
        DbaError: Two cluster states.
    """
    found = {}
    for name in names:
        for reading in (status.state(name), status.recovered(name)):
            if reading is not None and not should_skip(reading):
                found.setdefault(reading.uuid, name)
    if len(found) > 1:
        raise DbaError(f"The members of `{set_name}` are of different cluster states ("
                       + ", ".join(f"{name}: {uuid}" for uuid, name in found.items())
                       + "); deploy does not choose between them." + CHOOSE_HINT)


def _survivors(stages, set_name: str, survey: list) -> list:
    """The members that run outside a primary component with Galera on,
    once every member is known: a failed member is stopped, so that no
    start races the recovery, and one running with Galera off too.

    Raises:
        DbaError: A member's state cannot be read, or its server runs but
            does not answer: it may be in a primary component of its own.
    """
    unknown = [m.name for m in survey if m.state not in ("running", "stopped", "failed", "missing")]
    silent = [m.name for m in survey if m.silent]
    if unknown or silent:
        raise DbaError(f"No member of `{set_name}` is in a primary component, and "
                       + (f"the state of {', '.join(unknown)} cannot be read" if unknown else
                          f"the server of {', '.join(silent)} runs but does not answer yet")
                       + ": the set is not bootstrapped or re-formed without knowing every member. Run again once "
                         "it answers, or stop it.")
    for member in survey:
        if member.state == "failed":
            # a failed container may be restarting by its policy
            _stop(stages, member, "which failed, so that it does not start again during the recovery")
    running = [m for m in survey if m.running]
    survivors = [m for m in running if m.wsrep.on is not False]
    for member in running:
        if member not in survivors:
            _stop(stages, member, "which runs with Galera off")
    return survivors


def _form_primary(stages, nodes, set_name: str, survey: list, configs: dict, fresh: set) -> Optional[str]:
    """Makes sure a primary component runs, by the cheapest safe way;
    answers how, None where one ran."""
    if any(m.primary for m in survey):
        return None
    survivors = _survivors(stages, set_name, survey)
    if survivors:
        best = _most_advanced(set_name, survivors, [m for m in survey if m not in survivors])
        if best is not None:
            return _reform(stages, nodes, set_name, survivors, survey, best)
    return _bootstrap(stages, nodes, set_name, survey, survivors, configs, fresh,
                      "since a stopped member is further on: the set is recovered from it")


def _bootstrap(stages, nodes, set_name: str, survey: list, survivors: list, configs: dict, fresh: set, why: str,
               forced: Optional[Member] = None, at: Optional[galera_state.Bootstrap] = None) -> str:
    """The survivors stopped (``why``), the set bootstrapped by
    :func:`_recover`; answers how."""
    for member in survivors:
        _stop(stages, member, why)
    source = _recover(stages, nodes, set_name, survey, configs, fresh, forced, at)
    source.refresh()
    return f"`{set_name}` was bootstrapped from {source.name}."


# operator: pkg/controller/galera/recovery.go GaleraReconciler.restartPods
# operator: cmd/init/galera.go waitForPreviousPod
def _complete(stages, set_name: str, survey: list) -> None:
    """Every member synced in the primary component, one at a time in
    member order: a stopped one started, one outside the component
    restarted, a joiner or donor waited for."""
    for member in survey:
        if member.synced:
            continue
        access, name = member.access, member.name
        if not member.running:
            stages.run(f"Start {name} and wait until it is synced", lambda: join(access, stages.task))
            member.started = True
        elif member.wsrep is None or member.primary:
            stages.run(f"Wait until {name} is synced", lambda: wait_synced(access, stages.task))
        else:
            stages.run(f"Restart {name}, which runs outside the primary component",
                       lambda: rejoin(access, stages.task))
            member.started = True
        member.state = "running"


def _running_arbiters(set_name: str, nodes) -> int:
    return sum(vendor_lib.parallel(*[
        lambda n=n: engine_lib.component_state(nodes.access(n), cat.GARBD) == "running"
        for n in nodes.members(set_name, cat.GARBD)]))


def _await_view(stages, set_name: str, nodes, survey: list) -> bool:
    """Where members are stopped while a running member's primary
    component still counts more votes than run, waits until it drops them
    (or loses its primary component), up to :data:`STALE_VIEW_SECONDS`,
    and reads the running members' Galera state again: right after a kill,
    a survivor stays primary until ``evs.inactive_timeout`` passes, and
    joins started then fail when it leaves its primary component under
    them. Goes on as it is after that time: what the view still counts
    then is in it (a member only the engine cannot reach). Whether it waited."""
    running = [m for m in survey if m.running]
    over = [m for m in running if m.primary and (m.wsrep.cluster_size or 0) > len(running)]
    if len(running) == len(survey) or not over:   # no member to start, or no view that counts more than run
        return False
    # here a running arbitrator counts, unlike for _check_left_out: waiting for one that is in the view costs no safety
    up = len(running) + _running_arbiters(set_name, nodes)
    stale = next((m for m in over if m.wsrep.cluster_size > up), None)
    if stale is None:
        return False

    def dropped(access) -> bool:
        wsrep = _wsrep(access)
        return wsrep.view != "primary" or (wsrep.cluster_size or 0) <= up

    def wait():
        try:
            server.wait_ready(stale.access, stages.task, STALE_VIEW_SECONDS, until=dropped,
                              what="drop the stopped members from its primary component")
        except DbaError:
            pass   # past evs.inactive_timeout, those it counts are in it: members the engine cannot reach, say
        def read(access):
            try:
                return _wsrep_if_up(access)
            except NodeTimeout:
                return None

        _reread(running, read)   # one that runs may not answer, as in the survey
        return True

    stages.run(f"Wait until {stale.name} drops the stopped members of `{set_name}` from its primary component",
               wait)
    return True


def deploy(stages, set_name: str, spec: dict, nodes, remembered: dict, keep) -> list:
    """Sets up the set's members and brings them into one primary
    component; answers its ``not_applied`` entries.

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
    arbiters = nodes.members(set_name, cat.GARBD)
    ids = async_set.server_ids([n["name"] for n in members], nodes, remembered)
    keep(ids)
    tls = tls_lib.enabled(spec)
    if tls:
        # one pass, so that the arbitrators trust a new authority before any member's certificate is renewed
        tls_lib.ensure(stages, nodes, members + arbiters,
                       lambda access: (galera_arbiter.reload if engine_lib.member_component(access.node) == cat.GARBD
                                       else _reload)(access))
    unreachable = []

    def define(node):
        try:
            return server.define(nodes.access(node))
        except (NodeUnreachable, NodeTimeout):
            unreachable.append(node["name"])
            return False

    for node in members:
        stages.run(f"Define the server of {node['name']}", lambda node=node: define(node))
    survey, gone = _answering(stages, set_name, nodes, members,
                              [n for n in members if n["name"] not in unreachable])
    configs, fresh = {}, set()
    takes_part = galera_arbiter.takes_part(arbiters, nodes)
    for member in survey:
        access, name = member.access, member.name
        content = configs[name] = member_config(set_name, spec, member.node, ids[name], members + arbiters,
                                                access.is_container,
                                                _membership(arbiters, takes_part, server.read_config(access)))
        online = _online_options(access, content) if member.running else {}
        if online is None:
            server.mark_restart(access, True)   # before the write: a deploy that fails after it still restarts
        elif online:   # before the write too: a deploy that fails between finds the file differing still
            stages.run(f"Set the changed options on the running server of {name}",
                       lambda: server.set_online(access, online))
        stages.run(f"Write the configuration of {name}", lambda: server.configure(access, content))
        if stages.run(f"Initialize the data directory of {name}", lambda: server.initialize(access)):
            fresh.add(name)
    _form_primary(stages, nodes, set_name, survey, configs, fresh)
    primary = next((m for m in survey if m.primary), None)
    if primary is None:
        raise DbaError(f"`{set_name}` was brought up, but no member says it is in a primary component now: "
                       "deploy again to see the set as it is.")
    stages.run(f"Set up the state transfer account of `{set_name}`", lambda: ensure_sst_account(primary.access))
    _complete(stages, set_name, survey)
    for member in [m for m in survey if not m.started]:   # set up before servers started at boot
        stages.run(f"Have the server of {member.name} start with its node",
                   lambda member=member: member.access.start_at_boot(cat.MARIADB))
    everyone = [_address(n) for n in members + arbiters]
    commands = {n["name"]: galera_arbiter.command(cluster_name(set_name, n), everyone, n["name"], _address(n),
                                                  tls_lib.mode(spec)) for n in arbiters}
    # the arbitrators before the rolling restart: their votes keep the majority each restart is checked against
    before = {}   # the votes in the primary component before an arbitrator's restart

    def refusal(node):
        votes = _votes(set_name, node, nodes)
        before[node["name"]] = votes.primary
        return _arbiter_restart_refusal(set_name, votes)

    not_applied = galera_arbiter.deploy(stages, set_name, arbiters, nodes, commands, refusal,
                                        lambda node: _arbiter_rejoined(set_name, nodes, stages.task,
                                                                       before.get(node["name"], 0)),
                                        lambda: _arbiter_joined(set_name, nodes, stages.task))
    try:
        _rolling_restart(stages, set_name, nodes, survey)
    except DbaError:
        for entry in not_applied:   # the arbitrator's missing vote may be why a restart is refused
            stages.task.message(entry["message"])
        raise
    return _left_out(set_name, gone) + not_applied


def _online_options(access, content: str) -> Optional[dict]:
    """What a running member is given at run time for ``content``
    (:func:`.server.online_options`): empty where its file is as it is,
    also while it bootstraps; None where only a restart gets it there."""
    current = server.read_config(access)
    if current in (content, bootstrap_config(content)):
        return {}
    return server.online_options(current, content, BOOT_ONLY)


def _marked(members: list) -> list:
    """Whether each member is marked to restart; a start or restart since
    took its mark off (:func:`.server.after_start`)."""
    return vendor_lib.parallel(*[lambda m=m: server.restart_pending(m.access) for m in members])


def _rolling_restart(stages, set_name: str, nodes, survey: list) -> None:
    """Restarts the members that run an older option file or service than
    theirs (:data:`.server.RESTART_PENDING`) as :func:`_roll` does."""
    idle = [m for m in survey if not m.started]
    waiting = [m for m, marked in zip(idle, _marked(idle)) if marked]
    _roll(stages, set_name, nodes, survey, waiting, _restarting(stages, "with its new configuration"))


def _restarting(stages, why: str) -> Callable:
    """:func:`_roll`'s step that restarts a member until it is synced."""
    return lambda member: stages.run(f"Restart {member.name} {why}", lambda: rejoin(member.access, stages.task))


def _roll(stages, set_name: str, nodes, survey: list, waiting: list, take_out: Callable) -> Optional[str]:
    """Restarts the members ``waiting`` (of ``survey``, all synced) one at a
    time, each until it is synced and its restart mark taken off: the
    readers first, then the writes moved to another member, then the old
    writer - so that the set takes writes all along. Every restart is
    checked against the primary component's majority right before it, with
    the votes as they are then; one that would cost it is refused, the
    writes left where they are. Keeps one writer at the end; answers where
    the writes went.

    Args:
        take_out: ``take_out(member)``: what is done with each member - a
            restart (:func:`_restarting`) or the upgrade's step - which ends
            with it synced.

    Raises:
        DbaError: A restart would leave no majority, or a member did not
            come back; run again, it restarts the members still marked.
    """
    # not _taking_writes: a member that did not answer the survey does by now, its Galera state not read again
    writer = next((m for m, ro in zip(survey, _read_only(survey)) if ro is False), None) if waiting else None

    def may_leave(member):
        refused = _leave_refusal("restart", set_name, member.node, _votes(set_name, member.node, nodes))
        if refused:
            raise DbaError(refused)

    def restart(member):
        take_out(member)
        member.started = True

    for member in waiting:
        if member is not writer:
            may_leave(member)
            restart(member)
    note, new = None, writer
    if writer in waiting:
        may_leave(writer)   # before its writes move: a refused restart leaves them where they are
        new = next((m for m in survey if m is not writer), writer)
        if new is not writer:
            _move_writes(stages, set_name, writer, new)
            note = f"The writes of `{set_name}` moved from {writer.name} to {new.name}."
        restart(writer)
    stages.run(f"Keep one writer in `{set_name}`", lambda: keep_writer(survey, new))
    return note


# --- The plan and the status -------------------------------------------------------------------


def plan(set_name: str, spec: dict, nodes, new: list) -> tuple:
    """What deploy would do on the set's members: ``install`` where a
    member's server is not set up, ``configure`` where its option file
    differs from what the file asks for or its server does not run."""
    new_arbiters = [n for n in new if cat.GARBD in (n.get("components") or [])]
    new = [n for n in new if n not in new_arbiters]
    members, arbiters = nodes.members(set_name), nodes.members(set_name, cat.GARBD)
    names = {n["name"] for n in members + arbiters}
    created = [n for n in new + new_arbiters if n["name"] not in names]
    changes = [engine_lib.change("install", f"{n['name']}/{cat.MARIADB}", set_name,
                                 "A new member: deploy sets it up, and it joins the set by a state transfer.")
               for n in new]
    arbiter_changes, not_applied = galera_arbiter.plan(set_name, arbiters, nodes, new_arbiters)
    replaced = {n["name"] for n in new}
    kept = [n for n in members if n["name"] not in replaced]
    if not kept:
        return changes + arbiter_changes, not_applied
    everyone = members + arbiters + created
    takes_part = galera_arbiter.takes_part(arbiters, nodes, [n for n in created if n in new_arbiters])
    ids = async_set.server_ids([n["name"] for n in kept], nodes, {})
    found = []
    for node in kept:
        access = nodes.access(node)
        try:
            state = access.service(cat.MARIADB, "status")
            current = server.read_config(access)
            wanted = member_config(set_name, spec, node, ids[node["name"]], everyone, access.is_container,
                                   _membership(arbiters + new_arbiters, takes_part, current))
        except (NodeUnreachable, NodeTimeout):
            found.append((node, "unreachable", None))
            continue
        except DbaError as e:
            found.append((node, "invalid", str(e)))
            continue
        if current not in (wanted, bootstrap_config(wanted)):
            online = server.online_options(current, wanted, BOOT_ONLY) if state == "running" else None
            detail = "differs" if online is None else "online" if online else "boot"
            if online is not None and server.restart_pending(access):
                detail = "pending"   # an earlier deploy's file waits for the rolling restart all the same
        elif state == "running" and server.restart_pending(access):
            detail = "pending"
        elif state == "running" and not access.starts_at_boot(cat.MARIADB):
            detail = "not_at_boot"
        else:
            detail = None
        found.append((node, state, detail))
    none_runs = not any(state == "running" for _, state, _ in found)
    no_primary = not none_runs and not any(_in_primary(nodes.access(node)) for node, state, _ in found
                                           if state == "running")
    for node, state, detail in found:
        name = f"{node['name']}/{cat.MARIADB}"
        if state == "unreachable":
            reason = f"{node['name']} does not answer; deploy sets up its server once it does."
        elif state == "invalid":
            reason = f"Its configuration cannot be written yet: {detail}"
        elif state == "missing":
            changes.append(engine_lib.change("install", name, set_name, "Its server is not set up yet."))
            continue
        elif detail == "differs":
            reason = ("Its configuration differs from what the file asks for: deploy writes it and restarts the "
                      "member, one at a time.")
        elif detail == "online":
            reason = ("Its configuration differs from what the file asks for in settings the server takes at run "
                      "time: deploy sets them on the running server and writes the file, without a restart.")
        elif detail == "boot":
            reason = ("Its configuration differs from what the file asks for in settings read at a start only, "
                      "such as the members to join: deploy writes the file, without a restart.")
        elif detail == "pending":
            reason = ("Its server runs an older configuration or service, which an earlier deploy wrote: deploy "
                      "restarts the member, one at a time.")
        elif none_runs:
            reason = ("No member of the set runs: deploy bootstraps it - from the most advanced member where the "
                      "set ran before, else from its first member.")
        elif no_primary:
            reason = ("No member runs in a primary component: deploy re-forms the quorum on the most advanced "
                      "member that runs, or recovers the set from a stopped member that is further on.")
        elif detail == "not_at_boot":
            reason = engine_lib.NOT_AT_BOOT
        elif state != "running":
            reason = f"Its server is {state}: deploy starts it, and it joins the set."
        else:
            continue
        changes.append(engine_lib.change("configure", name, set_name, reason))
    return changes + arbiter_changes, not_applied


def _in_primary(access) -> bool:
    try:
        return _wsrep(access).view == "primary"
    except (node_sql.SqlError, NodeUnreachable, NodeTimeout):
        return False


def read(set_name: str, nodes, components: dict) -> dict:
    """The set's reading for the status (:func:`node_sql.set_reading`):
    each member's role, state and view as its server reports them, and the
    set's arbiters as the members in the primary component list them."""
    readings = async_set.read_members(set_name, nodes, components, kind=cat.KIND_GALERA)
    arbiters = {n["name"]: f"{n['name']}/{cat.GARBD}" for n in nodes.members(set_name, cat.GARBD)}
    return node_sql.set_reading(readings, arbiters=node_sql.arbiter_members(readings, arbiters) if arbiters else None)


# --- Node commands (contract 7.1; dba/node-commands looks these hooks up) ----------------------
#
# A Galera set has no writer to switch over before a member stops: what a stop
# must not take is the primary component's majority. The votes are the members
# in the primary view - donors and joiners included - and its arbiters
# (contract 6.1), counted against the set's members and arbiters as designed.


@dataclass
class _Votes:
    total: int      # the set's members and arbiters, as designed
    primary: int    # the votes in the primary component now (wsrep_cluster_size)
    online: list    # the database members synced in it
    member: Optional[Member]  # the node's member, as read
    members_in_primary: int = 0  # the database members in the primary component


def _votes(set_name: str, node: dict, nodes) -> _Votes:
    members = nodes.members(set_name)
    total = len(members) + len(nodes.members(set_name, cat.GARBD))

    def one(n):
        access = nodes.access(n)
        try:
            return Member(n, access, "running", _wsrep(access))
        except (node_sql.SqlError, NodeUnreachable, NodeTimeout):
            return Member(n, access, "unknown")

    survey = vendor_lib.parallel(*[lambda n=n: one(n) for n in members])
    in_primary = [m for m in survey if m.primary]
    sizes = [m.wsrep.cluster_size for m in in_primary if m.wsrep.cluster_size]
    return _Votes(total, max(sizes) if sizes else len(in_primary), [m for m in survey if m.synced],
                  next((m for m in survey if m.name == node["name"]), None), len(in_primary))


def _without_majority(votes: _Votes, total: int) -> Optional[int]:
    """The votes left in the primary component without one of them, where
    that is no majority of ``total``; None where it is."""
    left = votes.primary - 1
    return left if 2 * left <= total else None


def _arbiter_restart_refusal(set_name: str, votes: _Votes) -> Optional[str]:
    """Why restarting a running arbitrator would be refused: its vote gone,
    the primary component would hold no majority of the set's votes."""
    if votes.primary <= votes.members_in_primary:
        return None   # no arbitrator's vote is in the primary component: restarting it costs none
    left = _without_majority(votes, votes.total)
    if left is not None:
        return (f"restarting it now would leave the primary component of `{set_name}` with {left} of {votes.total} "
                "votes, no majority.")
    return None


def take_out_arbiter(stages, set_name: str, node: dict, nodes, take_out: Callable[[], None]) -> None:
    """Restarts an arbitrator, or its node, by ``take_out()``, and waits
    until the set counts its vote again.

    Raises:
        DbaError: The set would have no majority without its vote.
    """
    votes = _votes(set_name, {"name": None}, nodes)
    refused = _arbiter_restart_refusal(set_name, votes)
    if refused is not None:
        raise DbaError(f"The arbitrator of `{node['name']}` is left as it is: {refused}")
    take_out()
    if votes.primary > votes.members_in_primary:
        stages.run(f"Wait until the set counts the vote of the arbitrator of {node['name']} again",
                   lambda: _arbiter_rejoined(set_name, nodes, stages.task, votes.primary))


def _arbiter_joined(set_name: str, nodes, task) -> bool:
    """Waits until the primary component counts more votes than its database
    members', so that the rolling restart after an arbitrator's first start
    is checked against its vote too. False where it does not in time."""
    votes = _votes(set_name, {"name": None}, nodes)
    member = next((m for m in votes.online if m.primary), None)
    if member is None:
        return True   # no member to ask: the later checks read the votes as they are
    try:
        server.wait_ready(member.access, task, ARBITER_SECONDS,
                          until=lambda a: (_wsrep(a).cluster_size or 0) > votes.members_in_primary)
    except DbaError:
        return False
    return True


def _arbiter_rejoined(set_name: str, nodes, task, before: int) -> bool:
    """Waits until the primary component counts ``before`` votes again
    after an arbitrator's restart, so that the rolling restart right after
    is checked against its vote too. True, for a stage."""
    member = next((m for m in _votes(set_name, {"name": None}, nodes).online if m.primary), None)
    if member is None:
        return True   # no member to ask: the rolling restart's checks read the votes as they are
    server.wait_ready(member.access, task, SYNC_SECONDS,
                      until=lambda a: (_wsrep(a).cluster_size or 0) >= before,
                      what="count the arbitrator's vote again")
    return True


def _leave_refusal(what: str, set_name: str, node: dict, votes: _Votes, total: Optional[int] = None) -> Optional[str]:
    """Why taking ``node`` out of the primary component would be refused:
    fewer than a majority of ``total`` votes left in it, or no database
    member online. None where it is not in the primary component."""
    if votes.member is None or not votes.member.primary:
        return None
    total = votes.total if total is None else total
    left = _without_majority(votes, total)
    if left is not None:
        return (f"To {what} `{node['name']}` would leave the primary component of `{set_name}` with {left} of {total} "
                "votes, no majority: start or add a member first.")
    if not [m for m in votes.online if m.name != node["name"]]:
        return (f"`{node['name']}` is the last online database member of `{set_name}`: start another member, and "
                f"wait until it is synced, before you {what} it.")
    return None


def check_node_command(action: str, set_name: str, node: dict, nodes) -> Optional[str]:
    """The refusal of a node command on a Galera member (``commands.check``):
    a ``stop`` or ``restart`` that would leave the primary component without
    a majority of the set's votes, or without an online database member.
    ``start`` and ``kill`` (a failure, on purpose) are always allowed.

    Args:
        action (str): ``start``, ``stop``, ``restart`` or ``kill``.
        set_name (str): The member's set.
        node (dict): The member's node.
        nodes (Nodes): The deployment's nodes.
    """
    if action not in ("stop", "restart"):
        return None
    return _leave_refusal(action, set_name, node, _votes(set_name, node, nodes))


def node_started(stages, set_name: str, spec: dict, node: dict, nodes) -> None:
    """A member a node command started (``commands.run``) starts with its
    node from now on: its own option file is put back where a bootstrap that
    was cut off left its own, which a boot would read."""
    access = nodes.access(node)
    current, own = server.read_config(access), _own_config(access)
    if own != current:
        stages.run(f"Write the configuration of {node['name']}", lambda: server.configure(access, own))


def remove_member(stages, set_name: str, spec: dict, node: dict, nodes) -> None:
    """A member leaves its set before its node is deleted: its server stops
    cleanly, so that it leaves the cluster gracefully and the others keep
    their primary component; the others' cluster address loses it at the
    next deploy, which restarts them one at a time.

    Raises:
        DbaError: Fewer than three votes would remain, or the primary
            component would lose its majority.
    """
    votes = _votes(set_name, node, nodes)
    if votes.total - 1 < 3:
        raise DbaError(f"Removing `{node['name']}` would leave `{set_name}` with {votes.total - 1} votes; a Galera "
                       "set keeps at least three: add a member first.")
    refused = _leave_refusal("remove", set_name, node, votes, votes.total - 1)
    if refused:
        raise DbaError(refused)
    access = nodes.access(node)

    def leave():
        if access.service(cat.MARIADB, "status") != "running":
            return False
        access.service(cat.MARIADB, "stop")
        return True

    stages.run(f"Stop the server of {node['name']}, which leaves `{set_name}`", leave)


def rebuild_member(stages, set_name: str, spec: dict, node: dict, nodes, donor: Optional[str]) -> None:
    """Wipes a member's data and lets it join again by a full state
    transfer (``mariabackup``) from ``donor`` - one Galera chooses without -
    waiting until it is synced. The caller confirmed the destruction.

    Raises:
        DbaError: Its stop would cost the primary component its majority or
            its last online member, or the donor is not online.
    """
    votes = _votes(set_name, node, nodes)
    refused = _leave_refusal("rebuild", set_name, node, votes)
    if refused:
        raise DbaError(refused)
    if not [m for m in votes.online if m.name != node["name"]]:
        raise DbaError(f"No other member of `{set_name}` is online to give `{node['name']}` its data.")
    if donor is not None and donor not in [m.name for m in votes.online]:
        raise DbaError(f"The donor `{donor}` is not online in the primary component of `{set_name}`: choose an "
                       "online member, or none.")
    access, name = nodes.access(node), node["name"]
    content = _own_config(access)
    if not content:
        raise DbaError(f"`{name}` has no option file: deploy sets it up first.")
    stages.run(f"Stop the server of {name}", lambda: access.service(cat.MARIADB, "stop") and True)

    stages.run(f"Remove the data of {name}", lambda: server.empty_data_dir(access))
    stages.run(f"Initialize the data directory of {name}", lambda: server.initialize(access))
    once = content + (f'\n[galera]\nwsrep_sst_donor="{donor}"\n' if donor else "")
    stages.run(f"Start {name} and wait until it is synced, by a full state transfer"
               + (f" from {donor}" if donor else ""), lambda: _start_once(access, stages.task, once, content))
    stages.run(f"Keep one writer in `{set_name}`",
               lambda: keep_writer([m for m in _survey(nodes, nodes.members(set_name)) if m.synced]))


# --- Hooks of a set's start and restart (commands.run_sets) -------------------------------


def check_set_command(action: str, set_name: str, spec: dict, nodes) -> Optional[str]:
    """The refusal of a set's command (``commands.check_sets``): a rolling
    ``restart`` keeps the set up, so it needs a primary component to keep;
    ``start`` forms one where none runs."""
    members = nodes.members(set_name)
    if action != "restart" or not members or any(_in_primary(nodes.access(n)) for n in members):
        return None
    return (f"No member of `{set_name}` is in a primary component, and a rolling restart keeps one up: start the "
            "set, or deploy, to form it first.")


def start_set(stages, set_name: str, spec: dict, nodes) -> Optional[str]:
    """Starts a set's servers: a primary component formed where none runs -
    the quorum re-formed on the most advanced survivor, or the set
    bootstrapped from its most advanced member, as deploy does - then every
    other member started until it is synced, one at a time.

    Raises:
        DbaError: A member has no option file, its state cannot be read, or
            the members disagree about the cluster's history.
    """
    members = nodes.members(set_name)
    if not members:
        return None
    survey, gone = _answering(stages, set_name, nodes, members)
    configs = _configs(survey)
    _form_primary(stages, nodes, set_name, survey, configs, set())
    _bring_in(stages, set_name, nodes, survey, "started")
    return f"`{set_name}` was started while {_not_answering(gone)}." if gone else None


def _configs(survey: list) -> dict:
    """Each member's option file, by name, as deploy wrote it; put back
    where a bootstrap that was cut off left its own.

    Raises:
        DbaError: A member has none: deploy sets it up first.
    """
    configs = dict(zip([m.name for m in survey],
                       vendor_lib.parallel(*[lambda m=m: _own_config(m.access) for m in survey])))
    missing = [name for name, content in configs.items() if not content]
    if missing:
        raise DbaError(f"{', '.join(f'`{n}`' for n in missing)} has no option file: deploy sets it up first.")
    vendor_lib.parallel(*[lambda m=m: server.configure(m.access, configs[m.name]) for m in survey])
    return configs


def _bring_in(stages, set_name: str, nodes, survey: list, done: str, writer: Optional[Member] = None) -> None:
    """Once a primary component was formed: every other member synced in
    it, the restart marks of those started taken off, one writer kept -
    ``writer`` where none is - and the arbitrators that do not run started.

    Raises:
        DbaError: No member says it is in a primary component.
    """
    if not any(m.primary for m in survey):
        raise DbaError(f"`{set_name}` was {done}, but no member says it is in a primary component now: look at its "
                       "status, and run again.")
    _complete(stages, set_name, survey)
    for member in [m for m in survey if not m.started and not m.access.starts_at_boot(cat.MARIADB)]:
        stages.run(f"Have the server of {member.name} start with its node",
                   lambda member=member: member.access.start_at_boot(cat.MARIADB))
    stages.run(f"Keep one writer in `{set_name}`", lambda: keep_writer(survey, writer))
    galera_arbiter.start(stages, nodes.members(set_name, cat.GARBD), nodes)


# --- The recover action (contract 7.1, engine.act) ---------------------------------------------

RECOVER_METHODS = ("auto", "quorum", "full")


def recover(stages, set_name: str, spec: dict, nodes, *, options=None, confirm=None) -> str:
    """Restores a set that has no primary component, by ``method``:

    * ``auto`` (the default): as deploy and start do, the cheapest safe
      way - the quorum re-formed on the most advanced running member,
      unless a stopped one is further on, else the set bootstrapped from its
      most advanced member;
    * ``quorum``: the quorum re-formed on a running member only;
    * ``full``: every running member stopped, the set bootstrapped from its
      most advanced member.

    ``from`` names the member to re-form or bootstrap on, with ``confirm``
    naming it again: the engine then does not compare positions or cluster
    states, so what other members committed after it is lost - they take
    its data by a full state transfer. A stopped ``from`` is bootstrapped
    (``auto`` or ``full``), a running one re-forms the quorum (``auto`` or
    ``quorum``) unless ``full`` asks for a bootstrap. The other members then
    join, one at a time, and one writer is kept.

    Raises:
        DbaError: Refused - a primary component runs, a member is unknown,
            ``from`` is no member or not confirmed, or the method does not
            fit the set's state - or a stage failed.
    """
    options = as_dict(options)
    method = options.get("method") or "auto"
    if method not in RECOVER_METHODS:
        raise DbaError(f"`method` is one of {', '.join(f'`{m}`' for m in RECOVER_METHODS)}; `{method}` is none of "
                       "them.")
    members = nodes.members(set_name)
    names = [n["name"] for n in members]
    source = options.get("from")
    if engine_lib.member(set_name, names, source, "from") is not None and confirm != source:
        raise DbaError(f"A recovery from `{source}` that you choose does not compare it with the other members: what "
                       "they committed after it is lost, as those further on take its data by a full state transfer. To do it, "
                       f"pass `confirm`: \"{source}\".")
    survey, gone = _answering(stages, set_name, nodes, members)
    primary = [m.name for m in survey if m.primary]
    if primary:
        raise DbaError(f"`{set_name}` has a primary component ({', '.join(primary)}): there is nothing to recover. "
                       "Start the set, or deploy, to bring the other members in.")
    if source is not None and any(n["name"] == source for n in gone):
        raise DbaError(f"`{source}`, the member chosen to recover `{set_name}` from, does not answer: nothing was "
                       "recovered. Bring it back, or choose another member, and run again.")
    forced = next((m for m in survey if m.name == source), None)
    configs = _configs(survey)   # before any member is stopped: one without an option file is refused first
    at = _position(forced) if forced is not None else None   # before it changes: the others are measured by it
    if method == "auto" and forced is None:
        summary = _form_primary(stages, nodes, set_name, survey, configs, set())
    else:
        survivors = _survivors(stages, set_name, survey)
        if method == "quorum" or (method == "auto" and forced in survivors):
            summary = _quorum(stages, nodes, set_name, survey, survivors, forced)
        else:
            summary = _bootstrap(stages, nodes, set_name, survey, survivors, configs, set(),
                                 "so that the set is bootstrapped from "
                                 + (forced.name if forced else "its most advanced member"), forced, at)
        if forced is not None:
            _overwrite(stages, survey, forced, at)
    _bring_in(stages, set_name, nodes, survey, "recovered", forced)
    if gone:
        summary += f" {_not_answering(gone)}: a later deploy brings {'it' if len(gone) == 1 else 'them'} in."
    return summary


def _overwrite(stages, survey: list, source: Member, at: Optional[galera_state.Bootstrap]) -> None:
    """After a recovery from a member a person chose, at its position
    ``at``: every other member outside the primary component that is
    further on (a later write, or only a later view change: Galera 4
    numbers those too), of another cluster state or of no known position
    is made to take its data by a full state transfer - stopped, its state
    file removed - since Galera would refuse the first as diverged, and the
    others have nothing to join with. A member at or behind ``at`` keeps
    its state, for an incremental transfer where the donor's cache still
    holds what it lacks. :func:`_complete` then starts them."""
    others = [m for m in survey if m is not source and not m.primary]
    # a member whose server is not there has no position to recover: it takes a full state transfer
    positions = vendor_lib.parallel(*[lambda m=m: None if m.state == "missing" else _position(m) for m in others])
    why = f"so that it takes the data of {source.name} by a full state transfer"
    for member, position in zip(others, positions):
        if at is not None and position is not None and position.uuid == at.uuid and position.seqno <= at.seqno:
            continue
        if member.running:
            _stop(stages, member, why)
        access = member.access

        def forget():
            result = access.run(["rm", "-f", GRASTATE], as_root=True)
            if not result.ok:
                raise DbaError(f"{GRASTATE} of `{access.node['name']}` could not be removed: {server.tail(result.stderr or result.stdout)}")
            return True

        stages.run(f"Remove the Galera state of {member.name}, {why}", forget)


def _quorum(stages, nodes, set_name: str, survey: list, survivors: list, forced: Optional[Member]) -> str:
    """The ``quorum`` method: the quorum re-formed on ``forced``, else on
    the most advanced survivor where no stopped member is further on.

    Raises:
        DbaError: No member runs, ``forced`` does not, or a stopped member
            is further on.
    """
    full = "the method `full` (or `auto`) bootstraps the set from a stopped member"
    if not survivors:
        raise DbaError(f"No member of `{set_name}` runs, and the quorum is re-formed on a running member: {full}.")
    if forced is not None and forced not in survivors:
        raise DbaError(f"`{forced.name}` does not run, and the quorum is re-formed on a running member: {full}.")
    best = forced or _most_advanced(set_name, survivors, [m for m in survey if m not in survivors])
    if best is None:
        raise DbaError(f"A stopped member of `{set_name}` is further on than the members that run: re-forming the "
                       "quorum on them would lose what it committed. The method `full` (or `auto`) recovers the set "
                       "from it.")
    return _reform(stages, nodes, set_name, survivors, survey, best)


# --- The switchover and failover actions (contract 7.1, engine.act) ------------------------------


def _writer_survey(set_name: str, nodes) -> list:
    """Every member, those that do not answer included.

    Raises:
        DbaError: The set has one member only.
    """
    members = nodes.members(set_name)
    if len(members) < 2:
        raise DbaError(f"The set `{set_name}` has {len(members)} member{'s' if len(members) != 1 else ''}: there is "
                       "no other member to move the writer to.")
    return _survey(nodes, members, unreachable=True)


def _counts_unread(set_name: str, nodes, survey: list, member: Member) -> bool:
    """Whether ``member``'s primary component counts more votes than the
    members read in it and the arbitrators its membership table names. An
    arbitrator that only runs may be cut off, its vote then an unread
    member's; without the table none is counted."""
    size, seen = member.wsrep.cluster_size or 0, sum(m.primary for m in survey)
    arbiters = {n["name"] for n in nodes.members(set_name, cat.GARBD)}
    if arbiters and size > seen:
        wsrep = node_sql.wsrep_status(member.access, timeout=30)
        size = wsrep.cluster_size or 0
        seen += sum(row.get("NAME") in arbiters for row in wsrep.membership or [])
    return size > seen


def _new_writer(set_name: str, survey: list, to: Optional[str], writer: Optional[Member] = None) -> Member:
    """The member to give the writes to: ``to``, else the first synced one
    that is not ``writer``. Synced members hold the same data, so none is a
    better choice, and one that is not synced is none, confirmed or not.

    Raises:
        DbaError: ``to`` is no member, the writer or not synced, or no other
            member is synced.
    """
    to = engine_lib.member(set_name, [m.name for m in survey], to, "to")
    if writer is not None and to == writer.name:
        raise DbaError(f"`{to}` is the writer of `{set_name}` already.")
    synced = [m for m in survey if m.synced and m is not writer]
    found = next((m for m in synced if to in (None, m.name)), None)
    if found is not None:
        return found
    if to is not None and synced:
        raise DbaError(f"`{to}` is not synced in the primary component of `{set_name}`, so it cannot take the writes: "
                       f"choose {' or '.join(f'`{m.name}`' for m in synced)}, or bring it back first.")
    if writer is not None:
        raise DbaError(f"No other member of `{set_name}` is synced: start one, and wait until it is, before the "
                       "writer moves.")
    raise DbaError(f"No member of `{set_name}` is synced in a primary component, so none can take writes: `recover` "
                   "or `start` the set, or deploy, which also names a writer.")


def switchover(stages, set_name: str, spec: dict, nodes, *, options=None, confirm=None) -> str:
    """Moves the writer to another synced member: ``to``, or the first. A
    member that is down does not keep it from moving: the synced ones hold
    every transaction.

    Raises:
        DbaError: Refused - no writer, or several, or no synced member to
            move to - or the move failed; the old writer took the writes back.
    """
    survey = _writer_survey(set_name, nodes)
    writer = _one_writer(set_name, _taking_writes(survey))
    if writer is None:
        raise DbaError(f"No member of `{set_name}` takes writes, so there is no writer to move: give a synced member "
                       "the writes with the failover action.")
    new = _new_writer(set_name, survey, as_dict(options).get("to"), writer)
    _move_writes(stages, set_name, writer, new)
    return f"The writer of `{set_name}` moved from {writer.name} to {new.name}."


def failover(stages, set_name: str, spec: dict, nodes, *, options=None, confirm=None) -> str:
    """Gives a synced member the writes once the writer is gone: ``to``, or
    the first. Nothing is lost: a synced member has every transaction the
    writer committed in the primary component. The survivors are given time
    to drop the members that are gone (:func:`_await_view`), which shows
    whether they keep the majority.

    A writer that was cut off from the others keeps ``read_only`` off and
    would take writes again as soon as it is back: where its server answers,
    it is made read-only first. Where it does not and the primary component
    still counts a member the engine cannot read, that one may be taking
    writes unseen, so the choice needs ``confirm``.

    Raises:
        DbaError: Refused - a writer answers, no member is synced, or a
            member that may be the writer runs on unseen.
    """
    to = as_dict(options).get("to")
    survey = _writer_survey(set_name, nodes)
    taking = _taking_writes(survey)
    writer = _one_writer(set_name, taking)
    if writer is None and _await_view(stages, set_name, nodes, survey):
        taking = _taking_writes(survey)   # one may have come back meanwhile
        writer = _one_writer(set_name, taking)
    if writer is not None:
        raise DbaError(f"`{writer.name}` is the writer of `{set_name}` and answers: move the writer with the "
                       "switchover action.")
    new = _new_writer(set_name, survey, to)
    unread = [m for m in survey if m.state in (UNREACHABLE, "unknown") or m.silent]
    if unread and (to is None or confirm != to) and _counts_unread(set_name, nodes, survey, new):
        raise DbaError(f"{_not_answering([m.node for m in unread])}, but the primary component of `{set_name}` still "
                       "counts a member that was not read: it may be the writer, and take writes unseen. Bring it "
                       "back; or, to have another member take writes anyway, name it in `to` and pass it as "
                       f"`confirm`, such as \"{new.name}\".")
    for member in taking:   # none of them in the primary component
        stages.run(f"Stop the writes on {member.name}, which runs outside the primary component",
                   lambda member=member: node_sql.set_read_only(member.access, True) or True)
    stages.run(f"Give {new.name} the writes", lambda: node_sql.set_read_only(new.access, False) or True)
    summary = f"{new.name} is the writer of `{set_name}`."
    if unread:
        summary += (f" {_not_answering([m.node for m in unread])}: a server that was only cut off may take writes too "
                    "once it is back; a deploy then keeps one writer.")
    return summary


ACTIONS = {"recover": recover, "switchover": switchover, "failover": failover}


def restart_set(stages, set_name: str, spec: dict, nodes) -> Optional[str]:
    """Restarts a set's servers one at a time, each until it is synced: the
    members not synced first (a stopped one is started), then the readers,
    then the writes moved to a reader and the old writer restarted last. A
    restart that would cost the primary component its majority is refused
    before it runs. Answers where the writes went.

    Runs once :func:`check_set_command` allowed it (``commands.check_sets``).

    Raises:
        DbaError: A member's restart would leave no majority, or a member
            did not come back; run again, it restarts every member again.
    """
    survey = _survey(nodes, nodes.members(set_name))
    _await_view(stages, set_name, nodes, survey)
    _complete(stages, set_name, survey)
    return _roll(stages, set_name, nodes, survey, [m for m in survey if not m.started],
                 _restarting(stages, "and wait until it is synced"))



def upgrade_set(stages, set_name: str, spec: dict, nodes, upgrade) -> Optional[str]:
    """Takes a set's members to a new release (:class:`.upgrade.Upgrade`)
    as its rolling restart takes them (:func:`_roll`): each stopped
    cleanly, switched and started again until it is synced - it joins by
    IST where the donor's cache holds what it missed - the readers first,
    then the writes moved and the old writer last; every member's leave
    checked against the primary component's majority right before it. A
    member that runs the release already is passed over, so a run that
    failed halfway is completed. Arbitrators keep their ``garbd``. Answers
    where the writes went.

    Runs once :func:`check_set_command` allowed it (with ``upgrade``).

    Raises:
        DbaError: A member's leave would cost the majority, or a member did
            not come back; run again, it goes on.
    """
    survey = _survey(nodes, nodes.members(set_name))
    _await_view(stages, set_name, nodes, survey)
    _complete(stages, set_name, survey)
    upgrade.stopped.clear()   # started now, on what each runs from: one on the release is done

    def take_out(member):
        upgrade.member(stages, member.access, lambda: stages.run(
            f"Start {member.name} and wait until it is synced", lambda: join(member.access, stages.task)))

    return _roll(stages, set_name, nodes, survey, [m for m in survey if upgrade.pending(m.name)], take_out)


def client_targets(set_name: str, spec: dict, nodes) -> tuple:
    """The writer a client apart from the servers writes to - the synced
    member with ``read_only`` off
    (:func:`keep_writer`) - and the members that serve reads: every synced
    member.

    Raises:
        DbaError: No synced member, or no single one, takes writes.
    """
    synced = [m for m in _survey(nodes, nodes.members(set_name), unreachable=True) if m.synced]
    writer = _one_writer(set_name, _taking_writes(synced))
    if writer is None:
        raise DbaError(f"No synced member of `{set_name}` takes writes: give one the writes with the failover "
                       "action, or deploy, first.")
    return writer.name, [m.name for m in synced]
