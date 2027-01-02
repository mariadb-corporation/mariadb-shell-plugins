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

"""The upgrade action (contract 7.1, analysis 11): a set's members moved to
a newer release of the set's series, one at a time, so that the set keeps
taking writes.

The file decides the release (user decision 2026-12-27): an exact
``version`` is the release; a series stands for its newest published
release, and the action's ``version`` option may pick an older one of it.
The action never writes the file: another series, or another pinned
release, is an edit of the file first. Only releases of the series the
members run are taken in this version; a server is never downgraded.

What a member's server runs from is the provisioner's
(:class:`~dba_plugin.dba_core.lib.provider.ServerInstall`): a folder per
release on a VM, a node image per release on containers. The order is the
kind's ``upgrade_set`` hook (:mod:`.async_set`, :mod:`.galera_set`), which
calls :meth:`Upgrade.member` for each member it takes out:

1. the server stopped cleanly,
2. switched to the release, which was made ready beside it while it ran
   (:func:`stage`),
3. started, and waited for as the kind waits for a restarted member,
4. ``mariadb-upgrade`` run on it, which brings its system tables to the
   release; it writes no binary log.

A member that runs an older build of the release - a node image rebuilt
for it - is taken as to a new release.

Each step is safe to repeat: a member that runs the release already, and
whose server runs, is passed over, so an upgrade that failed halfway is
completed by running it again - a member switched whose server did not come
back is started then. Within a series ``mariadb-upgrade`` has nothing to do
(it says so: "they're both 11.8"), so a member whose step 4 was missed needs
nothing more.
"""

# cSpell:ignore MariaDB

from dataclasses import dataclass, field
from typing import Callable, Optional

from dba_plugin.dba_core.lib import server_packages, vendor as vendor_lib
from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.cluster import server
from dba_plugin.dba_core.lib.general import DbaError, as_dict, quoted
from dba_plugin.dba_core.lib.topology import catalogue as cat

MARIADB_UPGRADE = f"{server.SERVER_HOME}/bin/mariadb-upgrade"
UPGRADE_SECONDS = 1800
# What mariadb-upgrade says where the data directory is upgraded to the release already.
_ALREADY = b"already upgraded"

@dataclass
class Assessment:
    """How a set's members stand against the release the file asks for:
    the ``release`` to upgrade to, the ``refusal`` where there is none to go
    to (``up_to_date`` where every member runs it)."""

    release: Optional[str] = None
    refusal: Optional[str] = None
    up_to_date: bool = False


def _releases(installed: dict, names) -> str:
    """The releases the members named run, oldest first."""
    return ", ".join(sorted({installed[n] for n in names}, key=server_packages.parse_version))


