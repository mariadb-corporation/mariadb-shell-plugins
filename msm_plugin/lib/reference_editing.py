# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is designed to work with certain software (including
# but not limited to OpenSSL) that is licensed under separate terms, as
# designated in a particular file or component or in included license
# documentation.  The authors of MySQL hereby grant you an additional
# permission to link the program and your derivative works with the
# separately licensed software that they have either included with
# the program or referenced in the documentation.
#
# This program is distributed in the hope that it will be useful,  but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""Writing the stored references of other schemas (lib/references.py).

A stored reference keeps the CREATE statements of another schema's tables,
sequences and views in development/references/<file>.sql: unqualified, no
USE, never released or deployed. Three ways write it:

- import_schema_reference reads them from a live schema (the live import's
  cleaning, lib/live_schema.py) and replaces the whole file;
- editing.edit_schema with a `schema` runs edit ops against the file;
- statement_changes.change_statements puts a CREATE or DROP qualified with
  the schema into the file.

The last two go through the mariadb-lsp binary's `edit` with the request's
schema null (the file names no schema), placing a new object after the
last one of its kind, else after the file's last object, written as a plain
CREATE (ReferenceFile.plan). They keep no migration: nothing of a reference
is deployed. A linked project ({schema, project}) is never written from
here (LinkedSchemaError), and neither are the tables and columns the
project's own foreign keys point at renamed or dropped (refuse_referenced).
"""

import os
from typing import Optional

from msm_plugin.lib import diagrams, editing, lsp, management, modeling, references, source
from msm_plugin.lib import sections as sections_lib
from msm_plugin.lib import statements as statements_lib
from msm_plugin.lib.diagrams import StaleSchemaError
from msm_plugin.lib.project_changes import changes_project

# The kinds a stored reference holds: what diagrams draw and foreign keys
# point at
REFERENCE_KINDS = ("table", "sequence", "view")
# The kinds a reference is imported with when nothing says which
DEFAULT_IMPORT_KINDS = ("tables", "sequences")
_IMPORT_KINDS = ("tables", "sequences", "views")

# The edit ops of other kinds, refused on a reference
_REFUSED_OP_SUFFIXES = ("_routine", "_trigger", "_event", "_schema")


class LinkedSchemaError(ValueError):
    """A change to a schema the project links ({schema, project}): it is
    changed in the linked project, never from here. The message's form is
    fixed (the VS Code extension matches it).

    Attributes:
        schema: The schema, as the dependency names it.
        project_path: The linked project's folder, absolute.
    """

    def __init__(self, schema: str, project_path: str):
        self.schema = schema
        self.project_path = project_path
        super().__init__(
            f"The schema `{schema}` is kept in the linked project `{project_path}`; "
            "change it there."
        )


def is_own_schema(project, schema: Optional[str]) -> bool:
    """Whether schema names the project's own schema: None, its name, or
    its name with the substitutions at their defaults."""
    if schema is None:
        return True
    names = (project.settings.get("schemaName"),
             management.get_effective_schema_name(project.settings))
    return any(isinstance(name, str) and diagrams.same_name(schema, name) for name in names)


def stored_dependency(project, schema: str) -> references.Dependency:
    """The project's stored reference of schema.

    Raises:
        LinkedSchemaError: Where the project links a project for it.
        ValueError: Where the project does not refer to it.
    """
    for dependency in references.dependencies(project.settings):
        if diagrams.same_name(dependency.schema, schema):
            if dependency.project is not None:
                raise LinkedSchemaError(
                    dependency.schema, references.linked_project_path(project.path, dependency)
                )
            return dependency
    raise ValueError(
        f"The project does not refer to the schema `{schema}`: add it to the project's "
        f"{references.SETTING} setting, or import it from a server as a stored reference."
    )


def reference_header(project_settings: dict, schema: str) -> str:
    """The first lines of a new reference file: the project's notices and
    what it holds."""
    notices = management.render_copyright_notices(project_settings, prefix="-- ")
    return (
        f"{notices}\n"
        "-- -----------------------------------------------------------------------------\n"
        f"-- The objects of the schema `{schema}` this project refers to. msm reads\n"
        "-- them for diagrams and foreign keys; they are never released or deployed.\n"
    )


def _objects_by_kind(outlined: dict) -> dict:
    """{tables, views, sequences} of an outline of a reference file, every
    schema's part together (the file names none), as the snapshot's
    lookups (editing._snapshot_object) take them."""
    found = {"tables": [], "views": [], "sequences": []}
    for schema in outlined.get("schemas", []):
        for member in found:
            found[member].extend(schema.get(member, []))
    return found


def _end(item: dict) -> tuple:
    end = item["range"]["end"]
    return end["line"], end["character"]


class ReferenceFile:
    """A stored reference's file, read for a change.

    Attributes:
        dependency: The stored reference.
        path: Its file.
        old: The file's text; None where there is none yet.
        text: What the change starts from: the text, or a new file's header.
        member: The file as the snapshot names it.
    """

    def __init__(self, project, dependency: references.Dependency):
        self.dependency = dependency
        self.path = source.checked_include_path(
            references.reference_file(project.development, dependency.schema)
        )
        self.old = sections_lib.read_if_exists(self.path)
        self.text = (self.old if self.old is not None
                     else reference_header(project.settings, dependency.schema))
        if self.text and not self.text.endswith("\n"):
            self.text += "\n"
        self.member = references.reference_file_member(dependency.schema)
        # The binary's source folder: the file includes nothing, and its
        # own folder may not be there yet
        self.development = project.development
        if source.contains_source_directive(self.text):
            raise ValueError(f"`{self.member}` has a SOURCE directive; a stored reference "
                             "is one file.")
        self._outlined = None
        self.after = None

    def outline(self, binary: str) -> dict:
        """The binary's outline of the text, read once."""
        if self._outlined is None:
            self._outlined = lsp.outline(binary, self.text, self.development)
            diagrams.refuse_unread(self._outlined, self.member)
        return self._outlined

    def objects(self, binary: str) -> dict:
        return _objects_by_kind(self.outline(binary))

    def _at(self, binary: str, kind: str) -> dict:
        """Where a new object of kind goes: after the last one of its kind,
        else after the file's last object, else at the end of the file."""
        objects = self.objects(binary)
        same = objects[kind + "s"]
        anywhere = [item for items in objects.values() for item in items]
        last = max(same or anywhere, key=_end, default=None)
        if last is not None:
            return {"file": "", "after": dict(last["range"]["end"])}
        # The binary takes `after` at a statement's end only: a file of
        # comments gets the line after them (the text ends with a line break)
        return {"file": "", "line": self.text.count("\n")}

    def check(self, binary: str, edits: list) -> None:
        """Refuses, before anything is written, edits a reference does not
        take: ops of other kinds, `at` and `form`, ops the binary lacks.
        """
        for index, edit in enumerate(edits):
            if edit.get("op", "").endswith(_REFUSED_OP_SUFFIXES):
                raise ValueError(
                    f"Edit {index + 1} (`{edit['op']}`): the stored reference of "
                    f"`{self.dependency.schema}` holds tables, sequences and views only."
                )
            if "at" in edit or "form" in edit:
                raise ValueError(f"Edit {index + 1} gives `at` or `form`: msm says where a "
                                 "new object's statement goes.")
        editing.check_edit_request(binary, edits)

    def plan(self, binary: str, edits: list, where: str = "The edits") -> tuple:
        """(the new text, the binary's answer) of edits on the file, which
        check() passed.

        Raises:
            ValueError: For edits the binary refuses or that leave a
                statement it cannot read.
        """
        placed = []
        for edit in edits:
            op = edit["op"]
            if op in ("add_table", "add_view", "add_sequence"):
                edit = {**edit, "at": self._at(binary, op[len("add_"):]), "form": "create"}
            placed.append(edit)
        request = {"format": lsp.EDIT_FORMAT, "schema": None, "edits": placed}
        try:
            answer = lsp.edit(binary, self.text, self.development, request)
        except lsp.LspError as error:
            raise ValueError(f"{where} on `{self.member}`: {error}") from error
        new = self.text
        for changed in answer.get("files", []):
            if changed.get("file") != "-":
                raise ValueError(f"The language server changed `{changed.get('file')}` "
                                 f"for `{self.member}`, which includes no file.")
            new = editing.apply_text_edits(new, changed.get("edits", []))
        outlined = answer.get("outline")
        if outlined is None:
            outlined = lsp.outline(binary, new, self.development)
        diagrams.refuse_unread(outlined, self.member)
        self.after = _objects_by_kind(outlined)
        return new, answer

    def place_of(self, kind: str, name: str) -> Optional[int]:
        """The 1-based line an object starts at in the planned text."""
        item = editing._snapshot_object(self.after, kind, name)
        return None if item is None or "range" not in item else item["range"]["start"]["line"] + 1


