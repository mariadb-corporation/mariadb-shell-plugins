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

"""A management node that drives its own deployment
(topology-manager-analysis.md, section 16.4): the deploy's side.

Where the design names ``managers`` of the Workbench, a deploy sets up a
service on its node (:mod:`..manager_service`) with what that needs, all of
it root's alone: an SSH key made on the node, whose public half goes to every
node's admin user; the project file, cut down to this target; the list of
the nodes; and the deployment's record. Without managers, or without the
Workbench, a deploy takes all of it away, the key on every node first.
"""

# cSpell:ignore MariaDB keygen getent

import copy
import json
from typing import NamedTuple, Optional

from dba_plugin.dba_core.lib import manager_service as service_lib, vendor as vendor_lib
from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.cluster import engine as engine_lib, workbench
from dba_plugin.dba_core.lib.general import as_dict, key_material
from dba_plugin.dba_core.lib.provider import ADMIN_USER
from dba_plugin.dba_core.lib.topology import document as doc_lib

#: Its unit is ``dba-manager.service``.
SERVICE = "manager"
_SHELL = "/usr/local/bin/mariadb-shell"
# without the option files: the node's name its own server, which the shell would log in to first, or not start
COMMAND = [_SHELL, "--no-defaults", "--py", "-e",
           "from dba_plugin.dba_core.lib import manager_service; manager_service.main()"]
_KEY = service_lib.PUBLIC_KEY.removesuffix(".pub")
#: The comment of its key, by which it is found among a node's authorized keys.
KEY_COMMENT = "dba-manager"

# All a node has to say, in one round trip: whether its own shell and Workbench have what this takes, its public key,
# the list it was given, the keys of a management node its admin user lets in, whether the service runs another shell
# than the one installed now, and its unit.
_LOOK = ["sh", "-c", """plugin=$(dirname -- "$(readlink -f -- "$1")")/../lib/mariadb-shell/plugins/dba_plugin
if [ -e "$plugin/dba_core/lib/manager_service.py" ] && [ -x "$2" ]; then echo able; fi
echo ---
cat -- "$3" 2>/dev/null || true
echo ---
cat -- "$4" 2>/dev/null || true
echo ---
awk -v c="$6" '$NF == c' "$(getent passwd "$5" | cut -d: -f6)/.ssh/authorized_keys" 2>/dev/null || true
echo ---
runs=$(readlink -- "/proc/$(systemctl show --property=MainPID --value -- "$7")/exe" || true)
case $runs in "$(readlink -f -- "$1")") ;; */mariadb-shell|*"/mariadb-shell (deleted)") echo stale ;; esac
echo ---
systemctl show --property=LoadState,ActiveState -- "$7" || true
""", "sh", _SHELL, service_lib.IS_MANAGER, service_lib.PUBLIC_KEY, service_lib.NODES, ADMIN_USER, KEY_COMMENT,
         f"dba-{SERVICE}.service"]

_MAKE_KEY = ["sh", "-c", """set -eu
install -d -m 700 -- "$1" "$1/.ssh"
[ -s "$2" ] && [ -s "$2.pub" ] || { rm -f -- "$2" "$2.pub"; ssh-keygen -q -t ed25519 -N '' -C "$3" -f "$2"; }
cat -- "$2.pub"
""", "sh", service_lib.HOME, _KEY, KEY_COMMENT]

# Has the admin user $1 let in exactly the key $3 (none where empty) of those with the comment $2, but for the
# design's own in $4 (their base64 parts, a space around each), which stay whatever their comment.
_AUTHORIZE = r"""set -eu
home=$(getent passwd "$1" | cut -d: -f6)
file=$home/.ssh/authorized_keys
[ -e "$file" ] || { install -d -m 700 -o "$1" -g "$(id -g "$1")" -- "$home/.ssh"
  install -m 600 -o "$1" -g "$(id -g "$1")" /dev/null "$file"; }
new=$(mktemp -- "$home/.ssh/.dba.XXXXXXXX")
trap 'rm -f -- "$new"' EXIT
awk -v c="$2" -v own="$4" '$NF != c || index(own, " " $(NF - 1) " ")' "$file" > "$new"
[ -z "$3" ] || printf '%s\n' "$3" >> "$new"
chown --reference="$file" -- "$new"
chmod --reference="$file" -- "$new"
mv -f -- "$new" "$file"
"""


