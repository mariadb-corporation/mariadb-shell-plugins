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
  arguments, the confirmations and the policy, and read the store; what
  needs the provisioner or the engine - the plan, a deployment's status and
  resources, every action - is refused as not offered yet, with the message
  a target that cannot do it will give.

Every call is checked against the policy (:mod:`.policy`) before any work
starts. The caller says who asks; ``ask`` puts a question to the user where
the policy wants one. The policy and the store are a host's to replace;
without them the default policy and this machine's file store are used.
"""

# cSpell:ignore mysqlsh MariaDB

import os
from datetime import datetime, timezone

from dba_plugin.dba_core.lib import policy as policy_lib
from dba_plugin.dba_core.lib import store as store_lib
from dba_plugin.dba_core.lib.general import DbaError, as_dict, is_int, quoted
from dba_plugin.dba_core.lib.policy import Caller, DefaultPolicy, PolicyRequest
from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.lib.topology import edits as edits_lib
from dba_plugin.dba_core.lib.topology import options as options_lib
from dba_plugin.dba_core.lib.topology import validation

DETAILS_TOPOLOGY = ("document", "options")
DETAILS_DEPLOYMENT = ("status", "plan", "resources", "history", "logs")
EDIT_ACTIONS = ("create", "edit", "set")
DEFAULT_NODES = 3
DEFAULT_LOG_LINES = 200
DEFAULT_HISTORY = 50


class NotOffered(DbaError):
    """Something this version, or this target, does not offer."""


def download_key_registered() -> bool:
    """Whether a commercial download key is registered. None can be yet: the
    key and the commercial packages come in a later phase."""
    return False


def _check(policy, caller, tool, action_class, action=None, labels=None, ask=None) -> None:
    policy_lib.enforce(
        policy or DefaultPolicy(),
        PolicyRequest(caller=caller or Caller(), tool=tool, action=action, action_class=action_class,
                      labels=labels or {}),
        ask,
    )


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
    findings = validation.validate(document, download_key=download_key_registered())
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
    _check(policy, caller, "dba.get_topology", policy_lib.CLASS_READ)
    if detail == "options":
        return options_lib.options(download_key_registered())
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
    if not isinstance(version, str) or not version:
        raise DbaError("`version` must name the server series, such as `11.8`.")
    path = doc_lib.creation_path(topology_path, name)
    if os.path.exists(path):
        raise DbaError(f"{path} exists already. Read it with dba.get_topology, or choose another name.")
    return path, doc_lib.new_document(name, version, kind, nodes)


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
        version (str): ``create``: the server series, such as 11.8.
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
    _check(policy, caller, "dba.edit_topology", policy_lib.CLASS_CHANGE, action)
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

    def __init__(self, document, target, record):
        self.document = document
        self.target = target
        self.record = record

    @property
    def topology(self) -> str:
        return str(self.document.get("name") if self.document is not None else self.record.get("topology"))

    @property
    def name(self) -> str:
        return f"{self.topology}/{self.target}"

    @property
    def vendor(self):
        if self.record:
            return self.record.get("vendor")
        return as_dict(_targets(self.document).get(self.target)).get("vendor")

    @property
    def deployment_id(self):
        return self.record.get("deployment_id") if self.record else None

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
        return _Deployment(document, target, _record(document, _records(store, path), target))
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


def _not_offered(what: str) -> NotOffered:
    return NotOffered(f"{what} is not available in this version yet: it comes with the topology engine.")


def _not_deployed_status(deployment: _Deployment) -> dict:
    return {
        "deployment_id": None,
        "name": deployment.name,
        "vendor": deployment.vendor,
        "state": "not_deployed",
        "design_revision": {"deployed": None,
                            "file": doc_lib.design_revision(deployment.document, deployment.target)},
        "read_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "operation": None,
        "sets": {},
        "links": [],
        "nodes": [],
        "endpoints": [],
        "findings": [],
    }


def get_deployment(topology_path=None, target=None, deployment_id=None, *, vendor=None, project=None,
                   detail=None, component=None, lines=None, limit=None, before=None,
                   caller=None, policy=None, store=None) -> dict:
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

    Raises:
        DbaError: Refused, or not offered yet.
    """
    detail = detail or "status"
    if detail not in DETAILS_DEPLOYMENT:
        raise DbaError(f"`detail` is one of {quoted(DETAILS_DEPLOYMENT)}.")
    _check(policy, caller, "dba.get_deployment", policy_lib.CLASS_READ, detail)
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
    if detail == "plan":
        if deployment.document is None:
            raise DbaError("The plan compares the project file with what exists; name the file with "
                           "`topology_path` and `target`.")
        raise _not_offered("The plan of a deployment")
    if detail == "logs":
        if not isinstance(component, str) or "/" not in component:
            raise DbaError("`logs` needs the `component` instance id, such as `shop-test-db-1/mariadb`.")
        _whole(DEFAULT_LOG_LINES if lines is None else lines, "lines")
        if not deployed:
            raise DbaError(f"`{deployment.name}` is not deployed, so it has no logs.")
        raise _not_offered("Reading the logs of a component")
    if not deployed:
        return {**base, "resources": {}} if detail == "resources" else _not_deployed_status(deployment)
    raise _not_offered(f"The {detail} of a deployment")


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


def change_deployment(action: str, topology_path=None, target=None, deployment_id=None, *, set_name=None,
                      node=None, component=None, options=None, confirm=None, caller=None, policy=None,
                      ask=None, store=None) -> dict:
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

    deployment = _find(store or store_lib.FileStore(), topology_path, target, deployment_id)
    set_name, kind = _scope(deployment, action, set_name, node, component)
    if deployment.record is None and action != "deploy":
        raise DbaError(f"`{deployment.name}` is not deployed. Deploy it first with the deploy action.")
    _check(policy, caller, "dba.change_deployment", spec["class"], action,
           deployment.labels(dba_set=set_name), ask)

    if cat.is_managed(deployment.vendor):
        raise NotOffered(f"`{deployment.name}` is a service its vendor runs: `{action}` is done there, in "
                         "the vendor's console or with dba.update_vendor_object.")
    offered = options_lib.offered_actions(kind, deployment.vendor)
    if action not in offered:
        raise NotOffered(f"`{action}` is not offered for `{deployment.name}`. "
                         + (f"Offered: {quoted(offered)}." if offered else
                            "This version offers no actions yet: they come with the topology engine."))
    raise _not_offered(f"`{action}`")


def delete_deployment(topology_path=None, target=None, deployment_id=None, *, confirm=None,
                      confirm_project=None, delete_data: bool = False, confirm_delete_data=None,
                      caller=None, policy=None, ask=None, store=None) -> dict:
    """``dba.delete_deployment``: starts deleting a deployment, as a task.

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

    Returns:
        dict: The task's ``task_id`` and ``status``.

    Raises:
        DbaError: Refused, or not offered.
    """
    deployment = _find(store or store_lib.FileStore(), topology_path, target, deployment_id)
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
    _check(policy, caller, "dba.delete_deployment", policy_lib.CLASS_DESTROY, "delete",
           deployment.labels(), ask)
    raise _not_offered("Deleting a deployment")
