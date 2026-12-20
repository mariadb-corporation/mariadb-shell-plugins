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

"""Schema edits: changes to the objects of a project, made in its SQL.

The CREATE statements of the development script are the source of truth, so
a client that changes a schema object - a diagram whose table is renamed, a
column added - asks for the change here, and msm makes it in the SQL:

- the MariaDB SQL language server's binary works the edits out (``mariadb-lsp
  edit``): the text edits to the development script and the files it
  includes, and the statements that take a deployed schema along;
- the files are written, the diagrams follow renamed objects, and the
  snapshot (MSM Section 160) is made again;
- the statements are kept in the pending update script,
  ``development/<schema>_update_next.sql``, whose Sections 240 and 260
  prepare_release moves into the update script of the next release.

Everything is written, or nothing: a failure after the first file was
written puts every file back.
"""

import json
import os
import re
from typing import Callable, Optional

from msm_plugin.lib import (
    diagrams, lsp, management, modeling, online_alter, placement, references, source, statements,
)
from msm_plugin.lib import script_format
from msm_plugin.lib import sections as sections_lib
from msm_plugin.lib.project_changes import changes_project

# The sections of the pending update script, as in the update script.
CHANGES_SECTION_ID = "240"
REMOVALS_SECTION_ID = "260"
# Where a pending update script written before Section 260 keeps them
_LEGACY_REMOVALS_SECTION_ID = "290"

# What a migration statement does, as the binary tags it (action, object):
# - the CREATE of a view, routine, trigger or event is not kept. Section 150
#   of the release, which every deployment runs in full after the 240
#   steps, creates it (add_view, add_routine, add_trigger, add_event, the
#   second statement of rename_routine and rename_trigger), and none but a
#   view's CREATE can run inside the update procedure (MariaDB 1303 for a
#   routine or trigger, 1576 for an event);
# - the DROP of a routine goes in Section 260: a stored routine is not
#   dropped from within another (MariaDB 1357);
# - the DROP of a table, sequence, view, routine, trigger or event is kept
#   with IF EXISTS, as the binary writes it without: for a routine, every
#   deployment runs every update script's Section 260, a fresh install too,
#   where the routine does not exist (MariaDB 1305);
# - everything else goes in Section 240: a trigger's or event's DROP and an
#   event's ALTER EVENT ... RENAME TO run inside a procedure, and sequences
#   go with the tables.
_ROUTINES = ("procedure", "function")
_NOT_KEPT_CREATES = ("view", "trigger", "event") + _ROUTINES
_DROPPED_IF_EXISTS = ("table", "sequence", "view", "trigger", "event") + _ROUTINES
# The comments before it are skipped, as statements.strip_statement does.
_DROP_WITHOUT_IF_EXISTS = re.compile(
    r"^((?:\s*(?:--[^\n]*\n|#[^\n]*\n|/\*(?!!).*?\*/))*"
    rf"\s*DROP\s+(?:{'|'.join(_DROPPED_IF_EXISTS)})\s+)(?!IF\s+EXISTS\b)",
    re.IGNORECASE | re.DOTALL,
)


# Defined with the format, so modeling can refuse a stale diagram with a subclass
StaleSchemaError = diagrams.StaleSchemaError


# -----------------------------------------------------------------------------
# Text edits


# Positions in a text, kept here under their old names for their callers
_offset = source.position_offset
line_starts = source.line_starts


def edit_spans(text: str, edits: list) -> list:
    """LSP text edits ({range, new_text}) as (start, end, new_text) indexes
    into the text, in order.

    Raises:
        ValueError: For a position the text lacks, or edits that overlap.
    """
    starts = line_starts(text)
    return checked_spans(
        [
            (
                _offset(text, starts, edit["range"]["start"]),
                _offset(text, starts, edit["range"]["end"]),
                edit["new_text"],
            )
            for edit in edits
        ],
        "The language server's text edits overlap.",
    )


def checked_spans(spans: list, overlap: str) -> list:
    """(start, end, new_text) spans in order, refused with the message
    overlap where two overlap.

    By position only, and stable: inserts at one position keep the order
    they were given in, as LSP has it.
    """
    spans = sorted(spans, key=lambda span: span[:2])
    at = 0
    for start, end, _ in spans:
        if start < at or end < start:
            raise ValueError(overlap)
        at = end
    return spans


def apply_spans(text: str, spans: list) -> str:
    """Applies the (start, end, new_text) spans of edit_spans to a text."""
    result, at = [], 0
    for start, end, new_text in spans:
        result += [text[at:start], new_text]
        at = end
    result.append(text[at:])
    return "".join(result)


def apply_text_edits(text: str, edits: list) -> str:
    """Applies LSP text edits ({range, new_text}) to a text, see edit_spans."""
    return apply_spans(text, edit_spans(text, edits))


# -----------------------------------------------------------------------------
# The diagrams


# The rename edits a diagram follows (rename_table, rename_view, ...): the
# figure type showing the object, and the edit's member naming it.
_RENAMES = {
    f"rename_{kind.object}": (figure_type, kind.object)
    for figure_type, kind in diagrams.FIGURE_KINDS.items()
}


def rename_in_diagram(
    diagram: dict, edit: dict, schema_name: str = None, in_schema: str = None
) -> bool:
    """Makes a diagram follow an edit that renames a table, a view, a
    routine, an event or a sequence: its figures name objects, and would
    otherwise be dropped as showing what the schema no longer has. A
    figure of another schema's object of that name (diagrams.figure_schema,
    against schema_name, the snapshot's schema) is not the one renamed. A
    connection needs nothing: reconcile_diagram takes its table from its
    start figure. Nor does a renamed trigger: the table card lists the
    snapshot's triggers. With in_schema, the edit renames an object of that
    referenced schema (a stored reference's edit): only its figures follow,
    their `sakila.film` names too.

    Returns:
        Whether the diagram changed.
    """
    op, new_name = edit.get("op"), edit.get("new_name")
    if op not in _RENAMES or not isinstance(new_name, str):
        return False
    figure_type, name_key = _RENAMES[op]
    old = edit.get(name_key)
    same = diagrams.same_name
    figures = [
        figure for figure in diagram.get("figures", [])
        if diagrams.figure_type(figure) == figure_type
    ]
    kind = diagrams.FIGURE_KINDS[figure_type]
    changed = False
    # Group figures list the project's own routines and events only
    if kind.many and in_schema is None:
        for figure in figures:
            members = diagrams.figure_members(figure)
            if any(same(name, old) for name in members):
                figure[kind.key] = [new_name if same(name, old) else name for name in members]
                changed = True
        return changed

    target = in_schema.lower() if in_schema is not None else None
    for figure in figures:
        if diagrams.figure_schema(figure, schema_name) != target:
            continue
        if same(diagrams.figure_object_name(figure), old):
            figure[kind.key] = new_name
            name = figure.get("name")
            if same(name, old):
                figure["name"] = new_name
            elif target is not None and same(name, f"{figure['schema']}.{old}"):
                figure["name"] = f"{figure['schema']}.{new_name}"
            changed = True
    return changed


def follow_renames(rows: list, edits: list, in_schema: str = None) -> None:
    """Makes the diagrams of the VIEW's rows follow the objects edits
    rename: the project's own, or with in_schema those of that referenced
    schema."""
    schema = modeling._schema_row(rows)
    schema_name = schema["document"].get("schema") if schema else None
    for row in rows:
        if modeling._is_diagram(row):
            for edit in edits:
                rename_in_diagram(row["document"], edit, schema_name, in_schema)



def follow_schema_rename(rows: list, old_name: str, new_name: str) -> bool:
    """Makes the diagrams of the VIEW's rows show the referenced schema
    old_name as new_name: its figures' `schema`, and their `sakila.film`
    names (figure_label) where they have msm's.

    Returns:
        Whether a diagram changed.
    """
    changed = False
    for row in rows:
        if not modeling._is_diagram(row):
            continue
        for figure in row["document"].get("figures", []):
            if diagrams.figure_schema(figure, None) != old_name.lower():
                continue
            # Taken before: the label's `sakila.` is the schema's
            name = diagrams.figure_object_name(figure)
            labelled = diagrams.same_name(figure.get("name"), diagrams.figure_label(figure, None))
            figure["schema"] = new_name
            if labelled:
                figure["name"] = f"{new_name}.{name}"
            changed = True
    return changed

