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

"""A Galera set's arbitrator, ``garbd`` (contract 6.1, analysis 16.2): a
vote in the quorum that keeps no data, on a node of its own.

It runs as the node's ``garbd`` service: the program of its own package
(:data:`GARBD`), joining the set's cluster by the members'
addresses under the set's cluster name, with the set's TLS. It has no state,
so deploy only defines its service and starts it once the set has a primary
component (an arbitrator cannot form one), and restarts it where its
command or its certificate changed - marked (:data:`.server.RESTART_MARKS`) when
the change is made, and done once the set keeps a majority without its
vote, so that neither a failed deploy nor a refused restart loses it. A node
without the program leaves it out, as a ``not_applied`` entry: the set then counts on
its database members' votes alone.
"""

# cSpell:ignore garbd gcomm

from typing import Callable, Optional

from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.cluster import galera_config, server, tls as tls_lib
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import catalogue as cat

# Where its package is on a node: unpacked there in the arbitrator's image, a
# link to its folder on a VM (vm_install.ensure_garbd).
GARBD_HOME = "/opt/garbd"
GARBD = f"{GARBD_HOME}/bin/garbd"


def command(cluster_name: str, addresses: list, name: str, address: str, tls: str) -> list:
    """The arbitrator's service command.

    Args:
        cluster_name (str): The set's ``wsrep_cluster_name``.
        addresses (list): The addresses of the set's members, arbitrators
            included (:func:`.galera_config.cluster_address`).
        name (str): The arbitrator's node.
        address (str): Its private address.
        tls (str): The set's TLS setting.
    """
    return [GARBD, "--address", galera_config.cluster_address(addresses), "--group", cluster_name, "--name", name,
            "--options", galera_config.arbiter_options(address, tls, tls_lib.FILES)]


def _missing(set_name: str, name: str) -> dict:
    return {"what": "component", "name": f"{name}/{cat.GARBD}", "message": (
        f"`{name}` has no `garbd`, and the package repository has none for it, so the arbitrator of `{set_name}` does "
        "not run: the set counts on its database members' votes alone. Add the package with the action "
        "`add_packages`, then deploy again.")}


def installed(access) -> bool:
    """Whether the node has the arbitrator's program."""
    return access.run(["test", "-x", GARBD]).ok


def _available(access) -> bool:
    """Whether the package repository has the program for the node."""
    from dba_plugin.dba_core.lib import server_packages, vm_install

    return server_packages.has_component_package(cat.GARBD, vm_install.node_platform(access))


def takes_part(arbiters: list, nodes, created=None) -> bool:
    """Whether an arbitrator of the set has its program, so that a
    running member restarts to load what the status sees it by; False where
    that cannot be read now.

    Args:
        arbiters (list): The set's nodes hosting ``garbd``.
        nodes (Nodes): The deployment's nodes.
        created (list): For a plan, the arbitrators' nodes still to be made:
            a program the package repository has counts then too, as deploy
            installs it.
    """
    from dba_plugin.dba_core.lib import server_packages

    try:
        return (any(installed(access) or (created is not None and _available(access))
                    for access in map(nodes.access, arbiters))
                or bool(created) and any(server_packages.has_component_package(cat.GARBD, platform)
                                         for platform in server_packages.LINUX_PLATFORMS))
    except DbaError:
        return False


