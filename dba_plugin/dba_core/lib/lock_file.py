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

"""A deployment's lock in a file (dba_plugin/docs/topology-manager-contract.md,
section 10.2): the protocol, over a few file operations, so that the store's
lock on this machine (:class:`~.store.FileStore`, local files) and the lock on
a node (:mod:`.access.node_lock`, over SFTP) are the same code.

A lock is a JSON object holding ``token``, ``holder``, ``kind``, ``action``,
``task_id``, ``started`` and ``expires``. The protocol keeps two names of
one file: the lock's path, and the holder's own name next to it,
``<path>.<token>``, which no one else writes.

* **Take**: the lock is written whole under the holder's name, then hard
  linked to the lock's path, which fails where a lock is there: two callers
  cannot both succeed, and no one reads a lock half written. A lock that
  expired or was released (or any, with ``break_lock``) is moved aside to a
  name of the caller's own first - which only one caller can do - and the
  caller checks that what it moved is the lock it read; if not, it links it
  back and reads again. The former holder's name is then removed.
* **Renew and release** write in place, under the holder's own name, from
  offset 0 without truncating (padded with spaces, which JSON allows, to
  the old length at least): while the lock is held that is the file at the
  lock's path; once it was taken over, it is the file moved aside, so a
  renewal or release never writes over another caller's lock. A takeover
  that moved the file before a renewal was written sees other content than
  it read, puts the lock back and reads it again.
* A release marks the lock ``"released": true`` and leaves the file at the
  lock's path: removing it would open a moment without a lock, in which a
  takeover's lock is lost. A released lock is no lock, whatever its expiry
  says (a clock moved back), and the next take replaces it.
"""

# cSpell:ignore MariaDB

import json
import os
import re
import secrets
from datetime import datetime, timezone

from dba_plugin.dba_core.lib.general import DbaError, as_dict
from dba_plugin.dba_core.lib.topology.document import dumps

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
LOCK_MINUTES = 15
LOCK_HELD_HINT = "Wait for it to end, or pass `break_lock` if it was left behind."
# A token becomes part of a file name: it is kept to these characters.
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}")


class LockHeld(DbaError):
    """Another operation holds a deployment's lock; ``lock`` is that lock."""

    def __init__(self, deployment_id: str, lock: dict):
        self.lock = lock
        super().__init__(f"{lock_text(lock)} on the deployment {deployment_id}, so no other operation can start. "
                         f"{LOCK_HELD_HINT}")


def timestamp(moment: datetime | None = None) -> str:
    """A moment, UTC, as records and locks keep it."""
    return (moment or datetime.now(timezone.utc)).strftime(TIME_FORMAT)


def lock_expired(lock, now: datetime | None = None) -> bool:
    """Whether a lock has run out, or cannot be read."""
    try:
        expires = datetime.strptime(str(as_dict(lock).get("expires")), TIME_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return expires <= (now or datetime.now(timezone.utc))


def lock_released(lock) -> bool:
    """Whether a lock was released: marked so in place, it is no lock, even
    where the clock moved back behind its ``expires``."""
    return bool(as_dict(lock).get("released"))


def lock_text(lock: dict) -> str:
    """Who holds a lock, for a message."""
    lock = as_dict(lock)
    task = f", task {lock['task_id']}" if lock.get("task_id") else ""
    return (f"{lock.get('holder') or 'Someone'} runs `{lock.get('action') or 'an operation'}` since "
            f"{lock.get('started') or 'a moment unknown'}{task}")


def parse_lock(data: bytes | None) -> dict:
    """A lock as read; {} - expired - where it was cut short by a crash."""
    try:
        return as_dict(json.loads((data or b"").decode("utf-8")))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}


class Files:
    """The file operations the protocol needs, on one file system.

    Errors other than the answers named here are raised as the
    implementation raises them.
    """

    def create(self, path: str, data: bytes) -> bool:  # pragma: no cover - the interface
        """Creates a file with its content, only where there is none; False where it is there."""
        raise NotImplementedError

    def read(self, path: str) -> bytes | None:  # pragma: no cover
        """A whole file; None where there is none."""
        raise NotImplementedError

    def link(self, path: str, new_path: str) -> bool:  # pragma: no cover
        """Hard links a file to a new name; False where that name is taken."""
        raise NotImplementedError

    def rename(self, path: str, new_path: str) -> bool:  # pragma: no cover
        """Moves a file to a name no one else uses; False where the file is gone."""
        raise NotImplementedError

    def overwrite(self, path: str, data: bytes) -> bool:  # pragma: no cover
        """Writes into an existing file from offset 0, leaving what follows;
        False where the file is gone."""
        raise NotImplementedError

    def remove(self, path: str) -> None:  # pragma: no cover
        """Removes a file; one that is gone already is fine."""
        raise NotImplementedError


