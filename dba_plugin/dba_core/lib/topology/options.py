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

"""What a form or an agent may choose from when designing a topology and
acting on a deployment (dba_plugin/docs/topology-manager-contract.md,
sections 4 and 7.1), so that neither hard-codes it.

:data:`ACTIONS` is the action table of ``dba.change_deployment``;
:func:`options` is ``dba.get_topology``'s ``detail: "options"`` answer.
"""

# cSpell:ignore mysqlsh MariaDB

from dba_plugin.dba_core.lib import settings_fields as sf
from dba_plugin.dba_core.lib.policy import CLASS_CHANGE, CLASS_OPERATE
from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology import edits
from dba_plugin.dba_core.lib.topology.document import FORMAT

# --- Actions -------------------------------------------------------------------

SCOPE_DEPLOYMENT = "deployment"
SCOPE_SET = "set"
SCOPE_NODE = "node"
SCOPE_COMPONENT = "component"

_EVERY_SCOPE = (SCOPE_DEPLOYMENT, SCOPE_SET, SCOPE_NODE, SCOPE_COMPONENT)

# Each action: the scopes it applies to, its policy class, the set kinds it
# applies to, and its options with what each means. ``deploy`` is of the class
# change until its plan shows it creates or deletes billed objects; then it
# is provision.
ACTIONS = {
    "deploy": {
        "scopes": (SCOPE_DEPLOYMENT,), "class": CLASS_CHANGE, "kinds": cat.KINDS,
        "options": {"remove_nodes": "The node names to remove where a group's count went down."},
        "does": "Completes the plan: creates, changes and deletes what the file asks for.",
    },
    "switchover": {
        "scopes": (SCOPE_SET,), "class": CLASS_OPERATE, "kinds": cat.KINDS,
        "options": {"to": "The node to move the writer to; the best candidate without it."},
        "does": "Moves the writer while all members are up.",
    },
    "failover": {
        "scopes": (SCOPE_SET,), "class": CLASS_OPERATE, "kinds": (cat.KIND_ASYNC,),
        "options": {"to": "The replica to promote; a forced choice needs `confirm`."},
        "does": "Promotes a replica when the primary is gone.",
    },
    "recover": {
        "scopes": (SCOPE_SET,), "class": CLASS_OPERATE, "kinds": (cat.KIND_GALERA,),
        "options": {"from": "The node to bootstrap from, with `confirm`.",
                    "method": "auto, quorum or full."},
        "does": "Restores a set without quorum, or after a full stop.",
    },
    "start": {
        "scopes": _EVERY_SCOPE, "class": CLASS_OPERATE, "kinds": cat.KINDS, "options": {},
        "does": "Starts in the right order.",
    },
    "stop": {
        "scopes": _EVERY_SCOPE, "class": CLASS_OPERATE, "kinds": cat.KINDS, "options": {},
        "does": "Stops in the right order; the writer alone only after a switchover.",
    },
    "restart": {
        "scopes": _EVERY_SCOPE, "class": CLASS_OPERATE, "kinds": cat.KINDS, "options": {},
        "does": "Restarts rolling: readers first, then a switchover, then the old writer.",
    },
    "kill": {
        "scopes": (SCOPE_NODE, SCOPE_COMPONENT), "class": CLASS_OPERATE, "kinds": cat.KINDS, "options": {},
        "does": "Ends a node or component without a clean shutdown, to simulate a failure.",
    },
    "rebuild": {
        "scopes": (SCOPE_NODE,), "class": CLASS_CHANGE, "kinds": cat.KINDS,
        "options": {"donor": "The node to seed from."},
        "does": "Wipes a database node's data and seeds it again.",
    },
    "upgrade": {
        "scopes": (SCOPE_DEPLOYMENT, SCOPE_SET), "class": CLASS_CHANGE, "kinds": cat.KINDS,
        "options": {"version": "The version to upgrade to; the newest of the set's series without it."},
        "does": "Upgrades rolling, to a newer version from the set's package source.",
    },
    "backup": {
        "scopes": (SCOPE_SET,), "class": CLASS_OPERATE, "kinds": cat.KINDS,
        "options": {"bucket": "The S3 bucket.", "endpoint": "The S3 endpoint.", "prefix": "The key prefix."},
        "does": "Dumps the set from a reader to an S3 endpoint.",
    },
    "set_collection": {
        "scopes": (SCOPE_DEPLOYMENT, SCOPE_SET, SCOPE_NODE), "class": CLASS_OPERATE, "kinds": cat.KINDS,
        "options": {"interval": "Seconds between collections.", "duration": "Seconds until the design's value applies again.",
                    "collectors": "The collectors to run meanwhile."},
        "does": "Changes the agents' collection for a time.",
    },
}

