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

"""The node commands of ``dba.run_action`` (contract section 7.1,
analysis 15.2 item 5): ``start``, ``stop``, ``restart`` and ``kill`` of a
node or one of its components, ``start``, ``stop`` and ``restart`` of a
set or the whole deployment, ``rebuild`` of a member, and the engine's part
of removing a member by name (``deploy`` with ``remove_nodes``).

A node command acts on the components' services
(:meth:`NodeAccess.service`), never on the node itself: the VM or the node
container stays, and so does its address. A node's components start
database server first and stop it last; after ``start`` and ``restart`` the
engine waits until a server answers (:func:`.server.wait_ready`). ``kill``
ends a service without a clean shutdown (SIGKILL), to simulate a failure.

A set's command acts on its members' servers: ``stop`` stops them one at
a time, the writer last; ``start`` and ``restart`` are its kind's (a stopped
Galera set is bootstrapped from its most advanced member, an async set's
restart is rolling, with a switchover). The deployment's command runs every
set's and the other components' of every node: started after the sets,
stopped before them.

What depends on a set's kind goes through optional hooks of its module
(:func:`.engine.handler`), each with a default here, so that a kind's
module only adds what it does differently:

* ``check_node_command(action, set_name, node, nodes)`` -> a refusal
  message or None. Default: stopping or restarting the writer of a set
  that has other members is refused - switch over first.
* ``check_set_command(action, set_name, spec, nodes)`` -> a refusal
  message or None for a set's command. Default: none.
* ``start_set(stages, set_name, spec, nodes)`` and ``restart_set(...)`` -
  a set's ``start`` and ``restart``, answering a sentence for the summary
  or None; they run once ``check_set_command`` allowed them (the caller
  runs :func:`check_sets` under the lock first). Default: none, refused as
  not available yet for the kind.
* ``node_started(stages, set_name, spec, node, nodes)`` - after a node
  command started or restarted a member's server, what its set needs of
  it (an async primary takes the writes again and its replicas reconnect
  at once). Default: none.
* ``remove_member(stages, set_name, spec, node, nodes)`` - the member
  leaves its set before the provisioner deletes its node. Default: none,
  so removing a member is refused as not available yet for the kind.
* ``rebuild_member(stages, set_name, spec, node, nodes, donor)`` - wipes a
  member's data and seeds it again. Default: none, refused as not
  available yet for the kind.
"""

# cSpell:ignore MariaDB

from typing import Optional

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.cluster import engine as engine_lib, monitoring, node_sql, server
from dba_plugin.dba_core.lib.general import DbaError, NotOffered, as_dict
from dba_plugin.dba_core.lib.topology import catalogue as cat

HOOK_CHECK = "check_node_command"
HOOK_CHECK_SET = "check_set_command"
HOOK_START_SET = "start_set"
HOOK_NODE_STARTED = "node_started"
HOOK_RESTART_SET = "restart_set"
HOOK_REMOVE_MEMBER = "remove_member"
HOOK_REBUILD_MEMBER = "rebuild_member"
# upgrade_set(stages, set_name, spec, nodes, upgrade) -> summary or None:
# the order in which members are taken out one at a time, for the actions
# upgrade (:mod:`.upgrade`) and update_os (:mod:`.update_os`): `upgrade` has
# `stopped`, `pending(name)` and `member(stages, access, start)`. Refusals are
# check_set_command's, with the action "upgrade" or "restart".
HOOK_UPGRADE_SET = "upgrade_set"
# take_out_arbiter(stages, set_name, node, nodes, take_out): restarts the node
# of a set's arbitrator, or its service, by take_out() once the set can do
# without its vote (:mod:`.update_os`).
HOOK_ARBITER = "take_out_arbiter"
# client_targets(set_name, spec, nodes) -> (writer, readers): where a client
# apart from the servers writes and the members that serve reads, the writer
# among them (:mod:`.client_run`, for the benchmark and the backup); raises
# DbaError where no member takes writes.
HOOK_CLIENT_TARGETS = "client_targets"
# The kind's hook of each set command; `stop` is the same for every kind.
_SET_HOOKS = {"start": HOOK_START_SET, "restart": HOOK_RESTART_SET}
# The commands a set or the whole deployment takes (run_sets).
SET_COMMANDS = frozenset({"stop", *_SET_HOOKS})
# What each action leaves a component in, for a step to see whether it has
# anything to do.
_DONE = {"start": "running", "stop": "stopped"}


