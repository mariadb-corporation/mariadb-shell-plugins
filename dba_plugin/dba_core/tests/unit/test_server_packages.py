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

"""Tests for the published MariaDB server packages: lib/server_packages.py.

**Nothing here reaches the network.** ``urlopen`` is replaced with a stand-in
serving a package built locally, and the index is replaced with one whose
checksums are of that package - so the tests neither depend on what a given
release contains nor on it still being downloadable. The package is given the
shape a real one has: everything below one top-level directory named after the
build, with the server at ``bin/mariadbd`` and the executable bit set. That
shape was read off the published macOS **and** Linux packages, which agree on
it - nothing in this module or its tests is specific to one platform.

The sandbox tools on top of it, and the one test that really downloads and
really deploys, are in ``mcp_plugin/tests/unit/test_sandbox_servers.py``.
"""

# cSpell:ignore mysqlsh MariaDB mariadbd mysqld xattr LOCALAPPDATA aarch64

import hashlib
import io
import os
import stat
import tarfile
from types import SimpleNamespace

import pytest

from dba_plugin.dba_core.lib import server_packages
from dba_plugin.dba_core.lib.general import DbaError


class OsNamed:
    """The os module as server_packages sees it, with another os.name.

    Patching os.name itself changes it for everything, pathlib included, which
    from Python 3.14 refuses to make paths for a platform it is not on. Put
    this in the module's own 'os' instead: only its platform check changes.
    """

    def __init__(self, name):
        self.name = name

    def __getattr__(self, attribute):
        return getattr(os, attribute)

# The version the built-in-memory package pretends to be. Deliberately NOT one
# of the versions the shipped index carries: a test that passed only because the
# real index happens to list the same number would be proving nothing.
FAKE_VERSION = "10.6.1"
FAKE_SERIES = "10.6"

# A second release of the same series, so "give me 10.6" has something to choose
# between - and 10 sorts after 9 only if the sort is numeric, which is the point
# of the two patch numbers being what they are.
FAKE_OLDER_VERSION = "10.6.0"