# -----------------------------------------------------------------------------
# What the project's own foreign keys point at

def _project_keys(snapshot: Optional[dict], schema: str) -> list:
    """(own table, foreign key name, referenced table, referenced columns)
    of the project's foreign keys into schema."""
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


def _columns_lost(edit: dict) -> tuple:
    """(table, [columns]) an edit takes away from a table under their
    names, or (table, None) where it takes the table itself; (None, [])
    for one that takes nothing."""
    op = edit.get("op")
    if op in ("drop_table", "rename_table"):
        return edit.get("table"), None
    if op in ("drop_column", "rename_column"):
        return edit.get("table"), [edit.get("column")]
    if op == "modify_column":
        new = edit.get("new_column") or {}
        if isinstance(new.get("name"), str) and not diagrams.same_name(new["name"],
                                                                       edit.get("column") or ""):
            return edit.get("table"), [edit.get("column")]
    return None, []


def refuse_referenced(snapshot: Optional[dict], schema: str, edits: list) -> None:
    """Refuses edits that rename or drop a table or column of schema that
    the project's own foreign keys point at: the project's REFERENCES
    would point at nothing. A replace_table is refused where the new table
    lacks such a column.

    Args:
        snapshot: The project's snapshot (its own objects).
        schema: The referenced schema.
        edits: The edits on its file.
    """
    keys = _project_keys(snapshot, schema)
    if not keys:
        return
    for edit in edits:
        if edit.get("op") == "replace_table":
            table = edit.get("table") or {}
            name = table.get("name") or ""
            kept = {str(column.get("name")).lower() for column in table.get("columns", [])}
            lost = [column for _, _, target, columns in keys
                    if diagrams.same_name(target, name)
                    for column in columns if column.lower() not in kept]
        else:
            name, lost = _columns_lost(edit)
            if name is None:
                continue
        for own_table, key, target, columns in keys:
            if not diagrams.same_name(target, name or ""):
                continue
            if lost is None:
                what = f"the table `{schema}`.`{target}`"
            else:
                hit = [column for column in columns
                       if any(diagrams.same_name(column, str(gone)) for gone in lost)]
                if not hit:
                    continue
                what = f"the column `{schema}`.`{target}`.`{hit[0]}`"
            raise ValueError(
                f"The project's foreign key `{key}` of `{own_table}` points at {what}: "
                "change or drop that foreign key first."
            )


