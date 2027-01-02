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

"""The MariaDB Shell Workbench on the management node
(topology-manager-analysis.md, section 16.4): a browser IDE behind a login.

It is installed, not configured, in the template a node on Proxmox VE is made
from (:func:`catalogue.component_image`), or a deploy installs it from its
server package (:func:`catalogue.component_package`), which the template is made
from too: both are built by mariadb-shell-workbench. A deploy configures it with
the scripts that come with it: the host name, a certificate of an authority the node makes for itself,
and the users. What it was configured with is kept on the node
(:data:`RECORD`), so that the next deploy knows what is left to do.

It is several units of its own, not made here: nginx, the login
(Keycloak and oauth2-proxy, which podman's generator makes units of) and
the spawner of the users' IDEs.

A deploy keeps the version a node has: the upgrade action brings it to a newer
one (:func:`upgrade`), from the server package on every target.

The first passwords of its users stay on the node: nothing here reads them.
Who the file no longer names is kept out at once, by a script of its; those
it names as ``managers`` are a group of the login's.
"""

# cSpell:ignore MariaDB nginx keycloak oauth podman

import json
from typing import NamedTuple, Optional

from dba_plugin.dba_core.lib import server_packages, vendor as vendor_lib, vm_install
from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.cluster import server as server_lib
from dba_plugin.dba_core.lib.general import DbaError, as_dict, quoted
from dba_plugin.dba_core.lib.packages import layout
from dba_plugin.dba_core.lib.topology import catalogue as cat

CONF = "/etc/mariadb-shell-workbench"
#: What a deploy configured it with: ``host``, which one taken off has no more, ``users``, and those of them who
#: are ``managers``. ``unfinished`` names what failed on the way: ``create``, ``configure`` or ``upgrade``.
RECORD = f"{CONF}/deployment.json"
CA_CERTIFICATE = f"{CONF}/own-ca/ca.crt"
INITIAL_PASSWORDS = f"{CONF}/initial-passwords"

# The names mariadb-shell-workbench keeps for this plugin, as manager_service.IS_MANAGER.
_FOLDER = "/opt/mariadb-shell-workbench"
_SCRIPTS_FOLDER = f"{_FOLDER}/deploy/Debian"
_CONFIGURE = "/usr/local/sbin/configure-workbench"   # a link: an earlier template has the script in another folder
_SET_USERS = f"{_SCRIPTS_FOLDER}/set-users.sh"
_AWAIT_KEYCLOAK = f"{_SCRIPTS_FOLDER}/install-keycloak.sh"   # changes nothing where it is installed, and waits for it
# Keycloak makes its database at the first start; a small node takes minutes.
CONFIGURE_SECONDS = 1200
_ACTION_SECONDS = 400   # Keycloak's own start limit is 300

#: Its units, the one users reach first.
UNITS = ("nginx.service", "workbench-spawner.service", "keycloak.service", "oauth2-proxy.service")
_IDES = "mariadb-shell-workbench@*.service"

