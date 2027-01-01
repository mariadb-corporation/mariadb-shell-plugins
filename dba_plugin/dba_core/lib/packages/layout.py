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

"""The layout of a package repository:
``<product>/<version>/<platform>/<files>``.

The path is the record: product, version and platform are read from the
folder names and from nowhere else, so there is no manifest to keep in step
with the files. A platform folder - a :class:`Unit` - holds everything that is
installed together. Beside a file may stand its ``<file>.sha256``, in the
format ``sha256sum -c`` reads.
"""

# cSpell:ignore MariaDB

import re
from dataclasses import dataclass, field
from typing import NamedTuple, Optional

from dba_plugin.dba_core.lib.general import DbaError, quoted

# Marks a folder or bucket prefix as a repository: an empty one is told from
# a share that is not mounted. Holds the layout version, and never changes
# when packages do.
MARKER = ".mariadb-packages"
# The repository on a deployment's management node (package_server), which every user there reads.
SHARED_FOLDER = "/var/lib/mariadb-dba-packages"
LAYOUT_VERSION = "1"
CHECKSUM_SUFFIX = ".sha256"
ANY_PLATFORM = "any"

_PRODUCT = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_VERSION = re.compile(r"^\d+(?:\.\d+)*(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?$")
_PLATFORM = re.compile(r"^(?:any|(?:linux|darwin|win32|(?:debian|ubuntu|rhel|sles)\d+(?:\.\d+)?)-(?:x64|arm64))$")
_FILE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+~:@-]{0,254}$")
_CHECKSUM = re.compile(r"^([0-9a-fA-F]{64})(?:[ \t]+\*?(.+))?$")

# Findings on what a repository holds.
UNKNOWN_PRODUCT = "unknown_product"
BAD_NAME = "bad_name"
INCOMPLETE = "incomplete"
NO_CHECKSUM = "no_checksum"


class Product(NamedTuple):
    """What the plugin knows of a product. ``package`` matches the file a
    unit cannot do without; ``single`` says the unit holds just that one."""

    title: str
    package: str
    single: bool = True
    key: bool = False


SERVER = "mariadb-server"
SHELL = "mariadb-shell"
GARBD = "garbd"
WORKBENCH = "mariadb-shell-workbench"
_ARCHIVE = r"\.(?:tar\.gz|tar\.xz|zip)$"
_SYSTEM = r"\.(?:deb|rpm)$"
_EITHER = r"\.(?:tar\.gz|tar\.xz|zip|deb|rpm)$"

PRODUCTS = {
    SERVER: Product("MariaDB Server", r"^mariadb-.*" + _ARCHIVE),
    "mariadb-enterprise-server": Product("MariaDB Enterprise Server", _EITHER, single=False, key=True),
    SHELL: Product("MariaDB Shell", r"^mariadb-shell-.*" + _ARCHIVE),
    "mariadb-restd": Product("MariaDB REST Daemon", r"^mariadb-restd.*" + _EITHER),
    "maxscale": Product("MariaDB MaxScale", _EITHER, single=False, key=True),
    GARBD: Product("Galera arbitrator", r"^garbd-.*\.tar\.gz$"),
    WORKBENCH: Product("MariaDB Shell Workbench for a server", r"^mariadb-shell-workbench-server-.*\.tar\.gz$"),
    "prometheus": Product("Prometheus", r"^prometheus-.*" + _ARCHIVE),
    "grafana": Product("Grafana", r"^grafana.*" + _EITHER),
    "node-exporter": Product("Node Exporter", r"^node_exporter-.*" + _ARCHIVE),
    "mysqld-exporter": Product("Mysqld Exporter", r"^mysqld_exporter-.*" + _ARCHIVE),
    "otel-collector": Product("OpenTelemetry Collector", r"^otelcol.*" + _EITHER),
    "node-tools": Product("Operating system packages for nodes", _SYSTEM, single=False),
    "container-base": Product("Container base image", r"\.tar(?:\.gz)?$"),
}


@dataclass(frozen=True)
class Unit:
    """A platform folder: what is installed together."""

    product: str
    version: str
    platform: str
    files: dict = field(default_factory=dict)  # the packages, name -> size; no checksum files
    checksums: frozenset = frozenset()         # the packages that have a checksum file
    findings: tuple = ()

    @property
    def path(self) -> str:
        return unit_path(self.product, self.version, self.platform)

    @property
    def usable(self) -> bool:
        return INCOMPLETE not in self.findings

    @property
    def package(self) -> Optional[str]:
        """The one package of a product that has just one."""
        return next(iter(self.files)) if len(self.files) == 1 else None

    def as_dict(self) -> dict:
        return {"product": self.product, "version": self.version, "platform": self.platform,
                "files": sorted(self.files), "size": sum(self.files.values()), "findings": list(self.findings)}