# -----------------------------------------------------------------------------
# Edit ops on a reference (editing.edit_schema with a schema)

def check_reference_hash(reference: ReferenceFile, base_hash: str) -> None:
    """Refuses edits made against another text of the file than its own:
    base_hash is the snapshot's referenced_schemas entry's source_hash,
    which is the file's while the entry is current.

    Raises:
        StaleSchemaError: Where the file is another one.
    """
    current = None if reference.old is None else diagrams.source_hash(reference.old)
    if current is None:
        raise StaleSchemaError(
            f"The stored reference of `{reference.dependency.schema}` has no file yet, so no "
            "base_hash matches: import it, or add its objects with their CREATE statements."
        )
    if base_hash != current:
        raise StaleSchemaError(
            f"The stored reference of `{reference.dependency.schema}` changed since the "
            f"version the edits were made against (`{base_hash}`, now `{current}`): make the "
            "schema snapshot again, read it and redo the edits."
        )


def follow_reference_renames(schema: str, edits: list):
    """Makes the diagrams' figures of schema follow its renamed objects."""

    def follow(rows) -> None:
        own = modeling._schema_row(rows)
        own_name = own["document"].get("schema") if own else None
        for row in rows:
            if modeling._is_diagram(row):
                for edit in edits:
                    editing.rename_in_diagram(row["document"], edit, own_name, in_schema=schema)

    return follow


