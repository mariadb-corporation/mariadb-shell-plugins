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
  next to the records file, kept by the protocol of :mod:`.lock_file`
  (shared with the lock on a node, :mod:`.access.node_lock`). It locks out
  the operations of this machine; the lock on a node locks out a
  colleague's too, and a host with a shared store locks there.
"""

# cSpell:ignore mysqlsh MariaDB jsonl

import contextlib
import functools
import json
import os
import re
import threading

from dba_plugin.dba_core.lib.general import DbaError, as_dict
from dba_plugin.dba_core.lib.lock_file import (  # noqa: F401 - the lock's terms, as callers know them
    LOCK_HELD_HINT, TIME_FORMAT, LocalFiles, LockFile, LockHeld, lock_expired, lock_released, lock_text, timestamp)
from dba_plugin.dba_core.lib.topology.document import FILE_SUFFIX, TopologyFileError, dumps, write_atomically

HISTORY_SUFFIX = ".topology.history.jsonl"
# What .gitignore gets, so that history stays on this machine.
GITIGNORE_PATTERNS = (f"*{HISTORY_SUFFIX}",)
HISTORY_LIMIT = 500
RECORDS_FILE = "deployments.json"
LOCKS_FOLDER = "locks"
CERTIFICATES_FOLDER = "certificates"
HOST_KEYS_FILE = "host-keys.json"
_LOCAL_FILES = LocalFiles()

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

    def keep_trusted(self, deployment_id: str, certificates: str) -> str | None:
        """Keeps the certificates of the authorities a deployment's nodes
        trust (public, PEM) as a file for SQL clients (contract 10.3);
        answers its path, None where the store keeps no files."""
        return None

    def get_host_keys(self, deployment_id: str, revision) -> dict:
        """The host keys this machine met for a deployment it has no record
        of (one deployed from another machine, reached through its project
        file) while the file's entry held the design revision ``revision``:
        ``host_keys`` by node, ``jump_host_keys`` by ``host:port``. Those
        met under another revision do not count: a deploy elsewhere may have
        made the nodes again. A record keeps its own; empty where the store
        keeps none."""
        return {}

    def keep_host_key(self, deployment_id: str, revision, field: str, name: str, key: str) -> None:
        """Keeps a host key met for a deployment without a record, under the
        design revision of the file's entry: ``field`` ``host_keys`` or
        ``jump_host_keys``; one kept already stays, those kept under another
        revision go. A record, once :meth:`put_record` makes it, ends them."""

    def forget_host_keys(self, deployment_id: str, names: dict) -> None:
        """Drops host keys kept by :meth:`keep_host_key`: ``names`` holds
        the names to drop, by field."""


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


def _read_json(path: str, key: str) -> dict:
    """The object under ``key`` in a JSON file of the store; empty where the
    file does not exist."""
    text = _read_text(path)
    if text is None:
        return {}
    try:
        return as_dict(as_dict(json.loads(text)).get(key))
    except json.JSONDecodeError as e:
        raise StoreError(f"{path} cannot be read: {e}") from e


def _write_json(path: str, key: str, value: dict) -> None:
    _write_text(path, dumps({key: value}))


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

    @property
    def _folder(self) -> str:
        return os.path.dirname(os.path.abspath(self.records_path))

    def _records(self) -> dict:
        return _read_json(self.records_path, "records")

    def get_record(self, deployment_id: str) -> dict | None:
        return self._records().get(deployment_id)

    @_guarded
    def put_record(self, deployment_id: str, record: dict) -> None:
        records = self._records()
        kept = self._host_keys() if deployment_id not in records else {}
        record = {**record, "deployment_id": deployment_id}
        if records.get(deployment_id) != record:
            records[deployment_id] = record
            _write_json(self.records_path, "records", records)
        if kept.pop(deployment_id, None) is not None:   # the record keeps them from now on
            _write_json(self._host_keys_path, "deployments", kept)

    @_guarded
    def delete_record(self, deployment_id: str) -> None:
        records = self._records()
        if records.pop(deployment_id, None) is not None:
            _write_json(self.records_path, "records", records)
        with contextlib.suppress(FileNotFoundError):
            os.remove(self._trusted_path(deployment_id))
        kept = self._host_keys()
        if kept.pop(deployment_id, None) is not None:
            _write_json(self._host_keys_path, "deployments", kept)

    # --- host keys of deployments without a record ----------------------------------

    @property
    def _host_keys_path(self) -> str:
        return os.path.join(self._folder, HOST_KEYS_FILE)

    def _host_keys(self) -> dict:
        return _read_json(self._host_keys_path, "deployments")

    def get_host_keys(self, deployment_id: str, revision) -> dict:
        mine = as_dict(self._host_keys().get(deployment_id))
        return mine if mine.get("design_revision") == revision else {}

    @_guarded
    def keep_host_key(self, deployment_id: str, revision, field: str, name: str, key: str) -> None:
        kept = self._host_keys()
        mine = as_dict(kept.get(deployment_id))
        if mine.get("design_revision") != revision:
            mine = {"design_revision": revision}
        if as_dict(mine.get(field)).get(name) is None:
            kept[deployment_id] = {**mine, field: {**as_dict(mine.get(field)), name: key}}
            _write_json(self._host_keys_path, "deployments", kept)

    @_guarded
    def forget_host_keys(self, deployment_id: str, names: dict) -> None:
        kept = self._host_keys()
        mine = as_dict(kept.get(deployment_id))
        left = {**mine, **{field: {name: key for name, key in as_dict(mine.get(field)).items() if name not in forgotten}
                           for field, forgotten in names.items() if field in mine}}
        if left != mine:
            kept[deployment_id] = left
            _write_json(self._host_keys_path, "deployments", kept)

    def _trusted_path(self, deployment_id: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", str(deployment_id)) or str(deployment_id).startswith("."):
            raise StoreError(f"{deployment_id!r} is no deployment id.")
        return os.path.join(self._folder, CERTIFICATES_FOLDER,
                            f"{deployment_id}-ca.pem")

    def keep_trusted(self, deployment_id: str, certificates: str) -> str | None:
        path = self._trusted_path(deployment_id)
        if _read_text(path) != certificates:
            _write_text(path, certificates)
        return path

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
        return os.path.join(self._folder, LOCKS_FOLDER,
                            f"{deployment_id}.lock")

    def _lock(self, deployment_id: str) -> LockFile:
        return LockFile(_LOCAL_FILES, self._lock_path(deployment_id), deployment_id)

    def get_lock(self, deployment_id: str) -> dict | None:
        lock = self._lock(deployment_id)
        try:
            return lock.get()
        except OSError as e:
            raise StoreError(f"{lock.path} cannot be read: {e}") from e

    @_guarded
    def take_lock(self, deployment_id: str, lock: dict, *, break_lock: bool = False) -> dict | None:
        # Another process of this machine may take the same lock: see lock_file
        lock_file = self._lock(deployment_id)
        try:
            os.makedirs(os.path.dirname(lock_file.path), exist_ok=True)
            return lock_file.take(lock, break_lock=break_lock)
        except OSError as e:
            raise StoreError(f"The lock {lock_file.path} cannot be created: {e}") from e

    @_guarded
    def update_lock(self, deployment_id: str, token: str, changes: dict) -> None:
        try:
            self._lock(deployment_id).update(token, changes)
        except OSError as e:
            raise StoreError(f"The lock of the deployment {deployment_id} cannot be renewed: {e}") from e

    @_guarded
    def release_lock(self, deployment_id: str, token: str) -> None:
        try:
            self._lock(deployment_id).release(token)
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