# A generated unit cannot be disabled, only masked: once it stopped, as a masked one has lost how to stop. The
# users' IDEs end with the Workbench. The `failed` of a unit that had failed, or was killed, is cleared, which a stop
# alone leaves.
_STOP = f"""set -eu
systemctl disable --quiet --now nginx.service workbench-spawner.service
systemctl stop '{_IDES}'
systemctl stop oauth2-proxy.service keycloak.service
systemctl mask --quiet oauth2-proxy.service keycloak.service
systemctl reset-failed {' '.join(UNITS)} '{_IDES}' 2>/dev/null || true
"""
# The same for one whose first configuration failed, which may lack some of the units: each by itself, as systemctl
# disables none where one is missing.
_STOP_ANY = f"""for unit in nginx.service workbench-spawner.service; do
  systemctl disable --quiet --now "$unit" || true
done
systemctl stop '{_IDES}' || true
for unit in oauth2-proxy.service keycloak.service; do
  systemctl stop "$unit" || true
  systemctl mask --quiet "$unit" || true
done
systemctl reset-failed {' '.join(UNITS)} '{_IDES}' 2>/dev/null || true
"""
_UNMASK = """set -eu
systemctl unmask --quiet keycloak.service oauth2-proxy.service
systemctl daemon-reload
"""
# Before one stopped is configured again: its scripts reload nginx, which fails where it does not run.
# Of one whose first configuration failed units may be missing, or not start yet: the scripts see to those.
_PREPARE = """systemctl unmask --quiet keycloak.service oauth2-proxy.service || true
systemctl daemon-reload
systemctl start nginx.service || true
"""
_UP = """systemctl start keycloak.service
systemctl enable --quiet --now workbench-spawner.service nginx.service
systemctl start oauth2-proxy.service
"""
_START = _UNMASK + _UP
# Masked before the kill, or systemd starts them again at once, right into the stop. That leaves their containers to
# podman, which may take one whose monitor was killed for running: its removal then fails once, which settles that.
_KILL = f"""systemctl mask --quiet oauth2-proxy.service keycloak.service
systemctl kill --signal=KILL {' '.join(UNITS)} '{_IDES}' 2>/dev/null || true
{_STOP}podman rm --force --ignore keycloak oauth2-proxy >/dev/null 2>&1 ||
  podman rm --force --ignore keycloak oauth2-proxy >/dev/null
"""
# Keycloak brings its database to its own version at the first start, and there is no way back: kept as it was before
# the latest upgrade, for root alone, as it holds the users' password hashes.
LOGINS_BEFORE = f"{CONF}/keycloak-before-upgrade.sql"
_KEEP_LOGINS = """set -eu
umask 077
mariadb-dump --single-transaction --databases keycloak > "$1.new"
mv -- "$1.new" "$1"
"""
_SCRIPTS = {
    "start": _START,
    "stop": _STOP,
    "restart": _UNMASK + f"systemctl stop '{_IDES}' {' '.join(UNITS)}\n" + _UP,
    "kill": _KILL,
}


def host_of(node: dict, settings: dict) -> str:
    """The name a node's Workbench is reached by; one below ``.internal``, the
    domain reserved for private networks, where the target names none."""
    return settings.get("host") or f"{node['name']}.internal"


def wanted_on(node: dict, groups) -> bool:
    """Whether the design's ``groups`` have the Workbench on a node."""
    return cat.WORKBENCH in (as_dict(as_dict(groups).get(node.get("group"))).get("components") or [])


def designed(design: dict) -> tuple:
    """The design's groups, and its settings of the Workbench."""
    return as_dict(design.get("groups")), as_dict(as_dict(design.get("components")).get(cat.WORKBENCH))


class Found(NamedTuple):
    """What there is of the Workbench on a node: whether it is
    installed, what it was configured with (None where it never was), its units'
    state as one, the worst of them, whether none of them runs, and the version
    installed (None where that cannot be told)."""

    installed: bool = False
    record: Optional[dict] = None
    units: str = "missing"
    down: bool = True
    version: Optional[str] = None

    @property
    def host(self) -> Optional[str]:
        """The name it is reached by; None where it is not set up, or was taken off."""
        return (self.record or {}).get("host")

    @property
    def users(self) -> list:
        """Those who may sign in, also once it was taken off."""
        return (self.record or {}).get("users") or []

    @property
    def managers(self) -> list:
        return (self.record or {}).get("managers") or []

    @property
    def unfinished(self) -> Optional[str]:
        """What failed on the way, and is to be completed."""
        return (self.record or {}).get("unfinished")

    @property
    def state(self) -> str:
        return self.units if self.host else "missing"