def hook(kind, name: str):
    """A kind module's optional hook; None where the kind has no module or
    the module not the hook."""
    return getattr(engine_lib.handler(kind), name, None)


def hosted(node: dict, component: str) -> None:
    """Refuses a component the node does not host.

    Raises:
        DbaError: The node does not host ``component``.
    """
    found = list(node.get("components") or [])
    if component not in found:
        raise DbaError(f"`{node['name']}` hosts no `{component}`. It hosts: "
                       + (", ".join(f"`{c}`" for c in found) or "nothing") + ".")


def components(node: dict, action: str, component: Optional[str] = None) -> list:
    """The components an action on a node touches, in the order it touches
    them: the database server first to start, last to stop.

    Raises:
        DbaError: The node does not host ``component``.
    """
    if component is not None:
        hosted(node, component)
        return [component]
    names = list(node.get("components") or [])
    first = sorted(names, key=lambda c: c != cat.MARIADB)
    return first if action in ("start", "restart") else list(reversed(first))


def may_be_writer(access) -> bool:
    """Whether a member is, or may be, its set's writer: its ``read_only``
    is off, or it cannot be read while its server runs (fails closed)."""
    try:
        writable = node_sql.read_only(access)
    except (node_sql.SqlError, NodeUnreachable):
        writable = None
    if writable is not None:
        return writable is False
    try:
        return access.service(cat.MARIADB, "status") == "running"
    except (DbaError, NodeUnreachable):
        return False  # a node that does not answer runs no writer anyone reaches


def _writer_refusal(node: dict, set_name: str, what: str) -> str:
    return (f"`{node['name']}` is, or may be, the writer of `{set_name}`: switch the writer over to another member "
            f"first, then {what}.")


def default_check(action: str, set_name: str, node: dict, nodes) -> Optional[str]:
    """The refusal of a node command where the kind's module has none of
    its own: stopping or restarting the writer of a set with other members,
    which a switchover moves first. A set of one member can stop its writer:
    no other member could take over. (Every Galera member has ``read_only``
    off, so a Galera module brings its own ``check_node_command``.)"""
    if action not in ("stop", "restart") or len(nodes.members(set_name)) < 2:
        return None
    if may_be_writer(nodes.access(node)):
        return _writer_refusal(node, set_name, f"{action} it")
    return None


def check(action: str, node: dict, component: Optional[str], sets: dict, nodes) -> None:
    """Refuses a node command the node or its set does not allow.

    Raises:
        DbaError: Refused; nothing was done.
    """
    touched = components(node, action, component)
    set_name = node.get("set")
    if set_name is None or cat.MARIADB not in touched:
        return
    kind = as_dict(sets.get(set_name)).get("kind")
    refuse = hook(kind, HOOK_CHECK) or default_check
    message = refuse(action, set_name, node, nodes)
    if message:
        raise DbaError(message)


def _service_step(access, action: str, component: str):
    def step():
        act = getattr(engine_lib.component_handler(component), "act", None)
        if act:
            return act(access, component, action)
        # a monitoring component is several services
        names = monitoring.present(access, component) if component in cat.MONITORING_COMPONENTS else []
        if component == cat.AGENT and action in ("stop", "kill"):
            access.end_run(monitoring.FAST)
        return any([_act(access, action, name) for name in names or [component]])
    return step


def _act(access, action: str, component: str) -> bool:
    state = access.service(component, "status")
    if state == "missing":
        raise DbaError(f"`{component}` is not set up on `{access.node['name']}`: deploy sets it up.")
    if state == _DONE.get(action) or (action == "kill" and state != "running"):
        # nothing to do now, but its next boot does as the command says: a server
        # that ended by itself is still enabled, one whose stop failed no longer
        if action == "start":
            return access.start_at_boot(component)
        return access.stay_down_at_boot(component)
    access.service(component, action)
    if action in ("start", "restart"):
        server.after_start(access, component)
    return True


