#!/usr/bin/env python3
# Copyright (c) 2026, MariaDB plc.
#
# Bumps every version this repo pins, in one go, as part of preparing a
# release -- that is, BEFORE the shell release is published:
#
# 1. The plugin suite version, across every file that has historically been
#    touched by the "Updating version to X.Y.Z" commits (see VERSION,
#    a286d58b, 1d6a9c37, 99b54290 for the pattern this codifies). It is
#    always the shell version from 2.: the plugins are released with it.
# 2. The MariaDB Shell version the plugins are released with -- read from
#    MYSQL_VERSION on the shell repo's main branch, where the shell version is
#    bumped for the release.
# 3. The sandbox server index (dba_plugin/dba_core/lib/sandbox_server_versions.json),
#    pointing each package at the release it is, or will be, published in.
# 4. The lowest mariadb-restd an agent's setup accepts when it names none
#    (DEFAULT_MINIMUM_VERSION in mcp_plugin/lib/restd.py, and the README that
#    quotes it): the newest rest-daemon release, as the ai-plugins /release
#    raises the launchers' MARIADB_SHELL_VERSION to the newest shell release.
#    A stable release is preferred, and a prerelease taken only when there is
#    no stable one, as the install scripts take them. It is never lowered.
#
# The series are MariaDB's own: from MariaDB's release API (mariadb.org), every
# Long Term Support series that is Stable and not past its end of life, from
# 11.4 on (the oldest server the shell supports); the newest Stable rolling
# series; and the newest series in Preview or RC (its index entry carries that
# maturity, "maturity": "RC", so the plugins never pick it by default). The
# release of each is its newest point release of that maturity that has a
# mariadb-X.Y.Z tag in MariaDB/server, since the Sandbox Server build starts
# from the tag. The index keeps no other series: one that drops out (an LTS past
# its end of life, a rolling series a newer one replaced) leaves it.
#
# Each series is decided by its tag, not by its bytes. A series whose newest
# tag is the server version the index already has, from a release that is
# published and whose SERVER_SHA256SUMS carries those packages under those
# checksums, is left exactly as it is: nothing is downloaded, nothing is
# rebuilt, and publish-release is not given its tag. Release assets do not
# expire, so this holds for as long as the release exists -- unlike the
# Sandbox Server run's artifacts, which GitHub deletes after 90 days. A
# rebuild of a server version already out would not even reproduce it: the
# builds are not bit-for-bit reproducible, so its checksums would change and
# the same version would be shipped again.
#
# Only these series need a build, and get their packages from one:
#
#   new      the newest tag is newer than the index's version, or the series
#            is not in the index yet;
#   pending  the index has the version, but points it at a release that is not
#            published -- this one, or one that was abandoned -- so it still
#            has to ship, and does with this release;
#   refresh  named with --refresh: the version is the same, but its packages
#            are to be replaced by the newest build, after a rebuild.
#
# For them, publish-release.yml attaches the artifacts of the latest
# successful Sandbox Server run (sandbox-server.yml) whose run-name is
# "Sandbox Server <tag>", for each tag of its server_tags input. This script finds that same run the same way,
# downloads its artifacts (~10 MB each), hashes the tarballs inside and points
# the series at v<MYSQL_VERSION>, the tag publish-release gives this release.
# Only those series have to be given to publish-release at all.
#
# A series whose index entry points at a published release that does not carry
# it under the indexed checksums (no SERVER_SHA256SUMS, a package missing from
# it, a different checksum) is inconsistent: the index or the release was
# changed by hand. Nothing is written; rebuild the tag and run again with
# --refresh <series>, or fix the index.
#
# The index is only right if the release is published from those same runs:
# a newer Sandbox Server run for one of the tags, finished between this script
# and the publish, is what publish-release would pick instead. The script
# prints the inputs to publish with, and when the release already exists it
# checks the index against the release's own SERVER_SHA256SUMS.
#
# Add or remove an entry in PLUGIN_TARGETS below to change
# which files are updated -- each entry is a regex that must match exactly once
# in the file, plus a template for the replacement text ("{v}" is substituted
# with the new version string).
#
# Needs git, the GitHub CLI (gh), logged in with read access to the shell
# repo, and access to downloads.mariadb.org.

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from typing import Optional
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
VERSION_FILE = REPO_ROOT / "VERSION"
VERSION_PATTERN = re.compile(r"^VERSION = (\S+)$", re.MULTILINE)