class Wanted(NamedTuple):
    """What the service is to work with, as the deployment has it now."""

    document: dict
    target: str
    deployment_id: str
    record: dict
    host_keys: dict

    @property
    def path(self) -> str:
        return f"{service_lib.HOME}/{doc_lib.file_name(self.document['name'])}"

    def listing(self, nodes: list) -> dict:
        """What :data:`.manager_service.NODES` holds."""
        names = {node["name"] for node in nodes}
        return {"deployment_id": self.deployment_id,
                "design_revision": doc_lib.design_revision(self.document, self.target),
                "host_keys": {name: key for name, key in sorted(self.host_keys.items()) if name in names},
                "nodes": service_lib.listed(nodes)}

    def files(self, nodes: list) -> dict:
        """The service's files by path. Of the project file only this target: the others are nobody's business here."""
        document = copy.deepcopy(self.document)
        for part in ("targets", "deployments"):
            document[part] = {k: v for k, v in as_dict(document.get(part)).items() if k == self.target}
        listing = self.listing(nodes)
        record = {**{k: v for k, v in self.record.items() if k not in ("jump_host", "jump_host_keys", "endpoint")},
                  "deployment_id": self.deployment_id, "topology_path": self.path, "host_keys": listing["host_keys"],
                  "design_revision": listing["design_revision"]}
        return {self.path: doc_lib.dumps(document).encode("utf-8"),
                service_lib.RECORDS: doc_lib.dumps({"records": {self.deployment_id: record}}).encode("utf-8"),
                # last: with it, all of this is taken for done
                service_lib.NODES: doc_lib.dumps(listing).encode("utf-8")}


class Found(NamedTuple):
    """What :data:`_LOOK` says of a node."""

    able: bool = False
    public_key: str = ""
    listing: str = ""
    let_in: tuple = ()
    state: str = "missing"
    stale: bool = False   # it runs the shell that was installed before

    def current(self, wanted: Wanted, nodes: list) -> bool:
        """Whether the service knows the deployment as it is now."""
        return self.listing == doc_lib.dumps(wanted.listing(self.addressed(nodes))).strip()

    def addressed(self, nodes: list) -> list:
        """The nodes, those the vendor tells no address of - it knows none of
        one that does not run - with the addresses the service was given."""
        try:
            listed = as_dict(json.loads(self.listing or "{}")).get("nodes") or []
        except ValueError:
            listed = []   # cut short: written again
        known = {(node["name"], node["id"]): node for node in listed}
        return [{**node, **{key: known[node["name"], node["id"]][key] for key in ("private_address", "public_address")}}
                if not node.get("private_address") and (node["name"], node["id"]) in known else node for node in nodes]


class Survey(NamedTuple):
    """The nodes as a plan and a deploy both take them.

    Attributes:
        hosts (list): Those the design has manage the deployment.
        found (dict): What each node that answered said, by name.
        able (dict): The host that can; None without one.
        leaving (list): Those that have what they need for it, and no longer should.
        own_keys (tuple): The design's keys, their base64 parts: no management node's, whatever their comment.
    """

    hosts: list
    found: dict
    able: Optional[dict]
    leaving: list
    own_keys: tuple = ()

    @property
    def unreachable(self) -> bool:
        """Whether the node that is to manage does not answer: its key is not
        known then, and what the other nodes let in stays as it is."""
        return bool(self.hosts) and not any(node["name"] in self.found for node in self.hosts)

    @property
    def not_applied(self) -> list:
        return [_not_able(node) for node in self.hosts
                if node["name"] in self.found and not self.found[node["name"]].able]

    def outdated(self, nodes: list, key: str) -> list:
        """The nodes that let in another management node's key than ``key``, or not that."""
        wanted = (_line(key),) if key else ()
        return [node for node in nodes if node["name"] in self.found and tuple(
            line for line in self.found[node["name"]].let_in if line.split()[-2:][0] not in self.own_keys) != wanted]


def _look(access) -> Optional[Found]:
    """Reads a node; None where it does not answer."""
    from dba_plugin.dba_core.lib.access.ssh import service_state

    try:
        said = workbench.run(access, _LOOK, "Reading the manager's state")
    except (NodeUnreachable, NodeTimeout):
        return None
    able, key, listing, let_in, stale, unit = (part.strip() for part in said.split("---\n", 5))
    return Found(bool(able), key, listing, tuple(let_in.splitlines()), service_state(unit), bool(stale))


def _survey(design: dict, nodes) -> Survey:
    groups, settings = workbench.designed(design)
    hosts = [node for node in nodes.nodes if workbench.wanted_on(node, groups)] if settings.get("managers") else []
    looks = vendor_lib.parallel(*[lambda n=n: _look(nodes.access(n)) for n in nodes.nodes])
    found = {node["name"]: look for node, look in zip(nodes.nodes, looks) if look is not None}
    able = next((node for node in hosts if node["name"] in found and found[node["name"]].able), None)
    leaving = [node for node in nodes.nodes if node is not able and (look := found.get(node["name"]))
               and (look.state != "missing" or look.public_key)]
    own = [key_material(key).split()[1:] for key in as_dict(design.get("ssh_keys")).values()]
    return Survey(hosts, found, able, leaving, tuple(blob for [blob] in filter(None, own)))


def _line(key: str) -> str:
    """The key's line among a node's authorized keys."""
    return f"{key_material(key)} {KEY_COMMENT}"


