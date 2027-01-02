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
import tarfile
import threading
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dba_plugin.dba_core.lib import deployments, server_packages
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout, publishers, s3, service, settings, storage
from dba_plugin.dba_core.lib.packages.repository import Repository
from dba_plugin.dba_core.lib.policy import PolicyRefusal
from dba_plugin.dba_core.lib.topology import catalogue, document as doc_lib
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


def _change(action, options=None, **kwargs):
    ended = task_ended(service.change_packages(f"{action}_packages", options, **kwargs))
    assert ended["status"] == "completed", ended.get("error")
    return ended["result"]


def _added(tmp_path, version="11.8.10", platform="linux-x64", **options) -> dict:
    return {"product": SERVER, "version": version, "platform": platform, "files": [_file(tmp_path)], **options}


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def test_packages_are_added_listed_and_verified(tmp_path):
    share = _share(tmp_path)
    assert _change("add", _added(tmp_path))["version"] == "11.8.10"
    answer = service.get_packages(version="11.8")
    assert answer["repository"]["location"] == share and answer["findings"] == []
    assert [(p["product"], p["version"], p["platform"], p["findings"]) for p in answer["packages"]] == [
        (SERVER, "11.8.10", "linux-x64", [])]
    assert service.get_packages(version="11.80")["packages"] == service.get_packages(version="1")["packages"] == []
    _by_hand(share, f"{SERVER}/11.8.10/linux-x64/{NAME}", b"damaged!")
    checked = _change("verify", {"product": SERVER, "version": "11.8"})
    assert checked["damaged"] == [f"{SERVER}/11.8.10/linux-x64/{NAME}"] and "damaged" in checked["summary"]
    products = {p["product"]: p for p in service.get_packages("products")["products"]}
    assert set(products) == set(layout.PRODUCTS)
    assert products["prometheus"]["can_fetch"] and not products["maxscale"]["can_fetch"]


def _asker(answer: bool):
    asked = []

    def ask(message):
        asked.append(message)
        return answer
    return ask, asked


def test_an_agent_adds_but_is_asked_before_it_replaces(tmp_path):
    _share(tmp_path)
    _change("add", _added(tmp_path), caller=AN_AGENT)
    ask, asked = _asker(False)
    with pytest.raises(PolicyRefusal):
        service.change_packages("add_packages", _added(tmp_path, replace=True), caller=AN_AGENT, ask=ask)
    assert len(asked) == 1 and "11.8.10" in asked[0]


@pytest.mark.parametrize("action,options,message", [
    ("explode", {}, "is no package action"), ("add", {"product": SERVER}, "needs the options"),
    ("add", {"product": SERVER, "version": "11.8.10", "platform": "linux-x64", "files": "/a/file"}, "a list of texts"),
    ("add", {"product": SERVER, "version": "11.8", "platform": "linux", "files": ["/a"]}, "not a platform"),
    ("verify", {"files": ["/a"]}, "takes the options"), ("verify", {"write_checksums": "yes"}, "true or false"),
    ("verify", {"product": "oracle"}, "is not a product"), ("verify", {"version": "11.8"}, "needs the `product`"),
    ("verify", {"platforms": ["solaris"]}, "not a platform"), ("copy", {}, "needs the option `to`"),
    ("fetch", {}, "needs the option `product`"), ("fetch", {"product": "maxscale"}, "needs a download key"),
    ("fetch", {"product": "garbd"}, "no place it is published"),
    ("remove", {"product": SERVER}, "needs the options"),
    ("remove", {"product": SERVER, "version": "11.8"}, "Name the full version")])
def test_bad_options_are_refused_before_a_task_starts(tmp_path, offline, action, options, message):
    _share(tmp_path, downloads=True)
    with pytest.raises(DbaError, match=message):
        service.change_packages(f"{action}_packages", options)


# --- Fetching ----------------------------------------------------------------------


