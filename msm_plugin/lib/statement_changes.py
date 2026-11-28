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

"""Schema and REST statements put into a project as one change.

change_statements takes the four kinds of change a client makes with SQL -
CREATE statements of schema objects, drops of schema objects, CREATE
statements of REST items and drops of REST items - and makes them in one
write: everything is written, or nothing, the copyright years move once and
the snapshot is made once.

- Schema changes are edit_schema edits (lib/editing.py): add_* or replace_*
  for each CREATE, drop_* for each drop, worked out by the mariadb-lsp
  binary in one request.
- REST changes are made by msm in Section 180 (lib/rest_editing.py).

Both are worked out against the same texts and merged per file before
anything is written. The REST check (nothing but the items given may
change) runs on the files as written, before the snapshot is made.

msm.set_schema_statements, msm.drop_schema_object, msm.set_rest_statements
and msm.drop_rest_object each make one kind through it. A later tool takes
a list of SQL statements of any of these kinds, routed by what the
mariadb-lsp binary's `describe` command says each one is (lsp-server
docs/plans/describe-statements.md).
"""

from typing import Callable, Optional

from msm_plugin.lib import editing, lsp, modeling, placement, rest_editing
from msm_plugin.lib.project_changes import changes_project


def _labels(where: Optional[Callable], group: str) -> Callable:
    """Gives "Statement n" for an index into one group of statements."""
    if where is None:
        return lambda index: f"Statement {index + 1}"
    return lambda index: where(group, index)


def _schema_drops(schema_drops: list) -> tuple:
    """(edits, [(kind, lower-case name)]) of the schema objects to drop."""
    edits, dropped = [], []
    for drop in schema_drops:
        if not hasattr(drop, "get"):
            raise ValueError("A schema object to drop is {kind, name}.")
        edits.append(editing.schema_drop_edit(drop.get("kind"), drop.get("name")))
        dropped.append((drop.get("kind"), drop.get("name").lower()))
    if len(set(dropped)) != len(dropped):
        raise ValueError("Two drops name the same object: name each once.")
    return edits, dropped


