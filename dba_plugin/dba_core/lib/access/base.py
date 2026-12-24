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

A command that ran and failed is a :class:`Result` with its exit code, not
an exception: :class:`NodeUnreachable` and :class:`NodeTimeout` say that it
could not be run at all, so the engine can tell a node that is gone from a
command that failed.
"""

# cSpell:ignore MariaDB

import re
from dataclasses import dataclass
from typing import Optional

from dba_plugin.dba_core.lib.general import DbaError, NotOffered, is_int

# What an implementation may offer besides ``run``.
CAP_RUN_OFFLINE = "run_offline"   # a command beside a stopped component (containers)
CAP_PUT_FILE = "put_file"
CAP_GET_FILE = "get_file"
CAP_SERVICE = "service"
CAP_LOGS = "logs"
CAP_DEFINE_SERVICE = "define_service"   # a component's service made from its command
CAPABILITIES = frozenset({CAP_RUN_OFFLINE, CAP_PUT_FILE, CAP_GET_FILE, CAP_SERVICE, CAP_LOGS, CAP_DEFINE_SERVICE})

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
        isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
    ):
        raise DbaError("`env` maps variable names to string values.")
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0):
        raise DbaError("`timeout` is a positive number of seconds.")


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
            env (dict): Variables to set, names and values strings.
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
        if not is_int(mode) or not 0 <= mode <= 0o7777:
            raise DbaError(f"{mode!r} is no file mode.")
        if owner is not None and not (isinstance(owner, str) and _OWNER.fullmatch(owner)):
            raise DbaError(f"An owner is `user` or `user:group`, not {owner!r}.")
        self._put_file(_check_path(path), data, mode=mode, owner=owner, component=component,
                       exclusive=bool(exclusive))

    def get_file(self, path: str, *, component: Optional[str] = None) -> bytes:
        """A whole file's content."""
        self._offers(CAP_GET_FILE)
        return self._get_file(_check_path(path), component=component)

    def service(self, component: str, action: str) -> str:
        """Starts, stops, restarts or kills a component's service, or reads its state.

        Returns:
            For ``status`` a component state of :data:`COMPONENT_STATES`;
            otherwise what the service manager said.
        """
        self._offers(CAP_SERVICE)
        if action not in SERVICE_ACTIONS:
            raise DbaError(f"A service action is one of {', '.join(SERVICE_ACTIONS)}, not {action!r}.")
        answer = self._service(component, action)
        if action == "status" and answer not in COMPONENT_STATES:
            raise DbaError(f"The state of `{component}` on `{self.node.get('name')}` was answered as "
                           f"{answer!r}, which is no component state.")
        return answer

    def define_service(self, component: str, argv, *, user: Optional[str] = None) -> bool:
        """Makes a component's service run a command, without starting it:
        on a VM a service unit, on containers the component's container,
        joining the node's network namespace and its volumes. A service
        defined so already is left as it is; one defined otherwise is made
        again - stopped first where it runs - and what was written into its
        own file system then is gone (on containers), so the caller writes
        its files after this.

        Args:
            component (str): The component, such as ``mariadb``.
            argv: The command its service runs, never through a shell.
            user (str): The user it runs as; root without one.

        Returns:
            bool: Whether the service was made or made again.
        """
        self._offers(CAP_DEFINE_SERVICE)
        if not isinstance(component, str) or not _COMPONENT.fullmatch(component):
            raise DbaError(f"A component is named in lowercase letters, digits and `_`, not {component!r}.")
        if user is not None and not (isinstance(user, str) and _OWNER.fullmatch(user) and ":" not in user):
            raise DbaError(f"A service's user is a user name or number, not {user!r}.")
        return bool(self._define_service(component, _check_argv(argv), user=user))

    def logs(self, component: str, *, lines: int = 200) -> str:
        """The last lines of a component's log."""
        self._offers(CAP_LOGS)
        if not is_int(lines) or lines < 1:
            raise DbaError("`lines` is a positive number.")
        return self._logs(component, lines=lines)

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

    def _service(self, component: str, action: str) -> str:
        raise NotImplementedError

    def _logs(self, component: str, *, lines: int) -> str:
        raise NotImplementedError

    def _define_service(self, component: str, argv: list, *, user) -> bool:
        raise NotImplementedError
