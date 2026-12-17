# Copyright (c) 2026, MariaDB plc.
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
# This program is designed to work with certain software (including
# but not limited to OpenSSL) that is licensed under separate terms, as
# designated in a particular file or component or in included license
# documentation.  The authors of MySQL hereby grant you an additional
# permission to link the program and your derivative works with the
# separately licensed software that they have either included with
# the program or referenced in the documentation.
# This program is distributed in the hope that it will be useful,  but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""The schemas a project's objects reference: msm.project.json's
`schemaDependencies`.

A project defines one schema, but its foreign keys (and views, routines)
may name another schema's tables. Each such schema is a dependency, of one
of two kinds:

- A name (`"sakila"`): a stored reference. The CREATE statements of the
  other schema's objects that this project needs are kept in
  `development/references/<file name>.sql`, unqualified, outlined on their
  own. No SOURCE directive names the file, so no release or deployment ever
  holds it: the objects are this project's assumption about a schema that
  something else deploys.
- An object (`{"schema": "sakila", "project": "../sakila.msm.project"}`): a
  linked project. The other schema is another MSM project, its path relative
  to this project's folder; its development state is read from there, and
  nothing of it is stored here.

The development snapshot keeps what each dependency holds in its member
`referenced_schemas` (see modeling); the catalog of a release leaves it out.