def _package_bytes(entries, root_name="mariadb-10.6.1-linux-sandbox"):
    """Builds a .tar.gz shaped like a published server package.

    Args:
        entries: Tuples of the path below the package's top-level directory,
            its contents and its unix mode.
        root_name: The top-level directory the package wraps everything in.
            An empty string writes the entries at the root instead, which is
            the shape whose wrapper must NOT be stripped.

    Returns:
        The archive as bytes.
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, contents, mode in entries:
            payload = contents.encode()
            info = tarfile.TarInfo(f"{root_name}/{name}" if root_name else name)
            info.size = len(payload)
            info.mode = mode
            archive.addfile(info, io.BytesIO(payload))

    return buffer.getvalue()


# What a package holds, reduced to the parts the install actually looks at: the
# server binary in bin/, marked executable, plus a couple of the data files that
# have to survive the extraction alongside it.
_PACKAGE_ENTRIES = (
    ("bin/mariadbd", "#!/bin/sh\necho ' Ver 10.6.1-MariaDB for linux'\n", 0o755),
    ("bin/mariadb", "#!/bin/sh\n", 0o755),
    ("share/mariadb_system_tables.sql", "SELECT 1;\n", 0o644),
)


@pytest.fixture
def platform_key():
    """The platform key of the machine the suite is running on.

    Everything the index answers is filtered by it, so a stub index has to name
    it. A machine no packages could exist for cannot run these tests at all.
    """
    key = server_packages.platform_key()
    if key is None:
        pytest.skip("no MariaDB server packages are published for this platform")

    return key


@pytest.fixture
def server_root(tmp_path, monkeypatch):
    """Points the server root at a temp directory for the test.

    ``server_path`` derives its answer from ``server_root``, so replacing the
    root moves both. The real ``server_root`` is tested on its own in
    ``test_server_root_*``.

    Yields:
        The absolute path of the stand-in server root.
    """
    root = tmp_path / "servers"
    monkeypatch.setattr(server_packages, "server_root", lambda: str(root))
    yield str(root)


def _stub_index(monkeypatch, platform_key, packages):
    """Replaces the shipped index with one describing the given packages.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        platform_key: The key to publish the packages under.
        packages: A dict of full version to the package's bytes. The checksum
            in the index is computed from those bytes, so a test that wants a
            mismatch corrupts what the download serves, not what the index says.

    Returns:
        The index dict that was installed.
    """
    return _stub_platforms(
        monkeypatch,
        {version: {platform_key: payload} for version, payload in packages.items()},
        url=lambda version, key: _url_of(version),
    )


class _FakeResponse:
    """The little of a urlopen response ``_download_package`` reads."""

    def __init__(self, payload):
        self._stream = io.BytesIO(payload)

    def read(self, size=-1):
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _stub_download(monkeypatch, payloads):
    """Serves the given bytes for a download instead of reaching the network.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        payloads: A dict of URL to the bytes to serve. A URL that is not in it
            raises, so a test cannot accidentally pass by fetching nothing.

    Returns:
        The list every requested URL is appended to.
    """
    requested = []

    def fake_urlopen(url, timeout=None):
        requested.append(url)
        if url not in payloads:
            raise AssertionError(f"unexpected download of {url}")
        return _FakeResponse(payloads[url])

    monkeypatch.setattr(server_packages.urllib.request, "urlopen", fake_urlopen)
    return requested


def _url_of(version):
    """Returns the URL ``_stub_index`` publishes a version under."""
    return f"https://example.invalid/mariadb-{version}.tar.gz"


# --------------------------------------------------------------------------
# The shipped index
# --------------------------------------------------------------------------


def test_shipped_index_is_readable_and_current():
    """The index shipped with the dba plugin parses and declares a version we read."""
    index = server_packages.load_index()

    assert index["sandboxServerIndexVersion"] == server_packages.SUPPORTED_INDEX_VERSION
    assert index["serverVersions"], "the shipped index lists no server versions"


def test_shipped_index_publishes_every_platform_key():
    """Every package in the shipped index is named for a platform key we map to.

    A package published under a key :func:`platform_key` never produces is a
    package nobody can install - and the mismatch would show up as "not
    published for your platform" on the machine it was built for.
    """
    known = {
        f"{system}-{architecture}"
        for system in ("darwin", "linux", "win32")
        for architecture in ("arm64", "x64")
    }

    for series in server_packages.load_index()["serverVersions"]:
        for version, packages in server_packages._series_versions(series).items():
            for package in packages:
                assert package["os"] in known, f"{version}: unknown os {package['os']}"
                assert package["url"].endswith(".tar.gz")
                assert len(package["sha256sum"]) == 64


def test_shipped_index_latest_patch_is_the_newest_one():
    """``latestPatch`` names a release the series actually carries, the newest."""
    for series in server_packages.load_index()["serverVersions"]:
        versions = server_packages._series_versions(series)
        latest = f"{series['major']}.{series['minor']}.{series['latestPatch']}"

        assert latest in versions
        assert latest == sorted(versions, key=server_packages._sort_key)[-1]


def test_load_index_refuses_an_index_version_it_does_not_read(tmp_path, monkeypatch):
    """An index from a newer plugin is refused with one clear message."""
    index_file = tmp_path / "sandbox_server_versions.json"
    index_file.write_text('{"sandboxServerIndexVersion": 99, "serverVersions": []}')
    monkeypatch.setattr(server_packages, "index_path", lambda: str(index_file))

    with pytest.raises(DbaError) as failure:
        server_packages.load_index()

    assert "does not understand" in str(failure.value)


def test_load_index_reports_a_missing_file(tmp_path, monkeypatch):
    """A missing index is reported, not raised as a bare OSError."""
    monkeypatch.setattr(
        server_packages, "index_path", lambda: str(tmp_path / "gone.json")
    )

    with pytest.raises(DbaError) as failure:
        server_packages.load_index()

    assert "could not be read" in str(failure.value)


def test_load_index_reports_invalid_json(tmp_path, monkeypatch):
    """A corrupted index is reported as such."""
    index_file = tmp_path / "sandbox_server_versions.json"
    index_file.write_text("{not json")
    monkeypatch.setattr(server_packages, "index_path", lambda: str(index_file))

    with pytest.raises(DbaError) as failure:
        server_packages.load_index()

    assert "not valid JSON" in str(failure.value)


# --------------------------------------------------------------------------
# Platform keys
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "system, machine, expected",
    [
        ("darwin", "arm64", "darwin-arm64"),
        ("darwin", "x86_64", "darwin-x64"),
        ("linux", "aarch64", "linux-arm64"),
        ("linux", "x86_64", "linux-x64"),
        ("win32", "ARM64", "win32-arm64"),
        ("win32", "AMD64", "win32-x64"),
        # Every platform the index has no name for, and every architecture.
        ("freebsd13", "x86_64", None),
        ("linux", "s390x", None),
    ],
)
def test_platform_key_maps_every_spelling(monkeypatch, system, machine, expected):
    """Python's platform and architecture names map onto the index's keys."""
    monkeypatch.setattr(server_packages.sys, "platform", system)
    monkeypatch.setattr(server_packages.platform, "machine", lambda: machine)

    assert server_packages.platform_key() == expected


def test_require_platform_key_refuses_a_platform_with_no_packages(monkeypatch):
    """A machine nothing is published for is told so, and told what to do."""
    monkeypatch.setattr(server_packages, "platform_key", lambda: None)

    with pytest.raises(DbaError) as failure:
        server_packages.require_platform_key()

    assert "on the PATH" in str(failure.value)


# --------------------------------------------------------------------------
# Listing what is available
# --------------------------------------------------------------------------


def test_available_versions_lists_the_latest_patch_of_each_series(
    monkeypatch, platform_key
):
    """With no series, one version per series: its newest patch release."""
    _stub_index(
        monkeypatch,
        platform_key,
        {
            FAKE_OLDER_VERSION: b"old",
            FAKE_VERSION: b"new",
            "11.4.2": b"other",
        },
    )

    assert server_packages.available_versions() == [FAKE_VERSION, "11.4.2"]


def test_available_versions_lists_every_patch_of_one_series(monkeypatch, platform_key):
    """With a series, every patch release of it, oldest first."""
    _stub_index(
        monkeypatch,
        platform_key,
        {FAKE_VERSION: b"new", FAKE_OLDER_VERSION: b"old", "11.4.2": b"other"},
    )

    assert server_packages.available_versions(FAKE_SERIES) == [
        FAKE_OLDER_VERSION,
        FAKE_VERSION,
    ]


def test_available_versions_lists_every_release_of_one_major(
    monkeypatch, platform_key
):
    """A bare major spans its series: every release under it, oldest first."""
    _stub_index(
        monkeypatch,
        platform_key,
        {
            FAKE_VERSION: b"new",
            FAKE_OLDER_VERSION: b"old",
            "10.11.2": b"later series",
            "11.4.2": b"another major",
        },
    )

    # 10.11 after 10.6, because the minor is compared as a number too.
    assert server_packages.available_versions("10") == [
        FAKE_OLDER_VERSION,
        FAKE_VERSION,
        "10.11.2",
    ]


def test_available_versions_refuses_an_unknown_major(monkeypatch, platform_key):
    """A major nothing is published under is refused, not answered emptily."""
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"new"})

    with pytest.raises(DbaError) as failure:
        server_packages.available_versions("99")

    assert "MariaDB 99 is not among" in str(failure.value)


def test_available_versions_skips_a_release_not_built_for_this_platform(
    monkeypatch, platform_key
):
    """A version published for another platform is not offered to this one."""
    index = _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"new"})
    for series in index["serverVersions"]:
        for patch_group in series["patches"]:
            for packages in patch_group.values():
                packages[0]["os"] = "solaris-sparc"

    assert server_packages.available_versions() == []
    assert server_packages.available_versions(FAKE_SERIES) == []


def test_available_versions_refuses_a_full_version_as_a_series(monkeypatch, platform_key):
    """Asked to list the patches "of 10.6.1", it says what to pass instead."""
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"new"})

    with pytest.raises(DbaError) as failure:
        server_packages.available_versions(FAKE_VERSION)

    assert f"'{FAKE_SERIES}'" in str(failure.value)


def test_available_versions_refuses_an_unknown_series(monkeypatch, platform_key):
    """An unknown series is refused with the list of the known ones."""
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"new"})

    with pytest.raises(DbaError) as failure:
        server_packages.available_versions("99.9")

    assert FAKE_VERSION in str(failure.value)


# --------------------------------------------------------------------------
# Parsing and matching versions
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("11", (11, None, None)),
        ("11.8", (11, 8, None)),
        ("11.8.9", (11, 8, 9)),
        ("v11.8.9", (11, 8, 9)),
        ("V11.8", (11, 8, None)),
        ("v11", (11, None, None)),
        ("  11.8.9  ", (11, 8, 9)),
        ("11.8.10", (11, 8, 10)),
    ],
)
def test_parse_version_accepts_all_three_shapes(text, expected):
    """A major, a series, a full version, and any with a release tag's v."""
    assert server_packages.parse_version(text) == expected