def is_product(text) -> bool:
    return bool(_PRODUCT.match(str(text)))


def is_version(text) -> bool:
    return bool(_VERSION.match(str(text)))


def is_platform(text) -> bool:
    return bool(_PLATFORM.match(str(text)))


def is_dev(version: str) -> bool:
    """Whether a version is a build of our own between releases, which is
    never taken as the newest."""
    return "-dev." in version


def version_key(version: str) -> tuple:
    """A version's sort key: its numbers, then its suffix, so that 11.8.10
    comes after 11.8.9 and 11.8.6-3 after 11.8.6-2."""
    numbers, _, suffix = version.partition("-")
    return (tuple(int(n) for n in numbers.split(".")),
            tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"[.-]", suffix) if part))


def size_text(count) -> str:
    """A number of bytes as messages give it."""
    return f"{count / 1000 ** 3:.1f} GB" if count >= 1000 ** 3 else f"{max(count / 1000 ** 2, 0.1):.1f} MB"


def unit_path(product: str, version: str, platform: str) -> str:
    """The path of a unit in a repository, its parts checked.

    Raises:
        DbaError: One of them is not what the layout takes.
    """
    if product not in PRODUCTS:
        raise DbaError(f"`{product}` is not a product of the package repository. Known: {quoted(PRODUCTS)}.")
    if not is_version(version):
        raise DbaError(f"`{version}` is not a package version: give the full one without a `v`, such as 11.8.10.")
    if not is_platform(platform):
        raise DbaError(f"`{platform}` is not a platform, such as `linux-x64`, `debian13-arm64` or `any`.")
    return f"{product}/{version}/{platform}"


def check_file_name(name: str) -> str:
    """A package's file name, refusing one a repository cannot hold."""
    if not _FILE.match(name) or name.endswith(CHECKSUM_SUFFIX):
        raise DbaError(f"`{name}` cannot be the name of a package in a repository.")
    return name


def checksum_text(sha256: str, name: str) -> bytes:
    """What a ``.sha256`` file holds, as ``sha256sum`` writes it."""
    return f"{sha256}  {name}\n".encode("utf-8")


def parse_checksum(data: bytes, name: str) -> Optional[str]:
    """The SHA-256 a ``.sha256`` file gives a package; None where it gives none."""
    for line in data.decode("utf-8", "replace").splitlines():
        match = _CHECKSUM.match(line.strip())
        if match and (match.group(2) is None or match.group(2).rsplit("/", 1)[-1] == name):
            return match.group(1).lower()
    return None


def read(files: dict) -> tuple:
    """What a repository holds, from its files' paths alone.

    Args:
        files (dict): Every file's path below the root and its size.

    Returns:
        tuple: The units, sorted, and the findings on names that are not the
        layout's, each ``{code, path, message}``.
    """
    folders, findings, reported = {}, [], set()

    def report(code, path, message):
        if (code, path) not in reported:
            reported.add((code, path))
            findings.append({"code": code, "path": path, "message": message})

    for path, size in sorted(files.items()):
        parts = path.split("/")
        if any(part.startswith(".") for part in parts):
            continue
        if parts[0] not in PRODUCTS:
            report(UNKNOWN_PRODUCT, parts[0], f"`{parts[0]}` is not a product this version of the plugin knows.")
        elif len(parts) != 4:
            report(BAD_NAME, path, f"`{path}` is not in a <product>/<version>/<platform>/ folder.")
        elif not is_version(parts[1]):
            report(BAD_NAME, "/".join(parts[:2]), f"`{parts[1]}` is not a version, such as 11.8.10.")
        elif not is_platform(parts[2]):
            report(BAD_NAME, "/".join(parts[:3]), f"`{parts[2]}` is not a platform, such as `linux-x64`.")
        else:
            folders.setdefault(tuple(parts[:3]), {})[parts[3]] = size

    units = [_unit(*key, content) for key, content in folders.items()]
    return sorted(units, key=lambda u: (u.product, version_key(u.version), u.platform)), findings


def _unit(product: str, version: str, platform: str, content: dict) -> Unit:
    packages = {name: size for name, size in content.items() if not name.endswith(CHECKSUM_SUFFIX)}
    checksums = {name[:-len(CHECKSUM_SUFFIX)] for name in content if name.endswith(CHECKSUM_SUFFIX)}
    known = PRODUCTS[product]
    wanted = [name for name in packages if re.search(known.package, name)]
    findings = []
    # a checksum file without its package: the packages are still being copied
    if not wanted or checksums - set(packages) or (known.single and len(packages) != 1):
        findings.append(INCOMPLETE)
    if set(packages) - checksums:
        findings.append(NO_CHECKSUM)
    return Unit(product, version, platform, packages, frozenset(checksums & set(packages)), tuple(findings))