No shell or msm imports at module level, as diagrams.py: management imports
this module.
"""

import os
from dataclasses import dataclass
from typing import Optional

# The folder of the stored references, in the project's development folder
REFERENCES_FOLDER = "references"
SETTING = "schemaDependencies"

FILE_ORIGIN = "file"
PROJECT_ORIGIN = "project"


@dataclass(frozen=True)
class Dependency:
    """A schema a project references.

    Attributes:
        schema: The schema's name, as the project's SQL names it.
        project: For a linked project, its folder as stored (relative to
            the project's folder, or absolute); None for a stored reference.
    """

    schema: str
    project: Optional[str] = None

    @property
    def origin(self) -> str:
        """Where its objects come from: `file` or `project`."""
        return FILE_ORIGIN if self.project is None else PROJECT_ORIGIN


def _entry_problem(entry) -> Optional[str]:
    """Why an entry of schemaDependencies is none msm reads, or None."""
    if isinstance(entry, str):
        return None if entry.strip() else "a schema name cannot be empty"
    if not isinstance(entry, dict):
        return "each entry is a schema name or an object {schema, project}"
    unknown = sorted(set(entry) - {"schema", "project"})
    if unknown:
        return f"an object entry takes `schema` and `project` only, not {', '.join(unknown)}"
    for key in ("schema", "project"):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            return f"an object entry needs `{key}`, a non-empty string"
    return None


def checked(value, schema_name: Optional[str] = None) -> list:
    """The dependencies of a schemaDependencies value, refusing one msm
    cannot read.

    Args:
        value: The setting's value; None (or missing) is no dependency.
        schema_name: The project's own schema, which cannot be one.

    Returns:
        The Dependency of each entry, in order.

    Raises:
        ValueError: For a value that is no list, an entry that is neither
            a name nor {schema, project}, a schema listed twice (case
            ignored) or two stored references whose files would be one, or
            the project's own schema.
    """
    from msm_plugin.lib import management  # A cycle at import time otherwise

    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(
            f"`{SETTING}` must be a list of schema names or {{schema, project}} objects."
        )
    found = []
    names, files = set(), {}
    for entry in value:
        problem = _entry_problem(entry)
        if problem is not None:
            raise ValueError(f"`{SETTING}`: {problem}.")
        dependency = (
            Dependency(entry) if isinstance(entry, str)
            else Dependency(entry["schema"], entry["project"])
        )
        problem = management.server_name_problem(dependency.schema, "schema name")
        if problem is not None:
            raise ValueError(f"`{SETTING}`: {problem}")
        key = dependency.schema.lower()
        if key in names:
            raise ValueError(f"`{SETTING}` lists the schema `{dependency.schema}` twice.")
        if schema_name is not None and key == schema_name.lower():
            raise ValueError(
                f"`{SETTING}` lists the project's own schema `{dependency.schema}`."
            )
        names.add(key)
        if dependency.project is None:
            file_name = reference_file_name(dependency.schema)
            other = files.get(file_name.lower())
            if other is not None:
                raise ValueError(
                    f"`{SETTING}`: the stored references of `{other}` and "
                    f"`{dependency.schema}` would both be kept in `{file_name}`."
                )
            files[file_name.lower()] = dependency.schema
        found.append(dependency)
    return found


def find(settings: dict, schema: str) -> Optional[Dependency]:
    """The project's dependency of a schema (case ignored), stored or
    linked; None where it does not refer to it."""
    key = schema.lower()
    return next((each for each in dependencies(settings) if each.schema.lower() == key), None)


def not_referred(schema: str) -> ValueError:
    """The error for a schema the project does not refer to."""
    return ValueError(
        f"The project does not refer to the schema `{schema}`: add it to the project's "
        f"{SETTING} setting, or import it from a server as a stored reference."
    )


def dependencies(settings: dict) -> list:
    """The project's dependencies, see checked(), read leniently: the stored
    setting may predate checked() (format 1 took any non-empty string) or be
    edited by hand, and a dependency never blocks the project's own work. An
    entry checked() refuses is left out, as is a later one of a schema or a
    stored reference's file already listed. The project's own schema is not
    checked against them here (the settings' writer does)."""
    value = settings.get(SETTING)
    found = []
    for entry in value if isinstance(value, list) else []:
        try:
            found.append(checked(_entries_of(found) + [entry])[-1])
        except ValueError:
            continue
    return found


def _entries_of(found: list) -> list:
    """The schemaDependencies entries of dependencies, for checked()."""
    return [
        dependency.schema if dependency.project is None
        else {"schema": dependency.schema, "project": dependency.project}
        for dependency in found
    ]


def removed(old_settings: dict, new_settings: dict) -> list:
    """The dependencies of old_settings that new_settings loses: a schema
    no longer referenced, and a stored reference that becomes a linked
    project of the same schema (whose file goes while the schema stays
    referenced)."""
    return [
        dependency for dependency in dependencies(old_settings)
        if (now := find(new_settings, dependency.schema)) is None
        or (dependency.project is None and now.project is not None)
    ]


def stored_file(development: str, dependency: Dependency) -> Optional[str]:
    """The file of a stored reference (reference_file()); None for a
    linked project, which has none here."""
    return None if dependency.project is not None else reference_file(
        development, dependency.schema
    )


def files_lost(development: str, removed_dependencies: list, new_settings: dict) -> list:
    """The stored reference files of removed_dependencies (removed()) that
    go: not one new_settings still keeps (another spelling of a schema
    name can map to the same file name)."""
    kept = {stored_file(development, each) for each in dependencies(new_settings)}
    return [
        path for path in (stored_file(development, each) for each in removed_dependencies)
        if path is not None and path not in kept
    ]


def project_keys(snapshot: Optional[dict], schema: str) -> list:
    """(own table, foreign key name, referenced table, referenced columns)
    of the project's foreign keys into schema."""
    from msm_plugin.lib import diagrams

    keys = []
    for table in (snapshot or {}).get("tables", []):
        for key in table.get("foreign_keys", []):
            target = key.get("references") or {}
            if isinstance(target.get("schema"), str) and diagrams.same_name(
                target["schema"], schema
            ):
                keys.append((table.get("name"), key.get("name"), target.get("table") or "",
                             [str(column) for column in target.get("columns") or []]))
    return keys


def links_projects(settings: dict) -> bool:
    """Whether the settings link a project: an older msm would read the
    object entries as names, so such a project has a later format
    (management.required_format_version)."""
    value = settings.get(SETTING)
    return isinstance(value, list) and any(isinstance(entry, dict) for entry in value)


def _added_keys(edits: list) -> list:
    """[(table name, foreign key)] of the foreign keys edits add: those of
    add_foreign_key, and of the tables add_table and replace_table write."""
    found = []
    for edit in edits:
        op = edit.get("op")
        if op == "add_foreign_key":
            table, keys = edit.get("table"), [edit.get("foreign_key")]
        elif op in ("add_table", "replace_table"):
            written = edit.get("table") or {}
            table, keys = written.get("name"), written.get("foreign_keys") or []
        else:
            continue
        found += [(table, key) for key in keys if isinstance(key, dict)]
    return found


def keys_into_other_schemas(edits: list, schema_name: Optional[str]) -> list:
    """[(table name, foreign key, its target's schema)] of the foreign keys
    edits add into a schema other than schema_name (the one the edited
    text is of), as diagrams.foreign_key_parent tells it."""
    from msm_plugin.lib import diagrams

    return [
        (table, key, key["references"]["schema"])
        for table, key in _added_keys(edits)
        if diagrams.foreign_key_parent(key, None, schema_name)[0] is not None
    ]


def key_label(table, foreign_key: dict) -> str:
    """A foreign key and its target in another schema, for a message."""
    target = foreign_key.get("references") or {}
    name = foreign_key.get("name")
    return (f"The foreign key {f'`{name}` ' if name else ''}of `{table}` refers to "
            f"`{target.get('schema')}`.`{target.get('table')}`")


def edit_request_entries(document: Optional[dict], schema_name: Optional[str]) -> list:
    """The snapshot's referenced schema entries (diagrams.referenced_entries)
    but one named schema_name, as an edit request's `referenced_schemas`
    takes them: the names of the schemas, their tables and the tables'
    columns, which is all the binary reads."""
    from msm_plugin.lib import diagrams

    def named(items) -> list:
        return [item["name"] for item in items if isinstance(item, dict)
                and isinstance(item.get("name"), str)] if isinstance(items, list) else []

    return [
        {"name": entry["name"], "tables": [
            {"name": table["name"], "columns": [{"name": column} for column in named(
                table.get("columns"))]}
            for table in entry.get("tables") or []
            if isinstance(table, dict) and isinstance(table.get("name"), str)
        ]}
        for entry in diagrams.referenced_entries(document or {}).values()
        if not (schema_name and diagrams.same_name(entry["name"], schema_name))
    ]


def reference_file_name(schema: str) -> str:
    """The file a stored reference of schema is kept in, in REFERENCES_FOLDER:
    the schema's name made a file name as the project's own is."""
    from msm_plugin.lib import management

    return f"{management.convert_string_to_valid_filename(schema)}.sql"


def reference_file(development: str, schema: str) -> str:
    """The path of a stored reference's file.

    Args:
        development: The project's development folder.
        schema: The referenced schema.
    """
    return os.path.join(development, reference_file_member(schema))


def reference_file_member(schema: str) -> str:
    """A stored reference's file as the snapshot names it: relative to the
    development folder, with `/`."""
    return f"{REFERENCES_FOLDER}/{reference_file_name(schema)}"


def refuse_source_directive(text: str, member: str) -> None:
    """Refuses a stored reference's text with a SOURCE directive: a stored
    reference is one file (member: the file as the snapshot names it)."""
    from msm_plugin.lib import source

    if source.contains_source_directive(text):
        raise ValueError(f"`{member}` has a SOURCE directive; a stored reference is one file.")


def linked_project_path(project_path: str, dependency: Dependency) -> str:
    """The folder of a linked project: its stored path, taken relative to
    the project's folder, normalized."""
    return os.path.normpath(os.path.join(project_path, os.path.expanduser(dependency.project)))


def _same_folder(a: str, b: str) -> bool:
    """Whether two paths name one folder, either of which may be gone."""
    from msm_plugin.lib import projects

    try:
        return projects._real_path(a) == projects._real_path(b)
    except (OSError, ValueError):
        return False


def links_to(project_path: str, dependency: Dependency, folder: str) -> bool:
    """Whether a dependency of a project is a link to the project folder
    folder, which may be gone (moved) already."""
    return dependency.project is not None and _same_folder(
        linked_project_path(project_path, dependency), folder
    )


def changed_sources(project_path: str, old_settings: dict, new_settings: dict) -> list:
    """The dependencies of new_settings whose schema old_settings reads from
    another source: a stored reference that becomes a linked project, or
    the reverse, or a link to another folder. The snapshot's entry of such
    a schema is read again from the new source, so its objects may differ.
    """
    changed = []
    for dependency in dependencies(new_settings):
        before = find(old_settings, dependency.schema)
        if before is None:
            continue
        if (before.project is None) != (dependency.project is None) or (
            dependency.project is not None
            and not _same_folder(linked_project_path(project_path, before),
                                 linked_project_path(project_path, dependency))
        ):
            changed.append(dependency)
    return changed


def relinked(value, project_path: str, folder: str, schema: str, new_folder: str) -> list:
    """A project's schemaDependencies value with each link to folder naming
    schema at new_folder: relative to the project's folder where it was
    relative. Other entries stay as they are."""
    entries = []
    for entry in value if isinstance(value, list) else []:
        if isinstance(entry, dict) and links_to(
            project_path, Dependency(entry.get("schema"), entry.get("project")), folder
        ):
            stored = os.path.expanduser(entry["project"])
            entry = {
                **entry,
                "schema": schema,
                "project": new_folder if os.path.isabs(stored)
                else os.path.relpath(new_folder, project_path),
            }
        entries.append(entry)
    return entries
