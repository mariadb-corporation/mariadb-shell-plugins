# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is designed to work with certain software (including
# but not limited to OpenSSL) that is licensed under separate terms, as
# designated in a particular file or component or in included license
# documentation.  The authors of MySQL hereby grant you an additional
# permission to link the program and your derivative works with the
# separately licensed software that they have either included with
# the program or referenced in the documentation.
#
# This program is distributed in the hope that it will be useful,  but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""Changes applied to a schema project, and what follows every one of them.

Every lib function that writes into a project is marked @changes_project.
After it succeeds, the project's copyright years are moved along
(management.update_copyright_years), so a change of a later year shows in
the notices, whichever function made it. A call refused with an error
leaves the years as they are, and so does one that returns an empty list of
files written: it wrote nothing. Calls inside a marked call leave it to the
outermost one, so a change moves the years once.

A function whose own output carries the notices moves the years itself
before writing it, after its refusals: prepare_release and
generate_deployment_script (the release and deployment scripts), and
edit_schema (the snapshot its base_hash is checked against). The bump after
them then finds nothing left to do.

A function only ever called from a marked one needs no mark of its own.

The outermost marked call also holds the project's write lock (project_lock)
from before it reads the project until the years are moved, so two servers
changing one project - the VS Code extension's and an agent's - take turns
instead of the last writer winning. Reads take no lock: every file is
replaced whole (sections.write_text), so a reader sees it before or after.
"""

import contextlib
import contextvars
import functools
import getpass
import hashlib
import inspect
import os
import stat
import tempfile
from typing import Callable, Optional

# Whether a marked call is running in this context
_in_change = contextvars.ContextVar("msm_in_project_change", default=False)
# The projects whose write lock this context holds (project_lock)
_held_locks = contextvars.ContextVar("msm_held_project_locks", default=frozenset())


def changes_project(function: Callable):
    """Marks a lib function that writes into a schema project.

    The project is the call's `schema_project_path` argument, or the
    project the `file_path` argument lies in; a call with neither, or with a
    file outside any project, moves no years.

    Args:
        function: The function marked.
    """
    signature = inspect.signature(function)
    if not {"schema_project_path", "file_path"} & set(signature.parameters):
        raise TypeError(
            f"{function.__qualname__} is marked @changes_project but takes neither "
            "schema_project_path nor file_path."
        )

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        if _in_change.get():
            return function(*args, **kwargs)
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        path = _project_path(bound.arguments)
        token = _in_change.set(True)
        try:
            with project_lock(path):
                result = function(*args, **kwargs)
                # An empty list of the files written: nothing was written
                if result != [] and path is not None:
                    from msm_plugin.lib import management

                    management.update_copyright_years(path)
            return result
        finally:
            _in_change.reset(token)

    return wrapper


@contextlib.contextmanager
def project_lock(schema_project_path: Optional[str]):
    """Holds the write lock of a schema project; none for no project yet.

    Advisory (projects.file_lock), on a lock file outside the project, so
    nothing appears in it: ``<temp>/mariadb-shell-msm-locks-<user>/<hash>.lock``,
    the hash of the project's real path in the spelling projects compare by.
    Every process of the user finds the same file. Taken again inside
    itself (a caller that reads the result back under the same lock), it
    holds it already: a second flock would wait for the first.
    """
    if not schema_project_path or not os.path.isdir(schema_project_path):
        yield
        return
    from msm_plugin.lib import projects

    real = projects._folded(os.path.realpath(schema_project_path))
    held = _held_locks.get()
    if real in held:
        yield
        return
    owner = os.getuid() if hasattr(os, "getuid") else getpass.getuser()
    folder = os.path.join(tempfile.gettempdir(), f"mariadb-shell-msm-locks-{owner}")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    if hasattr(os, "getuid"):
        # In a shared temp folder another user could have made it first
        info = os.lstat(folder)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            raise PermissionError(
                f"The lock folder {folder} is not a folder only this user can write to."
            )
    name = hashlib.sha256(real.encode("utf-8")).hexdigest()[:32]
    with projects.file_lock(os.path.join(folder, name)):
        token = _held_locks.set(held | {real})
        try:
            yield
        finally:
            _held_locks.reset(token)


def _project_path(arguments: dict) -> Optional[str]:
    if arguments.get("schema_project_path"):
        return arguments["schema_project_path"]
    if arguments.get("file_path"):
        from msm_plugin.lib import management

        return management.find_schema_project_path(arguments["file_path"])
    return None
