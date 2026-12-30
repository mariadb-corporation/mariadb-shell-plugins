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

"""What each action of ``dba.run_action`` and each detail of
``dba.get_deployment`` needs (dba_plugin/docs/topology-manager-contract.md,
sections 6 to 8): one table, :data:`NEEDS`, read by the options answer,
each set's ``actions`` in the status and the refusals of both tools, so
that none of them decides on its own what a target can do.

A row (:class:`Need`) says:

* ``target`` - what the target must offer: :data:`PROVISION` (the
  provisioner creates its nodes, so it is no service its vendor runs) and
  the provisioner's capabilities (``node_access``, ``firewalls``, ...,
  :meth:`NodeProvider.capabilities`);
* ``engine`` - what the engine needs for the set's kind: nothing,
  :data:`ENGINE_KIND` (a module for the kind, :func:`engine.handler`),
  :data:`ENGINE_ACTION` (the action among that module's ``ACTIONS``, which
  :func:`engine.act` runs), or the name of a hook that module must have;
* ``file`` - it works only from the project file;
* ``deployed`` - the target must be deployed;
* ``policy`` - its policy class (``deploy`` goes up to ``provision`` where
  its plan creates or deletes billed objects);
* ``confirm`` - what ``confirm`` must name: :data:`CONFIRM_NODE`, the node
  it acts on, or :data:`CONFIRM_DEPLOYMENT`, the deployment;
* ``component`` - the component it is about, which this version must set up
  on the target's vendor (:func:`catalogue.runs_on`);
* ``scopes`` - the scopes this version carries it out for; none where it
  does not yet.

What is refused comes in the contract's two kinds (section 11, item 7):
"not available in this version yet" - a later version brings it - and "not
supported by this target" - its target never will.
"""

# cSpell:ignore MariaDB

from dataclasses import dataclass
from typing import Optional

from dba_plugin.dba_core.lib.cluster import commands, engine as engine_lib
from dba_plugin.dba_core.lib.policy import CLASS_CHANGE, CLASS_DESTROY, CLASS_OPERATE, CLASS_READ
from dba_plugin.dba_core.lib.provider import CAP_CLIENT, CAP_NODE_ACCESS
from dba_plugin.dba_core.lib.topology import catalogue as cat

ACTION = "action"
DETAIL = "detail"

SCOPE_DEPLOYMENT = "deployment"
SCOPE_SET = "set"
SCOPE_NODE = "node"
SCOPE_COMPONENT = "component"

# The provisioner creates the target's nodes: it is no service its vendor runs.
PROVISION = "provision"
# The engine has a module for the set's kind.
ENGINE_KIND = "kind"
# The kind's module carries the action out (its ``ACTIONS``, engine.act).
ENGINE_ACTION = "action"
# `confirm` names the node the action is about.
CONFIRM_NODE = "node"
# `confirm` names the deployment, `<topology>/<target>`.
CONFIRM_DEPLOYMENT = "deployment"

# Target capabilities every target that hosts nodes gets once it can: a VM
# target has node access (SSH) where the provisioner knows the design's
# keys, so one lacking it - a record of an older version without them - is
# refused as "not available yet", not as "not supported".
COMING = frozenset({CAP_NODE_ACCESS, CAP_CLIENT})
# How a refusal names a capability the target lacks.
_CAPABILITY_TEXT = {CAP_NODE_ACCESS: "node access to the nodes",
                    CAP_CLIENT: "a client apart from the servers"}

_PROVISIONED = frozenset({PROVISION})
_ON_NODES = frozenset({PROVISION, CAP_NODE_ACCESS})
_BUILT = (SCOPE_DEPLOYMENT,)
_NODES = (SCOPE_NODE, SCOPE_COMPONENT)
_SETS = (SCOPE_SET,)
_EVERY = (SCOPE_DEPLOYMENT, SCOPE_SET, *_NODES)


@dataclass(frozen=True)
class Need:
    """One row of :data:`NEEDS`; see the module. ``file``, ``confirm`` and
    ``deployed`` are read for actions; a detail is built where it has a
    scope."""

    target: frozenset = frozenset()
    engine: Optional[str] = None
    policy: str = CLASS_READ
    scopes: tuple = ()
    file: bool = False
    confirm: Optional[str] = None
    deployed: bool = True
    component: Optional[str] = None