class Publisher:
    """Answers urlopen with GitHub's and Grafana's listings and the packages."""

    def __init__(self, monkeypatch):
        self.answers, self.asked = {}, []
        publishers._listings.clear()
        monkeypatch.setattr(server_packages, "index_packages", lambda: [])
        monkeypatch.setattr(server_packages.urllib.request, "urlopen", self.open)

    def open(self, request, timeout=None):
        url = request if isinstance(request, str) else request.full_url
        self.asked.append(url)
        if url not in self.answers:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        response = io.BytesIO(self.answers[url])
        response.headers = {"Content-Length": str(len(self.answers[url]))}
        response.status = 200
        return response

    def releases(self, repository, *releases, count=30):
        """Each release: its version, its files' names and contents, and more of its members."""
        listing = []
        for version, files, more in releases:
            assets = []
            for name, content in files.items():
                url = f"https://github.example/{version}/{name}"
                self.answers[url] = content
                assets.append({"name": name, "size": len(content), "digest": "sha256:" + _digest(content),
                               "browser_download_url": url})
            listing.append({"tag_name": f"v{version}", "draft": False, "prerelease": False, "assets": assets, **more})
        self.answers[f"https://api.github.com/repos/{repository}/releases?per_page={count}"] = \
            json.dumps(listing).encode()


def _exporter(version, content=b"exporter"):
    return (version, {f"node_exporter-{version}.linux-{arch}.tar.gz": content + arch.encode()
                      for arch in ("amd64", "arm64", "armv7")}, {})


@pytest.fixture
def publisher(monkeypatch, tmp_path):
    found = Publisher(monkeypatch)
    _share(tmp_path, downloads=True)
    found.releases("prometheus/node_exporter", (*_exporter("1.14.0")[:2], {"prerelease": True}), _exporter("1.13.1"),
                   _exporter("1.12.0"))
    yield found
    publishers._listings.clear()


def test_the_newest_release_is_fetched_checked_and_not_fetched_twice(publisher, tmp_path):
    fetched = _change("fetch", {"product": "node-exporter"})
    assert fetched["fetched"] == ["node-exporter/1.13.1/linux-arm64", "node-exporter/1.13.1/linux-x64"][::-1]
    [unit, _] = settings.open_repository().units("node-exporter")
    assert unit.findings == () and unit.package == "node_exporter-1.13.1.linux-arm64.tar.gz"
    again = _change("fetch", {"product": "node-exporter", "version": "1.13"})
    assert again["fetched"] == [] and len(again["present"]) == 2
    assert _change("fetch", {"product": "node-exporter", "version": "1.12.0", "platforms": ["linux-x64"]})[
        "fetched"] == ["node-exporter/1.12.0/linux-x64"]
    with pytest.raises(DbaError, match="is not published for"):
        service.change_packages("fetch_packages", {"product": "node-exporter", "version": "2.0"})
    with pytest.raises(DbaError, match="not published for `win32-x64`"):
        service.change_packages("fetch_packages", {"product": "node-exporter", "platforms": ["win32-x64", "linux-x64"]})


def test_a_download_that_does_not_match_is_not_kept(publisher):
    publisher.answers["https://github.example/1.13.1/node_exporter-1.13.1.linux-amd64.tar.gz"] = b"something else"
    ended = task_ended(service.change_packages("fetch_packages", {"product": "node-exporter",
                                                                  "platforms": ["linux-x64"]}))
    assert ended["status"] != "completed"
    assert settings.open_repository().units() == []


def test_a_dry_run_changes_nothing(publisher, tmp_path):
    plan = _change("fetch", {"product": "node-exporter", "dry_run": True})
    assert plan["size"] == 2 * len(b"exporteramd64") and len(plan["fetch"]) == 2
    assert settings.open_repository().units() == []
    _change("fetch", {"product": "node-exporter"})
    plan = _change("copy", {"to": str(tmp_path / "disk"), "dry_run": True})
    assert len(plan["copy"]) == 2 and not (tmp_path / "disk").exists()


def test_an_agent_is_asked_above_the_limit_only(publisher, monkeypatch):
    ask, asked = _asker(False)
    _change("fetch", {"product": "node-exporter", "platforms": ["linux-x64"]}, caller=AN_AGENT, ask=ask)
    assert asked == []
    monkeypatch.setattr(service, "FETCH_LIMIT", 5)
    with pytest.raises(PolicyRefusal):
        service.change_packages("fetch_packages", {"product": "node-exporter"}, caller=AN_AGENT, ask=ask)
    assert len(asked) == 1 and "download of" in asked[0]
    _change("fetch", {"product": "node-exporter"})  # a person is not