@pytest.mark.parametrize("text", ["", None, "abc", "11.8.9.1", "11.x", "-1.2", "11."])
def test_parse_version_refuses_anything_else(text):
    """Anything that is not one of the three shapes is refused by name."""
    with pytest.raises(DbaError) as failure:
        server_packages.parse_version(text)

    assert "major.minor" in str(failure.value)


@pytest.mark.parametrize(
    "version, request_parts, expected",
    [
        ("11.8.9", (11, 8, None), True),
        ("11.8.9", (11, 8, 9), True),
        ("11.8.9", (11, 8, 3), False),
        ("11.8.9", (11, 4, None), False),
        ("12.3.3", (11, 8, None), False),
        # A bare major: any minor of it, and nothing of another major.
        ("11.8.9", (11, None, None), True),
        ("11.4.2", (11, None, None), True),
        ("12.3.3", (11, None, None), False),
        # Not a version at all - a stray directory under the server root.
        ("nightly", (11, 8, None), False),
        ("11.8", (11, 8, None), False),
    ],
)
def test_matches_treats_a_missing_level_as_any(version, request_parts, expected):
    """Each level a request leaves off matches anything at that level."""
    assert server_packages.matches(version, *request_parts) is expected


# --------------------------------------------------------------------------
# What is already on the machine
# --------------------------------------------------------------------------


def _make_install(root, version, binary="bin/mariadbd"):
    """Creates a stand-in installation with a runnable server binary in it."""
    path = os.path.join(root, version)
    target = os.path.join(path, binary)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as handle:
        handle.write("#!/bin/sh\n")
    os.chmod(target, 0o755)
    return path


def test_find_server_binary_looks_in_bin_first(tmp_path):
    """The published layout: the binary sits in the installation's bin/."""
    install_dir = _make_install(str(tmp_path), FAKE_VERSION)

    found = server_packages.find_server_binary(install_dir)

    assert found == os.path.join(install_dir, "bin", "mariadbd")


def test_find_server_binary_accepts_a_bin_directory_itself(tmp_path):
    """A directory that IS the bin folder is a valid installation to point at."""
    install_dir = _make_install(str(tmp_path), FAKE_VERSION)

    found = server_packages.find_server_binary(os.path.join(install_dir, "bin"))

    assert found == os.path.join(install_dir, "bin", "mariadbd")


def test_find_server_binary_walks_an_unusual_layout(tmp_path):
    """A layout the packages do not have is searched rather than refused."""
    install_dir = _make_install(str(tmp_path), FAKE_VERSION, "usr/local/sbin/mariadbd")

    found = server_packages.find_server_binary(install_dir)

    assert found.endswith(os.path.join("usr", "local", "sbin", "mariadbd"))


def test_find_server_binary_returns_none_for_a_directory_without_one(tmp_path):
    """A directory holding no server binary is not an installation."""
    empty = tmp_path / "empty"
    empty.mkdir()

    assert server_packages.find_server_binary(str(empty)) is None


def test_installed_versions_reads_the_directory_names(server_root):
    """Installed versions are the version-named directories holding a binary."""
    _make_install(server_root, "11.8.9")
    _make_install(server_root, "11.8.10")
    _make_install(server_root, "12.3.3")

    # 11.8.10 after 11.8.9: the sort is numeric, not lexicographic.
    assert server_packages.installed_versions() == ["11.8.9", "11.8.10", "12.3.3"]


def test_installed_versions_ignores_leftovers(server_root):
    """A work directory, a non-version and an empty directory are not installs."""
    _make_install(server_root, "11.8.9")
    _make_install(server_root, server_packages.WORK_PREFIX + "11.8.9.new")
    _make_install(server_root, "nightly")
    os.makedirs(os.path.join(server_root, "12.3.3"))

    assert server_packages.installed_versions() == ["11.8.9"]


def test_installed_versions_is_empty_without_a_root(server_root):
    """No root means nothing has ever been downloaded."""
    assert not os.path.exists(server_root)
    assert server_packages.installed_versions() == []


def test_path_server_version_reads_the_reported_version(monkeypatch):
    """The three numbers after 'Ver' are the version; the build suffix is not."""
    monkeypatch.setattr(server_packages.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        server_packages.subprocess,
        "run",
        lambda *a, **kw: _completed_process(
            "/usr/bin/mariadbd  Ver 12.3.2-MariaDB-log for osx10.21 on arm64\n"
        ),
    )

    assert server_packages.path_server_version() == "12.3.2"


def _completed_process(stdout):
    """A stand-in for the CompletedProcess ``path_server_version`` reads."""
    return SimpleNamespace(stdout=stdout, stderr="", returncode=0)


def test_path_server_version_is_none_without_a_server(monkeypatch):
    """No server binary on the PATH is not an error, it is an absence."""
    monkeypatch.setattr(server_packages.shutil, "which", lambda name: None)

    assert server_packages.path_server_version() is None


def test_path_server_version_is_none_when_the_output_is_unreadable(monkeypatch):
    """A binary that answers something else is treated as no answer at all."""
    monkeypatch.setattr(server_packages.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        server_packages.subprocess, "run", lambda *a, **kw: _completed_process("nope\n")
    )

    assert server_packages.path_server_version() is None


@pytest.mark.parametrize(
    "failure",
    [
        OSError("not executable"),
        # A different exception class entirely, and one the module has to name
        # on its own: subprocess.TimeoutExpired is not an OSError.
        __import__("subprocess").TimeoutExpired(cmd=["mariadbd"], timeout=1),
    ],
)
def test_path_server_version_survives_a_binary_that_will_not_run(monkeypatch, failure):
    """A binary on the PATH that cannot be run is the same as not being there."""
    monkeypatch.setattr(server_packages.shutil, "which", lambda name: "/usr/bin/" + name)

    def explode(*args, **kwargs):
        raise failure

    monkeypatch.setattr(server_packages.subprocess, "run", explode)

    assert server_packages.path_server_version() is None


# --------------------------------------------------------------------------
# Installing
# --------------------------------------------------------------------------


