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

It runs as the node's ``garbd`` service: the arbitrator of the server
package (:data:`GARBD`), joining the set's cluster by the members'
addresses under the set's cluster name, with the set's TLS. It has no state,
so deploy only defines its service and starts it once the set has a primary
component (an arbitrator cannot form one), and restarts it where its
command or its certificate changed - marked (:data:`RESTART_PENDING`) when
the change is made, and done once the set keeps a majority without its
vote, so that neither a failed deploy nor a refused restart loses it. A server package without the
arbitrator leaves it out, as a ``not_applied`` entry: the set then counts on
its database members' votes alone.
"""

# cSpell:ignore garbd gcomm

from typing import Callable, Optional

from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.cluster import galera_config, server, tls as tls_lib
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import catalogue as cat

GARBD = f"{server.SERVER_HOME}/bin/garbd"
# "pending" while a running arbitrator goes on with an older command or
# certificate: in the TLS folder, which a container node keeps in its TLS
# volume, so that the arbitrator's own container sees the same files.
RESTART_PENDING = f"{tls_lib.BASE_DIR}/garbd.restart"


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
        f"The server package on `{name}` has no `garbd`, so the arbitrator of `{set_name}` does not run: the set "
        "counts on its database members' votes alone. A later server package brings it.")}


def shipped(access) -> bool:
    """Whether the node's server package has the arbitrator."""
    return access.run(["test", "-x", GARBD]).ok


def restart_pending(access) -> bool:
    """Whether the arbitrator is marked to restart."""
    return access.run(["test", "-s", RESTART_PENDING]).ok


def mark_restart(access) -> bool:
    """Marks a running arbitrator to restart; False where it does not run
    (its next start takes the change)."""
    if access.service(cat.GARBD, "status") != "running":
        return False
    result = access.run(["sh", "-c", f"mkdir -p {tls_lib.BASE_DIR} && echo pending > {RESTART_PENDING}"],
                        as_root=True)
    if not result.ok:
        raise DbaError(f"The arbitrator of `{access.node['name']}` could not be marked to restart: "
                       + server.tail(result.stderr or result.stdout))
    return True


def _clear(access) -> None:
    access.run(["rm", "-f", RESTART_PENDING], as_root=True)


def _start(access) -> bool:
    """Starts the arbitrator where it does not run: it takes its command and
    certificate as they are now, so its mark comes off."""
    if not server.start(access, cat.GARBD):
        return False
    _clear(access)
    return True


def deploy(stages, set_name: str, arbiters: list, nodes, commands: dict,
           refusal: Callable[[dict], Optional[str]]) -> list:
    """Sets up and starts the arbitrators, once the set has a primary
    component; answers the ``not_applied`` entries of those whose server
    package has none.

    Args:
        arbiters (list): The set's nodes hosting ``garbd``.
        nodes (Nodes): The deployment's nodes.
        commands (dict): Each arbitrator's :func:`command`, by node name.
    """
    not_applied = []
    for node in arbiters:
        access, name = nodes.access(node), node["name"]
        if not shipped(access):
            not_applied.append(_missing(set_name, name))
            continue
        argv = commands[name]

        def define(access=access, argv=argv) -> bool:
            if not access.define_service(cat.GARBD, argv, user=server.SERVER_USER):
                return False
            mark_restart(access)
            return True

        stages.run(f"Define the arbitrator of {name}", define)
        if stages.run(f"Start the arbitrator of {name}", lambda access=access: _start(access)) \
                or not restart_pending(access):
            continue
        refused = refusal(node)
        if refused is not None:
            not_applied.append({"what": "component", "name": f"{name}/{cat.GARBD}", "message": (
                f"The arbitrator of `{name}` goes on with its older command or certificate: {refused} A later "
                "deploy restarts it.")})
            continue

        def restart(access=access) -> bool:
            server.restart(access, cat.GARBD)
            _clear(access)
            return True

        stages.run(f"Restart the arbitrator of {name} with its new command or certificate", restart)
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
            stages.run(f"Start the arbitrator of {name}", lambda access=access: _start(access))


def reload(access) -> bool:
    """A running arbitrator takes its new TLS files (``tls.ensure``'s
    reload): it reads them at its start only, so it is marked for the
    restart :func:`deploy` does once the set keeps a majority without it."""
    return mark_restart(access)


def plan(set_name: str, arbiters: list, nodes, new: list) -> tuple:
    """What deploy would do on the arbitrators: ``install`` for a new one or
    one not set up, ``configure`` for one that does not run; a
    ``not_applied`` entry where the server package has none."""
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
            if not shipped(access):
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
        elif restart_pending(access):
            changes.append(engine_lib.change("configure", f"{name}/{cat.GARBD}", set_name,
                                             "Its arbitrator runs an older command or certificate: deploy restarts "
                                             "it while the set keeps a majority without its vote."))
    return changes, not_applied