def test_without_downloads_nothing_is_fetched_or_looked_up(tmp_path, offline):
    _share(tmp_path)
    for call in (lambda: service.change_packages("fetch_packages", {"product": "prometheus"}),
                 lambda: service.get_packages("package_updates")):
        with pytest.raises(DbaError, match="Downloads are turned off"):
            call()


def test_content_that_changed_at_the_publisher_is_left_and_named(publisher, tmp_path):
    _by_hand(settings.read().location, "node-exporter/1.13.1/linux-x64/node_exporter-1.13.1.linux-amd64.tar.gz", b"old")
    answer = _change("fetch", {"product": "node-exporter", "platforms": ["linux-x64"]})
    assert answer["fetched"] == [] and answer["different"] == ["node-exporter/1.13.1/linux-x64"]


def test_a_server_the_index_names_is_offered_as_the_index_has_it(publisher, monkeypatch):
    names = [f"mariadb-11.8.{patch}-linux-glibc2.34-x86-64bit-sandbox.tar.gz" for patch in (10, 11)]
    publisher.releases("mariadb-corporation/mariadb-shell", ("27.1.0", {name: b"rebuilt" for name in names},
                                                              {"prerelease": True}))
    monkeypatch.setattr(server_packages, "index_packages", lambda: [
        ("11.8.10", {"os": "linux-x64", "url": f"https://example.com/a/{names[0]}", "sha256sum": "AB" * 32})])
    found = {offer.version: offer for offer in publishers.offers(SERVER)}
    assert found["11.8.10"].sha256 == "ab" * 32 and found["11.8.10"].name == names[0]
    assert found["11.8.11"].sha256 == _digest(b"rebuilt")
    assert publishers.offers("mariadb-shell") == [], "a server is no shell"


def test_the_workbench_for_a_server_is_told_from_the_desktop_app(publisher, tmp_path):
    names = ["mariadb-shell-workbench-27.1.0-linux-x64.tar.gz", "mariadb-shell-workbench-server-27.1.0-linux-x64.tar.gz",
             "mariadb-shell-workbench-server-27.1.0-linux-arm64.tar.gz"]
    publisher.releases("mariadb-corporation/mariadb-shell-workbench",
                       ("27.1.0", {name: b"wb" for name in names}, {"prerelease": True}))
    assert {(o.platform, o.name) for o in publishers.offers(layout.WORKBENCH)} == {
        ("linux-x64", names[1]), ("linux-arm64", names[2])}
    assert server_packages.available_version(layout.WORKBENCH, "linux-x64") == "27.1.0"
    _by_hand(settings.read().location, f"{layout.WORKBENCH}/26.12.2/linux-x64/{names[1].replace('27.1.0', '26.12.2')}", b"own")
    assert server_packages.available_version(layout.WORKBENCH, "linux-x64") == "26.12.2", "the repository's goes first"
    assert server_packages.available_version(layout.WORKBENCH, "linux-x64", newest=True) == "27.1.0", "an upgrade wants the newest"
    _by_hand(settings.read().location, f"{layout.WORKBENCH}/27.2.0/linux-x64/{names[1].replace('27.1.0', '27.2.0')}", b"own")
    assert server_packages.available_version(layout.WORKBENCH, "linux-x64", newest=True) == "27.2.0"


def test_an_older_version_is_looked_up_by_its_tag(publisher):
    version, files, more = _exporter("1.0.1")
    publisher.releases("x/y", (version, files, more))
    [release] = json.loads(publisher.answers["https://api.github.com/repos/x/y/releases?per_page=30"])
    publisher.answers["https://api.github.com/repos/prometheus/node_exporter/releases/tags/v1.0.1"] = \
        json.dumps(release).encode()
    assert "1.0.1" in {offer.version for offer in publishers.offers("node-exporter", "1.0.1")}