def assess(set_name: str, spec: dict, installed: dict, published: list, option=None,
           again=frozenset()) -> Assessment:
    """The release a set's members are upgraded to, or why there is none.

    Args:
        set_name (str): The set.
        spec (dict): The set, as the file has it: its ``version``.
        installed (dict): The release each member's server runs from, by
            node name; None for one that does not answer or has none.
        published (list): The releases published for every Linux platform
            (:func:`server_packages.published_versions`).
        option: The action's ``version`` option.
        again: The members taken although they may run the release: whose
            server does not run, or which run an older build of their
            release. A set with one is not up to date.
    """
    version = str(as_dict(spec).get("version"))
    major, minor, patch = server_packages.parse_version(version)
    series = f"{major}.{minor}"
    pinned = f"{series}.{patch}" if patch is not None else None
    if option is not None:
        if not isinstance(option, str):
            return Assessment(refusal="`version` is a release, such as \"11.8.11\".")
        o_major, o_minor, o_patch = server_packages.parse_version(option)
        if o_patch is None:
            return Assessment(refusal=f"`version` names a release of {series}, such as \"{series}.1\", not a series.")
        option = f"{o_major}.{o_minor}.{o_patch}"
        if pinned is not None and option != pinned:
            return Assessment(refusal=(
                f"The file pins `{set_name}` to MariaDB {version}. To upgrade to {option}, edit the set's `version` "
                "in the file first, then run the upgrade."))
        if not option.startswith(series + "."):
            return Assessment(refusal=(
                f"The file asks for MariaDB {series} for `{set_name}`, and {option} is of another series. To change "
                "the series, edit the set's `version` in the file first."))
        wanted = option
    elif pinned is not None:
        wanted = pinned
    else:
        wanted = server_packages.newest_of_series(series, published)
        if wanted is None:
            return Assessment(refusal=f"No MariaDB {series} release is published for Linux.")

    unknown = sorted(n for n, release in installed.items() if release is None)
    if unknown:
        return Assessment(refusal=(
            f"{quoted(unknown)} of `{set_name}` does not answer or runs no server, and an upgrade takes every member "
            "along: bring it back, or deploy, first."))
    elsewhere = sorted(n for n, release in installed.items() if not release.startswith(series + "."))
    if elsewhere:
        return Assessment(refusal=(
            f"{quoted(elsewhere)} of `{set_name}` runs MariaDB {_releases(installed, elsewhere)}, and the file asks "
            f"for {version}. "
            "This version upgrades a set within its series only."))
    newer = sorted(n for n, release in installed.items()
                   if server_packages.parse_version(release) > server_packages.parse_version(wanted))
    if newer:
        return Assessment(refusal=(
            f"{quoted(newer)} of `{set_name}` runs a newer release than MariaDB {wanted}: a server is never "
            "downgraded."))
    if all(release == wanted for release in installed.values()):
        if again:
            return Assessment(wanted)
        return Assessment(wanted, f"Every member of `{set_name}` runs MariaDB {wanted} already.", True)
    # checked only where a member is to change: a set that runs a pinned release taken off the index is up to date
    if wanted not in published:
        return Assessment(refusal=f"MariaDB {wanted} is not published for Linux on both architectures.")
    return Assessment(wanted)


def published() -> list:
    """The releases published for every Linux platform a node may run on.

    Raises:
        DbaError: The index cannot be read.
    """
    return server_packages.published_versions(server_packages.LINUX_PLATFORMS)


def read_installed(nodes, members: list, install) -> tuple:
    """The release each member's server runs from, by node name - None for
    one whose node does not answer - and the names of those that run an
    older build of it (:meth:`ServerInstall.outdated`), read side by side."""
    def one(node):
        try:
            access = nodes.access(node)
            return install.installed(access), install.outdated(access)
        except (NodeUnreachable, NodeTimeout):
            return None, False

    found = dict(zip([n["name"] for n in members], vendor_lib.parallel(*[lambda n=n: one(n) for n in members])))
    return {name: release for name, (release, _) in found.items()}, {name for name, (_, old) in found.items() if old}


def read_stopped(nodes, members: list) -> set:
    """The members whose server does not run, read side by side."""
    def one(node):
        return nodes.access(node).service(cat.MARIADB, "status") != "running"

    return {n["name"] for n, down in zip(members, vendor_lib.parallel(*[lambda n=n: one(n) for n in members])) if down}


