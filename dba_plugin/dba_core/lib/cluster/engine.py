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

"""The engine: what runs on a deployment's nodes once the provisioner made
them (topology-manager-analysis.md, section 4.3; contract sections 6, 7 and 9).

It is written only against the provisioner's nodes
(:class:`~dba_plugin.dba_core.lib.provider.Node`) and node access
(:class:`~dba_plugin.dba_core.lib.access.base.NodeAccess`), so containers,
VMs and the scripted access of the tests are the same to it.
:mod:`dba_plugin.dba_core.lib.deployments` drives it:

* :func:`plan` - what ``deploy`` would do on the nodes, the member and
  component changes of contract section 6.2, after the provisioner's;
* :func:`deploy` - the task's work after the provisioner's ``apply``:
  every database set brought to what the file asks for, in stages
  (:class:`Stages`), each safe to repeat - it compares what is there and
  completes it, so a deploy that failed or was cancelled is completed by
  the next;
* :func:`read` - the readings :func:`dba_plugin.dba_core.lib.topology.status.build`
  takes: each set's members and each component's state, read from the
  nodes;
* :func:`act` - a ``dba.change_deployment`` action on a set or a node
  (contract 7.1), in stages like deploy.

What a set of a kind needs is the kind's module (:func:`handler`): ``async``
is :mod:`.async_set`, ``galera`` :mod:`.galera_set`. A module has ``plan``,
``deploy`` and ``read``, and may have ``ACTIONS``, the actions it carries
out by name. A set whose kind has none is left alone, and the plan says so.

The writer is the one member with ``read_only`` off (analysis 4.3); the
engine reads roles from the nodes, never from a record.
"""

# cSpell:ignore MariaDB

import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.general import DbaError, NotOffered, as_dict
from dba_plugin.dba_core.lib.topology import catalogue as cat

try:  # the shell's task manager; tests run without it too
    from mysqlsh.task_manager import COMPLETED as _COMPLETED, SKIPPED as _SKIPPED
except ImportError:  # pragma: no cover
    _COMPLETED, _SKIPPED = "completed", "skipped"

SUCCEEDED = "succeeded"
SKIPPED = "skipped"
FAILED = "failed"


class Stages:
    """Runs a task's stages in order and keeps what each did, for the task
    and for the operation's history (contract section 6.4).

    A stage is a step answering whether it changed anything; one that found
    nothing to do ends ``skipped``.
    """

    def __init__(self, task):
        self.task = task
        self.records = []

    def run(self, name: str, step: Callable[[], object]):
        """Runs one stage; what the step answers.

        Raises:
            Exception: What the step raised; the stage is recorded ``failed``.
        """
        check = getattr(self.task, "check_cancelled", None)
        if check is not None:
            check()
        self.task.stage_started(name)
        started = time.monotonic()
        try:
            changed = step()
        except BaseException:
            self.records.append({"name": name, "status": FAILED, "seconds": round(time.monotonic() - started, 1)})
            raise
        seconds = round(time.monotonic() - started, 1)
        self.task.stage_finished(name, seconds, _COMPLETED if changed else _SKIPPED)
        self.records.append({"name": name, "status": SUCCEEDED if changed else SKIPPED, "seconds": seconds})
        return changed


