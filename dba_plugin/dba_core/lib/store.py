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

"""Where deployment records and operation history are kept
(dba_plugin/docs/topology-manager-contract.md, section 9.4).

:class:`Store` is the interface, keyed by deployment id; a host may back it
with a database. :class:`FileStore` is the one this plugin uses:

* the records of every deployment on this machine in one file,
  ``deployments.json`` in the shell's plugin data folder, so that a
  deployment is found by its id and listed without its project file;
* each deployment's history next to its project file, in
  ``<name>.topology.history.jsonl``: one operation record per line, oldest
  first, at most :data:`HISTORY_LIMIT` per deployment. ``dba.edit_topology``
  keeps it out of git;
* each deployment's lock, while an operation runs, in ``locks/<id>.lock``
  next to the records file, created exclusively so that two operations
  cannot both take it, and renewed and released in place, so that neither
  writes over a lock another process took over. It locks out the
  operations of this machine; the lock on a node of the deployment
  (contract section 10.2), which locks out a colleague's too, comes with
  node access, and a host with a shared store locks there.
"""

# cSpell:ignore mysqlsh MariaDB jsonl

import functools
import json
import os
import secrets
import threading
from datetime import datetime, timezone

from dba_plugin.dba_core.lib.general import DbaError, as_dict
from dba_plugin.dba_core.lib.topology.document import FILE_SUFFIX, TopologyFileError, dumps, write_atomically

HISTORY_SUFFIX = ".topology.history.jsonl"
# What .gitignore gets, so that history stays on this machine.
GITIGNORE_PATTERNS = (f"*{HISTORY_SUFFIX}",)
HISTORY_LIMIT = 500
RECORDS_FILE = "deployments.json"
LOCKS_FOLDER = "locks"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# The files are read, changed and written back by the tasks of this process
# side by side - deploys of two targets, a lock renewal and its release -
# one at a time, so that no change is lost.
_guard = threading.RLock()


def _guarded(method):
    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        with _guard:
            return method(*args, **kwargs)
    return wrapper


class StoreError(DbaError):
    """The store cannot be read or written."""


LOCK_HELD_HINT = "Wait for it to end, or pass `break_lock` if it was left behind."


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


class Store:
    """Deployment records and history; see the module's docstring.

    A record holds ``deployment_id``, ``topology``, ``target``, ``vendor``,
    ``project``, ``topology_path``, ``design_revision`` and ``created``.
    """

    def get_record(self, deployment_id: str) -> dict | None:  # pragma: no cover - the interface
        raise NotImplementedError

    def put_record(self, deployment_id: str, record: dict) -> None:  # pragma: no cover
        raise NotImplementedError

    def delete_record(self, deployment_id: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def list_records(self) -> list:  # pragma: no cover
        raise NotImplementedError

    def append_history(self, deployment_id: str, record: dict) -> str:  # pragma: no cover
        raise NotImplementedError

    def update_history(self, deployment_id: str, record_id: str, changes: dict) -> None:  # pragma: no cover
        raise NotImplementedError

    def list_history(self, deployment_id: str, *, limit: int = 50, before: str | None = None) -> list:  # pragma: no cover
        raise NotImplementedError

    def get_lock(self, deployment_id: str) -> dict | None:  # pragma: no cover
        """The deployment's lock, expired or not; None where there is none."""
        raise NotImplementedError

    def take_lock(self, deployment_id: str, lock: dict, *, break_lock: bool = False) -> dict | None:  # pragma: no cover
        """Takes the deployment's lock: ``lock`` holds ``token``, ``holder``,
        ``kind``, ``action``, ``task_id``, ``started`` and ``expires``.

        Returns:
            dict: The lock it replaced - expired, or broken with
            ``break_lock`` - or None where there was none.

        Raises:
            LockHeld: An unexpired lock is held, and ``break_lock`` is not given.
        """
        raise NotImplementedError

    def update_lock(self, deployment_id: str, token: str, changes: dict) -> None:  # pragma: no cover
        """Changes the lock holding ``token`` - its expiry, its task; another one is left alone,
        also one that took the lock over while the change was made."""
        raise NotImplementedError

    def release_lock(self, deployment_id: str, token: str) -> None:  # pragma: no cover
        """Releases the lock holding ``token``; another one is left alone."""
        raise NotImplementedError


def companion_path(topology_path: str, suffix: str) -> str:
    """The path of a file kept next to a project file: its name with
    ``.topology.json`` replaced by the suffix."""
    base = topology_path[: -len(FILE_SUFFIX)] if topology_path.endswith(FILE_SUFFIX) else topology_path
    return base + suffix


def machine_records_path() -> str:
    """The records of this machine's deployments, in the shell's plugin data folder."""
    import mysqlsh

    folder = os.path.abspath(mysqlsh.plugin_manager.general.get_shell_user_dir("plugin_data", "dba_plugin"))
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, RECORDS_FILE)


