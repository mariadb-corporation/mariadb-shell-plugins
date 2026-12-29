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

"""The paths a single-tenant server allows for its run alone: the client's
roots and the scratch folder (mcp_plugin.lib.session_paths)."""
# cSpell:ignore mcpserver

import asyncio
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_plugin.lib import config, general, server, session_paths
from mcp_plugin.tests.unit import helpers


@pytest.fixture(autouse=True)
def _forget_session_paths():
    session_paths.reset()
    yield
    session_paths.reset()


@pytest.fixture
def no_allowed_paths(clean_config):
    """The allow-list empty, as a fresh install has it."""
    config.set_allowed_paths([])


def _root(path):
    return SimpleNamespace(uri=Path(path).as_uri())


class _Session:
    """Stands in for the server's session with the client."""

    def __init__(self, roots=None, error=None):
        self.roots, self.error, self.asked = roots, error, 0

    def check_client_capability(self, capability):
        return self.roots is not None or self.error is not None

    async def list_roots(self):
        self.asked += 1
        if self.error:
            raise self.error
        return SimpleNamespace(roots=[_root(path) for path in self.roots])


def _message(session, method, request_id=1):
    return SimpleNamespace(session=session, method=method, request_id=request_id)


def _run(middleware, ctx):
    async def call_next(ctx):
        return "handled"

    return asyncio.run(middleware(ctx, call_next))


def test_file_roots_become_local_paths():
    roots = [
        SimpleNamespace(uri="file:///tmp/my%20project"),
        SimpleNamespace(uri="file://localhost/srv/data"),
        SimpleNamespace(uri="https://example.com/repo"),
        SimpleNamespace(uri="file://otherhost/share"),
        SimpleNamespace(uri="file:///tmp/a%2541"),
    ]
    assert session_paths.root_paths(roots) == ("/tmp/my project", "/srv/data", "/tmp/a%41")


def test_the_roots_are_fetched_before_the_first_tool_call_and_after_a_change(tmp_path):
    session = _Session(roots=[str(tmp_path)])
    middleware = session_paths.RootsMiddleware()

    _run(middleware, _message(session, "notifications/initialized", None))
    assert session.asked == 0
    assert _run(middleware, _message(session, "tools/call")) == "handled"
    assert session_paths.paths() == [str(tmp_path)]
    _run(middleware, _message(session, "tools/call"))
    _run(middleware, _message(session, "tools/list"))
    assert session.asked == 1

    session.roots = [str(tmp_path / "other")]
    _run(middleware, _message(session, "notifications/roots/list_changed", None))
    _run(middleware, _message(session, "tools/call"))
    assert session.asked == 2
    assert session_paths.paths() == [str(tmp_path / "other")]


@pytest.mark.parametrize("session", [_Session(), _Session(error=RuntimeError("no back-channel"))])
def test_a_client_that_cannot_answer_has_no_roots(session):
    _run(session_paths.RootsMiddleware(), _message(session, "tools/call"))
    assert session_paths.paths() == []


def test_roots_and_the_scratch_folder_are_allowed_for_the_run_only(no_allowed_paths, tmp_path):
    asyncio.run(session_paths.refresh_roots(_Session(roots=[str(tmp_path / "project")])))
    scratch = session_paths.create_scratch_dir()
    assert config.is_path_allowed(str(tmp_path / "project" / "dump"))
    assert config.is_path_allowed(os.path.join(scratch, "export.csv"))
    assert not config.is_path_allowed(str(tmp_path / "elsewhere"))
    # Never written to the allow-list
    assert config.get_allowed_paths() == []


def test_a_multi_tenant_server_allows_neither(no_allowed_paths, tmp_path, monkeypatch):
    asyncio.run(session_paths.refresh_roots(_Session(roots=[str(tmp_path)])))
    monkeypatch.setattr(general, "is_multi_tenant", lambda: True)
    monkeypatch.setattr(config, "get_allowed_paths", lambda mcp_user_id=None: [])
    assert not config.is_path_allowed(str(tmp_path), "user-1")


def test_the_instructions_name_the_scratch_folder():
    text = server.server_instructions(["db"], scratch_dir="/tmp/mariadb-shell-mcp-x")
    assert "scratch folder /tmp/mariadb-shell-mcp-x" in text
    assert "scratch folder" not in server.server_instructions(["db"])


def _vendor_call(roots, sandbox_dir):
    """sandbox.get_info on a folder, over stdio, from a client with those roots.
    sandbox_dir is given the server's instructions and returns the folder."""

    async def run():
        async with helpers.mcp_session(["sandbox"], roots=roots) as call:
            folder = sandbox_dir(call.instructions)
            return await call(
                "sandbox.get_info", {"port": helpers.find_free_port(), "sandbox_dir": str(folder)}
            )

    return asyncio.run(run())


def _not_allowed(result) -> bool:
    payload = helpers.tool_payload(result)
    return result.is_error and isinstance(payload, str) and "not allowed" in payload


def test_a_stdio_client_s_roots_are_allowed(no_allowed_paths):
    pytest.importorskip("mcp")
    with tempfile.TemporaryDirectory() as project:
        folder = os.path.join(project, "sandboxes")
        assert not _not_allowed(_vendor_call([project], lambda _: folder))
        assert _not_allowed(_vendor_call(None, lambda _: folder))


def test_the_scratch_folder_named_in_the_instructions_is_allowed(no_allowed_paths):
    pytest.importorskip("mcp")

    def in_scratch(instructions):
        return os.path.join(helpers.scratch_dir_from(instructions), "sandboxes")

    assert not _not_allowed(_vendor_call(None, in_scratch))


@pytest.fixture
def temp_root(tmp_path, monkeypatch):
    """The temp folder the scratch folder is made in, for this test alone."""
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    return tmp_path


def test_every_run_of_a_user_shares_one_private_scratch_folder(temp_root):
    first = session_paths.create_scratch_dir()
    Path(first, "dump.zip").write_text("", encoding="utf-8")
    assert session_paths.create_scratch_dir() == first
    assert os.path.isfile(os.path.join(first, "dump.zip"))
    if hasattr(os, "getuid"):
        assert os.stat(first).st_mode & 0o777 == 0o700


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX permissions and links")
@pytest.mark.parametrize("planted", ["link", "writable by others"])
def test_a_scratch_folder_someone_else_could_write_to_is_not_used(temp_root, planted):
    """In a shared /tmp another user may have made the name first."""
    name = temp_root / f"mariadb-shell-mcp-{os.getuid()}"
    if planted == "link":
        (temp_root / "elsewhere").mkdir()
        name.symlink_to(temp_root / "elsewhere")
    else:
        name.mkdir()
        name.chmod(0o777)

    scratch = session_paths.create_scratch_dir()
    assert scratch != str(name) and os.path.isdir(scratch)
    assert os.stat(scratch).st_mode & 0o777 == 0o700


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX permissions")
def test_an_own_scratch_folder_others_may_read_is_made_private(temp_root):
    name = temp_root / f"mariadb-shell-mcp-{os.getuid()}"
    name.mkdir()
    name.chmod(0o755)

    assert session_paths.create_scratch_dir() == str(name)
    assert os.stat(name).st_mode & 0o777 == 0o700
