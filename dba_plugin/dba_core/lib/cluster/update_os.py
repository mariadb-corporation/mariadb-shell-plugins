# Copyright (c) 2027, MariaDB plc.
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


"""The update_os action (contract 7.1): what installed security updates still
need to be used - a server or service started again, or its node - done one
node at a time.

What is due is what the nodes say (:func:`.os_updates.read`); a node with
nothing due is left alone. A set's members are taken as an upgrade takes
them, by the kind's ``upgrade_set`` hook: the readers first, then the writes
moved, then the old writer, each back in the set before the next. Then come
the other nodes, an arbitrator only while the set keeps its majority without
it, and last those the others depend on: the one hosting ``monitoring``, which
holds the deployment's lock, and the gateway of a private network.

A member's server is stopped cleanly before its node reboots, and stays down
until the node is back: :class:`Members` starts it then.

The management node, running this itself, cannot wait for its own reboot. It
leaves that step to its service's next start (:mod:`.manager_service`).
"""

# cSpell:ignore MariaDB garbd

import time
from typing import Callable, NamedTuple, Optional

from dba_plugin.dba_core.lib import os_updates, vendor as vendor_lib
from dba_plugin.dba_core.lib.access.ssh import WORK_DIR, unit_name
from dba_plugin.dba_core.lib.cluster import commands, engine as engine_lib, management, server, workbench
from dba_plugin.dba_core.lib.general import DbaError, as_dict, quoted
from dba_plugin.dba_core.lib.topology import catalogue as cat

REBOOT_SECONDS = 600
"""How long a node may take to answer again, and then its components to run."""
_POLL_SECONDS = 3
# On a node while this has its server stopped: a server that is down without it was stopped by someone, or failed.
_TAKEN_OUT = f"{WORK_DIR}/update-os-stopped"

# Which boot this is: of a VM, and of a container, which has its host's boot id, by when its first process started.
_BOOT = ["sh", "-c", "cat /proc/sys/kernel/random/boot_id; cut -d ' ' -f 22 /proc/1/stat"]


def _later(seconds: int, *argv) -> list:
    """What has systemd run a command in some seconds, so that the call that says so still ends."""
    return ["systemd-run", "--quiet", "--collect", f"--on-active={seconds}", "--timer-property=AccuracySec=100ms",
            *argv]


class NothingDue(DbaError):
    """No node has anything to use yet."""


class Due(NamedTuple):
    """What is due on the nodes: ``found``, by node name, as
    :func:`.os_updates.read` answers it; the names of the ``silent`` ones,
    which do not answer; of the members ``stopped``, whose server an earlier
    run took down and did not start again; and of those ``down`` otherwise."""

    found: dict
    silent: list
    stopped: set
    down: set

    def taken(self, name: str) -> bool:
        """Whether a member's server is stopped for it."""
        entry = self.found.get(name)
        return entry is not None and (entry["reboot"] or cat.MARIADB in entry["restart"])


def read(nodes, wanted: list) -> Due:
    """What is due on the nodes ``wanted``, read side by side."""
    due = Due({}, [], set(), set())

    def one(node):
        access, name = nodes.access(node), node["name"]
        try:
            access.connect()
            if cat.MARIADB in node["components"] and access.service(cat.MARIADB, "status") != "running":
                (due.stopped if access.run(["test", "-e", _TAKEN_OUT], timeout=30, as_root=True).ok else due.down).add(name)
        except DbaError:
            due.silent.append(name)
            return
        entry = os_updates.read(access)
        if entry and (entry["restart"] or entry["reboot"]):
            due.found[name] = entry

    vendor_lib.parallel(*[lambda node=node: one(node) for node in wanted])
    return due


def _wait(done: Callable[[], bool], sleep) -> bool:
    """Waits until ``done()``; whether it was within :data:`REBOOT_SECONDS`."""
    deadline = time.monotonic() + REBOOT_SECONDS
    while not done():
        if time.monotonic() >= deadline:
            return False
        sleep(_POLL_SECONDS)
    return True


def boot(access) -> str:
    """Which boot of a node this is."""
    answer = access.run(_BOOT, timeout=30)
    if not answer.ok:
        raise DbaError(f"`{access.node['name']}` does not say when it was started.")
    return answer.stdout.decode("utf-8", "replace")