def test_install_extracts_the_package_and_strips_its_wrapper(
    monkeypatch, platform_key, server_root
):
    """The build's wrapping directory goes, so <version>/bin/mariadbd is true."""
    payload = _package_bytes(_PACKAGE_ENTRIES)
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})
    requested = _stub_download(monkeypatch, {_url_of(FAKE_VERSION): payload})

    target = server_packages.install(FAKE_VERSION)

    assert requested == [_url_of(FAKE_VERSION)]
    assert target == os.path.join(server_root, FAKE_VERSION)
    binary = os.path.join(target, "bin", "mariadbd")
    assert os.path.isfile(binary)
    # The executable bit survives the extraction, or nothing can be deployed.
    assert os.stat(binary).st_mode & stat.S_IXUSR
    # And the rest of the package came along with it.
    assert os.path.isfile(
        os.path.join(target, "share", "mariadb_system_tables.sql")
    )
    # Nothing is left in the root but the finished installation.
    assert os.listdir(server_root) == [FAKE_VERSION]


def test_install_keeps_a_package_that_is_not_wrapped(
    monkeypatch, platform_key, server_root
):
    """Only ONE wrapping directory is ever stripped, and only if there is one."""
    payload = _package_bytes(_PACKAGE_ENTRIES, root_name="")
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})
    _stub_download(monkeypatch, {_url_of(FAKE_VERSION): payload})

    target = server_packages.install(FAKE_VERSION)

    assert os.path.isfile(os.path.join(target, "bin", "mariadbd"))


def test_install_rejects_a_package_whose_checksum_does_not_match(
    monkeypatch, platform_key, server_root
):
    """A package that is not what the index pinned is discarded, not installed."""
    payload = _package_bytes(_PACKAGE_ENTRIES)
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})
    # The index pins the checksum of `payload`; the download serves something
    # else, which is exactly the case the checksum exists for.
    _stub_download(
        monkeypatch,
        {_url_of(FAKE_VERSION): _package_bytes(_PACKAGE_ENTRIES + (("extra", "x", 0o644),))},
    )

    with pytest.raises(DbaError) as failure:
        server_packages.install(FAKE_VERSION)

    assert "checksum" in str(failure.value)
    assert not os.path.exists(os.path.join(server_root, FAKE_VERSION))


def test_install_rejects_a_package_with_no_server_in_it(
    monkeypatch, platform_key, server_root
):
    """A package that extracts to no server binary installs nothing."""
    payload = _package_bytes((("share/readme.txt", "hello\n", 0o644),))
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})
    _stub_download(monkeypatch, {_url_of(FAKE_VERSION): payload})

    with pytest.raises(DbaError) as failure:
        server_packages.install(FAKE_VERSION)

    assert "no server binary" in str(failure.value)
    assert not os.path.exists(os.path.join(server_root, FAKE_VERSION))


def test_install_refuses_to_write_outside_the_target(
    monkeypatch, platform_key, server_root, tmp_path
):
    """An archive entry naming its way out of the tree is not extracted.

    A package is remote input. This is the tarfile ``data`` filter doing its
    job, asserted here rather than assumed, because the day it stops being
    passed is the day this is the only thing that notices.
    """
    escapee = tmp_path / "escaped.txt"
    payload = _package_bytes(
        (("bin/mariadbd", "#!/bin/sh\n", 0o755), (f"../../{escapee.name}", "x", 0o644))
    )
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})
    _stub_download(monkeypatch, {_url_of(FAKE_VERSION): payload})

    with pytest.raises(Exception):
        server_packages.install(FAKE_VERSION)

    assert not escapee.exists()
    assert not os.path.exists(os.path.join(server_root, FAKE_VERSION))


def test_install_normalizes_the_version_it_is_given(
    monkeypatch, platform_key, server_root
):
    """A version carrying a release tag's v still finds its package.

    The version is both the index key and the directory name, so it is rebuilt
    from the parsed numbers rather than used as it arrived - otherwise
    'v10.6.1' would look up nothing and, if it had, would install into a
    directory of that name.
    """
    payload = _package_bytes(_PACKAGE_ENTRIES)
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})
    _stub_download(monkeypatch, {_url_of(FAKE_VERSION): payload})

    target = server_packages.install("v" + FAKE_VERSION)

    assert target == os.path.join(server_root, FAKE_VERSION)
    assert server_packages.installed_versions() == [FAKE_VERSION]


def test_install_refuses_a_series(monkeypatch, platform_key, server_root):
    """``install`` takes a release, not a series - the caller resolves that."""
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x"})

    with pytest.raises(DbaError) as failure:
        server_packages.install(FAKE_SERIES)

    assert "series" in str(failure.value)


def test_install_refuses_a_version_that_is_not_published(
    monkeypatch, platform_key, server_root
):
    """An unpublished version is refused with what IS available for the machine."""
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x"})

    with pytest.raises(DbaError) as failure:
        server_packages.install("9.9.9")

    assert FAKE_VERSION in str(failure.value)


def test_install_replaces_an_existing_installation(
    monkeypatch, platform_key, server_root
):
    """Re-installing a version replaces it and leaves no work directory behind."""
    payload = _package_bytes(_PACKAGE_ENTRIES)
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})
    _stub_download(monkeypatch, {_url_of(FAKE_VERSION): payload})

    stale = _make_install(server_root, FAKE_VERSION)
    with open(os.path.join(stale, "stale.txt"), "w", encoding="utf-8") as handle:
        handle.write("from the previous install\n")

    target = server_packages.install(FAKE_VERSION)

    assert not os.path.exists(os.path.join(target, "stale.txt"))
    assert os.path.isfile(os.path.join(target, "bin", "mariadbd"))
    assert os.listdir(server_root) == [FAKE_VERSION]


def test_a_rejected_package_that_cannot_be_deleted_is_still_refused(
    monkeypatch, platform_key, server_root
):
    """Failing to delete the bad download does not turn it into a good one.

    The removal is a tidy-up. The refusal is the point, and it has to survive a
    read-only temp directory or a file somebody else has open.
    """
    payload = _package_bytes(_PACKAGE_ENTRIES)
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})
    _stub_download(monkeypatch, {_url_of(FAKE_VERSION): b"not the package"})

    def refuse(path):
        raise OSError("read-only file system")

    monkeypatch.setattr(server_packages.os, "remove", refuse)

    with pytest.raises(DbaError) as failure:
        server_packages.install(FAKE_VERSION)

    assert "checksum" in str(failure.value)
    assert not os.path.exists(os.path.join(server_root, FAKE_VERSION))