def _authorize(access, key: str, own_keys: tuple = ()) -> None:
    try:
        workbench.run(access, ["sh", "-c", _AUTHORIZE, "sh", ADMIN_USER, KEY_COMMENT, _line(key) if key else "",
                               f" {' '.join(own_keys)} "],
                      "Setting the management node's key")
    except (NodeUnreachable, NodeTimeout):
        pass   # the next deploy's


def _not_able(node: dict) -> dict:
    return workbench.left_out(node, (
        f"The MariaDB Shell or the Workbench on `{node['name']}` is too old to manage the deployment from there: its "
        f"`managers` have no more rights than its other users. "
        "The upgrade action brings them to the newest version, and the next deploy gives the managers their rights."))


def _reason(found: Found, wanted: Wanted, nodes: list) -> Optional[str]:
    if not found.listing or not found.public_key or found.state == "missing":
        return "Its managers may drive the deployment from the Workbench."
    if not found.current(wanted, nodes):
        return "What it knows of the deployment is not current."
    if found.state != "running":
        return "The service its managers drive the deployment with does not run."
    return "The service its managers drive the deployment with runs an earlier MariaDB Shell." if found.stale else None


def plan(design: dict, nodes, wanted: Wanted) -> tuple:
    """What a deploy would do for it: the changes, and the ``not_applied`` entries.

    Args:
        design (dict): The design.
        nodes (Nodes): The nodes there are and stay.
        wanted (Wanted): The deployment as it is now.
    """
    survey = _survey(design, nodes)
    if survey.unreachable:
        return [], []   # the status says so

    def change(op, node, reason):
        return engine_lib.change(op, f"{node['name']}/{SERVICE}", None, reason)

    changes, key = [], ""
    if survey.able:
        look = survey.found[survey.able["name"]]
        key = look.public_key
        if reason := _reason(look, wanted, nodes.nodes):
            changes.append(change("create" if look.state == "missing" else "configure", survey.able, reason))
    changes += [change("delete", node, "Nobody manages the deployment from it any more.") for node in survey.leaving]
    if not changes:   # else its deploy sees to every node's keys
        changes = [change("configure", node, "It does not let in the management node's key, or still one before.")
                   for node in survey.outdated(nodes.nodes, key)]
    return changes, survey.not_applied


def deploy(stages, design: dict, nodes, wanted: Wanted) -> list:
    """Sets the service up, brings it up to date, or takes it away; last of
    a deploy, when all it has to know is known.

    Returns:
        list: The ``not_applied`` entries.

    Raises:
        DbaError: A node refused; the next deploy completes it.
    """
    survey = _survey(design, nodes)
    if survey.unreachable:
        name = survey.hosts[0]["name"]
        return [{"what": "component", "name": f"{name}/{SERVICE}", "message": (
            f"`{name}` does not answer: what its managers drive the deployment with was not brought up to date. The "
            "next deploy does it.")}]
    able = survey.able
    key = survey.found[able["name"]].public_key if able else ""
    if able and not key:
        key = stages.run(f"Make an SSH key on {able['name']}", lambda: workbench.run(
            nodes.access(able), _MAKE_KEY, "Making the management node's key").strip())
    if outdated := survey.outdated(nodes.nodes, key):
        stages.run("Set whom the nodes let in to manage them", lambda: bool(
            vendor_lib.parallel(*[lambda n=n: _authorize(nodes.access(n), key, survey.own_keys) for n in outdated])))
    for node in survey.leaving:
        stages.run(f"Take the deployment's management off {node['name']}",
                   lambda access=nodes.access(node): _take_off(access))
    if able:
        stages.run(f"Let the managers drive the deployment from {able['name']}",
                   lambda: _apply(nodes.access(able), survey.found[able["name"]], wanted, nodes.nodes))
    return survey.not_applied


def _apply(access, found: Found, wanted: Wanted, nodes: list) -> bool:
    current = found.current(wanted, nodes)
    if not current:
        for path, data in wanted.files(found.addressed(nodes)).items():
            access.put_file(path, data, mode=0o600, owner="root:root")
    changed = access.define_service(SERVICE, COMMAND)
    restarted = changed or found.stale or found.state != "running"
    if restarted:
        access.service(SERVICE, "restart" if found.state == "running" else "start")
    return restarted or not current


def restart(stages, nodes, node: dict) -> None:
    """Has the service run the MariaDB Shell that is installed now, after an
    upgrade of the Workbench; a deploy does it where this failed."""
    access = nodes.access(node)

    def again() -> bool:
        found = _look(access)
        if found is None or not found.stale:
            return False
        access.service(SERVICE, "restart")
        return True

    stages.run(f"Restart the deployment's management on {node['name']}", again)


def _take_off(access) -> bool:
    access.remove_service(SERVICE)
    workbench.run(access, ["rm", "-rf", "--", service_lib.HOME], "Removing the management node's key")
    return True