# All a node has to say, in one round trip: the program - an earlier one lacks the first of its scripts, an install cut
# short the second - with its version, the record, the units.
_LOOK = ["sh", "-c", """if [ -x "$1" ] && [ -x "$2" ]; then
  echo installed
  sed -n '/^  "version": "/{s///;s/".*//p;q}' "$4" || true
fi
echo ---
if [ -e "$3" ]; then echo kept; cat -- "$3"; fi
echo ---
shift 4
systemctl show --property=LoadState,ActiveState -- "$@" || true
""", "sh", _SET_USERS, _CONFIGURE, RECORD, f"{_FOLDER}/package.json", *UNITS]


def _look(access) -> Found:
    """Reads a node.

    Raises:
        DbaError: It does not answer, or refuses.
    """
    if access.is_container:
        return Found()
    from dba_plugin.dba_core.lib.access.ssh import service_state

    said = run(access, _LOOK, "Reading the Workbench's state")
    installed, kept, shown = (part.strip() for part in said.split("---\n", 2))
    record = None
    if kept:
        try:
            record = as_dict(json.loads(kept.removeprefix("kept")))
        except ValueError:
            record = {}   # cut short: configured again
    found = [service_state(unit) for unit in shown.split("\n\n")]
    version = installed.removeprefix("installed").strip()
    return Found(bool(installed), record,
                 next((s for s in ("failed", "missing", "unknown", "stopped") if s in found), "running"),
                 set(found) <= {"stopped", "missing"}, version if layout.is_version(version) else None)


def _named(settings: dict, setting: str = "users") -> list:
    """The names a setting has, each once, without the space around them that validation allows."""
    return list(dict.fromkeys(user.strip() for user in settings.get(setting) or []))


def _gone(found: Found, settings: dict) -> list:
    """Those who may sign in and the file no longer names."""
    return [user for user in found.users if user not in _named(settings)]


def _changed_users(found: Found, settings: dict) -> list:
    """What a deploy changes about who may sign in and manage, a sentence each."""
    managers, gone = _named(settings, "managers"), _gone(found, settings)
    new = [user for user in _named(settings) if user not in found.users]
    return [text for names, text in (
        (new, f"{quoted(new)} may sign in now."),
        (gone, f"{quoted(gone)} may not sign in any more: what runs for them on the node is stopped, their files stay."),
        (set(managers) ^ set(found.managers), f"Its managers are {quoted(managers) if managers else 'nobody'}."),
    ) if names]


def _pending(found: Found, node: dict, settings: dict) -> Optional[str]:
    """What a deploy does to a node's Workbench: ``create``, ``configure``,
    ``users``, ``start``, or None where it is as it should be."""
    if found.record is None:
        return "create"
    if found.unfinished:   # an upgrade too is completed by configuring it
        return "create" if found.unfinished == "create" else "configure"
    if found.host != host_of(node, settings):
        return "configure"
    if _changed_users(found, settings):
        return "users"
    return None if found.state == "running" else "start"


#: What a user can do about a node made from an earlier template.
REMAKE = ("Another `size` for its group makes the node again, from the present template; the figures kept by "
          "`monitoring` are lost then.")


def left_out(node: dict, message: str, what: str = "component") -> dict:
    """The ``not_applied`` entry of a Workbench."""
    return {"what": what, "name": f"{node['name']}/{cat.WORKBENCH}", "message": message}


def _offered(settings: dict) -> bool:
    """Whether the Workbench can run on the target's nodes."""
    return settings.get("offered", True)


def _not_installed(node: dict, settings: dict, why: Optional[str] = None, found: Optional[Found] = None) -> dict:
    if not _offered(settings):
        return left_out(node, "The Workbench runs on VMs only: it is left out.")
    if found is not None and found.unfinished == "upgrade":   # cut short while it replaced the programs
        return left_out(node, f"The upgrade of the Workbench on `{node['name']}` was cut short. The upgrade action "
                              "run again completes it.")
    if why:
        return left_out(node, f"Whether there is a package of the Workbench for `{node['name']}` could not be told, so "
                              f"it is left out: {why} The next deploy tries again.")
    if settings.get("package"):
        return left_out(node, f"There is no package of the Workbench for `{node['name']}`, so it is left out. The "
                              f"action `fetch_packages` downloads `{settings['package']}`, or `add_packages` adds it "
                              "from a file; the next deploy then installs it.")
    return left_out(node, f"`{node['name']}` was not made from the Workbench's present template, so the Workbench is "
                          f"left out. {REMAKE}")


