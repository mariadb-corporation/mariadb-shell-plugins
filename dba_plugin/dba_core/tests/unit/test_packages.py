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

"""Tests for the package repository: lib/packages/, and what the topology
manager takes from it. The S3 storage runs against a small S3 server here."""

# cSpell:ignore MariaDB mysqlsh

import datetime
import hashlib
import io
import json
import os
import pathlib
import re
import tarfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dba_plugin.dba_core.lib import deployments, server_packages
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout, s3, service, settings, storage
from dba_plugin.dba_core.lib.packages.repository import Repository
from dba_plugin.dba_core.lib.policy import PolicyRefusal
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests.fixtures import AN_AGENT, task_ended

SERVER = "mariadb-server"
NAME = "mariadb-11.8.10-linux-glibc2.34-x86-64bit-sandbox.tar.gz"


@pytest.fixture(autouse=True)
def own_settings(own_packages):
    """The folder of the test's own settings."""
    settings._opened.clear()
    yield pathlib.Path(settings._path()).parent
    settings._opened.clear()


@pytest.fixture
def offline(monkeypatch):
    """Any download fails the test."""
    def refuse(*args, **kwargs):
        raise AssertionError(f"downloads {args[0]}")
    monkeypatch.setattr(server_packages.urllib.request, "urlopen", refuse)


# --- An S3 server --------------------------------------------------------------


