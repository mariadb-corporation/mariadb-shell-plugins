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

"""Where the packages come from: what the publishers offer for download, each
with its size and SHA-256.

Most publish on GitHub, whose release listing gives both; Grafana has a
listing of its own. MariaDB Server's packages come with the shell's
releases; for a release the plugin's index names, the index's package is the
one offered, as a deployment checks against it.
"""

# cSpell:ignore MariaDB otelcol

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import NamedTuple, Optional

from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout

TIMEOUT = 30
# How long a publisher's listing is reused, in seconds: GitHub answers 60
# requests an hour without a login.
LISTING_LIFETIME = 600
FAILURE_LIFETIME = 60   # and its failure to answer, or every plan would wait for it
_MAX_LISTING = 64 * 1024 * 1024
_GITHUB = "https://api.github.com/repos/"
_GRAFANA = "https://grafana.com/api/grafana/versions"

_OS = {"linux": "linux", "macos": "darwin", "darwin": "darwin", "windows": "win32", "win": "win32"}
_ARCH = {"x86": "x64", "x64": "x64", "x86_64": "x64", "amd64": "x64", "arm": "arm64", "arm64": "arm64",
         "aarch64": "arm64"}


class Offer(NamedTuple):
    """One package a publisher offers. ``size`` is None where it is not known."""

    product: str
    version: str
    platform: str
    name: str
    url: str
    sha256: str
    size: Optional[int]


class _GitHub(NamedTuple):
    """A product's releases. ``ours`` are marked as pre-releases, and count."""

    repository: str
    asset: str
    ours: bool = False
    releases: int = 30


_OURS = r"-(?P<os>linux|macos|windows)[a-z0-9.]*(?:-glibc[0-9.]+)?-(?P<arch>arm|x86)-64bit"
_GO = r"-(?P<version>[0-9.]+)\.(?P<os>linux|darwin|windows)-(?P<arch>amd64|arm64)\.tar\.gz$"
_RELEASES = {
    layout.SERVER: _GitHub("mariadb-corporation/mariadb-shell",
                           r"^mariadb-(?P<version>[0-9.]+)" + _OURS + r"-sandbox\.tar\.gz$", True),
    layout.SHELL: _GitHub("mariadb-corporation/mariadb-shell",
                          r"^mariadb-shell-(?P<version>[0-9.]+)" + _OURS + r"\.tar\.gz$", True),
    "mariadb-restd": _GitHub("mariadb-corporation/rest-daemon",
                             r"^mariadb-restd-(?P<version>[0-9.]+)-(?P<os>linux|macos|windows)-"
                             r"(?P<arch>x86_64|aarch64|arm64|x64)\.(?:tar\.gz|zip)$", True),
    layout.WORKBENCH: _GitHub("mariadb-corporation/mariadb-shell-workbench",
                              r"^mariadb-shell-workbench-server-(?P<version>[0-9.]+)-(?P<os>linux)-"
                              r"(?P<arch>x64|arm64)\.tar\.gz$", True),
    "prometheus": _GitHub("prometheus/prometheus", "^prometheus" + _GO),
    "node-exporter": _GitHub("prometheus/node_exporter", "^node_exporter" + _GO),
    "mysqld-exporter": _GitHub("prometheus/mysqld_exporter", "^mysqld_exporter" + _GO),
    # the distribution with the receivers for a MariaDB server; its releases list hundreds of files
    "otel-collector": _GitHub("open-telemetry/opentelemetry-collector-releases",
                              r"^otelcol-contrib_(?P<version>[0-9.]+)_(?P<os>linux|darwin|windows)_"
                              r"(?P<arch>amd64|arm64)\.tar\.gz$", releases=5),
}
# The images nodes are made from, by the name the catalogue's ``component_images`` gives them. No packages of the
# repository: a vendor's host downloads them itself (:func:`image`).
_IMAGES = {"debian-13-mariadb-shell-workbench": _GitHub(
    "mariadb-corporation/mariadb-shell-workbench",
    r"^debian-13-mariadb-shell-workbench_(?P<version>[0-9.]+)_(?P<arch>amd64)\.tar\.zst$", True, 5)}
GRAFANA = "grafana"
FETCHABLE = (*_RELEASES, GRAFANA)

_listings = {}


def check_fetchable(product: str) -> None:
    """Refuses a product no publisher is known of.

    Raises:
        DbaError: It cannot be fetched.
    """
    if product in FETCHABLE:
        return
    known = layout.PRODUCTS[product]
    why = "it needs a download key, which this version cannot use yet" if known.key else \
        "this version knows no place it is published"
    raise DbaError(f"{known.title} cannot be fetched: {why}. Get its packages another way and add them with the "
                   "action `add_packages`.")


def offers(product: str, version: Optional[str] = None) -> list:
    """What is published of a product, any platform, in no order.

    Args:
        product (str): The product.
        version (str): The full version wanted, looked up by itself where
            the listing of the latest releases lacks it.

    Raises:
        DbaError: The product cannot be fetched, or its publisher does not
            answer.
    """
    check_fetchable(product)
    if product == GRAFANA:
        return _grafana(version)
    known = _RELEASES[product]
    found = _of_releases(product, _latest(known), known)
    if product == layout.SERVER:
        found = _of_index(found)
    elif version and layout.is_version(version) and version not in {offer.version for offer in found}:
        release = _json(f"{_GITHUB}{known.repository}/releases/tags/v{version}", f"{known.repository} on GitHub",
                        missing_ok=True)
        found = [*found, *_of_releases(product, [release] if release else [], known)]
    return found