# -----------------------------------------------------------------------------
# The pending update script


def pending_update_path(schema_project_path: str, project_settings: dict) -> str:
    """The pending update script of a project: the statements that take a
    deployed schema to the development script's, gathered until the next
    release."""
    return os.path.join(
        schema_project_path,
        "development",
        f"{project_settings.get('schemaFileName')}_update_next.sql",
    )


def _pending_update_template(project_settings: dict) -> str:
    notices = management.render_copyright_notices(project_settings, prefix="-- ")
    changes = script_format.banner(
        CHANGES_SECTION_ID,
        "Non-idempotent Schema Object Changes and DROPs",
        (
            "The changes made to the TABLEs of the development script since the last",
            "release, written by msm.editSchema in the order they were made.",
            "msm.prepareRelease moves them into this section of the update script of",
            "the next release and empties it. Statements end with ; and run inside a",
            "stored procedure, so no DELIMITER.",
        ),
    )
    removals = script_format.banner(
        REMOVALS_SECTION_ID,
        "Removal of PROCEDUREs and FUNCTIONs",
        ("The DROPs of PROCEDUREs and FUNCTIONs, which cannot run inside Section 240.",),
    )
    return f"{notices}\n{changes}\n\n{removals}\n"


def _section_body(section: Optional[dict]) -> str:
    return (section or {}).get("sql_content", "").strip("\n")


def _pending_bodies(text: str) -> dict:
    """The section bodies of a pending update script's text, by section id;
    the routine DROPs of one written before Section 260 from its Section 290."""
    sections = management.get_script_sections(text)
    removals = sections.get(REMOVALS_SECTION_ID) or sections.get(_LEGACY_REMOVALS_SECTION_ID)
    return {
        CHANGES_SECTION_ID: _section_body(sections.get(CHANGES_SECTION_ID)),
        REMOVALS_SECTION_ID: _section_body(removals),
    }


def read_pending_update(path: str) -> dict:
    """The statements of a pending update script, by section ({"240": sql,
    "260": sql}, empty where none)."""
    text = sections_lib.read_if_exists(path)
    if text is None:
        return {CHANGES_SECTION_ID: "", REMOVALS_SECTION_ID: ""}
    return _pending_bodies(text)


def pending_update_text(old: Optional[str], project_settings: dict, statements: dict) -> str:
    """The pending update script with statements appended to its sections.

    Args:
        old: The script's text; None where there is none yet.
        project_settings: The project's msm.project.json, for the notices.
        statements: The SQL to append, by section id; "" or a missing
            section appends nothing. With every section empty and old None,
            the result is the empty script.
    """
    script = old if old is not None else _pending_update_template(project_settings)
    sections = management.get_script_sections(script)
    if REMOVALS_SECTION_ID not in sections:
        # Written before Section 260: made again, its statements kept
        statements = {
            section_id: "\n\n".join(part for part in (body, statements.get(section_id)) if part)
            for section_id, body in _pending_bodies(script).items()
        }
        script = _pending_update_template(project_settings)
        sections = management.get_script_sections(script)
    for section_id, sql in statements.items():
        if not sql:
            continue
        section = sections[section_id]
        body = _section_body(section)
        sections_lib.set_section_body(section, f"{body}\n\n{sql}" if body else sql)
    return script_format.join_sections(sections)


def clear_pending_update(path: str, project_settings: dict) -> bool:
    """Empties a pending update script once a release took its statements.

    Returns:
        Whether it was written.
    """
    old = sections_lib.read_if_exists(path)
    if old is None:
        return False
    return sections_lib.write_if_changed(path, _pending_update_template(project_settings), old)


# The comment msm.editSchema writes above an edit's statements, and the
# one above a statement the fold made of several edits'
_EDIT_COMMENT = "-- msm.editSchema: "
_FOLDED = "folded: "


def _body_entries(text: str, split: list, skip: int) -> Optional[list]:
    """The statements `mariadb-lsp split` found in text after its first
    skip characters, in offsets from there: [(begin, body_end, end,
    delimiter, sql_mode)], sql_mode None where split does not know it.
    None where a statement runs from before skip into the rest."""
    entries = [entry for entry in split if entry.get("kind") == "sql"]
    offsets = statements.char_offsets(
        text, [entry[key] for entry in entries for key in ("begin", "body_end", "end")]
    )
    found = []
    for index, entry in enumerate(entries):
        begin, body_end, end = offsets[3 * index: 3 * index + 3]
        if begin < skip:
            if end > skip:
                return None
            continue
        mode = entry.get("sql_mode") if entry.get("sql_mode_known") else None
        found.append((begin - skip, body_end - skip, end - skip,
                      entry.get("delimiter") or ";", mode if isinstance(mode, str) else None))
    return found


def _change_groups(body: str, entries: list) -> Optional[tuple]:
    """The statements of a section's body in groups: each run of comment
    lines with the statements after it up to the next run, as
    migration_statements writes an edit's (its comment above the first).

    Args:
        body: The section's body.
        entries: Its statements, from _body_entries.

    Returns:
        ([{start, end, comment, barrier, sql_mode, statements: [{sql,
        text, group}]}], the text after the last statement); None where
        there is no statement, or one with a delimiter other than ;. start
        and end are where the group's text is in body; a barrier is a group
        to keep as it is: one with a comment msm did not write, a comment
        after a statement on its line, or statements under different
        sql_modes.
    """
    if not entries or any(delimiter != ";" for _, _, _, delimiter, _ in entries):
        return None
    groups = []
    position = 0
    for begin, body_end, end, _, mode in entries:
        gap = body[position:begin]
        comment = [line.rstrip() for line in gap.split("\n") if line.strip()]
        if comment or not groups:
            # From the line of its first comment
            start = begin
            if comment:
                first = gap.index(comment[0].lstrip())
                start = position + gap.rfind("\n", 0, first) + 1
            groups.append({
                "start": start,
                "comment": comment,
                "barrier": any(not line.startswith(_EDIT_COMMENT) for line in comment),
                "sql_mode": mode,
                "statements": [],
            })
        group = groups[-1]
        if mode != group["sql_mode"]:
            group["barrier"] = True
        sql = body[begin:body_end].strip()
        # A comment after it on its line goes with it, and keeps the group as it is
        line_end = body.find("\n", end)
        line_end = len(body) if line_end < 0 else line_end
        if body[end:line_end].strip():
            group["barrier"] = True
            end = line_end
        group["statements"].append(
            {"sql": sql, "text": body[begin:end], "group": len(groups) - 1}
        )
        group["end"] = end
        position = end
    return groups, body[position:]


def _edit_descriptions(group: dict) -> list:
    """What a group's comment says of its edits: the text after
    `-- msm.editSchema: ` of each line (after `folded: ` too)."""
    found = []
    for line in group["comment"]:
        text = line[len(_EDIT_COMMENT):].strip()
        found.append(text[len(_FOLDED):] if text.startswith(_FOLDED) else text)
    return found


def _rendered(groups: list, sources: list, outputs: list) -> str:
    """The text of the outputs made of a run's statements.

    An output of one statement is that statement as written, with its
    group's comment where it is the first output of the group; an output
    of several has one comment, `-- msm.editSchema: folded: d1; d2`,
    naming the edits of the groups it comes from. A group none of whose
    statements is in an output goes with its comment.

    Args:
        groups: The groups, from _change_groups.
        sources: The run's statements, in order.
        outputs: [{from: [indexes into sources], sql}], in order; sql
            only for one of several statements.
    """
    commented = set()
    folded = ""
    for output in outputs:
        owners = list(dict.fromkeys(sources[index]["group"] for index in output["from"]))
        if len(output["from"]) == 1:
            owner = owners[0]
            comment = groups[owner]["comment"] if owner not in commented else []
            text = sources[output["from"][0]]["text"]
        else:
            described = list(dict.fromkeys(
                text for owner in owners for text in _edit_descriptions(groups[owner])
            ))
            comment = [f"{_EDIT_COMMENT}{_FOLDED}{'; '.join(described)}"] if described else []
            text = output["sql"].strip().rstrip(";").rstrip() + ";"
        commented.update(owners)
        if folded:
            folded += "\n\n" if comment else "\n"
        folded += "\n".join(comment + [text])
    return folded


