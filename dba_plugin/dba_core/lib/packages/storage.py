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

"""A package repository in a folder: this machine's own, or a mounted share.

A storage knows files by their path below its root and nothing of what they
are. :class:`FolderStorage` and :class:`~.s3.S3Storage` offer the same:

* ``location`` - how messages name it.
* ``files()`` - every file's path and size; raises where the root is no
  repository.
* ``create()`` - makes the root a repository.
* ``read(path)`` - a small file's content.
* ``local(path)`` - the file itself, where it is on this machine; else None.
* ``download(path, target)`` - copies one to a local file.
* ``put_unit(path, files, replace)`` - adds a unit's files.
* ``put(path, data)`` - writes a small file.
* ``remove_unit(path)`` - deletes a unit.
"""

# cSpell:ignore MariaDB

import os
import shutil
import stat
import tempfile

from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout

INCOMING = ".incoming"
_DEPTH = 4


def not_a_repository(location: str) -> DbaError:
    return DbaError(f"{location} is not a package repository: it has no `{layout.MARKER}` file. If it is a network "
                    "share, check that it is mounted.")


def exists_already(path: str, location: str) -> DbaError:
    return DbaError(f"{path} is in {location} already, with other content. A published version does not change: "
                    "add a build of your own as `<version>-dev.<date>`, or replace the package explicitly.")


class FolderStorage:
    """See the module's docstring."""

    def __init__(self, root: str):
        self.root = os.path.abspath(os.path.expanduser(root))
        self.location = self.root

    def _path(self, path: str) -> str:
        return os.path.join(self.root, *path.split("/"))

    def files(self) -> dict:
        try:
            if not os.path.isfile(self._path(layout.MARKER)):
                raise not_a_repository(self.location)
            found = {}
            self._walk(self.root, "", 1, found)
            return found
        except OSError as e:
            raise DbaError(f"The package repository {self.location} cannot be read: {e}") from e

    def _walk(self, folder: str, prefix: str, depth: int, found: dict) -> None:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if entry.is_dir():
                    if depth < _DEPTH:
                        self._walk(entry.path, f"{prefix}{entry.name}/", depth + 1, found)
                elif entry.is_file():
                    found[prefix + entry.name] = entry.stat().st_size

    def create(self) -> None:
        try:
            os.makedirs(self.root, exist_ok=True)
            marker = self._path(layout.MARKER)
            if not os.path.exists(marker):
                with open(marker, "w", encoding="utf-8") as f:
                    f.write(layout.LAYOUT_VERSION + "\n")
        except OSError as e:
            raise DbaError(f"The package repository {self.location} cannot be created: {e}") from e

    def read(self, path: str) -> bytes:
        try:
            with open(self.local(path), "rb") as f:
                return f.read(1024 * 1024)
        except OSError as e:
            raise DbaError(f"{path} of the package repository {self.location} cannot be read: {e}") from e

    def local(self, path: str) -> str:
        return self._path(path)

    def download(self, path: str, target: str) -> None:
        try:
            shutil.copyfile(self.local(path), target)
        except OSError as e:
            raise DbaError(f"{path} of the package repository {self.location} cannot be copied: {e}") from e

    def put(self, path: str, data: bytes) -> None:
        target = self._path(path)
        try:
            handle, partial = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".")
            try:
                with os.fdopen(handle, "wb") as f:
                    f.write(data)
                _readable(partial)
                os.replace(partial, target)
            finally:
                if os.path.exists(partial):
                    os.remove(partial)
        except OSError as e:
            raise DbaError(f"{path} cannot be written to the package repository {self.location}: {e}") from e

    def put_unit(self, path: str, files: dict, checksums: dict, replace: bool = False) -> None:
        """Adds a unit: its files are gathered beside the repository's
        folders and moved into place at once, so that a reader never sees a
        part of it.

        Args:
            path (str): The unit's path.
            files (dict): The local file of each package, by its name.
            checksums (dict): The SHA-256 of each package.
            replace (bool): Whether to replace the unit there is.

        Raises:
            DbaError: There is one already, or it cannot be written.
        """
        target = self._path(path)
        try:
            os.makedirs(self._path(INCOMING), exist_ok=True)
            work = tempfile.mkdtemp(dir=self._path(INCOMING))
            try:
                staged = os.path.join(work, "new")
                os.mkdir(staged)
                for name, source in files.items():
                    shutil.copyfile(source, os.path.join(staged, name))
                    _readable(os.path.join(staged, name))
                    with open(os.path.join(staged, name + layout.CHECKSUM_SUFFIX), "wb") as f:
                        f.write(layout.checksum_text(checksums[name], name))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                self._move_in(staged, target, os.path.join(work, "old"), path, replace)
            finally:
                shutil.rmtree(work, ignore_errors=True)
        except OSError as e:
            raise DbaError(f"{path} cannot be added to the package repository {self.location}: {e}") from e

    def remove_unit(self, path: str) -> None:
        """Deletes a unit, taken out of place at once, and the folders of
        its version and product where they are empty then."""
        target = self._path(path)
        try:
            os.makedirs(self._path(INCOMING), exist_ok=True)
            work = tempfile.mkdtemp(dir=self._path(INCOMING))
            try:
                os.rename(target, os.path.join(work, "old"))
            finally:
                shutil.rmtree(work, ignore_errors=True)
        except OSError as e:
            raise DbaError(f"{path} cannot be removed from the package repository {self.location}: {e}") from e
        for folder in (os.path.dirname(target), os.path.dirname(os.path.dirname(target))):
            try:
                os.rmdir(folder)
            except OSError:
                break  # it holds something else

    def _move_in(self, staged: str, target: str, old: str, path: str, replace: bool) -> None:
        if os.path.isdir(target):
            if not replace:
                raise exists_already(path, self.location)
            os.rename(target, old)
        try:
            os.rename(staged, target)
        except OSError:
            if os.path.isdir(old):
                os.rename(old, target)
            elif os.path.isdir(target):
                raise exists_already(path, self.location) from None  # another one was faster
            raise