@changes_project
def change_statements(
    schema_project_path: str,
    *,
    schema_creates: list = None,
    schema_drops: list = None,
    rest_creates: list = None,
    rest_drops: list = None,
    base_hash: Optional[str] = None,
    expect: list = None,
    renames: dict = None,
    dropped_columns: dict = None,
    replaces: dict = None,
    lsp_path: str = None,
    where: Callable = None,
) -> dict:
    """Makes schema and REST changes in a project as one change.

    Args:
        schema_project_path: The project folder.
        schema_creates: CREATE statements of tables, sequences, views,
            routines, triggers and events, as set_schema_statements takes
            them.
        schema_drops: [{kind, name}] of schema objects to drop, as
            drop_schema_object takes them.
        rest_creates: CREATE REST statements, as
            set_rest_statements takes them.
        rest_drops: [{kind, service, schema?, object?}] of REST items to
            drop, as drop_rest_object takes them; one on an
            item another drop takes along adds nothing.
        base_hash: The source_hash of the snapshot the caller knows; left
            out, the project as it is (editing._project_at).
        expect: One {kind, name, table?} per schema CREATE.
        renames: {table: {old column: new column}} for the tables the
            schema CREATEs replace.
        dropped_columns: {table: [column]}: drops meant where the binary
            sees a possible rename.
        replaces: The REST object the one REST object CREATE renames.
        lsp_path: The mariadb-lsp binary or its folder.
        where: where(group, index) names a statement in messages, group
            "schema" or "rest" and index into that group's creates; by
            default "Statement n" within the group.

    Returns:
        {rows, files, migration, migration_file, notes} as edit_schema
        returns them (notes: the binary's, each a dict), rest_notes (msm's
        notes on the REST changes, each a string), and
        schema_statements ([{kind, name, file, line, replaced, changed}]
        per schema CREATE), rest_statements ([{kind, service, schema,
        object, file, line, replaced}] per REST CREATE) and removed
        ([{file, line}] per REST statement a drop removed).

    Raises:
        StaleSchemaError: For a stale base_hash.
        LspError: For a binary that lacks what the changes need.
        ValueError: For nothing to change, for what the four kinds refuse
            on their own, for a drop and a create of one object, and for
            schema and REST changes that overlap.
    """
    schema_creates = list(schema_creates or [])
    schema_drops = list(schema_drops or [])
    rest_creates = list(rest_creates or [])
    rest_drops = list(rest_drops or [])
    if not (schema_creates or schema_drops or rest_creates or rest_drops):
        raise ValueError("Nothing to change: pass statements or objects to drop.")
    expect = editing._check_expect(expect, len(schema_creates))
    renames = editing._check_table_map(renames, "renames", dict)
    dropped_columns = editing._check_table_map(dropped_columns, "dropped_columns", list)
    renamed = rest_editing._check_replaces(replaces)
    if renamed is not None and not rest_creates:
        raise ValueError("replaces goes with the statement of one REST object.")

    # Every statement is read before the project is looked at
    binary = (editing.require_object_lsp(lsp_path) if schema_creates
              else lsp.require_lsp(lsp_path))
    read = (editing.read_schema_statements(binary, schema_creates, expect,
                                           _labels(where, "schema"))
            if schema_creates else [])
    drop_edits, dropped = _schema_drops(schema_drops)
    created = {(kind, (item.get("name") or "").lower()) for kind, item in read}
    if created & set(dropped):
        raise ValueError(
            "A statement creates an object the same call drops: drop and create in calls "
            "of their own."
        )
    rest = None
    if rest_creates or rest_drops:
        binary = rest_editing.require_lsp(lsp_path)
        given = (rest_editing.read_rest_statements(binary, rest_creates, _labels(where, "rest"))
                 if rest_creates else [])
        rest = rest_editing.RestChange(
            given, renamed, [(rest_editing.rest_drop_key(drop), drop) for drop in rest_drops]
        )

    project, rows = editing._project_at(
        schema_project_path, base_hash, lsp_path, need_rows=bool(read)
    )
    edits, entries = [], []
    if read:
        snapshot = modeling._schema_row(rows)["document"]
        edits, entries, replaced_tables = editing.schema_statement_edits(
            binary, read, snapshot, renames, _labels(where, "schema")
        )
    else:
        replaced_tables = set()
    editing.check_table_maps(renames, dropped_columns, replaced_tables)

    # The creates keep their indexes (the binary's notes name them); the
    # drops go first, the creates in the order the kinds run (a function
    # before the view that calls it, a sequence before the table whose
    # default takes from it), as adds at one place keep the request's order
    combined = edits + drop_edits
    order = sorted(
        range(len(combined)),
        key=lambda index: (1, placement.run_rank(combined[index]["op"])) if index < len(edits)
        else (0,),
    )
    sent = [combined[index] for index in order]
    # Refused before anything is written, the copyright years included
    if sent:
        editing.check_edit_request(binary, sent)
    # The outline REST changes are checked and worked out against, which
    # placing new schema objects takes too
    outlined = modeling.outline(project, binary) if rest is not None else None
    if rest is not None:
        rest.check_request(outlined)

    moved = editing.move_years(project)
    if moved is not project:
        project = moved
        outlined = modeling.outline(project, binary) if rest is not None else None

    parts, plan = [], None
    if sent:
        plan = editing.plan_edit(
            project, binary, sent,
            editing.refusing_unconfirmed_drops(dropped_columns) if read else None, outlined,
        )
        parts.append(plan.spans)
    if rest is not None:
        rest.plan(project, binary, outlined)
        parts.append(rest.spans())
    texts, outline = editing.merged_texts(*parts), None
    if plan is not None:
        texts, outline = plan.finish(texts, outline_holds=rest is None)
    rows, written, after_outline = editing.write_texts(
        project, texts, lsp_path, outline,
        plan.follow_renames if plan is not None else None,
        rest.checking() if rest is not None else None,
    )

    if plan is not None:
        result = editing._renumbered(plan.result(rows, written), order)
    else:
        result = editing.edit_result(rows, written)
    # A replace that changes nothing writes nothing, and the binary says so
    for note in result.get("notes", []):
        if (note.get("kind") == "unchanged" and isinstance(note.get("edit"), int)
                and note["edit"] < len(entries)):
            entries[note["edit"]]["changed"] = False
    if entries:
        snapshot = modeling._schema_row(result["rows"])["document"]
        for entry in entries:
            entry["file"], entry["line"] = editing._object_place(
                project.development, snapshot, entry["kind"], entry["name"]
            )
    return {
        **result,
        "rest_notes": rest.notes if rest is not None else [],
        "schema_statements": entries,
        "rest_statements": (rest.entries(project, after_outline)
                            if rest is not None and rest.given else []),
        "removed": rest.removed if rest is not None else [],
    }