def deploy(stages, set_name: str, arbiters: list, nodes, commands: dict,
           refusal: Callable[[dict], Optional[str]],
           rejoined: Optional[Callable[[dict], bool]] = None,
           joined: Optional[Callable[[], bool]] = None) -> list:
    """Sets up and starts the arbitrators, once the set has a primary
    component; answers the ``not_applied`` entries of those whose node has
    no ``garbd``.

    Args:
        arbiters (list): The set's nodes hosting ``garbd``.
        nodes (Nodes): The deployment's nodes.
        commands (dict): Each arbitrator's :func:`command`, by node name.
        refusal: ``refusal(node)`` -> why a running one is not restarted now.
        rejoined: ``rejoined(node)`` waits for its vote after a restart.
        joined: ``joined()`` waits for the vote of one just started, and
            answers whether the set counts it.
    """
    not_applied = []
    for node in arbiters:
        access, name = nodes.access(node), node["name"]
        if not installed(access):
            not_applied.append(_missing(set_name, name))
            continue
        argv = commands[name]
        stages.run(f"Define the arbitrator of {name}",
                   lambda access=access, argv=argv: server.define(access, cat.GARBD, argv))
        started = stages.run(f"Start the arbitrator of {name}",
                             lambda access=access: server.start(access, cat.GARBD))
        if started:
            if joined is not None and not stages.run(f"Wait until the set counts the vote of the arbitrator of {name}",
                                                     joined):
                not_applied.append({"what": "component", "name": f"{name}/{cat.GARBD}", "message": (
                    f"The arbitrator of `{name}` was started, but `{set_name}` does not count its vote. "
                    f"{server.log_tail(access, cat.GARBD)}").strip()})
            continue
        stages.run(f"Have the arbitrator of {name} start with its node",   # set up before they started at boot
                   lambda access=access: access.start_at_boot(cat.GARBD))
        if not server.restart_pending(access, cat.GARBD):
            continue
        refused = refusal(node)
        if refused is not None:
            not_applied.append({"what": "component", "name": f"{name}/{cat.GARBD}", "message": (
                f"The arbitrator of `{name}` goes on with its older command or certificate: {refused} A later "
                "deploy restarts it.")})
            continue
        stages.run(f"Restart the arbitrator of {name} with its new command or certificate",
                   lambda access=access: server.restart(access, cat.GARBD))
        if rejoined is not None:
            stages.run(f"Wait until the set counts the vote of the arbitrator of {name} again",
                       lambda node=node: rejoined(node))
    return not_applied


def start(stages, arbiters: list, nodes) -> None:
    """Starts the arbitrators that deploy set up and that do not run - after
    a start or a recovery of their set, whose primary component they lost."""
    for node in arbiters:
        access, name = nodes.access(node), node["name"]
        try:
            state = access.service(cat.GARBD, "status")
        except (NodeUnreachable, NodeTimeout):
            continue   # the set runs without its vote; a later start or deploy starts it
        if state in ("stopped", "failed"):
            stages.run(f"Start the arbitrator of {name}", lambda access=access: server.start(access, cat.GARBD))


def reload(access) -> bool:
    """A running arbitrator takes its new TLS files (``tls.ensure``'s
    reload): it reads them at its start only, so it is marked for the
    restart :func:`deploy` does once the set keeps a majority without it."""
    if access.service(cat.GARBD, "status") != "running":
        return False   # its next start takes them
    server.mark_restart(access, True, cat.GARBD)
    return True


def plan(set_name: str, arbiters: list, nodes, new: list) -> tuple:
    """What deploy would do on the arbitrators: ``install`` for a new one or
    one not set up, ``configure`` for one that does not run; a
    ``not_applied`` entry where neither its node nor the package repository
    has the program."""
    from dba_plugin.dba_core.lib.cluster import engine as engine_lib

    changes = [engine_lib.change("install", f"{n['name']}/{cat.GARBD}", set_name,
                                 "A new arbitrator: deploy starts it, and it gives the set a vote.") for n in new]
    replaced = {n["name"] for n in new}
    not_applied = []
    for node in arbiters:
        name = node["name"]
        if name in replaced:
            continue
        access = nodes.access(node)
        try:
            if not installed(access):
                if _available(access):
                    changes.append(engine_lib.change("install", f"{name}/{cat.GARBD}", set_name,
                                                     "Its arbitrator is not installed yet."))
                else:
                    not_applied.append(_missing(set_name, name))
                continue
            state = access.service(cat.GARBD, "status")
        except (NodeUnreachable, NodeTimeout):
            changes.append(engine_lib.change("configure", f"{name}/{cat.GARBD}", set_name,
                                             f"{name} does not answer; deploy starts its arbitrator once it does."))
            continue
        except DbaError:
            state = "unknown"
        if state == "missing":
            changes.append(engine_lib.change("install", f"{name}/{cat.GARBD}", set_name,
                                             "Its arbitrator is not set up yet."))
        elif state != "running":
            changes.append(engine_lib.change("configure", f"{name}/{cat.GARBD}", set_name,
                                             f"Its arbitrator is {state}: deploy starts it."))
        elif server.restart_pending(access, cat.GARBD):
            changes.append(engine_lib.change("configure", f"{name}/{cat.GARBD}", set_name,
                                             "Its arbitrator runs an older command or certificate: deploy restarts "
                                             "it while the set keeps a majority without its vote."))
        elif not access.starts_at_boot(cat.GARBD):
            changes.append(engine_lib.change("configure", f"{name}/{cat.GARBD}", set_name, engine_lib.NOT_AT_BOOT))
    return changes, not_applied

