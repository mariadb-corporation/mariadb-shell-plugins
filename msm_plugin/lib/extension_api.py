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

"""What an MSM extension calls to read and change its project.

The stable interface of msm for the functions other shell plugins offer as
MSM extensions (lib/extensions.py)::

    from msm_plugin.lib import extension_api

Every function takes the project folder first, as the extension is given
it. Called from inside a run (msm.runExtension), the files each one writes
are noted for the run's answer and its extension's entry is the run's;
outside one, give `extension_id` where a function asks for it.

Reading:

* :func:`get_project_settings`: msm.project.json, in the current format.
* :func:`get_schema_snapshot`: the schema objects of the development
  script as it is now (msm-schema/1, the outline's shape), made again in
  memory where the stored snapshot is stale; nothing is written.
* :func:`select_objects`: the snapshot's objects a run's `objects` names.
* :func:`get_object_sql`: the CREATE statement of a snapshot's object as
  the script writes it, with the comment lines right above it.
* :func:`get_state` / :func:`set_state`: the extension's own JSON in
  msm.project.json.
* :func:`list_diagrams` / :func:`get_diagram`: the project's diagrams
  (msm-diagram/1), each with its hash.

Changing:

* :func:`apply_statements`: CREATE and DROP statements of schema objects
  and REST items, which msm places as msm.set.schemaStatements does and,
  once the project has a release, migrates through the pending update
  script.
* :func:`write_generated_part`: a whole breakout file the extension
  generates and owns, included into a section of the development script.
  msm never places another object into it, and drops what left it in the
  pending update script.
* :func:`wrote`: files the extension writes itself, named in the run's
  answer as msm's own writes are.
* :func:`create_diagram`, :func:`layout_diagram`, :func:`edit_diagram`:
  diagrams, through msm's own diagram code (msm.edit_schema_diagram's
  create, layout and edit), so msm keeps placing and checking figures; an
  extension never writes a diagram document itself. The diagrams changed
  are named in the run's answer (`diagrams`).
"""

import copy
import functools
import os
import re
from typing import Optional

from msm_plugin.lib import diagrams, editing, extensions, lsp, management, modeling, projects
from msm_plugin.lib import sections as sections_lib
from msm_plugin.lib import script_format, source, statement_changes
from msm_plugin.lib import statements as statements_lib
from msm_plugin.lib.statements import quote_identifier
from msm_plugin.lib.project_changes import changes_project

# The sections a generated part may go into: those that create the schema's
# objects and its roles, and the REST definition
GENERATED_SECTIONS = ("130", "140", "150", "170", "180", "190")

# The objects a generated part's removal drops in the pending update script
# (editing places each DROP); a table or sequence is only warned about
_DROPPED = ("view", "trigger", "event", "procedure", "function")
_KEPT = ("table", "sequence")

_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.sql$")


def _note(paths) -> None:
    run = extensions.current_run()
    if run is not None:
        run.wrote(paths)


def _extension_id(extension_id: Optional[str]) -> str:
    if extension_id:
        return extension_id
    run = extensions.current_run()
    if run is None:
        raise ValueError("Give the extension_id: this call is not part of an extension's run.")
    return run.extension


def _lsp_path(lsp_path: Optional[str]) -> Optional[str]:
    if lsp_path:
        return lsp_path
    run = extensions.current_run()
    return run.lsp_path if run is not None else None


def wrote(paths) -> None:
    """Names files the extension wrote itself, not through these functions
    (an export outside the project, for one), in the run's answer (`files`).
    Outside a run, nothing."""
    _note([os.path.abspath(path) for path in paths or []])


def warn(message: str) -> None:
    """Adds a warning to the run's answer (outside a run, nothing)."""
    run = extensions.current_run()
    if run is not None:
        run.warn(message)


# -----------------------------------------------------------------------------
# Reading


# A folder as msm passes a directory parameter (`input`): `~` expanded, a
# relative one the project folder's
directory_path = extensions.directory_path


def get_project_settings(schema_project_path: str) -> dict:
    """The project's msm.project.json, in the current format (a copy)."""
    return copy.deepcopy(management.get_project_settings(schema_project_path))


