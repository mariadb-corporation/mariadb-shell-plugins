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

"""Node access over SSH (dba_plugin/docs/topology-manager-contract.md,
section 9.1): commands, SFTP and systemd on a VM, through the shell's
``mysqlsh.open_ssh_session``.

* One session per node, opened at the first call and opened again after
  the connection was lost.
* **Host keys.** A node's host key - the one the tool made for it, as the
  project file holds it, or the one the record kept - is required to
  match: a changed key is :class:`HostKeyChanged` and nothing is sent.
  Without one, the first contact accepts the node's key, and
  :attr:`SshAccess.host_key` with :attr:`SshAccess.host_key_is_new` tell
  the caller to keep it; every later session of the access requires it.
  A jump host's key is handled the same way. Where the admin user is
  created over the vendor's login user, that bootstrap also gives the node
  a host key pair made here (:mod:`.host_keys`), when the caller asks for
  one: its session is the only one that takes the node's own key unchecked.
* **The login.** A key file - the private key of one of the design's public
  keys, found by :func:`find_key_file` - or else the keys of the SSH agent.
  No passphrase or password passes through here: the shell finds a key's
  passphrase in its secret store. As the admin user (``dba``); ``as_root``
  runs a command through ``sudo -n``. On a vendor whose VMs take no
  cloud-init user data, the first session that the admin user cannot open
  logs in as the vendor's login user (``root``) and creates the admin user
  with the design's keys and sudo (:func:`ensure_admin_user`).
* **Files.** ``put_file`` and ``put_local_file`` write over SFTP as the
  login user where it may, whole or not at all (a temporary name renamed,
  or linked for ``exclusive``). Where it may not - a root-owned folder, or
  another owner - the data goes to the admin user's work folder
  (:data:`STAGING_DIR`) and a root command moves it into place with its
  mode and owner, resolved by name on the node.
* **Services** are our own systemd units, ``dba-<component>.service``;
  logs come from the journal.
"""

# cSpell:ignore MariaDB mysqlsh sudoers visudo useradd getent journalctl nologin

import glob
import os
import re
import secrets
import shlex
import threading
import time
from typing import Callable, Optional

from dba_plugin.dba_core.lib.debian import UPDATE_LISTS, USE_ARCHIVE
from dba_plugin.dba_core.lib.access import host_keys
from dba_plugin.dba_core.lib.access.base import (CAPABILITIES, FileExists, FileMissing, NodeAccess, NodeTimeout,
                                                 NodeUnreachable, Result, RunningCommand, Transfer)
from dba_plugin.dba_core.lib.general import DbaError, key_material
from dba_plugin.dba_core.lib.topology import catalogue as cat

# The shell's SSH error codes (mysqlsh.Error.code).
SSH_UNREACHABLE = 54600
SSH_CONNECT_TIMEOUT = 54601
SSH_AUTH_FAILED = 54602
SSH_HOST_KEY_CHANGED = 54603
SSH_CONNECTION_LOST = 54604
SSH_COMMAND_TIMEOUT = 54605
SSH_CLOSED = 54606
SSH_EXISTS = 54607
SSH_NOT_FOUND = 54608
SSH_PERMISSION_DENIED = 54609
SSH_SFTP_ERROR = 54610
SSH_CANCELLED = 54611

# The admin user's work folder on a node: the deployment lock
# (access.node_lock), files on their way to where only root may write, and
# the server packages copied to the node.
WORK_DIR = "/var/lib/mariadb-dba"
STAGING_DIR = f"{WORK_DIR}/staging"

CONNECT_TIMEOUT = 15
CONNECT_ATTEMPTS = 3

_COMPONENT = re.compile(r"[a-z][a-z0-9_-]*")


class HostKeyChanged(DbaError):
    """A node answered with another host key than the one kept for it."""


class AuthenticationFailed(DbaError):
    """The node refused the login."""


class PermissionDenied(DbaError):
    """The login user may not read or write a file."""


def unit_name(component: str) -> str:
    """The systemd unit of a component on a VM."""
    if not isinstance(component, str) or not _COMPONENT.fullmatch(component):
        raise DbaError(f"{component!r} is no component name.")
    return f"dba-{component}.service"


def jump_name(jump: dict) -> str:
    """A jump host as the deployment record keeps its key: ``host:port``,
    an IPv6 address in brackets, as the ``jump_host`` setting writes it."""
    host = jump["host"]
    return f"{f'[{host}]' if ':' in host else host}:{jump.get('port') or 22}"


