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

"""Where this machine's package repository is, and how it is used.

Kept in ``packages.json`` in the shell's plugin data folder: the path belongs
to the machine, not to a topology file, which is shared. Only a person sets
it. Without one, the repository is a folder of the user's own, which fills
itself with what is downloaded; on a deployment's management node, what that
one serves to its nodes (:mod:`..package_server`) is found as well.

A location is a folder, or ``s3://<target>[/<prefix>]`` with the name of a
stored S3 target (:mod:`..s3_targets`), so that no credentials are kept here.
"""

# cSpell:ignore mysqlsh MariaDB

import json
import os
import re
from typing import NamedTuple, Optional

from dba_plugin.dba_core.lib import api_keys, s3_targets
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout, s3, storage
from dba_plugin.dba_core.lib.packages.repository import Repository

SETTINGS_FILE = "packages.json"
FOLDER_NAME = "mariadb-packages"
_S3 = re.compile(r"^s3://([^/]+)(?:/(.*))?$")
_PREFIX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)*$")


class Settings(NamedTuple):
    """``location`` None is the user's own folder; ``context`` says whose
    S3 targets the location names."""

    location: Optional[str] = None
    downloads: bool = True
    require_checksums: bool = False
    context: str = api_keys.CONTEXT_GUI

    def as_dict(self) -> dict:
        return {"location": self.location or default_folder(), "downloads": self.downloads,
                "require_checksums": self.require_checksums}


_opened = {}


def default_folder() -> str:
    """The user's own repository, beside the folder of the sandbox's servers."""
    from dba_plugin.dba_core.lib import server_packages

    return os.path.join(os.path.dirname(server_packages.server_root()), FOLDER_NAME)


def _path() -> str:
    from dba_plugin.dba_core.lib import store

    return os.path.join(os.path.dirname(store.machine_records_path()), SETTINGS_FILE)


def read() -> Settings:
    """This machine's settings.

    Raises:
        DbaError: The file cannot be read. It is never taken for the
            defaults, which would allow downloads.
    """
    path = _path()
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f)
        found = Settings(value["location"], value["downloads"], value["require_checksums"], value["context"])
        if not isinstance(found.downloads, bool) or not isinstance(found.require_checksums, bool):
            raise ValueError("a setting is not true or false")
        return found
    except FileNotFoundError:
        return Settings()
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise DbaError(f"The package repository's settings, {path}, cannot be read ({e}). Set them again with "
                       "dba.set.packageRepository().") from e


def write(location=None, downloads=True, require_checksums=False, context=api_keys.CONTEXT_GUI) -> Settings:
    """Sets this machine's package repository, creating it where it is empty.

    Raises:
        DbaError: The location is no folder or S3 target, or cannot be reached.
    """
    for name, value in (("downloads", downloads), ("require_checksums", require_checksums)):
        if not isinstance(value, bool):
            raise DbaError(f"`{name}` is true or false.")
    location = str(location).strip() if location is not None else None
    settings = Settings(location or None, downloads, require_checksums, api_keys.check_context(context))
    if settings.location is not None:
        if not _S3.match(settings.location):
            folder = os.path.expanduser(settings.location)
            if not os.path.isabs(folder):
                raise DbaError(f"Give the package repository's full path; `{settings.location}` is not one.")
            if not os.path.isdir(folder):
                raise DbaError(f"There is no folder {folder}. Create it, or mount the share, first.")
            settings = settings._replace(location=os.path.abspath(folder))
        _open_storage(settings).create()
    from dba_plugin.dba_core.lib import store

    store.write_atomically(_path(), json.dumps(settings._asdict(), indent=2, sort_keys=True) + "\n")
    _opened.clear()
    return settings


def change(location=None, downloads=None, require_checksums=None, context=api_keys.CONTEXT_GUI) -> Settings:
    """Changes what is given of the settings and keeps the rest; an empty
    location is the user's own folder.

    Raises:
        DbaError: As :func:`write`, or the settings there are cannot be read.
    """
    current = read()
    return write(current.location if location is None else location,
                 current.downloads if downloads is None else downloads,
                 current.require_checksums if require_checksums is None else require_checksums,
                 current.context if location is None else context)


def open_target(location: str, context: str) -> Repository:
    """A repository to copy packages to, created where the place is empty.

    Raises:
        DbaError: It is no place for one: a folder with other content, one
            whose parent does not exist, or an S3 target that is not stored.
    """
    if not _S3.match(location):
        location = os.path.abspath(os.path.expanduser(location))
        if not os.path.isdir(os.path.dirname(location)):
            raise DbaError(f"There is no folder {os.path.dirname(location)}. If it is on a disk or a share, check "
                           "that it is mounted.")
        try:
            content = [name for name in os.listdir(location) if name != ".DS_Store"] if os.path.isdir(location) else []
        except OSError as e:
            raise DbaError(f"{location} cannot be read: {e}") from e
        if content and layout.MARKER not in content:
            raise DbaError(f"{location} holds other files and is no package repository. Name a new folder in it, such "
                           f"as {os.path.join(location, FOLDER_NAME)}.")
    place = _open_storage(Settings(location, context=context))
    place.create()
    return Repository(place)


def _open_storage(settings: Settings):
    match = _S3.match(settings.location)
    if match is None:
        return storage.FolderStorage(settings.location)
    prefix = (match.group(2) or "").strip("/")
    if prefix and not _PREFIX.match(prefix):
        raise DbaError(f"`{prefix}` cannot be the prefix of a package repository in S3.")
    return s3.S3Storage(s3_targets.read_target(match.group(1), settings.context), prefix)


def own_repository() -> Repository:
    """The user's own repository, created where there is none; on a
    deployment's management node with the one its users share behind it."""
    shared = os.path.isfile(os.path.join(layout.SHARED_FOLDER, layout.MARKER))
    folder = storage.LayeredStorage(default_folder(), layout.SHARED_FOLDER) if shared else \
        storage.FolderStorage(default_folder())
    folder.create()
    return Repository(folder)


def open_repository(settings: Optional[Settings] = None) -> Repository:
    """This machine's repository.

    Raises:
        DbaError: Its S3 target is not stored, or the settings cannot be read.
    """
    settings = settings or read()
    if settings.location is None:
        return own_repository()
    match = _S3.match(settings.location)
    if match is None:
        return Repository(_open_storage(settings))
    # kept for its listing, as long as the stored target is the same
    target = json.dumps(s3_targets.read_target(match.group(1), settings.context), sort_keys=True)
    kept = _opened.get(settings)
    if kept is None or kept[0] != target:
        kept = _opened[settings] = (target, Repository(_open_storage(settings), own_repository()))
    return kept[1]