def test_a_failed_swap_puts_the_previous_installation_back(
    monkeypatch, platform_key, server_root
):
    """If the finished copy cannot be moved into place, the old one returns.

    The window between "the installed copy has been moved aside" and "the new
    one is in its place" is the only moment at which a machine has no server of
    that version at all. It must not be where a failure leaves it.
    """
    payload = _package_bytes(_PACKAGE_ENTRIES)
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})
    _stub_download(monkeypatch, {_url_of(FAKE_VERSION): payload})

    working = _make_install(server_root, FAKE_VERSION)
    with open(os.path.join(working, "keep.txt"), "w", encoding="utf-8") as handle:
        handle.write("still here\n")

    real_rename = os.rename
    failed = []

    def fail_the_swap(source, destination):
        # Only the FIRST move into place fails. The renames that stage the new
        # copy, and the one that puts the old copy back, must still work - a
        # stub that broke those too would be testing a rollback that never ran.
        if os.path.basename(destination) == FAKE_VERSION and not failed:
            failed.append(destination)
            raise OSError("the swap failed")
        return real_rename(source, destination)

    monkeypatch.setattr(server_packages.os, "rename", fail_the_swap)

    with pytest.raises(OSError):
        server_packages.install(FAKE_VERSION)

    assert os.path.isfile(os.path.join(working, "keep.txt"))
    assert server_packages.installed_versions() == [FAKE_VERSION]


def test_a_failed_install_leaves_the_installed_copy_alone(
    monkeypatch, platform_key, server_root
):
    """A download that fails part way through does not cost the working copy."""
    payload = _package_bytes(_PACKAGE_ENTRIES)
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})

    def fail(url, timeout=None):
        raise OSError("the network went away")

    monkeypatch.setattr(server_packages.urllib.request, "urlopen", fail)

    working = _make_install(server_root, FAKE_VERSION)
    with open(os.path.join(working, "keep.txt"), "w", encoding="utf-8") as handle:
        handle.write("still here\n")

    with pytest.raises(OSError):
        server_packages.install(FAKE_VERSION)

    assert os.path.isfile(os.path.join(working, "keep.txt"))
    assert server_packages.installed_versions() == [FAKE_VERSION]


# --------------------------------------------------------------------------
# Clearing the macOS quarantine attributes
# --------------------------------------------------------------------------


def test_quarantine_flags_are_only_cleared_on_macos(monkeypatch, tmp_path):
    """Nothing is run on Linux or Windows - there is nothing to clear there."""
    calls = []
    monkeypatch.setattr(server_packages.sys, "platform", "linux")
    monkeypatch.setattr(
        server_packages.subprocess, "run", lambda *a, **kw: calls.append(a)
    )

    server_packages.clear_quarantine_flags(str(tmp_path))

    assert calls == []


def test_quarantine_flags_are_cleared_recursively_on_macos(monkeypatch, tmp_path):
    """On macOS the whole installation is cleared before it is ever used."""
    calls = []
    monkeypatch.setattr(server_packages.sys, "platform", "darwin")
    monkeypatch.setattr(server_packages.shutil, "which", lambda name: "/usr/bin/xattr")
    monkeypatch.setattr(
        server_packages.subprocess,
        "run",
        lambda command, **kw: calls.append(command) or _completed_process(""),
    )

    server_packages.clear_quarantine_flags(str(tmp_path))

    assert calls == [["/usr/bin/xattr", "-cr", str(tmp_path)]]


def test_a_missing_xattr_is_reported_and_not_fatal(monkeypatch, tmp_path, capsys):
    """Without xattr the install stands and says what to run by hand."""
    monkeypatch.setattr(server_packages.sys, "platform", "darwin")
    monkeypatch.setattr(server_packages.shutil, "which", lambda name: None)

    server_packages.clear_quarantine_flags(str(tmp_path))

    assert "xattr -cr" in capsys.readouterr().err


def test_a_failing_xattr_is_reported_and_not_fatal(monkeypatch, tmp_path, capsys):
    """An installation is not thrown away because clearing its flags failed."""
    monkeypatch.setattr(server_packages.sys, "platform", "darwin")
    monkeypatch.setattr(server_packages.shutil, "which", lambda name: "/usr/bin/xattr")
    monkeypatch.setattr(
        server_packages.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=1, stdout="", stderr="denied"),
    )

    server_packages.clear_quarantine_flags(str(tmp_path))

    assert "denied" in capsys.readouterr().err


# --------------------------------------------------------------------------
# Resolving a request to a server
# --------------------------------------------------------------------------


def test_resolve_prefers_the_server_on_the_path(monkeypatch, platform_key, server_root):
    """A machine that already has the version does not download a second copy."""
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x"})
    monkeypatch.setattr(server_packages, "path_server_version", lambda: FAKE_VERSION)
    _stub_download(monkeypatch, {})  # any download at all fails the test

    resolved = server_packages.resolve(FAKE_SERIES)

    assert resolved == server_packages.ResolvedServer(
        FAKE_VERSION, None, server_packages.SOURCE_PATH
    )


def test_resolve_ignores_a_path_server_of_another_version(
    monkeypatch, platform_key, server_root
):
    """The PATH is only used when it is the version that was asked for."""
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x"})
    monkeypatch.setattr(server_packages, "path_server_version", lambda: "12.3.2")
    _make_install(server_root, FAKE_VERSION)

    resolved = server_packages.resolve(FAKE_VERSION)

    assert resolved.source == server_packages.SOURCE_INSTALLED
    assert resolved.mariadbd_path.endswith(os.path.join(FAKE_VERSION, "bin", "mariadbd"))


def test_resolve_takes_the_newest_installed_patch_of_a_series(
    monkeypatch, platform_key, server_root
):
    """Asking for a series gets the best copy on the machine, not the first."""
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x"})
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)
    _make_install(server_root, FAKE_OLDER_VERSION)
    _make_install(server_root, FAKE_VERSION)

    resolved = server_packages.resolve(FAKE_SERIES)

    assert resolved.version == FAKE_VERSION
    assert resolved.source == server_packages.SOURCE_INSTALLED


def test_resolve_downloads_a_version_the_machine_does_not_have(
    monkeypatch, platform_key, server_root
):
    """Neither on the PATH nor installed: it is fetched, and it says so."""
    payload = _package_bytes(_PACKAGE_ENTRIES)
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: payload})
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)
    _stub_download(monkeypatch, {_url_of(FAKE_VERSION): payload})

    resolved = server_packages.resolve(FAKE_VERSION)

    assert resolved.version == FAKE_VERSION
    assert resolved.source == server_packages.SOURCE_DOWNLOADED
    assert os.path.isfile(resolved.mariadbd_path)