def find_key_file(public_keys, folder: Optional[str] = None) -> Optional[str]:
    """The private key file of this machine that belongs to one of the
    design's public keys: ``<name>`` next to a ``<name>.pub`` in ``~/.ssh``
    holding the same key. None where there is none: the SSH agent's keys are
    used then."""
    wanted = {key_material(key) for key in public_keys or ()} - {""}
    folder = folder or os.path.expanduser("~/.ssh")
    for public in sorted(glob.glob(os.path.join(folder, "*.pub"))):
        try:
            with open(public, encoding="utf-8") as f:
                material = key_material(f.read())
        except (OSError, UnicodeDecodeError):
            continue
        if material in wanted and os.path.isfile(public[:-4]):
            return public[:-4]
    return None


def host_key_changed(where: str) -> HostKeyChanged:
    """The refusal of a host that answered with another host key than the
    kept one, saying how to forget it."""
    return HostKeyChanged(f"{where} The host key is not the one kept when the host was first reached, so "
                          "nothing was sent to it: someone may be in between. If the host was replaced or "
                          "reinstalled, deploy with the option `forget_host_keys` naming it (a node by its "
                          "name, a jump host as `host:port`).")


def _ssh_code(error: BaseException) -> Optional[int]:
    code = getattr(error, "code", None)
    return code if isinstance(code, int) and SSH_UNREACHABLE <= code <= SSH_CANCELLED else None


def mapped_error(error: BaseException, where: str) -> BaseException:
    """The node access error of a shell SSH error; others as they are."""
    code = _ssh_code(error)
    text = f"{where}: {error}"
    if code in (SSH_UNREACHABLE, SSH_CONNECT_TIMEOUT, SSH_CLOSED):
        return NodeUnreachable(text)
    if code == SSH_CONNECTION_LOST:
        return NodeUnreachable(f"{text} Whether a command that ran had an effect is unknown.")
    if code == SSH_COMMAND_TIMEOUT:
        return NodeTimeout(text)
    if code == SSH_HOST_KEY_CHANGED:
        return host_key_changed(text)
    if code == SSH_AUTH_FAILED:
        return AuthenticationFailed(text)
    if code == SSH_EXISTS:
        return FileExists(text)
    if code == SSH_NOT_FOUND:
        return FileMissing(text)
    if code == SSH_PERMISSION_DENIED:
        return PermissionDenied(text)
    if code is not None:
        return DbaError(text)
    return error


# Moves a staged file into place as root: $1 the staged file, $2 the path,
# $3 the mode, $4 the owner (user[:group]), $5 "exclusive" or "replace". A
# temporary file in the target's folder gets the content, mode and owner,
# then is renamed - or, exclusive, hard linked - into place, so the file is
# never seen partly written or with the wrong owner. Exits 17 where an
# exclusive target is there.
_PLACE = r"""set -eu
staged=$1 path=$2 mode=$3 owner=$4 how=$5
tmp=$(mktemp -- "$(dirname -- "$path")/.dba.XXXXXXXX")
trap 'rm -f -- "$tmp" "$staged"' EXIT
cat -- "$staged" > "$tmp"
chmod -- "$mode" "$tmp"
chown -- "$owner" "$tmp"
if [ "$how" = exclusive ]; then
  if ! ln -T -- "$tmp" "$path" 2>/dev/null; then
    if [ -e "$path" ] || [ -L "$path" ]; then exit 17; fi
    ln -T -- "$tmp" "$path"
  fi
else
  mv -fT -- "$tmp" "$path"
fi
"""
_PLACE_EXISTS = 17

# Kills a unit's processes, as root: $1 the unit. The stop right after
# cancels the restart its Restart=on-abnormal schedules for the killed
# server (or, where systemd has not seen it end yet, waits for the end and
# leaves the unit down); in one command, so it runs well within RestartSec.
# No stop where the kill failed: that would be a clean shutdown. Then it is
# disabled, so that it stays down when the node boots.
_KILL = ('systemctl kill --signal=SIGKILL -- "$1" && systemctl stop -- "$1" && '
         'systemctl disable --quiet -- "$1"')

# Stops a unit, as root: $1 the unit. Disabled first, so that a node that
# goes down meanwhile does not start it again at boot. The `failed` of a
# unit that had failed - a Galera member that found no cluster at boot -
# is cleared, which a stop alone leaves.
_STOP = ('systemctl disable --quiet -- "$1" && systemctl stop -- "$1" && '
         '{ systemctl reset-failed -- "$1" 2>/dev/null || true; }')

# Takes a unit ($1) off the node, running or not.
_REMOVE = r"""set -eu
systemctl disable --now --quiet -- "$1"
rm -f -- "/etc/systemd/system/$1"
systemctl daemon-reload
systemctl reset-failed --quiet -- "$1" 2>/dev/null || true
"""