SHELL_REPO = "mariadb-corporation/mariadb-shell"
SHELL_VERSION_BRANCH = "main"
RESTD_REPO = "mariadb-corporation/rest-daemon"
RESTD_TAG_PATTERN = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
SERVER_SOURCE_REPO = "https://github.com/MariaDB/server"
SANDBOX_SERVER_WORKFLOW = "sandbox-server.yml"

SERVER_INDEX_FILE = "dba_plugin/dba_core/lib/sandbox_server_versions.json"
SERVER_CHECKSUMS_ASSET = "SERVER_SHA256SUMS"
SUPPORTED_INDEX_VERSION = 1

# MariaDB's release API: the series with their status, support type and end of
# life, and each series' point releases.
MARIADB_RELEASES_API = "https://downloads.mariadb.org/rest-api/mariadb/"
# The oldest series the shell supports.
OLDEST_SERIES = (11, 4)
# A point release whose name carries one of these is not GA.
PRERELEASE_NAMES = ("Preview", "RC", "Alpha", "Beta")

# How many recent successful Sandbox Server runs publish-release searches
# (`gh run list --limit 50` in its "Resolve Sandbox Server Runs" step). Kept
# the same so a run too old for it to find is not used here either.
RUN_SEARCH_LIMIT = 50

# A MariaDB/server release tag, e.g. "mariadb-11.8.9". Anything with a suffix
# (release candidates, "-1" re-tags) is not a release to ship.
SERVER_TAG_PATTERN = re.compile(r"^mariadb-(\d+)\.(\d+)\.(\d+)$")

# The platform keys the index uses (Node.js naming, see platform_key() in
# dba_plugin/dba_core/lib/server_packages.py), one package per key per version.
EXPECTED_PLATFORMS = (
    "darwin-arm64",
    "darwin-x64",
    "linux-arm64",
    "linux-x64",
    "win32-arm64",
    "win32-x64",
)

# Every package name sandbox-server.yml produces, e.g.
# "mariadb-11.8.9-macos26-arm-64bit-sandbox.tar.gz" or
# "mariadb-11.8.9-linux-glibc2.34-x86-64bit-sandbox.tar.gz".
SERVER_PACKAGE_PATTERN = re.compile(
    r"^mariadb-(\d+)\.(\d+)\.(\d+)-(macos\d+|windows|linux-glibc[\d.]+)"
    r"-(arm|x86)-64bit-sandbox\.tar\.gz$"
)

# One entry per file that must change on a plugin version bump.
PLUGIN_TARGETS = [
    {
        "file": "VERSION",
        "pattern": re.compile(r"^VERSION = \S+$", re.MULTILINE),
        "replacement": "VERSION = {v}",
    },
    {
        "file": "mcp_plugin/lib/general.py",
        "pattern": re.compile(r'^VERSION = "[^"]+"$', re.MULTILINE),
        "replacement": 'VERSION = "{v}"',
    },
    {
        "file": "mcp_plugin/package.json",
        "pattern": re.compile(r'"version": "[^"]+"'),
        "replacement": '"version": "{v}"',
    },
    {
        "file": "rest_plugin/lib/general.py",
        "pattern": re.compile(r'^VERSION = "[^"]+"$', re.MULTILINE),
        "replacement": 'VERSION = "{v}"',
    },
    {
        "file": "msm_plugin/lib/general.py",
        "pattern": re.compile(r'^VERSION = "[^"]+"$', re.MULTILINE),
        "replacement": 'VERSION = "{v}"',
    },
    {
        "file": "dba_plugin/dba_core/lib/general.py",
        "pattern": re.compile(r'^VERSION = "[^"]+"$', re.MULTILINE),
        "replacement": 'VERSION = "{v}"',
    },
] + [
    {
        "file": f"{plugin}/package.json",
        "pattern": re.compile(r'"version": "[^"]+"'),
        "replacement": '"version": "{v}"',
    }
    for plugin in (
        "dba_plugin/dba_core",
        "dba_plugin/vendor_hetzner",
        "dba_plugin/vendor_upcloud",
        "dba_plugin/vendor_proxmox",
        "dba_plugin/vendor_mariadb_cloud",
        "dba_plugin/vendor_container",
    )
]


# The files that quote the lowest mariadb-restd an agent's setup accepts by
# default, the floor ``latest_restd_release`` raises.
RESTD_TARGETS = [
    {
        "file": "mcp_plugin/lib/restd.py",
        "pattern": re.compile(r'^DEFAULT_MINIMUM_VERSION = "([^"]+)"$', re.MULTILINE),
        "replacement": 'DEFAULT_MINIMUM_VERSION = "{v}"',
    },
    {
        "file": "mcp_plugin/README.md",
        "pattern": re.compile(r"else `MARIADB_RESTD_VERSION`, else \d+\.\d+\.\d+"),
        "replacement": "else `MARIADB_RESTD_VERSION`, else {v}",
    },
]