def get_schema_snapshot(schema_project_path: str, lsp_path: str = None) -> dict:
    """The schema snapshot (msm-schema/1) of the development script as it is now.

    The stored snapshot where it is current, else one made in memory with
    mariadb-lsp; nothing is written. Its objects are lists of the outline's
    shape: `tables` (each with `columns`, `indexes`, `foreign_keys`,
    `options`), `views`, `routines` (`kind` procedure or function),
    `triggers`, `events`, `sequences`, each in the order the script
    creates them.

    Returns:
        A copy, the extension's to change.
    """
    project = modeling._Project.load(schema_project_path)
    document, _ = modeling._current_snapshot(
        project, modeling._rows(project), _lsp_path(lsp_path), with_references=False
    )
    return copy.deepcopy(document)


def select_objects(snapshot: dict, objects, kinds) -> dict:
    """The snapshot's objects a run's selection names, by selection kind.

    Args:
        snapshot: get_schema_snapshot's answer.
        objects: The run's `objects`, {kind: [names]}; None for every object.
        kinds: The selection kinds to take (tables, views, procedures,
            functions, triggers, events, sequences).

    Returns:
        {kind: [snapshot objects]}: those named, in their order, else every
        one the script creates, in its order; a kind with none is left out.

    Raises:
        ValueError: Naming each object the schema does not have.
    """
    selected, unknown = {}, []
    for plural in kinds:
        kind = plural[:-1]
        items = [
            item for item in snapshot.get(editing._object_type(kind) + "s", [])
            if editing._object_type(kind) != "routine" or item.get("kind") == kind
        ]
        if objects is not None:
            chosen = []
            for name in objects.get(plural) or []:
                item = next((item for item in items if editing._is_object(kind, name, item)), None)
                (unknown.append(f"{kind} {name}") if item is None else chosen.append(item))
            items = chosen
        if items:
            selected[plural] = items
    if unknown:
        raise ValueError(f"The schema has no {', '.join(unknown)}.")
    return selected


# A line of a comment's own rules: ----, ####, ====
_RULE_LINE = re.compile(r"^\s*(--|#)[\s\-#=*]*$")


@functools.lru_cache(maxsize=32)
def _file_lines(path: str, modified: int, size: int) -> tuple:
    """A file as msm reads it, its line starts and the last line of each
    section banner (script_format), kept while the file is unchanged."""
    _, text = source.read_include(path)
    starts = source.line_starts(text)
    banner_ends = sorted(text.count("\n", 0, match.end()) for match in script_format.find_banners(text))
    return text, starts, banner_ends


def _read_lines(path: str) -> tuple:
    # The check of checked_includes() runs on every read, cached or not
    path = source.checked_include_path(path)
    status = os.stat(path)
    return _file_lines(path, status.st_mtime_ns, status.st_size)


@functools.lru_cache(maxsize=8)
def _include_starts(script_path: str, modified: int, size: int) -> dict:
    """{real path of an included file: the start bound its SOURCE line's
    slice writes ("" for none)}. Only the script is read: the included
    files may change while the script does not."""
    script, _, _ = _read_lines(script_path)
    starts = {}
    for _, path, start, _ in source.directive_slices(script):
        try:
            resolved = source.resolve_include_path(path, os.path.dirname(script_path))
        except ValueError:
            continue
        starts[os.path.realpath(resolved)] = start
    return starts


def _include_floor(script_path: str, file: str, text: str) -> int:
    """The last line (from 0) of an included file that its SOURCE line's
    slice leaves out above, its header; -1 for none, as msm's placement
    takes it. `text` is the file as read now."""
    status = os.stat(script_path)
    start = _include_starts(script_path, status.st_mtime_ns, status.st_size).get(
        os.path.realpath(file), "")
    try:
        offset = source.get_source_slice_offset(text, start, False) if start else None
    except ValueError:
        offset = None
    return -1 if offset is None else text.count("\n", 0, offset) - 1


