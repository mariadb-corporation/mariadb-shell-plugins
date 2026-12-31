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

"""Node access to a container node, over the container engine's API
(dba_plugin/docs/topology-manager-contract.md, section 9.1).

A node is its node container and a container per component, sharing one
network namespace (:mod:`..container.layout`); ``component`` picks the
container a call works in, the node container without one.

* ``run`` is an exec in the container, as the container's user or, with
  ``as_root``, as root; the command never goes through a shell.
* ``run_offline`` runs a one-off container of the component's image on its
  volumes - the component's container must be stopped - as the operator's
  recovery job does: ``mariadbd --wsrep-recover`` on a stopped server's data.
  It is given the component's configuration (:data:`layout.CONFIG_FILES`)
  from the component's container, so it reads the options the component
  runs with.
* ``define_service`` creates the component's container - joining the node
  container's network namespace and its volumes - to run the command as its
  main process; it is not started. A first one gets the node container's
  image, one made again keeps the image it had, which only ``use_image``
  changes - the upgrade action's, for the component's next start - keeping
  the node container and its address.
* ``put_file`` copies the file into the container under a temporary name
  and moves it into place, or, ``exclusive``, hard-links it into place,
  which fails where a file is there (the node lock of section 10.2); a
  stopped container gets the file copied in place.
* ``get_file`` reads it out of the container, running or not.
* ``start`` runs a command in its own process group, its output read as it
  comes; ``cancel`` kills the group. Over a TLS endpoint, which cannot end
  a command's input, input is given when the command starts.
* ``put_local_file`` streams the file into a running container under a
  temporary name in its folder and moves or links it into place, as
  ``put_file`` does.
* ``service`` starts, stops, restarts and kills the component's container,
  and reads its state; ``logs`` is the container's output.

The engine's failures become the contract's: a container that does not run
or is gone is :class:`NodeUnreachable`, as is an engine that does not
answer; a command that does not end in time is :class:`NodeTimeout`.
"""

# cSpell:ignore mysqlsh MariaDB wsrep

import json
import os
import posixpath
import threading
import time
from typing import Callable, Optional

from dba_plugin.dba_core.lib.access.base import (
    CAP_DEFINE_SERVICE, CAP_GET_FILE, CAP_LOGS, CAP_PUT_FILE, CAP_PUT_LOCAL_FILE, CAP_RUN_OFFLINE, CAP_SERVICE,
    CAP_START, FileExists, FileMissing, NodeAccess, NodeTimeout, NodeUnreachable, Result, RunningCommand, Transfer)
from dba_plugin.dba_core.lib.container import engine as engine_lib, layout
from dba_plugin.dba_core.lib.general import DbaError

# How long a stopping container gets before it is killed.
STOP_SECONDS = 30
# How a stopped container's program ended: well, or by the SIGTERM a stop
# sends, which the monitoring exporters do not handle.
_STOPPED_CODES = (0, 143)
# A running component whose definition changed keeps running as it is - as a
# VM's service keeps its old unit until its next start - and the container
# it is to be made as waits here, in its own file system, until its next
# start or restart through ``service`` makes it so (its option files
# carried over). Empty: nothing waits. It goes with the container.
PENDING_DEFINITION = "/.dba-pending-definition.json"

_NUMERIC_OWNER = ("0123456789:")

# A started command runs in a session of its own, whose process group
# cancel kills; its shell says its number on stderr first, which is taken
# out of the output. The command's arguments are passed to ``sh`` as
# arguments, never parsed by it.
_PID_MARKER = b"dba-pid:"
_IN_GROUP = 'echo "dba-pid:$$" >&2; exec "$@"'

# How long cancel waits for the command to say its process number.
_CANCEL_SECONDS = 5.0

# Kills a process group with the shell's own kill: images without procps
# have no kill program. dash's kill takes no ``--``, so the signal is a number.
_KILL_GROUP = 'kill -9 "-$1"'


