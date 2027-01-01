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

"""The service with which a management node drives its own deployment
(topology-manager-analysis.md, section 16.4).

It runs as root on the node the Workbench is on, set up by a deploy
(:mod:`.cluster.management`), and holds what the node's users must not: the
SSH key that logs in to every node, and the deployment's project file. They
ask it over a Unix socket (:mod:`.manager_client`); the kernel says which
account asks, and Keycloak, asked at every call, whether that user is one
of the deployment's managers now.

It runs the library's own calls, with three things in place of what a user's
machine has: the nodes as the last deploy listed them, since no vendor API
key is here (:class:`ListedVendor`); this node's key, straight to the
nodes' private addresses (:class:`ListedProvider`); and a policy that refuses
what creates or deletes nodes (:class:`NodePolicy`).
"""

# cSpell:ignore MariaDB PEERCRED mysqlsh

import collections
import dataclasses
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta

from dba_plugin.dba_core.lib import manager_client, policy as policy_lib, provider as provider_lib
from dba_plugin.dba_core.lib import store as store_lib
from dba_plugin.dba_core.lib.general import DbaError

HOME = "/var/lib/mariadb-dba-manager"
PUBLIC_KEY = f"{HOME}/.ssh/id_ed25519.pub"
#: The deployment's nodes, and what a deploy compares to know whether all this is current.
NODES = f"{HOME}/nodes.json"
RECORDS = f"{HOME}/{store_lib.RECORDS_FILE}"
#: What a restart of this node left to do (restart_node).
LEFT = f"{HOME}/restart.json"
#: Which restart window the service ran update_os in last (Window).
WINDOW = f"{HOME}/window"
_WINDOW_SECONDS = 3600   # how long after its start a window still begins
IS_MANAGER = "/opt/mariadb-shell-workbench/deploy/Debian/is-manager.py"
#: The group of the Workbench's users, who alone reach the socket.
GROUP = "workbench"

_MOST_CONNECTIONS = 256
_MOST_OF_A_USER = 24   # more than the tasks one may have running (operations.MAX_RUNNING_TASKS)
_MOST_REQUEST_BYTES = 256 * 1024
_REQUEST_SECONDS = 30
_ASK_SECONDS = 600
_IS_MANAGER_SECONDS = 60

#: What a user may say of a call; the rest, such as a path, is the service's.
_ARGS = {
    "get_deployment": {"deployment_id", "detail", "component", "lines", "limit", "before"},
    "run_action": {"action", "deployment_id", "set_name", "node", "component", "options", "confirm"},
}
_DETAILS = ("status", "history", "logs")


class NodePolicy(policy_lib.DefaultPolicy):
    """What a management node may do: everything on the nodes there are, and
    nothing that takes the vendor's key or the user's packages."""

    REFUSED = ("deploy", "delete", "upgrade")

    def check(self, request):
        if request.action in self.REFUSED:
            return policy_lib.Decision(policy_lib.REFUSE, (
                f"`{request.action}` is not for the management node, which has neither the vendor's API key nor the "
                "packages: run it where the project file is kept."))
        return super().check(request)


class ListedVendor:
    """A deployment's vendor where nobody holds its API key: its name, and
    the nodes the last deploy listed."""

    def __init__(self, name: str, nodes: list):
        self.name, self.nodes = name, nodes
        self.display_name = name

    def node_provider(self, vendor, deployment_id, login):
        return ListedProvider(vendor, deployment_id, login)

    def close(self) -> None:
        """There is nothing open."""


class ListedProvider(provider_lib.NodeProvider):
    """The provisioner over listed nodes: it reaches them, and makes none."""

    def __init__(self, vendor, deployment_id: str, login):
        with open(PUBLIC_KEY, encoding="utf-8") as f:
            key = f.read().strip()
        super().__init__(vendor, deployment_id, dataclasses.replace(login, public_keys=(key,), jump=None))

    def capabilities(self) -> frozenset:
        return frozenset({provider_lib.CAP_NODE_ACCESS, provider_lib.CAP_OS})

    def own_node(self):
        here = subprocess.run(["hostname", "-I"], capture_output=True, check=False, timeout=30).stdout.decode().split()
        return next((node["name"] for node in self.vendor.nodes
                     if str(node.get("private_address") or "").partition("/")[0] in here), None)

    def login_user(self) -> str:
        return provider_lib.ADMIN_USER

    def nodes(self) -> list:
        return [provider_lib.Node(**{**node, "state": "ready", "labels": {}}) for node in self.vendor.nodes]

    def access(self, node, **kwargs):
        # over the private network they share, also where others come through a gateway: this node is the gateway
        return super().access({**node, "public_address": None}, **kwargs)