def _rebuilt(body: str, cut: tuple, rebuild: Callable, split_modes: bool) -> str:
    """A section's body with each run of groups between the barriers
    rebuilt.

    Args:
        body: The body.
        cut: Its (groups, trailer), from _change_groups.
        rebuild: Gives the text of a run's statements, [{sql, text,
            group}], or None to keep them as written.
        split_modes: Whether a change of sql_mode starts a new run.

    Returns:
        The body; as it is where no run is rebuilt.
    """
    groups, trailer = cut
    runs = []
    for index, group in enumerate(groups):
        if group["barrier"]:
            runs.append((False, [index]))
        elif runs and runs[-1][0] and not (
                split_modes and groups[runs[-1][1][-1]]["sql_mode"] != group["sql_mode"]):
            runs[-1][1].append(index)
        else:
            runs.append((True, [index]))
    pieces = []
    changed = False
    for rebuilt, run in runs:
        text = None
        if rebuilt:
            text = rebuild([s for index in run for s in groups[index]["statements"]])
        if text is None:
            pieces.append(body[groups[run[0]]["start"]: groups[run[-1]]["end"]])
        else:
            changed = True
            if text:
                pieces.append(text)
    if not changed:
        return body
    if trailer.strip():
        pieces.append(trailer.strip("\n"))
    return "\n\n".join(pieces)


def fold_changes(body: str, binary: Optional[str], schema: Optional[str],
                 before: str = "") -> str:
    """A Section 240 body with its statements folded by the binary
    (lsp.fold_migration): what a release's update script takes of the
    statements msm.editSchema gathered, one per Save.

    Groups that are barriers (_change_groups) are kept as written, and
    the statements between them are folded run by run, never across one,
    nor across a change of sql_mode; each run under its sql_mode where
    `mariadb-lsp split` knows it. The body comes back as it is where the
    binary does not fold, nothing folds, or anything fails: a fold never
    keeps a release from being made.

    Args:
        body: The section's body.
        binary: The mariadb-lsp binary; None where there is none.
        schema: The project's schema.
        before: The text of the script the body goes into, up to the body:
            where the sql_mode it runs under is set.
    """
    if not body.strip() or binary is None:
        return body
    try:
        if not lsp.folds_migration(binary):
            return body
        text = before + body
        entries = _body_entries(text, lsp.split(binary, text), len(before))
        cut = _change_groups(body, entries) if entries is not None else None
        if cut is None:
            return body
        groups = cut[0]

        def fold(sources):
            mode = groups[sources[0]["group"]]["sql_mode"]
            try:
                outputs = lsp.fold_migration(
                    binary, [s["sql"] for s in sources], schema, sql_mode=mode or None)
            except lsp.LspError:
                return None
            if len(outputs) == len(sources):
                return None
            return _rendered(groups, sources, outputs)

        return _rebuilt(body, cut, fold, split_modes=True)
    # A fold that fails leaves the statements as msm.editSchema wrote them
    except Exception:  # pylint: disable=broad-except
        return body


def _routine_drop(described: dict) -> Optional[tuple]:
    """(kind, schema, name), names in lower case, of a DROP PROCEDURE or
    DROP FUNCTION ... IF EXISTS of one routine, as `describe` gives it;
    None for any other statement."""
    objects = described.get("objects")
    if (described.get("status") != "ok" or described.get("verb") != "drop"
            or described.get("kind") not in _ROUTINES or described.get("if_exists") is not True
            or not isinstance(objects, list) or len(objects) != 1
            or not isinstance(objects[0], dict) or not isinstance(objects[0].get("name"), str)):
        return None
    schema = objects[0].get("schema")
    return (described["kind"], schema.lower() if isinstance(schema, str) else None,
            objects[0]["name"].lower())


def drop_repeated_removals(body: str, binary: Optional[str]) -> str:
    """A Section 260 body without the repeated DROPs of a routine: the
    first DROP PROCEDURE / FUNCTION IF EXISTS of each stays, and a group
    whose statements all go, goes with its comment (as in fold_changes).
    Kind and name are compared as `describe` reads them, case aside. A
    group that is a barrier (_change_groups) is kept as written.

    The body comes back as it is where the binary cannot split or describe
    it, or anything fails.

    Args:
        body: The section's body.
        binary: The mariadb-lsp binary; None where there is none.
    """
    if not body.strip() or binary is None:
        return body
    try:
        if not lsp.describes_statements(binary):
            return body
        entries = _body_entries(body, lsp.split(binary, body), 0)
        cut = _change_groups(body, entries) if entries is not None else None
        if cut is None:
            return body
        groups = cut[0]
        every = [s for group in groups for s in group["statements"]]
        described = lsp.describe_statements(binary, [s["sql"] for s in every])
        seen = set()
        repeated = set()
        for statement, description in zip(every, described):
            key = _routine_drop(description)
            if key is None:
                continue
            if key in seen and not groups[statement["group"]]["barrier"]:
                repeated.add(id(statement))
            seen.add(key)
        if not repeated:
            return body

        def without_repeats(sources):
            outputs = [{"from": [index]} for index, s in enumerate(sources)
                       if id(s) not in repeated]
            if len(outputs) == len(sources):
                return None
            return _rendered(groups, sources, outputs)

        return _rebuilt(body, cut, without_repeats, split_modes=False)
    # A failure leaves the statements as msm.editSchema wrote them
    except Exception:  # pylint: disable=broad-except
        return body


def _text_before(sections: dict, section_id: str) -> str:
    """The text of a script (of get_file_sections) up to the body of one
    of its sections, as join_sections and set_section_body put it."""
    before = []
    for key, section in sections.items():
        if key == section_id:
            before.append(section["full_content"][: section["sql_start"]] + "\n\n")
            return "\n".join(before)
        before.append(section["full_content"])
    return ""


def move_pending_update(
    schema_project_path: str,
    project_settings: dict,
    update_file_path: str,
    bodies: Optional[dict] = None,
    lsp_path: Optional[str] = None,
) -> Optional[str]:
    """Moves the statements of the pending update script into the sections
    of a release's update script, and empties the pending script.

    Args:
        schema_project_path: The project folder.
        project_settings: Its settings.
        update_file_path: The release's update script.
        bodies: More section bodies for the update script, by section id
            ({"280": sql}); a None or empty one is left out.
        lsp_path: The mariadb-lsp binary or its folder, instead of
            searching: where it folds them, the statements of Section 240
            go in folded (fold_changes), under the sql_mode the update
            script sets before them; Section 260's without repeated
            routine DROPs (drop_repeated_removals).

    Returns:
        The pending script, where it was emptied; else None.
    """
    path = pending_update_path(schema_project_path, project_settings)
    pending = read_pending_update(path)
    filled = {
        section_id: sql
        for section_id, sql in [*pending.items(), *(bodies or {}).items()]
        if sql
    }
    if not filled:
        return None
    update_sections = management.get_file_sections(update_file_path)
    if filled.get(CHANGES_SECTION_ID) or filled.get(REMOVALS_SECTION_ID):
        binary = lsp.find_lsp(lsp_path)
        if filled.get(CHANGES_SECTION_ID):
            filled[CHANGES_SECTION_ID] = fold_changes(
                filled[CHANGES_SECTION_ID], binary, project_settings.get("schemaName"),
                before=_text_before(update_sections, CHANGES_SECTION_ID),
            )
        if filled.get(REMOVALS_SECTION_ID):
            filled[REMOVALS_SECTION_ID] = drop_repeated_removals(
                filled[REMOVALS_SECTION_ID], binary)
    for section_id, sql in filled.items():
        sections_lib.set_section_body(update_sections[section_id], sql)
    management.write_sections_to_file(
        file_path=update_file_path, sections=update_sections, overwrite_existing=True
    )
    if not any(pending.values()):
        return None
    return path if clear_pending_update(path, project_settings) else None


