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

"""What the five topology tools do (dba_plugin/docs/topology-manager-contract.md,
sections 4 to 8): one function per tool, shared by the shell functions and
the MCP tools.

* :func:`get_topology` and :func:`edit_topology` read and change a project
  file. They are complete.
* :func:`get_deployment`, :func:`change_deployment` and
  :func:`delete_deployment` act on a deployment. They check their
  arguments, the confirmations and the policy, and read the store. On a
  target whose nodes the provisioner creates (:mod:`.provider`) the plan,
  the status of the nodes and the resources are read, and ``deploy`` and the
  delete run as tasks holding the deployment's lock. Where the provisioner
  reaches the nodes (containers), the engine (:mod:`.cluster.engine`) plans
  and sets up what runs on them after the provisioner's part, and reads the
  state of the sets for the status; elsewhere the sets are ``unknown``.
  Every other action is refused as not offered yet, with the message a
  target that cannot do it will give.

Every call is checked against the policy (:mod:`.policy`) before any work
starts. The caller says who asks; ``ask`` puts a question to the user where
the policy wants one. The policy and the store are a host's to replace;
without them the default policy and this machine's file store are used.
"""

# cSpell:ignore mysqlsh MariaDB

import contextlib
import getpass
import hashlib
import json
import os
import secrets
import socket
import threading
from datetime import datetime, timedelta, timezone

from dba_plugin.dba_core.lib import api_keys, operations, policy as policy_lib
from dba_plugin.dba_core.lib import provider as provider_lib
from dba_plugin.dba_core.lib import server_packages
from dba_plugin.dba_core.lib.cluster import engine as engine_lib
from dba_plugin.dba_core.lib import store as store_lib
from dba_plugin.dba_core.lib.general import DbaError, NotOffered, as_dict, is_int, quoted
from dba_plugin.dba_core.lib.policy import Caller
from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.lib.topology import edits as edits_lib
from dba_plugin.dba_core.lib.topology import options as options_lib
from dba_plugin.dba_core.lib.topology import status as status_lib
from dba_plugin.dba_core.lib.topology import validation

DETAILS_TOPOLOGY = ("document", "options")
DETAILS_DEPLOYMENT = ("status", "plan", "resources", "history", "logs")
EDIT_ACTIONS = ("create", "edit", "set")
DEFAULT_NODES = 3
DEFAULT_LOG_LINES = 200
DEFAULT_HISTORY = 50
# What the shell's claims and the task metadata call a deployment.
DEPLOYMENT_OBJECT = "deployments"
# A lock runs out this long after it was last renewed (contract section 10.2).
LOCK_LIFETIME = timedelta(minutes=15)
LOCK_RENEW_SECONDS = 60
ENGINE_NOTE = ("Installing and configuring the components comes with the topology engine: deploy creates the "
               "nodes, and nothing runs on them yet.")
ENGINE_SET_SUMMARY = "The state of the set comes with the topology engine."


def published_server_versions(latest: bool = False):
    """The releases server packages are published for on Linux nodes of both
    architectures, oldest first; with ``latest`` one per series. None where
    the shipped index cannot be read, so that a broken plugin install is not
    reported as a bad version."""
    try:
        return server_packages.published_versions(server_packages.LINUX_PLATFORMS, latest=latest)
    except DbaError:
        return None


def _validate(document: dict) -> list:
    """The findings on a document, as the tools report them."""
    return validation.validate(document, download_key=api_keys.download_key_registered(),
                               published=published_server_versions())


def _whole(value, name: str, least: int = 1, most: int | None = None) -> int:
    if not is_int(value) or value < least or (most is not None and value > most):
        limit = f"from {least} to {most}" if most is not None else f"of {least} or more"
        raise DbaError(f"`{name}` must be a whole number {limit}.")
    return value


# --- Project files ---------------------------------------------------------------


def _targets(document: dict) -> dict:
    return as_dict(document.get("targets"))


def _records(store, path: str) -> dict:
    """The records of a project file's deployments, by target: this
    machine's, read once."""
    return {r.get("target"): r for r in store.list_records() if r.get("topology_path") == path}


def _record(document: dict, records: dict, target: str) -> dict | None:
    """A target's deployment record: this machine's, else the one in the file."""
    if target in records:
        return records[target]
    shared = as_dict(document.get("deployments")).get(target)
    return {**shared, "target": target, "topology": document.get("name")} if isinstance(shared, dict) else None


def _topology_answer(path: str, document: dict, records: dict) -> dict:
    findings = _validate(document)
    targets = {}
    for name in _targets(document):
        revision = doc_lib.design_revision(document, name)
        entry = {"deployable": validation.deployable(findings, name), "design_revision": revision,
                 "deployed": False}
        record = _record(document, records, name)
        if record:
            entry.update(deployed=True, deployment_id=record.get("deployment_id"),
                         in_sync=record.get("design_revision") == revision)
        targets[name] = entry
    return {"path": path, "hash": doc_lib.document_hash(document), "document": document,
            "validation": findings, "targets": targets}


def get_topology(topology_path=None, detail=None, *, caller=None, policy=None, store=None) -> dict:
    """``dba.get_topology``: a project file with its validation, or the options.

    Args:
        topology_path (str): The project file; not needed for ``options``.
        detail (str): ``document`` (the default) or ``options``.
        caller (Caller): Who asks.
        policy (Policy): The policy; the default one if None.
        store (Store): The store; this machine's if None.

    Raises:
        DbaError: Refused, or the file cannot be read.
    """
    detail = detail or "document"
    if detail not in DETAILS_TOPOLOGY:
        raise DbaError(f"`detail` is one of {quoted(DETAILS_TOPOLOGY)}.")
    policy_lib.check_call(policy, caller, "dba.get_topology", policy_lib.CLASS_READ)
    if detail == "options":
        return options_lib.options(api_keys.download_key_registered(),
                                   {cat.PACKAGES_COMMUNITY: published_server_versions(latest=True) or []})
    if topology_path is None:
        raise DbaError("Name the topology file with `topology_path`, or ask for `detail: \"options\"`.")
    path = doc_lib.resolve_path(topology_path)
    return _topology_answer(path, doc_lib.load(path), _records(store or store_lib.FileStore(), path))