def edit_reference(project, schema: str, edits: list, base_hash: Optional[str],
                   lsp_path: str = None) -> dict:
    """editing.edit_schema for a stored reference: the edits run on its
    file. Called with the project lock held (edit_schema is marked).

    Returns:
        editing.edit_result with schema (as the dependency names it).
    """
    dependency = stored_dependency(project, schema)
    reference = ReferenceFile(project, dependency)
    if base_hash is None:
        raise ValueError("No base_hash given: the source_hash of the referenced schema's "
                         "snapshot entry the edits were made against.")
    check_reference_hash(reference, base_hash)
    binary = lsp.require_lsp(lsp_path)
    reference.check(binary, edits)
    project, rows = editing._project_at(project.path, None, lsp_path)
    snapshot = modeling._schema_row(rows)["document"] if rows else None
    refuse_referenced(snapshot, dependency.schema, edits)
    # Refused before here, the copyright years included
    project = editing.move_years(project)
    reference = ReferenceFile(project, dependency)
    new, answer = reference.plan(binary, edits)
    rows, written, _ = editing.write_texts(
        project, {reference.path: (reference.old, new)}, lsp_path, None,
        follow_reference_renames(dependency.schema, edits),
    )
    return editing.edit_result(rows, written, answer.get("notes", []), schema=dependency.schema)


# -----------------------------------------------------------------------------
# Statements qualified with a referenced schema (statement_changes)

class ReferenceStatements:
    """The CREATE and DROP statements of one stored reference in a
    change_statements call, planned against its file.

    Attributes:
        schema: The schema as the dependency names it.
        reads: [(index into the call's schema creates, kind, item)].
        drops: [(index into the call's schema drops, drop)].
    """

    def __init__(self, dependency: references.Dependency):
        self.dependency = dependency
        self.schema = dependency.schema
        self.reads, self.drops = [], []
        self.notes = []

    def prepare(self, project, binary: str, snapshot: Optional[dict], where,
                creates: int) -> None:
        """Works out the edits, refusing what the file or the project
        refuses; writes nothing. Sets edits, entries ([{index, kind, name,
        schema, replaced, changed}] per create), dropped (per drop whether
        it is made) and numbers (the call's number of each edit; creates:
        the number of the call's schema creates, before its drops).

        Raises:
            ValueError: For what the file or the project refuses.
        """
        reference = ReferenceFile(project, self.dependency)
        objects = reference.objects(binary)
        edits, entries = [], []
        for index, kind, item in self.reads:
            name = item.get("name")
            existing = editing._snapshot_object(objects, kind, name)
            if existing is not None and kind == "sequence":
                raise ValueError(
                    f"{where(index)}: the stored reference of `{self.schema}` has the "
                    f"sequence `{name}` already, and msm does not replace a sequence: drop it "
                    "with a DROP SEQUENCE statement, then add the new definition in a call "
                    "of its own."
                )
            object_type = editing._object_type(kind)
            op = "replace" if existing is not None else "add"
            edits.append({"op": f"{op}_{object_type}", object_type: item})
            entries.append({"index": index, "kind": kind,
                            "name": existing["name"] if existing else name,
                            "schema": self.schema, "replaced": existing is not None,
                            "changed": True})
        dropped = []
        # The call's number of each edit
        numbers = [index for index, _, _ in self.reads]
        for drop_index, drop in self.drops:
            made = (not drop.get("if_exists")
                    or editing._snapshot_object(objects, drop["kind"], drop["name"]) is not None)
            dropped.append(made)
            if made:
                edits.append(editing.schema_drop_edit(drop["kind"], drop["name"]))
                numbers.append(creates + drop_index)
        refuse_referenced(snapshot, self.schema, edits)
        if edits:
            reference.check(binary, edits)
        self.edits, self.entries, self.dropped, self.numbers = edits, entries, dropped, numbers

    def plan(self, project, binary: str) -> tuple:
        """(path, old, new) of the file with the prepared edits made, the
        project's copyright years moved; the entries get file and line, and
        the binary's notes go to notes, each with schema, its edit numbered
        as the call numbers it.
        """
        reference = ReferenceFile(project, self.dependency)
        entries, numbers = self.entries, self.numbers
        if not self.edits:
            return reference.path, reference.old, reference.old
        new, answer = reference.plan(binary, self.edits, f"The statements of `{self.schema}`")
        for note in answer.get("notes", []):
            if (note.get("kind") == "unchanged" and isinstance(note.get("edit"), int)
                    and note["edit"] < len(entries)):
                entries[note["edit"]]["changed"] = False
        for entry in entries:
            entry["file"], entry["line"] = reference.path, reference.place_of(
                entry["kind"], entry["name"]
            )
        self.notes = [
            {**note, "schema": self.schema,
             **({"edit": numbers[note["edit"]]} if isinstance(note.get("edit"), int)
                and 0 <= note["edit"] < len(numbers) else {})}
            for note in answer.get("notes", []) if note.get("kind") != "unchanged"
        ]
        return reference.path, reference.old, new