def component_state(details: Optional[dict]) -> str:
    """A component's state, as section 6.1 words it, from its container's
    details: ``missing`` without a container, ``running``, ``stopped`` (one
    never started, one that ended well or on the signal a stop sends, or one
    paused) or ``failed`` (it
    ended with an error, is dead or keeps restarting)."""
    if details is None:
        return "missing"
    state = details.get("State") or {}
    status = state.get("Status")
    if status == "running":
        return "running"
    if status in ("created", "paused") or (status == "exited" and (state.get("ExitCode") or 0) in _STOPPED_CODES):
        return "stopped"
    if status in ("exited", "dead", "restarting"):
        return "failed"
    return "unknown"

# What the timer of a program run for a time is named by, after the program.
_TIMER = "_timer"


class ContainerAccess(NodeAccess):
    """Commands and files on one container node.

    Args:
        node: The node, as the provider's ``nodes()`` answers it.
        engine (EngineClient): The engine the node runs on; closed by its
            owner, not here.
        labels (dict): The labels of a one-off container ``run_offline``
            starts: the node's, so that deleting the deployment finds one
            left behind.
    """

    capabilities = frozenset({CAP_RUN_OFFLINE, CAP_PUT_FILE, CAP_GET_FILE, CAP_SERVICE, CAP_LOGS, CAP_START,
                              CAP_PUT_LOCAL_FILE, CAP_DEFINE_SERVICE})
    is_container = True

    def __init__(self, node: dict, engine, labels: Optional[dict] = None):
        super().__init__(node)
        self.engine = engine
        self.labels = dict(labels or {})

    def container(self, component=None) -> str:
        """The container of a component on the node; the node container without one."""
        return layout.component_container(self.node["name"], component)

    def _failed(self, error: engine_lib.EngineError, container: str) -> DbaError:
        """An engine's failure as the contract's error."""
        if isinstance(error, engine_lib.EngineTimeout):
            return NodeTimeout(str(error))
        if isinstance(error, engine_lib.EngineUnreachable):
            return NodeUnreachable(str(error))
        if error.status == 404:
            return NodeUnreachable(f"The container `{container}` of the node `{self.node['name']}` is gone.")
        if error.status == 409:
            return NodeUnreachable(f"The container `{container}` of the node `{self.node['name']}` does not run.")
        return error

    def _exec(self, container: str, argv: list, *, stdin=None, env=None, timeout=None, as_root=False) -> Result:
        started = time.monotonic()
        try:
            code, out, err = self.engine.exec(container, argv, stdin=stdin, env=env, user="0" if as_root else None,
                                              timeout=timeout)
        except engine_lib.EngineError as e:
            raise self._failed(e, container) from e
        return Result(code, out, err, time.monotonic() - started)

    def _details(self, container: str) -> Optional[dict]:
        try:
            return self.engine.container(container)
        except engine_lib.EngineError as e:
            raise self._failed(e, container) from e

    # --- NodeAccess --------------------------------------------------------------------

    def _run(self, argv, *, stdin, env, timeout, component, as_root) -> Result:
        return self._exec(self.container(component), argv, stdin=stdin, env=env, timeout=timeout, as_root=as_root)

    def _run_offline(self, component, argv, *, stdin, env, timeout, as_root) -> Result:
        """A one-off container of the component's image, with its volumes -
        the node container's where the component has no container yet - and
        no network."""
        container = self.container(component)
        details = self._details(container)
        if component_state(details) == "running":
            raise DbaError(f"`{component}` runs on `{self.node['name']}`: stop it before a command runs on its "
                           "data.")
        files = []
        if details is None:
            # no container of the component yet: the node container's
            # volumes, which nothing of the component uses while it runs
            container, details = self.container(), self._details(self.container())
        else:
            files = self._config_files(container)
        if details is None:
            raise NodeUnreachable(f"The node `{self.node['name']}` has no container.")
        body = {
            "Image": (details.get("Config") or {}).get("Image") or details.get("Image"),
            "Cmd": list(argv),
            "Env": [f"{key}={value}" for key, value in (env or {}).items()] or None,
            "Labels": {**self.labels, layout.LABEL_COMPONENT: str(component), layout.LABEL_OFFLINE: "true"},
            "HostConfig": {"VolumesFrom": [container], "NetworkMode": "none", "Init": True},
        }
        if as_root:
            body["User"] = "0"
        name = f"{container}-offline-{os.urandom(3).hex()}"
        started = time.monotonic()
        try:
            code, out, err = self.engine.run_once(name, {k: v for k, v in body.items() if v is not None},
                                                  stdin=stdin, timeout=timeout, files=files)
        except engine_lib.EngineError as e:
            raise self._failed(e, name) from e
        return Result(code, out, err, time.monotonic() - started)

    def _config_files(self, container: str) -> list:
        """The component's configuration in its container, as ``(folder,
        archive)`` pairs for a one-off container; those it lacks are left out."""
        files = []
        for path in layout.CONFIG_FILES:
            try:
                archive = self.engine.get_archive(container, path)
            except engine_lib.EngineError as e:
                raise self._failed(e, container) from e
            if archive is not None:
                files.append((posixpath.dirname(path), archive))
        return files

    def _define_service(self, component, argv, *, user, image=None) -> bool:
        """The component's container, in the node container's network
        namespace and with its volumes, running ``argv`` as its main
        process: a first one from the node container's image, one made again
        from the image it had (:meth:`use_image` alone changes it). One made
        otherwise - another command or user, or joined to a node container
        that was replaced since - is removed and made again; one that runs
        in the node container's namespace still goes on running until its
        next start or restart, which makes it again
        (:data:`PENDING_DEFINITION`) - one joined to a node container
        replaced since has lost its network, and is made again now."""
        name = self.container(component)
        node = self._node_details()
        current = self._details(name)
        own_image, image = image, image or ((current or node).get("Config") or {}).get("Image")
        running = False
        if current is not None:
            config = current.get("Config") or {}
            joined = self._joined(current, node)
            running = joined and component_state(current) == "running"
            same = (self._runs(config, argv, own_image) if own_image is not None else
                    config.get("Cmd") == argv and (config.get("User") or None) == user)
            if same and joined:
                if running and self._pending(name) is not None:
                    self._keep_pending(name, None)   # defined back as it runs
                return False
        body = self._component_body(component, node, image, argv, user)
        if own_image is not None:   # in place of the image's own entry point
            body.update(Entrypoint=argv[:1], Cmd=argv[1:])
        if running:
            self._keep_pending(name, body)
        else:
            self._make(name, body, current is not None)
        return True

    def _node_details(self) -> dict:
        """The node container's details.

        Raises:
            NodeUnreachable: There is none.
        """
        node = self._details(self.container())
        if node is None:
            raise NodeUnreachable(f"The node `{self.node['name']}` has no container.")
        return node

    def _joined(self, current: dict, node: dict) -> bool:
        """Whether a component's container is in the network namespace of the node container there is now."""
        return (current.get("HostConfig") or {}).get("NetworkMode") in (f"container:{node['Id']}",
                                                                         f"container:{self.container()}")

    @staticmethod
    def _runs(config: dict, argv: list, image: str) -> bool:
        return ((config.get("Entrypoint") or []) + (config.get("Cmd") or []) == argv and config.get("Image") == image)

    def _service_defined(self, component, argv, *, user, image) -> bool:
        current, node = self._details(self.container(component)), self._details(self.container())
        return (current is not None and node is not None and self._joined(current, node)
                and self._runs(current.get("Config") or {}, argv, image))

    def _ensure_image(self, image) -> bool:
        try:
            if self.engine.image(image) is not None:
                return False
            self.engine.pull(image)
        except engine_lib.EngineError as e:
            raise self._failed(e, image) if isinstance(e, engine_lib.EngineUnreachable) else e
        return True

    def _remove_service(self, component) -> bool:
        name = self.container(component)
        if self._details(name) is None:
            return False
        try:
            self.engine.remove_container(name, force=True)
        except engine_lib.EngineError as e:
            raise self._failed(e, name) from e
        return True

    def _run_for(self, component, argv, seconds, *, files, user, image) -> None:
        """Two containers the engine removes once they ended: a timer that
        sleeps in the node's image, and the program in the timer's process
        namespace, which the kernel ends with the timer."""
        node = self._node_details()
        self._end_run(component)
        name, timer = self.container(component), self.container(component + _TIMER)

        def body(part, image, argv, **host_config):
            made = self._component_body(part, node, image, argv[1:], None)
            made["HostConfig"].update(AutoRemove=True, RestartPolicy={"Name": "no"}, **host_config)
            return {**made, "Entrypoint": argv[:1]}

        try:
            self._make(timer, body(component + _TIMER, node["Config"]["Image"], ["sleep", str(seconds)]), False)
            self._start_container(timer)
            self._make(name, body(component, image, argv, PidMode=f"container:{timer}", Init=False), False,
                       [(posixpath.dirname(path), engine_lib.single_file_tar(posixpath.basename(path), data, 0o644))
                        for path, data in files.items()])
            self._start_container(name)
        except DbaError:
            self._end_run(component)
            raise

    def _start_container(self, name: str) -> None:
        try:
            self.engine.start(name)
        except engine_lib.EngineError as e:
            raise self._failed(e, name) from e

    def _end_run(self, component) -> bool:
        # the program first: the timer's end would have the engine remove it meanwhile
        return any([self._remove_service(component), self._remove_service(component + _TIMER)])

    def _component_body(self, component: str, node: dict, image: str, argv: list, user: Optional[str]) -> dict:
        """What a component's container is made from."""
        body = {"Image": image, "Cmd": list(argv),
                "Labels": {**self.labels, layout.LABEL_COMPONENT: component},
                "HostConfig": {"NetworkMode": f"container:{node['Id']}", "VolumesFrom": [self.container()],
                               "Init": True, "RestartPolicy": {"Name": "unless-stopped"}}}
        if user is not None:
            body["User"] = user
        return body

    def image(self, component: str) -> Optional[str]:
        """The image a component runs from: its container's, the node
        container's where it has none yet; None without either."""
        details = self._details(self.container(component)) or self._details(self.container())
        return None if details is None else (details.get("Config") or {}).get("Image")

    def use_image(self, component: str, image: str) -> bool:
        """Has a stopped component's container made again from another
        image at its next start, as it is otherwise - its command, user and
        option files - in the node container's namespace, which keeps the
        node's address: the definition waiting for that start
        (:data:`PENDING_DEFINITION`) gets the image. Whether it had another.

        Raises:
            DbaError: The component runs, or has no container.
        """
        name = self.container(component)
        current = self._details(name)
        if current is None:
            raise DbaError(f"`{component}` has no container on `{self.node['name']}`.")
        if component_state(current) == "running":
            raise DbaError(f"`{component}` runs on `{self.node['name']}`: stop it before it changes its image.")
        config, pending = current.get("Config") or {}, self._pending(name)
        if (pending or config).get("Image") == image:
            return False
        node = self._node_details()
        body = pending or self._component_body(component, node, image, config.get("Cmd") or [],
                                               config.get("User") or None)
        self._keep_pending(name, {**body, "Image": image})
        return True

    def _make(self, name: str, body: dict, replace: bool, files=()) -> None:
        """Makes a component's container (``body``), removing the one of
        that name first where ``replace``, and copies ``files`` - ``(folder,
        archive)`` pairs - into it."""
        try:
            if replace:
                self.engine.remove_container(name, force=True)
            self.engine.create_container(name, body)
            for folder, archive in files:
                self.engine.put_archive(name, folder, archive)
        except engine_lib.EngineError as e:
            raise self._failed(e, name) from e

    def _pending(self, name: str) -> Optional[dict]:
        """The container a running component is to be made as at its next
        start; None where nothing waits."""
        try:
            archive = self.engine.get_archive(name, PENDING_DEFINITION)
        except engine_lib.EngineError as e:
            raise self._failed(e, name) from e
        content = None if archive is None else engine_lib.file_from_tar(archive)
        return json.loads(content) if content else None

    def _keep_pending(self, name: str, body: Optional[dict]) -> None:
        folder, file_name = posixpath.split(PENDING_DEFINITION)
        data = b"" if body is None else json.dumps(body).encode()
        try:
            self.engine.put_archive(name, folder, engine_lib.single_file_tar(file_name, data))
        except engine_lib.EngineError as e:
            raise self._failed(e, name) from e

    def _make_pending(self, name: str) -> bool:
        """Makes a component's container as its definition waiting since
        it ran, stopped first and with its option files carried over;
        whether one waited."""
        body = self._pending(name)
        if body is None:
            return False
        files = self._config_files(name)
        try:
            self.engine.stop(name, STOP_SECONDS)
        except engine_lib.EngineError as e:
            raise self._failed(e, name) from e
        self._make(name, body, True, files)
        return True

    def _put_file(self, path, data, *, mode, owner, component, exclusive) -> None:
        container = self.container(component)
        details = self._details(container)
        if details is None:
            raise NodeUnreachable(f"The container `{container}` of the node `{self.node['name']}` is gone.")
        folder, name = posixpath.split(path)
        if component_state(details) != "running":
            self._put_stopped(container, folder, name, path, data, mode, owner, exclusive)
            return
        # copied aside, then moved or linked into place: a reader never sees
        # half a file, and only one of two exclusive writers succeeds
        aside = _aside_name()
        self._placed(container, folder, aside, path, owner, exclusive,
                     lambda: self.engine.put_archive(container, folder, engine_lib.single_file_tar(aside, data, mode)))

    def _placed(self, container: str, folder: str, aside: str, path: str, owner: Optional[str], exclusive: bool,
                copy: Callable) -> None:
        """Runs ``copy``, which puts the file into ``folder`` as ``aside``,
        then gives it its owner and moves or links it to ``path``; the
        aside file is removed whatever happens."""
        temporary = posixpath.join(folder, aside)
        try:
            try:
                copy()
            except engine_lib.EngineError as e:
                if e.status == 404:
                    raise DbaError(f"The folder {folder} does not exist in `{container}`.") from e
                raise self._failed(e, container) from e
            if owner is not None:
                self._checked(container, ["chown", owner, temporary], f"{path} cannot be given to {owner}")
            if exclusive:
                linked = self._exec(container, ["ln", temporary, path], as_root=True)
                if not linked.ok:
                    there = self._exec(container, ["test", "-e", path], as_root=True)
                    if there.ok:
                        raise FileExists(f"{path} exists on `{self.node['name']}`.")
                    raise DbaError(f"{path} cannot be created on `{self.node['name']}`: "
                                   + linked.stderr.decode("utf-8", "replace").strip())
            else:
                self._checked(container, ["mv", "-f", "-T", temporary, path], f"{path} cannot be written")
        finally:
            try:
                self._exec(container, ["rm", "-f", temporary], as_root=True)
            except DbaError:
                pass  # the error that ended the copy is the one to report

    def _checked(self, container: str, argv: list, what: str) -> None:
        result = self._exec(container, argv, as_root=True)
        if not result.ok:
            raise DbaError(f"{what} on `{self.node['name']}`: {result.stderr.decode('utf-8', 'replace').strip()}")

    def _put_stopped(self, container, folder, name, path, data, mode, owner, exclusive) -> None:
        """A file copied into a container that does not run: nothing else
        writes there, so it is checked and copied in place, and an owner
        must be given by number."""
        uid = gid = 0
        if owner is not None:
            if not set(owner) <= set(_NUMERIC_OWNER):
                raise DbaError(f"`{container}` does not run, so the owner of {path} must be given by number, not "
                               f"`{owner}`.")
            uid_text, _, gid_text = owner.partition(":")
            uid, gid = int(uid_text), int(gid_text or uid_text)
        try:
            if exclusive and self.engine.get_archive(container, path) is not None:
                raise FileExists(f"{path} exists on `{self.node['name']}`.")
            self.engine.put_archive(container, folder, engine_lib.single_file_tar(name, data, mode, uid, gid))
        except engine_lib.EngineError as e:
            if e.status == 404:
                raise DbaError(f"The folder {folder} does not exist in `{container}`.") from e
            raise self._failed(e, container) from e

    def _get_file(self, path, *, component) -> bytes:
        container = self.container(component)
        try:
            archive = self.engine.get_archive(container, path)
        except engine_lib.EngineError as e:
            raise self._failed(e, container) from e
        content = None if archive is None else engine_lib.file_from_tar(archive)
        if content is None:
            raise FileMissing(f"There is no file {path} in `{container}` on `{self.node['name']}`.")
        return content

    def _start(self, argv, *, stdin, env, component, as_root, on_output) -> RunningCommand:
        container = self.container(component)
        argv = ["setsid", "-w", "sh", "-c", _IN_GROUP, "sh", *argv]
        if stdin is not None and not self.engine._half_closes():
            # TLS cannot end the input: the command reads a file put beside it
            path = engine_lib._stdin_path()
            try:
                self.engine.put_archive(container, "/tmp", engine_lib.single_file_tar(os.path.basename(path),
                                                                                      stdin, 0o600))
            except engine_lib.EngineError as e:
                raise self._failed(e, container) from e
            argv, stdin = engine_lib._reading_file(path, argv), None
        try:
            session = self.engine.start_exec(container, argv, env=env, user="0" if as_root else None)
        except engine_lib.EngineError as e:
            raise self._failed(e, container) from e
        command = ContainerCommand(self, container, session, on_output)
        if stdin is not None:
            command.write(stdin)
            command.close_stdin()
        return command

    def _put_local_file(self, local_path, path, *, mode, owner, component, exclusive, on_progress) -> Transfer:
        container = self.container(component)
        if component_state(self._details(container)) != "running":
            raise DbaError(f"`{container}` does not run on `{self.node['name']}`: start it before a file is "
                           "copied in.")
        return ContainerTransfer(self, container, local_path, path, mode, owner, exclusive, on_progress)

    def _service(self, component, action, *, at_boot=True) -> str:
        # at_boot: the restart policy's, unless-stopped
        container = self.container(component)
        if action == "status":
            return component_state(self._details(container))
        if self._details(container) is None:
            raise DbaError(f"`{component}` has no container on `{self.node['name']}`; deploy creates it.")
        if action in ("start", "restart") and self._make_pending(container):
            action = "start"   # made again since it ran: a new container, stopped
        call, done = {"start": (lambda: self.engine.start(container), "started"),
                      "stop": (lambda: self.engine.stop(container, STOP_SECONDS), "stopped"),
                      "restart": (lambda: self.engine.restart(container, STOP_SECONDS), "restarted"),
                      "kill": (lambda: self.engine.kill(container), "killed")}[action]
        try:
            call()
        except engine_lib.EngineError as e:
            raise self._failed(e, container) from e
        return done

    def _logs(self, component, *, lines) -> str:
        container = self.container(component)
        try:
            out, err = self.engine.logs(container, lines)
        except engine_lib.EngineError as e:
            raise self._failed(e, container) from e
        # the server writes its log to stderr, and a container's two
        # streams cannot be put back in order: stdout first
        return (out + err).decode("utf-8", "replace")


