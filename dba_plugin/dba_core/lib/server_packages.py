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

"""The published MariaDB server packages: which there are, and getting one.

Two callers, with different questions:

* **The sandbox** (``mcp_plugin``'s ``sandbox.deploy``) runs a server on this
  machine. It deploys with whatever ``mariadbd`` is on the PATH unless a client
  asks for a *particular* version; :func:`resolve` finds that version on this
  machine or downloads the package built for it.
* **The topology manager** runs servers on Linux nodes, whatever this machine
  is. It asks which releases are published for Linux (:func:`newest_series`,
  :func:`published_versions`) and, once the engine installs servers, fetches the
  Linux package to copy to a node (:func:`fetch_package`). The PATH and the
  installed copies are no answer to that question, so it never looks there. It
  takes every package from this machine's package repository
  (:mod:`.packages`), which a missing one is downloaded into - unless the user
  turned downloads off: then the repository alone says what there is.

Both read one index, the one ``tools/update_version`` writes, and every package
of it is checked against its SHA-256 before it is used.

A request may be as precise or as loose as the caller likes - ``11.8.9``,
``11.8`` or ``11`` - and each level left off is satisfied by the newest release
below it.

For the sandbox, three places are searched, in this order, and the order is
the whole design:

1. **The PATH.** A server that is already installed system-wide is used as it
   is. Downloading a second copy of a version the machine already has would cost
   a few hundred megabytes to end up in the same place.
2. **The download directory** (:func:`server_path`).
   One directory per version, the version as its name, so versions sit side by
   side and nothing has to be uninstalled to try another.
3. **The published index** (:data:`INDEX_FILE_NAME`, shipped beside this
   module). The version is downloaded, its SHA-256 checked against the index,
   extracted into 2., and only then used.

The index is a static file rather than something fetched at run time. What a
given plugin version can install is then a property of that plugin version -
reproducible, reviewable in a diff, and unaffected by what a remote index says
today - and looking up a version costs no network at all. Publishing a new
server version means shipping a new plugin.

**The checksum is not decoration.** Everything here ends in running a downloaded
executable as a database server. The index pins a SHA-256 per package, the
download is rejected if it does not match, and a rejected download leaves
nothing behind.

Failures are raised as :class:`DbaError`, worded for the user; the sandbox
tools turn them into a ``ToolError``. What is worth a line in a log (a download
starting, an install finished, macOS attributes that could not be cleared) goes
to the ``log`` function a caller passes, stderr by default.
"""

# cSpell:ignore mysqlsh MariaDB mariadbd mysqld sandboxes xattr LOCALAPPDATA
# cSpell:ignore glibc

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.parse
import urllib.request
from typing import NamedTuple, Optional

from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout, publishers, repository as repository_lib, settings as package_settings

# The published index of downloadable server packages, shipped beside this
# module. See the module docstring for why it is a file and not a URL.
INDEX_FILE_NAME = "sandbox_server_versions.json"

# The index layout this module understands. A file declaring anything else is
# refused rather than read optimistically: the failure is then one clear message
# about a plugin that is too old for its own data file, instead of a KeyError
# from somewhere in the middle of a download.
SUPPORTED_INDEX_VERSION = 1

# Seconds any single socket operation of a download may block for. This is NOT
# a budget for the whole transfer - the body is streamed, and a server package
# is a few hundred megabytes - it is how long a stalled connection is tolerated
# before the download is given up on.
DOWNLOAD_TIMEOUT = 120

# Prefix for the directories an install works in. Dot-prefixed so that a run
# interrupted half way leaves something that is visibly not a version, and so
# that :func:`installed_versions` can tell the two apart without a second
# record of what is real.
WORK_PREFIX = "."

# A version as a client may ask for it: 'major', 'major.minor' or
# 'major.minor.patch'. Anything else is refused up front, so a typo is answered
# by a message naming the accepted shapes rather than by an empty list of
# matches. Each part left off widens the request by one level, and the newest
# release satisfying it wins - so '11' is "the newest MariaDB 11 there is".
_VERSION_PATTERN = re.compile(r"^(\d+)(?:\.(\d+)(?:\.(\d+))?)?$")

# How a server binary reports its own version: 'mariadbd  Ver 12.3.2-MariaDB-log
# for osx10.21 on arm64'. Only the three numbers after 'Ver' are read; the
# suffix carries the build flavour, which says nothing about the version.
_BINARY_VERSION_PATTERN = re.compile(r"\bVer\s+(\d+)\.(\d+)\.(\d+)")

# Seconds to wait for a server binary to answer '--version'. Generous for what
# is a process start and a printed line, because the alternative to waiting is
# concluding a perfectly good server is not there.
_VERSION_TIMEOUT = 30

# The server binary, in the order it is looked for. MySQL's name is accepted
# because the shell's sandbox supports MySQL instances too and the sandbox tools
# do not care which vendor a binary is - but only MariaDB packages are
# published, so a 'mysqld' only ever comes from the PATH or from a directory
# somebody filled by hand.
_SERVER_BINARY_NAMES = ("mariadbd", "mysqld")

# Where inside an installation the binary is. A published package puts it in
# 'bin'; the empty string covers a directory somebody pointed at the bin folder
# itself. Anything else is found by walking the tree (see :func:`find_server_binary`).
_BINARY_SUBDIRECTORIES = ("bin", "")

# The platform keys of the nodes the topology manager deploys to: Linux, on
# either architecture. A series is offered for a topology only when both are
# published, since a node's architecture follows from its vendor size, which
# the series does not know.
LINUX_PLATFORMS = ("linux-x64", "linux-arm64")

# Name of the directory downloaded MariaDB server packages are installed under.
# It sits outside any plugin's data directory: a server installation is a
# standalone program, several sandboxes made by different tools may want to run
# the same one, and a user looking for "where did that server go" should find it
# somewhere a server belongs.
SERVER_DIR_NAME = "mariadb-sandbox-server"