def read_current_version() -> str:
    content = VERSION_FILE.read_text(encoding="utf-8")
    match = VERSION_PATTERN.search(content)
    if not match:
        raise SystemExit(f'Could not find "VERSION = ..." in {VERSION_FILE}')
    return match.group(1)


def plan_update(target: dict, new_version: str):
    abs_path = REPO_ROOT / target["file"]
    content = abs_path.read_text(encoding="utf-8")
    matches = target["pattern"].findall(content)
    count = len(matches)
    if count != 1:
        reason = "pattern not found" if count == 0 else f"pattern matched {count} times, expected exactly 1"
        return {"file": target["file"], "ok": False, "reason": reason}

    old_text = target["pattern"].search(content).group(0)
    new_text = target["replacement"].format(v=new_version)
    new_content = target["pattern"].sub(lambda m: new_text, content, count=1)
    return {
        "file": target["file"],
        "abs_path": abs_path,
        "ok": True,
        "old_text": old_text,
        "new_text": new_text,
        "new_content": new_content,
    }


def run(command: list, **kwargs) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, check=True, capture_output=True, **kwargs)
    except FileNotFoundError:
        raise SystemExit(f"'{command[0]}' is needed but was not found. For gh, install it and run 'gh auth login'.")
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
        raise SystemExit(f"{' '.join(command)} failed:\n{stderr.strip()}")


def gh(*args: str) -> str:
    return run(["gh", *args], text=True).stdout


def gh_json(*args: str):
    return json.loads(gh(*args))


def read_shell_version(branch: str) -> str:
    """Returns the shell version on a branch, as publish-release derives it."""
    raw = gh(
        "api",
        f"repos/{SHELL_REPO}/contents/MYSQL_VERSION?ref={branch}",
        "-H",
        "Accept: application/vnd.github.raw",
    )
    fields = {}
    for key in ("MAJOR", "MINOR", "PATCH", "EXTRA"):
        match = re.search(rf"^MYSQL_VERSION_{key}=(.*)$", raw, re.MULTILINE)
        fields[key] = match.group(1).strip() if match else ""
    if not (fields["MAJOR"] and fields["MINOR"] and fields["PATCH"]):
        raise SystemExit(f"MYSQL_VERSION on {SHELL_REPO}@{branch} is missing MAJOR/MINOR/PATCH -- got:\n{raw}")
    return f"{fields['MAJOR']}.{fields['MINOR']}.{fields['PATCH']}{fields['EXTRA']}"


def latest_restd_release() -> str:
    """Returns the newest mariadb-restd release's version, such as '26.11.0'.

    Published releases only, drafts never; a stable one preferred, and the
    newest prerelease only when there is no stable release at all -- as the
    install scripts and the ai-plugins launchers take them.
    """
    releases = gh_json(
        "api", "--paginate", "--slurp", f"repos/{RESTD_REPO}/releases?per_page=100"
    )
    stable, prerelease = [], []
    for page in releases:
        for release in page:
            match = RESTD_TAG_PATTERN.match(release.get("tag_name") or "")
            if release.get("draft") or match is None:
                continue
            version = tuple(int(part) for part in match.groups())
            (prerelease if release.get("prerelease") else stable).append(version)
    newest = max(stable or prerelease, default=None)
    if newest is None:
        raise SystemExit(f"{RESTD_REPO} has no published vX.Y.Z release.")
    return "{}.{}.{}".format(*newest)


def read_restd_floor() -> str:
    """Returns the current DEFAULT_MINIMUM_VERSION in mcp_plugin/lib/restd.py."""
    target = RESTD_TARGETS[0]
    content = (REPO_ROOT / target["file"]).read_text(encoding="utf-8")
    match = target["pattern"].search(content)
    if not match:
        raise SystemExit(f'Could not find DEFAULT_MINIMUM_VERSION in {target["file"]}')
    return match.group(1)


def version_tuple(version: str) -> tuple:
    return tuple(int(part) for part in version.split("."))


def server_tag_versions() -> set:
    """Returns the versions, as tuples, that have a mariadb-X.Y.Z tag in MariaDB/server."""
    output = run(
        ["git", "ls-remote", "--tags", "--refs", SERVER_SOURCE_REPO, "mariadb-*"], text=True
    ).stdout
    versions = set()
    for line in output.splitlines():
        match = SERVER_TAG_PATTERN.match(line.rpartition("refs/tags/")[2])
        if match is not None:
            versions.add(tuple(int(part) for part in match.groups()))
    return versions