class NodeContext:
    """What takes the place of a vendor API key's context (deployments._open_vendor)."""

    def open_vendor(self, deployment) -> ListedVendor:
        with open(NODES, encoding="utf-8") as f:
            return ListedVendor(deployment.vendor, json.load(f)["nodes"])


def listed(nodes: list) -> list:
    """The nodes as the service keeps them: without what changes by itself, or is of use to a vendor only."""
    return [{key: value for key, value in node.items() if key not in ("state", "labels")} for node in nodes]


def restart_node(access, entry: dict, left: dict) -> None:
    """Has this node restart, or this service, as the last step of an
    update_os, and keeps what is ``left`` to do then (:func:`finish_restart`).

    Raises:
        DbaError: It could not be told to; nothing is kept.
    """
    from dba_plugin.dba_core.lib.cluster import update_os

    try:
        with access:
            left = {**left, "running": update_os.running(access)}
            with open(os.open(LEFT, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(left, f)
            update_os.leave(access, entry)
    except BaseException:
        if os.path.exists(LEFT):
            os.remove(LEFT)
        raise


def finish_restart(store, context) -> None:
    """Ends the operation whose last step restarted this node, where there is one."""
    from dba_plugin.dba_core.lib import deployments

    try:
        with open(LEFT, encoding="utf-8") as f:
            left = json.load(f)
    except FileNotFoundError:
        return
    os.remove(LEFT)   # first: one that cannot be finished is not tried at every start
    try:
        deployments.finish_update_os(left, store, context)
        _log("the operation that restarted this node is finished")
    except Exception as e:  # noqa: BLE001 - its lock runs out by itself
        _log(f"the operation that restarted this node could not be finished: {e!r}")


class Window:
    """Runs update_os in the target's ``restart_window``, once in each: a
    node that still asks for a reboot after its own is not rebooted again
    before the next one."""

    def __init__(self, store, context):
        self.store, self.context = store, context

    @staticmethod
    def begun(window, now: datetime):
        """When the window began that ``now`` is in the first hour of, as a text; None outside of it."""
        from dba_plugin.dba_core.lib.topology import catalogue as cat

        day, _, clock = str(window or "").partition(" ")
        if day not in cat.WINDOW_DAYS:
            return None
        hour, minute = map(int, clock.split(":"))
        start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        start -= timedelta(days=(now.weekday() - cat.WINDOW_DAYS.index(day)) % 7)
        return start.isoformat() if 0 <= (now - start).total_seconds() < _WINDOW_SECONDS else None

    def turn(self, now: datetime) -> None:
        """Starts update_os where a window began and has not had it. What
        refuses it, such as another operation, is tried again at the next
        turn."""
        from dba_plugin.dba_core.lib import deployments
        from dba_plugin.dba_core.lib.cluster import update_os
        from dba_plugin.dba_core.lib.topology import document as doc_lib

        for record in self.store.list_records():
            document = doc_lib.load(record["topology_path"])
            window = self.begun(document["targets"][record["target"]].get("restart_window"), now)
            if window is None or window == self._last():
                continue
            try:
                deployments.run_action("update_os", record["topology_path"], record["target"], store=self.store,
                                       caller=policy_lib.Caller(kind=policy_lib.PERSON, user="restart_window"),
                                       policy=NodePolicy(), context=self.context, owner=("manager", "restart_window"))
                _log("the restart window began: update_os runs")
            except update_os.NothingDue:
                _log("the restart window began: nothing is due")
            with open(WINDOW, "w", encoding="utf-8") as f:
                f.write(window)

    @staticmethod
    def _last() -> str:
        try:
            with open(WINDOW, encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def run(self) -> None:
        """Looks every minute, as long as the service runs."""
        while True:
            try:
                self.turn(datetime.now())
            except Exception as e:  # noqa: BLE001 - the next turn tries again
                _log(f"update_os did not start in its window: {e}")
            time.sleep(60)


def is_manager(user: str) -> bool:
    """Whether Keycloak has a user among the managers now.

    Raises:
        DbaError: It could not be asked, which is no yes.
    """
    try:
        done = subprocess.run([IS_MANAGER, user], timeout=_IS_MANAGER_SECONDS, capture_output=True, check=False,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise DbaError(f"Whether `{user}` manages this deployment could not be told: {e}") from e
    if done.returncode not in (0, 1):
        _log(f"{user}: {done.stderr.decode('utf-8', 'replace').strip()}")
        raise DbaError(f"Whether `{user}` manages this deployment could not be told: the login does not answer.")
    return done.returncode == 0


def peer(sock) -> str:
    """The account at the other end of a connection, as the kernel knows it.

    Raises:
        KeyError: It has no name.
    """
    import pwd   # not on Windows, where the library is loaded too

    size = struct.calcsize("3i")
    _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
    return pwd.getpwuid(uid).pw_name


def _log(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


class Service:
    """Answers the node's users.

    Args:
        records (str): The records file.
        is_manager: ``is_manager(user)``; tests give another.
        peer: ``peer(sock)``, likewise.
    """

    def __init__(self, records: str = RECORDS, is_manager=is_manager, peer=peer):
        self.store = store_lib.FileStore(records)
        self.context = NodeContext()
        self.policy = NodePolicy()
        self._is_manager, self._peer = is_manager, peer
        self._free = threading.BoundedSemaphore(_MOST_CONNECTIONS)
        self._open, self._open_lock = collections.Counter(), threading.Lock()   # connections by user

    def serve(self, listener) -> None:
        """Answers connections, each on a thread of its own, until the listener is closed."""
        while True:
            try:
                sock, _ = listener.accept()
            except OSError:
                if listener.fileno() == -1:
                    return
                raise
            if not self._free.acquire(blocking=False):
                sock.close()
                continue
            threading.Thread(target=self._connection, args=(sock,), daemon=True).start()

    def _connection(self, sock) -> None:
        line, user = manager_client.Line(sock), None
        try:
            sock.settimeout(_REQUEST_SECONDS)
            user = self._peer(sock)
            with self._open_lock:   # so that nobody keeps the managers out
                self._open[user] += 1
                if self._open[user] > _MOST_OF_A_USER:
                    return
            request = line.receive(_MOST_REQUEST_BYTES)
            if request is not None:
                self._answer(sock, line, user, request)
        except (OSError, ValueError, KeyError) as e:
            _log(f"a connection ended: {e!r}")
        finally:
            line.close()
            if user is not None:
                with self._open_lock:
                    self._open[user] -= 1
            self._free.release()

    def _answer(self, sock, line, user: str, request: dict) -> None:
        try:
            call, args = request.get("call"), request.get("args")
            if call == "list":
                line.send({"result": self._list() if self._is_manager(user) else []})
                return
            allowed = _ARGS.get(call) if isinstance(call, str) else None
            if allowed is None or not isinstance(args, dict) or set(args) - allowed:
                raise DbaError("The management node does not take this call.")
            if not self._is_manager(user):
                raise DbaError(f"`{user}` is none of this deployment's managers, whom its project file names under "
                               "`managers` of the component `workbench`.")
            kind = policy_lib.PERSON if request.get("kind") == policy_lib.PERSON else policy_lib.AGENT
            caller = policy_lib.Caller(kind=kind, user=user)
            if call == "run_action":
                self._run(sock, line, caller, args)
            else:
                line.send({"result": self._get(caller, args)})
        except DbaError as e:
            line.send({"error": str(e)})
        except (OSError, ValueError):
            raise
        except Exception as e:  # noqa: BLE001 - told to the user, and in full in the log
            _log(f"{user}: {request.get('call')}: {e!r}")
            line.send({"error": f"The management node could not do it: {e}"})

    def _list(self) -> list:
        return [{key: record.get(key) for key in ("deployment_id", "topology", "target", "vendor", "project",
                                                  "design_revision", "created")}
                for record in self.store.list_records()]

    def _place(self, args: dict) -> dict:
        """The deployment a call names, as its project file and target."""
        from dba_plugin.dba_core.lib import deployments

        record = deployments.record_by_id(self.store, args.pop("deployment_id", None))
        if record is None:
            raise DbaError("The management node drives its own deployment only.")
        return {"topology_path": record["topology_path"], "target": record["target"]}

    def _get(self, caller, args: dict) -> dict:
        from dba_plugin.dba_core.lib import deployments

        args = dict(args)
        if (args.get("detail") or "status") not in _DETAILS:
            raise DbaError(f"The management node answers {', '.join(f'`{d}`' for d in _DETAILS)}; read the "
                           f"`{args['detail']}` where the project file is kept.")
        return _offered(deployments.get_deployment(**self._place(args), **args, caller=caller, policy=self.policy,
                                                   store=self.store, context=self.context))

    def _run(self, sock, line, caller, args: dict) -> None:
        from mysqlsh import task_manager

        from dba_plugin.dba_core.lib import deployments

        args = dict(args)
        action = args.pop("action", None)
        if action in self.policy.REFUSED:   # before anything asks the vendor
            policy_lib.check_call(self.policy, caller, "dba.run_action", policy_lib.CLASS_CHANGE, action)

        def ask(message: str) -> bool:
            sock.settimeout(_ASK_SECONDS)
            line.send({"ask": message})
            try:
                return (line.receive(_MOST_REQUEST_BYTES) or {}).get("answer") is True
            except (OSError, ValueError):
                return False

        owner = ("manager", caller.user)
        started = deployments.run_action(action, **self._place(args), **args, caller=caller, policy=self.policy,
                                         ask=ask, store=self.store, context=self.context, owner=owner)
        task = task_manager.get(started["task_id"], owner)
        _log(f"{caller.user}: {task.title}")
        line.send({"started": {"kind": task.kind, "title": task.title}})
        sock.settimeout(None)
        threading.Thread(target=_cancels, args=(line, task), daemon=True).start()
        since = 0
        while True:
            state = task.wait_for_news(since, manager_client.HEARTBEAT_SECONDS)
            since = state["next_since"]
            if state["status"] in task_manager.FINISHED_STATES and state.get("result"):
                state["result"] = _offered(state["result"])
            line.send({"task": state})
            if state["status"] in task_manager.FINISHED_STATES:
                return


def _cancels(line, task) -> None:
    """Cancels a task when its client asks; one that goes away leaves it running."""
    try:
        while (message := line.receive(_MOST_REQUEST_BYTES)) is not None:
            if message.get("cancel") is True:
                task.cancel()
    except (OSError, ValueError):
        pass


def _offered(status: dict) -> dict:
    """A status whose sets offer only what the node may do, without the
    files only the service can read (deployments._endpoints)."""
    for entry in (status.get("sets") or {}).values():
        if isinstance(entry, dict) and "actions" in entry:
            entry["actions"] = [a for a in entry["actions"] if a not in NodePolicy.REFUSED]
    if "endpoints" in status:
        status["endpoints"] = [e for e in status["endpoints"] if "path" not in e]
    return status


def listen(path: str = manager_client.SOCKET, group: str = GROUP):
    """The socket, which only the group's members and root reach."""
    import grp   # as in peer()

    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        listener.bind(path)
    finally:
        os.umask(old)
    os.chown(path, 0, grp.getgrnam(group).gr_gid)
    os.chmod(path, 0o660)
    listener.listen(16)
    return listener


def main() -> None:
    """What the unit runs."""
    listener = listen()
    _log("ready")
    service = Service()
    threading.Thread(target=finish_restart, args=(service.store, service.context), daemon=True).start()
    threading.Thread(target=Window(service.store, service.context).run, daemon=True).start()
    service.serve(listener)
