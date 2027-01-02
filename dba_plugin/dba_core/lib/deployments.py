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

"""What the four topology tools do (dba_plugin/docs/topology-manager-contract.md,
sections 4 to 8): one function per tool, shared by the shell functions and
the MCP tools.

* :func:`get_topology` and :func:`edit_topology` read and change a project
  file. They are complete.
* :func:`get_deployment` and :func:`run_action` - the delete is one of its
  actions - act on a deployment. They check their arguments, the
  confirmations and the policy, and read the store. On a target whose nodes
  the provisioner creates (:mod:`.provider`) the plan, the status of the
  nodes and the resources are read, and ``deploy`` and ``delete`` run as
  tasks holding the deployment's lock. Where the provisioner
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
import dataclasses
import getpass
import os
import secrets
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from dba_plugin.dba_core.lib import api_keys, manager_client, manager_service, operations, policy as policy_lib
from dba_plugin.dba_core.lib import provider as provider_lib
from dba_plugin.dba_core.lib import s3_targets, server_packages
from dba_plugin.dba_core.lib.access import host_keys as host_keys_lib
from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.access.ssh import host_key_changed, jump_name
from dba_plugin.dba_core.lib.cluster import backup as backup_lib, benchmark as benchmark_lib, client_run
from dba_plugin.dba_core.lib.cluster import restore as restore_lib, shell_client
from dba_plugin.dba_core.lib.cluster import commands as commands_lib, engine as engine_lib, management, monitoring
from dba_plugin.dba_core.lib.cluster import update_os as update_os_lib, upgrade as upgrade_lib, workbench
from dba_plugin.dba_core.lib import store as store_lib
from dba_plugin.dba_core.lib.general import DbaError, NotOffered, as_dict, is_int, quoted, ssh_host
from dba_plugin.dba_core.lib.manager_service import NodeContext
from dba_plugin.dba_core.lib.packages import layout, service as package_service, settings as package_settings
from dba_plugin.dba_core.lib.policy import Caller
from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.lib.topology import edits as edits_lib, needs
from dba_plugin.dba_core.lib.topology import options as options_lib
from dba_plugin.dba_core.lib.topology import status as status_lib
from dba_plugin.dba_core.lib.topology import validation

DETAILS_TOPOLOGY = ("document", "options", "packages", "package_updates")
DETAILS_DEPLOYMENT = ("status", "plan", "resources", "history", "logs")
EDIT_ACTIONS = ("create", "edit", "set")
DEFAULT_NODES = 3
DEFAULT_LOG_LINES = 200
MOST_LOG_LINES = 10000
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
    published = published_server_versions()
    findings = validation.validate(document, download_key=api_keys.download_key_registered(), published=published)
    return findings + _package_findings(document, published)


def _package_findings(document: dict, published) -> list:
    """The findings on the package repository: that it cannot be read, and
    for each set a server package without a checksum (an error where this
    machine's settings ask for one) or, with downloads off, one that is there
    for a single architecture; the same for an arbitrator's ``garbd``. Found here rather than by the installation,
    which runs once the nodes exist."""
    def finding(code, path, message, severity=validation.WARNING):
        return {"code": code, "path": path, "message": message, "severity": severity}

    def bare(path, units) -> list:
        paths = sorted({unit.path for unit in units.values() if unit and layout.NO_CHECKSUM in unit.findings})
        return [finding(
            "package_without_checksum", path,
            f"{quoted(paths)} in the package repository has no checksum, so a damaged copy would not be noticed. "
            "Check the package, then write one with the action `verify_packages`, option `write_checksums`.",
            validation.ERROR if settings.require_checksums else validation.WARNING)] if paths else []

    try:
        settings = package_settings.read()
        repository = package_settings.open_repository(settings)
        repository.units()
    except DbaError as e:
        return [finding("package_repository", "", f"The package repository cannot be used: {e}", validation.ERROR)]
    found = []
    for name, spec in as_dict(as_dict(document.get("design")).get("sets")).items():
        version = as_dict(spec).get("version")
        try:
            release = version if version in (published or ()) else server_packages.newest_of_series(
                version, published or ())
        except (DbaError, TypeError, AttributeError):
            continue  # the version has its own finding
        if not release:
            continue
        path = validation.pointer("design", "sets", name, "version")
        units = {key: repository.find(layout.SERVER, release, key) for key in server_packages.LINUX_PLATFORMS}
        found += bare(path, units)
        missing = [key for key, unit in units.items() if unit is None]
        if missing and not settings.downloads:
            found.append(finding(
                "package_missing", path,
                f"The package repository has no MariaDB {release} for {quoted(missing)}, and downloads are turned off: "
                "a node of that architecture cannot be installed."))
    groups = as_dict(as_dict(document.get("design")).get("groups"))
    arbiters = [name for name, group in groups.items() if cat.GARBD in (as_dict(group).get("components") or ())]
    if arbiters:
        units = {key: server_packages.newest_unit(repository, layout.GARBD, key)
                 for key in server_packages.LINUX_PLATFORMS}
        missing = [key for key, unit in units.items() if unit is None]
    for name in arbiters:
        path = validation.pointer("design", "groups", name, "components")
        found += bare(path, units)
        if missing:   # whatever the settings say on downloads: it is published nowhere yet
            found.append(finding(
                "package_missing", path,
                f"The package repository has no `garbd` for {quoted(missing)}: a new arbitrator on a node of that "
                "architecture does not run. Add its package with the action `add_packages`."))
    for name, group in groups.items():
        hosted = as_dict(group).get("components") or ()
        users = {}   # the targets that install a product, by product
        for target, value in _targets(document).items():
            for component in cat.AVAILABLE_COMPONENTS:
                if component in hosted and (product := cat.component_package(as_dict(value).get("vendor"), component)):
                    users.setdefault(product, []).append(target)
        for product, targets in users.items():
            # one that is missing is left out by the deploy, which says so
            found += [{**entry, "targets": sorted(targets)} for entry in bare(
                validation.pointer("design", "groups", name, "components"),
                {key: server_packages.newest_unit(repository, product, key)
                 for key in server_packages.LINUX_PLATFORMS})]
    on_vms = sorted(name for name, target in _targets(document).items()
                    if cat.installs_packages(as_dict(target).get("vendor")))
    if on_vms:
        for component, programs in monitoring.PROGRAMS.items():
            where = next((name for name, group in groups.items()
                          if component in (as_dict(group).get("components") or ())), None)
            if where is None:
                continue
            path = validation.pointer("design", "groups", where, "components")
            lacking = []
            for program in programs:
                units = {key: repository.find(program.product, program.version, key)
                         for key in server_packages.LINUX_PLATFORMS}
                found += bare(path, units)
                lacking += [layout.unit_path(program.product, program.version, key)
                            for key, unit in units.items() if unit is None]
            if lacking and not settings.downloads:
                found.append({**finding(
                    "package_missing", path,
                    f"The package repository has no {quoted(lacking)}, and downloads are turned off: `{component}` "
                    f"cannot be installed on nodes of that architecture on {quoted(on_vms)}."), "targets": on_vms})
    return found


def _whole(value, name: str, least: int = 1, most: int | None = None) -> int:
    if not is_int(value) or value < least or (most is not None and value > most):
        limit = f"from {least} to {most}" if most is not None else f"of {least} or more"
        raise DbaError(f"`{name}` must be a whole number {limit}.")
    return value


# --- Project files ---------------------------------------------------------------


def _targets(document: dict) -> dict:
    return as_dict(document.get("targets"))


def _records(store, path: str) -> dict:
    """The records of a project file's deployments, by target - a list,
    since a replaced file may leave another deployment's: this machine's,
    read once."""
    found = {}
    for record in store.list_records():
        if record.get("topology_path") == path:
            found.setdefault(record.get("target"), []).append(record)
    return found


def _entry(document, target: str) -> dict:
    """A target's ``deployments`` entry in a project file; empty for none."""
    return as_dict(as_dict(as_dict(document).get("deployments")).get(target))


def _record(document: dict, records: dict, target: str) -> dict | None:
    """A target's deployment record: this machine's, else the one in the
    file - once a deploy wrote it. This machine's record of another id than
    the file holds is another deployment's (the file was replaced), and not
    the target's."""
    shared = as_dict(document.get("deployments")).get(target)
    file_id = as_dict(shared).get("deployment_id")
    record = next((r for r in records.get(target, ()) if file_id in (None, r.get("deployment_id"))), None)
    if record is not None:
        return record
    return {**shared, "target": target, "topology": document.get("name")} if doc_lib.is_deployed(shared) else None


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
        topology_path (str): The project file; not needed for ``options``
            and the packages.
        detail (str): ``document`` (the default), ``options``, ``packages``
            or ``package_updates`` (:mod:`.packages.service`).
        caller (Caller): Who asks.
        policy (Policy): The policy; the default one if None.
        store (Store): The store; this machine's if None.

    Raises:
        DbaError: Refused, or the file cannot be read.
    """
    detail = detail or "document"
    if detail not in DETAILS_TOPOLOGY:
        raise DbaError(f"`detail` is one of {quoted(DETAILS_TOPOLOGY)}.")
    if detail in (package_service.DETAIL_PACKAGES, package_service.DETAIL_UPDATES):
        return package_service.get_packages(detail, document=topology_document(topology_path), caller=caller,
                                            policy=policy)
    policy_lib.check_call(policy, caller, "dba.get_topology", policy_lib.CLASS_READ)
    if detail == "options":
        return options_lib.options(api_keys.download_key_registered(),
                                   {cat.PACKAGES_COMMUNITY: published_server_versions(latest=True) or []})
    if topology_path is None:
        raise DbaError("Name the topology file with `topology_path`, or ask for `detail: \"options\"`.")
    path = doc_lib.resolve_path(topology_path)
    return _topology_answer(path, doc_lib.load(path), _records(store or store_lib.FileStore(), path))


def topology_document(topology_path) -> dict | None:
    """The document of a project file; None without one."""
    return None if topology_path is None else doc_lib.load(doc_lib.resolve_path(topology_path))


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
        for key in doc_lib.changed_while_fixed(before, after, name):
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
    # a new, renamed or copied target gets its own deployment id
    after = doc_lib.with_deployment_ids(after)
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

    @property
    def file_id(self):
        """The deployment id the file holds for the target, deployed or not;
        None for a target on a local vendor, and in a file from before the ids."""
        return _entry(self.document, self.target).get("deployment_id") if self.document is not None else None

    @property
    def file_revision(self):
        """The design revision the file's entry says the target was last
        deployed at; None where it says none."""
        return _entry(self.document, self.target).get("design_revision") if self.document is not None else None

    def labels(self, **more) -> dict:
        """The labels the policy is asked with: those the vendor objects carry."""
        labels = {"dba_topology": self.topology, "dba_target": self.target}
        if self.record:
            labels.update(dba_deployment=doc_lib.deployment_label(self.record.get("deployment_id")),
                          dba_project=self.record.get("project"))
        labels.update({k: v for k, v in more.items() if v is not None})
        return labels


def record_by_id(store, deployment_id) -> dict | None:
    """This machine's record of a deployment named by its id, or by the
    label its objects carry at the vendor (``dp-`` and 12 hex digits)."""
    return store.get_record(deployment_id) or next(
        (r for r in store.list_records() if doc_lib.deployment_label(r.get("deployment_id")) == deployment_id), None)


def _is_the_nodes(store, topology_path, deployment_id) -> bool:
    """Whether a call is for the deployment of the management node this runs
    on, which that node's service answers (:mod:`.manager_client`): one named
    by an id this user has no record of."""
    return (topology_path is None and deployment_id is not None and manager_client.available()
            and record_by_id(store, deployment_id) is None)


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
    record = record_by_id(store, deployment_id)
    if record:
        return _Deployment(None, record.get("target"), record)
    if vendor or project:
        raise NotOffered("Finding a deployment at its vendor by its labels is not available in this version "
                         "yet. Name its project file with `topology_path` and `target`.")
    raise DbaError(f"There is no deployment `{deployment_id}` on this machine. Name its project file with "
                   "`topology_path` and `target`.")


def _open_vendor(deployment: _Deployment, context, shared: bool = False):
    """The vendor of a deployment's target, opened with its project and the
    target settings it takes; with ``shared`` the one the reads share. On a
    management node, which has no API key, the context stands in for it."""
    if isinstance(context, NodeContext):
        return context.open_vendor(deployment)
    opened = operations.shared_vendor if shared else operations.open_vendor
    endpoint = deployment.vendor_endpoint
    return opened(deployment.vendor, deployment.project, context, **({"endpoint": endpoint} if endpoint else {}))


# Host keys are kept in the record one at a time: node access may meet
# several nodes for the first time side by side.
_HOST_KEYS = threading.Lock()


def _provider(vendor, deployment_id: str, deployment: "_Deployment", store):
    """The provisioner of a deployment: the vendor's own where it names
    one (containers), else the one over the VMs of the vendor contract,
    logging in to the nodes as :func:`_login` says."""
    login = _login(deployment, deployment_id, store)
    return (getattr(vendor, "node_provider", None) or provider_lib.NodeProvider)(vendor, deployment_id, login)


def _made_host_keys(store, deployment: "_Deployment", deployment_id, record: dict) -> dict:
    """The public host keys the tool made for the deployment's nodes, by
    node: the file's - copied into this machine's record, where it differs,
    for calls by id - else, reached by id, the record's copy."""
    if deployment.document is None:
        return dict(as_dict(record.get("made_host_keys")))
    made = dict(as_dict(_entry(deployment.document, deployment.target).get("host_keys")))
    if record and as_dict(record.get("made_host_keys")) != made:
        with _HOST_KEYS:
            current = store.get_record(deployment_id)
            if current is not None:
                store.put_record(deployment_id, {**current, "made_host_keys": made})
    return made


def _login(deployment: "_Deployment", deployment_id, store) -> provider_lib.Login:
    """How node access logs in to a deployment's VMs: the design's public
    keys and the target's jump host - from the file, else from the record -
    and the host keys: those the tool made for the nodes it created, as
    the project file holds them, else those this machine's record kept when
    it first met a node (contract 9.1).

    A host key met for the first time is kept in the record at once, so
    that every later session requires it; where this machine has no record
    of the deployment (one deployed from another machine), in the store's
    host keys of deployments without a record (``Store.keep_host_key``),
    for as long as the file's entry names the design revision they were met
    under: a deploy elsewhere may make the nodes again.
    A key met for a host that has another one kept meanwhile - by another
    session of this call, or another process - is refused, never kept.
    No host key is made with it: :func:`_making_host_keys` says to.
    """
    def held(current) -> dict:
        """The host keys this machine holds for the deployment: in its
        record, else those kept without one."""
        if current is not None or not deployment_id:
            return as_dict(current)
        return store.get_host_keys(deployment_id, deployment.file_revision)

    current = store.get_record(deployment_id) if deployment_id else None
    record, keys = current or {}, held(current)
    known = _access_settings(deployment) or record or deployment.record or {}
    made_keys = {node: host_keys_lib.fingerprint(key)
                 for node, key in _made_host_keys(store, deployment, deployment_id, record).items()}
    met = {node: key for node, key in as_dict(keys.get("host_keys")).items() if node not in made_keys}
    login = provider_lib.Login(public_keys=tuple(known.get("ssh_keys") or ()), jump=ssh_host(known.get("jump_host")),
                               host_keys={**met, **{node: key for node, key in made_keys.items() if key}},
                               jump_host_keys=dict(as_dict(keys.get("jump_host_keys"))),
                               debian_mirror=known.get("debian_mirror"), internet=deployment.spec.get("internet"),
                               os_updates=deployment.spec.get("os_updates") is not False)

    def keep(node, host, key):
        field, name = ("jump_host_keys", host) if host else ("host_keys", node)
        with _HOST_KEYS:
            kept = getattr(login, field)
            current = store.get_record(deployment_id) if deployment_id else None
            first = kept.get(name) or as_dict(held(current).get(field)).get(name)
            if first is not None and first != key:
                raise host_key_changed(f"Connecting to `{name}`:")
            kept[name] = key
            if current is not None and first is None:
                store.put_record(deployment_id, {**current, field: {**as_dict(current.get(field)), name: key}})
            elif first is None and deployment_id:
                store.keep_host_key(deployment_id, deployment.file_revision, field, name, key)

    return dataclasses.replace(login, keep=keep)


def _making_host_keys(provider, store, deployment: "_Deployment", deployment_id: str) -> None:
    """Has the provisioner of a deploy, from now on, make a host key pair
    for each node it creates; its public key goes into the file's entry and
    the record (:func:`_keep_made_host_key`) - in cloud-init user data
    before the node gets it, in a bootstrap once it installed it. Only
    under the lock - never while planning - and not on a local vendor."""
    login = provider.login
    if login is None or cat.is_local(deployment.vendor):
        return

    def made(node, public_key):
        _keep_made_host_key(store, deployment, deployment_id, login, node, public_key)

    # the copy shares the host keys with the login that node access was given so far
    provider.login = dataclasses.replace(login, made=made)


def _keep_made_host_key(store, deployment: "_Deployment", deployment_id: str, login, node: str,
                        public_key: str) -> None:
    """Keeps the public key of a host key pair made for a node - in the
    file's entry of the target, and a copy in the record for calls by id -
    in place of any it had."""
    with _HOST_KEYS:
        login.host_keys[node] = host_keys_lib.fingerprint(public_key)
        current = store.get_record(deployment_id)
        if current is not None:
            met = {name: key for name, key in as_dict(current.get("host_keys")).items() if name != node}
            store.put_record(deployment_id, {**current, "host_keys": met, "made_host_keys": {
                **as_dict(current.get("made_host_keys")), node: public_key}})
        _edit_file_entry(deployment.topology_path, deployment.target,
                         lambda entry: {**entry, "host_keys": {**as_dict(entry.get("host_keys")), node: public_key}},
                         only_if_id=deployment_id)


def _jump_key_name(text: str) -> str:
    """A jump host ``forget_host_keys`` names, as the record keys it
    (:func:`jump_name`): port 22 where it gives none."""
    found = ssh_host(text)
    return jump_name(found) if found else text


def _forget_host_keys(store, deployment_id: str, names, login=None, deployment=None) -> None:
    """Drops the kept host keys of nodes - created, replaced or deleted by
    a deploy, or named by its ``forget_host_keys`` - and of jump hosts
    (``host[:port]``) from the record, and from ``login``, so that the next
    contact accepts the key it meets; the keys the tool made for those
    nodes too, also from the file's entry of the ``deployment``."""
    names = {"host_keys": set(names), "made_host_keys": set(names),
             "jump_host_keys": {_jump_key_name(name) for name in names}}

    def without(entry):
        kept = {name: key for name, key in as_dict(entry.get("host_keys")).items() if name not in names["host_keys"]}
        return {**{k: v for k, v in entry.items() if k != "host_keys"}, **({"host_keys": kept} if kept else {})}

    with _HOST_KEYS:
        if deployment is not None:
            _edit_file_entry(deployment.topology_path, deployment.target, without, only_if_id=deployment_id)
        if login is not None:
            for field, forgotten in names.items():
                for name in forgotten:
                    getattr(login, field, {}).pop(name, None)
        current = store.get_record(deployment_id)
        if current is None:
            store.forget_host_keys(deployment_id, names)
            return
        changed = {field: {name: key for name, key in as_dict(current.get(field)).items() if name not in forgotten}
                   for field, forgotten in names.items()}
        if any(changed[field] != as_dict(current.get(field)) for field in changed):
            store.put_record(deployment_id, {**current, **changed})


def _locks(provider, store, deployment: "_Deployment", nodes=None, avoid=()):
    """Where the deployment's lock is kept (contract 10.2): on a node, where
    the provisioner reaches the VMs and one of them - not one of ``avoid``,
    which the operation deletes or makes again - lets node access in
    (:meth:`NodeProvider.node_lock`); else - containers, a first deploy
    with no node yet, no node answering - in the store. A lock the store
    holds, of a first deploy that made the nodes since, keeps the store
    the place until it ends, so that no one takes another one on a node."""
    deployment_id = getattr(provider, "deployment_id", None) or deployment.deployment_id
    held = store.get_lock(deployment_id) if deployment_id else None
    if held and not store_lib.lock_expired(held) and not store_lib.lock_released(held):
        return store
    try:
        found = provider.node_lock(provider.nodes() if nodes is None else nodes, list(_set_kinds(deployment)), avoid)
    except NotOffered:
        found = None
    return found or store


def _close_locks(locks) -> None:
    close = getattr(locks, "close", None)
    if close is not None:
        try:
            close()
        except Exception:  # noqa: BLE001 - closing must not hide what went before
            pass


def _read_lock(provider, store, deployment: "_Deployment", nodes=None):
    """The deployment's lock, wherever it is kept; None where the node
    holding it does not answer now."""
    if deployment.deployment_id is None:
        return None
    locks = _locks(provider, store, deployment, nodes)
    try:
        return locks.get_lock(deployment.deployment_id)
    except NodeUnreachable:
        return None
    finally:
        _close_locks(locks)


def _capabilities(provider) -> frozenset:
    """What a deployment's provisioner offers; nothing where it cannot
    host nodes at all."""
    try:
        return frozenset(provider.capabilities())
    except NotOffered:
        return frozenset()


def _refuse(deployment: _Deployment, name: str, what: str = needs.ACTION, **judged) -> None:
    """Refuses what the target, the engine or this version does not offer
    (:data:`needs.NEEDS`), in the contract's two kinds: not available yet,
    or not supported by this target. ``judged`` is what is known so far:
    ``kind``, ``capabilities`` and ``scope``.

    Raises:
        NotOffered: Not offered; the message says which of the two it is.
    """
    refused = needs.refusal(name, what, vendor=deployment.vendor, **judged)
    if refused is None:
        return
    if what == needs.DETAIL:
        raise NotOffered(f"The {name} of `{deployment.name}` is not offered: {refused.text}.")
    offered = options_lib.offered_actions(judged.get("kind"), deployment.vendor, judged.get("capabilities"),
                                          deployment.document is not None)
    raise NotOffered(f"`{name}` is not offered for `{deployment.name}`: {refused.text}. "
                     + (f"Offered: {quoted(offered)}." if offered else "It offers no actions."))


def _deployment_id(deployment: _Deployment, vendor) -> str:
    """The deployment's id: its record's; else, for a target on a shared
    vendor, the one the file holds - made with the target - or, in a file
    from before the ids, a new one, which the deploy writes into the file;
    for a target on a local vendor the id of the objects carrying the
    target's names - volumes a delete kept - else a new random one.
    """
    if deployment.deployment_id:
        return deployment.deployment_id
    if not cat.is_local(deployment.vendor):
        return deployment.file_id or doc_lib.new_deployment_uuid()
    return (provider_lib.labelled_deployment(vendor, deployment.topology, deployment.target)
            or doc_lib.new_local_deployment_id())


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
    return provider_lib.CAP_NODE_ACCESS in _capabilities(provider)


def _set_kinds(deployment: _Deployment, record=None) -> dict:
    """The deployment's sets, by name: the design's where the file is at
    hand, else each with the kind the record remembers."""
    if deployment.document is not None:
        return deployment.sets()
    return {name: {"kind": kind} for name, kind in as_dict((record or deployment.record or {}).get("sets")).items()}


def _endpoints(store, deployment_id: str) -> list:
    """What clients reach: the certificates of the authorities the
    deployment's nodes trust, as a file of this machine (contract 10.3)."""
    record = store.get_record(deployment_id) if store is not None else None
    trusted = (record or {}).get("ca_certificates")
    path = store.keep_trusted(deployment_id, trusted) if trusted else None
    return [{"component": cat.MARIADB, "purpose": "ca_certificate", "path": path}] if path else []


def _status(deployment: _Deployment, deployment_id: str, provider, lock, design_revision, record=None,
            nodes=None, store=None) -> dict:
    """A deployment's status: its nodes as the provisioner reads them, with
    what the design puts on them, and - where the engine runs on them - the
    sets and components it reads from the nodes; elsewhere those are
    ``unknown``."""
    document = deployment.document
    file_revision, counts = ((doc_lib.design_revision(document, deployment.target),
                              doc_lib.group_counts(document, deployment.target))
                             if document is not None else (None, None))
    nodes = provider.nodes() if nodes is None else nodes
    if document is not None and file_revision == design_revision:   # one that is gone altogether is `missing`
        nodes = monitoring.designed(nodes, as_dict(document.get("design")).get("groups"))
    capabilities = _capabilities(provider)
    engine = provider_lib.CAP_NODE_ACCESS in capabilities
    readings = None
    if engine:
        with engine_lib.Nodes(nodes, provider.access) as handles:
            readings = engine_lib.read(_set_kinds(deployment, record), handles)
            endpoints = provider.endpoints(nodes, handles.access, readings["components"])
    else:
        endpoints = provider.endpoints(nodes, provider.access, {})
    answer = status_lib.build(
        deployment_id=deployment_id, name=deployment.name, vendor=deployment.vendor,
        vendor_name=provider.vendor.display_name, deployed_revision=design_revision, file_revision=file_revision,
        read_at=store_lib.timestamp(), operation=_operation(lock), nodes=nodes, group_counts=counts,
        sets=deployment.sets() if document is not None else None, readings=readings, capabilities=capabilities)
    for name, entry in answer["sets"].items():
        if not engine or engine_lib.handler(entry["kind"]) is None:
            entry["summary"] = ENGINE_SET_SUMMARY
    answer["endpoints"] += _endpoints(store, deployment_id) + endpoints
    return answer


def _engine_design(deployment: _Deployment) -> dict:
    """The design as the engine takes it: the settings of the Workbench with
    the target's name for it, and whether and how the vendor's nodes get it."""
    document = as_dict(deployment.document)
    design = as_dict(document.get("design"))
    host = as_dict(as_dict(document.get("targets")).get(deployment.target)).get("workbench_host")
    components = as_dict(design.get("components"))
    settings = {**as_dict(components.get(cat.WORKBENCH)), "host": host,
                "offered": cat.has_workbench(deployment.vendor),
                "package": cat.component_package(deployment.vendor, cat.WORKBENCH)}
    return {**design, "components": {**components, cat.WORKBENCH: settings}}


def _managed(deployment: _Deployment, provider, store) -> management.Wanted:
    """What the management node is to know of the deployment."""
    return management.Wanted(deployment.document, deployment.target, provider.deployment_id,
                             store.get_record(provider.deployment_id) or {}, dict(provider.login.host_keys))


def _planned_nodes(document: dict, plan) -> list:
    """The nodes a provisioner's plan creates or makes again, with the set
    and components the design gives their group, and whether they keep the
    files of their volumes (``keeps_volumes``)."""
    groups = as_dict(as_dict(document.get("design")).get("groups"))
    planned = {}
    for change in plan.changes:
        if change.node and change.op in (provider_lib.OP_CREATE, provider_lib.OP_REPLACE) and change.node == change.name:
            group = as_dict(groups.get(change.group))
            planned[change.node] = {"name": change.node, "group": change.group, "set": group.get("set"),
                                    "components": list(group.get("components") or []),
                                    "keeps_volumes": change.keeps_volumes}
    return list(planned.values())


def _removed_nodes(plan) -> list:
    """The nodes a provisioner's plan deletes."""
    return [change.node for change in plan.changes
            if change.node and change.op == provider_lib.OP_DELETE and change.node == change.name]


def _plan(deployment: _Deployment, provider, store, remove_nodes=None, ignore_lock=False) -> tuple:
    """The plan of a file's target, as ``detail: "plan"`` answers it, and
    the provider's :class:`Plan` - None where something blocks it."""
    document, target = deployment.document, deployment.target
    revision = doc_lib.design_revision(document, target)
    findings = _validate(document)
    blocked = [{"what": "validation", "path": f["path"], "message": f["message"]}
               for f in validation.blocking(findings, target)]
    if not blocked and not cat.is_local(deployment.vendor):
        blocked += provider_lib.label_conflicts(provider.vendor, provider.label, deployment.topology, target)
    lock = None if ignore_lock else _read_lock(provider, store, deployment)
    if _operation(lock):
        blocked.append({"what": "lock", "message": f"{store_lib.lock_text(lock)}. {store_lib.LOCK_HELD_HINT}"})
    plan = None if blocked else provider.plan(document, target, remove_nodes)
    if plan is not None:
        blocked += plan.blocked
    engine_changes, engine_not_applied = [], []
    if plan is not None and not blocked:
        if _engine_runs(provider):
            removed, sets = _removed_nodes(plan), deployment.sets()
            with engine_lib.Nodes(provider.nodes(), provider.access) as handles:
                # members leave their sets before their nodes go (contract 6.2: `leave`, then `delete`)
                engine_changes, blocked = commands_lib.plan_removal(sets, handles, removed)
                design = _engine_design(deployment)
                planned = _planned_nodes(document, plan)
                found, skipped = engine_lib.plan(sets, handles, planned, removed, design=design)
                engine_changes += found
                engine_not_applied = list(skipped)
                # a newer release the file asks for is the upgrade action's
                engine_not_applied += upgrade_lib.plan(sets, handles, provider.server_install(), removed)
                if cat.has_workbench(deployment.vendor):
                    stay = handles.without([*removed, *(node["name"] for node in planned)])
                    found, skipped = management.plan(design, stay,
                                                     _managed(deployment, provider, store))
                    engine_changes += found
                    engine_not_applied += skipped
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
        "warnings": [{"what": "validation", "path": f["path"], "message": f["message"]}
                     for f in findings if f["code"] in ("package_without_checksum", "package_missing")
                     and f["severity"] == validation.WARNING],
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
        records, notes = store.list_records(), []
        if manager_client.available():
            try:
                records += manager_client.deployments(caller)
            except DbaError as e:   # the user's own are listed all the same
                notes.append(str(e))
        return {"deployments": [{**r, "name": f"{r.get('topology')}/{r.get('target')}"} for r in records],
                **({"notes": notes} if notes else {})}
    if _is_the_nodes(store, topology_path, deployment_id):
        return manager_client.get_deployment({"deployment_id": deployment_id, "detail": detail, "component": component,
                                              "lines": lines, "limit": limit, "before": before}, caller)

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
        lines = _whole(DEFAULT_LOG_LINES if lines is None else lines, "lines", most=MOST_LOG_LINES)
        if not deployed:
            raise DbaError(f"`{deployment.name}` is not deployed, so it has no logs.")
        _refuse(deployment, detail, needs.DETAIL)
        return {**base, **_logs(deployment, component, lines, context, store)}
    if detail == "plan":
        if deployment.document is None:
            raise DbaError("The plan compares the project file with what exists; name the file with "
                           "`topology_path` and `target`.")
        _refuse(deployment, detail, needs.DETAIL)
        vendor = _open_vendor(deployment, context, shared=True)
        # a target not deployed is planned against what its kept volumes left
        return _plan(deployment, _provider(vendor, _deployment_id(deployment, vendor), deployment, store), store)[0]
    if not deployed:
        if detail == "resources":
            return {**base, "resources": {}}
        return status_lib.not_deployed(deployment.name, deployment.vendor,
                                       doc_lib.design_revision(deployment.document, deployment.target),
                                       store_lib.timestamp())
    _refuse(deployment, detail, needs.DETAIL)
    vendor = _open_vendor(deployment, context, shared=True)
    provider = _provider(vendor, deployment.deployment_id, deployment, store)
    if detail == "resources":
        return {**base, "resources": provider.resources()}
    nodes = provider.nodes()
    return _status(deployment, deployment.deployment_id, provider, _read_lock(provider, store, deployment, nodes),
                   deployment.record.get("design_revision"), nodes=nodes, store=store)


def _logs(deployment: _Deployment, component: str, lines: int, context, store) -> dict:
    """The last lines of a component's log, read on its node."""
    node_name, _, part = component.partition("/")
    provider = _provider(_open_vendor(deployment, context, shared=True), deployment.deployment_id, deployment, store)
    _refuse(deployment, "logs", needs.DETAIL, capabilities=_capabilities(provider))
    with engine_lib.Nodes(provider.nodes(), provider.access) as handles:
        node = handles.node(node_name)
        commands_lib.hosted(node, part)
        access = handles.access(node)
        module = engine_lib.component_handler(part)
        if module:   # may be the last lines of each of several services
            return {"component": component, "lines": module.logs(access, part, lines).splitlines()}
        text = access.logs(part, lines=lines)
    return {"component": component, "lines": text.splitlines()[-lines:]}


@dataclasses.dataclass
class _Scope:
    """What a call of dba.run_action is about: its scope, the set
    and its kind where known, the node and the component."""

    scope: str
    set_name: Optional[str] = None
    kind: Optional[str] = None
    node: Optional[str] = None
    component: Optional[str] = None

    def as_dict(self) -> dict:
        """The scope as the history keeps it."""
        scope = {}
        if self.set_name:
            scope["set"] = self.set_name
        if self.node:
            scope["node"] = self.node
        if self.component:
            scope["component"] = f"{self.node}/{self.component}"
        return scope


def _scope(deployment: _Deployment, action: str, set_name, node, component) -> _Scope:
    """The set a call is about, and its kind, once the scope it names - the
    deployment, a set, a node or a component - is checked against the action
    and the topology. A node's set is its group's in the file; without the
    file, the deployment's one set."""
    spec = options_lib.ACTIONS[action]
    sets = deployment.sets()
    named = part = None
    if component is not None:
        scope = options_lib.SCOPE_COMPONENT
        named, _, part = str(component).partition("/")
        if not named or part not in cat.COMPONENTS:
            raise DbaError("`component` is a component instance id: the node and the component, such as "
                           "`shop-test-db-1/mariadb`.")
        if node is not None and node != named:
            raise DbaError(f"`node` and `component` name different nodes: `{node}` and `{named}`. Name one.")
        if scope in spec["scopes"] and part not in spec.get("components", cat.COMPONENTS):
            raise DbaError(f"`{action}` of a component is for {quoted(spec['components'])}, not for `{part}`.")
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
        raise DbaError(f"`{action}` applies to {needs.scope_text(spec['scopes'])}; name it.")
    if scope not in spec["scopes"]:
        raise DbaError(f"`{action}` applies to {needs.scope_text(spec['scopes'])}, not to a {scope}.")

    if named is not None:
        prefix = f"{deployment.topology}-{deployment.target}-"
        if not isinstance(named, str) or not named.startswith(prefix):
            raise DbaError(f"The nodes of `{deployment.name}` are named `{prefix}<group>-<index>`; "
                           f"`{named}` is none of them.")
        if deployment.document is not None:
            group = named[len(prefix):].rpartition("-")[0]
            of_node = as_dict(as_dict(as_dict(deployment.document.get("design")).get("groups")).get(group)).get("set")
            if set_name is not None and set_name != of_node:
                raise DbaError(f"`set` and `{scope}` name different sets: `{set_name}` and `{named}`'s. Name one.")
            set_name = of_node
    kind = None
    if set_name is not None and deployment.document is not None:
        if set_name not in sets:
            raise DbaError(f"The topology has no database set `{set_name}`. It has: {quoted(sets) or 'none'}.")
        kind = as_dict(sets[set_name]).get("kind")
        if kind in cat.KINDS and kind not in spec["kinds"]:
            raise DbaError(f"`{action}` applies to {quoted(spec['kinds'])} sets, and `{set_name}` is `{kind}`.")
    elif deployment.document is None:
        kinds = {as_dict(spec).get("kind") for spec in _set_kinds(deployment).values()}
        kind = next(iter(kinds)) if len(kinds) == 1 else None
    return _Scope(scope, set_name, kind, named, part)


def _lock(store, deployment_id: str, caller, action: str, break_lock: bool) -> tuple:
    """Takes the deployment's lock - in ``store``, the store or a
    :class:`NodeLock` - and returns it and the lock it replaced."""
    caller = caller or Caller()
    lock = {"token": secrets.token_hex(8), "holder": f"{caller.user or getpass.getuser()}@{socket.gethostname()}",
            "kind": caller.kind, "action": action, "task_id": None, "started": store_lib.timestamp(),
            "expires": _expiry()}
    return lock, store.take_lock(deployment_id, lock, break_lock=break_lock)


SHARED_LOCK_WAIT_SECONDS = 30 * 60
_SHARED_LOCK_POLL_SECONDS = 2


def _check_unchanged(provider, deployment, plan, remove_nodes) -> None:
    """Refuses a deploy whose plan no longer matches what exists."""
    current = provider.plan(deployment.document, deployment.target, remove_nodes)
    if [c.as_dict() for c in current.changes] != [c.as_dict() for c in plan.changes]:
        raise DbaError(f"What exists of `{deployment.name}` changed since the deploy was planned. "
                       "Read the plan again and deploy again.")


@contextlib.contextmanager
def _shared_lock(store, provider, caller, task, plan):
    """Holds the provider's :meth:`~.provider.NodeProvider.shared_lock` in
    the store while the block runs, where the plan creates something,
    waiting while another deploy holds it; yields whether it took it.
    A replaced container publishes its host ports again, as a created one
    does."""
    name = provider.shared_lock()
    if name is None or not any(c.op in (provider_lib.OP_CREATE, provider_lib.OP_REPLACE) for c in plan.changes):
        yield False
        return
    waited = 0
    while True:
        try:
            lock, _ = _lock(store, name, caller, "deploy", False)
            break
        except store_lib.LockHeld as e:
            if waited >= SHARED_LOCK_WAIT_SECONDS:
                raise DbaError(f"Another deploy on the same container engine has held its ports for "
                               f"{SHARED_LOCK_WAIT_SECONDS // 60} minutes ({store_lib.lock_text(e.lock)}): "
                               f"deploy again once it ended. {store_lib.LOCK_HELD_HINT}") from e
            if not waited:
                task.message(f"Waiting for another deploy on the same container engine to create its containers "
                             f"({store_lib.lock_text(e.lock)}).")
            task.sleep(_SHARED_LOCK_POLL_SECONDS)
            waited += _SHARED_LOCK_POLL_SECONDS
    try:
        with _renewing(store, name, lock["token"]):
            yield True
    finally:
        store.release_lock(name, lock["token"])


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


def _recorded(locks, store, deployment_id: str, history: str, token: str, work) -> tuple:
    """Runs ``work()`` under the lock, renewing it, and writes to the history
    how it ended. Answers its result, and whether it handed the operation
    over (:data:`_HANDOVER`), which then goes on: its record stays
    ``running``, and the lock held."""
    def note(**changes):
        store.update_history(deployment_id, history, changes)

    try:
        with _renewing(locks, deployment_id, token):
            result = work()
            said = {"summary": result.get("summary"), **({"stages": result["stages"]} if result.get("stages") else {}),
                    **result.pop(_KEPT, {})}
            handover = result.pop(_HANDOVER, None)
            if handover is not None:
                note(**said)
                handover(history, token)
                return result, True
    except BaseException as e:
        cancelled = isinstance(e, operations.task_manager.TaskCancelled)
        note(status="cancelled" if cancelled else "failed", finished=store_lib.timestamp(), summary=str(e))
        raise
    note(status="succeeded", finished=store_lib.timestamp(), **said)
    return result, False


def _run_locked(action: str, title: str, deployment_id: str, vendor, project, store, caller, owner, work, *,
                locks, break_lock: bool = False, finish=None, scope=None) -> dict:
    """Takes the deployment's lock and starts a task ``<action>_deployment``
    running ``work(task)`` under it, with a history record; the lock goes
    when the task ends.

    ``work`` returns the task's result, whose ``summary`` the history keeps.
    ``finish()`` runs once the history says the work succeeded. ``scope``
    is what the history names as the operation's scope. ``locks`` is where
    the lock is kept (:func:`_locks`).
    """
    try:
        lock, replaced = _lock(locks, deployment_id, caller, action, break_lock)
    except BaseException:
        _close_locks(locks)
        vendor.close()  # the task that would own it never starts
        raise
    token = lock["token"]

    def release(task=None):
        try:
            locks.release_lock(deployment_id, token)
        except DbaError as e:
            if locks is store:
                raise
            # a node gone - deleted, or not answering - keeps it until it runs out
            if task is not None and action != "delete":
                task.message(f"The lock on `{locks.node_name}` could not be released ({e}); it runs out "
                             f"{int(LOCK_LIFETIME.total_seconds() // 60)} minutes after its last renewal.",
                             "warning")
        finally:
            _close_locks(locks)

    def run(task, claim):
        record = {"action": action, "scope": dict(scope or {}), "caller": _lock_caller(lock), "started": store_lib.timestamp(),
                  "finished": None, "status": "running", "summary": None, "task_id": task.id}
        if replaced is not None:
            record["lock_taken_over"] = {key: replaced.get(key) for key in ("holder", "action", "task_id", "started")}
        if locks is not store:
            record["lock_node"] = locks.node_name
        handed_over = False
        try:
            try:
                # in the task, before it renews: a lock released meanwhile is never touched again
                locks.update_lock(deployment_id, token, {"task_id": task.id})
            except DbaError:
                pass  # the task runs, and holds the lock, whether or not the lock names it
            history = store.append_history(deployment_id, record)
            result, handed_over = _recorded(locks, store, deployment_id, history, token, lambda: work(task))
            if finish is not None:
                try:
                    finish()
                except BaseException as e:
                    # the record is still there when finish fails, and the history with it
                    store.update_history(deployment_id, history, {"status": "failed", "summary": str(e)})
                    raise
            return result
        finally:
            if handed_over:
                _close_locks(locks)
            else:
                release(task)

    try:
        started = operations.start_task(f"{action}_deployment", title, owner, vendor, project, DEPLOYMENT_OBJECT,
                                        deployment_id, run)
    except BaseException:
        release()
        raise
    return started


def _remember(store, deployment: _Deployment, deployment_id: str) -> None:
    """Puts the deployment's record in this machine's store - from the file
    where a colleague made it, or new at its first deploy - so that its
    history has a place. It takes over the host keys this machine met
    without it, at the file's design revision."""
    if store.get_record(deployment_id) is None:
        endpoint = deployment.vendor_endpoint
        met = store.get_host_keys(deployment_id, deployment.file_revision)   # the record keeps them from now on
        store.put_record(deployment_id, {
            "topology": deployment.topology, "target": deployment.target, "vendor": deployment.vendor,
            "project": deployment.project, "topology_path": deployment.topology_path,
            "design_revision": (deployment.record or {}).get("design_revision"),
            "created": store_lib.timestamp(), **({"endpoint": endpoint} if endpoint else {}),
            **{field: met[field] for field in ("host_keys", "jump_host_keys") if met.get(field)},
            **_access_settings(deployment)})


def _access_settings(deployment: _Deployment) -> dict:
    """What the record keeps of how node access logs in, so that the
    deployment is reached by its id alone: the design's public keys and
    the target's jump host and Debian mirror."""
    if deployment.document is None or cat.is_local(deployment.vendor):
        return {}
    keys = list(as_dict(as_dict(deployment.document.get("design")).get("ssh_keys")).values())
    return {"ssh_keys": keys, "jump_host": deployment.spec.get("jump_host"),
            "debian_mirror": deployment.spec.get("debian_mirror")}


def _edit_file_entry(path: str, target: str, edit, only_if_id=None) -> None:
    """Changes a target's ``deployments`` entry in the project file, so that
    a colleague's shell finds the deployment and its nodes' host keys:
    ``edit(entry) -> entry`` gets the entry as it is now (empty for none)
    and answers the new one, None to remove it - with ``only_if_id`` only
    where the entry names that deployment."""
    if not path or not os.path.exists(path):
        return
    document = doc_lib.load(path)
    current = as_dict(document.get("deployments"))
    entry = as_dict(current.get(target))
    if only_if_id is not None and entry.get("deployment_id") != only_if_id:
        return
    deployments = {name: value for name, value in current.items() if name != target}
    new = edit(dict(entry))
    if new is not None:
        deployments[target] = new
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


def _deploy_subject(deployment: _Deployment, options: dict) -> str:
    """How the policy's question names a deploy: with the host keys it
    forgets, which lets the next contact accept any key."""
    forget = options.get("forget_host_keys")
    names = quoted(forget) if isinstance(forget, list) else ""
    return f"`deploy` of `{deployment.name}`" + (f", forgetting the kept host keys of {names}" if names else "")


def _deploy(deployment: _Deployment, options: dict, caller, policy, ask, store, context, owner) -> dict:
    remove_nodes = options.get("remove_nodes")
    if remove_nodes is not None and (not isinstance(remove_nodes, list)
                                     or not all(isinstance(n, str) for n in remove_nodes)):
        raise DbaError("`remove_nodes` is a list of node names.")
    forget = options.get("forget_host_keys")
    if forget is not None and (not isinstance(forget, list) or not all(isinstance(n, str) for n in forget)):
        raise DbaError("`forget_host_keys` is a list of node names and jump hosts (`host:port`).")
    break_lock = options.get("break_lock") is True
    vendor = _open_vendor(deployment, context)
    locks = None
    try:
        deployment_id = _deployment_id(deployment, vendor)
        provider = _provider(vendor, deployment_id, deployment, store)
        answer, plan = _plan(deployment, provider, store, remove_nodes, ignore_lock=True)
        if answer["blocked"]:
            raise DbaError(f"`{deployment.name}` cannot be deployed: "
                           + " ".join(b["message"] for b in answer["blocked"]))
        # checked again, now that the plan says whether it creates or deletes billed objects
        policy_lib.check_call(policy, caller, "dba.run_action", answer["action_class"], "deploy",
                              labels=deployment.labels(dba_deployment=provider.label), ask=ask, billed=plan.billed,
                              subject=_deploy_subject(deployment, options))
        _remember(store, deployment, deployment_id)
        # a node made again, or gone, has a new host key, or none
        renewed = [change.node for change in plan.changes if change.node and change.node == change.name
                   and change.op in (provider_lib.OP_CREATE, provider_lib.OP_REPLACE, provider_lib.OP_DELETE)]
        # a first deploy keeps the store's lock: there is no node to hold it
        # yet; nor does a node this deploy makes again or deletes
        locks = _locks(provider, store, deployment, avoid=renewed)
    except BaseException:
        _close_locks(locks)
        vendor.close()
        raise
    revision = answer["design_revision"]["file"]
    entry = {"deployment_id": deployment_id, "vendor": deployment.vendor, "project": deployment.project}

    def work(task):
        if not cat.is_local(deployment.vendor) and deployment.file_id is None:
            # a file from before the ids: the target gets its id now, so
            # that a deploy failing on the way leaves it named in the file
            _edit_file_entry(deployment.topology_path, deployment.target,
                             lambda entry: {"deployment_id": deployment_id})
        _making_host_keys(provider, store, deployment, deployment_id)
        if forget:
            # under the lock, once the deploy is allowed: a refused deploy forgets nothing
            _forget_host_keys(store, deployment_id, forget, provider.login, deployment)
            task.message("Forgot the kept host keys of " + ", ".join(f"`{n}`" for n in forget)
                         + ": the next contact accepts the key it meets.", "warning")
        # planned again under the lock: what exists may have changed while
        # the user was asked or another operation held the lock
        _check_unchanged(provider, deployment, plan, remove_nodes)
        task.message(_changes_text(plan))
        engine = _engine_runs(provider)
        stages = []
        removed = _removed_nodes(plan)
        if engine and removed:
            # members leave their sets before the provisioner deletes their nodes
            leaving = engine_lib.Stages(task)
            with engine_lib.Nodes(provider.nodes(), provider.access) as handles:
                commands_lib.remove_members(leaving, deployment.sets(), handles, removed)
            stages += leaving.records
        before = dict(provider.login.host_keys)
        # another deployment on the same engine picks host ports too: planned
        # again and applied under the engine's lock, one deploy at a time
        with _shared_lock(store, provider, caller, task, plan) as locked:
            if locked:   # another deployment may have taken the ports this plan chose
                _check_unchanged(provider, deployment, plan, remove_nodes)
            provider.apply(plan.changes, task)
        # forgotten once made again: a deploy that fails before keeps them,
        # and a node it did make again then refuses the next contact - but
        # for the keys the apply made for the nodes it created
        unmade = [node for node in renewed if provider.login.host_keys.get(node) == before.get(node)]
        if unmade:
            _forget_host_keys(store, deployment_id, unmade, provider.login, deployment)
        if engine:
            made = {change.node for change in plan.changes
                    if change.node and change.op in (provider_lib.OP_CREATE, provider_lib.OP_REPLACE)}
            stages += _engine_deploy(task, store, deployment, deployment_id, provider, made)
        store.put_record(deployment_id, {**store.get_record(deployment_id), "design_revision": revision,
                                         "sets": {name: as_dict(spec).get("kind")
                                                  for name, spec in deployment.sets().items()},
                                         **_access_settings(deployment)})
        # the file tells of the deployment once one is made: until then
        # this machine's record finds it. A local deployment - containers -
        # is this machine's alone.
        if not cat.is_local(deployment.vendor):
            _edit_file_entry(deployment.topology_path, deployment.target,
                             lambda current: {**current, **entry, "design_revision": revision})
        if engine and cat.has_workbench(deployment.vendor):   # last: it is told what the deploy made
            stages += _deploy_management(task, store, deployment, provider)
        status = _status(deployment, deployment_id, provider, None, revision, store=store)
        nodes = len(status["nodes"])
        summary = f"`{deployment.name}` has {nodes} node{'s' if nodes != 1 else ''} at {vendor.display_name}"
        summary += (f"; it is {status['state']}." if engine else ". " + ENGINE_NOTE)
        return {**status, "summary": summary, "stages": stages}

    # A record made for a task that then does not start stays, as it does
    # for a deploy that fails: another first deploy of the target - from
    # this file - has the same id and may run with it, its history kept
    # through it. Deploying again completes the target; the delete action
    # removes it.
    return _run_locked("deploy", f"Deploy {deployment.name} to {vendor.display_name}", deployment_id, vendor,
                       deployment.project, store, caller, owner, work, break_lock=break_lock, locks=locks)


def _engine_deploy(task, store, deployment: _Deployment, deployment_id: str, provider, made: set) -> list:
    """The engine's part of a deploy: what runs on the nodes, set up after
    the provisioner made them (``made``: the nodes this deploy created or
    made again, which the provisioner waits for). The server ids it gives
    are remembered in the record as soon as they are given. Answers the
    stages it ran."""
    def remember(server_ids):
        store.put_record(deployment_id, {**store.get_record(deployment_id), "server_ids": server_ids})

    def keep_trusted(certificates):
        # public: the authorities' certificates, for clients (contract 10.3)
        store.put_record(deployment_id, {**store.get_record(deployment_id), "ca_certificates": certificates})

    prepared = engine_lib.Stages(task)
    with engine_lib.Nodes(provider.nodes(), provider.access) as handles:
        not_applied = provider.prepare(task, prepared, deployment.sets(), handles, made)
        design = _engine_design(deployment)
        outcome = engine_lib.deploy(task, deployment.sets(), handles,
                                    remembered=as_dict((store.get_record(deployment_id) or {}).get("server_ids")),
                                    remember=remember, design=design, keep_trusted=keep_trusted)
    for entry in [*not_applied, *outcome.not_applied]:
        task.message(entry["message"], "warning")
    return prepared.records + outcome.stages


def _deploy_management(task, store, deployment: _Deployment, provider) -> list:
    """Has the management node drive the deployment for its managers, as it
    is now, or no longer (:mod:`.cluster.management`); the stages it ran."""
    # the design as deployed, whatever became of the file meanwhile, with the host keys the deploy made: the record's
    # copy of what it wrote into the file
    record = store.get_record(provider.deployment_id) or {}
    entry = {**_entry(deployment.document, deployment.target), "deployment_id": provider.deployment_id,
             "vendor": deployment.vendor, "project": deployment.project,
             "design_revision": record.get("design_revision"), "host_keys": as_dict(record.get("made_host_keys"))}
    document = {**deployment.document, "deployments": {deployment.target: entry}}
    now = _Deployment(document, deployment.target, deployment.record, deployment.topology_path)
    stages = engine_lib.Stages(task)
    with engine_lib.Nodes(provider.nodes(), provider.access) as handles:
        for entry in management.deploy(stages, _engine_design(now), handles, _managed(now, provider, store)):
            task.message(entry["message"], "warning")
    return stages.records


def _node_action(deployment: _Deployment, action: str, scope: _Scope, options: dict, confirm, caller, policy,
                 ask, store, context, owner) -> dict:
    """A node command - start, stop, restart, kill or rebuild of a node or
    one of its components - as a task under the deployment's lock."""
    row = needs.need(action)
    node_name = scope.node
    if row.confirm == needs.CONFIRM_NODE and confirm != node_name:
        raise DbaError(f"To {action} `{node_name}`, pass `confirm`: \"{node_name}\". Its data is wiped and seeded "
                       "again from another member.")
    donor = options.get("donor")
    if donor is not None and not isinstance(donor, str):
        raise DbaError("`donor` is the name of the member to seed from.")
    what = f"`{node_name}/{scope.component}`" if scope.component else f"`{node_name}`"
    deployment_id = deployment.deployment_id
    sets = _set_kinds(deployment)
    # what can be refused is refused before anyone is asked: read with the
    # shared vendor, then the task's own is opened
    provider = _provider(_open_vendor(deployment, context, shared=True), deployment_id, deployment, store)
    nodes = provider.nodes()
    with engine_lib.Nodes(nodes, provider.access) as handles:
        node = handles.node(node_name)
        # the node's own set, as the provisioner labelled it
        scope.set_name = node.get("set")
        _refuse(deployment, action, kind=as_dict(sets.get(node.get("set"))).get("kind"),
                capabilities=_capabilities(provider))
        if action == "rebuild":
            commands_lib.rebuild_check(sets, node, handles, donor)
        else:
            commands_lib.check(action, node, scope.component, sets, handles)

    def body(stages, handles):
        node = handles.node(node_name)
        if action == "rebuild":
            commands_lib.rebuild(stages, sets, node, handles, donor)
        else:
            # checked again under the lock: the writer may have moved meanwhile
            commands_lib.check(action, node, scope.component, sets, handles)
            commands_lib.run(stages, action, node, scope.component, handles, sets)
        return lambda state: f"{what} is {_DONE[action]}; `{deployment.name}` is {state}."

    return _locked_command(deployment, action, scope, options, caller, policy, ask, store, context, owner,
                           shared=(provider, nodes),
                           labels=deployment.labels(dba_set=node.get("set"), dba_group=node.get("group")),
                           subject=f"`{action}` of {what} in `{deployment.name}`"
                                   + (", which wipes its data" if row.policy == policy_lib.CLASS_DESTROY else ""),
                           title=f"{action.capitalize()} {what.strip('`')} of {deployment.name}", body=body)


def _refuse_locked(provider, store, deployment: _Deployment, nodes, options: dict) -> None:
    """Refuses an action while another operation runs, unless it may break the lock."""
    lock = _read_lock(provider, store, deployment, nodes)
    if _operation(lock) and options.get("break_lock") is not True:
        raise DbaError(f"{store_lib.lock_text(lock)}. {store_lib.LOCK_HELD_HINT}")


def _update_os(deployment: _Deployment, scope: _Scope, options: dict, caller, policy, ask, store, context,
               owner) -> dict:
    """The update_os action (:mod:`.cluster.update_os`) on a set or the whole
    deployment: what is due is read before anyone is asked and again under
    the lock. The management node running it restarts itself last, and
    :func:`finish_update_os` ends the operation then."""
    sets = _set_kinds(deployment)
    names = _scoped_sets(deployment, scope, sets)
    provider = _provider(_open_vendor(deployment, context, shared=True), deployment.deployment_id, deployment, store)
    nodes, own, whole = provider.nodes(), provider.own_node(), scope.scope == needs.SCOPE_DEPLOYMENT
    capabilities = _capabilities(provider)
    _refuse(deployment, "update_os", capabilities=capabilities)
    for name in names:
        _refuse(deployment, "update_os", kind=as_dict(sets[name]).get("kind"), capabilities=capabilities)
    _refuse_locked(provider, store, deployment, nodes, options)   # before every node is read
    with engine_lib.Nodes(nodes, provider.access) as handles:
        planned = update_os_lib.plan(names, sets, handles, whole=whole, own=own)
        alone = [name for name in planned.sets if len(handles.members(name)) == 1]

    def body(stages, handles):
        found = update_os_lib.plan(names, sets, handles, whole=whole, own=own)   # under the lock: as it is now
        notes = update_os_lib.run(stages, found, sets, handles)
        if found.own is None:
            return lambda state: " ".join(["The installed updates are in use.", *notes,
                                           f"`{deployment.name}` is {state}."])
        entry = found.due.found[found.own["name"]]
        summary = " ".join([f"`{own}` itself restarts in some seconds, which ends this connection; the history tells "
                            "how it went.", *notes])

        def handover(history, token):
            # an access of its own: the work's are closed by then
            manager_service.restart_node(provider.access(found.own), entry, {
                "deployment_id": deployment.deployment_id, "history": history, "token": token, "node": own,
                "notes": notes})

        return lambda state: summary, {_HANDOVER: handover}

    what = planned.text()
    warning = (f"; {quoted(alone)} has one member and is down meanwhile" if alone else "") + (
        "; the Workbench is away while its node restarts"
        if any(cat.WORKBENCH in node["components"] for node in [*planned.nodes, planned.own] if node) else "")
    return _locked_command(deployment, "update_os", scope, options, caller, policy, ask, store, context, owner,
                           shared=(provider, nodes), labels=deployment.labels(dba_set=scope.set_name),
                           subject=f"`update_os` of `{scope.set_name or deployment.name}`: {what}{warning}",
                           title=f"Put the installed updates of {scope.set_name or deployment.name} to use", body=body)


def finish_update_os(left: dict, store, context) -> None:
    """Ends an update_os whose last step restarted the node it ran on:
    checks that node, writes the history and releases the lock. ``left`` is
    what the handover of :func:`_update_os` kept."""
    deployment_id = left["deployment_id"]
    record = store.get_record(deployment_id)
    if record is None:
        raise DbaError(f"The deployment {deployment_id} is not known here any more.")
    deployment = _find(store, record["topology_path"], record["target"])
    provider = _provider(_open_vendor(deployment, context), deployment_id, deployment, store)
    with provider.access(next(n for n in provider.nodes() if n["name"] == left["node"])) as access:
        with contextlib.suppress(DbaError):   # one that stays away fails the check
            provider.wait_for_access(access, time)
        locks = _locks(provider, store, deployment)

        def check():
            update_os_lib.returned(access, left["running"])
            return {"summary": " ".join(["The installed updates are in use.", *left["notes"]])}

        try:
            _recorded(locks, store, deployment_id, left["history"], left["token"], check)
        finally:
            try:
                locks.release_lock(deployment_id, left["token"])
            finally:
                _close_locks(locks)


def _locked_command(deployment: _Deployment, action: str, scope: _Scope, options: dict, caller, policy, ask, store,
                    context, owner, *, shared, labels, subject, title, body, policy_class=None) -> dict:
    """What a node or set command does once its own checks passed: refused
    while someone holds the deployment's lock, the policy asked, then a task
    under the lock with the task's own vendor, running ``body(stages,
    handles)`` - which answers ``summary(state)`` - and answering the status
    after it.

    Args:
        shared (tuple): The provider and nodes read with the shared vendor.
        labels (dict): What the policy sees.
        subject (str): How the policy's question names the call.
        title (str): The task's title.
        body: ``body(stages, handles)`` -> ``summary(state)``, or
            ``(summary(state), details)``: ``details`` (a dict) go into the
            task's result beside the status, and the history keeps them.
        policy_class (str): The class the policy sees, where this run's
            options make it another than the action's row says.
    """
    provider, nodes = shared
    _refuse_locked(provider, store, deployment, nodes, options)
    policy_lib.check_call(policy, caller, "dba.run_action", policy_class or needs.need(action).policy, action,
                          labels=labels, ask=ask, subject=subject)
    deployment_id = deployment.deployment_id
    vendor = _open_vendor(deployment, context)
    provider = _provider(vendor, deployment_id, deployment, store)
    try:
        locks = _locks(provider, store, deployment)
    except BaseException:
        vendor.close()
        raise
    revision = (deployment.record or {}).get("design_revision")

    def work(task):
        stages = engine_lib.Stages(task)
        with engine_lib.Nodes(provider.nodes(), provider.access) as handles:
            outcome = body(stages, handles)
        summary, details = outcome if isinstance(outcome, tuple) else (outcome, {})
        status = _status(deployment, deployment_id, provider, None, revision, store=store)
        return {**status, **details, "summary": summary(status["state"]), "stages": stages.records,
                _KEPT: {key: value for key, value in details.items() if key != _HANDOVER}}

    return _run_locked(action, title, deployment_id, vendor, deployment.project, store, caller, owner, work,
                       break_lock=options.get("break_lock") is True, scope=scope.as_dict(), locks=locks)


# The key of a task's result holding what the history keeps besides the
# summary and the stages; _run_locked takes it out of the result.
_KEPT = "_kept"
# And the key of what ends the operation in this process but not the operation: a function of its history record and
# the lock's token, which leaves both to finish_update_os.
_HANDOVER = "_handover"
_DONE = {"start": "started", "stop": "stopped", "restart": "restarted", "kill": "killed", "rebuild": "rebuilt"}


def _set_collection(deployment: _Deployment, scope: _Scope, options: dict, caller, policy, ask, store, context,
                    owner) -> dict:
    """The set_collection action: the agents of the deployment, a set or a
    node collect more often for a time (:func:`monitoring.collect_faster`),
    or at the design's pace again with a ``duration`` of 0."""
    seconds, interval, collectors = monitoring.check_options(options)
    provider = _provider(_open_vendor(deployment, context, shared=True), deployment.deployment_id, deployment, store)
    nodes = provider.nodes()
    _refuse(deployment, "set_collection", capabilities=_capabilities(provider))
    if scope.scope == needs.SCOPE_SET:
        _scoped_sets(deployment, scope, _set_kinds(deployment))
    group = None
    if scope.node:
        with engine_lib.Nodes(nodes, provider.access) as handles:
            node = handles.node(scope.node)
        # the node's own set, as the provisioner labelled it
        scope.set_name, group = node.get("set"), node.get("group")

    def settings(handles):
        return monitoring.fast_settings(handles, monitoring.agents(handles, scope.set_name, scope.node), interval,
                                        collectors)

    if seconds:   # refused before anyone is asked
        with engine_lib.Nodes(nodes, provider.access) as handles:
            settings(handles)

    def body(stages, handles):
        if not seconds:
            ended = monitoring.collect_as_designed(stages, handles,
                                                   monitoring.agents(handles, scope.set_name, scope.node))
            return lambda state: ("The agents collect at the design's interval again." if ended else
                                  "The agents collect at the design's interval already.")
        faster = settings(handles)
        monitoring.collect_faster(stages, handles, faster, seconds)
        names = sorted(faster)
        until = store_lib.timestamp(datetime.now(timezone.utc) + timedelta(seconds=seconds))
        every = f"every {interval} seconds" if interval > 1 else "every second"
        return (lambda state: f"{quoted(names)} collect{'s' if len(names) == 1 else ''} {every} until {until}, "
                              "then at the design's interval again.",
                {"collection": {"nodes": names, "interval": interval, "until": until}})

    what = scope.node or scope.set_name
    place = f"{what} of {deployment.name}" if what else deployment.name
    return _locked_command(deployment, "set_collection", scope, options, caller, policy, ask, store, context, owner,
                           shared=(provider, nodes),
                           labels=deployment.labels(dba_set=scope.set_name, dba_group=group),
                           subject=f"`set_collection` of `{place}`", title=f"Set the collection of {place}", body=body)


def _scoped_sets(deployment: _Deployment, scope: _Scope, sets: dict) -> list:
    """The sets a set or deployment action is on: the one named (or the only
    one, which ``scope`` is given), else every set."""
    if scope.scope == needs.SCOPE_SET:
        scope.set_name = scope.set_name or (next(iter(sets)) if len(sets) == 1 else None)
        if scope.set_name not in sets:
            raise DbaError(f"`{deployment.name}` has no database set `{scope.set_name}`. It has: "
                           f"{quoted(sets) or 'none'}.")
    return [scope.set_name] if scope.set_name else list(sets)


def _set_action(deployment: _Deployment, action: str, scope: _Scope, options: dict, caller, policy, ask, store,
                context, owner) -> dict:
    """``start``, ``stop`` or ``restart`` of a set or of the whole
    deployment - its sets and its other components - as a task under the
    deployment's lock (:func:`commands.run_sets`)."""
    sets = _set_kinds(deployment)
    names = _scoped_sets(deployment, scope, sets)
    whole = scope.scope == needs.SCOPE_DEPLOYMENT
    what = f"`{deployment.name}`" if whole else f"`{scope.set_name}`"
    # what can be refused is refused before anyone is asked: read with the
    # shared vendor, then the task's own is opened
    provider = _provider(_open_vendor(deployment, context, shared=True), deployment.deployment_id, deployment, store)
    nodes = provider.nodes()
    capabilities = _capabilities(provider)
    for name in names:
        _refuse(deployment, action, kind=as_dict(sets[name]).get("kind"), capabilities=capabilities)
    with engine_lib.Nodes(nodes, provider.access) as handles:
        commands_lib.check_sets(action, names, sets, handles)
    def body(stages, handles):
        # checked again under the lock: the sets may have changed meanwhile
        commands_lib.check_sets(action, names, sets, handles)
        notes = commands_lib.run_sets(stages, action, names, sets, handles, others=whole)
        return lambda state: " ".join([f"{what} is {_DONE[action]}; "
                                       + (f"it is {state}." if whole else f"`{deployment.name}` is {state}."), *notes])

    return _locked_command(deployment, action, scope, options, caller, policy, ask, store, context, owner,
                           shared=(provider, nodes),
                           labels=deployment.labels(**({} if whole else {"dba_set": scope.set_name})),
                           subject=f"`{action}` of {what}" + ("" if whole else f" in `{deployment.name}`"),
                           title=f"{action.capitalize()} {what.strip('`')}" + ("" if whole else f" of {deployment.name}"),
                           body=body)


def _upgrade(deployment: _Deployment, scope: _Scope, options: dict, caller, policy, ask, store, context,
             owner) -> dict:
    """The upgrade action on a set, the Workbench of a node, or every set of
    the deployment and its Workbench (:func:`workbench.upgrade`), which comes
    last. For the sets (:mod:`.cluster.upgrade`): the release the file asks for, checked
    against what the members run before anyone is asked and again under the
    lock; then, as a task, the release made ready on every member while the
    servers run, and the kind's ``upgrade_set`` taking the members to it one
    at a time. A set whose members run the release already is passed over
    where the deployment is named."""
    sets = deployment.sets()   # the file's: it decides the release
    option = options.get("version")
    with_workbench = scope.scope != needs.SCOPE_SET
    if scope.scope == needs.SCOPE_COMPONENT:
        if option is not None:
            raise DbaError("`version` is the MariaDB release of a set; the Workbench gets its newest version.")
        names = []
    else:
        names = _scoped_sets(deployment, scope, sets)
    design = _engine_design(deployment)
    provider = _provider(_open_vendor(deployment, context, shared=True), deployment.deployment_id, deployment, store)
    nodes = provider.nodes()
    capabilities = _capabilities(provider)
    _refuse(deployment, "upgrade", capabilities=capabilities)
    for name in names:
        _refuse(deployment, "upgrade", kind=as_dict(sets[name]).get("kind"), capabilities=capabilities)
    install = provider.server_install()
    releases = upgrade_lib.published() if names else None

    def assessed(handles) -> tuple:
        upgrades, benches, passed_over = {}, [], []
        for name in names:
            members = handles.members(name)
            installed, outdated = upgrade_lib.read_installed(handles, members, install)
            stopped = upgrade_lib.read_stopped(handles, members)
            found = upgrade_lib.assess(name, as_dict(sets[name]), installed, releases, option, outdated | stopped)
            if found.refusal is None:
                upgrades[name] = upgrade_lib.Upgrade(found.release, install, installed, outdated, stopped)
            elif not found.up_to_date:
                raise DbaError(found.refusal)
            else:
                passed_over.append(found.refusal)
        if with_workbench:
            benches, told = workbench.assess(design, handles, scope.node)
            passed_over += told
        if not upgrades and not benches:
            raise DbaError(" ".join(passed_over) or f"`{deployment.name}` has nothing to upgrade.")
        commands_lib.check_sets("restart", list(upgrades), sets, handles)
        return upgrades, benches, passed_over

    with engine_lib.Nodes(nodes, provider.access) as handles:
        planned, planned_benches, _ = assessed(handles)
        group = handles.node(scope.node).get("group") if scope.node else None

    def body(stages, handles):
        # again under the lock: the members may have changed meanwhile
        upgrades, benches, passed_over = assessed(handles)
        for name, upgrade in upgrades.items():
            upgrade_lib.stage(stages, name, handles, upgrade)
        notes = []
        for name, upgrade in upgrades.items():
            spec = as_dict(sets[name])
            note = commands_lib.hook(spec.get("kind"), commands_lib.HOOK_UPGRADE_SET)(stages, name, spec, handles,
                                                                                      upgrade)
            notes.append(f"`{name}` runs MariaDB {upgrade.release} on every member." + (f" {note}" if note else ""))
        for message in passed_over:
            stages.task.message(message)
        agreed = {bench.node["name"] for bench in planned_benches}
        for bench in benches:
            if bench.node["name"] not in agreed:   # it ends what users run there, which nobody was asked about
                stages.task.message(f"The Workbench on `{bench.node['name']}` could not be upgraded when this was "
                                    "started: run the upgrade again for it.")
                continue
            workbench.upgrade(stages, handles, bench)
            management.restart(stages, handles, bench.node)
            notes.append(f"The Workbench on `{bench.node['name']}` runs {bench.version}.")
        return lambda state: " ".join([*notes, f"`{deployment.name}` is {state}."])

    what = " and ".join([*(f"`{name}` to MariaDB {upgrade.release}" for name, upgrade in planned.items()),
                         *(f"the Workbench on `{b.node['name']}` to {b.version}" for b in planned_benches)])
    ends = ", which ends what the Workbench's users run there" if planned_benches else ""
    return _locked_command(deployment, "upgrade", scope, options, caller, policy, ask, store, context, owner,
                           shared=(provider, nodes),
                           labels=deployment.labels(dba_set=scope.set_name, dba_group=group),
                           subject=f"`upgrade` of {what} in `{deployment.name}`{ends}",
                           title=f"Upgrade {what.replace('`', '')} in {deployment.name}", body=body)


def _confirm(ask, question: str, action_class: Optional[str] = None) -> None:
    """The user's yes to ``question``, before an action's task starts;
    with :class:`policy.AskOnce`, counted for ``action_class``.

    Raises:
        DbaError: Nobody can be asked, or the user did not confirm.
    """
    if ask is None:
        raise DbaError(f"{question} This needs the user's confirmation, which cannot be asked here. Nothing was done.")
    confirmed = (ask.confirm(action_class, question) if isinstance(ask, policy_lib.AskOnce) and action_class
                 else ask(question))
    if not confirmed:
        raise DbaError(f"{question} The user did not confirm it. Nothing was done.")


def _client_action(deployment: _Deployment, action: str, scope: _Scope, context, store, tool: str) -> tuple:
    """What an action running a client apart from the servers starts from:
    its one set's name and spec, the provider and its nodes, refused where
    the target does not offer the action, and the provider's client of
    ``tool``."""
    sets = _set_kinds(deployment)
    [name] = _scoped_sets(deployment, scope, sets)
    spec = as_dict(sets[name])
    provider = _provider(_open_vendor(deployment, context, shared=True), deployment.deployment_id, deployment, store)
    nodes = provider.nodes()
    _refuse(deployment, action, kind=spec.get("kind"), capabilities=_capabilities(provider))
    return name, spec, provider, nodes, provider.client(tool)


def _benchmark(deployment: _Deployment, scope: _Scope, options: dict, caller, policy, ask, store, context,
               owner) -> dict:
    """The benchmark action on a set (:mod:`.cluster.benchmark`): its
    options, its writer and readers and the data it holds checked before
    anyone is asked - a set holding data needs ``allow_data`` and then the
    user's yes - and again under the lock; then, as a task, the run, whose
    results are the task's ``benchmark`` and kept in the history."""
    checked = benchmark_lib.check_options(options)
    name, spec, provider, nodes, client = _client_action(deployment, "benchmark", scope, context, store,
                                                         provider_lib.TOOL_SYSBENCH)

    def holding(handles) -> list:
        targets = client_run.targets_of(name, spec, handles)
        found = benchmark_lib.schemas_with_data(handles.access(targets.writer))
        if found and not checked["allow_data"]:
            raise DbaError(f"`{name}` holds data in {quoted(found)}. The benchmark adds a schema of its own and "
                           "loads the servers for a while; to run it all the same, give the option `allow_data`.")
        return found

    with engine_lib.Nodes(nodes, provider.access) as handles:
        found = holding(handles)
    if found:
        question = (f"`{name}` in `{deployment.name}` holds data in {quoted(found)}. The benchmark adds the schema "
                    f"`{benchmark_lib.SCHEMA}`, drops it afterwards, and loads the servers for about "
                    f"{len(checked['workloads']) * checked['seconds'] // 60 + 1} minutes. Run it?")
        _confirm(ask, question)

    def body(stages, handles):
        holding(handles)   # again under the lock
        result = benchmark_lib.run(stages, name, spec, handles, client, checked)
        return (lambda state: f"{benchmark_lib.summary(result)} `{deployment.name}` is {state}.",
                {"benchmark": result})

    return _locked_command(deployment, "benchmark", scope, options, caller, policy, ask, store, context, owner,
                           shared=(provider, nodes), labels=deployment.labels(dba_set=name),
                           subject=f"`benchmark` of `{name}` in `{deployment.name}`",
                           title=f"Benchmark {name} of {deployment.name}", body=body)


def _backup(deployment: _Deployment, scope: _Scope, options: dict, caller, policy, ask, store, context,
            owner) -> dict:
    """The backup action on a set (:mod:`.cluster.backup`): its options,
    its S3 target and its writer checked before the task; then, as a task,
    the dump, whose location and figures are the task's ``backup`` and kept
    in the history."""
    checked = backup_lib.check_options(options)
    name, spec, provider, nodes, client = _client_action(deployment, "backup", scope, context, store,
                                                         provider_lib.TOOL_SHELL)
    target = s3_targets.read_target(checked["s3_target"], context)
    with engine_lib.Nodes(nodes, provider.access) as handles:
        client_run.targets_of(name, spec, handles)   # a set without a writer is refused before the task
    prefix = checked["prefix"] or backup_lib.default_prefix(deployment.name, name)

    def body(stages, handles):
        result = backup_lib.run(stages, name, spec, handles, client, target, checked, prefix)
        return (lambda state: f"{backup_lib.summary(result)} `{deployment.name}` is {state}.", {"backup": result})

    return _locked_command(deployment, "backup", scope, options, caller, policy, ask, store, context, owner,
                           shared=(provider, nodes), labels=deployment.labels(dba_set=name),
                           subject=f"`backup` of `{name}` in `{deployment.name}`",
                           title=f"Back up {name} of {deployment.name} to s3://{target['bucket']}/{prefix}",
                           body=body)


def _restore(deployment: _Deployment, scope: _Scope, options: dict, caller, policy, ask, store, context,
             owner) -> dict:
    """The restore action on a set (:mod:`.cluster.restore`): its options,
    the dump - the history's newest backup of the set without ``prefix`` -
    its S3 target and the schemas the set holds of it checked before the
    task; with ``replace`` where the set may hold some, the user is asked
    and the run is of the destroy class. Then, as a task, the load, whose
    figures are the task's ``restore`` and kept in the history."""
    checked = restore_lib.check_options(options)
    name, spec, provider, nodes, client = _client_action(deployment, "restore", scope, context, store,
                                                         provider_lib.TOOL_SHELL)
    dump = restore_lib.find_dump(store.list_history(deployment.deployment_id, limit=store_lib.HISTORY_LIMIT), name,
                                 checked["s3_target"], checked["prefix"])
    target = s3_targets.read_target(dump["s3_target"], context)
    url = shell_client.url(target, dump["prefix"])

    def clashing(handles) -> Optional[list]:
        targets = client_run.targets_of(name, spec, handles)   # a set without a writer is refused here
        found = restore_lib.conflicts(dump, client_run.schemas_with_tables(handles.access(targets.writer)))
        if found and not checked["replace"]:
            raise DbaError(f"`{name}` holds tables in {quoted(found)} already, which the dump in {url} holds too. "
                           "To drop the dump's objects there and load them again, give the option `replace`.")
        return found

    with engine_lib.Nodes(nodes, provider.access) as handles:
        found = clashing(handles)
    # a replace that may drop something is destroy: what the set holds there is lost
    # with `users` the shell drops the dump's accounts the set has too, whatever schemas clash
    destroys = checked["replace"] and (found != [] or checked["users"])
    if destroys:
        what = (f"the objects of the dump in {quoted(found)}" if found
                else "every object of the dump that it holds already" if found is None
                else "the objects of the dump that it holds already")
        accounts = ", and the dump's accounts that it has," if checked["users"] else ""
        question = (f"Restoring {url} into `{name}` in `{deployment.name}` drops {what}{accounts} and loads them "
                    "again from the dump; what they hold now is lost. Run it?")
        ask = policy_lib.AskOnce(ask) if ask is not None else None   # an agent's destroy is not asked twice
        _confirm(ask, question, policy_lib.CLASS_DESTROY)

    def body(stages, handles):
        # again under the lock: a replace that drops something now was asked about, and is of the destroy class
        if clashing(handles) != [] and checked["replace"] and not destroys:
            raise DbaError(f"`{name}` holds tables of the dump in {url} by now, which `replace` would drop. Nothing "
                           "was done; run the restore again to be asked about it.")
        result = restore_lib.run(stages, name, spec, handles, client, target, checked, dump)
        return (lambda state: f"{restore_lib.summary(result)} `{deployment.name}` is {state}.", {"restore": result})

    return _locked_command(deployment, "restore", scope, options, caller, policy, ask, store, context, owner,
                           shared=(provider, nodes), labels=deployment.labels(dba_set=name),
                           policy_class=policy_lib.CLASS_DESTROY if destroys else None,
                           subject=f"`restore` of {url} into `{name}` in `{deployment.name}`"
                                   + (", replacing what it holds of the dump" if destroys else ""),
                           title=f"Restore {url} into {name} of {deployment.name}", body=body)


def run_action(action: str, topology_path=None, target=None, deployment_id=None, *, set_name=None,
               node=None, component=None, options=None, confirm=None, caller=None, policy=None,
               ask=None, store=None, context=api_keys.CONTEXT_GUI, owner=None) -> dict:
    """``dba.run_action``: starts an action on a deployment, a set, a
    node or a component, as a task.

    What an action needs - of the target, the engine, the file and the
    deployment - its policy class and its confirmation are its row in
    :data:`needs.NEEDS`; what is not offered is refused before the policy
    is asked.

    Args:
        action (str): One of the actions of options.ACTIONS, or of the
            package repository's (:data:`.packages.service.ACTIONS`), which
            takes ``options`` and at most ``topology_path``.
        topology_path (str): The project file, with ``target``.
        target (str): The target whose deployment is meant.
        deployment_id (str): Or the deployment's id; not for deploy and upgrade.
        set_name (str): The set; may be left out while there is one.
        node (str): The node.
        component (str): The component instance id.
        options (dict): The action's options.
        confirm (str): For a forced choice, and for rebuild: the name of
            the node chosen; for delete the deployment's,
            ``<topology>/<target>``.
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
    if action in package_service.ACTIONS:
        if any(value is not None for value in (target, deployment_id, set_name, node, component, confirm)):
            raise DbaError(f"`{action}` works on the package repository, not on a deployment: it takes `options`"
                           + (" and `topology_path` only." if package_service.ACTIONS[action]["topology"]
                              else " only."))
        return package_service.change_packages(action, options, topology_document(topology_path), caller=caller,
                                               policy=policy, owner=owner, ask=ask, context=context)
    if action not in options_lib.ACTIONS:
        raise DbaError(f"`{action}` is no action. Use one of "
                       f"{quoted([*options_lib.ACTIONS, *package_service.ACTIONS])}.")
    row = needs.need(action)
    options = options or {}
    if not isinstance(options, dict):
        raise DbaError("`options` must be a JSON object.")
    allowed = options_lib.action_options(action)
    unknown = sorted(set(options) - set(allowed))
    if unknown:
        raise DbaError(f"`{action}` takes the options {quoted(allowed)}, not {quoted(unknown)}.")
    if confirm is not None and not isinstance(confirm, str):
        raise DbaError("`confirm` is a text: the name of the node chosen, or of the deployment to delete.")
    store = store or store_lib.FileStore()
    if _is_the_nodes(store, topology_path, deployment_id):
        return manager_client.run_action({"action": action, "deployment_id": deployment_id, "set_name": set_name,
                                          "node": node, "component": component, "options": options,
                                          "confirm": confirm}, caller, ask, owner)
    if row.file and topology_path is None:
        raise DbaError(f"`{action}` works from the project file; name it with `topology_path` and `target`.")

    deployment = _find(store, topology_path, target, deployment_id)
    scope = _scope(deployment, action, set_name, node, component)
    if action == "delete":
        return _delete(deployment, options, confirm, caller, policy, ask, store, context, owner)
    if deployment.record is None and row.deployed:
        raise DbaError(f"`{deployment.name}` is not deployed. Deploy it first with the deploy action.")
    _refuse(deployment, action, kind=scope.kind, scope=scope.scope)
    if action == "deploy":
        ask = policy_lib.AskOnce(ask) if ask is not None else None   # checked again with the plan's class
        policy_lib.check_call(policy, caller, "dba.run_action", row.policy, action,
                              labels=deployment.labels(dba_set=scope.set_name), ask=ask,
                              subject=_deploy_subject(deployment, options))
        return _deploy(deployment, options, caller, policy, ask, store, context, owner)
    if action == "upgrade":
        return _upgrade(deployment, scope, options, caller, policy, ask, store, context, owner)
    if action == "benchmark":
        return _benchmark(deployment, scope, options, caller, policy, ask, store, context, owner)
    if action == "backup":
        return _backup(deployment, scope, options, caller, policy, ask, store, context, owner)
    if action == "restore":
        return _restore(deployment, scope, options, caller, policy, ask, store, context, owner)
    if action == "set_collection":
        return _set_collection(deployment, scope, options, caller, policy, ask, store, context, owner)
    if action == "update_os":
        return _update_os(deployment, scope, options, caller, policy, ask, store, context, owner)
    if row.engine == needs.ENGINE_ACTION:
        return _engine_action(deployment, action, scope, options, confirm, caller, policy, ask, store, context,
                              owner)
    if action in commands_lib.SET_COMMANDS and scope.scope in (needs.SCOPE_DEPLOYMENT, needs.SCOPE_SET):
        return _set_action(deployment, action, scope, options, caller, policy, ask, store, context, owner)
    return _node_action(deployment, action, scope, options, confirm, caller, policy, ask, store, context, owner)


def _engine_action(deployment: _Deployment, action: str, scope: _Scope, options: dict, confirm, caller, policy,
                   ask, store, context, owner) -> dict:
    """An action the kind's module carries out on a set (``switchover``,
    ``failover``: :func:`engine.act`, contract 7.1), as a task under the
    deployment's lock."""
    row = needs.need(action)
    sets = _set_kinds(deployment)
    set_name = scope.set_name or (next(iter(sets)) if len(sets) == 1 else None)
    spec = as_dict(sets.get(set_name))
    scope.set_name = set_name
    vendor = _open_vendor(deployment, context)
    locks = None
    try:
        provider = _provider(vendor, deployment.deployment_id, deployment, store)
        _refuse(deployment, action, kind=spec.get("kind"), capabilities=_capabilities(provider))
        if set_name not in sets:
            raise DbaError(f"`{deployment.name}` has no database set `{set_name}`.")
        lock = _read_lock(provider, store, deployment)
        if _operation(lock) and options.get("break_lock") is not True:
            raise DbaError(f"{store_lib.lock_text(lock)}. {store_lib.LOCK_HELD_HINT}")
        policy_lib.check_call(policy, caller, "dba.run_action", row.policy, action,
                              labels=deployment.labels(dba_set=set_name), ask=ask,
                              subject=f"`{action}` of `{set_name}` in `{deployment.name}`")
        locks = _locks(provider, store, deployment)
    except BaseException:
        _close_locks(locks)
        vendor.close()
        raise
    deployment_id = deployment.deployment_id
    action_options = {k: v for k, v in options.items() if k not in options_lib.COMMON_OPTIONS}

    def work(task):
        with engine_lib.Nodes(provider.nodes(), provider.access) as handles:
            outcome = engine_lib.act(task, action, set_name, spec, handles, options=action_options,
                                     confirm=confirm)
        status = _status(deployment, deployment_id, provider, None, deployment.record.get("design_revision"),
                         store=store)
        return {**status, "summary": outcome.summary, "stages": outcome.stages}

    return _run_locked(action, f"{action.capitalize()} `{set_name}` of {deployment.name}", deployment_id, vendor,
                       deployment.project, store, caller, owner, work, break_lock=options.get("break_lock") is True,
                       scope=scope.as_dict(), locks=locks)