def fetch_json(url: str):
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def release_maturity(name: str) -> Optional[str]:
    """The maturity a point release's name gives ("MariaDB Server 13.2.1 RC"
    gives "RC"), or None for a GA release."""
    words = (name or "").split()
    return next((word for word in PRERELEASE_NAMES if word in words), None)


def choose_series(major_releases: list, series_releases, tagged: set, today: date) -> list:
    """Decides the series to ship and the release of each.

    Args:
        major_releases: The API's ``major_releases`` list.
        series_releases: A function from a series ("11.4") to the API's
            ``releases`` of it, {"11.4.14": {"release_name": ...}, ...}.
        tagged: The versions (tuples) that have a mariadb-X.Y.Z tag.
        today: The date end-of-life dates are compared with.

    Returns:
        A list of {"series", "tag", "maturity"} in version order: the Stable
        LTS series not past end of life from OLDEST_SERIES on, the newest Stable
        rolling series, and the newest Preview or RC series newer than those,
        each with its newest tagged release of that maturity. "maturity" is
        None for a GA release, else MariaDB's word for it ("Preview", "RC").
        A series with no such release is left out.
    """
    def key(series):
        return tuple(int(part) for part in series.split("."))

    def newest_release(series, prerelease):
        """(version tuple, maturity) of the newest tagged GA release of a
        series, or with prerelease its newest tagged Preview/RC; None."""
        found = []
        for version, info in series_releases(series).items():
            parts = key(version)
            maturity = release_maturity(info.get("release_name"))
            if parts in tagged and (maturity is not None) == prerelease:
                found.append((parts, maturity))
        return max(found, default=None)

    supported = [r for r in major_releases if key(r["release_id"]) >= OLDEST_SERIES]
    chosen = []
    for r in supported:
        eol = r.get("release_eol_date")
        if (r.get("release_support_type") == "Long Term Support" and r.get("release_status") == "Stable"
                and (not eol or date.fromisoformat(eol) >= today)):
            chosen.append((r["release_id"], False))
    rolling = [r["release_id"] for r in supported
               if r.get("release_support_type") == "Rolling" and r.get("release_status") == "Stable"]
    if rolling:
        chosen.append((max(rolling, key=key), False))

    result = []
    for series, prerelease in chosen:
        release = newest_release(series, prerelease)
        if release is not None:
            result.append({"series": series, "tag": "mariadb-{}.{}.{}".format(*release[0]), "maturity": None})

    newest_stable = max((key(item["series"]) for item in result), default=())
    for r in sorted(supported, key=lambda r: key(r["release_id"]), reverse=True):
        if r.get("release_status") not in ("Preview", "RC") or key(r["release_id"]) <= newest_stable:
            continue
        release = newest_release(r["release_id"], True)
        if release is not None:
            result.append({"series": r["release_id"], "tag": "mariadb-{}.{}.{}".format(*release[0]),
                           "maturity": release[1]})
            break
    return sorted(result, key=lambda item: key(item["series"]))


def select_series() -> list:
    """The series to ship, from MariaDB's release API: see :func:`choose_series`."""
    major_releases = fetch_json(MARIADB_RELEASES_API)["major_releases"]
    tagged = server_tag_versions()
    return choose_series(major_releases, lambda series: fetch_json(f"{MARIADB_RELEASES_API}{series}/")["releases"],
                         tagged, date.today())


def platform_key(platform_token: str, arch_token: str) -> str:
    if platform_token.startswith("macos"):
        system = "darwin"
    elif platform_token == "windows":
        system = "win32"
    else:
        system = "linux"
    return f"{system}-{'arm64' if arch_token == 'arm' else 'x64'}"


def find_publishable_run(tag: str, successful_runs: list):
    """Returns the run publish-release would attach for a tag, or None.

    Its lookup exactly: the newest successful run whose display title is
    "Sandbox Server <tag>", on any branch, among the most recent ones.
    """
    for candidate in successful_runs:
        if candidate["displayTitle"] == f"Sandbox Server {tag}":
            return candidate
    return None