# Starts or restarts a unit, as root: $1 the unit, $2 which. Enabled once it
# started, so that it starts when the node boots.
_START = 'systemctl "$2" -- "$1" && systemctl enable --quiet -- "$1"'

# Creates the admin user, as root: $1 the user; its authorized keys on
# stdin. Installs sudo where the image has none, gives the user sudo
# without a password (checked with visudo before it is put in place), and
# replaces its authorized keys with the design's. Safe to repeat.
_ADMIN_USER = r"""set -eu
user=$1
keys=$(cat)
if ! command -v sudo >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  @UPDATE_LISTS@
  apt-get -q -y -o DPkg::Lock::Timeout=300 install --no-install-recommends sudo >/dev/null
fi
id -u "$user" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$user"
home=$(getent passwd "$user" | cut -d: -f6)
group=$(id -gn "$user")
install -d -m 0700 -o "$user" -g "$group" "$home/.ssh"
printf '%s\n' "$keys" > "$home/.ssh/.authorized_keys.dba"
chown "$user:$group" "$home/.ssh/.authorized_keys.dba"
chmod 0600 "$home/.ssh/.authorized_keys.dba"
mv -f "$home/.ssh/.authorized_keys.dba" "$home/.ssh/authorized_keys"
printf '%s ALL=(ALL) NOPASSWD:ALL\n' "$user" > /etc/sudoers.d/.90-dba-admin
chmod 0440 /etc/sudoers.d/.90-dba-admin
visudo -cqf /etc/sudoers.d/.90-dba-admin
mv -f /etc/sudoers.d/.90-dba-admin /etc/sudoers.d/90-dba-admin
""".replace("@UPDATE_LISTS@", UPDATE_LISTS)


# Installs the host key pair whose private key comes on stdin and whose
# public key is $1, in place of the node's own ed25519 one, and restarts
# sshd - waiting until it is up again - so that it serves it; the sessions
# open now (their processes stay) keep the key they were opened with.
_HOST_KEY = r"""set -eu
umask 077
cat > /etc/ssh/.ssh_host_ed25519_key.dba
printf '%s\n' "$1" > /etc/ssh/.ssh_host_ed25519_key.pub.dba
chmod 0600 /etc/ssh/.ssh_host_ed25519_key.dba
chmod 0644 /etc/ssh/.ssh_host_ed25519_key.pub.dba
mv -f /etc/ssh/.ssh_host_ed25519_key.dba /etc/ssh/ssh_host_ed25519_key
mv -f /etc/ssh/.ssh_host_ed25519_key.pub.dba /etc/ssh/ssh_host_ed25519_key.pub
systemctl try-restart ssh.service 2>/dev/null || systemctl try-restart sshd.service
"""


# Answers `exposed` where the node serves the ed25519 host key its cloud-init
# user data carried (the copy cloud-init keeps names its public key), else
# `own`. The VM's metadata service hands that user data to every process on
# the node, for the life of the VM, so a key made for the node there only
# ever checks the first session (contract 9.1).
_EXPOSED_HOST_KEY = r"""set -eu
data=/var/lib/cloud/instance/user-data.txt
key=/etc/ssh/ssh_host_ed25519_key.pub
if [ -r "$data" ] && [ -r "$key" ] && grep -qF -- "$(cut -d' ' -f2 "$key")" "$data"; then
  echo exposed
else
  echo own
fi
"""


def _open_ssh_session(options: dict):
    import mysqlsh

    return mysqlsh.open_ssh_session(options)