def _require_base(current: dict, base_hash) -> None:
    if base_hash is None:
        raise DbaError("The file exists, so the change needs the `base_hash` dba.get_topology gave for it.")
    if base_hash != doc_lib.document_hash(current):
        raise DbaError(f"The topology `{current.get('name')}` changed since the version the change was made "
                       "against. Read it again with dba.get_topology.")


def _new_document(topology_path, name, kind, nodes, version) -> tuple:
    if not validation.is_valid_name(name, validation.TOPOLOGY_NAME_LENGTH):
        raise DbaError(f"`name` must be a topology name: lowercase letters, digits and dashes, starting "
                       f"with a letter, at most {validation.TOPOLOGY_NAME_LENGTH} characters.")
    kind = kind or cat.KIND_GALERA
    if kind not in cat.KINDS:
        raise DbaError(f"`kind` is one of {quoted(cat.KINDS)}.")
    nodes = _whole(DEFAULT_NODES if nodes is None else nodes, "nodes")
    if version is None:
        version = server_packages.newest_series()
        if version is None:
            raise DbaError("This version of the plugin publishes no MariaDB server packages for Linux. "
                           "Name the server series with `version`, such as `11.8`.")
    document = doc_lib.new_document(name, version, kind, nodes)
    # The version's rules are validation's: a malformed or unpublished one is refused with its finding.
    for finding in _validate(document):
        if finding["severity"] == validation.ERROR and finding["path"] == validation.pointer("design", "sets", doc_lib.FIRST_SET, "version"):
            raise DbaError(f"{finding['message']} Nothing was written.")
    path = doc_lib.creation_path(topology_path, name)
    if os.path.exists(path):
        raise DbaError(f"{path} exists already. Read it with dba.get_topology, or choose another name.")
    return path, document


def _refuse_set_while_deployed(before: dict, after: dict, deployed: set) -> None:
    """Refuses a whole new document that changes what the edits keep fixed
    while a deployment exists: the names the labels and node names carry,
    the kind and packages of a set, the set of a group and the settings that
    place a deployed target."""
    if not deployed:
        return
    where = quoted(sorted(deployed))

    def refuse(what):
        raise DbaError(f"{what} cannot change while {where} is deployed. Delete the deployment first, "
                       "or keep it. Nothing was written.")

    if after.get("name") != before.get("name"):
        refuse("The name of the topology")
    design_before, design_after = as_dict(before.get("design")), as_dict(after.get("design"))
    sets_before, sets_after = as_dict(design_before.get("sets")), as_dict(design_after.get("sets"))
    for name, current in sets_before.items():
        new = as_dict(sets_after.get(name))
        for key in ("kind", "packages"):
            if name in sets_after and new.get(key) != as_dict(current).get(key):
                refuse(f"The `{key}` of the set `{name}`")
    groups_before, groups_after = as_dict(design_before.get("groups")), as_dict(design_after.get("groups"))
    for name, current in groups_before.items():
        if name in groups_after and as_dict(groups_after[name]).get("set") != as_dict(current).get("set"):
            refuse(f"The set of the group `{name}`")
    targets_after = _targets(after)
    for name in sorted(deployed):
        if name not in targets_after:
            raise DbaError(f"The target `{name}` is deployed, so it cannot be renamed or removed. "
                           "Delete its deployment first. Nothing was written.")
        current, new = as_dict(_targets(before).get(name)), as_dict(targets_after[name])
        for key in sorted(cat.fixed_while_deployed(current.get("vendor"))):
            if new.get(key) != current.get(key):
                raise DbaError(f"The `{key}` of the target `{name}` cannot change while it is deployed. "
                               "Delete the deployment first, or keep it. Nothing was written.")


def edit_topology(action: str, topology_path, *, name=None, kind=None, nodes=None, version=None,
                  edits=None, document=None, base_hash=None, dry_run: bool = False,
                  caller=None, policy=None, store=None) -> dict:
    """``dba.edit_topology``: creates a project file, or changes one.

    Args:
        action (str): ``create``, ``edit`` or ``set``.
        topology_path (str): The project file; for ``create`` also the
            folder to create it in.
        name (str): ``create``: the topology's name.
        kind (str): ``create``: the set's kind, galera by default.
        nodes (int): ``create``: the number of database nodes, 3 by default.
        version (str): ``create``: the server series, such as 11.8, or an
            exact version; the newest series published for Linux if None.
        edits (list): ``edit``: the edits, applied in order, all or nothing.
        document (dict): ``set``: the whole document.
        base_hash (str): ``edit`` and ``set``: the hash the change was made
            against; required when the file exists.
        dry_run (bool): Answer what would be written, and write nothing.
        caller (Caller): Who asks.
        policy (Policy): The policy; the default one if None.
        store (Store): The store; this machine's if None.

    Returns:
        dict: What dba.get_topology answers for the new document, and
        ``changed_targets``, ``written`` and, where there is one, ``notes``.

    Raises:
        DbaError: Refused; nothing was written.
    """
    if action not in EDIT_ACTIONS:
        raise DbaError(f"`action` is one of {quoted(EDIT_ACTIONS)}.")
    policy_lib.check_call(policy, caller, "dba.edit_topology", policy_lib.CLASS_CHANGE, action)
    store = store or store_lib.FileStore()
    if action == "create":
        path, after = _new_document(topology_path, name, kind, nodes, version)
        before, records = None, {}
    else:
        path = doc_lib.resolve_path(topology_path)
        before = doc_lib.load(path) if os.path.exists(path) else None
        if before is not None:
            _require_base(before, base_hash)
        records = _records(store, path)
        if action == "edit":
            if before is None:
                raise DbaError(f"There is no topology file at {path}. Create it with the create action.")
            deployed = {t for t in _targets(before) if _record(before, records, t)}
            after = edits_lib.apply_edits(before, edits, deployed)
        else:
            if not isinstance(document, dict):
                raise DbaError("`document` must be the whole topology document, a JSON object.")
            after = {**document, "deployments": as_dict((before or {}).get("deployments"))}
            if before is not None:
                _refuse_set_while_deployed(before, after, {t for t in _targets(before)
                                                           if _record(before, records, t)})
    note = None
    if not dry_run:
        doc_lib.save(path, after)
        if action == "create":
            note = store_lib.ignore_in_git(os.path.dirname(path))
    answer = _topology_answer(path, after, records)
    answer["changed_targets"] = sorted(
        name for name, entry in answer["targets"].items()
        if before is None or name not in _targets(before)
        or doc_lib.design_revision(before, name) != entry["design_revision"]
    )
    answer["written"] = not dry_run
    if note:
        answer["notes"] = [note]
    return answer