def test_grafana_has_a_listing_of_its_own(publisher):
    base = "https://grafana.com/api/grafana/versions"
    publisher.answers[base] = json.dumps({"items": [
        {"version": "13.5.0-1", "channels": {"stable": False}}, {"version": "13.4.1", "channels": {"stable": True}},
        {"version": "12.9.0", "channels": {"stable": True}}]}).encode()
    for version in ("13.4.1", "12.9.0"):
        url = f"https://dl.grafana.com/grafana_{version}_linux_amd64.tar.gz"
        publisher.answers[url] = b"grafana"
        publisher.answers[f"{base}/{version}/packages"] = json.dumps({"items": [
            {"os": "linux", "arch": "amd64", "url": url, "sha256": _digest(b"grafana")},
            {"os": "deb", "arch": "amd64", "url": url.replace("tar.gz", "deb"), "sha256": "00" * 32}]}).encode()
    options = {"product": "grafana", "platforms": ["linux-x64"]}
    assert _change("fetch", options)["size"] == 7
    assert _change("fetch", {**options, "version": "12.9"})["fetched"] == ["grafana/12.9.0/linux-x64"]


def test_updates_are_the_newer_releases_of_what_is_held(publisher, monkeypatch, tmp_path):
    names = "mariadb-{}-linux-glibc2.34-x86-64bit-sandbox.tar.gz"
    publisher.releases("mariadb-corporation/mariadb-shell", ("27.1.0", {
        names.format(v): b"x" for v in ("10.11.20", "11.8.9", "11.8.11", "12.3.4")}, {}))
    share = settings.read().location
    for path in (f"{SERVER}/11.8.10/linux-x64/{NAME}", f"{SERVER}/11.8.12-dev.20261229/linux-x64/{NAME}",
                 "node-exporter/1.13.1/linux-x64/node_exporter-1.13.1.tar.gz",
                 "prometheus/3.0.0/linux-x64/prometheus-3.0.0.tar.gz"):
        _by_hand(share, path)
    answer = service.get_packages("package_updates")
    assert answer["updates"] == [{"product": SERVER, "version": "11.8.11", "held": "11.8.10"},
                                 {"product": SERVER, "version": "12.3.4", "held": None}]
    [found] = answer["findings"]
    assert found["path"] == "prometheus" and "HTTP 404" in found["message"]


# --- Copying and removing -----------------------------------------------------------


@pytest.mark.parametrize("place", ["folder", "s3"])
def test_a_copy_is_a_repository_of_its_own(tmp_path, monkeypatch, bucket, place):
    _share(tmp_path)
    for version in ("11.8.10", "12.3.4"):
        _change("add", _added(tmp_path, version))
    monkeypatch.setattr(settings.s3_targets, "read_target", lambda name, context: {**bucket.target, "name": name})
    to = str(tmp_path / "disk") if place == "folder" else "s3://lab/disk"
    copied = _change("copy", {"to": to, "product": SERVER, "version": "11.8"}, caller=AN_AGENT)
    assert copied["copied"] == [f"{SERVER}/11.8.10/linux-x64"]
    again = _change("copy", {"to": to})
    assert again["copied"] == [f"{SERVER}/12.3.4/linux-x64"] and again["present"] == [f"{SERVER}/11.8.10/linux-x64"]

    target = settings.open_target(to, "GUI")
    assert {entry["state"] for entry in target.verify(target.units())} == {"ok"}
    target.add(SERVER, "12.3.4", "linux-x64", [_file(tmp_path, b"other", folder="o")], replace=True)
    assert _change("copy", {"to": to})["different"] == [f"{SERVER}/12.3.4/linux-x64"]
    ask, asked = _asker(True)
    assert _change("copy", {"to": to, "replace": True}, caller=AN_AGENT, ask=ask)["copied"] and len(asked) == 1


def test_a_copy_goes_to_an_empty_or_new_folder_only(tmp_path):
    share = _share(tmp_path)
    _change("add", _added(tmp_path))
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "letter.txt").write_text("x")
    for to, message in ((str(tmp_path / "home"), "holds other files"), (share, "is the package repository itself"),
                        (str(tmp_path / "unmounted" / "packages"), "check that it is mounted")):
        with pytest.raises(DbaError, match=message):
            service.change_packages("copy_packages", {"to": to})
    assert sorted(os.listdir(tmp_path / "home")) == ["letter.txt"]


def test_a_damaged_package_is_not_copied(tmp_path):
    share = _share(tmp_path)
    _change("add", _added(tmp_path))
    _by_hand(share, f"{SERVER}/11.8.10/linux-x64/{NAME}", b"damaged!")
    ended = task_ended(service.change_packages("copy_packages", {"to": str(tmp_path / "disk")}))
    assert "It was not copied" in str(ended["error"])