def image(name: str) -> Optional[Offer]:
    """The newest published file of an image nodes are made from; None where
    no release holds one.

    Args:
        name (str): The image, as the catalogue's ``component_images`` names it.

    Raises:
        DbaError: GitHub does not answer.
    """
    known = _IMAGES.get(name)
    found = _of_releases(name, _latest(known), known) if known else []
    return max(found, key=lambda offer: layout.version_key(offer.version), default=None)


def _latest(known: _GitHub):
    """GitHub's listing of a product's latest releases."""
    return _json(f"{_GITHUB}{known.repository}/releases?per_page={known.releases}", f"{known.repository} on GitHub")


def _of_releases(product: str, releases, known: _GitHub) -> list:
    """The offers of a GitHub listing, newest release first: a version that
    several hold is the newest one's."""
    found = {}
    try:
        for release in releases:
            if release.get("draft") or (release.get("prerelease") and not known.ours):
                continue
            for asset in release.get("assets") or ():
                match = re.match(known.asset, asset["name"])
                kind, _, digest = (asset.get("digest") or "").partition(":")
                if not match or kind != "sha256" or not re.fullmatch("[0-9a-f]{64}", digest):
                    continue  # without a checksum it is not offered
                system = match.groupdict().get("os") or "linux"
                platform = f"{_OS[system]}-{_ARCH[match['arch']]}"
                found.setdefault((match["version"], platform), Offer(
                    product, match["version"], platform, asset["name"], asset["browser_download_url"], digest,
                    asset.get("size")))
    except (AttributeError, KeyError, TypeError) as e:
        raise DbaError(f"{known.repository} on GitHub answered with a listing of another form.") from e
    return list(found.values())


def _of_index(found: list) -> list:
    """The servers offered, those of the plugin's index as it names them."""
    from dba_plugin.dba_core.lib import server_packages

    sizes = {offer.sha256: offer.size for offer in found}
    merged = {(offer.version, offer.platform): offer for offer in found}
    for version, package in server_packages.index_packages():
        url, sha256 = package.get("url") or "", (package.get("sha256sum") or "").lower()
        merged[(version, package["os"])] = Offer(
            layout.SERVER, version, package["os"], urllib.parse.urlparse(url).path.rsplit("/", 1)[-1], url, sha256,
            sizes.get(sha256))
    return list(merged.values())


def _grafana(version: Optional[str]) -> list:
    """The newest stable release, and those of the version or series."""
    listed = _json(_GRAFANA, "grafana.com")
    try:
        stable = [entry["version"] for entry in listed["items"]
                  if entry["channels"].get("stable") and layout.is_version(entry["version"])]
        if version and layout.is_version(version) and version.count(".") == 2 and version not in stable:
            stable.append(version)
        wanted = {newest(stable, None), newest(stable, version)} - {None}
        found = []
        for release in sorted(wanted):
            packages = _json(f"{_GRAFANA}/{release}/packages", "grafana.com", missing_ok=True) or {"items": []}
            for package in packages["items"]:
                name = urllib.parse.urlparse(package["url"]).path.rsplit("/", 1)[-1]
                system, arch = _OS.get(package["os"]), _ARCH.get(package["arch"])
                sha256 = (package.get("sha256") or "").lower()
                if system and arch and name.endswith(".tar.gz") and re.fullmatch("[0-9a-f]{64}", sha256):
                    found.append(Offer(GRAFANA, release, f"{system}-{arch}", name, package["url"], sha256, None))
        return found
    except (AttributeError, KeyError, TypeError) as e:
        raise DbaError("grafana.com answered with a listing of another form.") from e


def of_series(version: str, wanted: Optional[str]) -> bool:
    """Whether a version is the one wanted, or of the series wanted; any is
    where none is named."""
    return wanted is None or version == wanted or version.startswith((f"{wanted}.", f"{wanted}-"))


def newest(versions, wanted: Optional[str]) -> Optional[str]:
    """The version wanted, else the newest of the series wanted that is no
    build of our own between releases; None where there is none."""
    if wanted in versions:
        return wanted
    return max((v for v in versions if of_series(v, wanted) and not layout.is_dev(v)), key=layout.version_key,
               default=None)


def with_size(offer: Offer) -> Offer:
    """The offer with its size, asked of the server where the listing gave none."""
    if offer.size is not None:
        return offer
    try:
        with urllib.request.urlopen(urllib.request.Request(offer.url, method="HEAD"), timeout=TIMEOUT) as response:
            return offer._replace(size=int(response.headers["Content-Length"]))
    except (OSError, TypeError, ValueError):
        return offer


def _json(url: str, who: str, missing_ok: bool = False):
    kept = _listings.get(url)
    if kept is not None:
        failed = isinstance(kept[1], DbaError)
        if time.monotonic() - kept[0] < (FAILURE_LIFETIME if failed else LISTING_LIFETIME):
            if failed:
                raise DbaError(str(kept[1]))
            return kept[1]
    try:
        value = _ask(url, who, missing_ok)
    except DbaError as e:
        _listings[url] = (time.monotonic(), e.with_traceback(None))
        raise
    if value is not None:
        _listings[url] = (time.monotonic(), value)
    return value


def _ask(url: str, who: str, missing_ok: bool):
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as response:
            return json.loads(response.read(_MAX_LISTING))
    except urllib.error.HTTPError as e:
        if e.code == 404 and missing_ok:
            return None
        limit = " It limits how often it is asked without a login: try again in an hour." if e.code in (403, 429) else ""
        raise DbaError(f"{who} did not list its releases (HTTP {e.code}).{limit}") from e
    except (OSError, ValueError) as e:
        raise DbaError(f"The releases of {who} cannot be read: {e}") from e