class FakeS3:
    """A bucket in memory. Checks each request's signature by making it again."""

    target = {"bucket": "packages", "region": "eu-central-1", "access_key_id": "AKTEST",
              "secret_access_key": "the-secret"}

    def __init__(self):
        self.objects, self.requests, self.fail, self.page = {}, [], None, 1000
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def answer(self, status, body=b""):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_one(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests.append((self.command, self.path))
                if fake.fail:
                    return self.answer(*fake.fail)
                if not fake.signed(self, body):
                    return self.answer(403, b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
                parts = urllib.parse.urlsplit(self.path)
                key = urllib.parse.unquote(parts.path)[len("/packages/"):]
                if self.command == "GET" and not key:
                    return self.answer(200, fake.listing(dict(urllib.parse.parse_qsl(parts.query))))
                if self.command == "PUT":
                    fake.objects[key] = body
                    return self.answer(200)
                if key not in fake.objects:
                    return self.answer(404, b"<Error><Code>NoSuchKey</Code></Error>")
                if self.command == "DELETE":
                    del fake.objects[key]
                    return self.answer(204)
                return self.answer(200, fake.objects[key])

            do_GET = do_PUT = do_DELETE = handle_one

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.target = {**self.target, "endpoint": f"http://127.0.0.1:{self.server.server_port}"}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def signed(self, request, body) -> bool:
        sha256 = request.headers["x-amz-content-sha256"]
        now = datetime.datetime.strptime(request.headers["x-amz-date"], "%Y%m%dT%H%M%SZ")
        sent = {"Content-Length": request.headers["Content-Length"]} if request.command == "PUT" else {}
        again = s3.sign(request.command, self.target["endpoint"] + request.path, sent, sha256, self.target, now)
        return hashlib.sha256(body).hexdigest() == sha256 and again["Authorization"] == request.headers["Authorization"]

    def listing(self, query) -> bytes:
        keys = sorted(k for k in self.objects if k.startswith(query.get("prefix", "")))
        start = int(query.get("continuation-token", 0))
        more = start + self.page < len(keys)
        rows = "".join(f"<Contents><Key>{k}</Key><Size>{len(self.objects[k])}</Size></Contents>"
                       for k in keys[start:start + self.page])
        token = f"<NextContinuationToken>{start + self.page}</NextContinuationToken>" if more else ""
        return (f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                f"<IsTruncated>{str(more).lower()}</IsTruncated>{rows}{token}</ListBucketResult>").encode()


@pytest.fixture
def bucket():
    fake = FakeS3()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture(params=["folder", "s3"])
def repository(request, tmp_path):
    """A repository of each kind of storage."""
    if request.param == "folder":
        found = Repository(storage.FolderStorage(str(tmp_path / "share")))
    else:
        found = Repository(s3.S3Storage(request.getfixturevalue("bucket").target, "team/packages"),
                           settings.own_repository())
    found.storage.create()
    return found


def _file(tmp_path, content=b"a server", name=NAME, folder="files") -> str:
    path = tmp_path / folder / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(content)
    return str(path)


def _by_hand(root, path: str, content=b"a server", checksum=None) -> None:
    """A file put into a repository's folder as a person would."""
    target = os.path.join(root, *path.split("/"))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as f:
        f.write(content)
    if checksum is not None:
        with open(target + ".sha256", "w", encoding="utf-8") as f:
            f.write(checksum)


# --- The layout ------------------------------------------------------------------


def test_versions_sort_by_their_numbers_and_suffix():
    versions = ["11.8.10", "11.8.9", "11.8.10-dev.20261229", "11.8.6-10", "11.8.6-9", "0.167.0", "11.8.10-dev.20261230"]
    assert sorted(versions, key=layout.version_key) == [
        "0.167.0", "11.8.6-9", "11.8.6-10", "11.8.9", "11.8.10", "11.8.10-dev.20261229", "11.8.10-dev.20261230"]
    assert layout.is_dev("11.8.10-dev.20261229") and not layout.is_dev("11.8.6-9")


@pytest.mark.parametrize("version", ["v11.8.10", "latest", "11.8/..", "", "11.8.", "..", "11.8.10-"])
def test_a_version_is_the_full_one(version):
    assert not layout.is_version(version)
    with pytest.raises(DbaError, match="not a package version"):
        layout.unit_path(SERVER, version, "linux-x64")


@pytest.mark.parametrize("platform,good", [
    ("linux-x64", True), ("debian13-arm64", True), ("rhel9-x64", True), ("any", True), ("win32-x64", True),
    ("linux", False), ("debian-x64", False), ("linux-x86_64", False), ("../x", False)])
def test_platforms(platform, good):
    assert layout.is_platform(platform) is good


def test_what_there_is_follows_from_the_paths():
    base = f"{SERVER}/11.8.10/linux-x64/"
    units, findings = layout.read({
        base + NAME: 10, base + NAME + ".sha256": 1,
        f"{SERVER}/11.8.9/linux-x64/mariadb-11.8.9.tar.gz": 5,
        f"{SERVER}/11.8.8/linux-x64/readme.txt": 5,
        f"{SERVER}/latest/linux-x64/mariadb.tar.gz": 5,
        f"{SERVER}/11.8.10/solaris/mariadb.tar.gz": 5,
        f"{SERVER}/stray.tar.gz": 5,
        "future-product/1.0/any/x.tar.gz": 5,
        ".incoming/abc/new/x": 5})
    assert [(u.version, u.platform, u.usable, u.findings) for u in units] == [
        ("11.8.8", "linux-x64", False, ("incomplete", "no_checksum")),
        ("11.8.9", "linux-x64", True, ("no_checksum",)), ("11.8.10", "linux-x64", True, ())]
    assert sorted((f["code"], f["path"]) for f in findings) == [
        ("bad_name", f"{SERVER}/11.8.10/solaris"), ("bad_name", f"{SERVER}/latest"),
        ("bad_name", f"{SERVER}/stray.tar.gz"), ("unknown_product", "future-product")]


def test_a_unit_whose_packages_are_still_copied_is_incomplete():
    base = "maxscale/25.1.1/debian13-x64/"
    files = {base + "a.deb": 1, base + "a.deb.sha256": 1, base + "b.deb.sha256": 1}
    assert not layout.read(files)[0][0].usable
    assert layout.read({**files, base + "b.deb": 1})[0][0].usable


@pytest.mark.parametrize("text,expected", [
    ("{0}  pkg.tar.gz\n", True), ("{0} *pkg.tar.gz", True), ("{0}", True), ("{0}  dist/pkg.tar.gz", True),
    ("{0}  other.tar.gz", False), ("abc  pkg.tar.gz", False), ("", False)])
def test_checksum_files(text, expected):
    digest = "AB" * 32
    assert layout.parse_checksum(text.format(digest).encode(), "pkg.tar.gz") == (digest.lower() if expected else None)


# --- Both kinds of storage ---------------------------------------------------------


def test_an_added_package_is_listed_and_read(repository, tmp_path):
    source = _file(tmp_path)
    unit = repository.add(SERVER, "11.8.10", "linux-x64", [source])

    assert unit.usable and unit.findings == () and unit.package == NAME and unit.files[NAME] == 8
    assert repository.versions(SERVER) == {"11.8.10": {"linux-x64"}}
    with open(repository.file(unit, NAME), "rb") as f:
        assert f.read() == b"a server"
    assert repository.checksum(unit, NAME) == hashlib.sha256(b"a server").hexdigest()
    assert repository.find(SERVER, "11.8.10", "linux-arm64") is None
    assert repository.verify([unit]) == [{"path": f"{unit.path}/{NAME}", "state": "ok"}]


def test_a_published_version_does_not_change(repository, tmp_path):
    repository.add(SERVER, "11.8.10", "linux-x64", [_file(tmp_path)])
    repository.add(SERVER, "11.8.10", "linux-x64", [_file(tmp_path)])  # the same again is fine

    other = _file(tmp_path, b"another", folder="other")
    with pytest.raises(DbaError, match="does not change"):
        repository.add(SERVER, "11.8.10", "linux-x64", [other])
    unit = repository.add(SERVER, "11.8.10", "linux-x64", [other], replace=True)
    with open(repository.file(unit, NAME), "rb") as f:
        assert f.read() == b"another"


def test_what_is_added_must_be_the_products(repository, tmp_path):
    with pytest.raises(DbaError, match="takes one package"):
        repository.add(SERVER, "11.8.10", "linux-x64", [_file(tmp_path, name="grafana.deb")])
    with pytest.raises(DbaError, match="is not a product"):
        repository.add("oracle", "1.0", "linux-x64", [_file(tmp_path)])
    with pytest.raises(DbaError, match="There is no file"):
        repository.add(SERVER, "11.8.10", "linux-x64", [str(tmp_path / "gone.tar.gz")])
    assert repository.units() == []


def test_a_root_without_the_marker_is_no_repository(tmp_path, bucket):
    (tmp_path / "unmounted").mkdir()
    for place in (storage.FolderStorage(str(tmp_path / "unmounted")), s3.S3Storage(bucket.target, "typo")):
        with pytest.raises(DbaError, match="is not a package repository"):
            place.files()


# --- The folder --------------------------------------------------------------------


def test_files_put_into_place_by_hand_are_available(tmp_path):
    root = tmp_path / "share"
    repository = Repository(storage.FolderStorage(str(root)))
    repository.storage.create()
    _by_hand(root, f"{SERVER}/11.8.10/linux-x64/{NAME}")

    [unit] = repository.units()
    assert unit.usable and unit.findings == ("no_checksum",)
    assert repository.verify([unit])[0]["state"] == "no_checksum"
    assert repository.verify([unit], write_missing=True)[0]["state"] == "checksum_written"
    [unit] = repository.units()
    assert unit.findings == ()


def test_a_damaged_package_is_not_handed_out(tmp_path):
    root = tmp_path / "share"
    repository = Repository(storage.FolderStorage(str(root)))
    repository.storage.create()
    unit = repository.add(SERVER, "11.8.10", "linux-x64", [_file(tmp_path)])
    _by_hand(root, f"{unit.path}/{NAME}", b"half a s")

    with pytest.raises(DbaError, match="does not match its checksum"):
        repository.file(unit, NAME)
    assert repository.verify([unit])[0]["state"] == "damaged"


def test_adding_leaves_nothing_half_done(tmp_path, monkeypatch):
    root = tmp_path / "share"
    repository = Repository(storage.FolderStorage(str(root)))
    repository.storage.create()
    old = repository.add(SERVER, "11.8.10", "linux-x64", [_file(tmp_path)])
    rename, calls = os.rename, []

    def failing(source, target):
        calls.append(target)
        if len(calls) == 2:
            raise OSError("no space")
        rename(source, target)

    monkeypatch.setattr(storage.os, "rename", failing)
    with pytest.raises(DbaError, match="no space"):
        repository.add(SERVER, "11.8.10", "linux-x64", [_file(tmp_path, b"new", folder="new")], replace=True)
    with open(repository.file(old, NAME), "rb") as f:
        assert f.read() == b"a server"
    assert os.listdir(root / ".incoming") == []


# --- S3 ----------------------------------------------------------------------------


def test_the_signature_is_the_one_amazon_documents():
    """The example GET Object of the Signature Version 4 documentation."""
    target = {"region": "us-east-1", "access_key_id": "AKIAIOSFODNN7EXAMPLE",
              "secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"}
    headers = s3.sign("GET", "https://examplebucket.s3.amazonaws.com/test.txt", {"Range": "bytes=0-9"},
                      hashlib.sha256(b"").hexdigest(), target, datetime.datetime(2013, 5, 24))
    assert headers["Authorization"].endswith(
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")


def test_an_s3_listing_comes_in_pages_and_is_reused(bucket, tmp_path):
    repository = Repository(s3.S3Storage(bucket.target), settings.own_repository())
    repository.storage.create()
    for patch in range(5):
        repository.add(SERVER, f"11.8.{patch}", "linux-x64", [_file(tmp_path)])
    bucket.page = 3
    repository.storage._changed()
    bucket.requests.clear()
    assert len(repository.units()) == len(repository.units()) == 5
    assert len(bucket.requests) == 4  # 11 objects, 3 a page


def test_a_unit_in_s3_appears_with_its_last_package(bucket, tmp_path):
    repository = Repository(s3.S3Storage(bucket.target), settings.own_repository())
    repository.storage.create()
    bucket.requests.clear()
    files = [_file(tmp_path, name=name) for name in ("a.deb", "b.deb")]
    repository.add("maxscale", "25.1.1", "debian13-x64", files)
    puts = [path.rsplit("/", 1)[-1] for method, path in bucket.requests if method == "PUT"]
    assert puts == ["a.deb.sha256", "b.deb.sha256", "a.deb", "b.deb"]


def test_a_package_from_s3_is_downloaded_once_and_checked(bucket, tmp_path):
    repository = Repository(s3.S3Storage(bucket.target), settings.own_repository())
    repository.storage.create()
    unit = repository.add(SERVER, "11.8.10", "linux-x64", [_file(tmp_path)])
    key = f"{unit.path}/{NAME}"

    first = repository.file(unit, NAME)
    bucket.requests.clear()
    assert repository.file(unit, NAME) == first
    assert not any(path.endswith(NAME) for _, path in bucket.requests)
    os.remove(first)
    bucket.objects[key] = b"changed!"
    with pytest.raises(DbaError, match="does not match its checksum"):
        repository.file(unit, NAME)


def test_s3_errors_name_the_cause_and_no_secret(bucket):
    wrong = s3.S3Storage({**bucket.target, "secret_access_key": "wrong"})
    with pytest.raises(DbaError, match="HTTP 403, AccessDenied") as e:
        bucket.fail = (403, b"<Error><Code>AccessDenied</Code><Message>AKTEST the-secret</Message></Error>")
        wrong.files()
    assert "secret" not in str(e.value) and "AKTEST" not in str(e.value)
    bucket.fail = (200, b'<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>')
    with pytest.raises(DbaError, match="no S3 listing"):
        wrong.files()
    gone = s3.S3Storage({**bucket.target, "endpoint": "http://127.0.0.1:9"})
    with pytest.raises(DbaError, match="does not answer"):
        gone.files()


# --- The settings ------------------------------------------------------------------


def test_without_settings_the_repository_is_the_users_own(own_packages):
    assert settings.read() == settings.Settings()
    assert settings.open_repository().location == own_packages


def test_the_settings_are_kept_and_make_an_empty_folder_a_repository(tmp_path, own_settings):
    share = tmp_path / "share"
    with pytest.raises(DbaError, match="There is no folder"):
        settings.write(str(share))
    share.mkdir()
    assert service.set_repository(str(share), downloads=False) == {
        "location": str(share), "downloads": False, "require_checksums": False}
    assert (share / ".mariadb-packages").is_file()
    assert settings.read() == settings.Settings(str(share), downloads=False)
    with pytest.raises(DbaError, match="full path"):
        settings.write("share")
    with pytest.raises(DbaError, match="true or false"):
        settings.write(str(share), downloads="no")


def test_damaged_settings_are_never_taken_for_the_defaults(own_settings):
    (own_settings / settings.SETTINGS_FILE).write_text('{"downloads": false', encoding="utf-8")
    with pytest.raises(DbaError, match="cannot be read"):
        settings.read()


def test_an_s3_location_names_a_stored_target(monkeypatch, bucket, own_settings):
    stored = dict(bucket.target)
    monkeypatch.setattr(settings.s3_targets, "read_target", lambda name, context: {**stored, "name": name})
    settings.write("s3://lab/team/packages", context="MCP")
    assert "team/packages/.mariadb-packages" in bucket.objects
    kept = (own_settings / settings.SETTINGS_FILE).read_text(encoding="utf-8")
    assert json.loads(kept)["context"] == "MCP" and "the-secret" not in kept

    first = settings.open_repository()
    assert settings.open_repository() is first
    stored["secret_access_key"] = "changed since"
    assert settings.open_repository() is not first
    with pytest.raises(DbaError, match="prefix"):
        settings.write("s3://lab/../x")


# --- The topology manager ------------------------------------------------------------


def _share(tmp_path, downloads=False, require_checksums=False) -> str:
    share = tmp_path / "share"
    share.mkdir(exist_ok=True)
    settings.write(str(share), downloads, require_checksums)
    return str(share)


def test_without_downloads_only_the_repository_counts(tmp_path, offline):
    share = _share(tmp_path)
    assert server_packages.published_versions(server_packages.LINUX_PLATFORMS) == []
    for version in ("11.8.9", "11.8.10", "11.8.10-dev.20261229", "12.3.4"):
        _by_hand(share, f"{SERVER}/{version}/linux-x64/mariadb-{version}.tar.gz")

    # a node of the one architecture there is can be given them
    assert server_packages.published_versions(server_packages.LINUX_PLATFORMS) == ["11.8.9", "11.8.10", "12.3.4"]
    assert server_packages.published_versions(("linux-x64",), latest=True) == ["11.8.10", "12.3.4"]
    assert server_packages.published_versions(("linux-arm64",)) == []
    assert server_packages.newest_series() == "12.3"
    info = server_packages.package_info("11.8.10", "linux-x64")
    assert info == {"version": "11.8.10", "url": "", "sha256": hashlib.sha256(b"a server").hexdigest()}
    assert server_packages.fetch_package("11.8.10", "linux-x64").startswith(share)
    for call in (server_packages.package_info, server_packages.fetch_package):
        with pytest.raises(DbaError, match="downloads are turned off"):
            call("11.8.10", "linux-arm64")


def test_with_downloads_the_index_adds_to_the_repository(tmp_path):
    index = server_packages._index_versions(server_packages.LINUX_PLATFORMS)
    share = _share(tmp_path, downloads=True)
    for platform in server_packages.LINUX_PLATFORMS:
        _by_hand(share, f"{SERVER}/99.1.1/{platform}/mariadb-99.1.1.tar.gz")
    _by_hand(share, f"{SERVER}/99.2.0/linux-x64/mariadb-99.2.0.tar.gz")
    assert server_packages.published_versions(server_packages.LINUX_PLATFORMS) == [*index, "99.1.1"]


def test_a_package_the_index_publishes_anew_is_fetched_only_with_downloads(tmp_path, offline):
    """A release rebuilt since: a closed network goes on with what it has."""
    version = server_packages._index_versions(("linux-x64",), latest=True)[-1]
    _by_hand(_share(tmp_path), f"{SERVER}/{version}/linux-x64/mariadb-{version}.tar.gz", b"an older build")
    older = hashlib.sha256(b"an older build").hexdigest()
    assert server_packages.package_info(version, "linux-x64")["sha256"] == older
    _share(tmp_path, downloads=True)
    assert server_packages.package_info(version, "linux-x64")["sha256"] != older


def test_the_shell_is_the_newest_of_the_repository_and_the_index(tmp_path, offline):
    published = server_packages._index_shell_package("linux-x64")
    share = _share(tmp_path, downloads=True)
    assert server_packages.shell_package("linux-x64") == published
    _by_hand(share, "mariadb-shell/1.0.0/linux-x64/mariadb-shell-1.0.0.tar.gz", b"old")
    _by_hand(share, "mariadb-shell/99.1.0-dev.20261229/linux-x64/mariadb-shell-99.1.0.tar.gz", b"dev")
    assert server_packages.shell_package("linux-x64") == published
    _by_hand(share, "mariadb-shell/99.0.0/linux-x64/mariadb-shell-99.0.0.tar.gz", b"new")
    found = server_packages.shell_package("linux-x64")
    assert (found.version, found.url) == ("99.0.0", "")
    with open(server_packages.fetch_shell_package(found, "linux-x64"), "rb") as f:
        assert f.read() == b"new"
    _share(tmp_path)
    with pytest.raises(DbaError, match="downloads are turned off"):
        server_packages.shell_package("linux-arm64")


@pytest.mark.parametrize("required,severity", [(False, "warning"), (True, "error")])
def test_a_topology_names_a_package_without_a_checksum(tmp_path, offline, required, severity):
    share = _share(tmp_path, require_checksums=required)
    _by_hand(share, f"{SERVER}/11.8.10/linux-x64/{NAME}")
    document = doc_lib.new_document("shop", "11.8", "async", 3)
    found = [f for f in deployments._validate(document) if f["code"] == "package_without_checksum"]
    assert [(f["path"], f["severity"]) for f in found] == [("/design/sets/main/version", severity)]
    if required:
        with pytest.raises(DbaError, match="has no checksum"):
            server_packages.package_info("11.8.10", "linux-x64")
    digest = hashlib.sha256(b"a server").hexdigest()
    _by_hand(share, f"{SERVER}/11.8.10/linux-x64/{NAME}", checksum=f"{digest}  {NAME}\n")
    assert not [f for f in deployments._validate(document) if f["code"] == "package_without_checksum"]


def test_a_repository_that_cannot_be_read_is_found_before_anything_is_made(tmp_path, offline):
    share = _share(tmp_path)
    os.remove(os.path.join(share, ".mariadb-packages"))  # as where the share is not mounted
    [found] = [f for f in deployments._validate(doc_lib.new_document("shop", "11.8", "async", 3))
               if f["code"] == "package_repository"]
    assert found["severity"] == "error" and "is not a package repository" in found["message"]


def test_a_topology_names_the_architecture_a_closed_network_lacks(tmp_path, offline):
    _by_hand(_share(tmp_path), f"{SERVER}/11.8.10/linux-x64/{NAME}")
    document = doc_lib.new_document("shop", "11.8", "async", 3)
    [found] = [f for f in deployments._validate(document) if f["code"] == "package_missing"]
    assert "`linux-arm64`" in found["message"] and found["severity"] == "warning"
    _share(tmp_path, downloads=True)
    assert not [f for f in deployments._validate(document) if f["code"] == "package_missing"]


def test_a_sandbox_is_installed_from_the_repository_without_downloads(tmp_path, monkeypatch, offline):
    monkeypatch.setattr(server_packages, "server_root", lambda: str(tmp_path / "servers"))
    monkeypatch.setattr(server_packages, "platform_key", lambda: "linux-x64")
    content = io.BytesIO()
    with tarfile.open(fileobj=content, mode="w:gz") as archive:
        info = tarfile.TarInfo("mariadb/bin/mariadbd")
        info.size, info.mode = 2, 0o755
        archive.addfile(info, io.BytesIO(b"#!"))
    share = _share(tmp_path)
    _by_hand(share, f"{SERVER}/11.8.10/linux-x64/{NAME}", content.getvalue())

    assert server_packages.available_versions() == server_packages.available_versions("11") == ["11.8.10"]
    assert os.path.isfile(os.path.join(server_packages.install("11.8.10"), "bin", "mariadbd"))
    assert os.path.isfile(os.path.join(share, SERVER, "11.8.10", "linux-x64", NAME)), "the package stays"
    for call, argument in ((server_packages.available_versions, "12.3"), (server_packages.install, "12.3.4")):
        with pytest.raises(DbaError, match="downloads are turned off"):
            call(argument)


# --- The functions -----------------------------------------------------------------


def test_packages_are_added_listed_and_verified_through_the_functions(tmp_path):
    share = _share(tmp_path)
    added = task_ended(service.change_packages("add", SERVER, "11.8.10", "linux-x64", [_file(tmp_path)]))
    assert added["status"] == "COMPLETED" or added["result"]["version"] == "11.8.10"
    answer = service.get_packages(version="11.8")
    assert answer["repository"]["location"] == share and answer["findings"] == []
    assert [(p["product"], p["version"], p["platform"], p["findings"]) for p in answer["packages"]] == [
        (SERVER, "11.8.10", "linux-x64", [])]
    assert service.get_packages(version="11.80")["packages"] == service.get_packages(version="1")["packages"][1:]
    _by_hand(share, f"{SERVER}/11.8.10/linux-x64/{NAME}", b"damaged!")
    checked = task_ended(service.change_packages("verify", version="11.8"))["result"]
    assert checked["damaged"] == [f"{SERVER}/11.8.10/linux-x64/{NAME}"]
    assert {p["product"] for p in service.get_packages("products")["products"]} == set(layout.PRODUCTS)


def test_an_agent_adds_but_is_asked_before_it_replaces(tmp_path):
    _share(tmp_path)
    arguments = (SERVER, "11.8.10", "linux-x64", [_file(tmp_path)])
    task_ended(service.change_packages("add", *arguments, caller=AN_AGENT))
    asked = []

    def ask(message):
        asked.append(message)
        return False

    with pytest.raises(PolicyRefusal):
        service.change_packages("add", *arguments, {"replace": True}, caller=AN_AGENT, ask=ask)
    assert len(asked) == 1 and re.search(r"11\.8\.10", asked[0])


@pytest.mark.parametrize("arguments,message", [
    (("remove",), "`action` is one of"), (("add", SERVER), "needs `product`"),
    (("add", SERVER, "11.8.10", "linux-x64", "/a/file"), "needs `product`"),
    (("add", SERVER, "11.8", "linux", ["/a"]), "not a platform"),
    (("verify", None, None, None, ["/a"]), "takes no `files`"),
    (("verify", None, None, None, None, {"replace": True}), "takes the option `write_checksums`"),
    (("verify", "oracle"), "is not a product")])
def test_bad_arguments_are_refused_before_a_task_starts(tmp_path, arguments, message):
    _share(tmp_path)
    with pytest.raises(DbaError, match=message):
        service.change_packages(*arguments)