def _read_text(path: str) -> str | None:
    """A file's text, or None where there is no file."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise StoreError(f"{path} cannot be read: {e}") from e


def _write_text(path: str, text: str) -> None:
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        write_atomically(path, text)
    except OSError as e:
        raise StoreError(f"{path} cannot be written: {e}") from e
    except TopologyFileError as e:
        raise StoreError(str(e)) from e


def _history_number(record_id) -> int:
    try:
        return int(str(record_id).rsplit("-", 1)[-1])
    except ValueError:
        return 0


def _parse_lock(text: str) -> dict:
    try:
        return as_dict(json.loads(text))
    except json.JSONDecodeError:
        return {}  # cut short by a crash: expired


def _create_exclusively(path: str, text: str) -> bool:
    """Creates a file with its whole content, only where there is none:
    written aside first and linked into place, so that no one reads it
    half written. False where the file is there."""
    new = f"{path}.{secrets.token_hex(8)}.new"
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.link(new, path)
        return True
    except FileExistsError:
        return False
    finally:
        os.remove(new)


def _remove_if_unchanged(path: str, expected: str) -> bool | None:
    """Removes the file at ``path`` only while it holds ``expected``: moved
    aside first, which only one process can do, and put back where what was
    moved is not what was read.

    Returns:
        None where the file is gone, else whether it held ``expected`` and
        was removed.
    """
    aside = f"{path}.{secrets.token_hex(8)}.old"
    try:
        os.rename(path, aside)
    except FileNotFoundError:
        return None
    try:
        if _read_text(aside) == expected:
            return True
        try:
            os.link(aside, path)
        except FileExistsError:
            pass
        return False
    finally:
        os.remove(aside)


def _rewrite_lock(path: str, token: str, change) -> str | None:
    """Changes the lock at ``path`` while it holds ``token``: ``change(lock)``
    is the new lock. Returns its text as written, or None where the lock is
    gone or another one's.

    The lock is rewritten in place, in the file that was read, never
    replaced by a new one: a takeover by another process moves that file
    aside before it checks what it moved, so a change written before the
    check makes the takeover put the lock back and read it again, and one
    written after it goes into the file moved away - never over the new
    lock. The new text is padded with spaces (JSON allows them) to the old
    length at least, so no one reads the old text's tail after it.
    """
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r+b") as f:
        seen = f.read()
        current = _parse_lock(seen.decode("utf-8", "replace"))
        if current.get("token") != token:
            return None
        text = dumps(change(current))
        data = text.encode("utf-8")
        data += b" " * (len(seen) - len(data))
        f.seek(0)
        f.write(data)
        return data.decode("utf-8")


class FileStore(Store):
    """The store of this machine, in files; see the module's docstring.

    Args:
        records_path (str): The records file; the shell's by default.
    """

    def __init__(self, records_path: str | None = None):
        self._records_path = records_path

    @property
    def records_path(self) -> str:
        return self._records_path or machine_records_path()

    # --- records -----------------------------------------------------------------

    def _records(self) -> dict:
        text = _read_text(self.records_path)
        if text is None:
            return {}
        try:
            return as_dict(as_dict(json.loads(text)).get("records"))
        except json.JSONDecodeError as e:
            raise StoreError(f"{self.records_path} cannot be read: {e}") from e

    def get_record(self, deployment_id: str) -> dict | None:
        return self._records().get(deployment_id)

    @_guarded
    def put_record(self, deployment_id: str, record: dict) -> None:
        records = self._records()
        record = {**record, "deployment_id": deployment_id}
        if records.get(deployment_id) != record:
            records[deployment_id] = record
            _write_text(self.records_path, dumps({"records": records}))

    @_guarded
    def delete_record(self, deployment_id: str) -> None:
        records = self._records()
        if records.pop(deployment_id, None) is not None:
            _write_text(self.records_path, dumps({"records": records}))

    def list_records(self) -> list:
        records = self._records()
        return [records[key] for key in sorted(records)]

    # --- history -----------------------------------------------------------------

    def _history_path(self, deployment_id: str) -> str:
        record = self.get_record(deployment_id)
        if not record or not record.get("topology_path"):
            raise StoreError(f"There is no deployment {deployment_id} on this machine.")
        return companion_path(record["topology_path"], HISTORY_SUFFIX)

    @staticmethod
    def _history(path: str) -> list:
        records = []
        for line in (_read_text(path) or "").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # a line cut short by a crash is lost, not the history
            if isinstance(record, dict):
                records.append(record)
        return records

    @staticmethod
    def _write_history(path: str, records: list) -> None:
        _write_text(path, "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in records))

    @_guarded
    def append_history(self, deployment_id: str, record: dict) -> str:
        path = self._history_path(deployment_id)
        records = self._history(path)
        mine = [r for r in records if r.get("deployment_id") == deployment_id]
        number = max((_history_number(r.get("id")) for r in mine), default=0) + 1
        record_id = f"op-{number:06d}"
        records.append({**record, "deployment_id": deployment_id, "id": record_id})
        overflow = len(mine) + 1 - HISTORY_LIMIT
        if overflow > 0:
            dropped = {id(r) for r in mine[:overflow]}
            records = [r for r in records if id(r) not in dropped]
        self._write_history(path, records)
        return record_id

    @_guarded
    def update_history(self, deployment_id: str, record_id: str, changes: dict) -> None:
        path = self._history_path(deployment_id)
        records = self._history(path)
        for record in records:
            if record.get("deployment_id") == deployment_id and record.get("id") == record_id:
                record.update(changes)
                self._write_history(path, records)
                return
        raise StoreError(f"The deployment {deployment_id} has no history record {record_id}.")

    def list_history(self, deployment_id: str, *, limit: int = 50, before: str | None = None) -> list:
        mine = [r for r in self._history(self._history_path(deployment_id))
                if r.get("deployment_id") == deployment_id]
        mine.reverse()
        if before is not None:
            cut = _history_number(before)
            mine = [r for r in mine if _history_number(r.get("id")) < cut]
        return mine[:limit]

    # --- the lock ------------------------------------------------------------------

    def _lock_path(self, deployment_id: str) -> str:
        if not isinstance(deployment_id, str) or not deployment_id or os.sep in deployment_id or "/" in deployment_id:
            raise StoreError(f"`{deployment_id}` is no deployment id.")
        return os.path.join(os.path.dirname(os.path.abspath(self.records_path)), LOCKS_FOLDER,
                            f"{deployment_id}.lock")

    def get_lock(self, deployment_id: str) -> dict | None:
        text = _read_text(self._lock_path(deployment_id))
        lock = None if text is None else _parse_lock(text)
        return None if lock_released(lock) else lock

    @_guarded
    def take_lock(self, deployment_id: str, lock: dict, *, break_lock: bool = False) -> dict | None:
        # Another process of this machine may take the same lock: the lock
        # appears whole or not at all, and a lock that ran out is moved aside
        # before it is replaced, which only one process can do.
        path = self._lock_path(deployment_id)
        text = dumps(lock)
        replaced = None
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            while True:
                if _create_exclusively(path, text):
                    return replaced
                seen = _read_text(path)
                if seen is None:
                    continue  # released meanwhile
                current = _parse_lock(seen)
                if not break_lock and not lock_released(current) and not lock_expired(current):
                    raise LockHeld(deployment_id, current)
                # None: released or moved aside by another process meanwhile;
                # False: replaced meanwhile by a lock that was not read, put back
                if _remove_if_unchanged(path, seen):
                    # a lock released, but not removed yet, is no lock
                    replaced = None if lock_released(current) else current
        except OSError as e:
            raise StoreError(f"The lock {path} cannot be created: {e}") from e

    @_guarded
    def update_lock(self, deployment_id: str, token: str, changes: dict) -> None:
        try:
            _rewrite_lock(self._lock_path(deployment_id), token, lambda current: {**current, **changes})
        except OSError as e:
            raise StoreError(f"The lock of the deployment {deployment_id} cannot be renewed: {e}") from e

    @_guarded
    def release_lock(self, deployment_id: str, token: str) -> None:
        # Marked released in place, which a takeover meanwhile cannot lose
        # (see _rewrite_lock), and left there: a released lock is no lock,
        # and the next one replaces it. Removing it would leave a moment
        # without the file, in which a lock taken over meanwhile is lost.
        try:
            _rewrite_lock(self._lock_path(deployment_id), token,
                          lambda current: {**current, "released": True, "expires": timestamp()})
        except OSError as e:
            raise StoreError(f"The lock of the deployment {deployment_id} cannot be released: {e}") from e


def ignore_in_git(folder: str) -> str | None:
    """Adds the store's file patterns to a folder's .gitignore.

    Returns:
        None when they are there, or a message saying why they could not be
        added.
    """
    path = os.path.join(folder, ".gitignore")
    try:
        text = _read_text(path) or ""
        present = {line.strip() for line in text.splitlines()}
        missing = [p for p in GITIGNORE_PATTERNS if p not in present]
        if missing:
            prefix = "" if not text or text.endswith("\n") else "\n"
            with open(path, "a", encoding="utf-8") as f:
                f.write(prefix + "".join(p + "\n" for p in missing))
    except (OSError, StoreError) as e:
        return (f"{path} could not be updated ({e}). Add {', '.join(GITIGNORE_PATTERNS)} to it, so that "
                "the deployments' history stays out of git.")
    return None