def test_a_topology_names_what_to_copy(tmp_path):
    share = _share(tmp_path)
    document = doc_lib.new_document("shop", "11.8", "async", 3)
    for version in ("11.8.9", "11.8.10", "12.3.4"):
        _change("add", _added(tmp_path, version))
    assert service.get_packages(document=document)["needs"] == [
        {"product": SERVER, "wanted": "11.8", "version": "11.8.10", "missing_platforms": ["linux-arm64"]},
        {"product": "mariadb-shell", "wanted": None, "version": None,
         "missing_platforms": ["linux-x64", "linux-arm64"]}]
    options = {"to": str(tmp_path / "disk")}
    with pytest.raises(DbaError, match="lacks `mariadb-shell`"):
        service.change_packages("copy_packages", options, document)
    _by_hand(share, "mariadb-shell/26.12.2/linux-x64/mariadb-shell-26.12.2.tar.gz")
    assert _change("copy", options, document=document)["copied"] == [
        f"{SERVER}/11.8.10/linux-x64", "mariadb-shell/26.12.2/linux-x64"]
    with pytest.raises(DbaError, match="not both"):
        service.change_packages("copy_packages", {**options, "product": SERVER}, document)


@pytest.mark.parametrize("required,severity", [(False, "warning"), (True, "error")])
def test_the_workbenchs_package_without_a_checksum_is_named_where_it_is_installed_from(tmp_path, required, severity):
    share = _share(tmp_path, require_checksums=required)
    _by_hand(share, "mariadb-shell-workbench/26.12.2/linux-x64/mariadb-shell-workbench-server-26.12.2-linux-x64.tar.gz")
    document = doc_lib.new_document("shop", "11.8")
    document["design"]["groups"]["mgmt"] = {"components": ["workbench"], "count": 1}

    def found(vendor):
        document["targets"]["lab"] = {"vendor": vendor}
        return [(f["path"], f["severity"], f["targets"]) for f in deployments._package_findings(document, [])
                if f["code"] == "package_without_checksum"]

    assert found("hetzner") == [("/design/groups/mgmt/components", severity, ["lab"])]
    assert found("proxmox") == [], "there it comes with the template"


def test_a_topology_with_an_arbitrator_needs_garbd(tmp_path):
    share = _share(tmp_path)
    document = doc_lib.new_document("shop", "11.8")
    assert "garbd" not in [need["product"] for need in service.get_packages(document=document)["needs"]]
    document["design"]["groups"]["arb"] = {"components": ["garbd"], "count": 1, "set": "main"}

    def missing():
        return [f["path"] for f in deployments._package_findings(document, []) if "`garbd`" in f["message"]]

    _by_hand(share, "garbd/26.4.27.1-dev.20261230/linux-x64/garbd-26.4.27.1.tar.gz")
    assert missing() == ["/design/groups/arb/components"], "a build between releases is not taken by itself"
    _by_hand(share, "garbd/26.4.27.1/linux-x64/garbd-26.4.27.1.tar.gz")
    assert missing() == ["/design/groups/arb/components"], "none for arm64"
    _by_hand(share, "garbd/26.4.27.1/linux-arm64/garbd-26.4.27.1.tar.gz")
    assert missing() == []
    assert "package_without_checksum" in [f["code"] for f in deployments._package_findings(document, [])]
    assert {"product": "garbd", "wanted": None, "version": "26.4.27.1",
            "missing_platforms": []} in service.get_packages(document=document)["needs"]


def test_a_topologys_download_leaves_out_what_is_published_nowhere(tmp_path, monkeypatch):
    _share(tmp_path, downloads=True)
    asked = []
    monkeypatch.setattr(service.publishers, "offers", lambda product, version=None: asked.append(product) or [
        service.publishers.Offer(product, version if version and version.count(".") == 2 else "11.8.10", platform,
                                 "x.tar.gz", "https://example.com/x", "0" * 64, 1)
        for platform in ("linux-x64", "linux-arm64") if product != layout.WORKBENCH])
    document = doc_lib.new_document("shop", "11.8")
    document["design"]["groups"]["arb"] = {"components": ["garbd"], "count": 1, "set": "main"}
    planned = _change("fetch", {"dry_run": True}, document=document)
    assert asked == [SERVER, "mariadb-shell"] and planned["not_fetched"] == ["garbd"]
    asked.clear()
    document["design"]["groups"]["mgmt"] = {"components": ["workbench"], "count": 1}
    document["targets"]["lab"] = {"vendor": "hetzner"}
    planned = _change("fetch", {"dry_run": True}, document=document)
    assert layout.WORKBENCH in asked and planned["not_fetched"] == ["garbd", layout.WORKBENCH], "no release has it yet"
    assert "add it with `add_packages`" in planned["summary"]


