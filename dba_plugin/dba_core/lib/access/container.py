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
* ``define_service`` creates the component's container from the node
  container's image - joining its network namespace and its volumes - to
  run the command as its main process; it is not started.
* ``put_file`` copies the file into the container under a temporary name
  and moves it into place, or, ``exclusive``, hard-links it into place,
  which fails where a file is there (the node lock of section 10.2); a
  stopped container gets the file copied in place.
* ``get_file`` reads it out of the container, running or not.
* ``service`` starts, stops, restarts and kills the component's container,
  and reads its state; ``logs`` is the container's output.

The engine's failures become the contract's: a container that does not run
or is gone is :class:`NodeUnreachable`, as is an engine that does not
answer; a command that does not end in time is :class:`NodeTimeout`.
"""

# cSpell:ignore mysqlsh MariaDB wsrep

import os
import posixpath
import time
from typing import Optional

from dba_plugin.dba_core.lib.access.base import (
    CAP_DEFINE_SERVICE, CAP_GET_FILE, CAP_LOGS, CAP_PUT_FILE, CAP_RUN_OFFLINE, CAP_SERVICE, FileExists, NodeAccess,
    NodeTimeout, NodeUnreachable, Result)
from dba_plugin.dba_core.lib.container import engine as engine_lib, layout
from dba_plugin.dba_core.lib.general import DbaError

# How long a stopping container gets before it is killed.
STOP_SECONDS = 30

_NUMERIC_OWNER = ("0123456789:")


def component_state(details: Optional[dict]) -> str:
    """A component's state, as section 6.1 words it, from its container's
    details: ``missing`` without a container, ``running``, ``stopped`` (one
    never started, one that ended well, or one paused) or ``failed`` (it
    ended with an error, is dead or keeps restarting)."""
    if details is None:
        return "missing"
    state = details.get("State") or {}
    status = state.get("Status")
    if status == "running":
        return "running"
    if status in ("created", "paused") or (status == "exited" and not state.get("ExitCode")):
        return "stopped"
    if status in ("exited", "dead", "restarting"):
        return "failed"
    return "unknown"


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

    capabilities = frozenset({CAP_RUN_OFFLINE, CAP_PUT_FILE, CAP_GET_FILE, CAP_SERVICE, CAP_LOGS, CAP_DEFINE_SERVICE})

    def __init__(self, node: dict, engine, labels: Optional[dict] = None):
        super().__init__(node)
        self.engine = engine
        self.labels = dict(labels or {})

    def listen_address(self) -> str:
        """Every address of the node's network namespace: it is the node's
        own, reached only by the deployment's network and the ports
        published on 127.0.0.1, and a server bound to it keeps listening
        when the engine gives the node another address."""
        return "0.0.0.0"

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

    def _define_service(self, component, argv, *, user) -> bool:
        """The component's container: the node container's image, in its
        network namespace and with its volumes, running ``argv`` as its main
        process. One made otherwise - another command, user or image, or
        joined to a node container that was replaced since - is removed and
        made again."""
        name, node_name = self.container(component), self.container()
        node = self._details(node_name)
        if node is None:
            raise NodeUnreachable(f"The node `{self.node['name']}` has no container.")
        image = (node.get("Config") or {}).get("Image")
        current = self._details(name)
        if current is not None:
            config = current.get("Config") or {}
            joined = (current.get("HostConfig") or {}).get("NetworkMode")
            if (config.get("Cmd") == argv and (config.get("User") or None) == user and config.get("Image") == image
                    and joined in (f"container:{node['Id']}", f"container:{node_name}")):
                return False
            try:
                self.engine.remove_container(name, force=True)
            except engine_lib.EngineError as e:
                raise self._failed(e, name) from e
        body = {"Image": image, "Cmd": list(argv),
                "Labels": {**self.labels, layout.LABEL_COMPONENT: component},
                "HostConfig": {"NetworkMode": f"container:{node['Id']}", "VolumesFrom": [node_name], "Init": True,
                               "RestartPolicy": {"Name": "unless-stopped"}}}
        if user is not None:
            body["User"] = user
        try:
            self.engine.create_container(name, body)
        except engine_lib.EngineError as e:
            raise self._failed(e, name) from e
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
        aside = f".dba-put-{os.urandom(6).hex()}"
        temporary = posixpath.join(folder, aside)
        try:
            self.engine.put_archive(container, folder, engine_lib.single_file_tar(aside, data, mode))
        except engine_lib.EngineError as e:
            if e.status == 404:
                raise DbaError(f"The folder {folder} does not exist in `{container}`.") from e
            raise self._failed(e, container) from e
        try:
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
            raise DbaError(f"There is no file {path} in `{container}` on `{self.node['name']}`.")
        return content

    def _service(self, component, action) -> str:
        container = self.container(component)
        if action == "status":
            return component_state(self._details(container))
        if self._details(container) is None:
            raise DbaError(f"`{component}` has no container on `{self.node['name']}`; deploy creates it.")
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