# --- State and actions (engine.component_handler) ----------------------------------------


def state(access, component: str = cat.WORKBENCH) -> str:
    """The Workbench's state: its units' as one, the worst of them; ``missing`` where it is not set up."""
    return _look(access).state


def act(access, component: str, action: str) -> bool:
    """Starts, stops, restarts or kills it, now and for the node's next
    starts; whether anything was to be done.

    Raises:
        DbaError: It is not set up, or a unit refused.
    """
    found = _look(access)
    if found.state == "missing":
        raise DbaError(f"`{component}` is not set up on `{access.node['name']}`: deploy sets it up.")
    # the worst of the units' states does not tell that every one is stopped
    if (action == "start" and found.state == "running") or (action in ("stop", "kill") and found.down):
        return False
    run(access, ["sh", "-c", _SCRIPTS[action]], f"To {action} the Workbench", _ACTION_SECONDS)
    return True


def run(access, argv: list, what: str, timeout: Optional[float] = None, env: Optional[dict] = None) -> str:
    """Runs a command as root on a node; its output.

    Raises:
        DbaError: ``what`` failed.
    """
    result = access.run(argv, env=env, timeout=timeout, as_root=True)
    if not result.ok:
        raise DbaError(f"{what} failed on `{access.node['name']}`: {server_lib.tail(result.stderr or result.stdout)}")
    return result.stdout.decode("utf-8", "replace")


def logs(access, component: str, lines: int) -> str:
    """The last lines of the log of its units, together.

    Raises:
        DbaError: The node is a container, which has none of them.
    """
    if access.is_container:
        raise DbaError(f"`{component}` is not set up on `{access.node['name']}`: it runs on VMs only.")
    return access.journal(UNITS, lines)


def endpoint(access, node: dict, address: str) -> Optional[dict]:
    """How users reach a node's Workbench, as the status's ``endpoints``
    have it; None where it is not set up, or the node does not answer."""
    try:
        host = _look(access).host
    except DbaError:
        return None
    if not host:
        return None
    return {"component": cat.WORKBENCH, "purpose": "workbench", "url": f"https://{host}/",
            "address": address, "names": [host, f"webview.{host}"], "node": node["name"],
            "ca_certificate": CA_CERTIFICATE, "initial_passwords": INITIAL_PASSWORDS}


# --- Plan and deploy ---------------------------------------------------------------------

_REASONS = {"create": "The Workbench, the deployment's management in the browser.",
            "configure": "It is not configured for the file's host name, or its last change was cut short.",
            "start": "It does not run."}


