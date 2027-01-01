# Copyright (c) 2027, MariaDB plc.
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

"""The package repository on a management node: what its nodes fetch, and what is done where they cannot."""

# cSpell:ignore MariaDB nginx

import hashlib
import shutil
import subprocess

import pytest

from dba_plugin.dba_core.lib import debian, package_server, vm_install
from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.access.fake import FakeAccess
from dba_plugin.dba_core.lib.general import DbaError

NAME = "mariadb-11.8.10-linux.tar.gz"
UNIT = f"mariadb-server/11.8.10/linux-x64/{NAME}"
DATA = b"package"
SHA = hashlib.sha256(DATA).hexdigest()
REMOTE = f"{vm_install.PACKAGES_DIR}/{NAME}"
SERVED = f"{package_server.ROOT}/{UNIT}"


@pytest.fixture
def local(tmp_path):
    path = tmp_path / UNIT
    path.parent.mkdir(parents=True)
    path.write_bytes(DATA)
    return str(path)


def node(*fetches) -> FakeAccess:
    """A node without the package, whose fetches end as given."""
    access = FakeAccess().expect("run", argv=["sha256sum", "--", REMOTE], answer=1)
    for code in fetches:
        access.expect("run", argv=lambda argv: argv[2] == package_server._FETCH and argv[4:] == [
            f"http://10.0.0.9:8480/packages/{UNIT}", REMOTE, SHA], as_root=True, answer=code)
    return access


def behind(access, server) -> FakeAccess:
    def opened():
        if isinstance(server, Exception):
            raise server
        return server

    access.repository = package_server.PackageServer("gw-1", "10.0.0.9", opened)
    return access


def copied(access, path) -> FakeAccess:
    """Expects the copy of the package from this machine."""
    return (access.expect("run", argv=lambda argv: argv[0] == "install", as_root=True)
            .expect("put_local_file", path=path, mode=0o644, owner="root")
            .expect("run", argv=["sha256sum", "--", path], answer=f"{SHA}  {path}\n"))


def test_a_node_fetches_what_its_management_node_has(local):
    access = behind(node(0), AssertionError("no session to it is needed"))
    assert vm_install.upload_package(access, local) == REMOTE
    access.assert_done()


def test_what_the_management_node_lacks_is_copied_there_once_and_fetched(local):
    server = FakeAccess().expect("run", argv=lambda argv: argv[0] == "test")
    server = copied(server.expect("run", argv=["sha256sum", "--", SERVED], answer=1), SERVED)
    server.expect("put_file", path=f"{SERVED}.sha256", owner="root:root")
    access = behind(node(1, 0), server)
    vm_install.upload_package(access, local)
    access.assert_done()
    server.assert_done()


@pytest.mark.parametrize("server", ["gone", "without a repository", "full"])
def test_without_the_repository_the_package_is_copied_to_the_node(local, server):
    opened = NodeUnreachable("gone") if server == "gone" else FakeAccess().expect("run", answer=1)
    if server == "full":
        opened = FakeAccess().expect("run", argv=lambda argv: argv[0] == "test")
        opened.expect("run", argv=["sha256sum", "--", SERVED], answer=1)
        opened.expect("run", argv=lambda argv: argv[0] == "install", raises=DbaError("no space left on device"))
    access = copied(behind(node(1), opened), REMOTE)
    vm_install.upload_package(access, local)
    access.assert_done()


def test_a_fetch_that_takes_too_long_is_one_that_failed():
    access = FakeAccess().expect("run", raises=NodeTimeout("too long")).expect("run", raises=NodeTimeout("too long"))
    assert not package_server.fetch(access, "http://10.0.0.9:8480", UNIT, REMOTE, SHA)
    assert not package_server.reaches_debian(access, "10.0.0.9")


def test_a_file_of_no_repository_is_copied_to_the_node(tmp_path):
    path = tmp_path / NAME
    path.write_bytes(DATA)
    access = copied(behind(node(), AssertionError("not asked")), REMOTE)
    vm_install.upload_package(access, str(path))
    access.assert_done()


def test_the_site_listens_on_the_private_address_only(monkeypatch):
    monkeypatch.setattr(vm_install, "install_os_packages", lambda access, packages, *, task=None: False)
    sent = {}
    access = FakeAccess().expect("run", as_root=True, stdin=lambda data: sent.setdefault("site", data), answer="changed\n")
    access.expect("define_service", component="packages", answer=False)
    access.expect("service", component="packages", action="restart")
    assert package_server.serve(access, "10.0.0.9/24", "https://mirror.example.com:8081")
    site = sent["site"].decode()
    assert "listen 10.0.0.9:8480;" in site and site.count("listen") == 1
    assert "set $debian https://mirror.example.com:8081;" in site and "Host mirror.example.com:8081;" in site
    with pytest.raises(DbaError, match="no address on the private network"):
        package_server.serve(access, None, debian.ARCHIVE)


@pytest.mark.parametrize("recorded", [True, False])
def test_a_package_the_management_node_needs_is_kept_for_the_others(local, recorded):
    access = FakeAccess().expect("run", argv=["sha256sum", "--", REMOTE], answer=1)
    access.expect("run", argv=lambda argv: argv[0] == "test")
    access.expect("run", argv=["sha256sum", "--", SERVED], answer=f"{SHA}  {SERVED}\n")
    access.expect("run", argv=["test", "-f", f"{SERVED}.sha256"], answer=0 if recorded else 1)
    if not recorded:
        access.expect("put_file", path=f"{SERVED}.sha256", owner="root:root")
    access.expect("run", argv=lambda argv: argv[4:] == [SERVED, REMOTE], as_root=True)
    access.repository = package_server.PackageServer(access.node["name"], "10.0.0.9", AssertionError)
    assert vm_install.upload_package(access, local) == REMOTE
    access.assert_done()


@pytest.mark.skipif(not shutil.which("sed"), reason="needs sed")
def test_only_debians_archive_and_the_one_set_before_are_replaced(tmp_path):
    sources = tmp_path / "sources.list"
    sources.write_text("deb http://deb.debian.org/debian trixie main\n"
                       "deb http://security.debian.org/debian-security trixie-security main\n"
                       "URIs: http://security.debian.org\n"
                       "deb http://packages.example.com/debian trixie main\n", encoding="utf-8")
    script = debian.USE_ARCHIVE.replace("/etc/apt", str(tmp_path))

    def use(source):
        done = subprocess.run(["sh", "-c", script, "sh", source], capture_output=True, timeout=30, check=True)
        text = sources.read_text(encoding="utf-8")
        assert "http://packages.example.com/debian trixie" in text, "a mirror somebody set"
        assert text.count(f"{source}/debian ") == 1 and text.count(f"{source}/debian-security") == 2, text
        return b"changed" in done.stdout

    untouched = sources.read_text(encoding="utf-8")
    subprocess.run(["sh", "-c", script, "sh", debian.ARCHIVE], timeout=30, check=True)
    assert sources.read_text(encoding="utf-8") == untouched, "Debian's own is there already"
    assert use("http://10.0.0.9:8480")
    assert not use("http://10.0.0.9:8480")
    assert use("https://mirror.example.org")
    assert use("http://deb.debian.org")