@pytest.mark.parametrize("place", ["folder", "s3"])
def test_removing_always_asks_an_agent_and_names_who_uses_it(tmp_path, monkeypatch, bucket, place):
    from dba_plugin.dba_core.lib import store

    if place == "s3":
        monkeypatch.setattr(settings.s3_targets, "read_target", lambda name, context: {**bucket.target, "name": name})
        settings.write("s3://lab", downloads=False)
    else:
        _share(tmp_path)
    for platform in ("linux-x64", "linux-arm64"):
        _change("add", _added(tmp_path, platform=platform))
    path = str(tmp_path / "shop.topology.json")
    doc_lib.save(path, doc_lib.new_document("shop", "11.8", "async", 3))
    monkeypatch.setattr(store.FileStore, "list_records", lambda self: [
        {"topology_path": path, "topology": "shop", "target": "lab"}, {"topology_path": "/gone.topology.json"}])
    options = {"product": SERVER, "version": "11.8.10"}
    ask, asked = _asker(False)
    with pytest.raises(PolicyRefusal):
        service.change_packages("remove_packages", options, caller=AN_AGENT, ask=ask)
    assert "`shop/lab` may run" in asked[0] and len(settings.open_repository().units()) == 2
    assert _change("remove", {**options, "platforms": ["linux-arm64"]})["used_by"] == ["shop/lab"]
    _change("remove", options)
    assert settings.open_repository().units() == []
    if place == "folder":
        assert os.listdir(tmp_path / "share") == [".mariadb-packages", ".incoming"] or \
            sorted(os.listdir(tmp_path / "share")) == [".incoming", ".mariadb-packages"]


# --- The topology tools ---------------------------------------------------------------


def test_the_topology_tools_carry_the_packages(tmp_path):
    _share(tmp_path)
    listed = deployments.get_topology(detail="options")
    assert set(listed["package_actions"]) == set(service.ACTIONS) and not set(service.ACTIONS) & set(listed["actions"])
    ended = task_ended(deployments.run_action("add_packages", options=_added(tmp_path)))
    assert ended["result"]["summary"].endswith(f"is in {tmp_path / 'share'}.")
    assert len(deployments.get_topology(detail="packages")["packages"]) == 1
    path = str(tmp_path / "shop.topology.json")
    doc_lib.save(path, doc_lib.new_document("shop", "11.8", "async", 3))
    assert deployments.get_topology(path, "packages")["needs"][0]["version"] == "11.8.10"
    with pytest.raises(DbaError, match="not on a deployment"):
        deployments.run_action("verify_packages", target="lab")
    with pytest.raises(DbaError, match="takes no topology"):
        deployments.run_action("verify_packages", path)


def test_settings_change_one_by_one(tmp_path):
    share = _share(tmp_path, downloads=False)
    assert settings.change(require_checksums=True) == settings.Settings(share, False, True)
    assert settings.change(location="") == settings.Settings(None, False, True)


def test_a_closed_network_lacks_the_monitoring_programs_on_vms_only(tmp_path, offline):
    _share(tmp_path)
    document = doc_lib.new_document("shop", "11.8", "async", 3)
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring"], "count": 1}

    def lacking():
        return [f for f in deployments._validate(document) if f["code"] == "package_missing" and "grafana" in f["message"]]

    assert lacking() == [], "containers run the publishers' images"
    document["targets"]["lab"] = {"vendor": "proxmox"}
    [found] = lacking()
    assert found["path"] == "/design/groups/mgmt/components" and found["targets"] == ["lab"]
    _share(tmp_path, downloads=True)
    assert lacking() == []


