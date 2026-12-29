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

"""Who may do what to a deployment
(dba_plugin/docs/topology-manager-contract.md, section 9.3).

Every topology and deployment tool call is checked once, by
:mod:`dba_plugin.dba_core.lib.deployments`, before any work starts, and so
is every vendor tool's create, update and delete, by
:mod:`dba_plugin.dba_core.lib.operations` (:func:`check_call`). The
check gets the caller - a person or an agent - the class of what is asked
(read, operate, change, provision, destroy), the labels of what it touches
and whether it creates or deletes billed objects, and decides: allow, refuse
with a message, or ask the user.

The policy is the host's to choose; :class:`DefaultPolicy` is the one this
plugin ships. It lets a developer's agents do everything a person can,
except creating or deleting billed objects unless the user allowed it, and
it has an agent's delete put to the user.
"""

# cSpell:ignore mysqlsh MariaDB

import functools
from collections.abc import Callable
from dataclasses import dataclass, field

from dba_plugin.dba_core.lib.general import BilledObjectError, DbaError

# The classes of what a call asks for, from reading to deleting.
CLASS_READ = "read"
CLASS_OPERATE = "operate"
CLASS_CHANGE = "change"
CLASS_PROVISION = "provision"
CLASS_DESTROY = "destroy"
CLASSES = (CLASS_READ, CLASS_OPERATE, CLASS_CHANGE, CLASS_PROVISION, CLASS_DESTROY)

PERSON = "person"
AGENT = "agent"

ALLOW = "allow"
REFUSE = "refuse"
ASK = "ask"


class PolicyRefusal(DbaError):
    """A call the policy refused, or one the user did not confirm."""


class BilledRefusal(PolicyRefusal, BilledObjectError):
    """A call an agent may not make because it creates or deletes billed
    objects; the MCP server adds how the user can allow it to every
    BilledObjectError."""


@dataclass(frozen=True)
class Caller:
    """Who makes a call.

    Attributes:
        kind: ``person`` (the shell, the editor) or ``agent`` (any other MCP client).
        user: The authenticated user, where the server has one.
        scopes: The scopes the server granted the user.
    """

    kind: str = PERSON
    user: str | None = None
    scopes: frozenset = field(default_factory=frozenset)


@dataclass(frozen=True)
class PolicyRequest:
    """What a call asks for.

    Attributes:
        billed: Whether it creates or deletes objects the vendor bills; or a
            function answering it, called only by a policy that needs to
            know, since answering may ask the vendor. A policy reads it as
            :attr:`is_billed`, never directly.
        subject: How a message names what the call does; the action or the
            tool without one.
        large: Whether it takes so much, such as a download's size, that an
            agent's is put to the user.
    """

    caller: Caller
    tool: str
    action: str | None
    action_class: str
    labels: dict = field(default_factory=dict)
    billed: bool | Callable[[], bool] = False
    subject: str | None = None
    large: bool = False

    @functools.cached_property
    def is_billed(self) -> bool:
        """Whether it creates or deletes billed objects, asked at most once."""
        return bool(self.billed() if callable(self.billed) else self.billed)


@dataclass(frozen=True)
class Decision:
    """allow, refuse (with ``message``) or ask (the user, with ``message``).
    ``billed`` says a refusal is about billed objects, which the user can
    allow."""

    outcome: str
    message: str | None = None
    billed: bool = False


class Policy:
    """Decides on a request; a host supplies its own."""

    def check(self, request: PolicyRequest) -> Decision:  # pragma: no cover - the interface
        raise NotImplementedError


class DefaultPolicy(Policy):
    """The policy of a developer's own machine.

    Args:
        allow_billed (bool): Whether the user allowed agents to create and
            delete billed objects.
    """

    def __init__(self, allow_billed: bool = False):
        self.allow_billed = allow_billed

    def check(self, request: PolicyRequest) -> Decision:
        if request.action_class not in CLASSES:
            return Decision(REFUSE, f"`{request.action_class}` is no action class.")
        if request.caller.kind != AGENT:
            return Decision(ALLOW)
        what = request.subject or f"`{request.action or request.tool}`"
        if request.action_class == CLASS_PROVISION and not self.allow_billed and request.is_billed:
            return Decision(
                REFUSE,
                f"{what} would create or delete objects the vendor bills, which an agent may not do: only "
                "objects that are pay-per-use at their smallest.",
                billed=True,
            )
        if request.large and request.action_class != CLASS_DESTROY:
            return Decision(ASK, f"An agent asks for the {what}. Allow it?")
        if request.action_class == CLASS_DESTROY:
            if request.subject:
                return Decision(ASK, f"An agent asks for the {request.subject}. Allow it?")
            labels = request.labels
            name = (f"`{labels['dba_topology']}/{labels['dba_target']}`"
                    if labels.get("dba_topology") and labels.get("dba_target") else "a deployment")
            return Decision(ASK, f"An agent asks to delete {name} and everything in it. Allow it?")
        return Decision(ALLOW)


class AskOnce:
    """``ask`` for the checks of one call that checks more than once (a
    deploy: before its plan, and with the plan's class): a question the user
    confirmed for an action class is not put again for that class, even
    where the second check words it otherwise (it sees other labels).

    Args:
        ask: ``ask(message) -> bool``, which puts a question to the user.
    """

    def __init__(self, ask):
        self.ask, self.confirmed = ask, set()

    def confirm(self, action_class: str, message: str) -> bool:
        """Whether the user confirms ``message`` for ``action_class``:
        asked the first time the class is asked about only."""
        if action_class not in self.confirmed:
            if not self.ask(message):
                return False
            self.confirmed.add(action_class)
        return True


def check_call(policy, caller, tool: str, action_class: str, action=None, *, labels=None, billed=False,
               subject=None, ask=None, large=False) -> None:
    """Checks a tool's call: :func:`enforce` with a person as the caller
    without one, and :class:`DefaultPolicy` without a policy.

    Raises:
        PolicyRefusal: The policy refused, or the user did not confirm.
        BilledRefusal: An agent asked to create or delete billed objects.
    """
    enforce(policy or DefaultPolicy(),
            PolicyRequest(caller or Caller(), tool, action, action_class, labels or {}, billed, subject, large), ask)


def enforce(policy: Policy, request: PolicyRequest, ask=None) -> None:
    """Checks a request, asking the user where the policy says so.

    Args:
        policy (Policy): The policy.
        request (PolicyRequest): The request.
        ask: ``ask(message) -> bool``, which puts a question to the user;
            None where nobody can be asked.

    Raises:
        PolicyRefusal: The policy refused, or the user did not confirm.
        BilledRefusal: An agent asked to create or delete billed objects.
    """
    decision = policy.check(request)
    if decision.outcome == ALLOW:
        return
    if decision.outcome == ASK:
        if ask is None:
            raise PolicyRefusal(f"{decision.message} This needs the user's confirmation, which cannot be "
                                "asked here. Nothing was done.")
        confirmed = (ask.confirm(request.action_class, decision.message) if isinstance(ask, AskOnce)
                     else ask(decision.message))
        if not confirmed:
            raise PolicyRefusal(f"{decision.message} The user did not confirm it, or the client cannot ask. "
                                "Nothing was done.")
        return
    message = decision.message or "The policy refused this call."
    raise BilledRefusal(message) if decision.billed else PolicyRefusal(message)
