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
- CREATE and DROP statements qualified with a schema the project refers to
  as a stored reference go into its file (lib/reference_editing.py),
  keeping no migration.

Both are worked out against the same texts and merged per file before
anything is written. The REST check (nothing but the items given may
change) runs on the files as written, before the snapshot is made.

apply_statements is the entry point for SQL (shell msm.set.schemaStatements,
mcp msm.set_schema_statements): a list of statements of any of these kinds,
each routed by what the mariadb-lsp binary's `describe` command says it is
(lsp-server #59).
"""

from typing import Callable, Optional

from msm_plugin.lib import (
    editing, lsp, management, modeling, placement, reference_editing, rest_editing,
)
from msm_plugin.lib.project_changes import changes_project


def _labels(where: Optional[Callable], group: str) -> Callable:
    """Gives "Statement n" for an index into one group of statements."""
    if where is None:
        return lambda index: f"Statement {index + 1}"
    return lambda index: where(group, index)


def _schema_drop_keys(schema_drops: list) -> list:
    """[(kind, lower-case name, lower-case schema or "")] of the schema
    objects to drop, each checked as editing.schema_drop_edit checks it."""
    keys = []
    for drop in schema_drops:
        editing.schema_drop_edit(drop["kind"], drop["name"])
        key = (drop["kind"], drop["name"].lower(), (drop.get("schema") or "").lower())
        if key in keys:
            raise ValueError(
                f"Two drops name the {drop['kind']} `{drop['name']}`: name each object once."
            )
        keys.append(key)
    return keys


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
    rest_described: list = None,
) -> dict:
    """Makes schema and REST changes in a project as one change.

    Args:
        schema_project_path: The project folder.
        schema_creates: CREATE statements of tables, sequences, views,
            routines, triggers and events.
        schema_drops: [{kind, name, if_exists?, schema?}] of schema objects
            to drop (kind table, sequence, view, procedure, function,
            trigger or event); with if_exists, one the project lacks is left
            out instead of refused. With schema, one of a stored reference.
        rest_creates: CREATE REST SERVICE / SCHEMA / VIEW / PROCEDURE /
            FUNCTION statements naming their place (ON SERVICE /svc
            SCHEMA /schema); a new schema before its objects.
        rest_drops: [{kind, service, schema?, object?, if_exists?}] of REST
            items to drop (kind service, schema or object); one on an item
            another drop takes along adds nothing, and with if_exists one
            Section 180 lacks is left out instead of refused.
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
        rest_described: What the binary's `describe` says of each REST
            CREATE, where the caller asked it; else it is asked here.

    Returns:
        {rows, files, migration, migration_file, notes} as edit_schema
        returns them (notes: the binary's, each a dict, its edit index one
        into schema_creates followed by schema_drops), rest_notes (msm's
        notes on the REST changes, each a string), and
        schema_statements ([{kind, name, file, line, replaced, changed}]
        per schema CREATE, with schema for one of a stored reference), rest_statements ([{kind, service, schema,
        object, file, line, replaced}] per REST CREATE), removed
        ([{file, line}] per REST statement a drop removed), and
        schema_dropped / rest_dropped: per drop given, whether it was made
        (False for one if_exists left out).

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
    read_all = (editing.read_schema_statements(binary, schema_creates, expect,
                                               _labels(where, "schema"))
                if schema_creates else [])
    created = {(kind, (item.get("name") or "").lower(), (qualifier or "").lower())
               for kind, item, qualifier in read_all}
    if created & set(_schema_drop_keys(schema_drops)):
        raise ValueError(
            "A statement creates an object the same call drops: drop and create in calls "
            "of their own."
        )
    rest = None
    if rest_creates or rest_drops:
        binary = rest_editing.require_lsp(lsp_path)
        given = (rest_editing.read_rest_statements(binary, rest_creates, _labels(where, "rest"),
                                                   rest_described)
                 if rest_creates else [])
        rest_keys = [rest_editing.rest_drop_key(drop) for drop in rest_drops]
        rest = rest_editing.RestChange(given, renamed, list(zip(rest_keys, rest_drops)))

    # The statements of other schemas, by stored reference; refused before
    # anything is written. own_creates / own_drops: the indexes of the
    # project's own
    schema_label = _labels(where, "schema")
    by_reference, settings = {}, None

    def reference_of(schema: str, kind: str, name: str, what: str):
        nonlocal settings
        if settings is None:
            settings = management.get_project_settings(schema_project_path)
        if reference_editing.is_own_schema(settings, schema):
            raise ValueError(
                f"{what} names the schema `{schema}`: an MSM script names its objects "
                "unqualified, after its USE."
            )
        if kind not in reference_editing.REFERENCE_KINDS:
            raise ValueError(f"{what}: a stored reference holds tables, sequences and views "
                             f"only; `{name}` is a {kind}.")
        dependency = reference_editing.stored_dependency(schema_project_path, settings, schema)
        return by_reference.setdefault(dependency.schema.lower(),
                                       reference_editing.ReferenceStatements(dependency))

    own_creates, own_drops = [], []
    for index, (kind, item, qualifier) in enumerate(read_all):
        if qualifier is None:
            own_creates.append(index)
        else:
            reference_of(qualifier, kind, item.get("name"),
                         schema_label(index)).reads.append((index, kind, item))
    for index, drop in enumerate(schema_drops):
        if drop.get("schema") is None:
            own_drops.append(index)
        else:
            reference_of(drop["schema"], drop["kind"], drop["name"],
                         f"The drop of `{drop['name']}`").drops.append((index, drop))
    read = [read_all[index][:2] for index in own_creates]

    project, rows = editing._project_at(
        schema_project_path, base_hash, lsp_path,
        need_rows=bool(read_all) or bool(by_reference)
        or any(drop.get("if_exists") for drop in schema_drops),
    )
    snapshot = modeling._schema_row(rows)["document"] if rows is not None else None
    # A drop IF EXISTS of an object the project lacks is left out
    schema_dropped = [True] * len(schema_drops)
    own_made, drop_edits = editing.drop_edits(snapshot, [schema_drops[i] for i in own_drops])
    for index, made in zip(own_drops, own_made):
        schema_dropped[index] = made
    edits, entries = [], []
    if read:
        edits, entries, replaced_tables = editing.schema_statement_edits(
            binary, read, snapshot, renames,
            lambda position: schema_label(own_creates[position]),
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

    for statements in by_reference.values():
        statements.prepare(project, binary, snapshot, schema_label, len(schema_creates))
        for (index, _), made in zip(statements.drops, statements.dropped):
            schema_dropped[index] = made

    moved = editing.move_years(project)
    if moved is not project:
        project = moved
        outlined = modeling.outline(project, binary) if rest is not None else None

    # The references first: the project's foreign keys may point at the
    # tables they get
    reference_texts = {}
    for statements in by_reference.values():
        path, old, new = statements.plan(project, binary)
        if new != old:
            reference_texts[path] = (old, new)
    parts, plan = [], None
    if sent:
        plan = editing.plan_edit(
            project, binary, sent,
            editing.refusing_unconfirmed_drops(dropped_columns) if read else None, outlined,
            snapshot, {statements.dependency.schema.lower(): statements.tables
                       for statements in by_reference.values()},
        )
        parts.append(plan.spans)
    if rest is not None:
        rest.plan(project, binary, outlined)
        parts.append(rest.spans())
    texts, outline = editing.merged_texts(*parts), None
    if plan is not None:
        texts, outline = plan.finish(texts, outline_holds=rest is None)
    texts.update(reference_texts)
    rows, written, after_outline = editing.write_texts(
        project, texts, lsp_path, outline,
        plan.follow_renames if plan is not None else None,
        rest.checking() if rest is not None else None,
    )

    if plan is not None:
        # The notes' edit indexes: those of the schema creates, then of the
        # schema drops given (one left out by IF EXISTS has none), as the
        # caller numbers them
        given_index = own_creates + [
            len(schema_creates) + index for index in own_drops if schema_dropped[index]
        ]
        result = editing._renumbered(plan.result(rows, written),
                                     [given_index[index] for index in order])
    else:
        result = editing.edit_result(rows, written)
    if entries:
        snapshot = modeling._schema_row(result["rows"])["document"]
        for entry in entries:
            entry["file"], entry["line"] = editing._object_place(
                project.development, snapshot, entry["kind"], entry["name"]
            )
    # Every create's entry by its index; the notes, numbered as
    # schema_creates then schema_drops, the references' too
    by_index = dict(zip(own_creates, entries))
    for statements in by_reference.values():
        by_index.update(zip((index for index, _, _ in statements.reads), statements.entries))
        result["notes"] = list(result.get("notes", [])) + statements.notes
    # A replace that changes nothing writes nothing, and the binary says so
    for note in result.get("notes", []):
        if note.get("kind") == "unchanged" and note.get("edit") in by_index:
            by_index[note["edit"]]["changed"] = False
    entries = [by_index[index] for index in range(len(schema_creates))]
    return {
        **result,
        "rest_notes": rest.notes if rest is not None else [],
        "schema_statements": entries,
        "rest_statements": (rest.entries(project, after_outline)
                            if rest is not None and rest.given else []),
        "removed": rest.removed if rest is not None else [],
        "schema_dropped": schema_dropped,
        "rest_dropped": ([key not in rest.skipped for key in rest_keys]
                         if rest is not None else []),
    }


# -----------------------------------------------------------------------------
# Statements of any of the four kinds, routed by what the binary's `describe`
# says each one is

# describe's kinds of the REST items msm keeps in Section 180, with
# change_statements' kind for a REST drop
_REST_KINDS = {
    "rest_service": "service",
    "rest_schema": "schema",
    "rest_view": "object",
    "rest_procedure": "object",
    "rest_function": "object",
}


def _service_path(service: dict) -> str:
    """A described REST service as Section 180 writes it: mike,anna@/svc."""
    developers = service.get("developers") or []
    return ",".join(developers) + "@" + service["path"] if developers else service["path"]


def _route(described: dict, where: str) -> tuple:
    """(group, item) of one described statement: group "schema_create",
    "schema_drop", "rest_create" or "rest_drop"; item the schema drops
    [{kind, name, if_exists}] or the REST drop {kind, service, schema,
    object, if_exists}, None for a create.

    Raises:
        ValueError: For a statement msm does not take, saying why.
    """
    lsp.refuse_undescribed(described, where)
    verb, kind = described.get("verb"), described.get("kind")
    if kind in editing.STATEMENT_KINDS and verb in ("create", "drop"):
        # A CREATE is read again, with its name checked (editing._read_object)
        if verb == "create":
            if described.get("temporary"):
                raise ValueError(
                    f"{where} is CREATE TEMPORARY {kind.upper()}, which makes no object of "
                    f"the project: create it with CREATE {kind.upper()}."
                )
            return "schema_create", None
        if described.get("temporary"):
            raise ValueError(
                f"{where} is DROP TEMPORARY {kind.upper()}, which drops no object of the "
                f"project: drop it with DROP {kind.upper()}."
            )
        objects = described.get("objects") or []
        if len({str(item.get("schema")).lower() if item.get("schema") is not None else None
                for item in objects}) > 1:
            raise ValueError(f"{where} drops objects of more than one schema: drop each "
                             "schema's objects with a statement of their own.")
        # A qualified one is of a stored reference, or refused by
        # change_statements (the project's own schema, another one)
        return "schema_drop", [
            {"kind": kind, "name": item["name"], "if_exists": bool(described.get("if_exists")),
             **({"schema": item["schema"]} if item.get("schema") is not None else {})}
            for item in objects
        ]
    if kind in _REST_KINDS and verb in ("create", "drop"):
        rest = described.get("rest") or {}
        service, schema = rest.get("service"), rest.get("schema")
        named = service is not None and service.get("written") and (
            kind == "rest_service" or (schema is not None and schema.get("written"))
        )
        if not named:
            raise ValueError(
                f"{where} has to name its place: a REST schema its service (ON SERVICE /svc), "
                "an object its service and schema (ON SERVICE /svc SCHEMA /schema; FROM for a "
                "DROP)."
            )
        if verb == "create":
            return "rest_create", None
        drop_kind = _REST_KINDS[kind]
        return "rest_drop", {
            "kind": drop_kind,
            "service": _service_path(service),
            "schema": schema["path"] if drop_kind != "service" else None,
            "object": rest.get("path") if drop_kind == "object" else None,
            "if_exists": bool(described.get("if_exists")),
        }
    if kind in (None, "other") or verb in (None, "other"):
        what = "not a statement msm takes"
    else:
        noun = kind.replace("_", " ")
        what = f"{verb.upper()} of {'an' if noun[0] in 'aeiou' else 'a'} {noun}"
    raise ValueError(
        f"{where} is {what}: msm takes CREATE and DROP of tables, "
        "sequences, views, procedures, functions, triggers and events, and CREATE and DROP of "
        "REST services, schemas, views, procedures and functions. To change a table, give "
        "its whole new CREATE TABLE."
    )


@changes_project
def apply_statements(
    schema_project_path: str,
    statements: list,
    base_hash: Optional[str] = None,
    expect: list = None,
    renames: dict = None,
    dropped_columns: dict = None,
    replaces: dict = None,
    lsp_path: str = None,
) -> dict:
    """Puts SQL statements of schema objects and REST items into a project,
    as one change.

    Each statement is one CREATE or DROP of a table, sequence, view,
    procedure, function, trigger or event, or of a REST service, schema,
    view, procedure or function; the binary's `describe` says which, and
    change_statements makes them all as one change (DROP TABLE t, u drops
    both; with IF EXISTS, one the project lacks is left out). Everything is
    written, or nothing.

    Args:
        schema_project_path: The project folder.
        statements: The statements, one SQL string each.
        base_hash: The source_hash of the snapshot the caller knows; left
            out, the project as it is.
        expect: One {kind, name, table?} or None per statement: a schema
            CREATE must create that object; given for any other statement,
            it is refused.
        renames: {table: {old column: new column}} for the tables the
            CREATE TABLE statements replace.
        dropped_columns: {table: [column]}: drops meant where the binary
            sees a possible rename.
        replaces: {kind: "object", service, schema, object}: the REST
            object the one REST object CREATE renames.
        lsp_path: The mariadb-lsp binary or its folder.

    Returns:
        change_statements' rows, files, migration, migration_file, notes,
        rest_notes and removed, and statements: one entry per statement,
        in their order, with its action (added, replaced, unchanged,
        dropped, or skipped for a DROP ... IF EXISTS of nothing):
        a schema CREATE {action, kind, name, file, line, replaced,
        changed}; a schema DROP {action, kind, names, skipped}; a REST
        CREATE {action, kind, service, schema, object, file, line,
        replaced}; a REST DROP {action, kind, service, schema, object}.

    Raises:
        LspError: For a binary without `describe` (lsp-server #59) or
            without what the changes need.
        ValueError: For a statement msm does not take, saying why, and for
            what change_statements refuses.
    """
    if not isinstance(statements, list) or not statements:
        raise ValueError("No statements given: pass a list of SQL statements, one each.")
    if expect is not None:
        # Checked with the statements' own numbers, nulls kept
        expect = editing._check_expect(expect, len(statements))

    def where(index):
        return f"Statement {index + 1}"

    described = lsp.describe_statements(lsp.require_lsp(lsp_path), statements)
    # The index in statements of each schema and REST CREATE, and of each drop
    creates = {"schema": [], "rest": []}
    schema_drops, rest_drops = [], []
    for index, entry in enumerate(described):
        group, item = _route(entry, where(index))
        if expect is not None and expect[index] is not None and group != "schema_create":
            raise ValueError(f"expect {index + 1} is given for a statement that creates no "
                             "schema object.")
        if group == "schema_drop":
            schema_drops += [(index, drop) for drop in item]
        elif group == "rest_drop":
            rest_drops.append((index, item))
        else:
            creates[group.partition("_")[0]].append(index)

    result = change_statements(
        schema_project_path,
        schema_creates=[statements[index] for index in creates["schema"]],
        schema_drops=[drop for _, drop in schema_drops],
        rest_creates=[statements[index] for index in creates["rest"]],
        rest_drops=[drop for _, drop in rest_drops],
        rest_described=[described[index] for index in creates["rest"]],
        base_hash=base_hash,
        expect=[expect[index] for index in creates["schema"]] if expect is not None else None,
        renames=renames, dropped_columns=dropped_columns, replaces=replaces,
        lsp_path=lsp_path, where=lambda group, index: where(creates[group][index]),
    )

    entries = [None] * len(statements)
    for index, entry in zip(creates["schema"], result["schema_statements"]):
        action = ("unchanged" if not entry["changed"]
                  else "replaced" if entry["replaced"] else "added")
        entries[index] = {"action": action, **entry}
    for index, entry in zip(creates["rest"], result["rest_statements"]):
        entries[index] = {"action": "replaced" if entry["replaced"] else "added", **entry}
    for (index, drop), made in zip(schema_drops, result["schema_dropped"]):
        entry = entries[index] or {"kind": drop["kind"], "names": [], "skipped": [],
                                   **({"schema": drop["schema"]} if drop.get("schema") else {})}
        entry["names"].append(drop["name"])
        if not made:
            entry["skipped"].append(drop["name"])
        entry["action"] = "skipped" if entry["skipped"] == entry["names"] else "dropped"
        entries[index] = entry
    for (index, drop), made in zip(rest_drops, result["rest_dropped"]):
        entries[index] = {"action": "dropped" if made else "skipped",
                          **{key: drop[key] for key in ("kind", "service", "schema", "object")}}
    # The binary's notes name the statement, not the schema edit
    statement_of = creates["schema"] + [index for index, _ in schema_drops]
    notes = [
        {**note, "edit": statement_of[note["edit"]]}
        if isinstance(note.get("edit"), int) and 0 <= note["edit"] < len(statement_of) else note
        for note in result["notes"]
    ]
    members = ("rows", "files", "migration", "migration_file", "rest_notes", "removed")
    return {**{name: result[name] for name in members}, "notes": notes, "statements": entries}