# --- Deployments -----------------------------------------------------------------


class _Deployment:
    """A deployment as a call names it: by a file's target, or by its id."""

    def __init__(self, document, target, record, path=None):
        self.document = document
        self.target = target
        self.record = record
        self.path = path

    @property
    def topology(self) -> str:
        return str(self.document.get("name") if self.document is not None else self.record.get("topology"))

    @property
    def name(self) -> str:
        return f"{self.topology}/{self.target}"

    @property
    def spec(self) -> dict:
        return as_dict(_targets(self.document).get(self.target)) if self.document is not None else {}

    @property
    def vendor(self):
        return self.record.get("vendor") if self.record else self.spec.get("vendor")

    @property
    def project(self):
        return self.record.get("project") if self.record else self.spec.get("project")

    @property
    def deployment_id(self):
        return self.record.get("deployment_id") if self.record else None

    @property
    def vendor_endpoint(self):
        """Where the target's vendor is, for a vendor the target names it
        for - a container target's ``endpoint`` - from the file, else from
        the record; None where the vendor finds it (or stores it with its key)."""
        if self.document is None:
            return (self.record or {}).get("endpoint")
        url = self.spec.get("endpoint") if cat.target_endpoint(self.vendor) else None
        return {"url": url} if url else None

    @property
    def topology_path(self):
        return self.path or (self.record or {}).get("topology_path")

    def sets(self) -> dict:
        return as_dict(as_dict(self.document.get("design")).get("sets")) if self.document is not None else {}

    def labels(self, **more) -> dict:
        labels = {"dba_topology": self.topology, "dba_target": self.target}
        if self.record:
            labels.update(dba_deployment=self.record.get("deployment_id"), dba_project=self.record.get("project"))
        labels.update({k: v for k, v in more.items() if v is not None})
        return labels


def _find(store, topology_path=None, target=None, deployment_id=None, vendor=None, project=None) -> _Deployment:
    if topology_path is not None:
        if target is None:
            raise DbaError("Name the target of the topology with `target`.")
        path = doc_lib.resolve_path(topology_path)
        document = doc_lib.load(path)
        if target not in _targets(document):
            raise DbaError(f"The topology `{document.get('name')}` has no target `{target}`. "
                           f"It has: {quoted(_targets(document)) or 'none'}.")
        return _Deployment(document, target, _record(document, _records(store, path), target), path)
    if deployment_id is None:
        raise DbaError("Name the deployment: `topology_path` and `target`, or `deployment_id`.")
    record = store.get_record(deployment_id)
    if record:
        return _Deployment(None, record.get("target"), record)
    if vendor or project:
        raise NotOffered("Finding a deployment at its vendor by its labels is not available in this version "
                         "yet. Name its project file with `topology_path` and `target`.")
    raise DbaError(f"There is no deployment `{deployment_id}` on this machine. Name its project file with "
                   "`topology_path` and `target`.")


def _open_vendor(deployment: _Deployment, context, shared: bool = False):
    """The vendor of a deployment's target, opened with its project and the
    target settings it takes; with ``shared`` the one the reads share."""
    opened = operations.shared_vendor if shared else operations.open_vendor
    endpoint = deployment.vendor_endpoint
    return opened(deployment.vendor, deployment.project, context, **({"endpoint": endpoint} if endpoint else {}))


def _provider(vendor, deployment_id: str):
    """The provisioner of a deployment: the vendor's own where it names
    one (containers), else the one over the VMs of the vendor contract."""
    return (getattr(vendor, "node_provider", None) or provider_lib.NodeProvider)(vendor, deployment_id)


def _not_offered(what: str) -> NotOffered:
    return NotOffered(f"{what} is not available in this version yet: it comes with the topology engine.")


def _require_provisioned(deployment: _Deployment, what: str) -> None:
    """Refuses what needs the provisioner on a target whose nodes it does not create."""
    if not cat.can_provision(deployment.vendor):
        raise _not_offered(f"{what} on `{deployment.vendor}`")


def _deployment_id(deployment: _Deployment, vendor) -> str:
    """The deployment's id: its record's, else that of the objects its
    target's labels carry at the vendor - volumes a delete kept - else the
    one derived from the target.

    A new id follows from what the target's objects are named and labelled
    with (vendor, project, topology, target), so two first deploys of one
    target - from copies of the file, or from two machines - get the same
    id, contend on its lock and find each other's objects by its label.
    """
    return (deployment.deployment_id
            or provider_lib.labelled_deployment(vendor, deployment.topology, deployment.target)
            or new_deployment_id(deployment.vendor, deployment.project, deployment.topology, deployment.target))


def new_deployment_id(vendor: str, project, topology: str, target: str) -> str:
    """The id of a target's first deployment.

    Args:
        vendor (str): The target's vendor.
        project: The vendor project, None for the default one.
        topology (str): The topology's name.
        target (str): The target's name.

    Returns:
        str: ``dp-`` and 8 hex digits.
    """
    named = json.dumps([vendor, project, topology, target], separators=(",", ":"))
    return f"dp-{hashlib.sha256(named.encode('utf-8')).hexdigest()[:8]}"


def _lock_caller(lock: dict) -> dict:
    return {"user": lock.get("holder"), "kind": lock.get("kind")}


def _expiry() -> str:
    return store_lib.timestamp(datetime.now(timezone.utc) + LOCK_LIFETIME)


def _operation(lock) -> dict | None:
    """The running operation a lock tells of, or None where it is gone or ran out."""
    if not lock or store_lib.lock_expired(lock):
        return None
    return {"action": lock.get("action"), "task_id": lock.get("task_id"), "started": lock.get("started"),
            "caller": _lock_caller(lock)}