def reboot(access, task) -> bool:
    """Reboots a node and waits until it answers again.

    Raises:
        DbaError: It did not within :data:`REBOOT_SECONDS`.
    """
    before = boot(access)
    workbench.run(access, _later(1, "systemctl", "reboot"), "The reboot", 60)

    def back():
        access.close()   # its connection, and that of a gateway on the way, ended with the boot before
        try:
            return boot(access) != before
        except DbaError:
            return False   # down, or not letting anyone in yet

    task.sleep(_POLL_SECONDS)
    if not _wait(back, task.sleep):
        raise DbaError(f"`{access.node['name']}` did not come back within {REBOOT_SECONDS // 60} minutes of its "
                       "reboot.")
    return True


def _let_finish(stages, access) -> None:
    """Waits until a node that is about to reboot has installed what its
    daily run is at: a reboot would cut ``dpkg`` off halfway.

    Raises:
        DbaError: It did not within :data:`REBOOT_SECONDS`; nothing was done to the node.
    """
    if not os_updates.installing(access):
        return
    name = access.node["name"]

    def finished():
        if not _wait(lambda: not os_updates.installing(access), stages.task.sleep):
            raise DbaError(f"`{name}` still installs its security updates, so it was not rebooted: run `update_os` "
                           "again once it is done.")
        return True

    stages.run(f"Wait until {name} has installed its security updates", finished)


def running(access) -> list:
    """What runs of the components a node hosts, but for a database server,
    which starts when its set's turn says."""
    return [c for c in access.node.get("components") or []
            if c != cat.MARIADB and engine_lib.component_state(access, c) == "running"]


def wait_components(access, wanted: list, sleep) -> bool:
    """Waits until the components ``wanted`` of a node run again.

    Raises:
        DbaError: Something did not within :data:`REBOOT_SECONDS`.
    """
    down = list(wanted)

    def up():
        down[:] = [c for c in down if engine_lib.component_state(access, c) != "running"]
        return not down

    if not _wait(up, sleep):
        raise DbaError(f"{quoted(down)} of `{access.node['name']}` does not run after the node was rebooted.")
    return True


class Members:
    """A set's members as the ``upgrade_set`` hook takes them, in place of an
    :class:`.upgrade.Upgrade`: ``stopped`` are those whose server an
    earlier run left down."""

    def __init__(self, due: Due, stopped: set):
        self.due, self.stopped = due, stopped

    def pending(self, name: str) -> bool:
        return name in self.stopped or self.due.taken(name)

    def member(self, stages, access, start: Callable[[], None]) -> None:
        name = access.node["name"]
        entry = self.due.found.pop(name) if self.due.taken(name) else None
        if entry and entry["reboot"]:
            _let_finish(stages, access)   # while its server still runs
        workbench.run(access, ["touch", _TAKEN_OUT], "Noting that the server is taken down", 30)
        stages.run(f"Stop mariadb on {name}", lambda: server.stop(access))
        if entry and entry["reboot"]:
            stages.run(f"Reboot {name}", lambda: reboot(access, stages.task))
        start()
        workbench.run(access, ["rm", "-f", _TAKEN_OUT], "Noting that the server is back", 30)
        self.stopped.discard(name)
        rest = [service for service in entry["restart"] if service != cat.MARIADB] if entry else []
        if rest and not entry["reboot"]:
            self.due.found[name] = {**entry, "restart": rest}   # its other services, for their turn


def _take_node(stages, access, entry: dict) -> None:
    """Reboots a node that hosts no database server, or starts its services again."""
    name = access.node["name"]
    if entry["reboot"]:
        _let_finish(stages, access)
        wanted = running(access)   # one that somebody stopped stays so
        stages.run(f"Reboot {name}", lambda: reboot(access, stages.task))
        stages.run(f"Wait until what {name} hosts runs", lambda: wait_components(access, wanted, stages.task.sleep))
        return
    for service in entry["restart"]:
        stages.run(f"Restart {service} on {name}", lambda service=service: server.restart(access, service))


class Plan(NamedTuple):
    """What a run does: the sets with members to take, each with its
    :class:`Members`; then the ``nodes`` with something due, in order, as far
    as it still is once the sets are done; and the ``own`` node, which runs
    this and is left for last. ``left`` are sets left as they are: a server
    of theirs is down, which taking the set's members would start."""

    sets: dict
    nodes: list
    own: Optional[dict]
    due: Due
    left: list

    def text(self) -> str:
        """What it does, for the one who is asked."""
        due = self.due.found
        reboots = sorted(name for name, entry in due.items() if entry["reboot"])
        restarts = sorted(f"{name}/{service}" for name, entry in due.items() if not entry["reboot"]
                          for service in entry["restart"])
        stopped = sorted(name for members in self.sets.values() for name in members.stopped if name not in due)
        return ", ".join(f"{what} {quoted(names)}" for what, names in (
            ("reboots", reboots), ("restarts", restarts), ("starts the server of", stopped)) if names)