# The members of an edit naming the object it is about.
_OBJECT_MEMBERS = ("table", "view", "routine", "trigger", "event", "sequence", "column")


def _describe(edit: dict) -> str:
    """One line naming an edit, for the comment above its statements."""
    names = [
        str(edit[key]) for key in _OBJECT_MEMBERS + ("name",) if isinstance(edit.get(key), str)
    ]
    # The objects add_* and modify_column send, in the outline's shape
    for key in _OBJECT_MEMBERS + ("new_column", "index", "foreign_key"):
        value = edit.get(key)
        if isinstance(value, dict) and isinstance(value.get("name"), str):
            # modify_column names the column twice where it keeps its name
            if not (key == "new_column" and value["name"] == edit.get("column")):
                names.append(value["name"])
    if isinstance(edit.get("new_name"), str):
        names.append(f"-> {edit['new_name']}")
    # Where add_column and modify_column put the column
    if isinstance(edit.get("after"), str):
        names.append(f"after {edit['after']}")
    elif edit.get("first") is True:
        names.append("first")
    # One line: a name with a line break would end the `--` comment it goes in
    return re.sub(r"[\r\n]+", " ", " ".join([str(edit.get("op"))] + names))


def _tags(item: dict, sql: str, tagged: bool) -> tuple:
    """A migration statement's (action, object), as the binary tagged it;
    for a binary without tags (whose ops are those of tables, views and
    routines), read from the SQL as far as msm needs them: a CREATE or DROP
    of an object, else (None, None)."""
    if tagged:
        action, kind = item.get("action"), item.get("object")
        if not isinstance(action, str) or not isinstance(kind, str):
            raise ValueError(
                "The language server sent a migration statement without its `action` "
                f"and `object`: {sql}"
            )
        return action, kind
    # A binary that does not tag them (lsp-server #25 to #28)
    created = statements.statement_kind(sql)
    if created:
        return "create", created.lower()
    dropped = statements.dropped_kind(sql)
    return ("drop", dropped.lower()) if dropped else (None, None)


def _placed_statement(item: dict, tagged: bool) -> Optional[tuple]:
    """A migration statement as the pending update script keeps it: its
    (section id, SQL without the delimiter); None for one it does not keep
    (empty, or the CREATE of what Section 150 creates). See _ROUTINES."""
    sql = (item.get("sql") or "").strip().rstrip(";").strip()
    if not sql:
        return None
    action, kind = _tags(item, sql, tagged)
    if action == "create" and kind in _NOT_KEPT_CREATES:
        return None
    if action == "drop" and kind in _DROPPED_IF_EXISTS:
        sql = _DROP_WITHOUT_IF_EXISTS.sub(r"\1IF EXISTS ", sql, count=1)
        if kind in _ROUTINES:
            return REMOVALS_SECTION_ID, sql
    return CHANGES_SECTION_ID, sql


def migration_statements(edits: list, migration: list, tagged: bool = True) -> tuple:
    """The binary's migration statements as the sections of the pending
    update script: each edit's statements under a comment naming it, placed
    by what they do (see _ROUTINES).

    Args:
        edits: The edits of the request.
        migration: The binary's statements, [{edit, sql, action, object, ...}].
        tagged: Whether the binary tags them (lsp.tags_migration); else
            msm reads what it needs from the SQL.

    Returns:
        ({section id: SQL}, [the statements kept, in order]).
    """
    kept = []
    by_section = {CHANGES_SECTION_ID: [], REMOVALS_SECTION_ID: []}
    described = {CHANGES_SECTION_ID: set(), REMOVALS_SECTION_ID: set()}
    for item in migration:
        placed = _placed_statement(item, tagged)
        if placed is None:
            continue
        section_id, sql = placed
        kept.append(sql)
        # A merged ALTER TABLE (merge_alters) holds several edits' clauses
        indexes = item.get("edits") if isinstance(item.get("edits"), list) else [item.get("edit")]
        for index in indexes:
            if index not in described[section_id]:
                described[section_id].add(index)
                if isinstance(index, int) and 0 <= index < len(edits):
                    by_section[section_id].append(
                        f"-- msm.editSchema: {_describe(edits[index])}")
        by_section[section_id].append(f"{sql};")
    return {section_id: "\n".join(lines) for section_id, lines in by_section.items()}, kept


def online_alter_settings_text(text: Optional[str], edits: list) -> Optional[str]:
    """msm.project.json's text with the `onlineAlter` entries of tables the
    edits rename moved to the new names and those of dropped tables
    removed, in the edits' order; None where nothing changes.
    """
    if text is None:
        return None
    try:
        settings = json.loads(text)
    except json.JSONDecodeError:
        return None
    setting = settings.get(online_alter.SETTING) if isinstance(settings, dict) else None
    tables = setting.get("tables") if isinstance(setting, dict) else None
    if not isinstance(tables, dict) or not tables:
        return None

    def change(tables):
        for edit in edits:
            # Case aside, as the diagrams follow the edits (diagrams.same_name)
            key = next((name for name in tables if diagrams.same_name(name, edit.get("table"))),
                       None)
            if key is None:
                continue
            if edit.get("op") == "rename_table":
                tables[edit.get("new_name")] = tables.pop(key)
            elif edit.get("op") == "drop_table":
                tables.pop(key)

    setting = online_alter.with_tables(setting, change)
    if setting is None:
        return None
    # Written as the current format: a file of a format this msm does not
    # read is refused rather than rewritten as format 1
    management.check_project_format(settings)
    settings[online_alter.SETTING] = setting
    return management.project_settings_text(settings)


# -----------------------------------------------------------------------------
# Editing a project


def check_base_hash(project, base_hash: str) -> list:
    """Refuses a change made against another snapshot than the project's.

    Checked against the snapshot the client could read, not the script's
    hash: a release moves the version of Section 910, which the snapshot
    does not follow until it is made again.

    Returns:
        The rows of the diagrams VIEW, the snapshot first.

    Raises:
        StaleSchemaError: Where the project has no snapshot, or another one.
    """
    rows = modeling._rows(project)
    snapshot = modeling._schema_row(rows)
    stored = snapshot["document"].get("source_hash") if snapshot else None
    if stored is None:
        raise StaleSchemaError(
            "The project has no schema snapshot yet, so no base_hash matches."
        )
    if base_hash != stored:
        raise StaleSchemaError(
            "The schema changed since the snapshot the edits were made against "
            f"(`{base_hash}`, now `{stored}`): read the diagrams again and redo them."
        )
    return rows


def edit_result(rows: list, files: list = (), notes: list = (), **members) -> dict:
    """edit_schema's answer: the rows of the diagrams VIEW, the files
    written, the update-script statements kept (none) and the notes, and
    a caller's own members."""
    return {"rows": rows, "files": list(files), "migration": [], "migration_file": None,
            "notes": list(notes), **members}


def write_texts(
    project, texts: dict, lsp_path: str = None, outline: dict = None,
    follow_rows: Callable[[list], None] = None, check: Callable = None,
) -> tuple:
    """Writes new texts of a project's files and makes the snapshot again:
    everything, or nothing.

    Args:
        project: The project the texts were worked out from.
        texts: {path: (old, new)}; the development script's old text is
            the completed one (project.script), not the file.
        lsp_path: The mariadb-lsp binary or its folder.
        outline: The binary's outline of the files as they will be written
            (Section 160 blanked, as modeling._outline_input gives it); None
            has the binary run.
        follow_rows: Changes the diagrams VIEW's rows before the snapshot
            is put in them (diagrams following renamed objects).
        check: Called with the project as written, before the snapshot is
            made; returns the outline to make it from, or None. An exception
            puts every file back.

    Returns:
        (the rows of the diagrams VIEW afterwards, the files written, the
        outline the snapshot was made from: the one given or check's, else
        None).
    """
    originals = project_originals(project, texts)
    written, touched = [], []
    try:
        for path, (old, new) in texts.items():
            touched.append(path)
            if sections_lib.write_if_changed(path, new, old):
                written.append(path)
        project = modeling._Project.load(project.path)
        if check is not None:
            outline = check(project)
        rows = modeling._rows(project)
        if follow_rows is not None:
            follow_rows(rows)
        _, rows, _ = modeling._replace_snapshot(project, rows, lsp_path, outline)
        # _write may write any of modeling._write_targets().
        touched += [path for path in originals if path not in touched]
        written += [path for path in modeling._write(project, rows) if path not in written]
    except BaseException:
        restore(originals, touched)
        raise
    return rows, written, outline