# -----------------------------------------------------------------------------
# Importing a reference from a server

def _import_objects(listed: dict, objects: Optional[dict], reference: Optional[dict]) -> dict:
    """{tables, sequences, views: [names]} to import.

    Args:
        listed: live_schema's listing of the schema.
        objects: The objects asked for; None: those the file has
            (reference), else every table and sequence.
        reference: _objects_by_kind of the existing file, or None.
    """
    if objects is not None:
        if not isinstance(objects, dict):
            raise ValueError("objects has to be an object of {tables, sequences, views: [names]}.")
        other = sorted(set(objects) - set(_IMPORT_KINDS))
        if other:
            raise ValueError(
                f"A stored reference holds tables, sequences and views only, not {other[0]}."
            )
        return {kind: list(objects.get(kind) or []) for kind in _IMPORT_KINDS}
    if reference is None:
        return {kind: [item["name"] for item in listed[kind]] if kind in DEFAULT_IMPORT_KINDS
                else [] for kind in _IMPORT_KINDS}
    wanted = {}
    for kind in _IMPORT_KINDS:
        on_server = {item["name"].lower(): item["name"] for item in listed[kind]}
        wanted[kind] = []
        for item in reference[kind]:
            name = on_server.get(str(item.get("name")).lower())
            if name is None:
                modeling._warn(f"The {kind[:-1]} `{item.get('name')}` is in the stored reference "
                               f"but not in the schema `{listed['schema']}` on the server; it "
                               "was left out.")
            else:
                wanted[kind].append(name)
    return wanted


def reference_sql(session, schema: str, selected: dict) -> tuple:
    """(the statements of the selected objects, {tables, sequences,
    views: count}): SHOW CREATE without DEFINER, the schema's own name in
    qualified names and AUTO_INCREMENT counters; foreign keys only between
    the selected tables (warned about otherwise)."""
    # Imported here: it needs the shell (lib/core.py)
    from msm_plugin.lib import live_schema

    created, counts = [], {kind: 0 for kind in _IMPORT_KINDS}
    tables = set(selected["tables"])

    def show(kind: str, name: str) -> Optional[str]:
        sql = live_schema._show_create(session, kind, schema, name)
        if not sql:
            modeling._warn(f"The server gave no CREATE statement for the {kind.lower()} "
                           f"`{name}`; it was left out.")
        return sql

    for name in selected["sequences"]:
        sql = show("SEQUENCE", name)
        if sql:
            created.append(statements_lib.unqualified(statements_lib.strip_statement(sql),
                                                      schema) + ";")
            counts["sequences"] += 1
    for name in selected["tables"]:
        sql = show("TABLE", name)
        if not sql:
            continue
        sql, left_out = live_schema.table_sql(sql, schema, tables, other_schemas=False)
        for key, target in left_out:
            modeling._warn(f"The foreign key `{key}` of `{schema}`.`{name}` refers to "
                           f"`{target}`, which is not in the stored reference; it was left out.")
        created.append(sql + ";")
        counts["tables"] += 1
    for name in selected["views"]:
        sql = show("VIEW", name)
        if sql:
            created.append(statements_lib.unqualified(
                statements_lib.without_definer(statements_lib.strip_statement(sql)), schema
            ) + ";")
            counts["views"] += 1
    return created, counts


