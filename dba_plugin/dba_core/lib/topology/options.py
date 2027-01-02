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

:data:`ACTIONS` is the action table of ``dba.run_action``;
:func:`options` is ``dba.get_topology``'s ``detail: "options"`` answer.
"""

# cSpell:ignore mysqlsh MariaDB

from dba_plugin.dba_core.lib import settings_fields as sf
from dba_plugin.dba_core.lib.packages import service
from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology import edits, needs
from dba_plugin.dba_core.lib.topology.document import FORMAT

# --- Actions -------------------------------------------------------------------

SCOPE_DEPLOYMENT, SCOPE_SET, SCOPE_NODE, SCOPE_COMPONENT = (
    needs.SCOPE_DEPLOYMENT, needs.SCOPE_SET, needs.SCOPE_NODE, needs.SCOPE_COMPONENT)

_EVERY_SCOPE = (SCOPE_DEPLOYMENT, SCOPE_SET, SCOPE_NODE, SCOPE_COMPONENT)

# Each action: the scopes it applies to, the set kinds it applies to, and its
# options with what each means. What it needs, its policy class and the
# scopes this version carries it out for are its row in needs.NEEDS.
ACTIONS = {
    "deploy": {
        "scopes": (SCOPE_DEPLOYMENT,), "kinds": cat.KINDS,
        "options": {"remove_nodes": "The node names to remove where a group's count went down.",
                    "forget_host_keys": "The hosts whose kept SSH host keys to forget - node names, or the jump "
                                        "host as `host:port` - where one was replaced or reinstalled outside a "
                                        "deploy: the next contact accepts its new key."},
        "does": "Completes the plan: creates, changes and deletes what the file asks for.",
    },
    "switchover": {
        "scopes": (SCOPE_SET,), "kinds": cat.KINDS,
        "options": {"to": "The node to move the writer to; the best candidate without it."},
        "does": "Moves the writer: of an async set while all members are up, of a Galera set to any synced member.",
    },
    "failover": {
        "scopes": (SCOPE_SET,), "kinds": cat.KINDS,
        "options": {"to": "The member to give the writes to; a forced choice needs `confirm`."},
        "does": "Names a new writer when the writer is gone: promotes a replica of an async set, gives a synced "
                "member of a Galera set the writes.",
    },
    "recover": {
        "scopes": (SCOPE_SET,), "kinds": (cat.KIND_GALERA,),
        "options": {"from": "The member to recover from, named again in `confirm`: its data wins over the others'.",
                    "method": "`auto` (the default): the cheapest safe way; `quorum`: re-form it on a running member; "
                              "`full`: bootstrap the set from a stopped one."},
        "does": "Restores a set without quorum, or after a full stop.",
    },
    "start": {
        "scopes": _EVERY_SCOPE, "kinds": cat.KINDS, "options": {},
        "does": "Starts in the right order; a stopped Galera set is bootstrapped from its most advanced member.",
    },
    "stop": {
        "scopes": _EVERY_SCOPE, "kinds": cat.KINDS, "options": {},
        "does": "Stops in the right order; the writer alone only after a switchover.",
    },
    "restart": {
        "scopes": _EVERY_SCOPE, "kinds": cat.KINDS, "options": {},
        "does": "Restarts rolling: readers first, then a switchover, then the old writer.",
    },
    "kill": {
        "scopes": (SCOPE_NODE, SCOPE_COMPONENT), "kinds": cat.KINDS, "options": {},
        "does": "Ends a node or component without a clean shutdown, to simulate a failure.",
    },
    "rebuild": {
        "scopes": (SCOPE_NODE,), "kinds": cat.KINDS,
        "options": {"donor": "The node to seed from."},
        "does": "Wipes a database node's data and seeds it again.",
    },
    "upgrade": {
        "scopes": (SCOPE_DEPLOYMENT, SCOPE_SET, SCOPE_COMPONENT), "kinds": cat.KINDS,
        "components": (cat.WORKBENCH,),
        "options": {"version": "The MariaDB release to upgrade sets to, of the series the file asks for; the file's "
                               "pinned release, or the newest of its series, without it."},
        "does": "Upgrades sets rolling to the release the file asks for, within the series the members run, and the "
                "Workbench (the component `<node>/workbench`, or with the whole deployment) to its newest version, "
                "which ends what its users run there.",
    },
    "benchmark": {
        "scopes": (SCOPE_SET,), "kinds": cat.KINDS,
        "options": {"workloads": "The sysbench OLTP workloads to run: `read_only`, `read_write`, `write_only` "
                                 "(all three without it).",
                    "seconds": "How long each workload runs, 10 to 3600 (60 without it).",
                    "threads": "The client threads (twice the writer's cores without it).",
                    "allow_data": "true to run on a set that holds data; the user is asked then, naming its "
                                  "schemas."},
        "does": "Runs sysbench's OLTP workloads against a set from a client apart from its servers - writes on the "
                "writer, reads spread over every member - in a schema and account of its own, dropped afterwards; "
                "the results are kept in the history.",
    },
    "backup": {
        "scopes": (SCOPE_SET,), "kinds": cat.KINDS,
        "options": {"s3_target": "The stored S3 target to dump to (default: default).",
                    "prefix": "The dump's folder in the bucket (default: <deployment>/<set>/<UTC time>).",
                    "threads": "The dump's threads (default 4)."},
        "does": "Dumps the set from a reader to an S3 bucket with the shell's util.dumpInstance; "
                "the dump's location and figures are kept in the history.",
    },
    "restore": {
        "scopes": (SCOPE_SET,), "kinds": cat.KINDS,
        "options": {"s3_target": "The stored S3 target the dump is in (default: the newest backup's, else default).",
                    "prefix": "The dump's folder in the bucket (default: the newest backup of the set in the "
                              "history); another deployment's dump copies that one into the set.",
                    "threads": "The load's threads (default 4).",
                    "replace": "true to drop the objects of the dump the set has already and load them again; "
                               "the user is asked then, and the run is of the destroy class.",
                    "users": "true to load the dump's accounts too, never the deployment's own."},
        "does": "Loads a dump from an S3 bucket into the set's writer with the shell's util.loadDump; the members "
                "get it by replication. Objects the set has already are refused without `replace`.",
    },
    "set_collection": {
        "scopes": (SCOPE_DEPLOYMENT, SCOPE_SET, SCOPE_NODE), "kinds": cat.KINDS,
        "options": {"interval": "Seconds between collections meanwhile, fewer than the design's.",
                    "duration": "For how many seconds, 10 to 86400 (600 without it); 0 ends it now.",
                    "collectors": "Which of the agents' collectors, `node` and `mariadb` (both without it)."},
        "does": "Has the agents collect more often for a time, after which the design's interval applies again by "
                "itself; pick a finer `Resolution` in the dashboards to see it.",
    },
    "update_os": {
        "scopes": (SCOPE_DEPLOYMENT, SCOPE_SET), "kinds": cat.KINDS,
        "options": {},
        "does": "Restarts the servers and reboots the nodes whose installed security updates need it, one at a time: "
                "readers first, then a switchover, then the old writer; the management node last. Stops at a node that "
                "does not come back. A set of one member is down meanwhile.",
    },
    "delete": {
        "scopes": (SCOPE_DEPLOYMENT,), "kinds": cat.KINDS, "breaks_lock": False,
        "options": {"confirm_project": "On a cloud vendor, required: the vendor project the deployment is in.",
                    "delete_data": "true to delete the data volumes too; they are kept without it, and the next "
                                   "deploy of the target takes them again.",
                    "confirm_delete_data": "Required with `delete_data`: the deployment's name again."},
        "does": "Deletes the deployment and everything carrying its label at the vendor; `confirm` must be its "
                "name, `<topology>/<target>`.",
    },
}

# An option every action takes, but one with ``breaks_lock`` False (the
# delete): taking over a lock someone else holds.
COMMON_OPTIONS = {"break_lock": "Take over the deployment's lock from whoever holds it."}


def action_options(name: str) -> dict:
    """The options an action takes, each with what it means."""
    action = ACTIONS[name]
    return {**action["options"], **(COMMON_OPTIONS if action.get("breaks_lock", True) else {})}


def offered_actions(kind=None, vendor=None, capabilities=None, file=None) -> list:
    """The actions offered on a set of a kind, on a target of a vendor
    whose provisioner has ``capabilities`` (:data:`needs.NEEDS`); with
    ``file`` False not those that work only from the project file. What is
    not given is not judged: without any, every action this version
    carries out somewhere."""
    return [name for name, action in ACTIONS.items()
            if (kind is None or kind in action["kinds"]) and (file is not False or not needs.need(name).file)
            and needs.refusal(name, vendor=vendor, kind=kind, capabilities=capabilities) is None]


# --- The options answer --------------------------------------------------------


def _fields(fields: dict) -> dict:
    """Fields as dba.get_vendor_info's settings reports them: by key,
    each with its key, position and the defaults filled in."""
    return {key: {"key": key, "position": position, **sf.DEFAULTS, "group": "general", **details}
            for position, (key, details) in enumerate(fields.items(), 1)}


def _action(name: str, action: dict) -> dict:
    """An action as the options answer it: ``available`` where this version
    carries it out for a set of some kind somewhere."""
    row = needs.need(name)
    return {"scopes": list(action["scopes"]), "class": row.policy, "kinds": list(action["kinds"]),
            "options": action_options(name), "does": action["does"],
            "available": any(needs.refusal(name, kind=kind) is None for kind in action["kinds"]),
            "available_scopes": list(row.scopes),
            **({"components": list(action["components"])} if "components" in action else {})}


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
        ``vendors`` (what a target on each takes); ``actions``;
        ``package_actions`` (those on the package repository); ``edits``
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
        "actions": {name: _action(name, action) for name, action in ACTIONS.items()},
        "package_actions": service.describe_actions(),
        "edits": edits.ops(),
    }