def _engine_runs(provider) -> bool:
    """Whether the engine runs on a deployment's nodes: the provisioner
    reaches them (containers; VMs once SSH access exists)."""
    try:
        return provider_lib.CAP_NODE_ACCESS in provider.capabilities()
    except NotOffered:
        return False


def _set_kinds(deployment: _Deployment, record=None) -> dict:
    """The deployment's sets, by name: the design's where the file is at
    hand, else each with the kind the record remembers."""
    if deployment.document is not None:
        return deployment.sets()
    return {name: {"kind": kind} for name, kind in as_dict((record or deployment.record or {}).get("sets")).items()}


def _status(deployment: _Deployment, deployment_id: str, provider, lock, design_revision, record=None) -> dict:
    """A deployment's status: its nodes as the provisioner reads them, with
    what the design puts on them, and - where the engine runs on them - the
    sets and components it reads from the nodes; elsewhere those are
    ``unknown``."""
    document = deployment.document
    file_revision, counts = ((doc_lib.design_revision(document, deployment.target),
                              doc_lib.group_counts(document, deployment.target))
                             if document is not None else (None, None))
    nodes = provider.nodes()
    engine = _engine_runs(provider)
    readings = None
    if engine:
        with engine_lib.Nodes(nodes, provider.access) as handles:
            readings = engine_lib.read(_set_kinds(deployment, record), handles)
    answer = status_lib.build(
        deployment_id=deployment_id, name=deployment.name, vendor=deployment.vendor,
        vendor_name=provider.vendor.display_name, deployed_revision=design_revision, file_revision=file_revision,
        read_at=store_lib.timestamp(), operation=_operation(lock), nodes=nodes, group_counts=counts,
        sets=deployment.sets(), readings=readings)
    for name, entry in answer["sets"].items():
        if not engine or engine_lib.handler(entry["kind"]) is None:
            entry["summary"] = ENGINE_SET_SUMMARY
    return answer


def _planned_nodes(document: dict, plan) -> list:
    """The nodes a provisioner's plan creates or makes again, with the set
    and components the design gives their group."""
    groups = as_dict(as_dict(document.get("design")).get("groups"))
    planned = {}
    for change in plan.changes:
        if change.node and change.op in (provider_lib.OP_CREATE, provider_lib.OP_REPLACE) and change.node == change.name:
            group = as_dict(groups.get(change.group))
            planned[change.node] = {"name": change.node, "group": change.group, "set": group.get("set"),
                                    "components": list(group.get("components") or [])}
    return list(planned.values())


def _removed_nodes(plan) -> list:
    """The nodes a provisioner's plan deletes."""
    return [c.node for c in plan.changes if c.node and c.op == provider_lib.OP_DELETE and c.node == c.name]


def _plan(deployment: _Deployment, provider, store, remove_nodes=None, ignore_lock=False) -> tuple:
    """The plan of a file's target, as ``detail: "plan"`` answers it, and
    the provider's :class:`Plan` - None where something blocks it."""
    document, target = deployment.document, deployment.target
    revision = doc_lib.design_revision(document, target)
    findings = _validate(document)
    blocked = [{"what": "validation", "path": f["path"], "message": f["message"]}
               for f in validation.blocking(findings, target)]
    lock = None if ignore_lock or deployment.deployment_id is None else store.get_lock(deployment.deployment_id)
    if _operation(lock):
        blocked.append({"what": "lock", "message": f"{store_lib.lock_text(lock)}. {store_lib.LOCK_HELD_HINT}"})
    plan = None if blocked else provider.plan(document, target, remove_nodes)
    if plan is not None:
        blocked += plan.blocked
    engine_changes, engine_not_applied = [], []
    if plan is not None and not blocked:
        if _engine_runs(provider):
            removed = _removed_nodes(plan)
            with engine_lib.Nodes(provider.nodes(), provider.access) as handles:
                engine_changes, engine_not_applied = engine_lib.plan(deployment.sets(), handles,
                                                                     _planned_nodes(document, plan), removed)
                blocked += [{"what": "writer", "name": name, "message": (
                    f"`{name}` is a writer and would be removed: move the writer with the switchover action "
                    "first, or name other nodes in `remove_nodes`.")}
                    for name in engine_lib.writers(deployment.sets(), handles, removed)]
        else:
            engine_not_applied = [{"what": "components", "name": deployment.name, "message": ENGINE_NOTE}]
    deployed = (deployment.record or {}).get("design_revision")
    answer = {
        "deployment_id": deployment.deployment_id,
        "name": deployment.name,
        "design_revision": {"deployed": deployed, "file": revision},
        "in_sync": bool(plan is not None and deployed == revision and not plan.changes and not engine_changes),
        "action_class": policy_lib.CLASS_PROVISION if plan is not None and plan.billed else policy_lib.CLASS_CHANGE,
        "changes": ([change.as_dict() for change in plan.changes] + engine_changes) if plan is not None else [],
        "not_applied": [*plan.not_applied, *engine_not_applied] if plan is not None else [],
        "blocked": blocked,
    }
    return answer, plan