def hash_run_packages(run_info: dict, problems: list) -> tuple:
    """Downloads a run's artifacts and hashes the sandbox tarballs inside.

    Returns:
        A tuple of ({package name: sha256}, earliest artifact expiry).
    """
    artifacts = gh_json(
        "api", f"repos/{SHELL_REPO}/actions/runs/{run_info['databaseId']}/artifacts?per_page=100"
    )["artifacts"]

    expired = [artifact["name"] for artifact in artifacts if artifact["expired"]]
    if expired:
        problems.append(
            f"run {run_info['databaseId']} ({run_info['displayTitle']}): artifacts expired "
            f"({', '.join(expired)}) -- rebuild it, publish-release could not attach them either"
        )
        return {}, None

    checksums = {}
    with tempfile.TemporaryDirectory(prefix="sandbox-server-") as work_dir:
        for artifact in artifacts:
            archive = Path(work_dir) / f"{artifact['id']}.zip"
            print(f"    downloading {artifact['name']} ({artifact['size_in_bytes'] // (1024 * 1024)} MB)")
            with archive.open("wb") as out:
                try:
                    subprocess.run(
                        ["gh", "api", f"repos/{SHELL_REPO}/actions/artifacts/{artifact['id']}/zip"],
                        check=True, stdout=out, stderr=subprocess.PIPE,
                    )
                except subprocess.CalledProcessError as exc:
                    raise SystemExit(f"Downloading artifact {artifact['name']} failed:\n{exc.stderr.decode().strip()}")

            with zipfile.ZipFile(archive) as bundle:
                for member in bundle.namelist():
                    name = Path(member).name
                    if not name.endswith("-sandbox.tar.gz"):
                        continue
                    digest = hashlib.sha256()
                    with bundle.open(member) as package:
                        for chunk in iter(lambda: package.read(1024 * 1024), b""):
                            digest.update(chunk)
                    checksums[name] = digest.hexdigest()
            archive.unlink()

    return checksums, min(artifact["expires_at"] for artifact in artifacts)


def package_url(release_tag: str, name: str) -> str:
    return f"https://github.com/{SHELL_REPO}/releases/download/{release_tag}/{name}"


def split_package_url(url: str) -> tuple:
    """Returns (release tag, package name) from an index entry's URL."""
    tag, _, name = url.partition("/releases/download/")[2].partition("/")
    return tag, name


def index_packages(index: dict) -> dict:
    """Flattens an index into {(server version, platform key): package}."""
    return {
        (f"{entry['major']}.{entry['minor']}.{patch}", package["os"]): package
        for entry in index.get("serverVersions", [])
        for patch_group in entry.get("patches", [])
        for patch, packages in patch_group.items()
        for package in packages
    }


_published_checksums_cache = {}


def published_checksums(release_tag: str):
    """Returns {package name: sha256} from a release's SERVER_SHA256SUMS.

    None when the release is not published, or carries no such asset. Each
    release is fetched once per run.
    """
    if release_tag not in _published_checksums_cache:
        try:
            published = run(
                ["gh", "release", "download", release_tag, "-R", SHELL_REPO, "-p", SERVER_CHECKSUMS_ASSET, "-O", "-"],
                text=True,
            ).stdout
        except SystemExit:
            _published_checksums_cache[release_tag] = None
        else:
            checksums = {}
            for line in published.splitlines():
                sha256sum, _, name = line.strip().partition("  ")
                if name:
                    checksums[name.lstrip("*")] = sha256sum
            _published_checksums_cache[release_tag] = checksums
    return _published_checksums_cache[release_tag]


_release_exists_cache = {}


def release_exists(release_tag: str) -> bool:
    """Whether the shell repo has a published (non-draft) release for a tag."""
    if release_tag not in _release_exists_cache:
        result = subprocess.run(
            ["gh", "release", "view", release_tag, "-R", SHELL_REPO, "--json", "isDraft", "--jq", ".isDraft"],
            capture_output=True, text=True,
        )
        _release_exists_cache[release_tag] = result.returncode == 0 and result.stdout.strip() == "false"
    return _release_exists_cache[release_tag]


def index_series(index: dict) -> dict:
    """Returns {"major.minor": (version tuple, {platform key: package})}, the
    newest patch of each series in an index."""
    series = {}
    for entry in index.get("serverVersions", []):
        name = f"{entry['major']}.{entry['minor']}"
        for patch_group in entry.get("patches", []):
            for patch, packages in patch_group.items():
                version = (entry["major"], entry["minor"], int(patch))
                if name not in series or version > series[name][0]:
                    series[name] = (version, {package["os"]: package for package in packages})
    return series