NEEDS = {
    (ACTION, "deploy"): Need(_PROVISIONED, None, CLASS_CHANGE, _BUILT, file=True, deployed=False),
    (ACTION, "switchover"): Need(_ON_NODES, ENGINE_ACTION, CLASS_OPERATE, _SETS),
    (ACTION, "failover"): Need(_ON_NODES, ENGINE_ACTION, CLASS_OPERATE, _SETS),
    (ACTION, "recover"): Need(_ON_NODES, ENGINE_ACTION, CLASS_OPERATE, _SETS),
    (ACTION, "start"): Need(_ON_NODES, ENGINE_KIND, CLASS_OPERATE, _EVERY),
    (ACTION, "stop"): Need(_ON_NODES, ENGINE_KIND, CLASS_OPERATE, _EVERY),
    (ACTION, "restart"): Need(_ON_NODES, ENGINE_KIND, CLASS_OPERATE, _EVERY),
    (ACTION, "kill"): Need(_ON_NODES, ENGINE_KIND, CLASS_OPERATE, _NODES),
    # it wipes a member's data: destroy (analysis 17.2), so an agent's is put to the user
    (ACTION, "rebuild"): Need(_ON_NODES, commands.HOOK_REBUILD_MEMBER, CLASS_DESTROY, (SCOPE_NODE,),
                              confirm=CONFIRM_NODE),
    (ACTION, "upgrade"): Need(_ON_NODES, commands.HOOK_UPGRADE_SET, CLASS_CHANGE, (SCOPE_DEPLOYMENT, SCOPE_SET),
                              file=True),
    (ACTION, "benchmark"): Need(_ON_NODES | {CAP_CLIENT}, commands.HOOK_CLIENT_TARGETS, CLASS_CHANGE,
                                _SETS),
    (ACTION, "backup"): Need(_ON_NODES | {CAP_CLIENT}, commands.HOOK_CLIENT_TARGETS, CLASS_OPERATE, _SETS),
    # with `replace` it drops what the set holds of the dump: destroy, for that run (deployments._restore)
    (ACTION, "restore"): Need(_ON_NODES | {CAP_CLIENT}, commands.HOOK_CLIENT_TARGETS, CLASS_CHANGE, _SETS),
    (ACTION, "set_collection"): Need(_ON_NODES, None, CLASS_OPERATE, (SCOPE_DEPLOYMENT, SCOPE_SET, SCOPE_NODE),
                                     component=cat.AGENT),
    (ACTION, "delete"): Need(_PROVISIONED, None, CLASS_DESTROY, _BUILT, confirm=CONFIRM_DEPLOYMENT),
    (DETAIL, "status"): Need(_PROVISIONED, scopes=_BUILT),
    (DETAIL, "plan"): Need(_PROVISIONED, scopes=_BUILT, file=True),
    (DETAIL, "resources"): Need(_PROVISIONED, scopes=_BUILT),
    (DETAIL, "history"): Need(scopes=_BUILT),
    (DETAIL, "logs"): Need(_ON_NODES, scopes=_BUILT),
}

NOT_YET = "not_yet"
NOT_SUPPORTED = "not_supported"


@dataclass(frozen=True)
class Refusal:
    """Why something is not offered: ``kind`` is :data:`NOT_YET` or
    :data:`NOT_SUPPORTED`, ``reason`` a sentence part saying why."""

    kind: str
    reason: str

    @property
    def text(self) -> str:
        return ("it is not available in this version yet" if self.kind == NOT_YET
                else "this target does not support it") + f": {self.reason}"


def need(name: str, what: str = ACTION) -> Need:
    return NEEDS[(what, name)]


def _has_engine(kind, engine: str, name: str) -> bool:
    if engine == ENGINE_KIND:
        return engine_lib.handler(kind) is not None
    if engine == ENGINE_ACTION:
        return name in engine_lib.actions(kind)
    return commands.hook(kind, engine) is not None


def refusal(name: str, what: str = ACTION, *, vendor=None, kind=None, capabilities=None,
            scope=None) -> Optional[Refusal]:
    """Why an action or a detail is not offered; None where it is.

    Only what is given is judged: without ``vendor`` the target, without
    ``capabilities`` the provisioner's capabilities, without ``kind`` the
    engine and without ``scope`` the scope are taken to be there.

    Args:
        name (str): The action or detail.
        what (str): :data:`ACTION` or :data:`DETAIL`.
        vendor (str): The target's vendor.
        kind (str): The kind of the set it acts on.
        capabilities: What the target's provisioner offers.
        scope (str): The scope it acts on.
    """
    row = need(name, what)
    if vendor is not None and PROVISION in row.target and not cat.can_provision(vendor):
        if cat.is_managed(vendor):
            return Refusal(NOT_SUPPORTED, "it is a service its vendor runs; read and change it there, in the "
                                          "vendor's console or with the dba vendor tools")
        return Refusal(NOT_SUPPORTED, f"its nodes are not made by this plugin on `{vendor}`")
    if vendor is not None and row.component is not None and not cat.runs_on(row.component, vendor):
        return Refusal(NOT_YET, f"a later version sets the `{row.component}` up on this target")
    if not row.scopes:
        return Refusal(NOT_YET, "a later version brings it")
    if capabilities is not None:
        for capability in sorted(row.target - {PROVISION} - set(capabilities)):
            text = _CAPABILITY_TEXT.get(capability, capability.replace("_", " "))
            if capability in COMING:
                return Refusal(NOT_YET, f"it needs {text}, which a later version brings to this target")
            return Refusal(NOT_SUPPORTED, f"it needs {text}, which its vendor lacks")
    if scope is not None and scope not in row.scopes:
        return Refusal(NOT_YET, f"this version carries it out for {scope_text(row.scopes)}, not for "
                                f"{scope_text((scope,))}")
    if kind is not None and row.engine is not None and not _has_engine(kind, row.engine, name):
        return Refusal(NOT_YET, f"the engine does not do it for `{kind}` sets yet")
    return None


def scope_text(scopes) -> str:
    """Scopes as a message names them: the deployment or a set or ..."""
    return " or ".join("the deployment" if scope == SCOPE_DEPLOYMENT else f"a {scope}" for scope in scopes)
