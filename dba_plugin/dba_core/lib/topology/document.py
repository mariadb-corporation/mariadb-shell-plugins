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

"""Reading, writing and hashing a topology project file.

A topology is one JSON file, ``<name>.topology.json``, written with sorted
keys and two-space indentation so that its diffs in git stay small
(dba_plugin/docs/topology-manager-contract.md, section 3). Two hashes are
taken of it:

* :func:`document_hash` covers the whole document; a change is made against
  it (``base_hash``), so that two writers cannot overwrite each other
  unnoticed.
* :func:`design_revision` covers the design and one target's entry. It is
  what a deployment records as applied, and what the plan compares; moving a
  figure or adding another target leaves it as it is.

Each target on a shared vendor holds its deployment id in the file's
``deployments`` entry from the moment it is made (:func:`with_deployment_ids`):
a random UUID, so that copies of the file in git name one deployment, and a
new or copied target another. Names and labels carry its short form,
:func:`deployment_label`.

Writing does not validate: a design can be saved half done, and validation
(:mod:`.validation`) says what keeps it from being deployed.
"""

# cSpell:ignore mysqlsh MariaDB

import hashlib
import json
import os
import tempfile
import uuid
from typing import Optional

from dba_plugin.dba_core.lib.general import DbaError, as_dict
from dba_plugin.dba_core.lib.topology import catalogue

FORMAT = "mariadb-topology/1"
FILE_SUFFIX = ".topology.json"

# The name of the set, group and target a new topology starts with.
FIRST_SET = "main"
FIRST_GROUP = "db"
FIRST_TARGET = "local"

# How many hex digits of a SHA-256 a hash keeps. 64 bits: enough to tell two
# versions of one file apart, and short enough for a label value.
HASH_LENGTH = 16


# What a deployment's label - and its Galera cluster's name - carries of its id:
# ``dp-`` and this many hex digits of the UUID (48 bits).
LABEL_DIGITS = 12
LABEL_PREFIX = "dp-"


class TopologyFileError(DbaError):
    """A topology project file that cannot be read, or written."""


def _hash(value) -> str:
    """The hash of a JSON value, independent of key order and whitespace."""
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:HASH_LENGTH]


def document_hash(document: dict) -> str:
    """The hash of a whole document, which a change names as its base_hash."""
    return _hash(document)


def group_counts(document: dict, target: str) -> dict:
    """Each group's node count as a target gets it: the target's own count,
    else the design's."""
    overrides = as_dict(as_dict(as_dict(document.get("targets")).get(target)).get("groups"))
    return {name: as_dict(overrides.get(name)).get("count", as_dict(group).get("count"))
            for name, group in as_dict(as_dict(document.get("design")).get("groups")).items()}


def gateway_group(document: dict, target: str) -> Optional[str]:
    """The group whose node is the gateway of a target's private network:
    the one its ``gateway`` names, else the only one hosting ``monitoring``.
    None where the target has no ``private_network``, or no such group."""
    spec = as_dict(as_dict(document.get("targets")).get(target))
    if not spec.get("private_network"):
        return None
    if spec.get("gateway"):
        return spec["gateway"]
    groups = as_dict(as_dict(document.get("design")).get("groups"))
    hosting = [name for name, group in groups.items()
               if catalogue.MONITORING in (as_dict(group).get("components") or [])]
    return hosting[0] if len(hosting) == 1 else None


def changed_while_fixed(before: dict, after: dict, target: str) -> list:
    """The settings of a target that differ between two documents and cannot
    change while it is deployed (:func:`catalogue.fixed_while_deployed`).
    The gateway counts as the group it is, named or by default, so a design
    that makes another group the default one changes it; one left undecided
    is validation's to report, and may be settled by a later change: a plan
    refuses another gateway than the one the nodes have."""
    old, new = (as_dict(as_dict(document.get("targets")).get(target)) for document in (before, after))
    changed = {key for key in catalogue.fixed_while_deployed(old.get("vendor")) if old.get(key) != new.get(key)}
    if old.get("private_network") and new.get("private_network"):
        changed.discard("gateway")
        was, gateway = gateway_group(before, target), gateway_group(after, target)
        if was and gateway and gateway != was:
            changed.add("gateway")
    return sorted(changed)


def new_deployment_uuid() -> str:
    """A new deployment id: a random UUID, as the project file holds it."""
    return str(uuid.uuid4())


def is_deployment_uuid(value) -> bool:
    """Whether a value is a deployment id as the project file holds it: a
    UUID, lowercase, with its dashes."""
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def deployment_label(deployment_id: str) -> str:
    """What names and the ``dba_deployment`` label carry of a deployment id:
    ``dp-`` and the first 12 hex digits of its UUID. An id that is no UUID -
    a local deployment's, which is its label already, or one from before the
    ids were UUIDs - is its own label."""
    if not is_deployment_uuid(deployment_id):
        return deployment_id
    return LABEL_PREFIX + deployment_id.replace("-", "")[:LABEL_DIGITS]


def new_local_deployment_id() -> str:
    """A new id of a deployment on a local vendor (containers), which only
    this machine's record holds: random, in the form of a label."""
    return deployment_label(new_deployment_uuid())


def is_deployed(entry) -> bool:
    """Whether a target's ``deployments`` entry tells of a deployment: a
    deploy wrote the vendor into it. Before that it holds the id alone."""
    return isinstance(entry, dict) and "vendor" in entry


