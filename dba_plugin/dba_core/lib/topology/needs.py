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

"""What each action of ``dba.change_deployment`` and each detail of
``dba.get_deployment`` needs (dba_plugin/docs/topology-manager-contract.md,
sections 6 to 8): one table, :data:`NEEDS`, with ``dba.delete_deployment``
too, read by the options answer,
each set's ``actions`` in the status and the refusals of both tools, so
that none of them decides on its own what a target can do.

A row (:class:`Need`) says:

* ``target`` - what the target must offer: :data:`PROVISION` (the
  provisioner creates its nodes, so it is no service its vendor runs) and
  the provisioner's capabilities (``node_access``, ``firewalls``, ...,
  :meth:`NodeProvider.capabilities`);
* ``engine`` - what the engine needs for the set's kind: nothing,
  :data:`ENGINE_KIND` (a module for the kind, :func:`engine.handler`), or
  the name of a hook that module must have;
* ``file`` - it works only from the project file;
* ``deployed`` - the target must be deployed;
* ``policy`` - its policy class (``deploy`` goes up to ``provision`` where
  its plan creates or deletes billed objects);
* ``confirm`` - what ``confirm`` must name: :data:`CONFIRM_NODE`, the node
  it acts on;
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
from dba_plugin.dba_core.lib.provider import CAP_NODE_ACCESS
from dba_plugin.dba_core.lib.topology import catalogue as cat

ACTION = "action"
DETAIL = "detail"
TOOL = "tool"

# The provisioner creates the target's nodes: it is no service its vendor runs.
PROVISION = "provision"
NODE_ACCESS = CAP_NODE_ACCESS
# The engine has a module for the set's kind.
ENGINE_KIND = "kind"
# `confirm` names the node the action is about.
CONFIRM_NODE = "node"

# Target capabilities this version gives some targets and others with a
# later one (node access to VMs comes with SSH access): a target lacking one
# is refused as "not available yet", not as "not supported".
COMING = frozenset({NODE_ACCESS})

_DEPLOYMENT, _SET, _NODE, _COMPONENT = "deployment", "set", "node", "component"
_ON_NODES = frozenset({PROVISION, NODE_ACCESS})


@dataclass(frozen=True)
class Need:
    """One row of :data:`NEEDS`; see the module."""

    target: frozenset = frozenset()
    engine: Optional[str] = None
    file: bool = False
    deployed: bool = True
    policy: str = CLASS_READ
    confirm: Optional[str] = None
    scopes: tuple = ()


def _action(target, engine, policy, scopes=(), *, file=False, deployed=True, confirm=None) -> Need:
    return Need(frozenset(target), engine, file, deployed, policy, confirm, tuple(scopes))


def _detail(target, *, file=False, deployed=False, engine=None) -> Need:
    return Need(frozenset(target), engine, file, deployed, CLASS_READ, None, (_DEPLOYMENT,))


#                    target          engine             policy          scopes built
NEEDS = {
    (ACTION, "deploy"): _action({PROVISION}, None, CLASS_CHANGE, (_DEPLOYMENT,), file=True, deployed=False),
    (ACTION, "switchover"): _action(_ON_NODES, ENGINE_KIND, CLASS_OPERATE),
    (ACTION, "failover"): _action(_ON_NODES, ENGINE_KIND, CLASS_OPERATE),
    (ACTION, "recover"): _action(_ON_NODES, ENGINE_KIND, CLASS_OPERATE),
    (ACTION, "start"): _action(_ON_NODES, ENGINE_KIND, CLASS_OPERATE, (_NODE, _COMPONENT)),
    (ACTION, "stop"): _action(_ON_NODES, ENGINE_KIND, CLASS_OPERATE, (_NODE, _COMPONENT)),
    (ACTION, "restart"): _action(_ON_NODES, ENGINE_KIND, CLASS_OPERATE, (_NODE, _COMPONENT)),
    (ACTION, "kill"): _action(_ON_NODES, ENGINE_KIND, CLASS_OPERATE, (_NODE, _COMPONENT)),
    # it wipes a member's data: destroy (analysis 17.2), so an agent's is put to the user
    (ACTION, "rebuild"): _action(_ON_NODES, commands.HOOK_REBUILD_MEMBER, CLASS_DESTROY, (_NODE,),
                                 confirm=CONFIRM_NODE),
    (ACTION, "upgrade"): _action(_ON_NODES, ENGINE_KIND, CLASS_CHANGE, file=True),
    (ACTION, "backup"): _action(_ON_NODES, ENGINE_KIND, CLASS_OPERATE),
    (ACTION, "set_collection"): _action(_ON_NODES, None, CLASS_OPERATE),
    (DETAIL, "status"): _detail({PROVISION}),
    (DETAIL, "plan"): _detail({PROVISION}, file=True),
    (DETAIL, "resources"): _detail({PROVISION}),
    (DETAIL, "history"): _detail(()),
    (DETAIL, "logs"): _detail(_ON_NODES, deployed=True),
    (TOOL, "delete_deployment"): Need(frozenset({PROVISION}), None, False, True, CLASS_DESTROY, None, (_DEPLOYMENT,)),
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


def _has_engine(kind, hook) -> bool:
    if engine_lib.handler(kind) is None:
        return False
    return hook == ENGINE_KIND or commands.hook(kind, hook) is not None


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
    if not row.scopes:
        return Refusal(NOT_YET, "a later version brings it")
    if capabilities is not None:
        for capability in sorted(row.target - {PROVISION} - set(capabilities)):
            if capability in COMING:
                return Refusal(NOT_YET, f"it needs {capability.replace('_', ' ')} to the nodes, which a later "
                                        "version brings to this target")
            return Refusal(NOT_SUPPORTED, f"it needs {capability.replace('_', ' ')}, which its vendor lacks")
    if scope is not None and scope not in row.scopes:
        return Refusal(NOT_YET, f"this version carries it out for {_scopes(row.scopes)}, not for {_a(scope)}")
    if kind is not None and row.engine is not None and not _has_engine(kind, row.engine):
        return Refusal(NOT_YET, f"the engine does not do it for `{kind}` sets yet")
    return None


def _a(scope: str) -> str:
    return "the deployment" if scope == _DEPLOYMENT else f"a {scope}"


def _scopes(scopes) -> str:
    return " or ".join(map(_a, scopes))