class Nodes:
    """A deployment's nodes, each with its node access, opened once and
    closed with this.

    Args:
        nodes (list): The nodes, as the provisioner's ``nodes()`` answers them.
        access: ``access(node)`` -> :class:`NodeAccess`, the provisioner's.
    """

    def __init__(self, nodes: list, access: Callable):
        self.nodes = list(nodes)
        self._factory = access
        self._opened = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def node(self, name: str) -> dict:
        for node in self.nodes:
            if node["name"] == name:
                return node
        raise DbaError(f"The deployment has no node `{name}`.")

    def access(self, node):
        """The access to a node, given by itself or its name."""
        node = self.node(node) if isinstance(node, str) else node
        if node["name"] not in self._opened:
            self._opened[node["name"]] = self._factory(node)
        return self._opened[node["name"]]

    def without(self, names) -> "Nodes":
        """The same nodes but those named, sharing the access opened."""
        names = set(names)
        other = Nodes([n for n in self.nodes if n["name"] not in names], self._factory)
        other._opened = self._opened
        return other

    def members(self, set_name: str, component: str = cat.MARIADB) -> list:
        """The database members of a set: its nodes hosting ``mariadb`` (or
        ``component``), by group and index."""
        return sorted((n for n in self.nodes if n.get("set") == set_name and component in (n.get("components") or [])),
                      key=lambda n: (str(n.get("group")), n.get("index") or 0, n["name"]))

    def close(self) -> None:
        for access in self._opened.values():
            try:
                access.close()
            except Exception:  # noqa: BLE001 - closing must not hide what went before
                pass
        self._opened.clear()


@dataclass
class Outcome:
    """What a deploy or an action did on the nodes: its stages, the server
    ids it gave, by set and node, what it left alone on purpose, and an
    action's summary."""

    stages: list = field(default_factory=list)
    server_ids: dict = field(default_factory=dict)
    not_applied: list = field(default_factory=list)
    summary: str = ""


def _kinds():
    from dba_plugin.dba_core.lib.cluster import async_set, galera_set

    return {cat.KIND_ASYNC: async_set, cat.KIND_GALERA: galera_set}


def handler(kind):
    """The module that runs sets of a kind; None where this version has none."""
    return _kinds().get(kind)


def not_configured(set_name: str, kind) -> dict:
    """The ``not_applied`` entry of a set this version does not configure."""
    return {"what": "set", "name": set_name, "message": (
        f"Sets of the kind `{kind}` are not configured by this version yet: deploy makes their nodes, and "
        "nothing runs on them.")}


def change(op: str, name: str, set_name: Optional[str], reason: str, what: str = "component") -> dict:
    """A member or component change as the plan reports it (contract section 6.2)."""
    entry = {"op": op, "what": what, "name": name, "billed": False, "reason": reason}
    if set_name:
        entry["set"] = set_name
    return entry


def plan(sets: dict, nodes: Nodes, planned: list, removed=()) -> tuple:
    """What ``deploy`` would do on the nodes.

    Args:
        sets (dict): The design's sets, by name.
        nodes (Nodes): The nodes there are.
        planned (list): The nodes the provisioner's plan creates or makes
            again, each ``{"name", "group", "set", "components"}``.
        removed: The names of the nodes the provisioner's plan deletes:
            their members leave their sets.

    Returns:
        tuple: The changes (dicts as the plan reports them) and the
        ``not_applied`` entries.
    """
    changes, not_applied = [], []
    removed = set(removed)
    for node in nodes.nodes:
        if node["name"] in removed and node.get("set") and cat.MARIADB in (node.get("components") or []):
            changes.append(change("leave", f"{node['name']}/{cat.MARIADB}", node["set"],
                                  "Its node is removed; the set goes on without it.", what="member"))
    nodes = nodes.without(removed)
    for set_name, spec in sets.items():
        kind = as_dict(spec).get("kind")
        module = handler(kind)
        if module is None:
            not_applied.append(not_configured(set_name, kind))
            continue
        new = [n for n in planned if n.get("set") == set_name and cat.MARIADB in (n.get("components") or [])]
        found, skipped = module.plan(set_name, as_dict(spec), nodes, new)
        changes += found
        not_applied += skipped
    return changes, not_applied