def run(stages, action: str, node: dict, component: Optional[str], nodes, sets: dict) -> list:
    """Carries out a node command, a stage per component (and a stage
    waiting for a started server, then its kind's ``node_started``);
    answers the components it touched.

    Args:
        stages (Stages): Where the stages run.
        action (str): ``start``, ``stop``, ``restart`` or ``kill``.
        node (dict): The node.
        component (str): The one component; every one of the node's without.
        nodes (Nodes): The deployment's nodes.
        sets (dict): The sets, by name, for the kind's hook.
    """
    access = nodes.access(node)
    touched = components(node, action, component)
    for name in touched:
        stages.run(f"{action.capitalize()} {name} on {node['name']}", _service_step(access, action, name))
        if name == cat.MARIADB and action in ("start", "restart"):
            stages.run(f"Wait until the server of {node['name']} answers",
                       lambda: server.wait_ready(access, stages.task))
    # after every component started: a hook that fails leaves none of them stopped
    if cat.MARIADB in touched and action in ("start", "restart") and node.get("set") is not None:
        spec = as_dict(as_dict(sets).get(node["set"]))
        started = hook(spec.get("kind"), HOOK_NODE_STARTED)
        if started is not None:
            started(stages, node["set"], spec, node, nodes)
    return touched


# --- Sets and the deployment ---------------------------------------------------------


def writer_last(nodes, members: list) -> list:
    """Members in the order a set stops: the writer - or a member that may
    be one (:func:`may_be_writer`) - after the others, so that it stops once
    no one replicates what it writes, and Galera finds the set's last
    position on it."""
    writers = vendor_lib.parallel(*[lambda m=m: may_be_writer(nodes.access(m)) for m in members])
    return [m for m, w in zip(members, writers) if not w] + [m for m, w in zip(members, writers) if w]


def stop_set(stages, set_name: str, nodes) -> None:
    """Stops a set's servers one at a time, the writer last.

    Raises:
        DbaError: A member's server is not set up.
    """
    for node in writer_last(nodes, nodes.members(set_name)):
        stages.run(f"Stop mariadb on {node['name']}", _service_step(nodes.access(node), "stop", cat.MARIADB))


def check_sets(action: str, set_names: list, sets: dict, nodes) -> None:
    """Refuses a set command that a set's kind does not carry out yet, or
    that its kind's ``check_set_command`` refuses.

    Raises:
        NotOffered: A set's kind has no such command yet.
        DbaError: Refused; nothing was done.
    """
    for set_name in set_names:
        spec = as_dict(sets.get(set_name))
        kind = spec.get("kind")
        if engine_lib.handler(kind) is None or (action in _SET_HOOKS and hook(kind, _SET_HOOKS[action]) is None):
            raise NotOffered(f"`{action}` of a `{kind}` set is not available in this version yet.")
        refuse = hook(kind, HOOK_CHECK_SET)
        message = refuse(action, set_name, spec, nodes) if refuse is not None else None
        if message:
            raise DbaError(message)


def run_sets(stages, action: str, set_names: list, sets: dict, nodes, others: bool = False) -> list:
    """Carries out a set command on each set named, in their order - stopped
    in the reverse one - and, with ``others``, on the other components of
    every node: started after the sets, stopped before them. Answers what
    the kinds said worth a summary (a writer that moved).

    Args:
        stages (Stages): Where the stages run.
        action (str): ``start``, ``stop`` or ``restart``.
        set_names (list): The sets, as the design orders them.
        sets (dict): The design's sets, by name.
        nodes (Nodes): The deployment's nodes.
        others (bool): The whole deployment: its other components too.
    """
    def other_components():
        # every component that is no set's database server, in the node's order
        for node in nodes.nodes:
            access = nodes.access(node)
            for name in [c for c in components(node, action) if c != cat.MARIADB]:
                stages.run(f"{action.capitalize()} {name} on {node['name']}", _service_step(access, action, name))

    notes = []
    if others and action == "stop":
        other_components()
    for set_name in (reversed(set_names) if action == "stop" else set_names):
        spec = as_dict(sets.get(set_name))
        if action == "stop":
            stop_set(stages, set_name, nodes)
            continue
        note = hook(spec.get("kind"), _SET_HOOKS[action])(stages, set_name, spec, nodes)
        if note:
            notes.append(note)
    if others and action != "stop":
        other_components()
    return notes


# --- Members leaving and rebuilt -----------------------------------------------------