def project_originals(project, paths) -> dict:
    """{path: text or None} of paths and of every file a snapshot write
    may change, as they are on disk: what restore() puts back."""
    originals = {path: sections_lib.read_if_exists(path) for path in paths}
    for path in modeling._write_targets(project):
        originals[path] = sections_lib.read_if_exists(path)
    for path in project.files:
        originals.setdefault(path, sections_lib.read_if_exists(path))
    return originals


def restore(originals: dict, paths=None) -> None:
    """Puts back the files of originals (project_originals) among paths
    (None: all of them); one that was not there is removed."""
    for path in originals if paths is None else paths:
        old = originals.get(path)
        if old is None:
            if os.path.exists(path):
                os.remove(path)
        elif sections_lib.read_if_exists(path) != old:
            sections_lib.write_text(path, old)


def _check_request(edits) -> None:
    if not isinstance(edits, list) or not edits:
        raise ValueError("No edits given: pass a list of edits, each with its `op`.")
    for index, edit in enumerate(edits):
        if not isinstance(edit, dict) or not isinstance(edit.get("op"), str):
            raise ValueError(f"Edit {index + 1} has to be an object with its `op`.")


@changes_project
def edit_schema(
    schema_project_path: str, edits: list, base_hash: Optional[str], lsp_path: str = None,
    schema: Optional[str] = None,
) -> dict:
    """Makes schema edits in the project's SQL.

    Args:
        schema_project_path: The project folder.
        edits: The edits, each {op, ...} (lsp-server docs/edit-format.md),
            without `at` and `form`: msm says where a new object's
            statement goes (lib/placement.py).
        base_hash: The source_hash of the snapshot the edits were made
            against; the edits are refused where the project's snapshot is
            another one, made again since. None makes them against the
            project as it is (_project_at).
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.
        schema: A schema the project refers to as a stored reference: the
            edits run on its file (lib/reference_editing.py), base_hash is
            its snapshot entry's source_hash, and no migration is kept.
            None, or the project's own name: the project's schema.

    Returns:
        {rows, files, migration, migration_file, notes}: the rows of the
        diagrams VIEW afterwards (the new snapshot first), the files the
        edits wrote (not those the copyright years were moved in), the statements kept for the next release's update script
        (none before the first release, which creates the schema from the
        script) and the file they went into, and the binary's notes on what
        it could not change itself.

    Raises:
        StaleSchemaError: Where the snapshot is no longer base_hash's.
        LspError: For an add op where the binary cannot take msm's
            placement (before lsp-server #49).
        ValueError: For a request the binary refuses, naming the edit, and
            for an edit that gives `at` or `form`.
        reference_editing.LinkedSchemaError: For a schema the project links.
    """
    _check_request(edits)
    if schema is not None:
        from msm_plugin.lib import reference_editing

        settings = management.get_project_settings(schema_project_path)
        if not reference_editing.is_own_schema(settings, schema):
            return reference_editing.edit_reference(
                schema_project_path, settings, schema, edits, base_hash, lsp_path
            )
    project, rows = _project_at(
        schema_project_path, base_hash, lsp_path, base_hash_optional=False, need_rows=False,
    )
    snapshot = modeling._schema_row(rows or [])
    binary = lsp.require_lsp(lsp_path)
    # Refused before anything is written, the copyright years included. The
    # binary refuses names that went.
    check_edit_request(binary, edits)
    project = move_years(project)
    plan = plan_edit(project, binary, edits,
                     snapshot=snapshot["document"] if snapshot is not None else None)
    # The binary's outline of the texts it edited is the outline of the
    # files as written (Section 160 blanked as in the request); an older
    # answer without it has the binary run again.
    texts, outline = plan.finish(merged_texts(plan.spans), outline_holds=True)
    rows, written, _ = write_texts(project, texts, lsp_path, outline, plan.follow_renames)
    return plan.result(rows, written)


def move_years(project):
    """The project once its copyright years moved along, reloaded where they
    did. After base_hash was checked: the snapshot then gets the hash of
    the script with the new notices. Not undone where the change fails, as
    it is a change of its own."""
    if management.update_copyright_years(project.path):
        return modeling._Project.load(project.path)
    return project


def merged_texts(*parts: dict) -> dict:
    """{path: (old, new)} of changes worked out against the same texts,
    each part {path: (old text, spans)}.

    Raises:
        ValueError: Where two parts saw different texts of a file, or
            their changes overlap.
    """
    merged = {}
    for part in parts:
        for path, (old, spans) in part.items():
            if path not in merged:
                merged[path] = (old, [])
            elif merged[path][0] != old:
                raise ValueError(f"The changes to `{path}` were worked out from two texts.")
            merged[path][1].extend(spans)
    return {
        path: (old, apply_spans(old, checked_spans(spans, f"The changes to `{path}` overlap.")))
        for path, (old, spans) in merged.items()
    }


def _project_at(
    schema_project_path: str, base_hash: Optional[str], lsp_path: str = None,
    base_hash_optional: bool = True, need_rows: bool = True,
) -> tuple:
    """(project, the rows of its diagrams VIEW) for an edit: checked against
    base_hash, or, without one, with a snapshot of the development script as
    it is, made again where it is missing or the script was edited by hand
    since (in the rows returned; the edit's write puts it in the VIEW).

    base_hash_optional says whether the caller may leave base_hash out, which
    a stale one's refusal then suggests. Without need_rows, a call without
    base_hash returns None for the rows: the edit's write makes the snapshot
    anyway, so the binary is not run for one only to throw it away.

    Raises:
        StaleSchemaError: For a stale base_hash.
    """
    project = modeling._Project.load(schema_project_path)
    if base_hash is not None:
        try:
            return project, check_base_hash(project, base_hash)
        except StaleSchemaError as error:
            if not base_hash_optional:
                raise
            raise StaleSchemaError(
                f"{error} Or leave base_hash out to make the change against the project as it is."
            ) from error
    if not need_rows:
        return project, None
    # Made in memory only: the edit's own write makes the snapshot of the
    # script it writes, and a refused edit writes nothing
    _, rows = modeling._current_snapshot(
        project, modeling._rows(project), lsp_path, with_references=False
    )
    return project, rows


def check_edit_request(binary: str, edits: list) -> None:
    """Refuses, before anything is written, edits the binary cannot make
    and add ops that place statements themselves."""
    supported = lsp.edit_ops(binary)
    if not supported:
        raise lsp.LspError(
            f"The MariaDB SQL language server's binary `{binary}` cannot edit schemas: "
            f"it has no `{lsp.LSP_BINARY_NAME} edit` command. Update the MariaDB Shell."
        )
    unsupported = sorted({edit["op"] for edit in edits} - supported)
    if unsupported:
        raise lsp.LspError(
            f"The MariaDB SQL language server's binary `{binary}` cannot do "
            + ", ".join(f"`{op}`" for op in unsupported)
            + f" yet; it does {', '.join(sorted(supported))}. A newer MariaDB Shell may."
        )
    placement.check_request(binary, edits)