def plan(design: dict, nodes, planned: list) -> tuple:
    """What a deploy would do for the Workbench.

    Args:
        design (dict): The design, its ``components.workbench`` with the target's ``host``, whether it can run
            there (``offered``) and the product it is installed from (``package``; None where the nodes' image has it).
        nodes (Nodes): The nodes there are and stay.
        planned (list): The nodes the provisioner makes, or makes again.

    Returns:
        tuple: The changes, as :func:`.engine.change` makes them, and the ``not_applied`` entries.
    """
    from dba_plugin.dba_core.lib.cluster import engine as engine_lib

    groups, settings = designed(design)
    remade = {n["name"] for n in planned}

    def entry(op, node, reason):
        return engine_lib.change(op, f"{node['name']}/{cat.WORKBENCH}", None, reason)

    def of_node(node) -> tuple:
        access = nodes.access(node)
        try:
            found = _look(access)
        except (NodeUnreachable, NodeTimeout):
            return [], []   # the status says so
        if not wanted_on(node, groups):
            return [entry("delete", node, "The file no longer asks for it.")] if found.host else [], []
        if not found.installed:
            try:
                version, why = _version(access, settings)
            except (NodeUnreachable, NodeTimeout):
                return [], []
            if version:
                return [entry("create", node, _REASONS["create"])], []
            return [], [_not_installed(node, settings, why, found)]
        pending, behind = _pending(found, node, settings), _not_applied_version(access, found)
        if pending is None:
            return [], behind
        # a new host name comes with the changes of the users, who may lose what runs for them
        reason = " ".join(([] if pending == "users" else [_REASONS[pending]])
                          + (_changed_users(found, settings) if pending in ("users", "configure") else []))
        return [entry("create" if pending == "create" else "configure", node, reason)], behind

    made = [n for n in planned if wanted_on(n, groups)]
    # asked only for a node that is to have it: the answer may take the publisher
    there, why = _may_get(settings) if made and _offered(settings) else (False, None)
    changes = [entry("create", n, _REASONS["create"]) for n in made] if there else []
    not_applied = [] if there else [_not_installed(n, settings, why) for n in made]
    for found, skipped in vendor_lib.parallel(*[lambda n=n: of_node(n) for n in nodes.nodes if n["name"] not in remade]):
        changes += found
        not_applied += skipped
    return changes, not_applied


def _available(product: str, platforms) -> tuple:
    """The version there is a package of for the first of the platforms with
    one, and why that could not be told: a publisher that does not answer
    keeps nothing else from being deployed."""
    try:
        return next(filter(None, (server_packages.available_version(product, p) for p in platforms)), None), None
    except DbaError as e:
        return None, str(e)


def _version(access, settings: dict) -> tuple:
    """The version a deploy installs on a node without the Workbench - None where there is no package for it, or it
    comes with the node's image alone - and why that could not be told."""
    product = settings.get("package")
    return _available(product, [vm_install.node_platform(access)]) if product else (None, None)


def _may_get(settings: dict) -> tuple:
    """Whether a node yet to be made can get the Workbench, from its image or a package for either architecture, and
    why that could not be told."""
    if not settings.get("package"):
        return True, None
    version, why = _available(settings["package"], server_packages.LINUX_PLATFORMS)
    return version is not None, why


def _keep(access, record: dict) -> None:
    access.put_file(RECORD, (json.dumps(record, indent=2) + "\n").encode("utf-8"), mode=0o600, owner="root:root")


def _configure(access, host: str, again: bool, upgraded: bool = False) -> None:
    """Runs the Workbench's own script; after an upgrade it keeps the kind of certificate the node has, which an
    administrator may have chosen there."""
    if again:
        # one stopped, or taken off, before: its units would not start
        run(access, ["sh", "-c", _PREPARE], "Preparing the Workbench", _ACTION_SECONDS)
    run(access, [_CONFIGURE, host], "Configuring the Workbench", CONFIGURE_SECONDS,
        env=None if upgraded else {"CERTIFICATE": "own"})