# -----------------------------------------------------------------------------
# One kind of change each, as msm.set_schema_statements, msm.drop_schema_object,
# msm.set_rest_statements and msm.drop_rest_object make it


def _edit_result(result: dict, notes: str = "notes") -> dict:
    """edit_schema's members of a change_statements result, notes taken
    from its member of that name (rest_notes for the REST tools)."""
    members = {name: result[name] for name in ("rows", "files", "migration", "migration_file")}
    return {**members, "notes": result[notes]}


@changes_project
def set_schema_statements(
    schema_project_path: str,
    statements: list,
    base_hash: Optional[str] = None,
    expect: list = None,
    lsp_path: str = None,
    renames: dict = None,
    dropped_columns: dict = None,
) -> dict:
    """Puts CREATE statements of schema objects into a project, where msm
    keeps them.

    Each statement is read by mariadb-lsp and becomes an edit of
    edit_schema: an object the project lacks is added (add_table,
    add_sequence, add_view, add_routine, add_trigger, add_event: a table or
    sequence in Section 140, the others in Section 150, written to run
    again, next to the objects of its kind, in a breakout file too:
    lib/placement.py). A view, routine, trigger or event the project has is
    replaced where it stands (replace_*), the form it is written in kept;
    one whose definition is the snapshot's already is left as it is. A
    table the project has is changed to the definition given
    (replace_table, lsp-server #55): its columns, keys, checks and options
    are changed where the script defines them, and once the project has a
    release, the ALTER TABLE a deployed server needs is kept for the next
    update script. A sequence the project has is refused. All statements
    are one edit: everything is written, or nothing.

    A column the new definition lacks is dropped, one it adds is added: a
    rename has to be said (renames), or the migration drops the column's
    data. Where a dropped and an added column are alike apart from the
    name, the binary notes a possible rename, and the edit is refused
    unless renames names it or dropped_columns confirms the drop.

    Args:
        schema_project_path: The project folder.
        statements: The CREATE statements, one object each, named
            unqualified; the form they are written in does not matter.
        base_hash: The source_hash of the snapshot the caller knows, as for
            edit_schema. Left out, the edit is made against the project as
            it is: a snapshot that no longer matches the script is made
            again first.
        expect: One {kind, name, table?} per statement: refused unless the
            statement creates that object (a trigger on that table).
        lsp_path: The mariadb-lsp binary or its folder.
        renames: {table: {old column: new column}} for tables the project
            has and the statements replace.
        dropped_columns: {table: [column]}: the columns of tables the
            statements replace whose drop is meant, where the binary sees a
            possible rename.

    Returns:
        edit_schema's result, and statements: [{kind, name, file, line
        (1-based), replaced (the project had the object), changed (written;
        False for an unchanged definition)}].

    Raises:
        StaleSchemaError: For a stale base_hash.
        LspError: For a binary that cannot take the outline's objects back
            (before lsp-server #48).
        ValueError: For a statement that is not one CREATE of an object
            named unqualified, one that is not what expect names, two of one
            object, a sequence the project has, a table the project has
            where the binary cannot replace one, renames or dropped_columns
            for a table no statement replaces, a possible rename neither
            confirms, and what edit_schema refuses (a name taken, an unknown
            table).
    """
    if not isinstance(statements, list) or not statements:
        raise ValueError("No statements given: pass a list of CREATE statements.")
    result = change_statements(
        schema_project_path, schema_creates=statements, base_hash=base_hash, expect=expect,
        renames=renames, dropped_columns=dropped_columns, lsp_path=lsp_path,
    )
    return {**_edit_result(result), "statements": result["schema_statements"]}