def _aside_name() -> str:
    """The name a file is copied under before it is moved into place."""
    return f".dba-put-{os.urandom(6).hex()}"


class ContainerCommand(RunningCommand):
    """A command started in a container; see :class:`RunningCommand`. Its
    output moves while a thread waits, polls or reads; one at a time."""

    def __init__(self, access: ContainerAccess, container: str, session, on_output: Optional[Callable]):
        self._access = access
        self._container = container
        self._session = session
        self._on_output = on_output
        self._lock = threading.RLock()
        self._started = time.monotonic()
        self._last_output = None
        self._kept = {"stdout": bytearray(), "stderr": bytearray()}
        self._counts = {"stdout": 0, "stderr": 0}
        self._head = bytearray()  # stderr until the process number was said
        self._pid = None
        self._exit_code = None
        self._cancelled = False

    def _failed(self, error: engine_lib.EngineError) -> DbaError:
        return self._access._failed(error, self._container)

    def write(self, data: bytes) -> None:
        if not isinstance(data, bytes):
            raise DbaError("What is written to a command is bytes.")
        try:
            self._session.write(data)
        except engine_lib.EngineError as e:
            raise self._failed(e) from e

    def close_stdin(self) -> None:
        try:
            self._session.close_stdin()
        except engine_lib.EngineError as e:
            raise self._failed(e) from e

    def _take(self, stream: str, data: bytes) -> None:
        if stream == "stderr" and self._pid is None:
            self._head.extend(data)
            line, found, rest = bytes(self._head).partition(b"\n")
            if not found:
                return
            self._head.clear()
            if line.startswith(_PID_MARKER):
                self._pid = int(line[len(_PID_MARKER):])
                data = rest
            else:  # not the shell's line: the wrapper failed before it
                self._pid = 0
                data = line + found + rest
            if not data:
                return
        self._counts[stream] += len(data)
        self._last_output = time.monotonic()
        if self._on_output is not None:
            self._on_output(stream, data)
        else:
            self._kept[stream].extend(data)

    def _pump(self, timeout: Optional[float]) -> bool:
        """Reads what arrives within ``timeout`` seconds; True where some came."""
        try:
            pieces = self._session.read(timeout)
        except engine_lib.EngineError as e:
            raise self._failed(e) from e
        for stream, data in pieces:
            self._take(stream, data)
        if self._session.ended and self._exit_code is None:
            if self._head:  # what never ended in a line
                self._pid = self._pid or 0
                self._take("stderr", bytes(self._head))
                self._head.clear()
            try:
                self._exit_code = self._session.exit_code()
            except engine_lib.EngineError as e:
                raise self._failed(e) from e
        return bool(pieces)

    def read_new(self, timeout: float = 0) -> dict:
        deadline = time.monotonic() + max(timeout, 0)
        with self._lock:
            while not self._session.ended and not any(self._kept.values()):
                left = deadline - time.monotonic()
                self._pump(max(left, 0.001))
                if left <= 0:
                    break
            answer = {"stdout": bytes(self._kept["stdout"]), "stderr": bytes(self._kept["stderr"]),
                      "eof": self._session.ended}
            for kept in self._kept.values():
                kept.clear()
            return answer

    def poll(self) -> dict:
        with self._lock:
            if not self._session.ended:
                self._pump(0.001)
            return self._state()

    def _state(self) -> dict:
        ended = self._session.ended
        now = time.monotonic()
        killed = ended and self._cancelled
        return {"running": not ended, "exit_code": None if killed else self._exit_code,
                "exit_signal": "KILL" if killed else None, "cancelled": self._cancelled,
                "stdout_bytes": self._counts["stdout"], "stderr_bytes": self._counts["stderr"],
                "elapsed": now - self._started,
                "last_output_at": None if self._last_output is None else now - self._last_output}

    def wait(self, timeout: Optional[float] = None) -> Optional[dict]:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            while not self._session.ended:
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    return None
                self._pump(left)
            return self._state()

    def cancel(self) -> None:
        """Kills the command's process group, once its shell said its
        number; meanwhile the output is read, where no thread waits.

        Raises:
            DbaError: The group could not be killed and the command runs on.
        """
        deadline = time.monotonic() + _CANCEL_SECONDS
        while self._pid is None and not self._session.ended and time.monotonic() < deadline:
            if self._lock.acquire(timeout=0.05):
                try:
                    self._pump(0.05)
                finally:
                    self._lock.release()
        if self._session.ended or not self._pid:
            return
        killed = self._access._exec(self._container, ["sh", "-c", _KILL_GROUP, "sh", str(self._pid)], as_root=True)
        if killed.ok:
            self._cancelled = True
        elif not self._session.ended and self.wait(0.5) is None:
            raise DbaError(f"The command on `{self._access.node['name']}` cannot be cancelled: "
                           + killed.stderr.decode("utf-8", "replace").strip())