def plan(names: list, sets: dict, nodes, *, whole: bool, own: Optional[str] = None) -> Plan:
    """What the action does on the sets named, and with ``whole`` on every
    other node; ``own`` names the node that runs it.

    Raises:
        NothingDue: Nothing is due.
        DbaError: A set cannot be taken now.
    """
    wanted = nodes.nodes if whole else [node for name in names for node in nodes.set_nodes(name)]
    due, taken, left = read(nodes, wanted), {}, []
    for name in names:
        members = {member["name"] for member in nodes.members(name)}
        found = Members(due, due.stopped & members)
        if not any(map(found.pending, members)):
            continue
        if due.down & members:
            left.append(f"`{name}` was left as it is, since the server of {quoted(sorted(due.down & members))} is down: "
                        "start it and run `update_os` again.")
            for member in filter(due.taken, members):
                del due.found[member]
        else:
            taken[name] = found
    # the own node is special only where this service ends with the step
    entry = due.found.get(own)
    mine = nodes.node(own) if entry and (entry["reboot"] or management.SERVICE in entry["restart"]) else None
    if mine and cat.MARIADB in mine["components"] and entry["reboot"]:
        raise DbaError(f"`{own}` runs this and hosts a database server, which would not be started again after its "
                       "reboot: run `update_os` where the project file is kept.")
    gateways = {as_dict(node.get("labels")).get(vendor_lib.GATEWAY_LABEL) for node in nodes.nodes}
    others = sorted((node for node in wanted if node["name"] in due.found and node is not mine), key=lambda node: (
        node["name"] in gateways, cat.MONITORING in node["components"], cat.MARIADB not in node["components"]))
    if not (taken or others or mine):
        if left:
            raise DbaError(" ".join(left))
        raise NothingDue("No installed update needs a restart or a reboot."
                         + (f" {quoted(sorted(due.silent))} does not answer." if due.silent else ""))
    commands.check_sets("restart", list(taken), sets, nodes)
    return Plan(taken, others, mine, due, left)


def run(stages, found: Plan, sets: dict, nodes) -> list:
    """Carries a plan out, but for the own node, which it only makes sure may
    go; answers what is worth a summary.

    Raises:
        DbaError: A node did not come back, or may not leave its set now:
            the nodes after it are as they were. Run again, it goes on.
    """
    notes = []
    for name, members in found.sets.items():
        spec = as_dict(sets[name])
        notes.append(commands.hook(spec.get("kind"), commands.HOOK_UPGRADE_SET)(stages, name, spec, nodes, members))

    def take(node, entry, take_out):
        """Takes a node out by ``take_out()``, one with an arbitrator only while its set can do without that vote."""
        arbiter = commands.hook(as_dict(sets.get(node.get("set"))).get("kind"), commands.HOOK_ARBITER)
        if arbiter is not None and cat.GARBD in node["components"] and (entry["reboot"] or cat.GARBD in entry["restart"]):
            arbiter(stages, node["set"], node, nodes, take_out)
        else:
            take_out()

    for node in found.nodes:
        entry = found.due.found.get(node["name"])
        if entry is not None:   # else a member, done with its set
            take(node, entry, lambda node=node, entry=entry: _take_node(stages, nodes.access(node), entry))
    if found.own is not None:
        entry = found.due.found[found.own["name"]]
        if entry["reboot"]:
            _let_finish(stages, nodes.access(found.own))
        take(found.own, entry, lambda: None)   # refused here; leave() restarts it
    if found.due.silent:
        notes.append(f"{quoted(sorted(found.due.silent))} does not answer and was left as it is.")
    return [note for note in [*notes, *found.left] if note]


def leave(access, entry: dict, seconds: int = 10) -> None:
    """Has the own node reboot, or its services start again, in some
    seconds: this service ends with that.

    Raises:
        DbaError: It could not be told to.
    """
    what = ["systemctl", "reboot"] if entry["reboot"] else [
        "systemctl", "restart", *map(unit_name, entry["restart"])]
    workbench.run(access, _later(seconds, *what), "The restart", 60)


def returned(access, wanted: list) -> None:
    """Checks the own node after :func:`leave`: the components ``wanted`` run, and nothing is due.

    Raises:
        DbaError: Something does not run, or is still due.
    """
    wait_components(access, wanted, time.sleep)
    entry = os_updates.read(access)
    if entry and (entry["reboot"] or entry["restart"]):
        raise DbaError(f"`{access.node['name']}` still needs a restart or a reboot.")
