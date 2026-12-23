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

"""Scripted node access for tests (dba_plugin/docs/topology-manager-contract.md,
section 9.1).

A test lists the calls it expects, in order, each with the arguments it
must have and its answer, or the error it raises::

    access = FakeAccess()
    access.expect("run", argv=["systemctl", "is-active", "mariadb"], answer=Result(0, b"active\\n"))
    access.expect("put_file", path="/etc/mysql/conf.d/dba.cnf", owner="root")
    access.expect("run", raises=NodeUnreachable("gone"))
    ...                     # the code under test
    access.assert_done()

Only the arguments an expectation names are compared, each to its value or
by a predicate taking the value. A call that was not expected raises
:class:`UnexpectedCall` and is remembered, so :meth:`FakeAccess.assert_done`
fails the test even where the code under test caught the error.

For what code polls until it changes, :meth:`FakeAccess.stub` gives a
standing answer: any matching call the next scripted one does not take gets
it, however often, and :meth:`FakeAccess.assert_done` does not ask for it.
A test that probes several nodes gives each node its own access: the order
of one node's calls is fixed, that across nodes running side by side is not.
:class:`FakeNodes` holds one per node, by name, and hands them out as a
provisioner's ``access(node)`` does::

    nodes = FakeNodes([fake_node("shop-local-db-1", group="db", index=1, set="main")])
    nodes["shop-local-db-1"].expect("service", component="mariadb", action="status", answer="running")
    ...                     # the code under test, given nodes.nodes and nodes.access
    nodes.assert_done()
"""

# cSpell:ignore MariaDB

import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from dba_plugin.dba_core.lib.access.base import CAPABILITIES, NodeAccess, Result
from dba_plugin.dba_core.lib.provider import Node

METHODS = ("run", "run_offline", "put_file", "get_file", "service", "logs", "define_service")


class UnexpectedCall(AssertionError):
    """A call the test did not script, or one with other arguments."""


@dataclass
class Expected:
    """One scripted call: the method, the arguments it must have, and its answer.

    ``answer`` may be a callable taking the call's arguments, for an answer
    that depends on them.
    """

    method: str
    match: dict = field(default_factory=dict)
    answer: Any = None
    raises: Optional[BaseException] = None

    def mismatches(self, method: str, call: dict) -> list:
        if method != self.method:
            return [f"the method is {method}"]
        wrong = []
        for key, wanted in self.match.items():
            value = call.get(key)
            if not (wanted(value) if callable(wanted) else value == wanted):
                wrong.append(f"{key} is {value!r}")
        return wrong

    def __str__(self):
        return f"{self.method}({', '.join(f'{k}={v!r}' for k, v in self.match.items())})"


def fake_node(name: str, *, group: Optional[str] = None, index: Optional[int] = None, set: Optional[str] = None,
              components=None, private_address: Optional[str] = None, state: str = "ready") -> Node:
    """A node as a provisioner's ``nodes()`` answers it.

    Args:
        name (str): Its name.
        group (str): Its group.
        index (int): Its index in the group.
        set (str): Its database set.
        components (list): What it hosts; ``mariadb`` where it has a set.
        private_address (str): Its private address.
        state (str): Its state at the vendor.
    """
    components = list(components if components is not None else (["mariadb"] if set else []))
    return Node(name=name, id=name, group=group, index=index, set=set, components=components,
                private_address=private_address, public_address=None, state=state, labels={})


def _node(name: str) -> Node:
    return fake_node(name)


