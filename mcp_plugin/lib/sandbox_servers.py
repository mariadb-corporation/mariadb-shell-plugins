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

"""Getting a MariaDB server of a requested version for a sandbox to run.

The packages themselves - the published index, the download with its checksum
check, the install and the search of the PATH and the installed copies - are
``dba_plugin.dba_core.lib.server_packages``, which the topology manager reads
too. This module is the sandbox tools' side of it: it reports the library's
``DbaError`` as a ``ToolError`` with the same message, writes the library's log
lines through :func:`mcp_plugin.lib.general.log_event`, and says so when the
dba plugin is not installed, in which case a sandbox still deploys with the
server on the PATH.
"""

# cSpell:ignore MariaDB

import contextlib
from typing import Optional

from mcp_plugin.lib import general
from mcp_plugin.lib.tool_registrar import tool_error

# Where a resolved server came from, as ``server_packages`` names it. Defined
# here as well so that the sandbox tools register without the dba plugin.
SOURCE_PATH = "path"
SOURCE_INSTALLED = "installed"
SOURCE_DOWNLOADED = "downloaded"


def _packages():
    """Returns the ``server_packages`` module of the dba plugin.

    Returns:
        The module.

    Raises:
        ToolError: The dba plugin is not installed.
    """
    try:
        from dba_plugin.dba_core.lib import server_packages
    except ImportError as exc:
        raise tool_error(
            "Downloading a MariaDB server needs the dba plugin, which is not "
            "installed. Leave the version unset to deploy with the server on "
            "the PATH."
        ) from exc

    return server_packages


@contextlib.contextmanager
def _as_tool_errors():
    """Reports the library's ``DbaError`` as a ``ToolError`` with its message."""
    from dba_plugin.dba_core.lib.general import DbaError

    try:
        yield
    except DbaError as exc:
        raise tool_error(str(exc)) from exc


def available_versions(series: Optional[str] = None) -> list:
    """Returns the server versions that can be downloaded for this machine.

    Args:
        series (str): A ``major.minor`` series or a ``major`` version to list
            the releases below, or None for the latest release of each series.

    Returns:
        The versions as ``major.minor.patch`` strings, oldest first.

    Raises:
        ToolError: The dba plugin is not installed, or the library refused.
    """
    library = _packages()
    with _as_tool_errors():
        return library.available_versions(series)


def version_maturity(versions) -> dict:
    """Returns ``{version: maturity}`` for those of ``versions`` that belong
    to the series the index marks as a Preview or RC of MariaDB's next
    release, with MariaDB's word for it ("Preview", "RC"). GA ones are left
    out.

    Raises:
        ToolError: The dba plugin is not installed, or the library refused.
    """
    library = _packages()
    with _as_tool_errors():
        return {version: library.maturity(version) for version in versions if library.maturity(version)}


def resolve(version: str):
    """Finds a server of the requested version, downloading it if it takes that.

    Args:
        version (str): ``major``, ``major.minor`` or ``major.minor.patch``.

    Returns:
        The library's ``ResolvedServer``: ``version``, ``mariadbd_path`` (None
        for the server on the PATH) and ``source``.

    Raises:
        ToolError: The dba plugin is not installed, or the library refused.
    """
    library = _packages()
    with _as_tool_errors():
        return library.resolve(version, log=general.log_event)