def _stderr_log(message) -> None:
    """The default ``log``: one line to stderr, never raising."""
    try:
        print(message, file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 - logging must not break the caller
        pass


def _data_home() -> str:
    """``$XDG_DATA_HOME`` when it names an absolute path, else ``~/.local/share``."""
    data_home = os.environ.get("XDG_DATA_HOME", "")
    if data_home and os.path.isabs(data_home):
        return data_home

    return os.path.join(os.path.expanduser("~"), ".local", "share")


def server_root() -> str:
    """Returns the directory downloaded MariaDB server packages are installed under.

    One directory per version, named after it (see :func:`server_path`), so
    that several versions sit side by side and a sandbox pinned to one is
    unaffected by another being added.

    This does NOT follow the XDG data home on Windows. The XDG base directory
    specification is a Unix convention and ``~/.local/share`` is not where a
    Windows user expects a program to be; unpacked programs belong under
    ``%LOCALAPPDATA%\\Programs`` there, which is where a per-user install of
    anything else on that machine already is. ``%LOCALAPPDATA%`` is read from
    the environment with ``~/AppData/Local`` as the fallback, because the
    variable is missing often enough - a service account, a stripped
    environment - that not having an answer then would be worse than guessing
    the default correctly.

    Returns:
        The absolute path of the server root, whether or not it exists yet.
    """
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        if not local_app_data:
            local_app_data = os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(local_app_data, "Programs", SERVER_DIR_NAME)

    return os.path.join(_data_home(), SERVER_DIR_NAME)


def server_path(version: str) -> str:
    """Returns the directory one MariaDB server version is installed in.

    The version is the directory name and there is no version file inside an
    installation: the path is the one authoritative answer to which version a
    copy is, and no second record can disagree with it.

    This does NOT create the directory - its existence is what says the version
    has been downloaded.

    Args:
        version (str): The full ``major.minor.patch`` version.

    Returns:
        The absolute path of that version's directory, whether or not it exists.
    """
    return os.path.join(server_root(), version)


class ResolvedServer(NamedTuple):
    """Which server a requested version resolved to, and where it came from.

    Attributes:
        version (str): The full ``major.minor.patch`` version that will run,
            which for a request that left a level off is the release actually
            found - not what was asked for.
        mariadbd_path (str): The binary to deploy with, or None when the version
            is the one on the PATH and the shell should find it itself.
        source (str): One of :data:`SOURCE_PATH`, :data:`SOURCE_INSTALLED` or
            :data:`SOURCE_DOWNLOADED`.
    """

    version: str
    mariadbd_path: Optional[str]
    source: str


# The three places a server is found, in search order. Reported back to the
# client because "11.8.9 is running" and "11.8.9 was just downloaded and is
# running" are different answers to the same request, and only the second one
# explains where the minutes went.
SOURCE_PATH = "path"
SOURCE_INSTALLED = "installed"
SOURCE_DOWNLOADED = "downloaded"


def index_path() -> str:
    """Returns the path of the published index shipped with this plugin.

    Returns:
        The absolute path of :data:`INDEX_FILE_NAME`.
    """
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), INDEX_FILE_NAME)


def load_index() -> dict:
    """Reads and validates the published index.

    Read on every call rather than cached: it is a small local file, the reads
    are rare (a tool call, not a request loop), and a cache would have to be
    invalidated by a plugin upgrade that replaced the file underneath a running
    server.

    Returns:
        The parsed index.

    Raises:
        DbaError: The file is missing, is not valid JSON, or declares an
            index version this plugin does not understand.
    """
    path = index_path()
    try:
        with open(path, "r", encoding="utf-8") as index_file:
            index = json.load(index_file)
    except OSError as exc:
        raise DbaError(
            f"The list of downloadable MariaDB server versions ({path}) could "
            f"not be read: {exc}"
        ) from exc
    except ValueError as exc:
        raise DbaError(
            f"The list of downloadable MariaDB server versions ({path}) is not "
            f"valid JSON: {exc}"
        ) from exc

    declared = index.get("sandboxServerIndexVersion")
    if declared != SUPPORTED_INDEX_VERSION:
        raise DbaError(
            f"The list of downloadable MariaDB server versions ({path}) is "
            f"version {declared!r}, which this plugin does not understand (it "
            f"reads version {SUPPORTED_INDEX_VERSION}). Update the plugin."
        )

    return index


def platform_key() -> Optional[str]:
    """Returns the key the index names packages for this machine under.

    The index uses the operating system and architecture names Node.js reports
    (``darwin-arm64``, ``linux-x64``, ``win32-x64`` and so on) because it is
    shared with tooling that speaks those. Python spells both differently and
    spells the architecture differently again per platform - ``arm64`` on macOS
    against ``aarch64`` on Linux, ``AMD64`` on Windows against ``x86_64``
    everywhere else - so every spelling is mapped here rather than at each call.

    Returns:
        The platform key, or None when no packages could exist for this machine
        (a platform or an architecture the index has no name for).
    """
    system = {"darwin": "darwin", "linux": "linux", "win32": "win32"}.get(sys.platform)
    architecture = {
        "arm64": "arm64",
        "aarch64": "arm64",
        "x86_64": "x64",
        "amd64": "x64",
        "x64": "x64",
    }.get(platform.machine().lower())

    if system is None or architecture is None:
        return None

    return f"{system}-{architecture}"


def require_platform_key() -> str:
    """Returns :func:`platform_key`, refusing a machine nothing is published for.

    Returns:
        The platform key.

    Raises:
        DbaError: No server packages are published for this machine.
    """
    key = platform_key()
    if key is None:
        raise DbaError(
            "No MariaDB server packages are published for this platform "
            f"({sys.platform}/{platform.machine()}). Install a server manually "
            "and leave the version unset to deploy with the one on the PATH."
        )

    return key


def _series_versions(series: dict) -> dict:
    """Returns one index entry's packages, keyed by full version.

    The index nests a series' releases as a list of single-key objects
    (``"patches": [{"9": [...]}]``) so that the file stays diff-friendly as
    releases are added. That shape is awkward to look anything up in, so it is
    flattened once, here, and nowhere else has to know about it.

    Args:
        series (dict): One ``serverVersions`` entry.

    Returns:
        A dict of ``major.minor.patch`` to the list of that release's packages.
    """
    major = series.get("major")
    minor = series.get("minor")
    flattened = {}
    for patch_group in series.get("patches", []):
        for patch, packages in patch_group.items():
            flattened[f"{major}.{minor}.{patch}"] = packages

    return flattened