@changes_project
def import_schema_reference(
    session, schema_project_path: str, schema: str, objects: Optional[dict] = None,
    lsp_path: str = None,
) -> dict:
    """Writes a stored reference of a live schema: the CREATE statements of
    its tables, sequences and views, replacing the whole file. Adds the
    schema to the project's schemaDependencies where it is not there yet.

    Args:
        session: The session to the server.
        schema_project_path: The project folder.
        schema: The schema on the server.
        objects: {tables, sequences, views: [names]}; a kind left out:
            none. Left out: the objects the reference has (a refresh), and
            for a new one every table and sequence.
        lsp_path: The mariadb-lsp binary or its folder.

    Returns:
        {schema, file, dependency_added, tables, sequences, views, files}.

    Raises:
        LinkedSchemaError: For a schema the project links.
        ValueError: For the project's own schema, one the server lacks, an
            object it lacks, and a statement the binary cannot read.
    """
    from msm_plugin.lib import live_schema

    project = modeling._Project.load(schema_project_path)
    if is_own_schema(project, schema):
        raise ValueError(f"`{schema}` is the project's own schema, not one it refers to.")
    binary = lsp.require_lsp(lsp_path)
    try:
        dependency = stored_dependency(project, schema)
        new_value = None
    except LinkedSchemaError:
        raise
    except ValueError:
        # Not a dependency yet: added as a stored reference
        stored = project.settings.get(references.SETTING)
        new_value = (list(stored) if isinstance(stored, list) else []) + [schema]
        # Checked before anything is read or written
        dependency = references.checked(
            new_value, management.get_effective_schema_name(project.settings)
        )[-1]

    listed = {**live_schema.listing(session, schema), "schema": schema}
    reference = ReferenceFile(project, dependency)
    existing = reference.objects(binary) if reference.old is not None else None
    wanted = _import_objects(listed, objects, existing)
    selected = live_schema.selected_objects(
        listed, {**wanted, "triggers": []}
    )
    created, counts = reference_sql(session, listed["schema"], selected)
    text = reference_header(project.settings, dependency.schema)
    text += "\n" + "\n\n".join(created) + "\n" if created else ""
    outlined = lsp.outline(binary, text, reference.development)
    diagrams.refuse_unread(outlined, reference.member)
    if reference.old is not None and reference.old != text:
        modeling._warn(f"`{reference.member}` was written anew from the server; changes made "
                       "to it in the project since are gone.")

    written = []
    try:
        if sections_lib.write_if_changed(reference.path, text, reference.old):
            written.append(reference.path)
        if new_value is not None:
            written += management.set_project_settings(
                schema_project_path, {references.SETTING: new_value}, lsp_path
            )
        else:
            written += modeling.update_referenced_schemas(schema_project_path, lsp_path)
    except BaseException:
        if reference.old is None:
            if os.path.exists(reference.path):
                os.remove(reference.path)
        elif sections_lib.read_if_exists(reference.path) != reference.old:
            sections_lib.write_text(reference.path, reference.old)
        raise
    return {"schema": dependency.schema, "file": reference.path,
            "dependency_added": new_value is not None, **counts,
            "files": list(dict.fromkeys(written))}
