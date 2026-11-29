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

"""Paths a single-tenant server allows for its own run, without asking.

The allow-list (``config.get_allowed_paths``) starts empty, so a tool given
a path asks the user to trust it. Two kinds of path need no question, and
are kept here, in memory, never written to the allow-list:

- The client's roots: the folders it says the user works in (Claude Code
  answers ``roots/list`` with the project folder the user trusted, VS Code
  with its workspace folders). Only a stdio server asks for them: its client
  runs on the same machine, while an HTTP client's roots name folders on the
  client's machine. ``RootsMiddleware`` marks them stale when the session
  starts and when the client says they changed, and fetches them before the
  next tool call, the way a tool elicits mid-call; a client that cannot
  answer (it lacks the capability, or speaks 2026-07-28, which dropped roots
  with SEP-2577) has none.
- The user's scratch folder in the temp folder (:func:`create_scratch_dir`),
  named in the server's instructions, for dumps, exports and generated
  files. It is the same folder every run, so nothing piles up, and it is
  never emptied by the server: the system cleans its temp folder.

``config.is_path_allowed`` consults :func:`paths`, so every check sees them,
the synchronous ones too. A multi-tenant server uses neither.
"""
# cSpell:ignore mkdtemp mcpserver

import asyncio
import getpass
import os
import stat
import tempfile
import warnings
from typing import Optional
from urllib.parse import urlparse
from urllib.request import url2pathname

from mcp_plugin.lib import general

_roots: tuple = ()
_roots_stale = True
_scratch_dir: Optional[str] = None

# How long a client may take to answer roots/list before it is taken to have none
_ROOTS_TIMEOUT = 10

# The methods after which the client's roots may have changed
_ROOTS_CHANGED = ("notifications/initialized", "notifications/roots/list_changed")


def paths() -> list:
    """The paths allowed for this run: the client's roots and the scratch
    folder."""
    return list(_roots) + ([_scratch_dir] if _scratch_dir else [])


def create_scratch_dir() -> str:
    """Returns the user's scratch folder, made where it does not exist yet.

    One folder per user, ``mariadb-shell-mcp-<uid>`` in the temp folder, so
    servers started again and again do not leave one folder each, and what
    an earlier run wrote is still there. A temp folder can be shared (/tmp
    on Linux), and another user could have made that name first or put a
    link there: an existing one is used only where it is a real folder of
    this user that nobody else may write to, else a fresh private one is
    made. One others may still read or enter is made private first.
    """
    global _scratch_dir

    owner = os.getuid() if hasattr(os, "getuid") else getpass.getuser()
    path = os.path.join(tempfile.gettempdir(), f"mariadb-shell-mcp-{owner}")
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        if not _make_private(path):
            path = tempfile.mkdtemp(prefix="mariadb-shell-mcp-")
    _scratch_dir = path
    return path


def _make_private(path) -> bool:
    """Whether a path is a folder, not a link, of this user that nobody else
    may write to; one others may read or enter is made private (0700).

    One others could write to is refused, not repaired: they may have put
    files or links in it already.
    """
    try:
        info = os.lstat(path)
    except OSError:  # removed again since, by the system's temp cleaner
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if not hasattr(os, "getuid"):
        return True  # Windows: the temp folder is the user's own
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        return False
    if info.st_mode & 0o077:
        try:
            os.chmod(path, 0o700)
        except OSError:
            return False
    return True


def reset() -> None:
    """Forgets the roots and the scratch folder (the folder itself stays)."""
    global _roots, _roots_stale, _scratch_dir

    _roots, _roots_stale, _scratch_dir = (), True, None


def root_paths(roots) -> tuple:
    """The local paths of ``file://`` root URIs; any other is left out."""
    found = []
    for root in roots:
        parsed = urlparse(str(root.uri))
        if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
            continue
        # url2pathname decodes the %-escapes itself; decoding them first as
        # well would turn a folder named "a%41" into "aA"
        found.append(url2pathname(parsed.path))
    return tuple(found)


async def refresh_roots(session) -> None:
    """Asks the client for its roots; one that cannot answer has none."""
    global _roots, _roots_stale

    from mcp.shared.exceptions import MCPDeprecationWarning
    from mcp.types import ClientCapabilities, RootsCapability

    _roots_stale = False
    try:
        if not session.check_client_capability(ClientCapabilities(roots=RootsCapability())):
            _roots = ()
            return
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", MCPDeprecationWarning)
            result = await asyncio.wait_for(session.list_roots(), _ROOTS_TIMEOUT)
        _roots = root_paths(result.roots)
    except Exception as e:  # noqa: BLE001 - no roots is the safe answer
        _roots = ()
        general.log_event(f"server: the client's roots could not be read: {e or type(e).__name__}")


class RootsMiddleware:
    """Keeps the client's roots current for :func:`paths` (stdio servers)."""

    def __init__(self):
        # Tool calls a client sends side by side wait for one roots/list,
        # so none of them runs with the roots not fetched yet
        self._refreshing = asyncio.Lock()

    async def __call__(self, ctx, call_next):
        global _roots_stale

        if ctx.request_id is None:
            result = await call_next(ctx)
            if ctx.method in _ROOTS_CHANGED:
                _roots_stale = True
            return result
        # refresh_roots() clears the stale mark as it starts, so a call that
        # comes in while it runs waits for it too
        if ctx.method == "tools/call" and (_roots_stale or self._refreshing.locked()):
            async with self._refreshing:
                if _roots_stale:
                    await refresh_roots(ctx.session)
        return await call_next(ctx)