def _comment_above(text: str, starts: list, floor: int, first: int, kind: str,
                   name: str) -> str:
    """The comment right above line `first`: line comments
    (statements._is_comment_line) and /* */ blocks up to a blank line,
    never at or above `floor`. Blank lines, DELIMITER lines and the object's
    DROP ... IF EXISTS between it and the statement are passed over; a
    comment under a rule line, a blank line apart, heads a group and is no
    comment of the object, and a banner naming the object (statements.banner's, `-- CREATE <KIND>
    \`name\``) is left out."""

    def line(number: int) -> str:
        end = starts[number + 1] - 1 if number + 1 < len(starts) else len(text)
        return text[starts[number]:end]

    number = first - 1
    # Passed over, as msm's placement does: the DROP ... IF EXISTS of the
    # object right before it, DELIMITER lines, and blank lines
    kinds = {kind.upper(), editing._object_type(kind).upper()}
    apart = False
    while number > floor:
        current = line(number).strip()
        if not current:
            apart = True
            number -= 1
            continue
        dropped = statements_lib.dropped_if_exists(current.rstrip(";%$/ ")) if current else None
        if current.upper().startswith("DELIMITER") or (
                dropped and dropped[0] in kinds and dropped[1].lower() == name.lower()):
            number -= 1
            continue
        break
    taken = []
    while number > floor:
        current = line(number)
        if current.rstrip().endswith("*/") and not statements_lib._is_comment_line(current):
            begin = number
            while begin > floor and "/*" not in line(begin):
                begin -= 1
            if begin <= floor or not line(begin).lstrip().startswith("/*"):
                break
            taken.extend(line(index) for index in range(number, begin - 1, -1))
            number = begin - 1
            continue
        # Line comments, as statements._is_comment_line takes them; a blank
        # line ends the comment
        if not current.strip() or not statements_lib._is_comment_line(current):
            break
        taken.append(current)
        number -= 1
    lines = list(reversed(taken))
    # msm's banner of the object: its name line and the rules around it
    banner = {
        f"-- {create}{word} `{name}`".lower()
        for word in (kind, editing._object_type(kind)) for create in ("", "create ")
    }
    for index, current in enumerate(lines):
        if current.strip().lower() in banner:
            low, high = index, index + 1
            while low > 0 and _RULE_LINE.match(lines[low - 1]):
                low -= 1
            while high < len(lines) and _RULE_LINE.match(lines[high]):
                high += 1
            lines[low:high] = []
            break
    if apart and lines and _RULE_LINE.match(lines[0]):
        # A comment under a rule, a blank line apart from the statement,
        # heads a group of statements ("-- CREATE PROCEDUREs"): it is no
        # one object's
        return ""
    return "\n".join(lines)


def get_object_sql(schema_project_path: str, kind: str, name: str, snapshot: dict = None,
                   lsp_path: str = None) -> Optional[dict]:
    """The CREATE statement of a schema object as the development script
    (or its breakout file) writes it.

    Args:
        schema_project_path: The project folder.
        kind: table, view, procedure, function, trigger, event or sequence.
        name: The object's name.
        snapshot: The snapshot to find it in (get_schema_snapshot); made
            when not given. Pass it when reading many objects.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.

    Returns:
        {sql: the statement without its delimiter, comment: the comment
        lines right above it as written ("" for none; msm's section banners,
        breakout headers and its banner naming the object are left out),
        file: its file relative to the project folder, line: where it
        starts (from 1)}; None where the snapshot has no such object.
    """
    if kind not in extensions.OBJECT_KINDS:
        raise ValueError(f"`{kind}` is no kind of schema object: one of {', '.join(extensions.OBJECT_KINDS)}.")
    if snapshot is None:
        snapshot = get_schema_snapshot(schema_project_path, lsp_path)
    item = editing._snapshot_object(snapshot, kind, name)
    if item is None or "range" not in item:
        return None
    development = os.path.join(schema_project_path, "development")
    file = editing.object_file(development, snapshot, item)
    if file is None:
        return None
    text, starts, banner_ends = _read_lines(file)
    first = item["range"]["start"]["line"]
    if isinstance(item.get("source"), int):
        # In an included file: below the header its SOURCE line leaves out
        script = os.path.normpath(os.path.join(development, snapshot["files"][0]))
        floor = _include_floor(script, file, text)
    else:
        # In the script: below its section's banner
        floor = max([end for end in banner_ends if end < first], default=-1)
    return {
        "sql": text[source.position_offset(text, starts, item["range"]["start"]):
                    source.position_offset(text, starts, item["range"]["end"])],
        "comment": _comment_above(text, starts, floor, first, kind, item.get("name") or name),
        "file": os.path.relpath(file, schema_project_path),
        "line": first + 1,
    }