def classify_series(tag_version: tuple, indexed) -> tuple:
    """Decides what a series needs, from its newest tag and its index entry.

    Returns:
        (status, reason): status is "unchanged", "new", "pending",
        "inconsistent" or "problem".
    """
    if indexed is None:
        return "new", "not in the index yet"
    version, packages = indexed
    indexed_text = "{}.{}.{}".format(*version)
    if tag_version > version:
        return "new", f"newer than the index's {indexed_text}"
    if tag_version < version:
        return "problem", f"older than the index's {indexed_text}"

    missing = [key for key in EXPECTED_PLATFORMS if key not in packages]
    if missing:
        return "inconsistent", f"the index has {indexed_text} without {', '.join(missing)}"

    unpublished, wrong = set(), []
    for key, package in sorted(packages.items()):
        previous_tag, previous_name = split_package_url(package.get("url", ""))
        if not release_exists(previous_tag):
            unpublished.add(previous_tag)
            continue
        published = published_checksums(previous_tag)
        if published is None:
            wrong.append(f"{key}: {previous_tag} has no {SERVER_CHECKSUMS_ASSET}")
        elif previous_name not in published:
            wrong.append(f"{key}: {previous_tag} does not carry {previous_name}")
        elif published[previous_name] != package.get("sha256sum"):
            wrong.append(f"{key}: {previous_tag} carries {previous_name} under another checksum")
    if wrong:
        return "inconsistent", f"the index has {indexed_text}, but " + "; ".join(wrong)
    if unpublished:
        return "pending", f"the index has {indexed_text} in {', '.join(sorted(unpublished))}, not published yet"
    releases = sorted({split_package_url(p["url"])[0] for p in packages.values()})
    return "unchanged", f"the index has {indexed_text} from {', '.join(releases)}, matching its {SERVER_CHECKSUMS_ASSET}"


def collect_server_packages(release_tag: str, old_index: dict, refresh: set):
    """Decides each series by its tag, and builds the new index.

    Args:
        release_tag: The tag publish-release will give the shell release.
        old_index: The current index.
        refresh: Series ("11.4") whose packages are to come from their newest
            build even though their version is unchanged.

    Returns:
        A tuple of (the new index, {series: tag or None} to publish with -- a
        tag only for a series whose packages come from a build, the earliest
        artifact expiry among those builds, or None when there are none).
        Exits without returning when any series cannot be resolved.
    """
    print(f"Reading the series to ship from {MARIADB_RELEASES_API}...")
    selected = select_series()
    unknown = sorted(set(refresh) - {item["series"] for item in selected})
    if unknown:
        raise SystemExit(f"--refresh {', '.join(unknown)}: not among the series to ship "
                         f"({', '.join(item['series'] for item in selected)}).")
    indexed = index_series(old_index)
    for name in sorted(set(indexed) - {item["series"] for item in selected}):
        print(f"  {name}: dropped -- no longer among the series to ship")

    problems = []
    series = {}
    maturities = {}
    to_publish = {item["series"]: None for item in selected}
    expiries = []
    successful_runs = pending_runs = None
    for item in selected:
        name, tag = item["series"], item["tag"]
        if item["maturity"]:
            maturities[name] = item["maturity"]
        tag_version = tuple(int(part) for part in tag.split("-")[1].split("."))
        build_hint = f"gh workflow run {SANDBOX_SERVER_WORKFLOW} -R {SHELL_REPO} -f mariadb_version={tag}"

        status, reason = classify_series(tag_version, indexed.get(name))
        if name in refresh:
            if status in ("unchanged", "inconsistent", "pending"):
                status, reason = "refresh", f"--refresh: replacing the index's packages ({reason})"
        label = f"{name} {tag}" + (f" ({item['maturity']})" if item["maturity"] else "")
        print(f"  {label}: {status} -- {reason}")

        if status == "problem":
            problems.append(f"{tag}: {reason}")
            continue
        if status == "inconsistent":
            problems.append(
                f"{tag}: {reason}. Rebuild it with: {build_hint} -- then run this again with "
                f"--refresh {name}; or fix the index by hand"
            )
            continue
        if status == "unchanged":
            packages = dict(indexed[name][1])
            kept = sorted({split_package_url(p["url"])[0] for p in packages.values()})
            print(f"    unchanged, kept in {', '.join(kept)}: {', '.join(sorted(packages))}")
            series[tag_version] = packages
            continue

        # new, pending or refresh: the packages come from the build.
        if successful_runs is None:
            successful_runs = gh_json(
                "run", "list", "-R", SHELL_REPO, "--workflow", SANDBOX_SERVER_WORKFLOW,
                "--status", "success", "--limit", str(RUN_SEARCH_LIMIT),
                "--json", "databaseId,displayTitle,headBranch,createdAt",
            )
            pending_runs = [
                candidate
                for run_status in ("in_progress", "queued")
                for candidate in gh_json(
                    "run", "list", "-R", SHELL_REPO, "--workflow", SANDBOX_SERVER_WORKFLOW,
                    "--status", run_status, "--json", "databaseId,displayTitle",
                )
            ]

        pending = [p for p in pending_runs if p["displayTitle"] == f"Sandbox Server {tag}"]
        if pending:
            problems.append(
                f"{tag}: Sandbox Server run {pending[0]['databaseId']} is still running -- publish-release "
                "would pick it once it succeeds, so wait for it and run this again"
            )
            continue

        run_info = find_publishable_run(tag, successful_runs)
        if run_info is None:
            problems.append(f"{tag}: no successful Sandbox Server build -- start one with: {build_hint}")
            continue

        print(f"    Sandbox Server run {run_info['databaseId']} ({run_info['headBranch']}, {run_info['createdAt']})")
        checksums, expiry = hash_run_packages(run_info, problems)

        packages = {}
        for package_name, sha256sum in sorted(checksums.items()):
            match = SERVER_PACKAGE_PATTERN.match(package_name)
            if match is None:
                problems.append(f"{tag}: {package_name} does not look like a sandbox server package")
                continue
            version = "{}.{}.{}".format(*match.groups()[:3])
            if f"mariadb-{version}" != tag:
                problems.append(f"{tag}: run {run_info['databaseId']} built {package_name}, not {tag}")
                continue
            key = platform_key(*match.groups()[3:])
            packages[key] = {"os": key, "url": package_url(release_tag, package_name), "sha256sum": sha256sum}

        missing = [key for key in EXPECTED_PLATFORMS if key not in packages]
        if checksums and missing:
            problems.append(f"{tag}: run {run_info['databaseId']} has no package for {', '.join(missing)}")
        if packages and not missing:
            series[tag_version] = packages
            print(f"    new or changed, to publish in {release_tag}: {', '.join(sorted(packages))}")
            to_publish[name] = tag
            if expiry:
                expiries.append(expiry)

    if problems:
        raise SystemExit(
            "Refusing to write anything -- the sandbox servers for this release are not ready:\n"
            + "\n".join(f"  {p}" for p in problems)
        )

    index = {
        "sandboxServerIndexVersion": SUPPORTED_INDEX_VERSION,
        "serverVersions": [
            {
                "major": major,
                "minor": minor,
                **({"maturity": maturities[f"{major}.{minor}"]} if f"{major}.{minor}" in maturities else {}),
                "latestPatch": patch,
                "patches": [{str(patch): [packages[key] for key in sorted(packages)]}],
            }
            for (major, minor, patch), packages in sorted(series.items())
        ],
    }
    return index, to_publish, min(expiries) if expiries else None


