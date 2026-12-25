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

"""Tests for the preflight of a container engine and the node image, against
the engine of :mod:`..fake_docker` and server packages that need no network."""

# cSpell:ignore mysqlsh MariaDB colima

import io
import tarfile

import pytest

from dba_plugin.dba_core.lib.container import images, preflight
from dba_plugin.dba_core.lib.container.engine import Endpoint, EngineClient
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.tests.fake_docker import FAKE_SOCKET, docker, packages  # noqa: F401 - fixtures


def client() -> EngineClient:
    return EngineClient(Endpoint(f"unix://{FAKE_SOCKET}", "default"))


# --- Preflight ------------------------------------------------------------------------------


def test_an_engine_able_to_host_the_nodes_has_no_problems(docker):
    found = preflight.check(client(), server_nodes=3, other_nodes=1)
    assert (found.architecture, found.platform, found.problems) == ("aarch64", "linux-arm64", [])


def test_windows_containers_are_a_problem_with_its_fix(docker):
    docker.os_type = "windows"
    [problem] = preflight.check(client(), server_nodes=1).problems
    assert problem["what"] == "container_engine" and "Switch it to Linux containers" in problem["message"]


def test_an_architecture_without_server_packages_is_a_problem(docker):
    docker.architecture = "s390x"
    [problem] = preflight.check(client(), server_nodes=1).problems
    assert "runs on `s390x`" in problem["message"] and "x86_64 and arm64" in problem["message"]


def test_too_little_memory_is_a_problem_with_its_fix(docker):
    docker.memory = 1024 * preflight.MIB
    [problem] = preflight.check(client(), server_nodes=3, other_nodes=1).problems
    assert "has 1024 MiB of memory, and the 4 nodes need about 1920 MiB" in problem["message"]
    assert "colima start --memory" in problem["message"]


def test_a_host_port_another_container_publishes_is_a_problem(docker):
    docker.add_container("keycloak", ports={8080: 13306})
    mine = docker.add_container("shop-local-db-1", ports={3306: 13307})
    problems = preflight.check(client(), server_nodes=2, ports={13306: "`mariadb` of shop-local-db-1",
                                                                13307: "`mariadb` of shop-local-db-2"},
                               own={mine["Id"]}).problems
    assert [p["message"] for p in problems] == [
        "The host port 13306, for `mariadb` of shop-local-db-1, is published by the container `keycloak` already. "
        "Choose another port in the target's `publish`, or stop that container."]


# --- The node image -------------------------------------------------------------------------


def test_the_node_image_is_named_by_its_release_and_what_it_is_built_from(packages):
    image = images.node_image("11.8", "linux-arm64")
    assert image.version == "11.8.10" and image.tag.startswith("mariadb-dba-node:11.8.10-")
    assert images.node_image("11.8.10", "linux-arm64") == image, "a series is its newest release"
    assert images.node_image("11.8", "linux-x64").tag != image.tag, "each architecture has its own"
    assert image.labels == {"dba_image": "node", "dba_server_version": "11.8.10"}
    with pytest.raises(DbaError, match="No MariaDB 10.6 server package is published for linux-arm64"):
        images.node_image("10.6", "linux-arm64")


def test_the_engines_architecture_picks_the_package():
    assert images.platform_of("aarch64") == "linux-arm64" and images.platform_of("x86_64") == "linux-x64"
    with pytest.raises(DbaError, match="built for x86_64 and arm64 only"):
        images.platform_of("riscv64")


def test_the_image_is_built_once_from_the_checked_package(docker, packages):
    image = images.node_image("11.8", "linux-arm64")
    lines = []
    assert images.ensure(client(), image, log=lines.append) is True
    assert packages == [("11.8.10", "linux-arm64")]
    [build] = docker.builds
    assert build["params"]["t"] == image.tag
    with tarfile.open(fileobj=io.BytesIO(build["context"])) as context:
        assert sorted(context.getnames()) == ["Dockerfile", "mariadb-server.tar"]
        dockerfile = context.extractfile("Dockerfile").read().decode()
        assert context.extractfile("mariadb-server.tar").read() == b"the server package"
    assert dockerfile.startswith("FROM debian:13-slim\n")
    assert "socat iproute2 rsync openssl procps" in dockerfile and "/opt/mariadb/bin/mariadbd --version" in dockerfile
    assert "Step 1/6 : FROM debian:13-slim" in lines

    assert images.ensure(client(), image) is False, "an image the engine has is used again"
    assert len(docker.builds) == 1 and len(packages) == 1
