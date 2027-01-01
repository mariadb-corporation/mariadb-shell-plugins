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

"""The node access interface (dba_plugin/docs/topology-manager-contract.md,
section 9.1).

A :class:`NodeAccess` runs commands and reads and writes files on one node.
Its public methods check what they are given the same way for every
implementation - a command is a list of strings and never goes through a
shell, a file path is absolute, a service action is one of
:data:`SERVICE_ACTIONS` - and then call the implementation's ``_run``,
``_put_file`` and so on. What an implementation offers beyond ``run`` it
lists in ``capabilities``; the others raise :class:`NotOffered`.

Long work shows its progress and can be canceled: :meth:`NodeAccess.start`
answers a :class:`RunningCommand` whose output streams while it runs, and
:meth:`NodeAccess.put_local_file` a :class:`Transfer` of a local file.

A command that ran and failed is a :class:`Result` with its exit code, not
an exception: :class:`NodeUnreachable` and :class:`NodeTimeout` say that it
could not be run at all, so the engine can tell a node that is gone from a
command that failed.
"""

# cSpell:ignore MariaDB

import os
import re
from dataclasses import dataclass
from typing import Callable, Optional

from dba_plugin.dba_core.lib.general import DbaError, NotOffered, is_int

# What an implementation may offer besides ``run``.
CAP_RUN_OFFLINE = "run_offline"   # a command beside a stopped component (containers)
CAP_PUT_FILE = "put_file"
CAP_GET_FILE = "get_file"
CAP_SERVICE = "service"
CAP_LOGS = "logs"
CAP_START = "start"                  # a command that runs on while its output streams
CAP_PUT_LOCAL_FILE = "put_local_file"  # a local file copied with progress
CAP_DEFINE_SERVICE = "define_service"   # a component's service made from its command
CAPABILITIES = frozenset({CAP_RUN_OFFLINE, CAP_PUT_FILE, CAP_GET_FILE, CAP_SERVICE, CAP_LOGS, CAP_START,
                          CAP_PUT_LOCAL_FILE, CAP_DEFINE_SERVICE})

SERVICE_ACTIONS = ("start", "stop", "restart", "kill", "status")
#: Where a container node's servers listen: every address of its namespace.
CONTAINER_BIND_ADDRESS = "0.0.0.0"
# What service(component, "status") answers: a component state of section 6.1.
COMPONENT_STATES = ("running", "stopped", "failed", "missing", "unknown")


class NodeUnreachable(DbaError):
    """The node could not be reached: the command did not run."""


class NodeTimeout(DbaError):
    """The command did not finish in time; whether it had an effect is unknown."""


class FileExists(DbaError):
    """An exclusive :meth:`NodeAccess.put_file` found the file there already."""


class FileMissing(DbaError):
    """:meth:`NodeAccess.get_file` found no such file."""


@dataclass(frozen=True)
class Result:
    """What a command that ran answered."""

    exit_code: int
    stdout: bytes = b""
    stderr: bytes = b""
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def _check_argv(argv) -> list:
    if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise DbaError("A command is a non-empty list of strings, never one string for a shell.")
    return list(argv)


def _check_path(path) -> str:
    if not isinstance(path, str) or not path.startswith("/"):
        raise DbaError(f"A file on a node is named by its absolute path, not {path!r}.")
    return path


def _check_bytes(value, what: str, required: bool = False):
    if not isinstance(value, bytes) and (required or value is not None):
        raise DbaError(f"{what} is bytes.")
    return value


def _check_command(*, stdin, env, timeout) -> None:
    """The arguments ``run`` and ``run_offline`` share, besides the command."""
    _check_bytes(stdin, "`stdin`")
    if env is not None and not (
        isinstance(env, dict) and all(isinstance(k, str) and _ENV_NAME.fullmatch(k) and isinstance(v, str)
                                      for k, v in env.items())
    ):
        raise DbaError("`env` maps variable names (letters, digits and `_`) to string values.")
    _check_timeout(timeout, "`timeout`")