class SshAccess(NodeAccess):
    """Node access to a VM over SSH; see the module's docstring.

    Args:
        node (dict): The node, as :meth:`NodeProvider.nodes` answers it.
        user (str): Whom to log in as: the admin user.
        address (str): The address to reach it at; the node's public
            address, else its private one, without one.
        port (int): The SSH port.
        host_key (str): The host key kept for the node,
            ``SHA256:<base64>``; the first contact accepts it without one.
        key_file (str): The private key; the SSH agent's keys without one.
        jump (dict): A jump host to connect through: ``host``, and
            optionally ``port``, ``user``, ``key_file`` and ``host_key``; and
            ``node``, its name, where it is a node of the deployment.
        bootstrap_user (str): Where the VMs take no cloud-init user data:
            the vendor's login user, as whom the admin user is created when
            it cannot log in.
        public_keys (list): The design's public keys, for the admin user
            that ``bootstrap_user`` creates.
        on_host_key: Called with ``(host, key)`` when a host key is accepted
            on first contact - ``host`` None for the node, else the jump
            host as ``host:port`` - so that the caller keeps it.
        on_host_key_made: Called with the public key of a host key pair
            made here and installed on the node - by the bootstrap, or by
            :meth:`replace_exposed_host_key` - once it is; the caller keeps
            it. Without it the node's host keys are left alone.
        open_session: Opens a shell SSH session from its options;
            ``mysqlsh.open_ssh_session`` without one (tests give a fake).
        unreachable (str): Why the node cannot be reached, where that is
            known already: every call then says so, as for a node that does
            not answer. One without an address is such a node.
        repository (PackageServer): Where the node gets its packages, for one
            behind a management node.
        debian (str): The Debian archive the node uses in place of Debian's
            own.

    Attributes:
        host_key (str): The node's host key once a session was opened.
        host_key_is_new (bool): Whether it was accepted on first contact,
            so that the caller keeps it.
        jump_host_key (str): The jump host's, where there is one.
    """

    capabilities = CAPABILITIES

    def __init__(self, node: dict, *, user: str, address: Optional[str] = None, port: int = 22,
                 host_key: Optional[str] = None, key_file: Optional[str] = None, jump: Optional[dict] = None,
                 bootstrap_user: Optional[str] = None, public_keys=(), on_host_key: Optional[Callable] = None,
                 on_host_key_made: Optional[Callable] = None, open_session: Optional[Callable] = None,
                 unreachable: Optional[str] = None, repository=None,
                 debian: Optional[str] = None):
        super().__init__(node)
        self.repository = repository
        self.debian = debian
        self.address = address or node.get("public_address") or node.get("private_address")
        self.unreachable = unreachable or (
            None if self.address else f"The node `{node.get('name')}` has no address yet.")
        self.user = user
        self.port = port
        self.host_key = host_key
        self.host_key_is_new = False
        self.key_file = key_file
        self.jump = dict(jump) if jump else None
        self.jump_host_key = (jump or {}).get("host_key")
        self.bootstrap_user = bootstrap_user if bootstrap_user != user else None
        self.public_keys = list(public_keys or ())
        self._on_host_key = on_host_key
        self._on_host_key_made = on_host_key_made
        self._open_session = open_session or _open_ssh_session
        self._session = None
        self._session_lock = threading.Lock()
        self._work_dir_ready = False

    @property
    def name(self) -> str:
        return str(self.node.get("name") or self.address)

    def tunnel(self, local_port: int, port: int) -> Optional[str]:
        """The command that brings a port of the node's loopback address to
        this machine's; None for a node without an address."""
        if self.unreachable:
            return None
        words = ["ssh", "-N", "-L", f"{local_port}:127.0.0.1:{port}"]
        if self.key_file:
            words += ["-i", self.key_file]
        if self.jump:
            user, key_file = self.jump.get("user") or self.user, self.jump.get("key_file") or self.key_file
            if key_file:   # `-J` would not use the key given with `-i` for the jump host
                hop = shlex.join(["ssh", "-i", key_file, "-p", str(self.jump.get("port") or 22), "-W", "[%h]:%p",
                                  f"{user}@{self.jump['host']}"])
                words += ["-o", f"ProxyCommand={hop}"]
            else:
                words += ["-J", f"{user}@{jump_name(self.jump)}"]
        if self.port != 22:
            words += ["-p", str(self.port)]
        return shlex.join([*words, f"{self.user}@{self.address}"])

    # --- The session ------------------------------------------------------------------

    def _options(self, user: str) -> dict:
        options = {"host": self.address, "port": self.port, "user": user, "connectTimeout": CONNECT_TIMEOUT,
                   "connectAttempts": CONNECT_ATTEMPTS}
        if self.host_key:
            options["hostKey"] = self.host_key
        else:
            options["acceptNewHostKey"] = True
        if self.key_file:
            options["keyFile"] = self.key_file
        if self.jump:
            jump = {"host": self.jump["host"], "port": self.jump.get("port") or 22,
                    "user": self.jump.get("user") or user}
            if self.jump.get("key_file") or self.key_file:
                jump["keyFile"] = self.jump.get("key_file") or self.key_file
            if self.jump_host_key:
                jump["hostKey"] = self.jump_host_key
            else:
                jump["acceptNewHostKey"] = True
            options["jump"] = jump
        return options

    def _connect(self, user: str, keep: bool = True):
        """A new session as ``user``; with ``keep`` False the node's own host
        key, where none is kept, is taken for this session only."""
        if self.unreachable:
            raise NodeUnreachable(self.unreachable)
        try:
            session = self._open_session(self._options(user))
        except Exception as e:  # noqa: BLE001 - mapped, or raised as it is
            through = f" through the node `{self.jump['node']}`" if self.jump and self.jump.get("node") else ""
            raise mapped_error(e, f"Connecting to the node `{self.name}` ({self.address}){through} as {user}") from e
        try:
            if self.jump and not self.jump_host_key:
                self._kept(jump_name(self.jump), session.jump_host_key)
                self.jump_host_key = session.jump_host_key
            if not self.host_key and keep:
                self._kept(None, session.host_key)
                self.host_key, self.host_key_is_new = session.host_key, True
        except BaseException:
            # the caller refused a key: nothing goes over this session
            try:
                session.close()
            except Exception:  # noqa: BLE001 - the refusal is what counts
                pass
            raise
        return session

    def _kept(self, host: Optional[str], key: Optional[str]) -> None:
        """Hands a host key accepted on first contact to the caller, which
        refuses it (HostKeyChanged) where another key is kept for the host
        meanwhile."""
        if self._on_host_key is not None and key:
            self._on_host_key(host, key)

    def connect(self) -> str:
        """Opens the session, where it is not open, and answers the node's
        host key.

        Raises:
            NodeUnreachable: The node cannot be reached.
            HostKeyChanged: It answered with another host key than the kept one.
            AuthenticationFailed: It refused the login.
        """
        self._live_session()
        return self.host_key

    def _live_session(self):
        with self._session_lock:
            if self._session is None:
                try:
                    self._session = self._connect(self.user)
                except AuthenticationFailed:
                    if not self.bootstrap_user:
                        raise
                    self._bootstrap()
                    self._session = self._connect(self.user)
            return self._session

    def _bootstrap(self) -> None:
        """Creates the admin user, logged in as the vendor's login user, and
        - where the caller asks for it - gives the node a host key pair made
        here, which every later session requires."""
        if not self.public_keys:
            raise DbaError(f"The admin user {self.user} on `{self.name}` cannot be created without the design's "
                           "public keys.")
        making = self._on_host_key_made is not None
        # a node whose key is made here is reached unchecked this once: it is new
        login = self._connect(self.bootstrap_user, keep=not making)
        pair = host_keys.new_pair() if making else None
        try:
            if self.debian:   # what follows installs sudo, and the node may reach no other archive
                login.run(["sh", "-c", USE_ARCHIVE, "sh", self.debian], {"timeout": 60})
            answer = login.run(["sh", "-c", _ADMIN_USER, "sh", self.user],
                               {"stdin": "\n".join(self.public_keys).encode(), "timeout": 600})
            if answer["exitCode"] != 0:
                raise DbaError(f"The admin user {self.user} could not be created on `{self.name}`: "
                               f"{_text(answer['stderr'])}")
            if pair is not None:
                answer = login.run(["sh", "-c", _HOST_KEY, "sh", pair.public],
                                   {"stdin": pair.private.encode(), "timeout": 120})
                if answer["exitCode"] != 0:
                    raise DbaError(f"The host key of `{self.name}` could not be installed: "
                                   f"{_text(answer['stderr'])}")
                # kept once the node has it: kept before, a failed install
                # would leave a key the node never serves, refusing it for good
                self._on_host_key_made(pair.public)
                self.host_key = host_keys.fingerprint(pair.public)
        except DbaError:
            raise
        except Exception as e:  # noqa: BLE001
            raise mapped_error(e, f"Creating the admin user on `{self.name}`") from e
        finally:
            login.close()

    def replace_exposed_host_key(self) -> bool:
        """Gives the node a host key pair made here in place of the one its
        cloud-init user data carried, which the VM's metadata service serves
        to every process on it: over a session that key checked, so that it
        checks only that first one. The new public key is handed to the
        caller (``on_host_key_made``) once the node serves it, and required
        from then on. Safe to repeat: a node serving a key of its own is
        left as it is.

        Returns:
            bool: Whether the key was replaced.

        Raises:
            DbaError: The check or the install failed.
        """
        if self._on_host_key_made is None or not self.host_key:
            return False   # nothing to keep it, or a key nobody made for it
        found = self._root(["sh", "-c", _EXPOSED_HOST_KEY], "Checking the host key")
        if found.stdout.strip() != b"exposed":
            return False
        pair = host_keys.new_pair()
        self._root(["sh", "-c", _HOST_KEY, "sh", pair.public], "Replacing the host key",
                   stdin=pair.private.encode(), timeout=120)
        # kept once the node serves it, as the bootstrap does
        self._on_host_key_made(pair.public)
        self.host_key = host_keys.fingerprint(pair.public)
        return True

    def _call(self, what: str, method: str, *args):
        """Calls a method of the session, mapping the shell's errors; a lost
        session is opened again by the next call."""
        session = self._live_session()
        try:
            return getattr(session, method)(*args)
        except Exception as e:  # noqa: BLE001
            if _ssh_code(e) in (SSH_CONNECTION_LOST, SSH_CLOSED):
                self._drop(session)
            raise mapped_error(e, f"{what} on `{self.name}`") from e

    def _drop(self, session) -> None:
        with self._session_lock:
            if self._session is session:
                self._session = None

    def close(self) -> None:
        with self._session_lock:
            session, self._session = self._session, None
        if session is not None:
            session.close()

    # --- Commands ---------------------------------------------------------------------

    def _argv(self, argv: list, env: Optional[dict], as_root: bool) -> tuple:
        """The command line and the environment to pass: as root through
        ``sudo -n``, which resets the environment, so the variables go to
        ``env`` behind it."""
        if not as_root or self.user == "root":
            return argv, env
        assignments = ["env", "--", *(f"{k}={v}" for k, v in env.items())] if env else []
        return ["sudo", "-n", "--", *assignments, *argv], None

    def _run(self, argv, *, stdin, env, timeout, component, as_root) -> Result:
        argv, env = self._argv(argv, env, as_root)
        options = {key: value for key, value in (("stdin", stdin), ("env", env), ("timeout", timeout))
                   if value is not None}
        started = time.monotonic()
        answer = self._call(f"Running `{argv[0]}`", "run", argv, options)
        return Result(answer["exitCode"], answer["stdout"] or b"", answer["stderr"] or b"",
                      time.monotonic() - started)

    def _root(self, argv: list, what: str, *, stdin: Optional[bytes] = None, timeout: Optional[float] = None,
              ok=(0,)) -> Result:
        """A root command that must succeed."""
        result = self.run(argv, stdin=stdin, timeout=timeout, as_root=True)
        if result.exit_code not in ok:
            raise DbaError(f"{what} failed on `{self.name}`: {_text(result.stderr or result.stdout)}")
        return result

    def _run_offline(self, component, argv, *, stdin, env, timeout, as_root) -> Result:
        if self._service(component, "status") == "running":
            raise DbaError(f"`{component}` runs on `{self.name}`: stop it before running a command on its files.")
        return self._run(argv, stdin=stdin, env=env, timeout=timeout, component=component, as_root=as_root)

    def _start(self, argv, *, stdin, env, component, as_root, on_output) -> RunningCommand:
        argv, env = self._argv(argv, env, as_root)
        options = {key: value for key, value in (("env", env), ("onOutput", on_output)) if value is not None}
        command = SshCommand(self, self._call(f"Starting `{argv[0]}`", "start", argv, options))
        if stdin is not None:
            command.write(stdin)
            command.close_stdin()
        return command

    # --- Files ------------------------------------------------------------------------

    def _owned_by_login(self, owner: Optional[str]) -> bool:
        return owner is None or owner == self.user

    def ensure_work_dir(self) -> None:
        """Creates the admin user's work folder (:data:`WORK_DIR`), with
        :data:`STAGING_DIR` in it, readable by the admin user alone."""
        if not self._work_dir_ready:
            self._root(["install", "-d", "-m", "0700", "-o", self.user, WORK_DIR, STAGING_DIR],
                       "Creating the work folder")
            self._work_dir_ready = True

    def _place(self, staged: str, path: str, mode: int, owner: Optional[str], exclusive: bool) -> None:
        """Moves a staged file into place as root (see :data:`_PLACE`)."""
        result = self._root(["sh", "-c", _PLACE, "sh", staged, path, f"{mode:04o}", owner or self.user,
                             "exclusive" if exclusive else "replace"],
                            f"Writing {path}", ok=(0, _PLACE_EXISTS))
        if result.exit_code == _PLACE_EXISTS:
            raise FileExists(f"{path} exists on `{self.name}`.")

    def _staging_path(self) -> str:
        self.ensure_work_dir()
        return f"{STAGING_DIR}/{secrets.token_hex(8)}"

    def _put_file(self, path, data, *, mode, owner, component, exclusive) -> None:
        if self._owned_by_login(owner):
            try:
                self._call(f"Writing {path}", "write_file", path, data,
                           {"mode": mode, "exclusive": exclusive, "atomic": True})
                return
            except PermissionDenied:
                pass  # a folder only root writes: through the staging folder
        staged = self._staging_path()
        self._call(f"Writing {staged}", "write_file", staged, data, {"mode": 0o600, "exclusive": True})
        self._place(staged, path, mode, owner, exclusive)

    def _get_file(self, path, *, component) -> bytes:
        try:
            return self._call(f"Reading {path}", "read_file", path)
        except PermissionDenied:
            pass
        result = self.run(["cat", "--", path], as_root=True)
        if result.exit_code != 0:
            error = _text(result.stderr)
            raise (FileMissing if "No such file" in error else DbaError)(f"Reading {path} on `{self.name}`: {error}")
        return result.stdout

    def _put_local_file(self, local_path, path, *, mode, owner, component, exclusive, on_progress) -> Transfer:
        direct = self._owned_by_login(owner) and self.run(["test", "-w", os.path.dirname(path) or "/"]).ok
        target = path if direct else self._staging_path()
        options = {"mode": mode if direct else 0o600, "atomic": True, "exclusive": exclusive or not direct}
        if on_progress is not None:
            options["onProgress"] = on_progress
        transfer = self._call(f"Copying {local_path}", "start_upload", local_path, target, options)
        finish = None if direct else (lambda: self._place(target, path, mode, owner, exclusive))
        return SshTransfer(self, path, transfer, finish)

    def files(self) -> "SftpFiles":
        """The node's files over SFTP, for :class:`~..lock_file.LockFile`."""
        return SftpFiles(self)

    # --- Services ---------------------------------------------------------------------

    def _service(self, component, action, *, at_boot=True) -> str:
        unit = unit_name(component)
        if action == "status":
            # as root: without D-Bus only root reaches systemd
            answer = self.run(["systemctl", "show", "--property=LoadState,ActiveState,SubState", "--", unit],
                              as_root=True)
            if not answer.ok:
                return "unknown"
            show = _text(answer.stdout)
            # one started again after each error would else never read `failed`, as its container does
            if cat.monitoring_component(component) and "SubState=auto-restart" in show:
                return "failed"
            return service_state(show)
        # a kill stops the unit at once: its Restart=on-abnormal would start the server again
        script = {"kill": _KILL, "stop": _STOP}.get(action, _START if at_boot else None)
        argv = ["sh", "-c", script, "sh", unit, action] if script else ["systemctl", action, "--", unit]
        result = self._root(argv, f"`systemctl {action}` of {unit}")
        return _text(result.stdout + result.stderr)

    def _starts_at_boot(self, component) -> bool:
        answer = self.run(["systemctl", "is-enabled", "--", unit_name(component)], as_root=True)
        return _text(answer.stdout) == "enabled"   # exit code 1 where it is not

    def _start_at_boot(self, component) -> None:
        unit = unit_name(component)
        self._root(["systemctl", "enable", "--quiet", "--", unit], f"`systemctl enable` of {unit}")

    def _stay_down_at_boot(self, component) -> bool:
        if not self._starts_at_boot(component):
            return False
        unit = unit_name(component)
        self._root(["systemctl", "disable", "--quiet", "--", unit], f"`systemctl disable` of {unit}")
        return True

    def _define_service(self, component, argv, *, user) -> bool:
        # the unit's text and its install are the VM install step's
        from dba_plugin.dba_core.lib import vm_install

        return vm_install.define_service(self, component, argv, user)

    def _service_defined(self, component, argv, *, user, image) -> bool:
        from dba_plugin.dba_core.lib import vm_install

        return vm_install.service_defined(self, component, argv, user)

    def _remove_service(self, component) -> bool:
        if self._service(component, "status") == "missing":
            return False
        unit = unit_name(component)
        self._root(["sh", "-c", _REMOVE, "sh", unit], f"Removing {unit}")
        return True

    def _run_for(self, component, argv, seconds, *, files, user, image) -> None:
        """A transient unit, which systemd ends after its time and, with
        ``--collect``, forgets however it ended; its log stays in the journal."""
        self._end_run(component)
        for path, data in files.items():
            self.put_file(path, data, mode=0o644, owner="root:root")
        unit = unit_name(component)
        self._root(["systemd-run", f"--unit={unit}", "--collect", "--quiet", "--service-type=exec",
                    f"--property=RuntimeMaxSec={seconds}", *([f"--uid={user}"] if user else []), "--", *argv],
                   f"Starting {unit}")

    def _end_run(self, component) -> bool:
        if self._service(component, "status") == "missing":
            return False
        unit = unit_name(component)
        # 5: not loaded, as one that ended by itself since is gone
        self._root(["systemctl", "stop", "--", unit], f"`systemctl stop` of {unit}", ok=(0, 5))
        return True

    def _logs(self, component, *, lines) -> str:
        return self.journal([unit_name(component)], lines)

    def journal(self, units, lines: int) -> str:
        """The last lines systemd kept of the units' output, together."""
        names = [word for unit in units for word in ("--unit", unit)]
        result = self._root(["journalctl", *names, "--lines", str(lines), "--no-pager", "--output", "short-iso"],
                            "Reading the journal")
        return _text(result.stdout)


