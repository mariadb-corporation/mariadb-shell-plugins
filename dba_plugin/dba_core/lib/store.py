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
  keeps it out of git.
"""

# cSpell:ignore mysqlsh MariaDB jsonl

import json
import os

from dba_plugin.dba_core.lib.general import DbaError, as_dict
from dba_plugin.dba_core.lib.topology.document import FILE_SUFFIX, TopologyFileError, dumps, write_atomically

HISTORY_SUFFIX = ".topology.history.jsonl"
# What .gitignore gets, so that history stays on this machine.
GITIGNORE_PATTERNS = (f"*{HISTORY_SUFFIX}",)
HISTORY_LIMIT = 500
RECORDS_FILE = "deployments.json"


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
        write_atomically(path, text)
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

    def put_record(self, deployment_id: str, record: dict) -> None:
        records = self._records()
        record = {**record, "deployment_id": deployment_id}
        if records.get(deployment_id) != record:
            records[deployment_id] = record
            _write_text(self.records_path, dumps({"records": records}))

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