class FakeAccess(NodeAccess):
    """Node access answering what a test scripted, in order.

    Args:
        node (dict): The node; a ready one named ``node-1`` without one.
        capabilities: What it offers besides ``run``; everything without one.

    Attributes:
        calls (list): Every call made, as ``(method, arguments)``.
        closed (bool): Whether :meth:`close` was called.
    """

    def __init__(self, node: Optional[dict] = None, *, capabilities=CAPABILITIES):
        super().__init__(node or _node("node-1"))
        self.capabilities = frozenset(capabilities)
        self.calls = []
        self.closed = False
        self._expected = deque()
        self._stubs = []
        self._unexpected = []
        self._lock = threading.Lock()

    def expect(self, method: str, *, answer: Any = None, raises: Optional[BaseException] = None,
               **match) -> "FakeAccess":
        """Scripts the next call.

        Args:
            method (str): One of :data:`METHODS`.
            answer: What it answers: for ``run`` a :class:`Result`, an exit
                code, or the stdout (bytes or str) of one that succeeded;
                bytes or str for ``get_file``; str for ``service`` and
                ``logs``; a bool for ``define_service``. Or a callable
                taking the call's arguments.
            raises (BaseException): Raised in place of an answer.
            **match: The arguments the call must have, each a value or a
                predicate taking the value.

        Returns:
            The access, so that expectations can be chained.
        """
        self._expected.append(_expected(method, match, answer, raises))
        return self

    def stub(self, method: str, *, answer: Any = None, raises: Optional[BaseException] = None,
             **match) -> "FakeAccess":
        """Answers every matching call the next scripted one does not take,
        however often, as :meth:`expect` describes; not asked for by
        :meth:`assert_done`. A later stub is tried first."""
        self._stubs.insert(0, _expected(method, match, answer, raises))
        return self

    def assert_done(self) -> None:
        """Fails unless every scripted call was made and no other."""
        problems = list(self._unexpected)
        if self._expected:
            problems.append("not called: " + ", ".join(map(str, self._expected)))
        if problems:
            raise AssertionError("; ".join(problems))

    def close(self) -> None:
        self.closed = True

    # --- The calls ------------------------------------------------------------------

    def _take(self, method: str, call: dict, coerce: Callable) -> Any:
        with self._lock:
            self.calls.append((method, call))
            taken = self._match(method, call)
        if taken.raises is not None:
            raise taken.raises
        return coerce(taken.answer(call) if callable(taken.answer) else taken.answer)

    def _match(self, method: str, call: dict) -> Expected:
        """The scripted call or stub that takes a call; records and raises
        :class:`UnexpectedCall` where none does."""
        wrong = self._expected[0].mismatches(method, call) if self._expected else None
        if wrong == []:
            return self._expected.popleft()
        stub = next((stub for stub in self._stubs if not stub.mismatches(method, call)), None)
        if stub:
            return stub
        if wrong is None:
            message = f"unexpected {method}({_args(call)}): nothing more is scripted"
        else:
            message = f"expected {self._expected[0]}, but {', '.join(wrong)}"
        self._unexpected.append(message)
        raise UnexpectedCall(message)

    def _run(self, argv, *, stdin, env, timeout, component, as_root) -> Result:
        return self._take("run", {"argv": argv, "stdin": stdin, "env": env, "timeout": timeout,
                                  "component": component, "as_root": as_root}, _result)

    def _run_offline(self, component, argv, *, stdin, env, timeout, as_root) -> Result:
        return self._take("run_offline", {"component": component, "argv": argv, "stdin": stdin, "env": env,
                                          "timeout": timeout, "as_root": as_root}, _result)

    def _put_file(self, path, data, *, mode, owner, component, exclusive) -> None:
        self._take("put_file", {"path": path, "data": data, "mode": mode, "owner": owner,
                                "component": component, "exclusive": exclusive}, lambda answer: None)

    def _get_file(self, path, *, component) -> bytes:
        return self._take("get_file", {"path": path, "component": component}, _bytes)

    def _service(self, component, action) -> str:
        return self._take("service", {"component": component, "action": action}, _text)

    def _logs(self, component, *, lines) -> str:
        return self._take("logs", {"component": component, "lines": lines}, _text)

    def _define_service(self, component, argv, *, user) -> bool:
        return self._take("define_service", {"component": component, "argv": argv, "user": user}, bool)


class FakeNodes:
    """A :class:`FakeAccess` per node, by the node's name.

    Args:
        nodes (list): The nodes, as :func:`fake_node` makes them, or their names.

    Attributes:
        nodes (list): The nodes, as a provisioner's ``nodes()`` answers them.
    """

    def __init__(self, nodes):
        self.nodes = [node if isinstance(node, dict) else fake_node(node) for node in nodes]
        self._by_name = {node["name"]: FakeAccess(node) for node in self.nodes}

    def __getitem__(self, name: str) -> FakeAccess:
        return self._by_name[name]

    def access(self, node: dict) -> FakeAccess:
        """The node's access, as a provisioner's ``access(node)`` answers it."""
        return self._by_name[node["name"]]

    def stub(self, method: str, **kwargs) -> "FakeNodes":
        """A standing answer on every node (:meth:`FakeAccess.stub`)."""
        for access in self._by_name.values():
            access.stub(method, **kwargs)
        return self

    def assert_done(self) -> None:
        """Fails unless every node's scripted calls were made and no other."""
        problems = []
        for name, access in self._by_name.items():
            try:
                access.assert_done()
            except AssertionError as e:
                problems.append(f"{name}: {e}")
        if problems:
            raise AssertionError("; ".join(problems))


def _expected(method: str, match: dict, answer, raises) -> Expected:
    if method not in METHODS:
        raise ValueError(f"{method!r} is not one of {', '.join(METHODS)}")
    return Expected(method, match, answer, raises)


def _args(call: dict) -> str:
    return ", ".join(f"{key}={value!r}" for key, value in call.items() if value is not None)


def _result(answer) -> Result:
    if answer is None:
        return Result(0)
    if isinstance(answer, Result):
        return answer
    if isinstance(answer, int):
        return Result(answer)
    return Result(0, _bytes(answer))


def _bytes(answer) -> bytes:
    if answer is None:
        return b""
    return answer.encode() if isinstance(answer, str) else answer


def _text(answer) -> str:
    return "" if answer is None else str(answer)