def plan(sets: dict, nodes, install, removed=()) -> list:
    """The plan's ``not_applied`` entries of the sets whose members do not
    run the release the file asks for: the upgrade action applies it
    (contract 6.2). Nothing where the index cannot be read or no member
    answers.

    Args:
        sets (dict): The design's sets, by name.
        nodes (Nodes): The nodes there are.
        install (ServerInstall): The provisioner's.
        removed: The names of the nodes the plan deletes.
    """
    from dba_plugin.dba_core.lib.cluster import engine as engine_lib

    try:
        releases = published()
    except DbaError:
        return []
    nodes = nodes.without(removed)
    sets = {name: as_dict(spec) for name, spec in sets.items() if engine_lib.handler(as_dict(spec).get("kind"))}
    # every member of every set read at once: a plan waits for one round trip
    running, outdated = read_installed(nodes, [n for name in sets for n in nodes.members(name)], install)
    entries = []
    for set_name, spec in sets.items():
        installed = {n["name"]: running[n["name"]] for n in nodes.members(set_name) if running[n["name"]]}
        if not installed:
            continue   # a first deploy installs the release
        found = assess(set_name, spec, installed, releases, again=outdated & set(installed))
        if found.up_to_date:
            continue
        if found.refusal is not None:
            message = found.refusal
        else:
            behind = sorted(n for n, r in installed.items() if r != found.release)
            older = sorted(n for n in outdated & set(installed) if n not in behind)
            parts = []
            if behind:
                parts.append(f"MariaDB {found.release} is available; {quoted(behind)} of `{set_name}` runs "
                             f"{_releases(installed, behind)}.")
            if older:
                parts.append(f"{quoted(older)} of `{set_name}` runs an older build of MariaDB {found.release}.")
            message = " ".join([*parts, "Apply it with the upgrade action."])
        entries.append({"what": "version", "name": set_name, "set": set_name, "message": message})
    return entries


def system_tables(access) -> bool:
    """Runs ``mariadb-upgrade`` on a member that runs a new release: its
    system tables brought to the release, written to no binary log.
    Whether it had anything to do.

    Raises:
        DbaError: It failed.
    """
    result = access.run([MARIADB_UPGRADE, "--silent", f"--socket={server.SOCKET}"], component=cat.MARIADB,
                        as_root=True, timeout=UPGRADE_SECONDS)
    if not result.ok:
        raise DbaError(f"mariadb-upgrade failed on `{access.node['name']}`: "
                       + server.tail(result.stderr or result.stdout))
    return _ALREADY not in (result.stdout or b"") + (result.stderr or b"")


@dataclass
class Upgrade:
    """One set's upgrade, as the kind's ``upgrade_set`` hook takes it.

    Args:
        release (str): The release.
        install (ServerInstall): The provisioner's.
        installed (dict): The release each member ran when it started, by
            node name; kept up to date as members are upgraded.
        outdated (set): The members that ran an older build of their
            release when it started.
        stopped (set): The members whose server did not run when it
            started: taken too, which starts them.
    """

    release: str
    install: object
    installed: dict = field(default_factory=dict)
    outdated: set = field(default_factory=set)
    stopped: set = field(default_factory=set)

    def behind(self, name: str) -> bool:
        """Whether a member runs another release, or an older build of it."""
        return self.installed.get(name) != self.release or name in self.outdated

    def pending(self, name: str) -> bool:
        """Whether a member is still to be taken: it is behind, or its
        server does not run."""
        return self.behind(name) or name in self.stopped

    def member(self, stages, access, start: Callable[[], None]) -> None:
        """Takes one member to the release: its server stopped, switched,
        started again by ``start`` - which waits as the kind waits for a
        restarted member - and its system tables upgraded."""
        name = access.node["name"]
        stages.run(f"Stop mariadb on {name}", lambda: server.stop(access))
        stages.run(f"Switch {name} to MariaDB {self.release}", lambda: self.install.switch(access, self.release))
        start()
        stages.run(f"Upgrade the system tables of {name}", lambda: system_tables(access))
        self.installed[name] = self.release
        self.outdated.discard(name)
        self.stopped.discard(name)


def stage(stages, set_name: str, nodes, upgrade: Upgrade) -> None:
    """Makes the release ready on every member that does not run it, while
    the servers run: copied and unpacked on a VM, its node image built on
    containers."""
    for node in nodes.members(set_name):
        if upgrade.behind(node["name"]):
            access = nodes.access(node)
            stages.run(f"Prepare MariaDB {upgrade.release} on {node['name']}",
                       lambda access=access: upgrade.install.stage(access, upgrade.release, stages.task))
