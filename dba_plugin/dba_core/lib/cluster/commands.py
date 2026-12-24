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

"""The node commands of ``dba.change_deployment`` (contract section 7.1,
analysis 15.2 item 5): ``start``, ``stop``, ``restart`` and ``kill`` of a
node or one of its components, ``rebuild`` of a member, and the engine's
part of removing a member by name (``deploy`` with ``remove_nodes``).

A node command acts on the components' services
(:meth:`NodeAccess.service`), never on the node itself: the VM or the node
container stays, and so does its address. A node's components start
database server first and stop it last; after ``start`` and ``restart`` the
engine waits until a server answers (:func:`.server.wait_ready`). ``kill``
ends a service without a clean shutdown (SIGKILL), to simulate a failure.

What depends on a set's kind goes through optional hooks of its module
(:func:`.engine.handler`), each with a default here, so that a kind's
module only adds what it does differently:

* ``check_node_command(action, set_name, node, nodes)`` -> a refusal
  message or None. Default: stopping or restarting the writer of a set
  that has other members is refused - switch over first.
* ``remove_member(stages, set_name, spec, node, nodes)`` - the member
  leaves its set before the provisioner deletes its node. Default: none,
  so removing a member is refused as not available yet for the kind.
* ``rebuild_member(stages, set_name, spec, node, nodes, donor)`` - wipes a
  member's data and seeds it again. Default: none, refused as not
  available yet for the kind.
"""

# cSpell:ignore MariaDB

from typing import Optional

from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.cluster import engine as engine_lib, node_sql, server
from dba_plugin.dba_core.lib.general import DbaError, NotOffered, as_dict
from dba_plugin.dba_core.lib.topology import catalogue as cat

ACTIONS = ("start", "stop", "restart", "kill")
HOOK_CHECK = "check_node_command"
HOOK_REMOVE_MEMBER = "remove_member"
HOOK_REBUILD_MEMBER = "rebuild_member"
# What each action leaves a component in, for a step to see whether it has
# anything to do.
_DONE = {"start": "running", "stop": "stopped"}


def hook(kind, name: str):
    """A kind module's optional hook; None where the kind has no module or
    the module not the hook."""
    module = engine_lib.handler(kind)
    return getattr(module, name, None) if module is not None else None


def components(node: dict, action: str, component: Optional[str] = None) -> list:
    """The components an action on a node touches, in the order it touches
    them: the database server first to start, last to stop.

    Raises:
        DbaError: The node does not host ``component``.
    """
    hosted = list(node.get("components") or [])
    if component is not None:
        if component not in hosted:
            raise DbaError(f"`{node['name']}` hosts no `{component}`. It hosts: "
                           + (", ".join(f"`{c}`" for c in hosted) or "nothing") + ".")
        return [component]
    first = sorted(hosted, key=lambda c: c != cat.MARIADB)
    return first if action in ("start", "restart") else list(reversed(first))


def _writer(access) -> Optional[bool]:
    """Whether a member is its set's writer; None where it cannot be read."""
    try:
        return node_sql.read_only(access) is False
    except (node_sql.SqlError, NodeUnreachable):
        return None


def default_check(action: str, set_name: str, node: dict, nodes) -> Optional[str]:
    """The refusal of a node command where the kind's module has none of
    its own: stopping or restarting the writer of a set with other members,
    which a switchover moves first. A set of one member can stop its writer:
    no other member could take over."""
    if action not in ("stop", "restart") or len(nodes.members(set_name)) < 2:
        return None
    if _writer(nodes.access(node)):
        return (f"`{node['name']}` is the writer of `{set_name}`: switch the writer over to another member first, "
                f"then {action} it.")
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
        state = access.service(component, "status")
        if state == "missing":
            raise DbaError(f"`{component}` is not set up on `{access.node['name']}`: deploy sets it up.")
        if action == "kill" and state != "running":
            return False
        if _DONE.get(action) == state:
            return False
        access.service(component, action)
        return True
    return step


def run(stages, action: str, node: dict, component: Optional[str], nodes) -> list:
    """Carries out a node command, a stage per component (and a stage
    waiting for a started server); answers the components it touched.

    Args:
        stages (Stages): Where the stages run.
        action (str): ``start``, ``stop``, ``restart`` or ``kill``.
        node (dict): The node.
        component (str): The one component; every one of the node's without.
        nodes (Nodes): The deployment's nodes.
    """
    if action not in ACTIONS:
        raise DbaError(f"A node command is one of {', '.join(ACTIONS)}, not {action!r}.")
    access = nodes.access(node)
    touched = components(node, action, component)
    verb = {"start": "Start", "stop": "Stop", "restart": "Restart", "kill": "Kill"}[action]
    for name in touched:
        stages.run(f"{verb} {name} on {node['name']}", _service_step(access, action, name))
        if name == cat.MARIADB and action in ("start", "restart"):
            stages.run(f"Wait until the server of {node['name']} answers",
                       lambda: server.wait_ready(access, stages.task))
    return touched


# --- Members leaving and rebuilt -----------------------------------------------------


def removal_refusal(set_name: str, spec: dict, node: dict, nodes) -> Optional[str]:
    """Why a member cannot be removed by deploy's ``remove_nodes``; None
    where its kind's module takes it out of the set (``remove_member``)."""
    if [n["name"] for n in nodes.members(set_name)] == [node["name"]]:
        return (f"`{node['name']}` is the only member and so the writer of `{set_name}`: removing it would leave the "
                "set without a writer. Add a member and switch over first, or delete the deployment.")
    kind = as_dict(spec).get("kind")
    if hook(kind, HOOK_REMOVE_MEMBER) is None:
        return (f"Removing a member of a `{kind}` set is not available in this version yet: `{node['name']}` "
                f"stays in `{set_name}`.")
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
        refused = removal_refusal(set_name, spec, node, nodes)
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
        refused = removal_refusal(set_name, spec, node, nodes)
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
