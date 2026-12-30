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

"""The node images (topology-manager-analysis.md, section 6.4).

Every container of a container deployment runs one image, but that of a
Galera arbitrator's node, which has ``garbd`` and ``openssl`` in place of a
server (:data:`ARBITER_DOCKERFILE`). The node image is built on the
user's engine with ``POST /build``: ``debian:13-slim`` - the base of the
shell's MCP server image; the server needs glibc 2.34 or later - with

* the Linux server package of the set's release, for the engine's
  architecture, fetched on this machine and checked against the SHA-256 the
  index pins (:func:`server_packages.fetch_package`), unpacked to
  :data:`SERVER_HOME`;
* the tools a Galera state transfer calls and the package does not ship:
  ``socat``, ``iproute2`` (``ss``), ``rsync``, ``openssl`` (section 6.5) and
  ``procps`` (``ps``: a joiner's transfer script checks with ``ps -p`` that
  its server still runs, and fails without it);
* a ``mysql`` user owning the data directory.

The image is named by the release and a hash of what it is built from - the
Dockerfile and the package's checksum - so a release, an architecture or a
recipe of its own gets an image of its own, and an image built once is used
again by every deployment that needs it. Images outlive deployments: a
deployment deleted leaves its image for the next.

The commercial components' images (REST Daemon, MaxScale) and nginx's
official image come with the components.
"""

# cSpell:ignore mysqlsh MariaDB socat iproute rsync openssl dockerfile nologin procps

import hashlib
import io
import os
import tarfile
import tempfile
from dataclasses import dataclass
from typing import Optional

from dba_plugin.dba_core.lib import provider as provider_lib, server_packages, vendor as vendor_lib
from dba_plugin.dba_core.lib.cluster import galera_arbiter, server, tls
from dba_plugin.dba_core.lib.container import engine as engine_lib, layout
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import catalogue as cat

BASE_IMAGE = "debian:13-slim"
REPOSITORY = "mariadb-dba-node"
ARBITER_REPOSITORY = "mariadb-dba-garbd"
SERVER_HOME = server.SERVER_HOME
# What a Galera state transfer calls that the server package does not ship.
TOOLS = ("socat", "iproute2", "rsync", "openssl", "procps")

LABEL_IMAGE = "dba_image"
LABEL_SERVER_VERSION = "dba_server_version"
LABEL_GARBD_VERSION = "dba_garbd_version"

# The engine's architecture, as vendor_lib.architecture spells it, and the
# platform key of the server packages built for it.
PLATFORMS = {"x86_64": "linux-x64", "arm64": "linux-arm64"}

_PACKAGE_NAME = "mariadb-server.tar"
_CHUNK = 1024 * 1024

DOCKERFILE = f"""FROM {BASE_IMAGE}
RUN apt-get update \\
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {' '.join(TOOLS)} \\
 && rm -rf /var/lib/apt/lists/*
COPY {_PACKAGE_NAME} /tmp/{_PACKAGE_NAME}
RUN mkdir -p {SERVER_HOME} \\
 && tar -xf /tmp/{_PACKAGE_NAME} -C {SERVER_HOME} --strip-components=1 --no-same-owner \\
 && rm /tmp/{_PACKAGE_NAME} \\
 && {SERVER_HOME}/bin/mariadbd --version
RUN groupadd --system mysql \\
 && useradd --system --gid mysql --home-dir {layout.DATA_DIR} --shell /usr/sbin/nologin mysql \\
 && mkdir -p {layout.DATA_DIR} /run/mysqld {tls.TLS_DIR} \\
 && chown mysql:mysql {layout.DATA_DIR} /run/mysqld
ENV PATH={SERVER_HOME}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
CMD ["sleep", "infinity"]
"""

# An arbitrator's node: no server, only garbd and what makes its certificate.
_GARBD_PACKAGE_NAME = "garbd.tar.gz"
ARBITER_DOCKERFILE = f"""FROM {BASE_IMAGE}
RUN apt-get update \\
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openssl \\
 && rm -rf /var/lib/apt/lists/*
COPY {_GARBD_PACKAGE_NAME} /tmp/{_GARBD_PACKAGE_NAME}
RUN mkdir -p {galera_arbiter.GARBD_HOME} \\
 && tar -xzf /tmp/{_GARBD_PACKAGE_NAME} -C {galera_arbiter.GARBD_HOME} --strip-components=1 --no-same-owner \\
 && rm /tmp/{_GARBD_PACKAGE_NAME} \\
 && {galera_arbiter.GARBD} --version
RUN groupadd --system mysql \\
 && useradd --system --gid mysql --home-dir /nonexistent --shell /usr/sbin/nologin mysql \\
 && mkdir -p {tls.TLS_DIR}
CMD ["sleep", "infinity"]
"""