class LayeredStorage(FolderStorage):
    """A user's own folder in front of one they only read: a unit is their
    own where they have it, else the other's. Everything is written to, and
    removed from, their own.

    Args:
        root (str): Their own folder.
        shared (str): The folder behind it, a repository.
    """

    def __init__(self, root: str, shared: str):
        super().__init__(root)
        self.shared = FolderStorage(shared)

    def files(self) -> dict:
        own = super().files()
        units = {path.rpartition("/")[0] for path in own}
        return {**{path: size for path, size in self.shared.files().items() if path.rpartition("/")[0] not in units},
                **own}

    def local(self, path: str) -> str:
        own = self._path(path)
        return own if os.path.isdir(os.path.dirname(own)) else self.shared.local(path)

    def put(self, path: str, data: bytes) -> None:
        self._refuse_shared(os.path.dirname(path))
        super().put(path, data)

    def put_unit(self, path: str, files: dict, checksums: dict, replace: bool = False) -> None:
        if not replace and os.path.isdir(self.shared.local(path)):
            raise exists_already(path, self.shared.location)
        super().put_unit(path, files, checksums, replace=replace)

    def remove_unit(self, path: str) -> None:
        self._refuse_shared(path)
        super().remove_unit(path)

    def _refuse_shared(self, unit: str) -> None:
        if not os.path.isdir(self._path(unit)) and os.path.isdir(self.shared.local(unit)):
            raise DbaError(f"{unit} is in {self.shared.location}, which this machine's users share and only its "
                           "administrator changes.")


def _readable(path: str) -> None:
    """Gives a file the mode a shared folder's readers need, as far as the
    file system has modes: a temporary file is its owner's alone."""
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        pass