def test_resolve_downloads_the_latest_patch_of_a_requested_series(
    monkeypatch, platform_key, server_root
):
    """A series with nothing installed downloads its newest published release."""
    newest = _package_bytes(_PACKAGE_ENTRIES)
    oldest = _package_bytes(_PACKAGE_ENTRIES + (("share/old", "x", 0o644),))
    _stub_index(
        monkeypatch,
        platform_key,
        {FAKE_VERSION: newest, FAKE_OLDER_VERSION: oldest},
    )
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)
    requested = _stub_download(monkeypatch, {_url_of(FAKE_VERSION): newest})

    resolved = server_packages.resolve(FAKE_SERIES)

    assert resolved.version == FAKE_VERSION
    assert requested == [_url_of(FAKE_VERSION)]


def test_resolve_refuses_a_series_that_is_not_published(
    monkeypatch, platform_key, server_root
):
    """A series nothing has and nothing publishes is refused, not downloaded."""
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x"})
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)

    with pytest.raises(DbaError) as failure:
        server_packages.resolve("99.9")

    assert "99.9" in str(failure.value)


def test_resolve_takes_the_newest_installed_release_of_a_major(
    monkeypatch, platform_key, server_root
):
    """A bare major spans the series too, and 11 sorts before 11.something."""
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x"})
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)
    _make_install(server_root, "10.6.9")
    _make_install(server_root, "10.11.2")
    # Another major entirely, and a higher number: it must not be chosen.
    _make_install(server_root, "11.4.2")

    resolved = server_packages.resolve("10")

    assert resolved.version == "10.11.2"
    assert resolved.source == server_packages.SOURCE_INSTALLED


def test_resolve_downloads_the_newest_release_of_a_requested_major(
    monkeypatch, platform_key, server_root
):
    """With nothing installed, a bare major fetches the newest published one."""
    newest = _package_bytes(_PACKAGE_ENTRIES)
    older = _package_bytes(_PACKAGE_ENTRIES + (("share/old", "x", 0o644),))
    _stub_index(
        monkeypatch, platform_key, {"10.11.2": newest, FAKE_VERSION: older}
    )
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)
    requested = _stub_download(monkeypatch, {_url_of("10.11.2"): newest})

    resolved = server_packages.resolve("10")

    assert resolved.version == "10.11.2"
    assert requested == [_url_of("10.11.2")]


def test_resolve_keeps_a_path_server_that_satisfies_a_bare_major(
    monkeypatch, platform_key, server_root
):
    """A machine with 10.6.1 on its PATH does not fetch 10.11.2 for "10".

    The PATH is not held to "newest" - see resolve's docstring. Deploying with
    what is already installed beats a few hundred megabytes for a version the
    client did not specifically ask for.
    """
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x", "10.11.2": b"y"})
    monkeypatch.setattr(server_packages, "path_server_version", lambda: FAKE_VERSION)
    _stub_download(monkeypatch, {})  # any download at all fails the test

    resolved = server_packages.resolve("10")

    assert resolved == server_packages.ResolvedServer(
        FAKE_VERSION, None, server_packages.SOURCE_PATH
    )


def test_resolve_refuses_a_major_not_built_for_this_platform(
    monkeypatch, platform_key, server_root
):
    """A major the index has but cannot supply here names the platform."""
    index = _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x"})
    for series in index["serverVersions"]:
        for patch_group in series["patches"]:
            for packages in patch_group.values():
                packages[0]["os"] = "solaris-sparc"
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)

    with pytest.raises(DbaError) as failure:
        server_packages.resolve("10")

    assert "MariaDB 10 is not published for" in str(failure.value)


def test_resolve_refuses_a_series_not_built_for_this_platform(
    monkeypatch, platform_key, server_root
):
    """A series the index HAS but has no package of for this machine.

    Distinct from an unknown series: the index knows the series perfectly well,
    it simply cannot supply it here - so the message names the platform rather
    than the version.
    """
    index = _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x"})
    for series in index["serverVersions"]:
        for patch_group in series["patches"]:
            for packages in patch_group.values():
                packages[0]["os"] = "solaris-sparc"
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)

    with pytest.raises(DbaError) as failure:
        server_packages.resolve(FAKE_SERIES)

    assert "not published for" in str(failure.value)


def test_resolve_reports_an_installation_that_lost_its_binary(
    monkeypatch, platform_key, server_root, tmp_path
):
    """An installation disturbed between the check and the swap is reported.

    ``install`` checks the staging copy before moving it into place, so this
    can only happen if something removed the binary in between - but "the
    version is installed and has no server in it" is a state worth naming
    rather than returning None as a path.
    """
    _stub_index(monkeypatch, platform_key, {FAKE_VERSION: b"x"})
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)

    emptied = tmp_path / "emptied"
    emptied.mkdir()
    monkeypatch.setattr(server_packages, "install", lambda version, log=None: str(emptied))

    with pytest.raises(DbaError) as failure:
        server_packages.resolve(FAKE_VERSION)

    assert "holds no server binary" in str(failure.value)


def test_resolve_refuses_a_malformed_version(server_root):
    """A typo is answered before anything is searched or fetched."""
    with pytest.raises(DbaError) as failure:
        server_packages.resolve("latest")

    assert "major.minor" in str(failure.value)


# --------------------------------------------------------------------------
# Where installations live
# --------------------------------------------------------------------------


def test_server_root_follows_the_data_home_on_posix(monkeypatch):
    """On Linux and macOS an installation is under the XDG data home."""
    monkeypatch.setattr(server_packages, "os", OsNamed("posix"))
    monkeypatch.setattr(server_packages, "_data_home", lambda: "/home/tester/.local/share")

    assert server_packages.server_root() == os.path.join(
        "/home/tester/.local/share", server_packages.SERVER_DIR_NAME
    )


def test_server_root_uses_local_app_data_on_windows(monkeypatch):
    """On Windows it is %LOCALAPPDATA%\\Programs, not an XDG path."""
    monkeypatch.setattr(server_packages, "os", OsNamed("nt"))
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\tester\AppData\Local")

    root = server_packages.server_root()

    assert root.startswith(r"C:\Users\tester\AppData\Local")
    assert "Programs" in root
    assert root.endswith(server_packages.SERVER_DIR_NAME)