@dataclass(frozen=True)
class NodeImage:
    """The image of a set's release on an engine's architecture: the
    release, the platform key of its package, the package's checksum and
    the image's name."""

    version: str
    platform: str
    sha256: str
    tag: str

    @property
    def labels(self) -> dict:
        return {LABEL_IMAGE: "node", LABEL_SERVER_VERSION: self.version}

    @property
    def what(self) -> str:
        """What it holds, in words."""
        return f"the MariaDB {self.version} server package"

    def context(self, folder: str, log) -> str:
        """Its build context, the package fetched, as a tar file in a folder."""
        return _context(server_packages.fetch_package(self.version, self.platform, log=log), folder)


@dataclass(frozen=True)
class ArbiterImage(NodeImage):
    """The image of a Galera arbitrator's node: ``version`` is garbd's."""

    @property
    def labels(self) -> dict:
        return {LABEL_IMAGE: "garbd", LABEL_GARBD_VERSION: self.version}

    @property
    def what(self) -> str:
        return f"the garbd {self.version} package"

    def context(self, folder: str, log) -> str:
        package = server_packages.component_package_file(cat.GARBD, self.version, self.platform, log=log)
        return _context(package, folder, ARBITER_DOCKERFILE, _GARBD_PACKAGE_NAME)


def is_arbiter(tag) -> bool:
    """Whether an image's name is one of :func:`arbiter_image`."""
    return str(tag or "").partition(":")[0] == ARBITER_REPOSITORY


def arbiter_image(platform: str) -> Optional[ArbiterImage]:
    """The image of an arbitrator's node on a platform, named before
    anything is built; None where the package repository has no garbd for
    it."""
    package = server_packages.component_package(cat.GARBD, platform)
    if package is None:
        return None
    digest = _digest(ARBITER_DOCKERFILE, package.sha256)
    return ArbiterImage(package.version, platform, package.sha256,
                        f"{ARBITER_REPOSITORY}:{package.version}-{digest}")


def release_of(tag) -> Optional[str]:
    """The server release a node image's name (:func:`node_image`) holds;
    None for another image."""
    repository, _, version = str(tag or "").partition(":")
    return version.rsplit("-", 1)[0] if repository == REPOSITORY and "-" in version else None


def platform_of(architecture) -> str:
    """The platform key of the server packages for an engine's architecture.

    Args:
        architecture (str): What the engine's ``/info`` says, such as
            ``aarch64`` or ``x86_64``.

    Raises:
        DbaError: No server packages are built for it.
    """
    platform = PLATFORMS.get(vendor_lib.architecture(architecture))
    if platform is None:
        raise DbaError(f"The container engine runs on `{architecture}`, and MariaDB server packages for Linux are "
                       f"built for {' and '.join(PLATFORMS)} only. Use an engine on one of those.")
    return platform


def release(version: str, platform: str) -> str:
    """The release a set's version stands for on a platform: an exact
    version as it is, a series as its newest published release.

    Args:
        version (str): The set's ``version``: ``11.8`` or ``11.8.10``.
        platform (str): The platform key.

    Raises:
        DbaError: Nothing of the series is published for the platform.
    """
    major, minor, patch = server_packages.parse_version(version)
    if patch is not None:
        return f"{major}.{minor}.{patch}"
    series = f"{major}.{minor}"
    found = [r for r in server_packages.published_versions((platform,), latest=True) if r.startswith(series + ".")]
    if not found:
        raise DbaError(f"No MariaDB {series} server package is published for {platform}.")
    return found[-1]


def node_image(version: str, platform: str) -> NodeImage:
    """The image of a set's version on a platform, named before anything is
    fetched or built.

    Args:
        version (str): The set's ``version``: a series or an exact release.
        platform (str): The platform key, from :func:`platform_of`.

    Raises:
        DbaError: No package of the version is published for the platform.
    """
    package = server_packages.package_info(release(version, platform), platform)
    digest = _digest(DOCKERFILE, package["sha256"])
    return NodeImage(package["version"], platform, package["sha256"], f"{REPOSITORY}:{package['version']}-{digest}")


def _context(package_path: str, folder: str, dockerfile: str = DOCKERFILE, name: str = _PACKAGE_NAME) -> str:
    """The build context - the Dockerfile and a package - as a tar file in a
    folder; the package is not read into memory."""
    path = os.path.join(folder, "context.tar")
    with tarfile.open(path, "w") as archive:
        dockerfile = dockerfile.encode("utf-8")
        info = tarfile.TarInfo("Dockerfile")
        info.size, info.mode = len(dockerfile), 0o644
        archive.addfile(info, io.BytesIO(dockerfile))
        archive.add(package_path, arcname=name)
    return path