def with_deployment_ids(document: dict) -> dict:
    """The document with a ``deployments`` entry holding an id for each
    target on a shared vendor that has none - a new or renamed target, or a
    file from before the ids - and without the entries of targets that are
    gone, and of targets on a local vendor that are not deployed: a local
    deployment's id is this machine's (contract section 3.5)."""
    current = as_dict(document.get("deployments"))
    entries = {}
    for name, spec in as_dict(document.get("targets")).items():
        entry = current.get(name)
        if is_deployed(entry):
            entries[name] = entry
        elif not catalogue.is_local(as_dict(spec).get("vendor")):
            entry = as_dict(entry)
            entries[name] = entry if entry.get("deployment_id") else {**entry, "deployment_id": new_deployment_uuid()}
    return document if entries == current and "deployments" in document else {**document, "deployments": entries}


def design_revision(document: dict, target: str) -> str:
    """The revision of the design as one target gets it: the design and the
    target's entry, nothing else.

    Raises:
        DbaError: The document has no such target.
    """
    targets = document.get("targets")
    if not isinstance(targets, dict) or target not in targets:
        raise DbaError(f"The topology has no target `{target}`.")
    return _hash({"design": document.get("design"), "target": targets[target]})


def file_name(name: str) -> str:
    """The file name of a topology called ``name``."""
    return f"{name}{FILE_SUFFIX}"


def _absolute(path, what) -> str:
    if not isinstance(path, str) or not path.strip():
        raise DbaError(f"`topology_path` must name {what}.")
    return os.path.abspath(os.path.expanduser(path))


def resolve_path(path) -> str:
    """The absolute path of a project file, refusing one of another kind of file.

    Raises:
        DbaError: The path names no topology file.
    """
    path = _absolute(path, "a topology file")
    if not path.endswith(FILE_SUFFIX):
        raise DbaError(f"A topology file's name ends in `{FILE_SUFFIX}`; {path} does not.")
    return path


def creation_path(path, name: str) -> str:
    """Where a new topology called ``name`` is written: ``path`` itself, or
    the file named after the topology in the folder ``path`` names.

    Raises:
        DbaError: The path names another file.
    """
    path = _absolute(path, "the topology file, or the folder to create it in")
    if os.path.isdir(path):
        return os.path.join(path, file_name(name))
    if os.path.basename(path) != file_name(name):
        raise DbaError(f"The file of the topology `{name}` is named {file_name(name)}; "
                       "give that name, or the folder to create it in.")
    return path


def dumps(document: dict) -> str:
    """A document as its file holds it."""
    return json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def loads(text: str, path: str = "the topology file") -> dict:
    """A document from the text of its file.

    Raises:
        TopologyFileError: The text is no JSON object.
    """
    try:
        document = json.loads(text)
    except json.JSONDecodeError as e:
        raise TopologyFileError(
            f"{path} is not valid JSON: {e.msg} at line {e.lineno}, column {e.colno}."
        ) from e
    if not isinstance(document, dict):
        raise TopologyFileError(f"{path} does not hold a JSON object, so it is no topology file.")
    return document


def load(path: str) -> dict:
    """Reads a topology project file.

    Raises:
        TopologyFileError: It cannot be read, or is no JSON object.
    """
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError as e:
        raise TopologyFileError(f"There is no topology file at {path}.") from e
    except (OSError, UnicodeDecodeError) as e:
        raise TopologyFileError(f"{path} cannot be read: {e}") from e
    return loads(text, path)


def save(path: str, document: dict) -> str:
    """Writes a topology project file whole, and atomically: a reader sees the
    old file or the new one, never part of it.

    Returns:
        str: The new document's hash.

    Raises:
        TopologyFileError: It cannot be written.
    """
    write_atomically(path, dumps(document))
    return document_hash(document)


def write_atomically(path: str, text: str) -> None:
    """Writes a text file whole, through a temporary file in the same folder
    renamed over it, keeping the mode the file had.

    Raises:
        TopologyFileError: It cannot be written.
    """
    folder = os.path.dirname(os.path.abspath(path))
    temporary = None
    try:
        # A temporary file is made readable by its owner only; the file keeps
        # the mode it had, and a new one gets the usual mode of a file.
        try:
            mode = os.stat(path).st_mode & 0o777
        except FileNotFoundError:
            mode = 0o644
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=folder, prefix=".topology-", suffix=".tmp", delete=False
        ) as f:
            temporary = f.name
            f.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except (OSError, UnicodeEncodeError) as e:
        if temporary is not None and os.path.exists(temporary):
            os.remove(temporary)
        raise TopologyFileError(f"{path} cannot be written: {e}") from e


def new_document(name: str, version: str, kind: str = catalogue.KIND_GALERA, nodes: int = 3) -> dict:
    """A new topology: one database set, one group of database nodes and a
    target on the local container engine.

    The values are not checked here; validation reports what is wrong with
    them, as for any other document.

    Args:
        name (str): The topology's name.
        version (str): The server series, such as 11.8, or an exact version.
        kind (str): The set's kind: async or galera.
        nodes (int): How many database nodes.
    """
    return {
        "deployments": {},
        "design": {
            "components": {},
            "groups": {
                FIRST_GROUP: {"components": [catalogue.MARIADB], "count": nodes, "set": FIRST_SET},
            },
            "links": [],
            "sets": {
                FIRST_SET: {
                    "kind": kind,
                    "options": {},
                    "packages": catalogue.PACKAGES_COMMUNITY,
                    "tls": "on",
                    "version": version,
                },
            },
            "ssh_keys": {},
        },
        "format": FORMAT,
        "layouts": {"logical": {"figures": {}}, "physical": {}},
        "name": name,
        "targets": {FIRST_TARGET: {"vendor": catalogue.VENDOR_CONTAINER}},
    }