def _apply(access, node: dict, settings: dict, found: Found) -> bool:
    """Brings a node's Workbench to what it should be; whether anything was to be done."""
    pending = _pending(found, node, settings)
    if pending is None:
        return False
    if pending == "start":
        return act(access, cat.WORKBENCH, "start")
    host, users, managers = host_of(node, settings), _named(settings), _named(settings, "managers")
    # Should this fail, the next deploy configures it again, also for the host name it had before, or stops it.
    # Whoever may have got in by then is named, to be kept out should the file no longer name them.
    unfinished = {"host": host, "users": list(dict.fromkeys([*found.users, *users])),
                  # an upgrade stays one: where its version cannot be configured, a newer one is the way out
                  "unfinished": found.unfinished if found.unfinished == "upgrade" else
                  "create" if pending == "create" else "configure"}
    if pending == "users":
        if act(access, cat.WORKBENCH, "start"):   # Keycloak takes no user until it is ready
            run(access, [_AWAIT_KEYCLOAK], "Waiting for the Workbench's login", CONFIGURE_SECONDS)
        _keep(access, unfinished)
    else:
        run(access, ["install", "-d", "-m", "700", CONF], "Making the Workbench's folder")
        _keep(access, unfinished)
        _configure(access, host, again=found.record is not None,
                   upgraded=found.unfinished == "upgrade" and found.host == host)   # another host needs another one
    run(access, [_SET_USERS, "--disable", " ".join(_gone(found, settings)), "--managers", " ".join(managers), *users],
         "Setting who may use the Workbench", CONFIGURE_SECONDS)
    if pending != "users":
        run(access, ["sh", "-c", _START], "Starting the Workbench", _ACTION_SECONDS)
    _keep(access, {"host": host, "users": users, "managers": managers})
    return True


def _take_off(access, found: Found) -> bool:
    """Stops the Workbench of a node the design no longer has it on; its
    files stay, and its users are remembered."""
    if found.state == "missing":
        run(access, ["sh", "-c", _STOP_ANY], "To stop the Workbench", _ACTION_SECONDS)
    else:
        act(access, cat.WORKBENCH, "stop")
    _keep(access, {"users": found.users})
    return True


def deploy(stages, design: dict, nodes) -> list:
    """Installs the Workbench on the node the design has it on, where the
    node's image lacks it and there is a package, and configures it; stops it
    where the design no longer has it.

    Args:
        stages (Stages): Where the stages run.
        design (dict): The design, as for :func:`plan`.
        nodes (Nodes): The deployment's nodes.

    Returns:
        list: The ``not_applied`` entries.

    Raises:
        DbaError: Installing or configuring it failed; the next deploy completes it.
    """
    groups, settings = designed(design)

    def look(node):
        try:
            return _look(nodes.access(node))
        except (NodeUnreachable, NodeTimeout) as e:
            return e

    not_applied = []
    for node, found in zip(nodes.nodes, vendor_lib.parallel(*[lambda n=n: look(n) for n in nodes.nodes])):
        access, name, wanted = nodes.access(node), node["name"], wanted_on(node, groups)
        try:
            if isinstance(found, Exception):
                raise found
            if wanted and not found.installed:
                version, why = _version(access, settings)
                if version is None:
                    not_applied.append(_not_installed(node, settings, why, found))
                    continue
                stages.run(f"Install the Workbench on {name}",
                           lambda access=access, version=version: vm_install.install_workbench(
                               access, settings["package"], version, task=stages.task))
            if wanted:
                stages.run(f"Configure the Workbench on {name}",
                           lambda access=access, node=node, found=found: _apply(access, node, settings, found))
            elif found.host:
                stages.run(f"Stop the Workbench on {name}", lambda access=access, found=found: _take_off(access, found))
        except (NodeUnreachable, NodeTimeout) as e:
            if wanted:
                not_applied.append(left_out(node, f"The Workbench of `{name}` was not set up: {e} The next deploy "
                                                   "completes it."))
    return not_applied


# --- The upgrade action ------------------------------------------------------------------


class Upgrade(NamedTuple):
    """What the upgrade action does to a node's Workbench: brings it from the
    version in ``found`` to ``version``, or, where that is installed already,
    completes an upgrade that failed after it."""

    node: dict
    version: str
    found: Found