def _chunks(path: str):
    with open(path, "rb") as context_file:
        while True:
            block = context_file.read(_CHUNK)
            if not block:
                return
            yield block


def ensure(engine, image: NodeImage, log=None) -> bool:
    """Builds the image where the engine does not have it yet.

    Args:
        engine (EngineClient): The engine.
        image (NodeImage): The image, from :func:`node_image` or
            :func:`arbiter_image`.
        log: Called with each line worth reporting.

    Returns:
        bool: Whether it was built.

    Raises:
        DbaError: The package cannot be fetched or does not match its
            checksum, or the build failed.
    """
    if engine.image(image.tag) is not None:
        return False

    def say(line):
        if log is not None:
            log(line)

    with tempfile.TemporaryDirectory(prefix="dba-image-") as folder:
        context = image.context(folder, say)
        say(f"Building the image {image.tag} from {BASE_IMAGE} and {image.what}.")
        engine.build(_chunks(context), image.tag, labels=image.labels,
                     on_line=lambda line: say(line) if line.startswith("Step ") else None)
    return True


# The clients that run apart from the servers (provider.ToolClient), by tool:
# Debian's sysbench for the benchmark action (cluster/benchmark.py), which the
# server packages do not ship; the shell's own Linux package for the backup
# action's dump (cluster/backup.py), with the CA certificates S3 over HTTPS
# needs.
CLIENT_REPOSITORY = "mariadb-dba-client"
SYSBENCH_DOCKERFILE = f"""FROM {BASE_IMAGE}
RUN apt-get update \\
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends sysbench \\
 && rm -rf /var/lib/apt/lists/*
"""
_SHELL_PACKAGE_NAME = "mariadb-shell.tar.gz"
SHELL_HOME = "/opt/mariadb-shell"
SHELL_DOCKERFILE = f"""FROM {BASE_IMAGE}
RUN apt-get update \\
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates \\
 && rm -rf /var/lib/apt/lists/*
COPY {_SHELL_PACKAGE_NAME} /tmp/{_SHELL_PACKAGE_NAME}
RUN mkdir -p {SHELL_HOME} \\
 && tar -xzf /tmp/{_SHELL_PACKAGE_NAME} -C {SHELL_HOME} --strip-components=1 --no-same-owner \\
 && rm /tmp/{_SHELL_PACKAGE_NAME} \\
 && {SHELL_HOME}/bin/mariadb-shell --version
ENV PATH={SHELL_HOME}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/tmp LC_ALL=C.UTF-8
"""


def _digest(*parts: str) -> str:
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def _sysbench_recipe(engine, say) -> tuple:
    def build(make):
        make(engine_lib.single_file_tar("Dockerfile", SYSBENCH_DOCKERFILE.encode("utf-8"), 0o644))

    return f"{CLIENT_REPOSITORY}:sysbench-{_digest(SYSBENCH_DOCKERFILE)}", "Debian's sysbench", build


def _shell_recipe(engine, say) -> tuple:
    platform = platform_of((engine.info() or {}).get("Architecture"))
    package = server_packages.shell_package(platform)

    def build(make):
        path = server_packages.fetch_shell_package(package, platform, log=say)
        with tempfile.TemporaryDirectory(prefix="dba-image-") as folder:
            make(_chunks(_context(path, folder, SHELL_DOCKERFILE, _SHELL_PACKAGE_NAME)))

    return (f"{CLIENT_REPOSITORY}:shell-{package.version}-{_digest(SHELL_DOCKERFILE, package.name)}",
            f"MariaDB Shell {package.version}", build)


# What each client tool's image is built from: (tag, what, build(make)), the
# build fetching what it needs and handing ``make`` the build context.
_RECIPES = {provider_lib.TOOL_SYSBENCH: _sysbench_recipe, provider_lib.TOOL_SHELL: _shell_recipe}


def ensure_client(engine, tool: str, log=None) -> tuple:
    """Builds a client tool's image where the engine lacks it.

    Returns:
        tuple: The image's name - its tag a digest of what it is built from,
        for the shell also its release - and whether it was built.

    Raises:
        DbaError: The tool is unknown, the shell's package cannot be fetched
            or does not match its checksum, or the build failed.
    """
    def say(line):
        if log is not None:
            log(line)

    if tool not in _RECIPES:
        raise DbaError(f"There is no client image of `{tool}`.")
    tag, what, build = _RECIPES[tool](engine, say)
    if engine.image(tag) is not None:
        return tag, False
    say(f"Building the image {tag} from {BASE_IMAGE} and {what}.")
    build(lambda context: engine.build(context, tag, labels={LABEL_IMAGE: f"client-{tool}"},
                                       on_line=lambda line: say(line) if line.startswith("Step ") else None))
    return tag, True