def check_against_release(release_tag: str, index: dict) -> None:
    """Compares what the index expects of the release with its SERVER_SHA256SUMS, if it is out.

    Only the packages the index points at this release are checked: the ones
    kept in older releases were checked against those when they were kept.
    """
    ours = {}
    for package in index_packages(index).values():
        tag, name = split_package_url(package["url"])
        if tag == release_tag:
            ours[name] = package["sha256sum"]
    if not ours:
        return

    expected = published_checksums(release_tag)
    if expected is None:
        print(f"Shell release {release_tag} is not published yet; publish it from the runs above.")
        return

    differing = sorted(name for name in ours if ours[name] != expected.get(name))
    if differing:
        raise SystemExit(
            f"Refusing to write anything -- shell release {release_tag} is already published, and its "
            f"{SERVER_CHECKSUMS_ASSET} disagrees with the Sandbox Server runs for:\n"
            + "\n".join(f"  {name}" for name in differing)
            + "\nThe release was published from other runs, or a tag was rebuilt since."
        )
    print(f"Shell release {release_tag} is already published, and its {SERVER_CHECKSUMS_ASSET} matches.")


def plan_server_index(release_tag: str, refresh: set):
    abs_path = REPO_ROOT / SERVER_INDEX_FILE
    old_index = json.loads(abs_path.read_text(encoding="utf-8"))
    new_index, server_tags, expiry = collect_server_packages(release_tag, old_index, refresh)
    check_against_release(release_tag, new_index)

    def summary(index):
        versions = []
        for entry in index.get("serverVersions", []):
            for patch_group in entry.get("patches", []):
                for patch in patch_group:
                    versions.append(f"{entry['major']}.{entry['minor']}.{patch}")
        tags = sorted({
            package["url"].split("/releases/download/")[1].split("/")[0]
            for entry in index.get("serverVersions", [])
            for patch_group in entry.get("patches", [])
            for packages in patch_group.values()
            for package in packages
        })
        return f"{', '.join(versions) or 'none'} (from {', '.join(tags) or 'nowhere'})"

    plan = {
        "file": SERVER_INDEX_FILE,
        "abs_path": abs_path,
        "ok": True,
        "old_text": summary(old_index),
        "new_text": summary(new_index),
        "new_content": json.dumps(new_index, indent=4) + "\n",
    }
    return plan, server_tags, expiry


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Bump the plugin suite version, the MariaDB Shell version it is released with, "
        "the sandbox server index for that shell release, and the default mariadb-restd floor."
    )
    parser.add_argument(
        "--shell-branch", default=SHELL_VERSION_BRANCH,
        help=f"Shell repo branch to read MYSQL_VERSION from (default: {SHELL_VERSION_BRANCH}).",
    )
    parser.add_argument(
        "--restd-version", metavar="X.Y.Z",
        help=f"The mariadb-restd floor to set instead of the newest {RESTD_REPO} release.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show what would change without writing files.")
    parser.add_argument(
        "--refresh", action="append", default=[], metavar="SERIES",
        help="Replace a series' packages with its newest Sandbox Server build even though its version is "
        "unchanged -- after rebuilding it, to repair an inconsistent index. Repeatable.",
    )
    args = parser.parse_args()

    current_version = read_current_version()
    print(f"Current version: {current_version}")

    print(f"Reading the shell version from {SHELL_REPO}@{args.shell_branch}...")
    shell_version = read_shell_version(args.shell_branch)
    release_tag = f"v{shell_version}"
    print(f"Shell version: {shell_version} (release {release_tag})")

    # The plugins are released with the shell, under the same version.
    new_version = shell_version
    if not re.fullmatch(r"\d+\.\d+\.\d+", new_version):
        print(f'Shell version "{new_version}" doesn\'t look like X.Y.Z, so it cannot be the plugin version -- aborting.')
        return 1
    print(f"New plugin version: {new_version}")

    current_floor = read_restd_floor()
    if args.restd_version:
        restd_floor = args.restd_version.strip().lstrip("vV")
        if not re.fullmatch(r"\d+\.\d+\.\d+", restd_floor):
            print(f'--restd-version "{args.restd_version}" is not X.Y.Z -- aborting.')
            return 1
    else:
        print(f"Reading the newest mariadb-restd release from {RESTD_REPO}...")
        restd_floor = latest_restd_release()
    if version_tuple(restd_floor) < version_tuple(current_floor):
        print(f"mariadb-restd {restd_floor} is below the current floor {current_floor}; keeping {current_floor}.")
        restd_floor = current_floor
    print(f"mariadb-restd floor: {current_floor} -> {restd_floor}")

    plans = [plan_update(target, new_version) for target in PLUGIN_TARGETS]
    plans += [plan_update(target, restd_floor) for target in RESTD_TARGETS]
    failed = [p for p in plans if not p["ok"]]
    if failed:
        print("Refusing to write anything -- some files didn't match as expected:")
        for p in failed:
            print(f"  {p['file']}: {p['reason']}")
        return 1

    index_plan, server_tags, expiry = plan_server_index(release_tag, set(args.refresh))
    plans.append(index_plan)

    print()
    for p in plans:
        print(f"  {p['file']}: {p['old_text']}  ->  {p['new_text']}")

    tags = [tag for tag in server_tags.values() if tag]
    if tags:
        print("\nPublish the shell release with this publish-release.yml input, so it carries the new packages:")
        print(f"  server_tags = {' '.join(tags)}")
        unchanged = [series for series, tag in server_tags.items() if not tag]
        if unchanged:
            print(f"(not {', '.join(unchanged)}: unchanged and already published)")
        print(f"before {expiry}, when the first of their build artifacts expires.")
    else:
        print(f"\nNo server package needs publishing with {release_tag}: every one is unchanged and already "
              "published. Leave the server_tags input of publish-release.yml blank.")

    if args.dry_run:
        print("\nDry run, no files written.")
        return 0

    written = 0
    for p in plans:
        if p["abs_path"].read_text(encoding="utf-8") != p["new_content"]:
            p["abs_path"].write_text(p["new_content"], encoding="utf-8")
            written += 1

    print(f"\nUpdated {written} files: plugins {new_version}, shell {shell_version}, "
          f"sandbox servers for {release_tag}, mariadb-restd floor {restd_floor}.")
    print(f"Review with \"git diff\", then commit as: Updating version to {new_version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