def get_deployment(topology_path=None, target=None, deployment_id=None, *, vendor=None, project=None,
                   detail=None, component=None, lines=None, limit=None, before=None,
                   caller=None, policy=None, store=None, context=api_keys.CONTEXT_GUI) -> dict:
    """``dba.get_deployment``: a deployment's status, plan, resources, history
    or logs; or, without a deployment named, the list of this machine's.

    Args:
        topology_path (str): The project file, with ``target``.
        target (str): The target whose deployment is meant.
        deployment_id (str): Or the deployment's id.
        vendor (str): With ``project``: where to look for a deployment by id.
        project (str): The vendor project.
        detail (str): ``status`` (the default), ``plan``, ``resources``,
            ``history`` or ``logs``.
        component (str): ``logs``: the component instance id.
        lines (int): ``logs``: how many lines, 200 by default.
        limit (int): ``history``: how many records, 50 by default.
        before (str): ``history``: only records older than this one.
        caller (Caller): Who asks.
        policy (Policy): The policy; the default one if None.
        store (Store): The store; this machine's if None.
        context (str): Whose vendor API keys to use.

    Raises:
        DbaError: Refused, or not offered yet.
    """
    detail = detail or "status"
    if detail not in DETAILS_DEPLOYMENT:
        raise DbaError(f"`detail` is one of {quoted(DETAILS_DEPLOYMENT)}.")
    policy_lib.check_call(policy, caller, "dba.get_deployment", policy_lib.CLASS_READ, detail)
    store = store or store_lib.FileStore()
    if topology_path is None and deployment_id is None:
        if target is not None:
            raise DbaError("`target` needs the `topology_path` of its topology.")
        if vendor or project:
            raise NotOffered("Listing the deployments at a vendor is not available in this version yet. "
                             "Leave out `vendor` and `project` to list those of this machine.")
        return {"deployments": [{**r, "name": f"{r.get('topology')}/{r.get('target')}"}
                                for r in store.list_records()]}

    deployment = _find(store, topology_path, target, deployment_id, vendor, project)
    base = {"deployment_id": deployment.deployment_id, "name": deployment.name}
    deployed = deployment.record is not None
    if detail == "history":
        limit = _whole(DEFAULT_HISTORY if limit is None else limit, "limit", most=store_lib.HISTORY_LIMIT)
        # A deployment recorded only in the file was made on another machine,
        # which keeps its history.
        if not deployed or store.get_record(deployment.deployment_id) is None:
            return {**base, "records": [], "more": False}
        records = store.list_history(deployment.deployment_id, limit=limit + 1, before=before)
        return {**base, "records": records[:limit], "more": len(records) > limit}
    if detail == "logs":
        if not isinstance(component, str) or "/" not in component:
            raise DbaError("`logs` needs the `component` instance id, such as `shop-test-db-1/mariadb`.")
        _whole(DEFAULT_LOG_LINES if lines is None else lines, "lines")
        if not deployed:
            raise DbaError(f"`{deployment.name}` is not deployed, so it has no logs.")
        raise _not_offered("Reading the logs of a component")
    if detail == "plan":
        if deployment.document is None:
            raise DbaError("The plan compares the project file with what exists; name the file with "
                           "`topology_path` and `target`.")
        _require_provisioned(deployment, "The plan of a deployment")
        vendor = _open_vendor(deployment, context, shared=True)
        # a target not deployed is planned against what its kept volumes left
        return _plan(deployment, _provider(vendor, _deployment_id(deployment, vendor)), store)[0]
    if not deployed:
        if detail == "resources":
            return {**base, "resources": {}}
        return status_lib.not_deployed(deployment.name, deployment.vendor,
                                       doc_lib.design_revision(deployment.document, deployment.target),
                                       store_lib.timestamp())
    _require_provisioned(deployment, f"The {detail} of a deployment")
    vendor = _open_vendor(deployment, context, shared=True)
    provider = _provider(vendor, deployment.deployment_id)
    if detail == "resources":
        return {**base, "resources": provider.resources()}
    return _status(deployment, deployment.deployment_id, provider, store.get_lock(deployment.deployment_id),
                   deployment.record.get("design_revision"))


def _scope_text(scopes) -> str:
    return " or ".join("the deployment" if scope == options_lib.SCOPE_DEPLOYMENT else f"a {scope}"
                       for scope in scopes)


def _scope(deployment: _Deployment, action: str, set_name, node, component) -> tuple:
    """The set a call is about, and its kind, once the scope it names - the
    deployment, a set, a node or a component - is checked against the action
    and the topology."""
    spec = options_lib.ACTIONS[action]
    sets = deployment.sets()
    named = None
    if component is not None:
        scope = options_lib.SCOPE_COMPONENT
        named, _, part = str(component).partition("/")
        if not named or part not in cat.COMPONENTS:
            raise DbaError("`component` is a component instance id: the node and the component, such as "
                           "`shop-test-db-1/mariadb`.")
    elif node is not None:
        scope, named = options_lib.SCOPE_NODE, node
    elif set_name is not None:
        scope = options_lib.SCOPE_SET
    elif options_lib.SCOPE_DEPLOYMENT in spec["scopes"]:
        scope = options_lib.SCOPE_DEPLOYMENT
    elif options_lib.SCOPE_SET in spec["scopes"] and len(sets) == 1:
        scope, set_name = options_lib.SCOPE_SET, next(iter(sets))
    elif options_lib.SCOPE_SET in spec["scopes"] and deployment.document is None:
        # Named by id, without its file: the deployment knows its one set.
        scope = options_lib.SCOPE_SET
    elif options_lib.SCOPE_SET in spec["scopes"]:
        raise DbaError(f"Name the database set `{action}` applies to with `set`.")
    else:
        raise DbaError(f"`{action}` applies to {_scope_text(spec['scopes'])}; name it.")
    if scope not in spec["scopes"]:
        raise DbaError(f"`{action}` applies to {_scope_text(spec['scopes'])}, not to a {scope}.")

    kind = None
    if set_name is not None and deployment.document is not None:
        if set_name not in sets:
            raise DbaError(f"The topology has no database set `{set_name}`. It has: {quoted(sets) or 'none'}.")
        kind = as_dict(sets[set_name]).get("kind")
        if kind in cat.KINDS and kind not in spec["kinds"]:
            raise DbaError(f"`{action}` applies to {quoted(spec['kinds'])} sets, and `{set_name}` is `{kind}`.")
    if named is not None:
        prefix = f"{deployment.topology}-{deployment.target}-"
        if not isinstance(named, str) or not named.startswith(prefix):
            raise DbaError(f"The nodes of `{deployment.name}` are named `{prefix}<group>-<index>`; "
                           f"`{named}` is none of them.")
    return set_name, kind


def _lock(store, deployment_id: str, caller, action: str, break_lock: bool) -> tuple:
    """Takes the deployment's lock; returns it and the lock it replaced."""
    caller = caller or Caller()
    lock = {"token": secrets.token_hex(8), "holder": f"{caller.user or getpass.getuser()}@{socket.gethostname()}",
            "kind": caller.kind, "action": action, "task_id": None, "started": store_lib.timestamp(),
            "expires": _expiry()}
    return lock, store.take_lock(deployment_id, lock, break_lock=break_lock)