class LocalFiles(Files):
    """:class:`Files` on this machine."""

    def create(self, path, data):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return True

    def read(self, path):
        try:
            with open(path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def link(self, path, new_path):
        try:
            os.link(path, new_path)
            return True
        except FileExistsError:
            return False

    def rename(self, path, new_path):
        try:
            os.rename(path, new_path)
            return True
        except FileNotFoundError:
            return False

    def overwrite(self, path, data):
        try:
            fd = os.open(path, os.O_WRONLY)
        except FileNotFoundError:
            return False
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return True

    def remove(self, path):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _token(lock) -> str | None:
    token = as_dict(lock).get("token")
    return token if isinstance(token, str) and _TOKEN.fullmatch(token) else None


class LockFile:
    """A deployment's lock at one path; see the module's docstring.

    Args:
        files (Files): The file system it is on.
        path (str): The lock's path; its folder exists.
        deployment_id (str): Whose lock it is, for messages.
    """

    def __init__(self, files: Files, path: str, deployment_id: str):
        self.files = files
        self.path = path
        self.deployment_id = deployment_id

    def _own(self, token) -> str:
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise DbaError(f"A lock's token is up to 64 letters, digits, `-` and `_`, not {token!r}.")
        return f"{self.path}.{token}"

    def get(self) -> dict | None:
        """The lock, expired or not; None where there is none or it was released."""
        data = self.files.read(self.path)
        lock = None if data is None else parse_lock(data)
        return None if lock_released(lock) else lock

    def take(self, lock: dict, *, break_lock: bool = False) -> dict | None:
        """Takes the lock.

        Returns:
            dict: The lock it replaced - expired, or broken with
            ``break_lock`` - or None where there was none.

        Raises:
            LockHeld: An unexpired lock is held, and ``break_lock`` is not given.
        """
        own = self._own(lock.get("token"))
        if not self.files.create(own, dumps(lock).encode("utf-8")):
            raise DbaError(f"The lock token {lock['token']} is in use already.")
        replaced = None
        taken = False
        try:
            while not (taken := self.files.link(own, self.path)):
                seen = self.files.read(self.path)
                if seen is None:
                    continue  # moved aside by another caller meanwhile
                current = parse_lock(seen)
                if not break_lock and not lock_released(current) and not lock_expired(current):
                    raise LockHeld(self.deployment_id, current)
                if self._remove_if_unchanged(seen):
                    replaced = None if lock_released(current) else current
                    former = _token(current)
                    if former and former != lock["token"]:
                        self.files.remove(f"{self.path}.{former}")
            return replaced
        finally:
            if not taken:
                try:
                    self.files.remove(own)
                except (OSError, DbaError):
                    pass  # what stopped the take is the error to raise; the name is the caller's own

    def _remove_if_unchanged(self, expected: bytes) -> bool:
        """Removes the lock only while it holds ``expected``: moved aside
        first, which only one caller can do, and linked back where what was
        moved is not what was read. False where it was gone or changed."""
        aside = f"{self.path}.{secrets.token_hex(8)}.old"
        if not self.files.rename(self.path, aside):
            return False
        try:
            if self.files.read(aside) == expected:
                return True
            self.files.link(aside, self.path)  # a lock there meanwhile is newer: it stays
            return False
        finally:
            self.files.remove(aside)

    def _rewrite(self, token: str, change) -> None:
        """Writes ``change(lock)`` in place under the holder's own name; a
        lock that is gone or another's is left alone."""
        own = self._own(token)
        seen = self.files.read(own)
        current = parse_lock(seen)
        if seen is None or current.get("token") != token:
            return
        data = dumps(change(current)).encode("utf-8")
        self.files.overwrite(own, data + b" " * (len(seen) - len(data)))

    def update(self, token: str, changes: dict) -> None:
        """Changes the lock holding ``token`` - its expiry, its task; another
        one is left alone, also one that took the lock over meanwhile."""
        self._rewrite(token, lambda current: {**current, **changes})

    def release(self, token: str) -> None:
        """Releases the lock holding ``token``; another one is left alone."""
        self._rewrite(token, lambda current: {**current, "released": True, "expires": timestamp()})
        self.files.remove(self._own(token))