class EditPlan:
    """The changes schema edits make, worked out and not yet written.

    plan_edit makes one. spans holds the changes to the development script
    and its includes, for merged_texts to merge with other changes made
    against the same texts; finish() adds what the edits change beyond
    those spans, result() is edit_schema's answer once written.
    """

    def __init__(self, project, edits: list, answer: dict):
        self.project = project
        self.edits = edits
        self.answer = answer
        # {path: (old text, spans)}, the development script under its own
        # path, its old text the completed script
        self.spans = {}
        # {path: (old, new)} of the files only the edits write (the pending
        # update script, msm.project.json)
        self.other_texts = {}
        self.migration_file, self.kept = None, []

    def finish(self, texts: dict, outline_holds: bool) -> tuple:
        """(texts with what the edits change beyond their spans, the
        binary's outline of the files as written or None).

        Args:
            texts: merged_texts of the spans, with any others'.
            outline_holds: Whether the texts are the edits' own, so the
                binary's outline is that of the files as written.
        """
        project = self.project
        texts = dict(texts)
        outline = self.answer.get("outline") if outline_holds else None
        texts.update(self.other_texts)
        return texts, outline

    def follow_renames(self, rows) -> None:
        """Makes the diagrams follow renamed objects."""
        follow_renames(rows, self.edits)

    def result(self, rows: list, written: list) -> dict:
        return {
            "rows": rows,
            "files": written,
            "migration": self.kept,
            "migration_file": self.migration_file,
            "notes": self.answer.get("notes", []),
        }


def _key_signature(foreign_key: dict) -> tuple:
    target = foreign_key.get("references") or {}

    def lower(names) -> tuple:
        return tuple(str(name).lower() for name in names or [])

    return (str(target.get("schema") or "").lower(), str(target.get("table") or "").lower(),
            lower(foreign_key.get("columns")), lower(target.get("columns")))


def referenced_schemas_request(project, binary: str, edits: list, schema_name: str,
                               snapshot: Optional[dict] = None,
                               pending: Optional[dict] = None) -> list:
    """The edit request's `referenced_schemas` for edits of the project's
    own script: the entries of the project's dependencies, made current
    (modeling._refresh_references), as references.edit_request_entries
    gives them, where the binary takes them; [] else.

    Args:
        snapshot: The snapshot's document where the caller has it; None
            reads the snapshot file.
        pending: {lower-case schema: tables} of stored references the same
            change writes, as they will be.

    Raises:
        ValueError: For a foreign key the edits add (one the snapshot's
            table has already is kept as it is) into a schema the project
            does not refer to, and one into a schema it refers to where the
            binary cannot look its tables up.
    """
    if snapshot is None and project.snapshot_text is not None:
        try:
            snapshot = diagrams.load_snapshot(project.snapshot_text, project.snapshot_file)
        except diagrams.DamagedSnapshotError:
            # Warned about where the project's rows are read
            snapshot = None
    existing = {}
    for table in (snapshot or {}).get("tables") or []:
        if isinstance(table, dict):
            existing.setdefault(str(table.get("name")).lower(), set()).update(
                _key_signature(key) for key in table.get("foreign_keys") or []
                if isinstance(key, dict)
            )
    dependencies = references.dependencies(project.settings)
    takes = lsp.takes_referenced_schemas(binary)
    for table, key, target in references.keys_into_other_schemas(edits, schema_name):
        if _key_signature(key) in existing.get(str(table).lower(), ()):
            continue
        if not any(diagrams.same_name(dependency.schema, target) for dependency in dependencies):
            raise ValueError(
                f"{references.key_label(table, key)}, a schema the project does not refer "
                f"to: add `{target}` to the project's schemaDependencies setting (msm.import_"
                "schema_reference stores its tables from a server), then make the change."
            )
        if not takes:
            raise ValueError(
                f"{references.key_label(table, key)}, and the MariaDB SQL language server's "
                f"binary `{binary}` cannot look up the tables of another schema (lsp-server "
                f"#78). Update {lsp.LSP_BINARY_NAME}, or the MariaDB Shell, which comes with it."
            )
    if not dependencies or not takes:
        return []
    # The snapshot's entries may be behind: a reference file or a linked
    # project changed since it was made
    current = {}
    modeling._refresh_references(project, current, snapshot, binary)
    pending = pending or {}
    entries = [
        {**entry, "tables": pending[str(entry.get("name")).lower()]}
        if str(entry.get("name")).lower() in pending else entry
        for entry in current.get(diagrams.REFERENCED_SCHEMAS_MEMBER) or []
    ]
    return references.edit_request_entries(
        {diagrams.REFERENCED_SCHEMAS_MEMBER: entries}, schema_name)


def plan_edit(
    project, binary: str, edits: list, check: Callable = None, outline: dict = None,
    snapshot: Optional[dict] = None, pending: Optional[dict] = None,
) -> EditPlan:
    """Works out what edits change, writing nothing.

    Args:
        project: The project, checked against base_hash, its years moved.
        binary: The mariadb-lsp binary; check_edit_request passed the edits.
        edits: The edit_schema edits.
        check: Called with the binary's answer; refuses the edits by raising.
        outline: modeling.outline of the project, where the caller has it,
            for placing new objects.
        snapshot: The snapshot's document, where the caller has it, for
            referenced_schemas_request.
        pending: The stored references the same change writes, for
            referenced_schemas_request.
    """
    schema_project_path = project.path
    script, _ = modeling._outline_input(project)
    schema_name = management.get_effective_schema_name(project.settings)
    # msm says where each new object's statement goes, from an outline of
    # the script as sent (the years moved)
    request = {"format": lsp.EDIT_FORMAT, "schema": schema_name,
               "edits": placement.placed(project, binary, script, edits, schema_name, outline)}
    # One ALTER TABLE per table where the binary can: each one is an online
    # ALTER TABLE of its own in a deployment, maybe a table copy of its own
    if lsp.merges_alters(binary):
        request["merge_alters"] = True
    referenced = referenced_schemas_request(project, binary, edits, schema_name, snapshot,
                                            pending)
    if referenced:
        request["referenced_schemas"] = referenced
    result = lsp.edit(binary, script, project.development, request)
    if check is not None:
        check(result)

    plan = EditPlan(project, edits, result)
    section = project.sections.get(modeling.DIAGRAMS_SECTION_ID)
    for changed in result.get("files", []):
        name = changed.get("file")
        if name == "-":
            path, old = project.dev_file, project.script
        else:
            resolved = source.resolve_include_path(name, project.development)
            path = source.checked_include_path(resolved)
            old = project.read(path)[1]
        spans = edit_spans(old, changed.get("edits", []))
        if path == project.dev_file and section is not None:
            # The VIEW is msm's to write: an edit there would be lost.
            start = section["start_position"] + section["sql_start"]
            end = section["end_position"]
            if any(
                edit_start < end and edit_end > start
                for edit_start, edit_end, _ in spans
            ):
                raise ValueError(
                    "The language server's edits reach into MSM Section "
                    f"{modeling.DIAGRAMS_SECTION_ID}, which msm writes itself."
                )
        plan.spans[path] = (old, spans)

    migration = result.get("migration", [])
    if migration and management.get_last_released_version(schema_project_path) is not None:
        plan.migration_file = pending_update_path(schema_project_path, project.settings)
        old = sections_lib.read_if_exists(plan.migration_file)
        by_section, plan.kept = migration_statements(edits, migration, lsp.tags_migration(binary))
        plan.other_texts[plan.migration_file] = (
            old, pending_update_text(old, project.settings, by_section)
        )

    # A renamed table keeps its online ALTER TABLE settings, a dropped one's go
    settings_path = os.path.join(schema_project_path, "msm.project.json")
    old_settings = sections_lib.read_if_exists(settings_path)
    new_settings = online_alter_settings_text(old_settings, edits)
    if new_settings is not None:
        plan.other_texts[settings_path] = (old_settings, new_settings)
    return plan


# -----------------------------------------------------------------------------
# Adding a schema object from a template