@contextlib.contextmanager
def _renewing(store, deployment_id: str, token: str):
    """Renews the lock every :data:`LOCK_RENEW_SECONDS` while the block runs,
    so that the lock of a running operation never runs out; a renewal that
    fails is tried again at the next turn."""
    stop = threading.Event()

    def renew():
        while not stop.wait(LOCK_RENEW_SECONDS):
            try:
                store.update_lock(deployment_id, token, {"expires": _expiry()})
            except DbaError:
                pass  # the lock has 15 minutes; the next turn tries again

    thread = threading.Thread(target=renew, name=f"dba-lock-{deployment_id}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        # a renewal under way ends before the lock is released, so that it
        # cannot write the released lock back
        thread.join()


def _run_locked(action: str, title: str, deployment_id: str, vendor, project, store, caller, owner, work, *,
                break_lock: bool = False, finish=None) -> dict:
    """Takes the deployment's lock and starts a task ``<action>_deployment``
    running ``work(task)`` under it, with a history record; the lock goes
    when the task ends.

    ``work`` returns the task's result, whose ``summary`` the history keeps.
    ``finish()`` runs once the history says the work succeeded.
    """
    try:
        lock, replaced = _lock(store, deployment_id, caller, action, break_lock)
    except BaseException:
        vendor.close()  # the task that would own it never starts
        raise
    token = lock["token"]

    def run(task, claim):
        record = {"action": action, "scope": {}, "caller": _lock_caller(lock), "started": store_lib.timestamp(),
                  "finished": None, "status": "running", "summary": None, "task_id": task.id}
        if replaced is not None:
            record["lock_taken_over"] = {key: replaced.get(key) for key in ("holder", "action", "task_id", "started")}
        try:
            history = store.append_history(deployment_id, record)
            try:
                with _renewing(store, deployment_id, token):
                    result = work(task)
            except BaseException as e:
                cancelled = isinstance(e, operations.task_manager.TaskCancelled)
                store.update_history(deployment_id, history, {"status": "cancelled" if cancelled else "failed",
                                                              "finished": store_lib.timestamp(), "summary": str(e)})
                raise
            store.update_history(deployment_id, history, {"status": "succeeded", "finished": store_lib.timestamp(),
                                                          "summary": result.get("summary"),
                                                          **({"stages": result["stages"]} if result.get("stages")
                                                             else {})})
            if finish is not None:
                try:
                    finish()
                except BaseException as e:
                    # the record is still there when finish fails, and the history with it
                    store.update_history(deployment_id, history, {"status": "failed", "summary": str(e)})
                    raise
            return result
        finally:
            store.release_lock(deployment_id, token)

    try:
        started = operations.start_task(f"{action}_deployment", title, owner, vendor, project, DEPLOYMENT_OBJECT,
                                        deployment_id, run)
    except BaseException:
        store.release_lock(deployment_id, token)
        raise
    try:
        store.update_lock(deployment_id, token, {"task_id": started["task_id"]})
    except DbaError:
        pass  # the task runs, and holds the lock, whether or not the lock names it
    return started


def _remember(store, deployment: _Deployment, deployment_id: str) -> None:
    """Puts the deployment's record in this machine's store - from the file
    where a colleague made it, or new at its first deploy - so that its
    history has a place."""
    if store.get_record(deployment_id) is None:
        endpoint = deployment.vendor_endpoint
        store.put_record(deployment_id, {
            "topology": deployment.topology, "target": deployment.target, "vendor": deployment.vendor,
            "project": deployment.project, "topology_path": deployment.topology_path,
            "design_revision": (deployment.record or {}).get("design_revision"),
            "created": store_lib.timestamp(), **({"endpoint": endpoint} if endpoint else {})})


def _write_file_entry(path: str, target: str, entry, only_if_id=None) -> None:
    """Sets a target's ``deployments`` entry in the project file as it is
    now, so that a colleague's shell finds the deployment; with None removes
    it - with ``only_if_id`` only where it names that deployment."""
    if not path or not os.path.exists(path):
        return
    document = doc_lib.load(path)
    current = as_dict(document.get("deployments"))
    if only_if_id is not None and as_dict(current.get(target)).get("deployment_id") != only_if_id:
        return
    deployments = {name: value for name, value in current.items() if name != target}
    if entry is not None:
        deployments[target] = entry
    if deployments != current:
        doc_lib.save(path, {**document, "deployments": deployments})


def _changes_text(plan) -> str:
    """What a plan will do, as the first message of a deploy says it."""
    counts = {}
    for change in plan.changes:
        what = provider_lib.singular(change.object_type)
        counts.setdefault(change.op, {}).setdefault(what, 0)
        counts[change.op][what] += 1
    if not counts:
        return "Everything the file asks for exists; nothing to change."
    verbs = {"create": "Creating", "delete": "Deleting", "replace": "Replacing", "resize": "Growing",
             "update": "Updating", "relabel": "Relabelling"}
    return " ".join(
        f"{verbs.get(op, op)} " + ", ".join(f"{n} {what}{'s' if n > 1 else ''}" for what, n in whats.items()) + "."
        for op, whats in counts.items())


def _deploy(deployment: _Deployment, options: dict, caller, policy, ask, store, context, owner) -> dict:
    remove_nodes = options.get("remove_nodes")
    if remove_nodes is not None and (not isinstance(remove_nodes, list)
                                     or not all(isinstance(n, str) for n in remove_nodes)):
        raise DbaError("`remove_nodes` is a list of node names.")
    break_lock = options.get("break_lock") is True
    vendor = _open_vendor(deployment, context)
    try:
        deployment_id = _deployment_id(deployment, vendor)
        provider = _provider(vendor, deployment_id)
        answer, plan = _plan(deployment, provider, store, remove_nodes, ignore_lock=True)
        if answer["blocked"]:
            raise DbaError(f"`{deployment.name}` cannot be deployed: "
                           + " ".join(b["message"] for b in answer["blocked"]))
        # checked again, now that the plan says whether it creates or deletes billed objects
        policy_lib.check_call(policy, caller, "dba.change_deployment", answer["action_class"], "deploy",
                              labels=deployment.labels(dba_deployment=deployment_id), ask=ask,
                              billed=plan.billed)
        _remember(store, deployment, deployment_id)
    except BaseException:
        vendor.close()
        raise
    revision = answer["design_revision"]["file"]
    entry = {"deployment_id": deployment_id, "vendor": deployment.vendor, "project": deployment.project}

    def work(task):
        # planned again under the lock: what exists may have changed while
        # the user was asked or another operation held the lock
        current = provider.plan(deployment.document, deployment.target, remove_nodes)
        if [c.as_dict() for c in current.changes] != [c.as_dict() for c in plan.changes]:
            raise DbaError(f"What exists of `{deployment.name}` changed since the deploy was planned. "
                           "Read the plan again and deploy again.")
        task.message(_changes_text(plan))
        provider.apply(plan.changes, task)
        engine = _engine_runs(provider)
        stages = []
        if engine:
            stages = _engine_deploy(task, store, deployment, deployment_id, provider)
        store.put_record(deployment_id, {**store.get_record(deployment_id), "design_revision": revision,
                                         "sets": {name: as_dict(spec).get("kind")
                                                  for name, spec in deployment.sets().items()}})
        # the file names the deployment once one is made: until then this
        # machine's record, and the labels at the vendor, find it. A local
        # deployment - containers - is this machine's alone.
        if not cat.is_local(deployment.vendor):
            _write_file_entry(deployment.topology_path, deployment.target, {**entry, "design_revision": revision})
        status = _status(deployment, deployment_id, provider, None, revision)
        nodes = len(status["nodes"])
        summary = f"`{deployment.name}` has {nodes} node{'s' if nodes != 1 else ''} at {vendor.display_name}"
        summary += (f"; it is {status['state']}." if engine else ". " + ENGINE_NOTE)
        return {**status, "summary": summary, "stages": stages}

    # A record made for a task that then does not start stays, as it does
    # for a deploy that fails: another first deploy of the target has the
    # same id and may run with it, its history kept through it. Deploying
    # again completes the target; delete_deployment removes it.
    return _run_locked("deploy", f"Deploy {deployment.name} to {vendor.display_name}", deployment_id, vendor,
                       deployment.project, store, caller, owner, work, break_lock=break_lock)


def _engine_deploy(task, store, deployment: _Deployment, deployment_id: str, provider) -> list:
    """The engine's part of a deploy: what runs on the nodes, set up after
    the provisioner made them. The server ids it gives are remembered in
    the record as soon as they are given. Answers the stages it ran."""
    def remember(server_ids):
        store.put_record(deployment_id, {**store.get_record(deployment_id), "server_ids": server_ids})

    with engine_lib.Nodes(provider.nodes(), provider.access) as handles:
        outcome = engine_lib.deploy(task, deployment.sets(), handles,
                                    remembered=as_dict((store.get_record(deployment_id) or {}).get("server_ids")),
                                    remember=remember)
    for entry in outcome.not_applied:
        task.message(entry["message"], "warning")
    return outcome.stages


def change_deployment(action: str, topology_path=None, target=None, deployment_id=None, *, set_name=None,
                      node=None, component=None, options=None, confirm=None, caller=None, policy=None,
                      ask=None, store=None, context=api_keys.CONTEXT_GUI, owner=None) -> dict:
    """``dba.change_deployment``: starts an action on a deployment, a set, a
    node or a component, as a task.

    Args:
        action (str): One of the actions of options.ACTIONS.
        topology_path (str): The project file, with ``target``.
        target (str): The target whose deployment is meant.
        deployment_id (str): Or the deployment's id; not for deploy and upgrade.
        set_name (str): The set; may be left out while there is one.
        node (str): The node.
        component (str): The component instance id.
        options (dict): The action's options.
        confirm (str): For a forced choice: the name of the node chosen.
        caller (Caller): Who asks.
        policy (Policy): The policy; the default one if None.
        ask: ``ask(message) -> bool``, putting a question to the user.
        store (Store): The store; this machine's if None.
        context (str): Whose vendor API keys to use.
        owner: Who starts the task, as the task manager compares owners.

    Returns:
        dict: The task's ``task_id`` and ``status``.

    Raises:
        DbaError: Refused, or not offered.
    """
    if action not in options_lib.ACTIONS:
        raise DbaError(f"`{action}` is no action. Use one of {quoted(options_lib.ACTIONS)}.")
    spec = options_lib.ACTIONS[action]
    options = options or {}
    if not isinstance(options, dict):
        raise DbaError("`options` must be a JSON object.")
    allowed = {**spec["options"], **options_lib.COMMON_OPTIONS}
    unknown = sorted(set(options) - set(allowed))
    if unknown:
        raise DbaError(f"`{action}` takes the options {quoted(allowed)}, not {quoted(unknown)}.")
    if confirm is not None and not isinstance(confirm, str):
        raise DbaError("`confirm` is the name of the node chosen.")
    if action in ("deploy", "upgrade") and topology_path is None:
        raise DbaError(f"`{action}` works from the project file; name it with `topology_path` and `target`.")

    store = store or store_lib.FileStore()
    deployment = _find(store, topology_path, target, deployment_id)
    set_name, kind = _scope(deployment, action, set_name, node, component)
    if deployment.record is None and action != "deploy":
        raise DbaError(f"`{deployment.name}` is not deployed. Deploy it first with the deploy action.")
    policy_lib.check_call(policy, caller, "dba.change_deployment", spec["class"], action,
                          labels=deployment.labels(dba_set=set_name), ask=ask)

    if cat.is_managed(deployment.vendor):
        raise NotOffered(f"`{deployment.name}` is a service its vendor runs: `{action}` is done there, in "
                         "the vendor's console or with dba.update_vendor_object.")
    offered = options_lib.offered_actions(kind, deployment.vendor)
    if action not in offered:
        raise NotOffered(f"`{action}` is not offered for `{deployment.name}`. "
                         + (f"Offered: {quoted(offered)}." if offered else
                            "This version offers no actions yet: they come with the topology engine."))
    if action == "deploy":
        return _deploy(deployment, options, caller, policy, ask, store, context, owner)
    if action in options_lib.AVAILABLE_ACTIONS:
        return _engine_action(deployment, action, set_name, node, options, confirm, caller, store, context,
                              owner)
    raise _not_offered(f"`{action}`")


def _action_set(deployment: _Deployment, provider, action: str, set_name, node) -> tuple:
    """The set an engine action works on, with its design (``kind`` at
    least): the one named, the node's, or the deployment's only one."""
    sets = _set_kinds(deployment)
    if node is not None:
        found = [n for n in provider.nodes() if n["name"] == node]
        if not found:
            raise DbaError(f"`{deployment.name}` has no node `{node}`.")
        set_name = found[0].get("set")
        if not set_name or cat.MARIADB not in (found[0].get("components") or []):
            raise DbaError(f"`{node}` is no database member of a set; `{action}` works on those.")
    elif set_name is None:
        if len(sets) != 1:
            raise DbaError(f"Name the database set `{action}` applies to with `set`.")
        set_name = next(iter(sets))
    if set_name not in sets:
        raise DbaError(f"`{deployment.name}` has no database set `{set_name}`.")
    return set_name, as_dict(sets[set_name])


def _engine_action(deployment: _Deployment, action: str, set_name, node, options: dict, confirm, caller, store,
                   context, owner) -> dict:
    """An action the engine carries out on a set or a node (contract 7.1),
    as a task under the deployment's lock."""
    vendor = _open_vendor(deployment, context)
    try:
        provider = _provider(vendor, deployment.deployment_id)
        if not _engine_runs(provider):
            raise NotOffered(f"`{action}` is not offered for `{deployment.name}`: the engine does not reach its "
                             f"nodes at {vendor.display_name} yet.")
        set_name, spec = _action_set(deployment, provider, action, set_name, node)
        if action not in engine_lib.actions(spec.get("kind")):
            raise NotOffered(f"`{action}` is not offered for sets of the kind `{spec.get('kind')}` yet. Offered: "
                             f"{quoted(engine_lib.actions(spec.get('kind'))) or 'none'}.")
    except BaseException:
        vendor.close()
        raise
    deployment_id = deployment.deployment_id
    action_options = {k: v for k, v in options.items() if k not in options_lib.COMMON_OPTIONS}

    def work(task):
        with engine_lib.Nodes(provider.nodes(), provider.access) as handles:
            outcome = engine_lib.act(task, action, set_name, spec, handles, node=node, options=action_options,
                                     confirm=confirm)
        status = _status(deployment, deployment_id, provider, None, deployment.record.get("design_revision"))
        return {**status, "summary": outcome.summary, "stages": outcome.stages}

    what = f"{node} of {deployment.name}" if node else f"`{set_name}` of {deployment.name}"
    return _run_locked(action, f"{action.capitalize()} {what}", deployment_id, vendor, deployment.project, store,
                       caller, owner, work, break_lock=options.get("break_lock") is True)


def delete_deployment(topology_path=None, target=None, deployment_id=None, *, confirm=None,
                      confirm_project=None, delete_data: bool = False, confirm_delete_data=None,
                      caller=None, policy=None, ask=None, store=None, context=api_keys.CONTEXT_GUI,
                      owner=None) -> dict:
    """``dba.delete_deployment``: starts deleting a deployment, as a task.

    Everything carrying its label at the vendor is deleted, the data volumes
    only with ``delete_data``; the record, the file's entry and the lock go
    last, the history stays.

    Args:
        topology_path (str): The project file, with ``target``.
        target (str): The target whose deployment is meant.
        deployment_id (str): Or the deployment's id.
        confirm (str): The deployment's name, ``<topology>/<target>``.
        confirm_project (str): On a vendor with projects: the vendor project.
        delete_data (bool): Also delete the data volumes.
        confirm_delete_data (str): With delete_data: the name again.
        caller (Caller): Who asks.
        policy (Policy): The policy; the default one if None.
        ask: ``ask(message) -> bool``, putting a question to the user.
        store (Store): The store; this machine's if None.
        context (str): Whose vendor API keys to use.
        owner: Who starts the task, as the task manager compares owners.

    Returns:
        dict: The task's ``task_id`` and ``status``.

    Raises:
        DbaError: Refused, or not offered.
    """
    store = store or store_lib.FileStore()
    deployment = _find(store, topology_path, target, deployment_id)
    if deployment.record is None:
        raise DbaError(f"`{deployment.name}` is not deployed; there is nothing to delete.")
    project = deployment.record.get("project")
    wrong = []
    if confirm != deployment.name:
        wrong.append(f"`confirm`: \"{deployment.name}\"")
    if cat.has_projects(deployment.vendor) and confirm_project != project:
        wrong.append(f"`confirm_project`: \"{project}\"")
    if delete_data and confirm_delete_data != deployment.name:
        wrong.append(f"`confirm_delete_data`: \"{deployment.name}\"")
    if wrong:
        raise DbaError(f"To delete `{deployment.name}`, pass {' and '.join(wrong)}. Everything carrying its "
                       "label at the vendor is deleted" + (", its data volumes included." if delete_data else
                                                         "; its data volumes are kept."))
    policy_lib.check_call(policy, caller, "dba.delete_deployment", policy_lib.CLASS_DESTROY, "delete",
                          labels=deployment.labels(), ask=ask)
    _require_provisioned(deployment, "Deleting a deployment")
    deployment_id = deployment.deployment_id
    vendor = _open_vendor(deployment, context)
    try:
        _remember(store, deployment, deployment_id)
    except BaseException:
        vendor.close()
        raise
    provider = _provider(vendor, deployment_id)

    def work(task):
        kept = provider.destroy(task, keep_volumes=not delete_data)
        summary = (f"`{deployment.name}` is deleted at {vendor.display_name}"
                   + (f"; its data volumes {quoted(kept)} are kept, and the next deploy of the target takes them "
                      "again." if kept else "."))
        return {"deployment_id": deployment_id, "name": deployment.name, "kept_volumes": kept, "summary": summary}

    def finish():
        # the record and the file's entry go last: the history is found through the record
        _write_file_entry(deployment.topology_path, deployment.target, None, only_if_id=deployment_id)
        store.delete_record(deployment_id)

    return _run_locked("delete", f"Delete {deployment.name} at {vendor.display_name}", deployment_id, vendor,
                       project, store, caller, owner, work, finish=finish)
