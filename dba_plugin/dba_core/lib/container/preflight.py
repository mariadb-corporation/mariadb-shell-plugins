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

"""Whether a container engine can host a deployment
(topology-manager-analysis.md, section 6.2).

Read from the engine's ``/_ping`` and ``/info``: that it answers, that it
runs Linux containers, its architecture (which server package its nodes
get), its memory against what the nodes need, and whether the host ports
the target publishes are free of other containers. Each problem names its
cause and its fix; the plan reports them as ``blocked``.
"""

# cSpell:ignore mysqlsh MariaDB colima podman

import socket
import urllib.parse
from dataclasses import dataclass, field
from typing import Optional

from dba_plugin.dba_core.lib.container import images
from dba_plugin.dba_core.lib.general import DbaError

MIB = 1024 * 1024
# What a node needs, roughly, by whether it hosts a database server: the
# server with its buffers and a state transfer, or an idle node container
# and lighter components.
SERVER_NODE_MEMORY = 512 * MIB
OTHER_NODE_MEMORY = 128 * MIB
# What monitoring takes besides: Prometheus, Grafana and a collector on the
# management node, a collector and the exporters on a node with the agent.
MONITORING_MEMORY = 384 * MIB
AGENT_MEMORY = 64 * MIB
# What the engine's own processes keep.
ENGINE_RESERVE = 256 * MIB

MEMORY_HINT = ("Give the engine more memory (colima: `colima start --memory 8`; Docker Desktop: Settings > "
               "Resources > Memory; Podman: `podman machine set --memory 8192`), or fewer nodes with the "
               "target's `groups.<group>.count`.")


@dataclass(frozen=True)
class Engine:
    """What preflight read of the engine, and the problems it found, each
    ``{what, message}`` as a plan's ``blocked`` lists them."""

    architecture: Optional[str]
    platform: Optional[str]
    memory: Optional[int]
    problems: list = field(default_factory=list)


_LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")


def is_local(endpoint) -> bool:
    """Whether an engine runs on this machine - over a Unix socket, a named
    pipe or a loopback address - so that what it publishes on 127.0.0.1
    meets this machine's own programs there."""
    if endpoint.scheme in ("unix", "npipe"):
        return True
    host = urllib.parse.urlsplit(endpoint.url).hostname or ""
    return host in _LOOPBACK


def host_port_held(port: int) -> bool:
    """Whether a program on this machine listens on, or holds, a port of
    127.0.0.1: one that answers there, or one the port cannot be bound for."""
    with socket.socket() as probe:
        probe.settimeout(0.5)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            return True
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def _problem(message: str) -> dict:
    return {"what": "container_engine", "message": message}


def check(engine, *, server_nodes: int = 0, other_nodes: int = 0, ports=None, own=None,
          monitoring_nodes: int = 0, agent_nodes: int = 0) -> Engine:
    """Checks that an engine can host a deployment.

    Args:
        engine (EngineClient): The engine.
        server_nodes (int): How many nodes host a database server.
        other_nodes (int): How many host other components only.
        ports (dict): The host ports to publish, each with what it is for:
            ``{13306: "`mariadb` of shop-local-db-1"}``.
        own (set): The ids of the deployment's own containers, whose ports
            are no conflict.
        monitoring_nodes (int): How many of the nodes host ``monitoring``.
        agent_nodes (int): How many host the ``agent``.

    Returns:
        Engine: What was read, and the problems.

    Raises:
        EngineUnreachable: The engine does not answer; the message says how
            to start it or name it.
    """
    ping = engine.ping()
    problems = []
    if (ping.get("os_type") or "linux").lower() != "linux":
        problems.append(_problem(
            f"The container engine at {engine.endpoint.url} runs {ping['os_type']} containers, and the nodes are "
            "Linux containers. Switch it to Linux containers (Docker Desktop: its menu > Switch to Linux "
            "containers)."))
        return Engine(None, None, None, problems)

    info = engine.info() or {}
    architecture = info.get("Architecture")
    try:
        platform = images.platform_of(architecture)
    except DbaError as e:
        platform = None
        problems.append(_problem(str(e)))

    memory = info.get("MemTotal")
    need = (server_nodes * SERVER_NODE_MEMORY + other_nodes * OTHER_NODE_MEMORY
            + monitoring_nodes * MONITORING_MEMORY + agent_nodes * AGENT_MEMORY)
    if isinstance(memory, int) and memory and need and memory - ENGINE_RESERVE < need:
        problems.append(_problem(
            f"The container engine has {memory // MIB} MiB of memory, and the {server_nodes + other_nodes} nodes "
            f"need about {(need + ENGINE_RESERVE) // MIB} MiB. {MEMORY_HINT}"))

    if ports:
        problems += _port_conflicts(engine, ports, own or set())
    return Engine(architecture, platform, memory if isinstance(memory, int) else None, problems)


def _port_conflicts(engine, ports: dict, own: set) -> list:
    """The host ports to publish that another container publishes already."""
    taken = {}
    for container in engine.containers():
        if container.get("Id") in own:
            continue
        name = ((container.get("Names") or ["?"])[0]).lstrip("/")
        for port in container.get("Ports") or ():
            if port.get("PublicPort"):
                taken[int(port["PublicPort"])] = name
    return [_problem(f"The host port {port}, for {what}, is published by the container `{taken[port]}` already. "
                     "Choose another port in the target's `publish`, or stop that container.")
            for port, what in sorted(ports.items()) if port in taken]