class ContainerTransfer(Transfer):
    """A file of this machine streamed into a running container; see
    :class:`Transfer`. A thread of its own moves the data, from the start;
    ``on_progress`` is called by the thread waiting."""

    def __init__(self, access: ContainerAccess, container: str, local_path: str, path: str, mode: int,
                 owner: Optional[str], exclusive: bool, on_progress: Optional[Callable]):
        self._access = access
        self._on_progress = on_progress
        self._done_cond = threading.Condition()
        self._started = time.monotonic()
        self._state = "running"
        self._error = None
        self._cancel = False
        self._bytes_total = os.path.getsize(local_path)
        self._bytes_done = 0
        self._reported = None
        self._thread = threading.Thread(target=self._copy, args=(container, local_path, path, mode, owner,
                                                                 exclusive),
                                        name=f"dba-copy-{access.node['name']}", daemon=True)
        self._thread.start()

    def _moved(self, done: int) -> None:
        if self._cancel:
            raise _Cancelled()
        with self._done_cond:
            self._bytes_done = done
            self._done_cond.notify_all()

    def _copy(self, container, local_path, path, mode, owner, exclusive) -> None:
        folder = posixpath.dirname(path)
        aside = _aside_name()
        size, archive = engine_lib.streamed_file_tar(aside, local_path, mode, self._moved)

        def copy():
            try:
                self._access.engine.put_archive(container, folder, archive, size=size, timeout=None)
            except Exception as e:  # noqa: BLE001 - the stream raised it, or the engine's client wraps it
                if self._cancel:
                    raise _Cancelled() from e
                raise

        state, error = "done", None
        try:
            self._access._placed(container, folder, aside, path, owner, exclusive, copy)
        except _Cancelled:
            state = "cancelled"
        except DbaError as e:
            state, error = "failed", e
        except Exception as e:  # noqa: BLE001 - a failure of this thread is the copy's
            state, error = "failed", DbaError(f"Copying {local_path} to `{self._access.node['name']}`: {e}")
        with self._done_cond:
            self._state, self._error = state, error
            self._done_cond.notify_all()

    def poll(self) -> dict:
        with self._done_cond:
            return {"state": self._state, "bytes_done": self._bytes_done, "bytes_total": self._bytes_total,
                    "elapsed": time.monotonic() - self._started,
                    "error": None if self._error is None else str(self._error)}

    def _report(self) -> None:
        done = self._bytes_done
        if self._on_progress is not None and done != self._reported:
            self._reported = done
            self._on_progress(done, self._bytes_total)

    def wait(self, timeout: Optional[float] = None) -> Optional[dict]:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._done_cond:
                if self._state == "running":
                    left = None if deadline is None else deadline - time.monotonic()
                    if left is not None and left <= 0:
                        return None
                    self._done_cond.wait(0.2 if left is None else min(left, 0.2))
                running = self._state == "running"
            self._report()
            if not running:
                if self._error is not None:
                    raise self._error
                return self.poll()

    def cancel(self) -> None:
        self._cancel = True


class _Cancelled(Exception):
    """A copy stopped by :meth:`ContainerTransfer.cancel`."""