@changes_project
def drop_schema_object(
    schema_project_path: str, kind: str, name: str, base_hash: Optional[str] = None,
    lsp_path: str = None,
) -> dict:
    """Drops a table, sequence, view, procedure, function, trigger or event
    from a project: edit_schema's drop_table, drop_sequence, drop_view,
    drop_routine, drop_trigger or drop_event, which remove its statements;
    once the project has a release, the DROP is kept for the next update
    script.

    Args:
        schema_project_path: The project folder.
        kind: table, sequence, view, procedure, function, trigger or event.
        name: The object's name.
        base_hash: The source_hash of the snapshot the caller knows. Left
            out, the drop is made against the project as it is, as by
            set_schema_statements.
        lsp_path: The mariadb-lsp binary or its folder.

    Returns:
        edit_schema's result.
    """
    result = change_statements(
        schema_project_path, schema_drops=[{"kind": kind, "name": name}],
        base_hash=base_hash, lsp_path=lsp_path,
    )
    return _edit_result(result)


@changes_project
def set_rest_statements(
    schema_project_path: str,
    statements: list,
    base_hash: Optional[str] = None,
    replaces: dict = None,
    lsp_path: str = None,
) -> dict:
    """Writes CREATE statements of REST services, schemas and objects into
    MSM Section 180, where msm keeps them (see the module's docstring).

    Args:
        schema_project_path: The project folder.
        statements: The CREATE REST SERVICE / SCHEMA / VIEW / PROCEDURE /
            FUNCTION statements, one item each; a schema names its service
            (ON SERVICE), an object its service and schema (ON SERVICE /svc
            SCHEMA /schema). A new schema goes before its objects.
        base_hash: The source_hash of the snapshot the caller knows; left
            out, the project as it is (editing._project_at).
        replaces: {kind: "object", service, schema, object}: the REST
            object a statement renames, whose statements go; the renamed one
            takes its place where Section 180 does not create it already.
        lsp_path: The mariadb-lsp binary or its folder.

    Returns:
        edit_schema's {rows, files, migration (none), migration_file (None),
        notes}, and statements: [{kind, service, schema, object, file,
        line (1-based), replaced}] for each statement written.

    Raises:
        StaleSchemaError: For a stale base_hash.
        ValueError: For a statement that is not one CREATE of a REST item
            naming its place, an IF NOT EXISTS, two statements of one item,
            a rename of a service or schema, and a result that would change
            more than the items given.
    """
    if not isinstance(statements, list) or not statements:
        raise ValueError("No statements given: pass a list of CREATE REST statements.")
    result = change_statements(
        schema_project_path, rest_creates=statements, replaces=replaces,
        base_hash=base_hash, lsp_path=lsp_path,
    )
    return {**_edit_result(result, "rest_notes"), "statements": result["rest_statements"]}


@changes_project
def drop_rest_object(
    schema_project_path: str,
    kind: str,
    service: str,
    base_hash: Optional[str] = None,
    schema: str = None,
    rest_object: str = None,
    lsp_path: str = None,
) -> dict:
    """Removes a REST service, schema or object from MSM Section 180: every
    statement of it and of what is on it, with the comments right above
    each (see the module's docstring).

    Args:
        schema_project_path: The project folder.
        kind: service, schema or object.
        service: The service's path as Section 180 writes it (mike,anna@/svc).
        base_hash: The source_hash of the snapshot the caller knows; left
            out, the project as it is (editing._project_at).
        schema: The REST schema's path, for a schema or object.
        rest_object: The REST object's path, for an object.
        lsp_path: The mariadb-lsp binary or its folder.

    Returns:
        edit_schema's {rows, files, migration (none), migration_file (None),
        notes}, and removed: [{file, line (1-based, before the change)}],
        one per statement removed or changed.

    Raises:
        StaleSchemaError: For a stale base_hash.
        ValueError: For an item Section 180 neither creates nor names, and
            a result that would change more than the item.
    """
    result = change_statements(
        schema_project_path,
        rest_drops=[{"kind": kind, "service": service, "schema": schema, "object": rest_object}],
        base_hash=base_hash, lsp_path=lsp_path,
    )
    return {**_edit_result(result, "rest_notes"), "removed": result["removed"]}