def service_state(show: str) -> str:
    """A component state of what ``systemctl show`` says of its unit."""
    values = dict(line.split("=", 1) for line in show.splitlines() if "=" in line)
    if values.get("LoadState") == "not-found":
        return "missing"
    return {"active": "running", "reloading": "running", "inactive": "stopped",
            "failed": "failed"}.get(values.get("ActiveState"), "unknown")


def _text(data) -> str:
    return (data or b"").decode("utf-8", "replace").strip() if isinstance(data, bytes) else str(data or "").strip()


class SshCommand(RunningCommand):
    """A command running over SSH; see :class:`RunningCommand`."""

    def __init__(self, access: SshAccess, command):
        self._access = access
        self._command = command

    def _call(self, method: str, *args):
        try:
            return getattr(self._command, method)(*args)
        except Exception as e:  # noqa: BLE001
            raise mapped_error(e, f"A command on `{self._access.name}`") from e

    def write(self, data: bytes) -> None:
        if not isinstance(data, bytes):
            raise DbaError("What is written to a command is bytes.")
        self._call("write", data)

    def close_stdin(self) -> None:
        self._call("close_stdin")

    def read_new(self, timeout: float = 0) -> dict:
        got = self._call("read_new", timeout)
        return {"stdout": got["stdout"] or b"", "stderr": got["stderr"] or b"", "eof": bool(got["eof"])}

    def poll(self) -> dict:
        return command_state(self._call("poll"))

    def wait(self, timeout: Optional[float] = None) -> Optional[dict]:
        state = self._call("wait", timeout)
        return None if state is None else command_state(state)

    def cancel(self) -> None:
        self._call("cancel")