# An option every action takes: taking over a lock someone else holds.
COMMON_OPTIONS = {"break_lock": "Take over the deployment's lock from whoever holds it."}

# The actions this version can carry out. Each phase adds what it delivers;
# until then an action is refused as not offered, with the same message a
# target that cannot do it gives.
# The engine's actions by set kind (each kind's module in cluster/ carries
# them out); an action is available where a kind has it.
KIND_ACTIONS = {cat.KIND_ASYNC: frozenset({"switchover", "failover", "rebuild"})}
AVAILABLE_ACTIONS = frozenset().union(*KIND_ACTIONS.values())
# The actions the provisioner does without the engine, on a target whose
# nodes it creates: deploy creates, changes and deletes the vendor objects.
PROVISIONER_ACTIONS = frozenset({"deploy"})


def offered_actions(kind=None, vendor=None) -> list:
    """The actions this version offers on a set of a kind, on a target of a
    vendor; every one it offers where neither is given."""
    if cat.is_managed(vendor):
        return []
    available = AVAILABLE_ACTIONS if kind is None else KIND_ACTIONS.get(kind, frozenset())
    if vendor is not None and not cat.engine_runs(vendor):
        available = frozenset()
    return [name for name, action in ACTIONS.items()
            if (name in available
                or (name in PROVISIONER_ACTIONS and (vendor is None or cat.can_provision(vendor))))
            and (kind is None or kind in action["kinds"])]


# --- The options answer --------------------------------------------------------


def _fields(fields: dict) -> dict:
    """Fields as dba.get_vendor_object_settings_info reports them: by key,
    each with its key, position and the defaults filled in."""
    return {key: {"key": key, "position": position, **sf.DEFAULTS, "group": "general", **details}
            for position, (key, details) in enumerate(fields.items(), 1)}


def options(download_key: bool = False, versions=None) -> dict:
    """What a topology may be built from and what can be done with it.

    Args:
        download_key (bool): Whether a commercial download key is registered.
        versions (dict): Per package source, the latest release of each
            series it publishes for Linux, oldest first; a source not named
            offers none yet.

    Returns:
        dict: ``format``; ``kinds`` and ``reserved_kinds``; ``components``,
        ``package_sources`` (each with the ``versions`` it offers) and
        ``tls_modes``; ``download_key``;
        ``vendors`` (what a target on each takes); ``actions``; ``edits``
        (each edit op with its members). ``available`` says what this
        version can deploy or do yet.
    """
    return {
        "format": FORMAT,
        "kinds": {kind: {"available": kind in cat.AVAILABLE_KINDS, "actions": offered_actions(kind)}
                  for kind in cat.KINDS},
        "reserved_kinds": list(cat.RESERVED_KINDS),
        "components": {
            name: {
                "available": name in cat.AVAILABLE_COMPONENTS,
                "needs_download_key": bool(details.get("key")),
                "set_member": bool(details.get("member")),
                "set_kinds": list(details.get("set_kinds", cat.KINDS)) if details.get("member") else [],
                "needs": {"any_of": list(details["needs"][0]), "description": details["needs"][1]}
                if details.get("needs") else None,
                "single": bool(details.get("single")),
                "with": details.get("with"),
                "settings": _fields(details.get("settings", {})),
            }
            for name, details in cat.COMPONENTS.items()
        },
        "package_sources": {
            name: {"needs_download_key": source["key"], "usable": not source["key"] or download_key,
                   "versions": list((versions or {}).get(name, ()))}
            for name, source in cat.PACKAGE_SOURCES.items()
        },
        "tls_modes": list(cat.TLS_MODES),
        "download_key": bool(download_key),
        "vendors": {
            name: {
                "settings": _fields(vendor["settings"]),
                "group_settings": _fields(vendor["group_settings"]),
                "needs_ssh_key": vendor["ssh_key"],
                "deploys": cat.can_provision(name),
            }
            for name, vendor in cat.VENDORS.items()
        },
        "actions": {
            name: {
                "scopes": list(action["scopes"]),
                "class": action["class"],
                "kinds": list(action["kinds"]),
                "options": {**action["options"], **COMMON_OPTIONS},
                "does": action["does"],
                "available": name in AVAILABLE_ACTIONS or name in PROVISIONER_ACTIONS,
            }
            for name, action in ACTIONS.items()
        },
        "edits": edits.ops(),
    }