# The kinds an object can be added of, with msm's templates: the CREATE
# statement a user would write, its names unqualified (MSM scripts name the
# schema in its USE only). string.Template placeholders: ${name} for every
# kind, ${table} for a trigger, ${schema} for any.
OBJECT_TEMPLATES = {
    "view": "CREATE VIEW `${name}` AS\nSELECT 1",
    "procedure": "CREATE PROCEDURE `${name}`()\nBEGIN\n    SELECT 1;\nEND",
    "function": "CREATE FUNCTION `${name}`()\nRETURNS INT\nDETERMINISTIC\nRETURN 1",
    "trigger": (
        "CREATE TRIGGER `${name}`\nBEFORE INSERT ON `${table}`\nFOR EACH ROW\nBEGIN\nEND"
    ),
    "event": "CREATE EVENT `${name}`\nON SCHEDULE EVERY 1 DAY\nDO\nBEGIN\nEND",
    "sequence": "CREATE SEQUENCE `${name}`\nSTART WITH 1\nINCREMENT BY 1",
}
OBJECT_PLACEHOLDERS = {
    "view": ["name", "schema"],
    "procedure": ["name", "schema"],
    "function": ["name", "schema"],
    "trigger": ["name", "table", "schema"],
    "event": ["name", "schema"],
    "sequence": ["name", "schema"],
}


def _object_type(kind: str) -> str:
    """The outline's and the edit ops' name of a kind: routine for a
    procedure or a function (outline `routines`, op `add_routine`)."""
    return "routine" if kind in ("procedure", "function") else kind


def _is_object(kind: str, name: str, item: dict) -> bool:
    """Whether an object of the outline (of the kind's `<type>s`) is the
    kind's object of that name: a routine of the kind, for a routine."""
    return diagrams.same_name(item.get("name") or "", name) and (
        _object_type(kind) != "routine" or item.get("kind") == kind
    )


def get_object_templates() -> dict:
    """msm's templates of the objects a client adds with set_schema_statements.

    Returns:
        {templates: {view, procedure, function, trigger, event, sequence:
        the CREATE statement with string.Template placeholders}, placeholders:
        {kind: the placeholders it may use}}.
    """
    return {
        "templates": dict(OBJECT_TEMPLATES),
        "placeholders": {kind: list(names) for kind, names in OBJECT_PLACEHOLDERS.items()},
    }


def object_name_problem(name, what: str = "", allow_backtick: bool = False) -> Optional[str]:
    """Why a name cannot be an object's, or None.

    Args:
        name: The name.
        what: What it names, for the message ("schema" -> "a schema name").
        allow_backtick: Whether it may hold a backtick (object_scripts
            writes names between backticks, a backtick doubled).
    """
    noun = f"{what} name" if what else "name"
    if not isinstance(name, str) or not name:
        return f"A {noun} is needed."
    if len(name) > 64 or ("`" in name and not allow_backtick):
        # Every rule named, so a name breaking several is not refused twice
        backtick = "" if allow_backtick else " no backtick,"
        return (
            f"`{name}` cannot be a {noun}: at most 64 characters,{backtick} no NUL, "
            "no space at its end."
        )
    return management.server_name_problem(name, noun)


STATEMENT_KINDS = ("table", "sequence", "view", "procedure", "function", "trigger", "event")


def _read_object(binary: str, sql, where: str, expected: dict = None) -> tuple:
    """The object one CREATE statement makes, in the outline's shape the
    edit ops take, and the schema it names: (kind, item, schema or None).
    The caller decides about a schema named (statement_changes: a stored
    reference's).

    Refused unless sql is one CREATE of a table, sequence, view, procedure,
    function, trigger or event, and, with expected {kind, name, table?,
    schema?}, of that kind and name, on that table and in that schema (none
    given: unqualified). Messages start with where.
    """
    expected = expected or {}
    kind_wanted = expected.get("kind")
    one = f"one CREATE {kind_wanted.upper()} statement" if kind_wanted else (
        "one CREATE TABLE, SEQUENCE, VIEW, PROCEDURE, FUNCTION, TRIGGER or EVENT statement"
    )
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError(f"{where} must be {one}.")
    # In a DELIMITER block of its own, so a body with ; parses; the delimiter
    # on a line of its own, so a comment ending the statement does not hide it
    sql = sql.strip().rstrip(";").rstrip()
    outlined = lsp.outline(binary, f"DELIMITER $$\n{sql}\n$$\nDELIMITER ;\n")
    errors = [note for note in outlined.get("notes", []) if note.get("kind") == "syntax-error"]
    found = [
        (item.get("kind") if member == "routines" else member[:-1], item, schema.get("name"))
        for schema in outlined.get("schemas", [])
        for member in diagrams.SCHEMA_OBJECT_KINDS
        for item in schema.get(member, [])
    ]
    if errors or len(found) != 1 or (kind_wanted and found[0][0] != kind_wanted):
        raise ValueError(f"{where} must be {one}"
                         + (f": {errors[0].get('message')}" if errors else "."))
    kind, item, qualifier = found[0][0], dict(found[0][1]), found[0][2]
    wanted_schema = expected.get("schema")
    if expected and not (
        qualifier is wanted_schema is None
        or (qualifier is not None and wanted_schema is not None
            and diagrams.same_name(qualifier, wanted_schema))
    ):
        raise ValueError(
            f"{where} "
            + (f"creates an object of the schema `{qualifier}`" if qualifier
               else "names no schema")
            + ", while its expect entry names "
            + (f"the schema `{wanted_schema}`." if wanted_schema else "no schema.")
            + " A statement names the project's own objects unqualified, and qualifies "
            "those of a stored reference with its schema."
        )
    name = expected.get("name")
    if name is not None and not diagrams.same_name(item.get("name") or "", name):
        raise ValueError(f"{where} creates `{item.get('name')}`, not `{name}`.")
    table = expected.get("table")
    if kind == "trigger" and table is not None and not diagrams.same_name(
        item.get("table") or "", table
    ):
        raise ValueError(f"{where} is on `{item.get('table')}`, not on `{table}`.")
    return kind, item, qualifier


def _snapshot_object(snapshot: dict, kind: str, name: str) -> Optional[dict]:
    """The snapshot's object of that kind and name, or None."""
    return next(
        (item for item in snapshot.get(_object_type(kind) + "s", [])
         if _is_object(kind, name, item)),
        None,
    )


def object_file(development: str, snapshot: dict, item: dict) -> Optional[str]:
    """The file a snapshot's object is written in; None where the snapshot
    names none."""
    # The snapshot's files are relative to the development folder; an
    # object's source n is files[n + 1], one without it is in files[0]
    files = snapshot.get("files", [])
    source = item.get("source")
    relative = files[source + 1] if isinstance(source, int) else (files[0] if files else None)
    return os.path.normpath(os.path.join(development, relative)) if relative is not None else None


def _object_place(development: str, snapshot: dict, kind: str, name: str) -> tuple:
    """(file, line (1-based)) where the snapshot's object starts; Nones
    where it has none."""
    item = _snapshot_object(snapshot, kind, name)
    if item is None or "range" not in item:
        return None, None
    return object_file(development, snapshot, item), item["range"]["start"]["line"] + 1


def _check_kind_and_name(kind, name, kinds) -> None:
    """Refuses a kind not among kinds, and a name no object can have."""
    if kind not in kinds:
        raise ValueError(f"Unknown kind `{kind}`; the kinds are {', '.join(kinds)}.")
    problem = object_name_problem(name)
    if problem:
        raise ValueError(problem)


def _check_expect(expect, count: int) -> list:
    """expect as a list of {kind, name, table?} dicts, one per statement, or Nones."""
    if expect is None:
        return [None] * count
    if not isinstance(expect, list) or len(expect) != count:
        raise ValueError("expect has to hold one {kind, name, table?} per statement.")
    checked = []
    for index, wanted in enumerate(expect):
        if wanted is None:
            checked.append(None)
            continue
        if not hasattr(wanted, "keys") or wanted.get("kind") not in STATEMENT_KINDS:
            raise ValueError(
                f"expect {index + 1} has to name its kind: one of {', '.join(STATEMENT_KINDS)}."
            )
        problem = object_name_problem(wanted.get("name"))
        if problem:
            raise ValueError(f"expect {index + 1}: {problem}")
        schema = wanted.get("schema")
        if schema is not None and not isinstance(schema, str):
            raise ValueError(f"expect {index + 1}: schema has to be a schema name.")
        checked.append(dict(wanted))
    return checked