def series_maturity() -> dict:
    """The series (``major.minor``) the index marks with a maturity, and that
    maturity: ``{"13.2": "RC"}``.

    The index ships one Preview or RC series of MariaDB's next release beside
    the GA ones, its entry saying so with ``"maturity": "RC"`` (MariaDB's own
    word for it). It is listed, and taken when asked for by name or by full
    version, but never picked for a request that names no series: a bare
    major, or no version at all. A series with no maturity is GA. An index
    that cannot be read marks none.
    """
    try:
        entries = load_index().get("serverVersions", [])
    except DbaError:
        return {}
    return {f"{entry.get('major')}.{entry.get('minor')}": entry["maturity"]
            for entry in entries if entry.get("maturity")}


def maturity(version: str) -> Optional[str]:
    """The maturity ("Preview", "RC") of the series a ``major.minor`` or
    ``major.minor.patch`` version belongs to, or None when it is GA."""
    major, minor, _patch = parse_version(version)
    return None if minor is None else series_maturity().get(f"{major}.{minor}")


def is_prerelease(version: str) -> bool:
    """Whether a version belongs to the Preview or RC series (:func:`maturity`)."""
    return maturity(version) is not None


def _package_of(packages, key: str) -> Optional[dict]:
    """Returns the package built for the given platform key, if there is one."""
    for package in packages:
        if package.get("os") == key:
            return package

    return None


def _published(packages, platforms) -> bool:
    """Whether a release's packages hold one for every one of the platform keys."""
    return all(_package_of(packages, key) is not None for key in platforms)


def _index_versions(platforms, latest: bool = False) -> list:
    """Returns the releases the index has a package of for every one of the platform keys.

    Args:
        platforms: The platform keys, such as :data:`LINUX_PLATFORMS`.
        latest (bool): Only the latest release of each series, which is what
            the index's ``latestPatch`` names; a series whose latest release
            lacks a package for one of the platforms is left out.

    Returns:
        The versions as ``major.minor.patch`` strings, sorted oldest first.

    Raises:
        DbaError: The index cannot be read.
    """
    found = []
    for entry in load_index().get("serverVersions", []):
        newest = f"{entry.get('major')}.{entry.get('minor')}.{entry.get('latestPatch')}"
        for version, packages in _series_versions(entry).items():
            if (not latest or version == newest) and _published(packages, platforms):
                found.append(version)

    return sorted(found, key=_sort_key)


def index_packages() -> list:
    """Every ``(version, package)`` of the index; a package has its ``os``,
    the platform key, its ``url`` and its ``sha256sum``."""
    return [(version, package) for entry in load_index().get("serverVersions", [])
            for version, packages in _series_versions(entry).items() for package in packages]


def published_versions(platforms, latest: bool = False) -> list:
    """Returns the releases a node of the platforms can be given: those in
    the package repository and, where downloads are on, those of the index.

    With downloads on, a release counts when it has a package for every one
    of the platforms. With downloads off, one platform is enough: a company
    keeps the packages of the machines it has, and a node of another
    architecture is refused when its server is installed; validation warns.

    Args:
        platforms: The platform keys, such as :data:`LINUX_PLATFORMS`.
        latest (bool): Only the newest release of each series; a series whose
            newest release does not count is left out.

    Returns:
        The versions as ``major.minor.patch`` strings, sorted oldest first.

    Raises:
        DbaError: The repository or the index cannot be read.
    """
    settings = package_settings.read()
    found = {version: set(there) for version, there in _repository_versions(settings).items()}
    if settings.downloads:
        for entry in load_index().get("serverVersions", []):
            for version, packages in _series_versions(entry).items():
                found.setdefault(version, set()).update(package.get("os") for package in packages)
    if latest:
        newest = {}
        for version in sorted(found, key=_sort_key):
            newest[version.rsplit(".", 1)[0]] = version
        found = {version: found[version] for version in newest.values()}
    enough = all if settings.downloads else any
    return sorted((version for version, there in found.items()
                   if enough(key in there or layout.ANY_PLATFORM in there for key in platforms)), key=_sort_key)


def _repository_versions(settings) -> dict:
    """The platforms of each server release in the repository. A build of our
    own between releases (``-dev.``) is not among them."""
    versions = package_settings.open_repository(settings).versions(layout.SERVER)
    return {version: there for version, there in versions.items() if re.fullmatch(r"\d+\.\d+\.\d+", version)}


def available_versions(series: str = None, platforms=None) -> list:
    """Returns the server versions that can be downloaded for this machine.

    Only versions with a package built for this platform are listed: a release
    published for Linux alone is not something this machine can be given, and
    offering it would only produce a failure one call later.

    Args:
        series (str): A ``major.minor`` series to list every patch release of,
            or a bare ``major`` to list every release of every series under it.
            Omit it to list one version per series - the latest patch release of
            each, which is what the index's ``latestPatch`` names.
        platforms: The platform keys a version needs a package for, such as
            :data:`LINUX_PLATFORMS`; this machine's when omitted.

    Returns:
        The versions as ``major.minor.patch`` strings, sorted oldest first.

    Raises:
        DbaError: No packages are published for this machine, ``series`` is
            a full version rather than a series, or it names a series the index
            does not have.
    """
    platforms = tuple(platforms or (require_platform_key(),))
    offline = not package_settings.read().downloads
    if series is None:
        if offline:
            return published_versions(platforms, latest=True)
        return _index_versions(platforms, latest=True)

    major, minor, patch = parse_version(series)
    if patch is not None:
        raise DbaError(
            f"'{series}' is a full version. To list the releases below one, "
            f"pass a series: '{major}.{minor}' or '{major}'."
        )

    if offline:
        prefix = _series_text(major, minor) + "."
        found = [version for version in published_versions(platforms) if version.startswith(prefix)]
        if not found:
            raise DbaError(f"The package repository has no MariaDB {_series_text(major, minor)} for this machine, and "
                           "downloads are turned off.")
        return found

    entries = _matching_series(load_index(), major, minor)
    if not entries:
        raise DbaError(
            f"MariaDB {_series_text(major, minor)} is not among the "
            "downloadable versions. Available: "
            f"{', '.join(_index_versions(platforms, latest=True)) or 'none'}."
        )

    return sorted(
        (
            version
            for entry in entries
            for version, packages in _series_versions(entry).items()
            if _published(packages, platforms)
        ),
        key=_sort_key,
    )