def _check_timeout(timeout, what: str) -> None:
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0):
        raise DbaError(f"{what} is a positive number of seconds.")


def _check_mode(mode) -> None:
    if not is_int(mode) or not 0 <= mode <= 0o7777:
        raise DbaError(f"{mode!r} is no file mode.")


def _check_owner(owner) -> None:
    if owner is not None and not (isinstance(owner, str) and _OWNER.fullmatch(owner)):
        raise DbaError(f"An owner is `user` or `user:group`, not {owner!r}.")


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A user or group by name, or by number (a container volume's files often have no named owner).
_OWNER = re.compile(r"([a-z_][a-z0-9_.-]*|[0-9]+)(:([a-z_][a-z0-9_.-]*|[0-9]+))?", re.IGNORECASE)
# A component's name: what a container's name and a service unit's name are made of.
_COMPONENT = re.compile(r"[a-z][a-z0-9_]*")


class NodeAccess:
    """Commands and files on one node.

    Args:
        node: The node, as :meth:`NodeProvider.nodes` answers it.
    """

    #: What this implementation offers besides ``run``: some of :data:`CAPABILITIES`.
    capabilities: frozenset = frozenset()
    #: Whether the node is a container on the user's own engine: its network
    #: namespace is its own, so its servers listen on every address there
    #: (a VM's on its private address), and it shares the user's machine.
    is_container: bool = False
    #: The package repository of the node's private network (:class:`.package_server.PackageServer`); None for a node
    #: that has its packages copied from this machine.
    repository = None
    #: The archive a VM's ``apt`` gets Debian's packages from (:mod:`.debian`).
    debian: Optional[str] = None

    def __init__(self, node: dict):
        self.node = node

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def _offers(self, capability: str) -> None:
        if capability not in self.capabilities:
            raise NotOffered(f"`{capability}` is not offered on the node `{self.node.get('name')}`.")

    # --- What the engine calls ------------------------------------------------------

    def run(self, argv, *, stdin: Optional[bytes] = None, env: Optional[dict] = None,
            timeout: Optional[float] = None, component: Optional[str] = None, as_root: bool = False) -> Result:
        """Runs a command on the node, never through a shell.

        Args:
            argv: The program and its arguments. Secrets go in ``stdin``
                or a file, never here.
            stdin (bytes): What the command reads.
            env (dict): Variables to set, names and values strings. They
                show in the node's process list: never secrets.
            timeout (float): Seconds before :class:`NodeTimeout`.
            component (str): Whose file system and process space: the
                container of a component; on a VM it changes nothing.
            as_root (bool): Run it as root.

        Returns:
            The :class:`Result`, also of a command that failed.

        Raises:
            NodeUnreachable: The command could not be run.
            NodeTimeout: It did not finish within ``timeout``.
        """
        _check_command(stdin=stdin, env=env, timeout=timeout)
        return self._run(_check_argv(argv), stdin=stdin, env=env, timeout=timeout, component=component,
                         as_root=bool(as_root))

    def run_offline(self, component: str, argv, *, stdin: Optional[bytes] = None, env: Optional[dict] = None,
                    timeout: Optional[float] = None, as_root: bool = False) -> Result:
        """Runs a command beside a stopped component, on its files (a
        container's volume, where the component's own container is down);
        otherwise as :meth:`run`.

        Raises:
            NotOffered: Where there is no such thing (``CAP_RUN_OFFLINE``).
        """
        self._offers(CAP_RUN_OFFLINE)
        _check_command(stdin=stdin, env=env, timeout=timeout)
        return self._run_offline(component, _check_argv(argv), stdin=stdin, env=env, timeout=timeout,
                                 as_root=bool(as_root))

    def put_file(self, path: str, data: bytes, *, mode: int = 0o600, owner: Optional[str] = None,
                 component: Optional[str] = None, exclusive: bool = False) -> None:
        """Writes a whole file, replacing it - or, ``exclusive``, only
        where there is none, which two callers cannot both do (a lock).

        Args:
            path (str): Its absolute path.
            data (bytes): Its content.
            mode (int): Its permissions.
            owner (str): Its owner, ``user`` or ``user:group``; the login
                user's without one.
            component (str): Whose file system, as for :meth:`run`.
            exclusive (bool): Create it only where it does not exist.

        Raises:
            FileExists: ``exclusive``, and the file is there.
        """
        self._offers(CAP_PUT_FILE)
        _check_bytes(data, "A file's content", required=True)
        _check_mode(mode)
        _check_owner(owner)
        self._put_file(_check_path(path), data, mode=mode, owner=owner, component=component,
                       exclusive=bool(exclusive))

    def get_file(self, path: str, *, component: Optional[str] = None) -> bytes:
        """A whole file's content.

        Raises:
            FileMissing: There is no such file.
        """
        self._offers(CAP_GET_FILE)
        return self._get_file(_check_path(path), component=component)

    def service(self, component: str, action: str, *, at_boot: bool = True) -> str:
        """Starts, stops, restarts or kills a component's service, or reads its state.

        ``kill`` ends the service at once, without a clean shutdown
        (SIGKILL: on containers the engine's kill, which its restart policy
        leaves alone; on VMs ``systemctl kill -s KILL`` and at once a
        ``systemctl stop``, which cancels the restart the unit's
        ``Restart=on-abnormal`` schedules), and it stays down until a
        ``start``: a simulated failure.

        A service started or restarted starts again when its node boots; one
        stopped or killed stays down then too.

        Args:
            component (str): The component.
            action (str): One of :data:`SERVICE_ACTIONS`.
            at_boot (bool): Without, a ``start`` leaves it to the caller to
                have the service start at boot (:meth:`start_at_boot`).

        Returns:
            For ``status`` a component state of :data:`COMPONENT_STATES`;
            otherwise what the service manager said.
        """
        self._offers(CAP_SERVICE)
        if action not in SERVICE_ACTIONS:
            raise DbaError(f"A service action is one of {', '.join(SERVICE_ACTIONS)}, not {action!r}.")
        answer = self._service(component, action, at_boot=at_boot)
        if action == "status" and answer not in COMPONENT_STATES:
            raise DbaError(f"The state of `{component}` on `{self.node.get('name')}` was answered as "
                           f"{answer!r}, which is no component state.")
        return answer

    def starts_at_boot(self, component: str) -> bool:
        """Whether a component's service starts when its node boots. On
        containers always True: the restart policy ``unless-stopped``
        starts each one that nobody stopped or killed."""
        self._offers(CAP_SERVICE)
        return bool(self._starts_at_boot(component))

    def start_at_boot(self, component: str) -> bool:
        """Has a component's service start when its node boots, until it is
        stopped or killed (:meth:`service`); it is not started now, nor
        restarted.

        Returns:
            bool: Whether that changed anything.
        """
        if self.starts_at_boot(component):
            return False
        self._start_at_boot(component)
        return True

    def stay_down_at_boot(self, component: str) -> bool:
        """Has a component's service not start when its node boots, until it
        is started again; it is not stopped now. Nothing to do on
        containers: the restart policy tells one that was stopped.

        Returns:
            bool: Whether that changed anything.
        """
        self._offers(CAP_SERVICE)
        return bool(self._stay_down_at_boot(component))

    def define_service(self, component: str, argv, *, user: Optional[str] = None,
                       image: Optional[str] = None) -> bool:
        """Makes a component's service run a command, without starting it:
        on a VM a service unit, on containers the component's container,
        joining the node's network namespace and its volumes. A service
        defined so already is left as it is; one defined otherwise is made
        again, and what was written into its own file system then is gone
        (on containers), so the caller writes its files after this. One
        that runs goes on running as it was defined until its next start or
        restart through :meth:`service` (a VM reads its new unit then; a
        container is made again then, its option files carried over).

        Args:
            component (str): The component, such as ``mariadb``.
            argv: The command its service runs, never through a shell.
            user (str): The user it runs as; root without one.
            image (str): On containers, an image of the service's own, in
                place of the node's (:meth:`ensure_image`); ``argv`` then
                replaces the image's command, and its user is kept without
                ``user``.

        Returns:
            bool: Whether the service was made or made again.
        """
        self._offers(CAP_DEFINE_SERVICE)
        if not isinstance(component, str) or not _COMPONENT.fullmatch(component):
            raise DbaError(f"A component is named in lowercase letters, digits and `_`, not {component!r}.")
        if user is not None and not (isinstance(user, str) and _OWNER.fullmatch(user) and ":" not in user):
            raise DbaError(f"A service's user is a user name or number, not {user!r}.")
        if image is None:
            return bool(self._define_service(component, _check_argv(argv), user=user))
        self._offers_images()
        return bool(self._define_service(component, _check_argv(argv), user=user, image=image))

    def _offers_images(self) -> None:
        if not self.is_container:
            raise NotOffered(f"Services with an image of their own are not offered on `{self.node.get('name')}`.")

    def service_defined(self, component: str, argv, *, user: Optional[str] = None,
                        image: Optional[str] = None) -> bool:
        """Whether a service is there as :meth:`define_service` would make
        it: on containers one with an ``image`` of its own."""
        self._offers(CAP_DEFINE_SERVICE)
        if image is not None:
            self._offers_images()
        return bool(self._service_defined(component, _check_argv(argv), user=user, image=image))

    def ensure_image(self, image: str) -> bool:
        """Fetches an image for :meth:`define_service` where the engine
        lacks it; whether it did."""
        self._offers_images()
        return bool(self._ensure_image(image))

    def remove_service(self, component: str) -> bool:
        """Takes a service off the node, running or not - on containers one
        with an image of its own; whether there was one."""
        self._offers(CAP_DEFINE_SERVICE)
        return bool(self._remove_service(component))

    def run_for(self, component: str, argv, seconds: int, *, files: dict, user: Optional[str] = None,
                image: Optional[str] = None) -> None:
        """Starts a program beside the node's components, for a time: after
        ``seconds`` it is ended, by the node itself, whatever becomes of the
        caller. It does not start again, also not when the node boots. One
        running under the name already is replaced.

        Args:
            component (str): The name it runs under.
            argv: The command, on containers in place of the image's.
            seconds (int): How long it runs at most.
            files (dict): Its settings files: path to content, readable by
                every user. On a VM they stay, so no other program's are named.
            user (str): The user it runs as, on a VM.
            image (str): On containers, its image, which is there
                (:meth:`ensure_image`).
        """
        self._offers(CAP_DEFINE_SERVICE)
        if self.is_container != (image is not None):
            raise DbaError("A program runs from an image on containers, and only there.")
        if not is_int(seconds) or seconds < 1:
            raise DbaError("`seconds` is a positive number.")
        self._run_for(component, _check_argv(argv), seconds, files=files, user=user, image=image)

    def end_run(self, component: str) -> bool:
        """Ends what :meth:`run_for` started before its time; whether it ran."""
        self._offers(CAP_DEFINE_SERVICE)
        return bool(self._end_run(component))

    def logs(self, component: str, *, lines: int = 200) -> str:
        """The last lines of a component's log."""
        self._offers(CAP_LOGS)
        if not is_int(lines) or lines < 1:
            raise DbaError("`lines` is a positive number.")
        return self._logs(component, lines=lines)

    def start(self, argv, *, stdin: Optional[bytes] = None, env: Optional[dict] = None,
              component: Optional[str] = None, as_root: bool = False,
              on_output: Optional[Callable] = None) -> "RunningCommand":
        """Starts a command that runs on while its output streams: for long
        work that shows its progress and can be canceled. Never through a
        shell, as :meth:`run`.

        Args:
            argv: The program and its arguments.
            stdin (bytes): Written to the command, then its input is closed;
                without it, the input stays open for
                :meth:`RunningCommand.write` until
                :meth:`RunningCommand.close_stdin`.
            env (dict): Variables to set, as for :meth:`run`.
            component (str): Whose process space, as for :meth:`run`.
            as_root (bool): Run it as root.
            on_output: Called with ``(stream, data)`` - ``"stdout"`` or
                ``"stderr"``, bytes - for each piece of output as it comes,
                by the thread waiting on the command; without it, output is
                kept for :meth:`RunningCommand.read_new`.

        Returns:
            The :class:`RunningCommand`.

        Raises:
            NodeUnreachable: The command could not be started.
        """
        self._offers(CAP_START)
        _check_command(stdin=stdin, env=env, timeout=None)
        if on_output is not None and not callable(on_output):
            raise DbaError("`on_output` is a function taking the stream and the data.")
        return self._start(_check_argv(argv), stdin=stdin, env=env, component=component, as_root=bool(as_root),
                           on_output=on_output)

    def put_local_file(self, local_path: str, path: str, *, mode: int = 0o600, owner: Optional[str] = None,
                       component: Optional[str] = None, exclusive: bool = False,
                       on_progress: Optional[Callable] = None) -> "Transfer":
        """Starts copying a file of this machine to the node, streamed, for
        files too large for :meth:`put_file`. It appears whole or not at
        all; a canceled or failed copy leaves nothing behind.

        Args:
            local_path (str): The file on this machine.
            path (str): Its absolute path on the node.
            mode (int): Its permissions.
            owner (str): Its owner, as for :meth:`put_file`.
            component (str): Whose file system, as for :meth:`run`.
            exclusive (bool): Create it only where it does not exist.
            on_progress: Called with ``(bytes_done, bytes_total)`` by the
                thread waiting on the transfer, as the data moves.

        Returns:
            The :class:`Transfer`; the data moves while a thread waits on it.
        """
        self._offers(CAP_PUT_LOCAL_FILE)
        if not isinstance(local_path, str) or not os.path.isfile(local_path):
            raise DbaError(f"{local_path!r} is no file on this machine.")
        _check_mode(mode)
        _check_owner(owner)
        if on_progress is not None and not callable(on_progress):
            raise DbaError("`on_progress` is a function taking the bytes done and the bytes in all.")
        return self._put_local_file(local_path, _check_path(path), mode=mode, owner=owner, component=component,
                                    exclusive=bool(exclusive), on_progress=on_progress)
    def tunnel(self, local_port: int, port: int) -> Optional[str]:
        """The command a user runs to reach a port of the node's loopback
        address on this machine's ``local_port``; None where there is none."""
        return None

    def listen_address(self) -> Optional[str]:
        """The address a server on the node listens on, the same for every
        kind of set: a VM's private address, which its set's members and
        the deployment's other nodes reach (its public address stays closed
        to the servers); every address of a container's network namespace
        (:data:`CONTAINER_BIND_ADDRESS`), which is the node's own, reached
        only by the deployment's network and the ports published on
        127.0.0.1, and where a server keeps listening when the engine gives
        the node another address."""
        return CONTAINER_BIND_ADDRESS if self.is_container else self.node.get("private_address")

    def close(self) -> None:
        """Lets go of the connection; the access is not used after it."""

    # --- What an implementation provides --------------------------------------------

    def _run(self, argv: list, *, stdin, env, timeout, component, as_root) -> Result:
        raise NotImplementedError

    def _run_offline(self, component: str, argv: list, *, stdin, env, timeout, as_root) -> Result:
        raise NotImplementedError

    def _put_file(self, path: str, data: bytes, *, mode: int, owner, component, exclusive: bool) -> None:
        raise NotImplementedError

    def _get_file(self, path: str, *, component) -> bytes:
        raise NotImplementedError

    def _service(self, component: str, action: str, *, at_boot: bool = True) -> str:
        raise NotImplementedError

    def _starts_at_boot(self, component: str) -> bool:
        return True   # an implementation whose service manager needs telling says otherwise

    def _start_at_boot(self, component: str) -> None:
        raise NotImplementedError

    def _stay_down_at_boot(self, component: str) -> bool:
        return False   # as for _starts_at_boot

    def _logs(self, component: str, *, lines: int) -> str:
        raise NotImplementedError

    def _define_service(self, component: str, argv: list, *, user) -> bool:
        raise NotImplementedError

    def _service_defined(self, component: str, argv: list, *, user, image) -> bool:
        raise NotImplementedError

    def _remove_service(self, component: str) -> bool:
        raise NotImplementedError

    def _run_for(self, component: str, argv: list, seconds: int, *, files: dict, user, image) -> None:
        raise NotImplementedError

    def _end_run(self, component: str) -> bool:
        raise NotImplementedError

    def _start(self, argv: list, *, stdin, env, component, as_root, on_output) -> "RunningCommand":
        raise NotImplementedError

    def _put_local_file(self, local_path: str, path: str, *, mode: int, owner, component, exclusive: bool,
                        on_progress) -> "Transfer":
        raise NotImplementedError


class RunningCommand:
    """A command started with :meth:`NodeAccess.start`. Any thread may call
    its methods; its output moves while one waits, polls or reads."""

    def write(self, data: bytes) -> None:  # pragma: no cover - the interface
        """Queues bytes for the command's input; never logged."""
        raise NotImplementedError

    def close_stdin(self) -> None:  # pragma: no cover
        """Ends the command's input once what is queued was sent."""
        raise NotImplementedError

    def read_new(self, timeout: float = 0) -> dict:  # pragma: no cover
        """The output since the last call, waiting up to ``timeout`` seconds
        for some: ``{"stdout", "stderr"}`` (bytes) and ``eof``, true once
        the command ended and all was read. Nothing where ``on_output`` takes it."""
        raise NotImplementedError

    def poll(self) -> dict:  # pragma: no cover
        """The command's state without waiting: :data:`COMMAND_STATE_KEYS`."""
        raise NotImplementedError

    def wait(self, timeout: Optional[float] = None) -> Optional[dict]:  # pragma: no cover
        """Waits for the command to end, passing its output on meanwhile.

        Returns:
            :meth:`poll` once it ended (a non-zero exit too), None where
            ``timeout`` passed first.

        Raises:
            NodeUnreachable: The connection was lost: whether the command
                went on is unknown.
        """
        raise NotImplementedError

    def cancel(self) -> None:  # pragma: no cover
        """Kills the command and what it started; a waiting thread returns
        at once with ``cancelled`` true."""
        raise NotImplementedError


# What RunningCommand.poll answers: whether it runs, how it ended (an exit
# code, or the name of the signal that ended it), whether it was cancelled,
# how much output came, seconds since it started and since its last output.
COMMAND_STATE_KEYS = ("running", "exit_code", "exit_signal", "cancelled", "stdout_bytes", "stderr_bytes",
                      "elapsed", "last_output_at")


class Transfer:
    """A copy started with :meth:`NodeAccess.put_local_file`. Its data moves
    while a thread waits on it; any other may poll or cancel."""

    def poll(self) -> dict:  # pragma: no cover - the interface
        """Its state without waiting: :data:`TRANSFER_STATE_KEYS`."""
        raise NotImplementedError

    def wait(self, timeout: Optional[float] = None) -> Optional[dict]:  # pragma: no cover
        """Moves the data until it is done.

        Returns:
            :meth:`poll` once it finished (``state`` ``done`` or
            ``cancelled``), None where ``timeout`` passed first.

        Raises:
            DbaError: It failed; nothing was left behind.
        """
        raise NotImplementedError

    def cancel(self) -> None:  # pragma: no cover
        """Stops it and removes what it wrote."""
        raise NotImplementedError


# What Transfer.poll answers: its state - running, done, failed or
# cancelled -, the bytes moved and in all, the seconds since it started,
# and the error that failed it.
TRANSFER_STATES = ("running", "done", "failed", "cancelled")
TRANSFER_STATE_KEYS = ("state", "bytes_done", "bytes_total", "elapsed", "error")