def get_state(schema_project_path: str, extension_id: str = None):
    """The extension's own state in msm.project.json; None where it has none."""
    entry = extensions.project_entry(schema_project_path, _extension_id(extension_id))
    return copy.deepcopy(entry.get("state"))


def list_diagrams(schema_project_path: str) -> list:
    """The project's diagrams: [{name, hash}], in the order they are stored."""
    return [
        {"name": row["name"], "hash": row["hash"]}
        for row in modeling.get_diagram_rows(schema_project_path)
        if row["format"] == diagrams.DIAGRAM_FORMAT
    ]


def get_diagram(schema_project_path: str, name: str) -> dict:
    """A diagram as msm.get_schema_diagrams gives it.

    Returns:
        {document (msm-diagram/1, a copy), hash (what edit_diagram's
        base_hash takes), schema: the stored schema snapshot or None}.

    Raises:
        ValueError: Where the project has no diagram of that name.
    """
    rows = modeling.get_diagram_rows(schema_project_path, name)
    row = next(row for row in rows if row["format"] == diagrams.DIAGRAM_FORMAT)
    schema = next((row for row in rows if row["format"] == diagrams.SCHEMA_FORMAT), None)
    return {
        "document": copy.deepcopy(row["document"]),
        "hash": row["hash"],
        "schema": copy.deepcopy(schema["document"]) if schema else None,
    }


def set_state(schema_project_path: str, state, extension_id: str = None) -> list:
    """Stores the extension's own state (any JSON value) in msm.project.json;
    None removes it.

    Returns:
        The files written: msm.project.json, or none where it holds the state already.
    """
    extension = _extension_id(extension_id)
    written = []
    if extensions.update_project_entry(schema_project_path, extension, state=state):
        written = [os.path.join(schema_project_path, projects.PROJECT_SETTINGS_FILE_NAME)]
    _note(written)
    return written


# -----------------------------------------------------------------------------
# Changing


def apply_statements(schema_project_path: str, statements: list, lsp_path: str = None, **kwargs) -> dict:
    """Puts CREATE and DROP statements into the project, as one change.

    statement_changes.apply_statements (msm.set.schemaStatements): one
    CREATE or DROP of a table, sequence, view, procedure, function,
    trigger or event, or of a REST item, per statement, unqualified; msm
    decides where each goes, and once the project has a release the
    migration goes into the pending update script. The keyword arguments
    are apply_statements' (expect, renames, dropped_columns, replaces).

    Returns:
        apply_statements' answer: statements (one action each), files, ...
    """
    result = statement_changes.apply_statements(
        schema_project_path, list(statements), lsp_path=_lsp_path(lsp_path), **kwargs
    )
    _note(result.get("files"))
    return result


def _changed_diagram(name: str, result: dict) -> dict:
    _note(result.get("files"))
    run = extensions.current_run()
    if run is not None and result.get("files"):
        run.changed_diagram(name)
    return result


def create_diagram(schema_project_path: str, name: str, lsp_path: str = None, **objects) -> dict:
    """Adds a diagram, laid out, as msm.edit_schema_diagram's create does.

    Args:
        schema_project_path: The project folder.
        name: The new diagram's name.
        lsp_path: The mariadb-lsp binary or its folder; the run's by default.
        **objects: tables (all by default), views, routines, events,
            sequences, referenced ({schema: [names]}).

    Returns:
        {name, figures, connections, files, hash}.
    """
    return _changed_diagram(name, modeling.create_diagram(
        schema_project_path, name, lsp_path=_lsp_path(lsp_path), **objects))


def layout_diagram(schema_project_path: str, name: str, keep_placed: bool = True,
                   lsp_path: str = None, **objects) -> dict:
    """Adds objects to a diagram and lays out its figures, as
    msm.edit_schema_diagram's layout does.

    Args:
        schema_project_path: The project folder.
        name: The diagram.
        keep_placed: Whether figures with a position keep it.
        lsp_path: The mariadb-lsp binary or its folder; the run's by default.
        **objects: tables, views, routines, events, sequences, referenced to
            add; none by default.

    Returns:
        {name, added, placed, connections_added, files, hash}.
    """
    return _changed_diagram(name, modeling.layout_diagram(
        schema_project_path, name, keep_placed=keep_placed, lsp_path=_lsp_path(lsp_path),
        **objects))