def test_server_root_falls_back_when_local_app_data_is_unset(monkeypatch):
    """A stripped environment gets the default rather than no answer at all."""
    monkeypatch.setattr(server_packages, "os", OsNamed("nt"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    root = server_packages.server_root()

    assert os.path.join("AppData", "Local", "Programs") in root


def test_server_path_is_the_version_under_the_root(monkeypatch):
    """The version is the directory name; there is no version file inside."""
    monkeypatch.setattr(server_packages, "server_root", lambda: "/srv/roots")

    assert server_packages.server_path("11.8.9") == os.path.join(
        "/srv/roots", "11.8.9"
    )



# --------------------------------------------------------------------------
# The packages of other machines: the topology manager's nodes
# --------------------------------------------------------------------------


def _stub_platforms(monkeypatch, releases, url=None):
    """Replaces the index with releases published for chosen platforms.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        releases: A dict of full version to a dict of platform key to the
            package's bytes. ``latestPatch`` is the highest patch of a series.
            The checksum in the index is computed from those bytes, so a test
            that wants a mismatch corrupts what the download serves.
        url: Called with a version and a platform key for the package's URL;
            ``https://example.invalid/<key>/mariadb-<version>-<key>.tar.gz``
            by default.

    Returns:
        The index dict that was installed.
    """
    by_series = {}
    for version, platforms in releases.items():
        major, minor, patch = version.split(".")
        series = by_series.setdefault(
            (major, minor),
            {"major": int(major), "minor": int(minor), "latestPatch": int(patch), "patches": []},
        )
        series["latestPatch"] = max(series["latestPatch"], int(patch))
        series["patches"].append({patch: [
            {
                "os": key,
                "url": url(version, key) if url else f"https://example.invalid/{key}/mariadb-{version}-{key}.tar.gz",
                "sha256sum": hashlib.sha256(payload).hexdigest(),
            }
            for key, payload in platforms.items()
        ]})

    index = {
        "sandboxServerIndexVersion": server_packages.SUPPORTED_INDEX_VERSION,
        "serverVersions": list(by_series.values()),
    }
    monkeypatch.setattr(server_packages, "load_index", lambda: index)
    return index


def _linux(payload=b"x"):
    """A release's packages for both Linux architectures."""
    return {key: payload for key in server_packages.LINUX_PLATFORMS}


def test_the_shipped_index_offers_a_newest_series_for_linux():
    """The default of a new topology comes from the shipped index."""
    newest = server_packages.newest_series()

    assert newest is not None
    assert newest in {".".join(release.split(".")[:2])
                      for release in server_packages.published_versions(server_packages.LINUX_PLATFORMS)}


def test_newest_series_is_the_highest_one_published_for_both_architectures(monkeypatch):
    """12.10 beats 12.9, and a series without an arm64 package is passed over."""
    _stub_platforms(monkeypatch, {
        "11.8.4": _linux(),
        "12.9.1": _linux(),
        "12.10.0": _linux(),
        "13.0.1": {"linux-x64": b"x", "darwin-arm64": b"x"},
    })

    assert server_packages.newest_series() == "12.10"


def test_newest_series_reads_the_latest_patch_of_a_series(monkeypatch):
    """A series whose current release lacks a Linux package is not offered."""
    _stub_platforms(monkeypatch, {
        "11.8.4": _linux(),
        "12.3.1": _linux(),
        "12.3.2": {"darwin-arm64": b"x"},
    })

    assert server_packages.newest_series() == "11.8"


def test_newest_series_is_none_without_linux_packages(monkeypatch):
    _stub_platforms(monkeypatch, {"11.8.4": {"darwin-arm64": b"x"}})

    assert server_packages.newest_series() is None


def test_published_versions_lists_what_every_platform_has(monkeypatch):
    _stub_platforms(monkeypatch, {
        "11.8.3": _linux(), "11.8.4": _linux(), "12.3.1": {"linux-x64": b"x"}, "12.3.0": _linux(),
    })

    assert server_packages.published_versions(server_packages.LINUX_PLATFORMS) == [
        "11.8.3", "11.8.4", "12.3.0"]
    assert server_packages.published_versions(server_packages.LINUX_PLATFORMS, latest=True) == ["11.8.4"]
    assert server_packages.published_versions(("linux-x64",), latest=True) == ["11.8.4", "12.3.1"]


def test_available_versions_lists_another_platform(monkeypatch, platform_key):
    """A topology asks for Linux on any machine."""
    _stub_platforms(monkeypatch, {"11.8.4": {"linux-arm64": b"x"}, "12.3.1": {platform_key: b"x"}})

    assert server_packages.available_versions(None, ("linux-arm64",)) == ["11.8.4"]


def test_fetch_package_downloads_checks_and_keeps_it(monkeypatch, server_root, own_packages):
    payload = b"a linux package"
    _stub_platforms(monkeypatch, {"11.8.4": {"linux-arm64": payload}})
    url = "https://example.invalid/linux-arm64/mariadb-11.8.4-linux-arm64.tar.gz"
    requested = _stub_download(monkeypatch, {url: payload})
    logged = []

    path = server_packages.fetch_package("11.8.4", "linux-arm64", log=logged.append)

    assert path == os.path.join(own_packages, "mariadb-server", "11.8.4", "linux-arm64",
                                "mariadb-11.8.4-linux-arm64.tar.gz")
    with open(path, "rb") as package_file:
        assert package_file.read() == payload
    assert requested == [url]
    assert logged and "linux-arm64" in logged[0]
    assert sorted(os.listdir(os.path.dirname(path))) == [os.path.basename(path), os.path.basename(path) + ".sha256"]
    assert os.listdir(os.path.join(own_packages, ".incoming")) == [], "no partial download is left"
    assert server_packages.installed_versions() == [], "a kept package is not an installation"


def test_fetch_package_reuses_a_kept_package(monkeypatch, server_root):
    payload = b"a linux package"
    _stub_platforms(monkeypatch, {"11.8.4": {"linux-x64": payload}})
    url = "https://example.invalid/linux-x64/mariadb-11.8.4-linux-x64.tar.gz"
    _stub_download(monkeypatch, {url: payload})
    first = server_packages.fetch_package("11.8.4", "linux-x64", log=lambda line: None)

    requested = _stub_download(monkeypatch, {})  # any download at all fails the test
    assert server_packages.fetch_package("11.8.4", "linux-x64", log=lambda line: None) == first
    assert requested == []


def test_fetch_package_fetches_a_kept_package_that_changed_again(monkeypatch, server_root):
    payload = b"a linux package"
    _stub_platforms(monkeypatch, {"11.8.4": {"linux-x64": payload}})
    url = "https://example.invalid/linux-x64/mariadb-11.8.4-linux-x64.tar.gz"
    _stub_download(monkeypatch, {url: payload})
    path = server_packages.fetch_package("11.8.4", "linux-x64", log=lambda line: None)
    with open(path, "wb") as package_file:
        package_file.write(b"tampered")

    requested = _stub_download(monkeypatch, {url: payload})
    server_packages.fetch_package("11.8.4", "linux-x64", log=lambda line: None)

    assert requested == [url]
    with open(path, "rb") as package_file:
        assert package_file.read() == payload


def test_fetch_package_keeps_nothing_that_does_not_match(monkeypatch, server_root, own_packages):
    _stub_platforms(monkeypatch, {"11.8.4": {"linux-x64": b"the published one"}})
    url = "https://example.invalid/linux-x64/mariadb-11.8.4-linux-x64.tar.gz"
    _stub_download(monkeypatch, {url: b"something else"})

    with pytest.raises(DbaError, match="does not match"):
        server_packages.fetch_package("11.8.4", "linux-x64", log=lambda line: None)

    assert os.listdir(own_packages) == [".mariadb-packages"]


def test_fetch_package_refuses_a_series_and_an_unpublished_platform(monkeypatch, server_root):
    _stub_platforms(monkeypatch, {"11.8.4": {"linux-x64": b"x"}})

    with pytest.raises(DbaError, match="is a series"):
        server_packages.fetch_package("11.8", "linux-x64")
    with pytest.raises(DbaError, match="not published for linux-arm64"):
        server_packages.fetch_package("11.8.4", "linux-arm64")


def test_package_info_names_a_package_without_fetching_it(monkeypatch, server_root):
    _stub_platforms(monkeypatch, {"11.8.4": {"linux-arm64": b"a linux package"}})
    requested = _stub_download(monkeypatch, {})
    info = server_packages.package_info("v11.8.4", "linux-arm64")
    assert info == {"version": "11.8.4", "url": "https://example.invalid/linux-arm64/mariadb-11.8.4-linux-arm64.tar.gz",
                    "sha256": hashlib.sha256(b"a linux package").hexdigest()}
    assert requested == []
    with pytest.raises(DbaError, match="not published for linux-x64"):
        server_packages.package_info("11.8.4", "linux-x64")


# --------------------------------------------------------------------------
# The Preview or RC series: listed, and taken when named, never picked by default
# --------------------------------------------------------------------------


def _mark_prerelease(index, series, maturity="RC"):
    """Marks one series of a stub index with a maturity, as the release
    tooling writes it for the Preview or RC series it ships."""
    for entry in index["serverVersions"]:
        if f"{entry['major']}.{entry['minor']}" == series:
            entry["maturity"] = maturity


def test_maturity_reads_the_series_entry(monkeypatch, platform_key):
    index = _stub_index(monkeypatch, platform_key, {"13.1.2": b"ga", "13.2.1": b"rc"})
    _mark_prerelease(index, "13.2")

    assert server_packages.series_maturity() == {"13.2": "RC"}
    assert server_packages.maturity("13.2.1") == "RC"
    assert server_packages.maturity("13.1.2") is None
    assert server_packages.maturity("13") is None
    assert server_packages.is_prerelease("13.2.1")
    assert server_packages.is_prerelease("13.2")
    assert not server_packages.is_prerelease("13.1.2")
    assert not server_packages.is_prerelease("13")


def test_available_versions_lists_the_preview_or_rc_series(monkeypatch, platform_key):
    """The listing keeps it; the caller labels it from series_maturity()."""
    index = _stub_index(monkeypatch, platform_key, {"13.1.2": b"ga", "13.2.1": b"rc"})
    _mark_prerelease(index, "13.2")

    assert server_packages.available_versions() == ["13.1.2", "13.2.1"]


def test_resolve_passes_over_the_rc_series_for_a_bare_major(
    monkeypatch, platform_key, server_root
):
    """'13' fetches the GA 13.1.2, not the newer RC 13.2.1."""
    ga = _package_bytes(_PACKAGE_ENTRIES)
    index = _stub_index(monkeypatch, platform_key, {"13.1.2": ga, "13.2.1": b"rc"})
    _mark_prerelease(index, "13.2")
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)
    requested = _stub_download(monkeypatch, {_url_of("13.1.2"): ga})

    resolved = server_packages.resolve("13")

    assert resolved.version == "13.1.2"
    assert requested == [_url_of("13.1.2")]


def test_resolve_passes_over_an_installed_rc_for_a_bare_major(
    monkeypatch, platform_key, server_root
):
    """An RC installed earlier does not answer '13' while the GA series is published."""
    ga = _package_bytes(_PACKAGE_ENTRIES)
    index = _stub_index(monkeypatch, platform_key, {"13.1.2": ga, "13.2.1": b"rc"})
    _mark_prerelease(index, "13.2")
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)
    _make_install(server_root, "13.2.1")
    requested = _stub_download(monkeypatch, {_url_of("13.1.2"): ga})

    resolved = server_packages.resolve("13")

    assert resolved.version == "13.1.2"
    assert requested == [_url_of("13.1.2")]