def deploy(task, sets: dict, nodes: Nodes, remembered: Optional[dict] = None, remember=None) -> Outcome:
    """Brings every set to what the file asks for, in stages.

    Args:
        task: The task the work runs in.
        sets (dict): The design's sets, by name.
        nodes (Nodes): The deployment's nodes.
        remembered (dict): The server ids given before, by set and node:
            those of nodes that do not answer are kept.
        remember: Called with the server ids, by set and node, as soon as
            they are given - before a server is configured with one.

    Raises:
        DbaError: A stage failed; what was done stays done, and the next
            deploy completes it.
    """
    stages = Stages(task)
    outcome = Outcome(stages=stages.records)
    remembered = as_dict(remembered)
    for set_name, spec in sets.items():
        kind = as_dict(spec).get("kind")
        module = handler(kind)
        if module is None:
            outcome.not_applied.append(not_configured(set_name, kind))
            continue

        def keep(ids, set_name=set_name):
            outcome.server_ids[set_name] = dict(ids)
            if remember is not None:
                remember({**remembered, **outcome.server_ids})

        outcome.not_applied += module.deploy(stages, set_name, as_dict(spec), nodes,
                                             as_dict(remembered.get(set_name)), keep)
    return outcome


def writers(sets: dict, nodes: Nodes, names) -> list:
    """Which of the named nodes host a writer of a set, as its kind's module
    tells (an optional ``writers(set_name, nodes, names)``). Removing one is
    refused (contract 6.2)."""
    names = set(names)
    found = []
    for set_name, spec in sets.items():
        tell = getattr(handler(as_dict(spec).get("kind")), "writers", None)
        members = [n["name"] for n in nodes.members(set_name) if n["name"] in names]
        if tell is not None and members:
            found += tell(set_name, nodes, members)
    return found


def actions(kind) -> list:
    """The actions the engine carries out on sets of a kind."""
    return sorted(getattr(handler(kind), "ACTIONS", None) or {})


def act(task, action: str, set_name: str, spec: dict, nodes: Nodes, *, node: Optional[str] = None,
        options: Optional[dict] = None, confirm: Optional[str] = None) -> Outcome:
    """Carries out a ``dba.change_deployment`` action on a set, or on a node
    of it, in stages.

    Args:
        task: The task the work runs in.
        action (str): The action.
        set_name (str): The set.
        spec (dict): The set, as the design has it (``kind`` at least).
        nodes (Nodes): The deployment's nodes.
        node (str): The node, for an action on a node.
        options (dict): The action's options.
        confirm (str): A forced choice's confirmation.

    Raises:
        NotOffered: The set's kind has no such action.
        DbaError: Refused, or a stage failed.
    """
    kind = as_dict(spec).get("kind")
    step = (getattr(handler(kind), "ACTIONS", None) or {}).get(action)
    if step is None:
        raise NotOffered(f"`{action}` is not offered for sets of the kind `{kind}`.")
    stages = Stages(task)
    summary = step(stages, set_name, as_dict(spec), nodes, node=node, options=as_dict(options), confirm=confirm)
    return Outcome(stages=stages.records, summary=summary)


def component_state(access, component: str) -> str:
    """A component's state on a node; ``unknown`` where it cannot be read."""
    try:
        return access.service(component, "status")
    except DbaError:
        return "unknown"


def read(sets: dict, nodes: Nodes) -> dict:
    """What the nodes say: the readings of
    :func:`~dba_plugin.dba_core.lib.topology.status.build`. Never raises
    for a node that does not answer: its members are ``unreachable``.

    Args:
        sets (dict): The sets, by name, each with its ``kind`` at least.
        nodes (Nodes): The deployment's nodes.
    """
    def components_of(node):
        access = nodes.access(node)
        return {f"{node['name']}/{c}": component_state(access, c) for c in node.get("components") or []}

    components = {}
    for found in vendor_lib.parallel(*[lambda node=node: components_of(node) for node in nodes.nodes]):
        components.update(found)
    readings = {"sets": {}, "components": components, "findings": []}
    for set_name, spec in sets.items():
        kind = as_dict(spec).get("kind")
        module = handler(kind)
        if module is None:
            continue
        readings["sets"][set_name] = {"kind": kind, **module.read(set_name, nodes, components)}
    return readings