def _matching_series(index: dict, major: int, minor: Optional[int]) -> list:
    """Returns the index entries a series request covers.

    One entry for a ``major.minor`` request, and every series of that major for
    a bare ``major`` one - which is the only reason this returns a list rather
    than the single entry a lookup would.

    Args:
        index (dict): The parsed index.
        major (int): The major version to match.
        minor (int): The minor version to match, or None for all of them.

    Returns:
        The matching entries, in the order the index lists them.
    """
    matching = []
    for entry in index.get("serverVersions", []):
        if str(entry.get("major")) != str(major):
            continue
        if minor is not None and str(entry.get("minor")) != str(minor):
            continue
        matching.append(entry)

    return matching


def _series_text(major: int, minor: Optional[int]) -> str:
    """Returns how a series request reads back in a message."""
    return f"{major}" if minor is None else f"{major}.{minor}"


def _sort_key(version: str) -> tuple:
    """Returns a version's numeric sort key, so 11.8.10 sorts after 11.8.9."""
    return tuple(int(part) for part in version.split("."))


def newest_of_series(series: str, releases) -> Optional[str]:
    """The newest of ``releases`` (``major.minor.patch``; None among them
    passed over) in a series (``major.minor``); None where none is.

    What a member added to a set gets of the releases its members run, also
    halfway through an upgrade."""
    found = [r for r in releases if r and r.startswith(series + ".")]
    return max(found, key=_sort_key) if found else None


def parse_version(version: str) -> tuple:
    """Parses a requested version into its numbers.

    Args:
        version (str): ``major``, ``major.minor`` or ``major.minor.patch``,
            optionally with a leading ``v`` - a version copied off a release
            page carries one, and refusing it would be a riddle rather than a
            rule.

    Returns:
        A ``(major, minor, patch)`` tuple of ints, with ``minor`` and ``patch``
        None for each level that was left off.

    Raises:
        DbaError: The version is not one of those three shapes.
    """
    text = (version or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]

    match = _VERSION_PATTERN.match(text)
    if match is None:
        raise DbaError(
            f"'{version}' is not a MariaDB server version. Give it as "
            "'major.minor.patch' (for example '11.8.9'), as 'major.minor' (for "
            "example '11.8', which takes the latest patch release of that "
            "series) or as 'major' (for example '11', which takes the latest "
            "release of that major version)."
        )

    major, minor, patch = match.groups()
    return (
        int(major),
        None if minor is None else int(minor),
        None if patch is None else int(patch),
    )


def matches(
    version: str, major: int, minor: Optional[int], patch: Optional[int]
) -> bool:
    """Returns whether a full version satisfies a request.

    Each level the request left off matches anything: ``11`` is satisfied by
    any 11.x.y, ``11.8`` by any patch release of that series, and a full
    version only by that exact release.

    Args:
        version (str): A full ``major.minor.patch`` version.
        major (int): The requested major version.
        minor (int): The requested minor version, or None for any.
        patch (int): The requested patch release, or None for any.

    Returns:
        True when the version satisfies the request.
    """
    try:
        parts = _sort_key(version)
    except ValueError:
        # Not a version at all - a stray directory under the server root.
        return False

    if len(parts) != 3 or parts[0] != major:
        return False
    if minor is not None and parts[1] != minor:
        return False

    return patch is None or parts[2] == patch


def find_server_binary(install_dir: str) -> Optional[str]:
    """Returns the server binary inside an installation, if there is one.

    Args:
        install_dir (str): The directory to look in.

    Returns:
        The absolute path of the binary, or None when the directory holds none.
    """
    suffix = ".exe" if os.name == "nt" else ""
    names = [name + suffix for name in _SERVER_BINARY_NAMES]

    for subdirectory in _BINARY_SUBDIRECTORIES:
        for name in names:
            candidate = os.path.join(install_dir, subdirectory, name)
            if os.path.isfile(candidate):
                return os.path.abspath(candidate)

    # A layout the published packages do not have, but a directory filled by
    # hand might. Worth a walk rather than a refusal: the alternative is telling
    # somebody their perfectly good installation is empty.
    for current_dir, _, files in os.walk(install_dir):
        for name in names:
            if name in files:
                return os.path.abspath(os.path.join(current_dir, name))

    return None


def installed_versions() -> list:
    """Returns the server versions installed under the server root.

    Read off the directory names, which are the only record of what a copy is
    (see :func:`server_path`). A directory an
    install is working in is dot-prefixed and is not a version, and a directory
    with no server binary in it is a leftover rather than an installation.

    Returns:
        The installed versions, sorted oldest first; empty when none are.
    """
    root = server_root()
    try:
        entries = os.listdir(root)
    except OSError:
        # The root does not exist, so nothing is installed.
        return []

    found = []
    for entry in entries:
        if entry.startswith(WORK_PREFIX) or not _VERSION_PATTERN.match(entry):
            continue
        if find_server_binary(os.path.join(root, entry)) is not None:
            found.append(entry)

    return sorted(found, key=_sort_key)


def path_server_version() -> Optional[str]:
    """Returns the version of the server binary on the PATH, if there is one.

    Returns:
        The version as ``major.minor.patch``, or None when no server binary is
        on the PATH or it does not report a version this understands.
    """
    for name in _SERVER_BINARY_NAMES:
        binary = shutil.which(name)
        if binary is None:
            continue

        try:
            reported = subprocess.run(
                [binary, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_VERSION_TIMEOUT,
                check=False,
            ).stdout
        except OSError:
            # On the PATH but not runnable - the same as not being there.
            continue
        except subprocess.TimeoutExpired:
            continue

        match = _BINARY_VERSION_PATTERN.search(reported or "")
        if match is not None:
            return ".".join(match.groups())

    return None


def _download_package(url: str, archive_path: str, expected_sha256: str) -> None:
    """Downloads a package and verifies its checksum before letting it be used.

    The digest is computed as the body streams past, so the package is never
    read twice and never held in memory. A package whose digest does not match
    the index is deleted rather than kept: what it actually is cannot be known,
    and leaving it on disk invites a later run from reaching for it.

    Args:
        url (str): The package URL from the index.
        archive_path (str): The file to write the package to.
        expected_sha256 (str): The digest the index pins for this package.

    Returns:
        None

    Raises:
        DbaError: The digest of what arrived is not the pinned one.
    """
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT) as response:
        with open(archive_path, "wb") as archive_file:
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
                archive_file.write(block)

    actual = digest.hexdigest()
    if actual.lower() != (expected_sha256 or "").lower():
        try:
            os.remove(archive_path)
        except OSError:
            pass
        raise DbaError(
            f"The MariaDB server package downloaded from {url} does not match "
            f"the checksum published for it (expected {expected_sha256}, got "
            f"{actual}). It was discarded and nothing was installed."
        )