def command_state(state) -> dict:
    """:data:`~.base.COMMAND_STATE_KEYS` of the shell's command status."""
    return {"running": bool(state["running"]), "exit_code": state["exitCode"], "exit_signal": state["exitSignal"],
            "cancelled": bool(state["cancelled"]), "stdout_bytes": state["stdoutBytes"],
            "stderr_bytes": state["stderrBytes"], "elapsed": state["elapsed"],
            "last_output_at": state["lastOutputAt"]}


class SshTransfer(Transfer):
    """A copy to a node over SFTP; see :class:`Transfer`. Where the file
    went to the staging folder, it is moved into place once it arrived, and
    is ``running`` until then."""

    def __init__(self, access: SshAccess, path: str, transfer, finish: Optional[Callable]):
        self._access = access
        self._path = path
        self._transfer = transfer
        self._finish = finish
        self._finished = finish is None
        self._error = None

    def _state(self, state) -> dict:
        answer = {"state": state["state"], "bytes_done": state["bytesDone"], "bytes_total": state["bytesTotal"],
                  "elapsed": state["elapsed"], "error": state["error"] or None}
        if answer["state"] == "done" and not self._finished:
            answer["state"] = "failed" if self._error else "running"
            answer["error"] = self._error
        return answer

    def poll(self) -> dict:
        return self._state(self._transfer.poll())

    def wait(self, timeout: Optional[float] = None) -> Optional[dict]:
        try:
            state = self._transfer.wait(timeout)
        except Exception as e:  # noqa: BLE001
            raise mapped_error(e, f"Copying {self._path} to `{self._access.name}`") from e
        if state is None:
            return None
        if state["state"] == "done" and not self._finished:
            try:
                self._finish()
            except DbaError as e:
                self._error = str(e)
                raise
            self._finished = True
        return self._state(state)

    def cancel(self) -> None:
        self._transfer.cancel()


class SftpFiles:
    """The file operations of :class:`~..lock_file.Files` on a node, over
    SFTP as the login user."""

    def __init__(self, access: SshAccess):
        self._access = access

    def _call(self, what: str, method: str, *args):
        return self._access._call(what, method, *args)

    def create(self, path, data):
        try:
            self._call(f"Creating {path}", "write_file", path, data, {"mode": 0o600, "exclusive": True})
            return True
        except FileExists:
            return False

    def read(self, path):
        try:
            return self._call(f"Reading {path}", "read_file", path)
        except FileMissing:
            return None

    def link(self, path, new_path):
        try:
            self._call(f"Linking {path}", "link", path, new_path)
            return True
        except FileExists:
            return False

    def rename(self, path, new_path):
        try:
            self._call(f"Renaming {path}", "rename", path, new_path, {"overwrite": False})
            return True
        except FileMissing:
            return False

    def overwrite(self, path, data):
        try:
            self._call(f"Writing {path}", "write_file", path, data, {"mustExist": True, "truncate": False})
            return True
        except FileMissing:
            return False

    def remove(self, path):
        try:
            self._call(f"Removing {path}", "remove", path)
        except FileMissing:
            pass