def test_resolve_takes_the_rc_series_asked_for_by_name(
    monkeypatch, platform_key, server_root
):
    rc = _package_bytes(_PACKAGE_ENTRIES)
    index = _stub_index(monkeypatch, platform_key, {"13.1.2": b"ga", "13.2.1": rc})
    _mark_prerelease(index, "13.2")
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)
    requested = _stub_download(monkeypatch, {_url_of("13.2.1"): rc})

    resolved = server_packages.resolve("13.2")

    assert resolved.version == "13.2.1"
    assert requested == [_url_of("13.2.1")]


def test_resolve_takes_an_rc_when_its_major_has_nothing_else(
    monkeypatch, platform_key, server_root
):
    """A major whose only series is the pre-release still resolves to it."""
    rc = _package_bytes(_PACKAGE_ENTRIES)
    index = _stub_index(monkeypatch, platform_key, {"12.3.4": b"lts", "14.0.1": rc})
    _mark_prerelease(index, "14.0")
    monkeypatch.setattr(server_packages, "path_server_version", lambda: None)
    requested = _stub_download(monkeypatch, {_url_of("14.0.1"): rc})

    resolved = server_packages.resolve("14")

    assert resolved.version == "14.0.1"
    assert requested == [_url_of("14.0.1")]


def test_newest_series_passes_over_the_rc_series(monkeypatch):
    """A new topology's default series is the newest one that is not a pre-release."""
    index = _stub_platforms(monkeypatch, {"12.3.4": _linux(), "13.1.2": _linux(), "13.2.1": _linux()})
    _mark_prerelease(index, "13.2")

    assert server_packages.newest_series() == "13.1"


def test_the_shipped_index_marks_at_most_one_preview_or_rc_series():
    assert len(server_packages.series_maturity()) <= 1
    assert set(server_packages.series_maturity().values()) <= {"Preview", "RC"}