def _extract_package(archive_path: str, unpack_dir: str) -> str:
    """Extracts a downloaded package and returns the directory to install.

    Extracted with tarfile's ``data`` filter, which is what refuses an entry
    naming an absolute path, a ``..`` component or a link pointing out of the
    tree - a package is remote input and an archive is perfectly capable of
    asking to be written somewhere else. The filter also strips setuid and
    setgid bits while leaving the owner's execute bit alone, so the server
    binary comes out runnable and comes out unprivileged.

    A package wraps everything in one directory named after the build
    (``mariadb-11.8.9-macos26-arm-64bit-sandbox/``). That name is a property of
    the build and not of the version, so it is dropped and the directory *below*
    it becomes the installation - which is what makes ``<version>/bin/mariadbd``
    true of every platform's package.

    Args:
        archive_path (str): The downloaded package.
        unpack_dir (str): An empty directory to unpack into.

    Returns:
        The directory to move into place as the installation.
    """
    os.makedirs(unpack_dir, exist_ok=True)
    with tarfile.open(archive_path, "r:*") as archive:
        archive.extractall(path=unpack_dir, filter="data")

    entries = os.listdir(unpack_dir)
    if len(entries) == 1:
        wrapped = os.path.join(unpack_dir, entries[0])
        if os.path.isdir(wrapped):
            return wrapped

    return unpack_dir