def _delete(deployment: _Deployment, options: dict, confirm, caller, policy, ask, store, context, owner) -> dict:
    """The delete action: once the deployment's name - and its vendor
    project, and the name again for its data - confirm it, starts deleting
    everything carrying its label at the vendor, as a task; the data volumes
    only with ``delete_data``. The record, the file's entry and the lock go
    last, the history stays."""
    if deployment.record is None:
        raise DbaError(f"`{deployment.name}` is not deployed; there is nothing to delete.")
    options = {name: value for name, value in options.items() if value is not None}
    delete_data = options.get("delete_data", False)
    if not isinstance(delete_data, bool):
        raise DbaError("The option `delete_data` is true or false.")
    if "confirm_delete_data" in options and not delete_data:
        raise DbaError("The option `confirm_delete_data` goes with `delete_data`: true. Without it the data volumes "
                       "are kept.")
    project = deployment.record.get("project")
    wrong = []
    if confirm != deployment.name:
        wrong.append(f"`confirm`: \"{deployment.name}\"")
    if cat.has_projects(deployment.vendor) and options.get("confirm_project") != project:
        wrong.append(f"the option `confirm_project`: \"{project}\"")
    if delete_data and options.get("confirm_delete_data") != deployment.name:
        wrong.append(f"the option `confirm_delete_data`: \"{deployment.name}\"")
    if wrong:
        raise DbaError(f"To delete `{deployment.name}`, pass {' and '.join(wrong)}. Everything carrying its "
                       "label at the vendor is deleted" + (", its data volumes included." if delete_data else
                                                         "; its data volumes are kept."))
    _refuse(deployment, "delete")
    policy_lib.check_call(policy, caller, "dba.run_action", needs.need("delete").policy, "delete",
                          labels=deployment.labels(), ask=ask)
    deployment_id = deployment.deployment_id
    vendor = _open_vendor(deployment, context)
    locks = None
    try:
        _remember(store, deployment, deployment_id)
        provider = _provider(vendor, deployment_id, deployment, store)
        # held on a node the delete deletes: its release fails, and the lock goes with the node
        locks = _locks(provider, store, deployment)
    except BaseException:
        _close_locks(locks)
        vendor.close()
        raise

    def work(task):
        kept = provider.destroy(task, keep_volumes=not delete_data,
                                last=None if locks is store else locks.node_name)
        summary = (f"`{deployment.name}` is deleted at {vendor.display_name}"
                   + (f"; its data volumes {quoted(kept)} are kept, and the next deploy of the target takes them "
                      "again." if kept else "."))
        return {"deployment_id": deployment_id, "name": deployment.name, "kept_volumes": kept, "summary": summary}

    def finish():
        # the record and the file's entry go last: the history is found
        # through the record. The file keeps the target's id - the next
        # deploy finds kept volumes by it - and drops what tells of a deployment.
        kept = {"deployment_id": deployment_id} if doc_lib.is_deployment_uuid(deployment_id) else None
        _edit_file_entry(deployment.topology_path, deployment.target, lambda entry: kept, only_if_id=deployment_id)
        store.delete_record(deployment_id)

    return _run_locked("delete", f"Delete {deployment.name} at {vendor.display_name}", deployment_id, vendor,
                       project, store, caller, owner, work, finish=finish, locks=locks)