def require_object_lsp(lsp_path: str = None) -> str:
    """The binary, where it takes the outline's objects back (lsp-server #48)."""
    binary = lsp.require_lsp(lsp_path)
    if not lsp.edits_take_outline_objects(binary):
        raise lsp.LspError(
            f"The MariaDB SQL language server's binary `{binary}` cannot take schema objects "
            "back as its outline writes them (lsp-server #48). Update "
            f"{lsp.LSP_BINARY_NAME}, or the MariaDB Shell, which comes with it."
        )
    return binary


def read_schema_statements(binary: str, statements: list, expect: list, where: Callable) -> list:
    """The (kind, item, schema or None) each CREATE statement makes,
    refused as _read_object refuses; two of one object are refused too.

    Args:
        expect: _check_expect's list, one per statement.
        where: Gives "Statement n" for an index into statements.
    """
    read = [
        _read_object(binary, sql, where(index), wanted)
        for index, (sql, wanted) in enumerate(zip(statements, expect))
    ]
    keys = [(kind, (item.get("name") or "").lower(), (schema or "").lower())
            for kind, item, schema in read]
    if len(set(keys)) != len(keys):
        raise ValueError("Two statements create the same object: pass one statement each.")
    return read


def schema_statement_edits(
    binary: str, read: list, snapshot: dict, renames: dict, where: Callable,
    reference: Optional[str] = None,
) -> tuple:
    """(edits, entries, replaced_tables) for read CREATE statements: add_*
    for an object the snapshot lacks, replace_* for one it has; entries
    [{kind, name, replaced, changed}] in the statements' order;
    replaced_tables the lower-case names of the tables replaced, for
    check_table_maps.

    With reference (a schema's name), the snapshot is a stored reference's
    objects (reference_editing).

    Raises:
        ValueError: For a sequence the project has, and a table it has
            where the binary cannot replace one.
    """
    can_replace_table = "replace_table" in lsp.edit_ops(binary)
    edits, entries, replaced_tables = [], [], set()
    for index, (kind, item) in enumerate(read):
        name = item.get("name")
        existing = _snapshot_object(snapshot, kind, name)
        object_type = _object_type(kind)
        # A replace never renames, not even the case: the project's spelling stays
        entry = {"kind": kind, "name": existing["name"] if existing else name,
                 "replaced": existing is not None, "changed": True}
        entries.append(entry)
        if existing is not None and kind == "table" and not can_replace_table:
            holder = (f"the stored reference of `{reference}`" if reference is not None
                      else "the project")
            raise ValueError(
                f"{where(index)}: {holder} has the table `{name}` already, and the "
                f"MariaDB SQL language server's binary `{binary}` cannot change a table "
                "to a new definition (lsp-server #55). Update "
                f"{lsp.LSP_BINARY_NAME}, or the MariaDB Shell, which comes with it."
            )
        if existing is not None and kind == "sequence" and reference is not None:
            raise ValueError(
                f"{where(index)}: the stored reference of `{reference}` has the sequence "
                f"`{name}` already, and msm does not replace a sequence: drop it with a DROP "
                "SEQUENCE statement, then add the new definition in a call of its own."
            )
        if existing is not None and kind == "sequence":
            raise ValueError(
                f"{where(index)}: the project has the {kind} `{name}` already, and msm "
                f"does not replace a {kind}: drop it with a DROP {kind.upper()} statement, "
                "then add the new definition in a call of its own; once released, a "
                "deployed server then starts it "
                "again from its START value. To keep its current value, change it in "
                "Section 140 and add an ALTER SEQUENCE to the update script."
            )
        # Sent as the outline has it; a replace keeps the script's spelling
        op = "replace" if existing is not None else "add"
        edit = {"op": f"{op}_{object_type}", object_type: item}
        if op == "replace" and kind == "table":
            key = existing["name"].lower()
            replaced_tables.add(key)
            if renames.get(key):
                edit["renames"] = {"columns": dict(renames[key])}
        edits.append(edit)
    return edits, entries, replaced_tables


def drop_edits(objects: Optional[dict], drops: list) -> tuple:
    """([made], [edit]) of schema drops [{kind, name, if_exists?}]: a drop
    IF EXISTS of an object objects (a snapshot, or a stored reference's
    objects) lack is left out (made False), the others are drop_* edits."""
    made = [
        not drop.get("if_exists")
        or _snapshot_object(objects or {}, drop["kind"], drop["name"]) is not None
        for drop in drops
    ]
    return made, [schema_drop_edit(drop["kind"], drop["name"])
                  for drop, keep in zip(drops, made) if keep]


def check_table_maps(renames: dict, dropped_columns: dict, replaced_tables: set) -> None:
    """Refuses renames or dropped_columns for a table no statement replaces."""
    for map_name, given in (("renames", renames), ("dropped_columns", dropped_columns)):
        for table in given.keys() - replaced_tables:
            raise ValueError(
                f"{map_name} names the table `{table}`, which no statement replaces: "
                "it is for a table the project has, given with its new definition."
            )


def refusing_unconfirmed_drops(dropped_columns: dict) -> Callable:
    """The check of the binary's answer that refuses a possible rename
    neither renames nor dropped_columns settles."""

    def refuse(result):
        unconfirmed = [
            note for note in result.get("notes", [])
            if note.get("kind") == "possible-rename"
            and not _confirmed_drop(dropped_columns, note)
        ]
        if unconfirmed:
            raise ValueError(
                "The statements were not written: "
                + "; ".join(_possible_rename_problem(note) for note in unconfirmed)
                + ". For a rename, pass renames {table: {old: new}}; to drop the column "
                "and its data, pass dropped_columns {table: [column]}."
            )

    return refuse


def schema_drop_edit(kind: str, name: str) -> dict:
    """The edit_schema drop_* edit of an object."""
    _check_kind_and_name(kind, name, STATEMENT_KINDS)
    object_type = _object_type(kind)
    edit = {"op": f"drop_{object_type}", object_type: name}
    if object_type == "routine":
        edit["kind"] = kind
    return edit


def _check_table_map(value, name: str, entry_type: type) -> dict:
    """renames ({table: {old: new}}) or dropped_columns ({table: [column]})
    by the table's name in lower case; {} where left out."""
    if value is None:
        return {}

    def valid(entry) -> bool:
        if entry_type is list:
            return isinstance(entry, list) and all(isinstance(column, str) for column in entry)
        return isinstance(entry, dict) and all(
            isinstance(old, str) and isinstance(new, str) for old, new in entry.items()
        )

    if not isinstance(value, dict) or not all(
        isinstance(table, str) and valid(entry) for table, entry in value.items()
    ):
        shape = "{table: [column]}" if entry_type is list else "{table: {old column: new column}}"
        raise ValueError(f"{name} has to be {shape}.")
    checked = {table.lower(): entry for table, entry in value.items()}
    if len(checked) != len(value):
        raise ValueError(f"{name} names a table twice.")
    return checked


def _confirmed_drop(dropped_columns: dict, note: dict) -> bool:
    """Whether dropped_columns confirms the drop a possible-rename note is about."""
    columns = dropped_columns.get((note.get("table") or "").lower(), [])
    return (note.get("column") or "").lower() in {column.lower() for column in columns}


def _possible_rename_problem(note: dict) -> str:
    table, column, new_name = note.get("table"), note.get("column"), note.get("new_name")
    if not (table and column and new_name):
        # A binary whose note names no columns: its own words
        return note.get("message") or "a dropped column looks renamed"
    return (f"the column `{table}`.`{column}` is dropped and `{new_name}` added with its "
            "definition, which looks like a rename")


def _renumbered(result: dict, order: list) -> dict:
    """edit_schema's result for edits sent in that order (order[sent] =
    the index given), its notes' edit indexes the given ones."""
    notes = [
        {**note, "edit": order[note["edit"]]} if isinstance(note.get("edit"), int) else note
        for note in result.get("notes", [])
    ]
    return {**result, "notes": notes}