def removal_refusal(set_name: str, spec: dict, node: dict, nodes, removed=()) -> Optional[str]:
    """Why a member cannot be removed by deploy's ``remove_nodes``, with the
    nodes ``removed`` with it; None where its kind's module takes it out of
    the set (``remove_member``). Never the last members, never the writer
    (contract 7.1)."""
    if not [n for n in nodes.members(set_name) if n["name"] not in set(removed) | {node["name"]}]:
        return (f"Removing `{node['name']}` would leave `{set_name}` without members, and so without a writer. "
                "Add a member and switch over first, or delete the deployment.")
    kind = as_dict(spec).get("kind")
    if hook(kind, HOOK_REMOVE_MEMBER) is None:
        return (f"Removing a member of a `{kind}` set is not available in this version yet: `{node['name']}` "
                f"stays in `{set_name}`.")
    if may_be_writer(nodes.access(node)):
        return _writer_refusal(node, set_name, "remove it")
    return None


def removed_members(sets: dict, nodes, removed: list) -> list:
    """The members among the nodes a deploy deletes, each as ``(set name,
    spec, node)``; not those of a kind the engine does not run, on which
    nothing runs that could leave."""
    names = set(removed)
    found = []
    for set_name, spec in sets.items():
        if engine_lib.handler(as_dict(spec).get("kind")) is None:
            continue
        for node in nodes.members(set_name):
            if node["name"] in names:
                found.append((set_name, as_dict(spec), node))
    return found


def plan_removal(sets: dict, nodes, removed: list) -> tuple:
    """What removing nodes means for their sets: a ``leave`` change per
    member a kind takes out, and what blocks the deploy.

    Args:
        sets (dict): The design's sets, by name.
        nodes (Nodes): The nodes there are.
        removed (list): The names of the nodes the provisioner deletes.

    Returns:
        tuple: The ``leave`` changes and the ``blocked`` entries.
    """
    changes, blocked = [], []
    for set_name, spec, node in removed_members(sets, nodes, removed):
        refused = removal_refusal(set_name, spec, node, nodes, removed)
        if refused:
            blocked.append({"what": "member", "name": f"{node['name']}/{cat.MARIADB}", "message": refused})
        else:
            changes.append(engine_lib.change("leave", f"{node['name']}/{cat.MARIADB}", set_name,
                                             "Its node is removed: the member leaves the set first.", what="member"))
    return changes, blocked


def remove_members(stages, sets: dict, nodes, removed: list) -> None:
    """Takes the members among the removed nodes out of their sets, before
    the provisioner deletes the nodes.

    Raises:
        DbaError: A member cannot be removed; nothing is deleted.
    """
    for set_name, spec, node in removed_members(sets, nodes, removed):
        refused = removal_refusal(set_name, spec, node, nodes, removed)
        if refused:
            raise DbaError(refused)
        hook(spec.get("kind"), HOOK_REMOVE_MEMBER)(stages, set_name, spec, node, nodes)


def rebuild_check(sets: dict, node: dict, nodes, donor: Optional[str]):
    """Refuses a rebuild the node or its set does not allow; answers the
    kind's ``rebuild_member``.

    Raises:
        DbaError: The node hosts no member, or ``donor`` is no other member
            of its set.
        NotOffered: The kind has no ``rebuild_member`` yet.
    """
    set_name = node.get("set")
    if set_name is None or cat.MARIADB not in (node.get("components") or []):
        raise DbaError(f"`{node['name']}` hosts no database member, so there is nothing to rebuild.")
    kind = as_dict(sets.get(set_name)).get("kind")
    rebuild_member = hook(kind, HOOK_REBUILD_MEMBER)
    if rebuild_member is None:
        raise NotOffered(f"Rebuilding a member of a `{kind}` set is not available in this version yet.")
    others = [n["name"] for n in nodes.members(set_name) if n["name"] != node["name"]]
    if not others:
        raise DbaError(f"`{node['name']}` is the only member of `{set_name}`: there is no member to seed it from.")
    if donor is not None and donor not in others:
        raise DbaError(f"`donor` names another member of `{set_name}`: {', '.join(f'`{n}`' for n in others)}; "
                       f"`{donor}` is none of them.")
    return rebuild_member


def rebuild(stages, sets: dict, node: dict, nodes, donor: Optional[str]) -> None:
    """Wipes a member's data and seeds it again from ``donor`` - the kind
    chooses one without it - through its kind's ``rebuild_member``.

    Raises:
        DbaError: Refused (:func:`rebuild_check`), or the kind's rebuild failed.
        NotOffered: The kind has no ``rebuild_member`` yet.
    """
    rebuild_member = rebuild_check(sets, node, nodes, donor)
    set_name = node["set"]
    rebuild_member(stages, set_name, as_dict(sets.get(set_name)), node, nodes, donor)
