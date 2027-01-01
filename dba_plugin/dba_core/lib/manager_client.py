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

"""The users' side of a management node that drives its own deployment
(topology-manager-analysis.md, section 16.4).

On such a node the project file and the SSH key belong to a service
(:mod:`.manager_service`), out of reach of every user's shell. The dba calls a
user of the node makes for its deployment - named by its id - go to that
service over a Unix socket, which tells it who asks; everywhere else there
is no such socket, and nothing here does anything.

The protocol is a JSON object per line. The client sends ``call``, ``args``
and ``kind`` (person or agent). The service answers ``result`` or ``error``;
``ask``, a question for the user, which the client answers with ``answer``;
and for an action ``started`` with the task's ``kind`` and ``title``, then the
task's state (``task``) whenever it changed, until it ended. ``cancel`` asks
it to stop. A client that goes away leaves the action running.
"""

# cSpell:ignore MariaDB

import contextlib
import json
import os
import socket

from dba_plugin.dba_core.lib.general import DbaError

SOCKET = "/run/mariadb-dba-manager/manager.sock"
#: The longest line either side takes.
MOST_BYTES = 16 * 1024 * 1024
#: The service says something at least this often while a task runs.
HEARTBEAT_SECONDS = 20
_ANSWER_SECONDS = 600   # a status asks every node, and one that does not answer takes its time


class Line:
    """One end of a connection: JSON objects, one per line."""

    def __init__(self, sock):
        self._sock, self._file = sock, sock.makefile("rb")

    def send(self, message: dict) -> None:
        self._sock.sendall(json.dumps(message).encode("utf-8") + b"\n")

    def receive(self, most: int = MOST_BYTES):
        """The next object; None once the other side is gone.

        Raises:
            ValueError: What came is no object, or too long.
        """
        line = self._file.readline(most + 1)
        if not line:
            return None
        if len(line) > most or not line.endswith(b"\n"):
            raise ValueError("a line too long, or cut short")
        message = json.loads(line)
        if not isinstance(message, dict):
            raise ValueError("no object")
        return message

    def close(self) -> None:
        for end in (self._file, self._sock):
            try:
                end.close()
            except OSError:
                pass


def available() -> bool:
    """Whether this runs on a management node, as one of the Workbench's
    users, whom the socket lets in: the service itself, and root, work on the
    files directly."""
    return hasattr(os, "geteuid") and os.geteuid() != 0 and os.access(SOCKET, os.R_OK | os.W_OK)


def _open(call: str, args: dict, caller) -> Line:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(_ANSWER_SECONDS)
    try:
        sock.connect(SOCKET)
        line = Line(sock)
        line.send({"call": call, "args": {k: v for k, v in args.items() if v is not None},
                   "kind": getattr(caller, "kind", None) or "person"})
        return line
    except OSError as e:
        sock.close()
        raise DbaError(f"The service that manages this node's deployment does not answer: {e}") from e


def _next(line: Line) -> dict:
    try:
        message = line.receive()
    except (OSError, ValueError) as e:
        raise DbaError(f"The service that manages this node's deployment stopped answering: {e}") from e
    if message is None:
        raise DbaError("The service that manages this node's deployment ended the connection. What it had started "
                       "goes on: the deployment's status and history tell.")
    if "error" in message:
        raise DbaError(str(message["error"]))
    return message


def _call(call: str, args: dict, caller):
    line = _open(call, args, caller)
    try:
        return _next(line)["result"]
    finally:
        line.close()


def deployments(caller=None) -> list:
    """The records of the node's deployment, for one of its managers; none for anyone else."""
    return _call("list", {}, caller)


def get_deployment(args: dict, caller=None) -> dict:
    """``dba.get_deployment`` of the node's deployment.

    Raises:
        DbaError: Refused - only its managers may - or failed.
    """
    return _call("get_deployment", args, caller)


def run_action(args: dict, caller=None, ask=None, owner=None) -> dict:
    """``dba.run_action`` on the node's deployment: the service runs it, and
    a task here follows it, so that it is read and canceled as any other.

    Raises:
        DbaError: Refused, or not started.
    """
    from mysqlsh import task_manager

    from dba_plugin.dba_core.lib.operations import MAX_RUNNING_TASKS, TASK_TYPE

    try:   # one too many here is refused before the service starts anything
        task = task_manager.create(TASK_TYPE, "", "", owner, MAX_RUNNING_TASKS, {})
    except task_manager.TaskError as e:
        raise DbaError(str(e)) from e
    line, started = _open("run_action", args, caller), None
    try:
        while "started" not in (message := _next(line)):
            line.send({"answer": bool(ask is not None and ask(str(message.get("ask"))))})
        started = message["started"]
        task.kind, task.title = started["kind"], started["title"]
        task.start(lambda task: _follow(task, line))
    except BaseException as e:
        if started is not None:   # nobody follows it: it is not to go on unseen
            with contextlib.suppress(OSError):
                line.send({"cancel": True})
        line.close()
        if isinstance(e, (task_manager.TaskError, OSError)):
            raise DbaError(str(e)) from e
        raise
    return {"task_id": task.id, "status": task.status}


def _follow(task, line: Line):
    """Repeats in ``task`` what the service's task says, to its end."""
    from mysqlsh import task_manager

    task.set_canceller(lambda: line.send({"cancel": True}))
    seen = {"stages": []}
    try:
        while True:
            state = _next(line)["task"]
            _repeat(task, seen, state)
            seen = state
            if state["status"] in task_manager.FINISHED_STATES:
                break
    finally:
        task.set_canceller(None)
        line.close()
    if state["status"] == task_manager.CANCELLED:
        raise task_manager.TaskCancelled(state.get("error") or "The task was cancelled.")
    if state["status"] == task_manager.FAILED:
        raise DbaError(state.get("error") or "The action failed.")
    return state["result"]


def _repeat(task, before: dict, state: dict) -> None:
    from mysqlsh import task_manager

    messages = list(state.get("messages") or [])
    if state["status"] in (task_manager.FAILED, task_manager.CANCELLED):
        messages = messages[:-1]   # that it failed, or was cancelled, which this task says itself
    for message in messages:
        task.message(message["text"], message["level"])
    known = before["stages"]
    for index, stage in enumerate(state["stages"]):
        was = known[index]["status"] if index < len(known) else None
        if was is None:
            task.stage_started(stage["name"])
        if stage["status"] in task_manager.STAGE_END_STATES and was in (None, "running"):
            task.stage_finished(stage["name"], stage["seconds"], stage["status"])
    progress = state.get("progress")
    if progress and progress != before.get("progress"):
        task.progress(progress["current"], progress["total"], state.get("stage"))
