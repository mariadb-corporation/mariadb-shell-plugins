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

It is installed in the template its node is made from
(:func:`catalogue.component_image`, built by ``deploy/Proxmox`` of
mariadb-shell-workbench); a deploy configures it with the template's own
script: the host name, a certificate of an authority the node makes for itself,
and the users. What it was configured with is kept on the node
(:data:`RECORD`), so that the next deploy knows what is left to do.

It is several units of the template's, not made here: nginx, the login
(Keycloak and oauth2-proxy, which podman's generator makes units of) and
the spawner of the users' IDEs.

The first passwords of its users stay on the node: nothing here reads them.
Who the file no longer names is kept out at once, by the template's script; those
it names as ``managers`` are a group of the login's.
"""

# cSpell:ignore MariaDB nginx keycloak oauth podman

import json
from typing import NamedTuple, Optional

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.cluster import server as server_lib
from dba_plugin.dba_core.lib.general import DbaError, as_dict, quoted
from dba_plugin.dba_core.lib.topology import catalogue as cat

CONF = "/etc/mariadb-shell-workbench"
#: What a deploy configured it with: ``host``, which one taken off has no more, ``users``, and those of them who
#: are ``managers``.
RECORD = f"{CONF}/deployment.json"
CA_CERTIFICATE = f"{CONF}/own-ca/ca.crt"
INITIAL_PASSWORDS = f"{CONF}/initial-passwords"

_DEPLOY = "/opt/mariadb-shell-workbench/deploy"
_CONFIGURE = f"{_DEPLOY}/Proxmox/configure-workbench.sh"
_SET_USERS = f"{_DEPLOY}/Debian/set-users.sh"
_AWAIT_KEYCLOAK = f"{_DEPLOY}/Debian/install-keycloak.sh"   # changes nothing where it is installed, and waits for it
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
# Before one stopped is configured again: the template's scripts reload nginx, which fails where it does not run.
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
    """What there is of the Workbench on a node: whether its template has
    it, what it was configured with (None where it never was), its units'
    state as one, the worst of them, and whether none of them runs."""

    installed: bool = False
    record: Optional[dict] = None
    units: str = "missing"
    down: bool = True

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
    def state(self) -> str:
        return self.units if self.host else "missing"


# All a node has to say, in one round trip: the program, the record, the units.
_LOOK = ["sh", "-c", """if [ -x "$1" ]; then echo installed; fi
echo ---
if [ -e "$2" ]; then echo kept; cat -- "$2"; fi
echo ---
shift 2
systemctl show --property=LoadState,ActiveState -- "$@" || true
""", "sh", _SET_USERS, RECORD, *UNITS]   # an earlier template lacks this script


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
    return Found(bool(installed), record,
                 next((s for s in ("failed", "missing", "unknown", "stopped") if s in found), "running"),
                 set(found) <= {"stopped", "missing"})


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
    if found.record.get("unfinished"):   # one of the two, which failed
        return "create" if found.record["unfinished"] == "create" else "configure"
    if found.host != host_of(node, settings):
        return "configure"
    if _changed_users(found, settings):
        return "users"
    return None if found.state == "running" else "start"


#: What a user can do about a node made from an earlier template.
REMAKE = ("Another `size` for its group makes the node again, from the present template; the figures kept by "
          "`monitoring` are lost then.")


def left_out(node: dict, message: str) -> dict:
    """The ``not_applied`` entry of a Workbench."""
    return {"what": "component", "name": f"{node['name']}/{cat.WORKBENCH}", "message": message}


def _offered(settings: dict) -> bool:
    """Whether the target's vendor has a template of the Workbench."""
    return settings.get("offered", True)


def _not_installed(node: dict, offered: bool) -> dict:
    if not offered:
        return left_out(node, "The Workbench runs on nodes made from its template, which only a `proxmox` target "
                              "has: it is left out.")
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
        raise DbaError(f"`{component}` is not set up on `{access.node['name']}`: it runs on `proxmox` targets only.")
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
            "configure": "It is not configured for the file's host name.",
            "start": "It does not run."}


def plan(design: dict, nodes, planned: list) -> tuple:
    """What a deploy would do for the Workbench.

    Args:
        design (dict): The design, its ``components.workbench`` with the target's ``host`` and whether its
            vendor has a template of it (``offered``).
        nodes (Nodes): The nodes there are and stay.
        planned (list): The nodes the provisioner makes, or makes again.

    Returns:
        tuple: The changes, as :func:`.engine.change` makes them, and the ``not_applied`` entries.
    """
    from dba_plugin.dba_core.lib.cluster import engine as engine_lib

    groups, settings = designed(design)
    remade, offered = {n["name"] for n in planned}, _offered(settings)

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
            return [], [_not_installed(node, offered and not access.is_container)]
        pending = _pending(found, node, settings)
        if pending is None:
            return [], []
        # a new host name comes with the changes of the users, who may lose what runs for them
        reason = " ".join(([] if pending == "users" else [_REASONS[pending]])
                          + (_changed_users(found, settings) if pending in ("users", "configure") else []))
        return [entry("create" if pending == "create" else "configure", node, reason)], []

    made = [n for n in planned if wanted_on(n, groups)]
    changes = [entry("create", n, _REASONS["create"]) for n in made] if offered else []
    not_applied = [] if offered else [_not_installed(n, offered) for n in made]
    for found, skipped in vendor_lib.parallel(*[lambda n=n: of_node(n) for n in nodes.nodes if n["name"] not in remade]):
        changes += found
        not_applied += skipped
    return changes, not_applied


def _keep(access, record: dict) -> None:
    access.put_file(RECORD, (json.dumps(record, indent=2) + "\n").encode("utf-8"), mode=0o600, owner="root:root")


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
                  "unfinished": "create" if pending == "create" else "configure"}
    if pending == "users":
        if act(access, cat.WORKBENCH, "start"):   # Keycloak takes no user until it is ready
            run(access, [_AWAIT_KEYCLOAK], "Waiting for the Workbench's login", CONFIGURE_SECONDS)
        _keep(access, unfinished)
    else:
        run(access, ["install", "-d", "-m", "700", CONF], "Making the Workbench's folder")
        _keep(access, unfinished)
        if found.record is not None:
            # one stopped, or taken off, before: its units would not start
            run(access, ["sh", "-c", _PREPARE], "Preparing the Workbench", _ACTION_SECONDS)
        run(access, [_CONFIGURE, host], "Configuring the Workbench", CONFIGURE_SECONDS,
             env={"CERTIFICATE": "own"})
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
    """Configures the Workbench on the node the design has it on, and stops
    it where the design no longer does.

    Args:
        stages (Stages): Where the stages run.
        design (dict): The design, its ``components.workbench`` with the target's ``host``.
        nodes (Nodes): The deployment's nodes.

    Returns:
        list: The ``not_applied`` entries.

    Raises:
        DbaError: Configuring it failed; the next deploy completes it.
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
                not_applied.append(_not_installed(node, _offered(settings) and not access.is_container))
            elif wanted:
                stages.run(f"Configure the Workbench on {name}",
                           lambda access=access, node=node, found=found: _apply(access, node, settings, found))
            elif found.host:
                stages.run(f"Stop the Workbench on {name}", lambda access=access, found=found: _take_off(access, found))
        except (NodeUnreachable, NodeTimeout) as e:
            if wanted:
                not_applied.append(left_out(node, f"The Workbench of `{name}` was not set up: {e} The next deploy "
                                                   "completes it."))
    return not_applied