def edit_diagram(schema_project_path: str, name: str, edits: list, base_hash: str = None) -> dict:
    """Applies edits to a diagram, all or nothing, as msm.edit_schema_diagram's
    edit does (the same ops; figures named by their object, `name` or `id`).

    Args:
        schema_project_path: The project folder.
        name: The diagram.
        edits: The edits, each {op, ...}.
        base_hash: The hash the edits were made against (get_diagram); a
            stale one is refused. None edits the diagram as it is stored.

    Returns:
        {files, changed, hash}.
    """
    return _changed_diagram(name, modeling.edit_diagram(schema_project_path, name, edits, base_hash))


def _generated_objects(binary: str, sql: str) -> dict:
    """The objects a generated part creates: {(kind, lower-cased name): name},
    kind one of _DROPPED and _KEPT."""
    found = {}
    for schema in lsp.outline(binary, sql).get("schemas", []):
        for kind in _DROPPED + _KEPT:
            member = "routines" if kind in ("procedure", "function") else kind + "s"
            for item in schema.get(member, []):
                if member == "routines" and item.get("kind") != kind:
                    continue
                if item.get("name"):
                    found[(kind, item["name"].lower())] = item["name"]
    return found


def _outlined_section(outlined: dict, section_id: str) -> dict:
    """The outline's entry of a section banner of the script itself."""
    if outlined.get("sections") is None:
        raise ValueError(
            "The mariadb-lsp binary does not outline MSM sections; a newer one is needed."
        )
    for section in outlined.get("sections") or []:
        if section.get("source") is None and section.get("id") == section_id:
            return section
    raise ValueError(f"The development script has no MSM Section {section_id}.")


def _within(position: dict, bounds: dict) -> bool:
    key = (position["line"], position["character"])
    return (bounds["start"]["line"], bounds["start"]["character"]) <= key < (
        bounds["end"]["line"], bounds["end"]["character"])