def _newer(access, found: Found) -> Optional[str]:
    """The newest version there is a package of, where the one installed is older;
    the package repository's where the publisher does not answer.

    Raises:
        DbaError: The package repository does not answer, or the publisher
            does not and the repository has no newer one.
    """
    def newer(version: Optional[str]) -> Optional[str]:
        older = version and found.version and layout.version_key(version) <= layout.version_key(found.version)
        return None if older else version

    platform = vm_install.node_platform(access)
    try:
        return newer(server_packages.available_version(layout.WORKBENCH, platform, newest=True))
    except DbaError:
        held = newer(server_packages.available_version(layout.WORKBENCH, platform))
        if held is None:
            raise
        return held


def _not_applied_version(access, found: Found) -> list:
    """The plan's entry of a Workbench a newer version is there for; none where that cannot be told."""
    try:
        newer = _newer(access, found)
    except DbaError:
        newer = None
    if newer is None:
        return []
    runs = f"runs {found.version}" if found.version else "runs an earlier one"
    return [left_out(access.node, f"The Workbench {newer} is available; `{access.node['name']}` {runs}. Apply it with "
                                  "the upgrade action.", what="version")]


def assess(design: dict, nodes, name: Optional[str] = None) -> tuple:
    """What the upgrade action has to do for the Workbench.

    Args:
        design (dict): The design.
        nodes (Nodes): The deployment's nodes.
        name (str): The node whose Workbench is named; every one's without it.

    Returns:
        tuple: The :class:`Upgrade` of each node that needs one, and a
            sentence for each that gets none.

    Raises:
        DbaError: The node named is none of the deployment's.
    """
    groups, _ = designed(design)

    def of_node(node):
        """Its :class:`Upgrade`, or why it gets none."""
        if not wanted_on(node, groups):
            return f"The file has no Workbench on `{node['name']}`."
        access = nodes.access(node)
        try:
            found = _look(access)
            if not found.host or found.unfinished not in (None, "upgrade"):
                return f"The Workbench is not set up on `{node['name']}`: deploy sets it up."
            newer = _newer(access, found)
        except DbaError as e:
            return f"The Workbench of `{node['name']}` cannot be upgraded now: {e}"
        if newer or (found.unfinished and found.version):
            return Upgrade(node, newer or found.version, found)
        return (f"The Workbench on `{node['name']}` runs {found.version or 'an unknown version'}, and the package "
                "repository has no newer one. `add_packages` adds one from a file.")

    asked = [nodes.node(name)] if name else [node for node in nodes.nodes if wanted_on(node, groups)]
    answers = vendor_lib.parallel(*[lambda n=n: of_node(n) for n in asked])
    return [a for a in answers if isinstance(a, Upgrade)], [a for a in answers if isinstance(a, str)]


def upgrade(stages, nodes, wanted: Upgrade) -> None:
    """Brings a node's Workbench to a newer version, and with it the MariaDB
    Shell, Keycloak and the login's proxy. What its users run ends; it is down
    for some minutes and runs afterwards, also where it was stopped. Its users,
    managers and host name stay: what the file says of them is the deploy's.

    Raises:
        DbaError: A step failed. The action run again completes it, and so
            does a deploy once the version is installed.
    """
    node, version, found = wanted
    access, name = nodes.access(node), node["name"]
    record = {key: value for key, value in found.record.items() if key != "unfinished"}
    if version != found.version:
        def before() -> None:
            # one that failed has kept it, and may have brought the database to its version since
            if found.unfinished != "upgrade":
                run(access, ["sh", "-c", _KEEP_LOGINS, "sh", LOGINS_BEFORE], "Keeping the login's database",
                    _ACTION_SECONDS)
            _keep(access, {**record, "unfinished": "upgrade"})

        stages.run(f"Install the Workbench {version} on {name}", lambda: vm_install.install_workbench(
            access, layout.WORKBENCH, version, task=stages.task, before=before))

    def configure() -> bool:
        _configure(access, record["host"], again=True, upgraded=True)
        run(access, ["sh", "-c", _START], "Starting the Workbench", _ACTION_SECONDS)
        _keep(access, record)
        return True

    stages.run(f"Configure the Workbench on {name}", configure)