def clear_quarantine_flags(target_dir: str, log=_stderr_log) -> None:
    """Clears the extended attributes that stop a downloaded binary from running.

    macOS only, and best-effort. Files that arrive over the network can carry
    ``com.apple.quarantine``, which makes Gatekeeper refuse to execute them with
    an error that names none of this - so ``xattr -cr`` is run over the finished
    installation before it is ever used. Nothing needs doing on Linux, and on
    Windows the mark of the web rides on an alternate data stream that a Python
    extraction never creates.

    A failure here is reported and not raised. It is not certain the attributes
    were there at all, the installation is otherwise complete, and refusing to
    deploy over it would turn a maybe-problem into a definite one.

    Args:
        target_dir (str): The installation to clear.
        log: Called with each line worth a log entry.

    Returns:
        None
    """
    if sys.platform != "darwin":
        return

    xattr = shutil.which("xattr")
    if xattr is None:
        log(
            "xattr was not found, so the quarantine attributes of the "
            f"downloaded server in {target_dir} were left as they are. If it "
            "refuses to start, run: xattr -cr " + target_dir
        )
        return

    result = subprocess.run(
        [xattr, "-cr", target_dir],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        log(
            f"Clearing the extended attributes of {target_dir} failed "
            f"({(result.stderr or '').strip()}). If the server refuses to "
            "start, run: xattr -cr " + target_dir
        )


def _release_package(version: str, key: str, verb: str) -> tuple:
    """Returns a full version, normalized, and its package for a platform key.

    Args:
        version (str): The full ``major.minor.patch`` version, a leading ``v``
            allowed.
        key (str): The platform key.
        verb (str): What the caller does with it, for the refusal of a series.

    Returns:
        A ``(version, package)`` pair; the version as the index and the
        installations name it.

    Raises:
        DbaError: The version is a series, or no package of it is published
            for the platform.
    """
    major, minor, patch = parse_version(version)
    if patch is None:
        raise DbaError(f"'{version}' is a series, not a version to {verb}.")

    # Rebuilt from the parsed numbers rather than used as given: the version is
    # both the index key and the directory name, and 'v11.8.9' is neither.
    version = f"{major}.{minor}.{patch}"

    entries = _matching_series(load_index(), major, minor)
    packages = _series_versions(entries[0]).get(version, []) if entries else []
    package = _package_of(packages, key)
    if package is None:
        raise DbaError(
            f"MariaDB {version} is not published for {key}. Available for it: "
            f"{', '.join(_index_versions((key,), latest=True)) or 'none'}."
        )

    return version, package


def install(version: str, log=_stderr_log) -> str:
    """Downloads and installs one published server version.

    The new copy is built in a staging directory next to the target and only
    swapped in once it is complete and has been checked, so a download that
    fails part way through - or a package that turns out not to contain a server
    at all - leaves whatever was installed exactly as it was.

    Args:
        version (str): The full ``major.minor.patch`` version to install.
        log: Called with each line worth a log entry.

    Returns:
        The directory the version was installed in.

    Raises:
        DbaError: No package is published for this version and platform,
            the download does not match its checksum, or what was extracted
            holds no server binary.
    """
    key = require_platform_key()
    kept, package = None, {}
    if package_settings.read().downloads:
        version, package = _release_package(version, key, "install")
    else:
        major, minor, patch = parse_version(version)
        if patch is None:
            raise DbaError(f"'{version}' is a series, not a version to install.")
        version = f"{major}.{minor}.{patch}"
        kept = fetch_package(version, key, log=log)

    root = server_root()
    target_dir = server_path(version)
    staging_dir = os.path.join(root, WORK_PREFIX + version + ".new")
    previous_dir = os.path.join(root, WORK_PREFIX + version + ".old")

    # The root is this function's to create: nothing else has a reason to.
    os.makedirs(root, exist_ok=True)

    # Anything left behind by an interrupted earlier run.
    shutil.rmtree(staging_dir, ignore_errors=True)
    shutil.rmtree(previous_dir, ignore_errors=True)

    if kept is None:
        log(
            f"downloading MariaDB {version} for {key} from {package.get('url')}"
        )

    # Downloaded and unpacked inside the server root rather than in the system
    # temp directory: it is on the same filesystem as the target, so the
    # finished copy is moved into place instead of copied across devices - and a
    # few hundred megabytes do not land on a temp filesystem that may be a
    # ramdisk or far too small.
    with tempfile.TemporaryDirectory(
        dir=root, prefix=WORK_PREFIX + "download-"
    ) as work_dir:
        archive_path = os.path.join(work_dir, "server.tar.gz")
        try:
            if kept is None:
                _download_package(
                    package.get("url"), archive_path, package.get("sha256sum")
                )
            extracted = _extract_package(kept or archive_path, os.path.join(work_dir, "unpack"))
            if find_server_binary(extracted) is None:
                raise DbaError(
                    f"The MariaDB {version} package contains no server binary "
                    f"({' or '.join(_SERVER_BINARY_NAMES)}). Nothing was installed."
                )
            # Moved out of the temp directory before it is cleaned up; the swap
            # below then only renames within the root.
            os.rename(extracted, staging_dir)
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

    clear_quarantine_flags(staging_dir, log)

    had_previous = os.path.isdir(target_dir)
    if had_previous:
        os.rename(target_dir, previous_dir)
    try:
        os.rename(staging_dir, target_dir)
    except OSError:
        # Put the copy that was working back before reporting the failure.
        if had_previous:
            os.rename(previous_dir, target_dir)
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    shutil.rmtree(previous_dir, ignore_errors=True)

    log(f"installed MariaDB {version} in {target_dir}")

    return target_dir


def resolve(version: str, log=_stderr_log) -> ResolvedServer:
    """Finds a server of the requested version, downloading it if it takes that.

    The three places are searched in the order the module docstring gives.
    Within the installed copies and within the published index a request that
    left a level off takes the newest release satisfying it - so a series gets
    the best of what is there rather than the first that happened to be listed,
    and a bare major gets the newest series of that major. A bare major passes
    over the Preview or RC series (:func:`series_maturity`) while a release of
    another series of it is installed or published.

    The PATH is the one place that is NOT held to "newest": it holds a single
    server, and the question there is only whether it satisfies the request.
    That is deliberate. Deploying with a server that is already installed beats
    downloading a marginally newer one by enough that a machine with 11.8.9 on
    its PATH should not fetch 11.8.10 because a client said "11".

    Args:
        version (str): ``major``, ``major.minor`` or ``major.minor.patch``.
        log: Called with each line worth a log entry.

    Returns:
        The :class:`ResolvedServer` naming the version, the binary to deploy
        with (None when it is the one on the PATH) and where it came from.

    Raises:
        DbaError: The version is malformed, or it is neither on this
            machine nor published for this platform.
    """
    major, minor, patch = parse_version(version)

    # 1. Already installed system-wide.
    on_path = path_server_version()
    if on_path is not None and matches(on_path, major, minor, patch):
        return ResolvedServer(on_path, None, SOURCE_PATH)

    # 2. Downloaded by an earlier call. Newest matching release wins, and
    #    installed_versions() is sorted numerically, so that is the last one.
    matching = [
        installed
        for installed in installed_versions()
        if matches(installed, major, minor, patch)
    ]
    def without_prerelease(versions):
        # Only a bare major can land on a Preview or RC without naming it.
        return versions if minor is not None else [v for v in versions if not is_prerelease(v)]

    if without_prerelease(matching):
        found = without_prerelease(matching)[-1]
        install_dir = server_path(found)
        return ResolvedServer(
            found, find_server_binary(install_dir), SOURCE_INSTALLED
        )

    # 3. Published, so fetch it.
    if patch is not None:
        wanted = f"{major}.{minor}.{patch}"
    else:
        published = available_versions(_series_text(major, minor))
        if not published:
            raise DbaError(
                f"MariaDB {_series_text(major, minor)} is not published for "
                f"{require_platform_key()}."
            )
        if not without_prerelease(published) and matching:
            # The major has only its Preview or RC, and that is installed already.
            found = matching[-1]
            return ResolvedServer(found, find_server_binary(server_path(found)), SOURCE_INSTALLED)
        wanted = (without_prerelease(published) or published)[-1]

    install_dir = install(wanted, log)
    binary = find_server_binary(install_dir)
    if binary is None:
        # install() already checked this on the staging copy, so reaching here
        # means the installation was disturbed between the check and the swap.
        raise DbaError(
            f"The installed MariaDB {wanted} in {install_dir} holds no server "
            "binary."
        )

    return ResolvedServer(wanted, binary, SOURCE_DOWNLOADED)


# --- The packages of other machines: the topology manager's nodes -------------


def newest_series(platforms=LINUX_PLATFORMS) -> Optional[str]:
    """Returns the newest series whose latest release is published for the platforms.

    What ``dba.edit_topology`` writes into a new topology that names no
    version. A series counts only when its ``latestPatch`` has a package for
    every one of the platforms, so the series offered is one whose current
    release a node of either architecture can be given, and only when it is
    GA, not a Preview or RC (:func:`series_maturity`).

    Args:
        platforms: The platform keys, Linux on both architectures by default.

    Returns:
        The series as ``major.minor``, or None when the index publishes none.

    Raises:
        DbaError: The index cannot be read.
    """
    releases = [r for r in published_versions(platforms, latest=True) if not is_prerelease(r)]
    return ".".join(releases[-1].split(".")[:2]) if releases else None


file_sha256 = repository_lib.file_sha256


def _full_version(version: str) -> str:
    major, minor, patch = parse_version(version)
    if patch is None:
        raise DbaError(f"'{version}' is a series, not a version to fetch.")
    return f"{major}.{minor}.{patch}"


def _pinned(version: str, for_platform: str) -> Optional[dict]:
    """The index's package of a release for a platform, or None."""
    major, minor, _ = parse_version(version)
    entries = _matching_series(load_index(), major, minor)
    return _package_of(_series_versions(entries[0]).get(version, []), for_platform) if entries else None


def _checked_unit(repository, settings, product: str, version: str, for_platform: str):
    """The repository's unit of a version, refused without a checksum where
    the settings ask for one; None where there is none."""
    unit = repository.find(product, version, for_platform)
    if unit is not None and settings.require_checksums and layout.NO_CHECKSUM in unit.findings:
        raise DbaError(f"{unit.path} of the package repository {repository.location} has no checksum, and this "
                       "machine's settings ask for one.")
    return unit


def newest_unit(repository, product: str, for_platform: str):
    """The unit of a product's newest version for a platform, a build of our
    own between releases (``-dev.``) left out; None where there is none."""
    version = publishers.newest([version for version, there in repository.versions(product).items()
                                 if there & {for_platform, layout.ANY_PLATFORM}], None)
    return repository.find(product, version, for_platform) if version else None


def _not_in_repository(what: str, for_platform: str, repository) -> DbaError:
    return DbaError(f"{what} for {for_platform} is not in the package repository {repository.location}, and downloads "
                    "are turned off. Add the package to the repository first.")


def _kept_package(version: str, for_platform: str) -> tuple:
    """A release's unit in the repository, its checksum, the index's package
    and the repository. The unit is None where a download is to replace it:
    the index publishes other content under its version."""
    settings = package_settings.read()
    repository = package_settings.open_repository(settings)
    unit = _checked_unit(repository, settings, layout.SERVER, version, for_platform)
    pinned = _pinned(version, for_platform) if settings.downloads else None
    if unit is not None:
        sha256 = repository.checksum(unit, unit.package)
        if pinned is None or sha256 == (pinned.get("sha256sum") or "").lower():
            return unit, sha256, pinned, repository
    if not settings.downloads:
        raise _not_in_repository(f"MariaDB {version}", for_platform, repository)
    return None, None, pinned, repository


def package_info(version: str, for_platform: str) -> dict:
    """What is known of one release's package for a platform, without
    fetching it: ``version``, ``url`` (empty for one in the repository) and
    ``sha256``.

    What an image built from the package is named by, before it is fetched.

    Args:
        version (str): The full ``major.minor.patch`` version.
        for_platform (str): The platform key, such as ``linux-x64``.

    Raises:
        DbaError: ``version`` is not a full version, or there is no package
            of it for the platform.
    """
    version = _full_version(version)
    unit, sha256, _, _ = _kept_package(version, for_platform)
    if unit is not None:
        return {"version": version, "url": "", "sha256": sha256}
    version, package = _release_package(version, for_platform, "fetch")
    return {"version": version, "url": package.get("url") or "", "sha256": (package.get("sha256sum") or "").lower()}


def download(url: str, path: str, sha256: str) -> None:
    """Downloads a package to a file, checked against its SHA-256."""
    _download_package(url, path, sha256)


def fetch_package(version: str, for_platform: str, log=_stderr_log) -> str:
    """The package of one release for another machine, as a file here.

    Taken from the package repository, its checksum checked. Where it is not
    there, or damaged, and downloads are on, it is downloaded, checked against
    the index's SHA-256 and added to the repository first.

    Args:
        version (str): The full ``major.minor.patch`` version.
        for_platform (str): The platform key, such as ``linux-x64``.
        log: Called with each line worth a log entry.

    Returns:
        The path of the package file.

    Raises:
        DbaError: ``version`` is not a full version, there is no package of
            it for the platform, or it does not match its checksum.
    """
    version = _full_version(version)
    unit, _, pinned, repository = _kept_package(version, for_platform)
    if unit is not None:
        try:
            return repository.file(unit, unit.package, log=log)
        except DbaError as e:
            if pinned is None:
                raise
            log(f"{e} Fetching it again.")
    version, package = _release_package(version, for_platform, "fetch")
    url = package.get("url") or ""
    name = os.path.basename(urllib.parse.urlparse(url).path) or f"mariadb-{version}.tar.gz"
    return _fetch_into(repository, layout.SERVER, version, for_platform, name, url,
                       (package.get("sha256sum") or "").lower(), f"MariaDB {version}", log)


def _fetch_into(repository, product: str, version: str, for_platform: str, name: str, url: str, expected: str,
                what: str, log) -> str:
    """Downloads a package, checks it and adds it to the repository; its
    path on this machine. A download that does not match is never added."""
    log(f"downloading {what} for {for_platform} from {url}")
    with tempfile.TemporaryDirectory(prefix="dba-package-") as folder:
        path = os.path.join(folder, name)
        _download_package(url, path, expected)
        unit = repository.add(product, version, for_platform, [path], replace=True, checksums={name: expected},
                              log=log)
        return repository.file(unit, name, log=log)


# --- Packages of other components --------------------------------------------------
#
# What a node hosts besides a server: the Galera arbitrator comes from the
# package repository alone, until its publisher is known here; the programs of
# the monitoring from there or from their publishers.

# Two deploys of this process that miss the same package download it once.
_FETCHING = threading.Lock()


class ComponentPackage(NamedTuple):
    """A component's package in the package repository."""

    version: str
    sha256: str


def component_package(product: str, for_platform: str) -> Optional[ComponentPackage]:
    """The newest package of a component's product for a platform
    (:func:`newest_unit`); None where the package repository has none.

    Raises:
        DbaError: The repository cannot be read, or its package has no
            checksum and the settings ask for one.
    """
    settings = package_settings.read()
    repository = package_settings.open_repository(settings)
    unit = newest_unit(repository, product, for_platform)
    if unit is None:
        return None
    _checked_unit(repository, settings, product, unit.version, for_platform)
    return ComponentPackage(unit.version, repository.checksum(unit, unit.package))


def has_component_package(product: str, for_platform: str) -> bool:
    """Whether :func:`component_package` finds one, without its checksum."""
    return newest_unit(package_settings.open_repository(package_settings.read()), product, for_platform) is not None


def available_version(product: str, for_platform: str, *, newest: bool = False) -> Optional[str]:
    """The version of a component :func:`published_package` gets for a
    platform without one being asked for: the package repository's newest or,
    where it has none and downloads are on, the newest published; None where
    there is none.

    Args:
        product (str): The component's product.
        for_platform (str): The platform key.
        newest (bool): Ask the publisher also where the repository has one,
            for the newest of both: an upgrade's.

    Raises:
        DbaError: The repository cannot be read, or the publisher does not
            answer.
    """
    settings = package_settings.read()
    unit = newest_unit(package_settings.open_repository(settings), product, for_platform)
    versions = [unit.version] if unit is not None else []
    if settings.downloads and (newest or not versions):
        versions += [o.version for o in publishers.offers(product) if o.platform == for_platform]
    return publishers.newest(versions, None)


def component_package_file(product: str, version: str, for_platform: str, log=_stderr_log) -> str:
    """A component's package as a file here, checked against the checksum
    the repository has of it.

    Raises:
        DbaError: It is gone, or does not match its checksum.
    """
    repository = package_settings.open_repository(package_settings.read())
    unit = repository.find(product, version, for_platform)
    if unit is None:
        raise DbaError(f"{product} {version} for {for_platform} is no longer in the package "
                       f"repository {repository.location}.")
    return repository.file(unit, unit.package, log=log)


def published_package(product: str, version: str, for_platform: str, log=_stderr_log) -> tuple:
    """A component's package of exactly one version, as a file here: of the
    package repository or, where it is not there and downloads are on, from
    its publisher, checked against the checksum published with it and added
    to the repository.

    Returns:
        tuple: The path, and its SHA-256.

    Raises:
        DbaError: It is neither there nor published, or does not match its
            checksum.
    """
    what = f"{layout.PRODUCTS[product].title} {version}"
    with _FETCHING:
        settings = package_settings.read()
        repository = package_settings.open_repository(settings)
        unit = _checked_unit(repository, settings, product, version, for_platform)
        if unit is not None:
            try:
                return repository.file(unit, unit.package, log=log), repository.checksum(unit, unit.package)
            except DbaError as e:
                if not settings.downloads:
                    raise
                log(f"{e} Fetching it again.")
        if not settings.downloads:
            raise _not_in_repository(what, for_platform, repository)
        offer = next((o for o in publishers.offers(product, version)
                      if o.version == version and o.platform == for_platform), None)
        if offer is None:
            raise DbaError(f"{what} is not published for {for_platform}.")
        return _fetch_into(repository, product, version, for_platform, offer.name, offer.url, offer.sha256, what,
                           log), offer.sha256


# --- The shell's own Linux package -------------------------------------------------
#
# A client that runs apart from the servers (the backup action's dump) needs the
# shell on Linux. Its package is published with the same release as the server
# packages of the index, beside them, under the same platform part of the name
# (the release workflow names both). The index cannot pin a checksum of it, as
# it ships inside that very package: the release's SHA256SUMS, read over HTTPS
# from the same release, is what the package is checked against. A newer shell
# in the package repository is used instead.

_RELEASE_URL = re.compile(r"/releases/download/v(\d+\.\d+\.\d+)/mariadb-\d+\.\d+\.\d+-(.+)-sandbox\.tar\.gz$")
SHELL_CHECKSUMS_ASSET = "SHA256SUMS"


class ShellPackage(NamedTuple):
    """The shell's Linux package for a platform: the index's release, or one
    in the package repository, whose URLs are empty."""

    version: str
    name: str
    url: str
    checksums_url: str


def shell_package(for_platform: str) -> ShellPackage:
    """The shell's newest package for a Linux platform: of the package
    repository's, and where downloads are on, of the release the index's
    server packages come with. The repository's own where both are the same.

    Raises:
        DbaError: There is none.
    """
    settings = package_settings.read()
    repository = package_settings.open_repository(settings)
    newest = newest_unit(repository, layout.SHELL, for_platform)
    published = _index_shell_package(for_platform) if settings.downloads else None
    if newest is not None and (published is None
                               or layout.version_key(newest.version) >= layout.version_key(published.version)):
        return ShellPackage(newest.version, newest.package, "", "")
    if published is not None:
        return published
    if not settings.downloads:
        raise _not_in_repository("A MariaDB Shell", for_platform, repository)
    raise DbaError(f"No MariaDB Shell release with a package for {for_platform} is known.")


def _index_shell_package(for_platform: str) -> Optional[ShellPackage]:
    # newest first: a series published with an older release must not pick that release's shell
    for release in reversed(_index_versions((for_platform,), latest=True)):
        _, package = _release_package(release, for_platform, "fetch")
        match = _RELEASE_URL.search(package.get("url") or "")
        if match is not None:
            version, part = match.groups()
            base = package["url"][:match.start()] + f"/releases/download/v{version}/"
            name = f"mariadb-shell-{version}-{part}.tar.gz"
            return ShellPackage(version, name, base + name, base + SHELL_CHECKSUMS_ASSET)
    return None


def _published_sha256(checksums_url: str, name: str) -> str:
    """The SHA-256 a release's checksum file gives a package."""
    with urllib.request.urlopen(checksums_url, timeout=DOWNLOAD_TIMEOUT) as response:
        text = response.read(1024 * 1024).decode("utf-8", "replace")
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name:
            return parts[0].lower()
    raise DbaError(f"{checksums_url} lists no checksum of {name}.")


def fetch_shell_package(package: ShellPackage, for_platform: str, log=_stderr_log) -> str:
    """The shell's Linux package of :func:`shell_package` as a file here,
    taken from the package repository or downloaded into it as
    :func:`fetch_package` does. The index cannot pin its checksum: the index
    ships inside that release of the shell. So the release's own checksum
    file is read, over HTTPS, where the package is downloaded.

    Returns:
        str: The path of its file.

    Raises:
        DbaError: The checksums cannot be read, or the package does not
            match them.
    """
    settings = package_settings.read()
    repository = package_settings.open_repository(settings)
    what = f"MariaDB Shell {package.version}"
    unit = _checked_unit(repository, settings, layout.SHELL, package.version, for_platform)
    if unit is not None:
        try:
            return repository.file(unit, unit.package, log=log)
        except DbaError as e:
            if not settings.downloads or not package.url:
                raise
            log(f"{e} Fetching it again.")
    if not settings.downloads or not package.url:
        raise _not_in_repository(what, for_platform, repository)
    try:
        expected = _published_sha256(package.checksums_url, package.name)
    except OSError as e:
        raise DbaError(f"The checksums of MariaDB Shell {package.version} could not be read from "
                       f"{package.checksums_url}: {e}") from e
    return _fetch_into(repository, layout.SHELL, package.version, for_platform, package.name, package.url, expected,
                       what, log)