@changes_project
def write_generated_part(
    schema_project_path: str,
    section_id: str,
    file_name: str,
    sql: str,
    title: str = None,
    extension_id: str = None,
    lsp_path: str = None,
) -> list:
    """Writes a part of a section that the extension generates as a whole.

    The SQL goes into the breakout file development/sections/<file_name>,
    which the extension then owns (its entry's `files`):

    * A new file gets msm's breakout header (the project's notices and
      `-- MSM Section <id>: <title>`) and a SOURCE directive at the end of
      the section, which leaves the header out.
    * A file the section includes already keeps the lines its directive
      leaves out (its header, as it is); only the rest is replaced. So an
      extension takes over a part written before by hand or by another tool.
    * msm places no other object into an extension's file
      (lib/placement.py): it would be lost with the next run.
    * Once the project has a release, a view, routine, trigger or event the
      file no longer creates is dropped in the pending update script
      (`DROP ... IF EXISTS`; procedures and functions in Section 260), as
      Section 150 only creates what it has. A table or sequence that left
      a part of Section 140 is only warned about: its data are the user's.
    * A schema snapshot that was current is made again.

    Args:
        schema_project_path: The project folder.
        section_id: The section, one of GENERATED_SECTIONS.
        file_name: The breakout file's name, e.g. 150-45_audit_log_triggers.sql.
        sql: The part's SQL, with its own DELIMITER lines where it needs them.
        title: What the part holds, for a new file's header; the file name by default.
        extension_id: The extension owning it; the run's by default.
        lsp_path: The mariadb-lsp binary or its folder.

    Returns:
        The files written.

    Raises:
        ValueError: For a section or file name msm does not take, a file
            another extension owns, or a file that exists and the section
            does not include as a whole from a line on.
    """
    extension = _extension_id(extension_id)
    if section_id not in GENERATED_SECTIONS:
        raise ValueError(
            f"A generated part goes into one of the sections {', '.join(GENERATED_SECTIONS)}, "
            f"not {section_id}."
        )
    if not isinstance(file_name, str) or not _FILE_NAME.match(file_name):
        raise ValueError(
            f"`{file_name}` is no breakout file name: letters, digits, `_`, `-` and `.`, "
            "ending in .sql."
        )
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("A generated part needs its SQL.")
    settings = management.get_project_settings(schema_project_path)
    relative = f"{sections_lib.BREAKOUT_FOLDER}/{file_name}"
    owner = extensions.generated_files(settings).get(relative)
    if owner is not None and owner != extension:
        raise ValueError(f"The file {relative} is generated by the extension {owner}.")

    binary = lsp.require_lsp(_lsp_path(lsp_path))
    project = modeling._Project.load(schema_project_path)
    # The section and its SOURCE directives as the parser reads them
    outlined = modeling.outline(project, binary)
    section = _outlined_section(outlined, section_id)
    path = sections_lib.breakout_path(project.development, file_name)
    old = sections_lib.read_if_exists(path)
    include = next((
        include for include in outlined.get("includes", [])
        if not include.get("error")
        and os.path.realpath(include["file"]) == os.path.realpath(path)
        and _within(include["range"]["start"], section["range"])
    ), None)
    body = sql.strip("\n") + "\n"
    new_script = None

    if include is None:
        if old is not None:
            raise ValueError(
                f"The file {relative} exists, but Section {section_id} does not include it: "
                "move it away, or include it in the section first."
            )
        header = sections_lib.breakout_header(settings, section_id, title or file_name)
        old_part = None
        # The directive goes at the end of the section, after its last line
        # that is not blank
        script = project.script
        end = source.position_offset(script, source.line_starts(script), section["range"]["end"])
        end = len(script[:end].rstrip())
        new_script = (script[:end] + "\n\n" + sections_lib.include_directive(file_name, header)
                      + script[end:])
    else:
        start, _, end = (include.get("slice") or "[:]").strip("[]").partition(":")
        if end.strip():
            raise ValueError(
                f"Section {section_id} includes only a slice of {relative} "
                f"({include['slice']}); a generated part is included to the end of its file."
            )
        old = old or ""
        skipped = source.get_source_slice_offset(old, start.strip(), False) or 0
        header = old[:skipped]
        old_part = old[skipped:]

    was_current = modeling._snapshot_is_current(project, modeling._schema_row(modeling._rows(project)))
    drops = []
    if old_part and old_part.strip() and management.get_last_released_version(schema_project_path) is not None:
        after = _generated_objects(binary, body)
        for (kind, key), name in _generated_objects(binary, old_part).items():
            if (kind, key) in after:
                continue
            if kind in _KEPT:
                warn(
                    f"{file_name} no longer creates the {kind} `{name}`; "
                    "deployed schemas keep it: drop it with msm.set.schemaStatements "
                    "if it is to go."
                )
            else:
                drops.append({"sql": f"DROP {kind.upper()} {quote_identifier(name)}",
                              "action": "drop", "object": kind})

    written = []
    if sections_lib.write_if_changed(path, header + body, old):
        written.append(path)
    if new_script is not None:
        sections_lib.write_text(project.dev_file, new_script)
        written.append(project.dev_file)
    if drops:
        # editing adds IF EXISTS and puts a routine's DROP into Section 260:
        # it cannot run inside Section 240's procedure (1357)
        placed, _ = editing.migration_statements([], drops)
        by_section = {
            section: f"-- {extension}: no longer in {relative}\n" + sql
            for section, sql in placed.items() if sql
        }
        pending = editing.pending_update_path(schema_project_path, settings)
        pending_old = sections_lib.read_if_exists(pending)
        if sections_lib.write_if_changed(
                pending, editing.pending_update_text(pending_old, settings, by_section), pending_old):
            written.append(pending)

    files = extensions.project_entries(settings).get(extension, {}).get("files")
    files = [file for file in files if isinstance(file, str)] if isinstance(files, list) else []
    if relative not in files:
        extensions.update_project_entry(schema_project_path, extension, files=[*files, relative])
        written.append(os.path.join(schema_project_path, projects.PROJECT_SETTINGS_FILE_NAME))

    if was_current and written:
        updated = modeling.update_schema_definition(schema_project_path, binary)
        written += [file for file in updated["files"] if file not in written]
    _note(written)
    return written