def test_a_damaged_program_package_is_fetched_again(tmp_path, monkeypatch):
    data, name = b"the program", "node_exporter-1.13.1.linux-amd64.tar.gz"
    offer = publishers.Offer("node-exporter", "1.13.1", "linux-x64", name, f"https://example.com/{name}",
                             hashlib.sha256(data).hexdigest(), None)
    fetched = []

    def download(url, path, expected):
        fetched.append(url)
        pathlib.Path(path).write_bytes(data)

    monkeypatch.setattr(publishers, "offers", lambda product, version=None: [offer])
    monkeypatch.setattr(server_packages, "_download_package", download)
    share = _share(tmp_path, downloads=True)
    package = ("node-exporter", "1.13.1", "linux-x64")
    path, sha256 = server_packages.published_package(*package)
    assert pathlib.Path(path).read_bytes() == data and sha256 == offer.sha256
    assert server_packages.published_package(*package)[1] == sha256 and len(fetched) == 1, "it is kept"
    _by_hand(share, f"node-exporter/1.13.1/linux-x64/{name}", b"damaged!")
    assert pathlib.Path(server_packages.published_package(*package)[0]).read_bytes() == data and len(fetched) == 2
    _by_hand(share, f"node-exporter/1.13.1/linux-x64/{name}", b"damaged!")
    _share(tmp_path, downloads=False)
    with pytest.raises(DbaError):
        server_packages.published_package(*package)


def test_the_newest_workbench_template_for_proxmox_is_found(publisher):
    template = catalogue.VENDORS["proxmox"]["component_images"]["workbench"]

    def name(version, arch="amd64"):
        return f"{template}_{version}_{arch}.tar.zst"

    repository = "mariadb-corporation/mariadb-shell-workbench"
    publisher.releases(repository, ("27.2.0", {"mariadb-shell-workbench-27.2.0-linux-x64.tar.gz": b"app"}, {}), count=5)
    assert publishers.image(template) is None
    publishers._listings.clear()
    publisher.releases(repository, ("27.2.0", {name("27.2.0", "arm64"): b"arm"}, {}),
                       ("27.1.10", {name("27.1.10"): b"new"}, {"prerelease": True}),
                       ("27.1.9", {name("27.1.9"): b"old"}, {}), count=5)
    found = publishers.image(template)
    assert (found.version, found.platform, found.sha256) == ("27.1.10", "linux-x64", _digest(b"new"))
    assert publishers.image("debian-13-standard") is None


def test_a_shared_repository_is_read_behind_the_users_own(tmp_path, monkeypatch):
    shared, package = tmp_path / "shared", tmp_path / "garbd-26.4.27-linux-x86_64.tar.gz"
    monkeypatch.setattr(layout, "SHARED_FOLDER", str(shared))
    monkeypatch.setattr(settings, "default_folder", lambda: str(tmp_path / "own"))
    assert type(settings.own_repository().storage) is storage.FolderStorage, "there is none yet"

    place = storage.FolderStorage(str(shared))
    place.create()
    package.write_bytes(b"shared")
    unit = Repository(place).add(layout.GARBD, "26.4.27", "debian13-x64", [package])
    found = settings.own_repository()
    [there] = found.units(layout.GARBD)
    assert there.usable and found.file(there, package.name).startswith(str(shared))
    with pytest.raises(DbaError, match="only its administrator changes"):
        found.remove(there)

    package.write_bytes(b"the user's own")
    with pytest.raises(DbaError, match="already, with other content"):
        found.add(layout.GARBD, "26.4.27", "debian13-x64", [package])
    found.add(layout.GARBD, "26.4.27", "debian13-x64", [package], replace=True)
    [there] = found.units(layout.GARBD)
    assert found.file(there, package.name).startswith(str(tmp_path / "own"))
    found.remove(there)
    assert found.units(layout.GARBD) == [unit], "the shared one again"


def test_a_publisher_that_did_not_answer_is_not_asked_again_at_once(publisher, monkeypatch):
    asked, now = [], [1000.0]
    monkeypatch.setattr(publishers.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(publishers.urllib.request, "urlopen",
                        lambda url, timeout: asked.append(url) or (_ for _ in ()).throw(OSError("timed out")))
    for passed in (0, publishers.FAILURE_LIFETIME - 1, 2):
        now[0] += passed
        with pytest.raises(DbaError, match="timed out"):
            publishers.offers(layout.WORKBENCH)
    assert len(asked) == 2
