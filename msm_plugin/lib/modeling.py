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

"""The schema diagrams of a project: MSM Section 160 of its development
script, and its schema snapshot.

The section holds the diagrams VIEW (see lib/diagrams.py), inline or, once it
is larger than the project's maxInlineSectionSize, in a breakout file that a
SOURCE directive includes. Both stay supported: a project may keep its whole
script in one file.

The development snapshot (msm-schema/1) is the file
development/schema_definition.json; the VIEW's first row is its catalog
(msm-catalog/1). In memory both are one list of rows, as the VIEW held them
before the snapshot moved out: the snapshot's row first, then the
diagrams' (_rows); _write puts each where it belongs. A VIEW written before
holds the snapshot itself, which is read as the snapshot until the next
write moves it into the file.
"""

import contextlib
import contextvars
import os
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional

from msm_plugin.lib import diagram_edits, diagrams, layout, lsp, management, script_format, source
from msm_plugin.lib import references
from msm_plugin.lib import sections as sections_lib
from msm_plugin.lib import workbench
from msm_plugin.lib.project_changes import changes_project

DIAGRAMS_SECTION_ID = "160"
BREAKOUT_FILE_NAME = "160_schema_diagrams.sql"
BREAKOUT_FILE = f"./{sections_lib.BREAKOUT_FOLDER}/{BREAKOUT_FILE_NAME}"
# The development snapshot's file, in development/
SNAPSHOT_FILE_NAME = "schema_definition.json"

# Every file of a SOURCE directive is read through source.read_include, so a
# caller that has to check them sets source.checked_includes() around the call.

# The warnings of the call collected_warnings() runs, None outside of one.
_warnings = contextvars.ContextVar("msm_modeling_warnings", default=None)


@contextlib.contextmanager
def collected_warnings():
    """Collects what msm warns about on its way: a snapshot file that was
    damaged, or made again. A collection inside another one adds to it.

    Yields:
        The list of warnings, filled as the call runs.
    """
    outer = _warnings.get()
    if outer is not None:
        yield outer
        return
    token = _warnings.set([])
    try:
        yield _warnings.get()
    finally:
        _warnings.reset(token)


def _warn(message: str) -> None:
    """Adds a warning to the collection, once; outside of one it goes."""
    collected = _warnings.get()
    if collected is not None and message not in collected:
        collected.append(message)


def _section_directive(sql_content: str) -> Optional[tuple]:
    """The (path, start, end) of the one SOURCE directive of a section body, or None."""
    found = source.directive_slices(sql_content)
    if not found:
        return None
    if len(found) > 1:
        raise ValueError(
            f"MSM Section {DIAGRAMS_SECTION_ID} may include one file only, it has "
            f"{len(found)} SOURCE directives."
        )
    return found[0][1:]


@dataclass
class _Project:
    """A project's settings and development script, read once per operation.

    Attributes:
        path: The project folder.
        settings: Its msm.project.json.
        dev_file: The development script's path.
        script: The script's text as read.
        sections: Its MSM sections.
        files: The text of every file a SOURCE directive was read from, by
            the path read, so a file is read once.
        snapshot_text: The snapshot file's text as read; None where there
            is none.
    """

    path: str
    settings: dict
    dev_file: str
    script: str
    sections: dict
    files: dict = field(default_factory=dict)
    snapshot_text: Optional[str] = None

    @classmethod
    def load(cls, schema_project_path: str) -> "_Project":
        settings = management.get_project_settings(schema_project_path)
        dev_file = os.path.join(
            schema_project_path, "development", f"{settings.get('schemaFileName')}_next.sql"
        )
        if not os.path.exists(dev_file):
            raise ValueError(
                f"The MSM project folder does not contain a schema development file `{dev_file}`."
            )
        with open(dev_file, "r", encoding="utf-8") as f:
            script = f.read()
        # Every template section the script lacks is added here, so that the
        # snapshot's hash, the outline's positions and what _write writes
        # are all of the same, complete script.
        script, sections, _ = sections_lib.complete_script(schema_project_path, script, settings)
        project = cls(schema_project_path, settings, dev_file, script, sections)
        project.snapshot_text = sections_lib.read_if_exists(project.snapshot_file)
        return project

    @property
    def development(self) -> str:
        return os.path.dirname(self.dev_file)

    @property
    def snapshot_file(self) -> str:
        """The development snapshot's file."""
        return os.path.join(self.development, SNAPSHOT_FILE_NAME)

    def read(self, path: str) -> tuple:
        """Reads a SOURCE directive's file, as source.read_include does, once."""
        read_path, content = self.files.get(path) or source.read_include(path)
        self.files[path] = (read_path, content)
        return read_path, content


def view_rows(sections: dict, folder: str, skip_formats=(), read=source.read_include) -> list:
    """The rows of the diagrams VIEW, as Section 160 of a script (its
    get_script_sections) has them, its SOURCE directives read from folder,
    without those of skip_formats."""
    section = sections.get(DIAGRAMS_SECTION_ID)
    if section is None:
        return []
    content = section["sql_content"]
    if source.contains_source_directive(content):
        content = source.expand_source_directives(content, folder, read=read)[0]
    return diagrams.parse_view_sql(content, skip_formats)


def _view_rows(project: _Project, skip_formats=()) -> list:
    """The rows of the project's diagrams VIEW, without those of skip_formats."""
    return view_rows(project.sections, project.development, skip_formats, project.read)


def _view_own_rows(rows: list) -> list:
    """The rows but the snapshot's and its catalog's: the diagrams'."""
    return [
        row for row in rows
        if row["format"] not in (diagrams.SCHEMA_FORMAT, diagrams.CATALOG_FORMAT)
    ]


def _rows(project: _Project) -> list:
    """The project's rows: the development snapshot's first, where it has
    one, then the diagrams VIEW's own, its catalog left out.

    The snapshot is the file's; without the file, that of a VIEW written
    before the snapshot moved out of it (taken as is, and moved into the
    file by the next _write). A damaged file counts as none, with a
    warning: the next _write makes the snapshot again.

    Raises:
        ValueError: For a snapshot file of another msm-schema version.
    """
    document = None
    if project.snapshot_text is not None:
        try:
            document = diagrams.load_snapshot(project.snapshot_text, project.snapshot_file)
        except diagrams.DamagedSnapshotError as e:
            _warn(
                f"{e} msm ignores it and makes it again from the development script "
                "with the next change (or msm.updateSchemaDefinition)."
            )
    if document is None:
        rows = _view_rows(project, (diagrams.CATALOG_FORMAT,))
        snapshot = _schema_row(rows)
    else:
        rows = _view_rows(project, (diagrams.CATALOG_FORMAT, diagrams.SCHEMA_FORMAT))
        snapshot = diagrams.schema_row(document)
    return ([snapshot] if snapshot is not None else []) + _view_own_rows(rows)


def read_diagram_rows(schema_project_path: str) -> list:
    """Returns the project's rows: the development snapshot's (msm-schema/1)
    first, where it has one, then the diagrams', see _rows().

    Returns:
        The rows, each {name, format, document}.
    """
    return _rows(_Project.load(schema_project_path))


def _plan_write(project: _Project, rows: list) -> tuple:
    """Works out what _write writes into Section 160, writing nothing.

    Args:
        project: The project, as it is on disk.
        rows: The rows of the diagrams VIEW, as it holds them.

    Returns:
        (breakout, sections): the VIEW's breakout file as (path, text, old
        text), or None where the section stays inline; and the script's
        sections with Section 160's new body (project.sections unchanged).
    """
    section = dict(project.sections[DIAGRAMS_SECTION_ID])
    view_sql = diagrams.render_view_sql(rows)
    breakout = None

    included = _section_directive(section["sql_content"])
    moves_out = included is None and len(view_sql) > sections_lib.get_max_inline_section_size(
        project.settings
    )
    if included is None and moves_out:
        header = sections_lib.breakout_header(
            project.settings, DIAGRAMS_SECTION_ID, "Schema Diagrams, written by msm"
        )
        included = (BREAKOUT_FILE, sections_lib.header_end(header), "")
        before, after = header, ""
        body = sections_lib.include_directive(BREAKOUT_FILE_NAME, header)
    elif included is not None:
        before = after = ""
        body = None
    else:
        body = view_sql

    if included is not None:
        path = source.checked_include_path(
            source.resolve_include_path(included[0], project.development)
        )
        try:
            old = project.read(path)[1]
        except ValueError:
            old = None
        if body is None:
            # The parts of the file outside the directive's slice stay.
            current = old or ""
            start = source.get_source_slice_offset(current, included[1], False) or 0
            end = source.get_source_slice_offset(current, included[2], True)
            before, after = current[:start], "" if end is None else current[end:]
        text = before + view_sql + "\n" + after
        # A bound that does not move with the VIEW (an end line or offset
        # counted from the start, a start past the file's end) would select
        # part of it only.
        if source.get_source_slice(text, included[1], included[2]).strip("\n") != view_sql:
            raise ValueError(
                f"The SOURCE directive of MSM Section {DIAGRAMS_SECTION_ID} selects "
                f"[{included[1]}:{included[2]}] of `{included[0]}`, which would not hold "
                "the whole diagrams VIEW once written. Leave the end bound out (or count "
                "it from the end of the file) and make sure the file exists."
            )
        breakout = (path, text, old)

    if body is not None:
        sections_lib.set_section_body(section, body)
    sections = dict(project.sections)
    sections[DIAGRAMS_SECTION_ID] = section
    return breakout, sections


def _is_position(value) -> bool:
    """Whether a value is a position ({line, character}) of the snapshot."""
    return (
        isinstance(value, dict) and len(value) == 2
        # type() rather than isinstance(): a bool is an int too
        and type(value.get("line")) is int and type(value.get("character")) is int
    )


def _shift_script_lines(node, first_line: int, delta: int, in_script: bool = True) -> None:
    """Moves the positions in the development script on or after first_line
    by delta lines; positions in included files (of an object or note with a
    `source`) stay."""
    if isinstance(node, dict):
        if "range" in node or isinstance(node.get("source"), int):
            # An object (or a note) and its members each carry their own
            # `source`: one without it is in the script.
            in_script = not isinstance(node.get("source"), int)
        if _is_position(node):
            if in_script and node["line"] >= first_line:
                node["line"] += delta
            return
        for value in node.values():
            _shift_script_lines(value, first_line, delta, in_script)
    elif isinstance(node, list):
        for value in node:
            _shift_script_lines(value, first_line, delta, in_script)


def _write(project: _Project, rows: list) -> list:
    """Writes the project's rows: the snapshot's into its file, its catalog
    and the diagrams into the VIEW of Section 160.

    A section that includes a file keeps doing so: the file's part the
    directive selects is replaced, its header and footer stay. An inline
    section stays inline while the VIEW fits maxInlineSectionSize; a larger
    one moves into the breakout file sections/160_schema_diagrams.sql. A file
    that would not change is not written. Rows without the snapshot's (its
    file missing or damaged) get it made first, see _snapshot_for_write().

    The snapshot's positions are those of the script as it is: where the
    section's new body has another number of lines (an inline VIEW that
    grew, or one moved into the breakout file), the positions after it are
    moved with it, so they are those of the script as written; the snapshot
    in rows is changed in place.

    Returns:
        The files written.
    """
    old_lines = project.script.count("\n")
    first_line = project.script.count(
        "\n", 0, project.sections[DIAGRAMS_SECTION_ID]["end_position"]
    )
    schema = _schema_row(rows)
    catalog = None
    if schema is None:
        schema, rows, catalog = _snapshot_for_write(project, rows)
    view_rows = _view_own_rows(rows)
    if schema is not None:
        view_rows.insert(0, diagrams.catalog_row(schema["document"]))
    elif catalog is not None:
        view_rows.insert(0, catalog)

    breakout, sections = _plan_write(project, view_rows)
    script = script_format.join_sections(sections)
    delta = script.count("\n") - old_lines
    if delta and schema is not None:
        # In place, so the caller's snapshot is the one written. The catalog
        # has no positions, so the VIEW is the same either way. The
        # referenced schemas' positions are in their own files.
        for key, value in schema["document"].items():
            if key != diagrams.REFERENCED_SCHEMAS_MEMBER:
                _shift_script_lines(value, first_line, delta)

    # The snapshot's file first: a VIEW written before the snapshot moved out
    # loses it with the script's write, so the file has to hold it by then,
    # for a reader in between and where a later write fails.
    snapshot_written = False
    if schema is not None:
        text = diagrams.dump_snapshot(schema["document"])
        if sections_lib.write_if_changed(project.snapshot_file, text, project.snapshot_text):
            snapshot_written = True
            project.snapshot_text = text

    # The breakout file before the script that includes it
    written = []
    if breakout is not None:
        path, text, old = breakout
        if sections_lib.write_if_changed(path, text, old):
            written.append(path)
            project.files[path] = (path, text)
    if script != project.script:
        management.write_sections_to_file(project.dev_file, sections, overwrite_existing=True)
        written.insert(0, project.dev_file)
        project.script, project.sections = script, management.get_script_sections(script)
    if snapshot_written:
        written.append(project.snapshot_file)
    return written


def _snapshot_for_write(project: _Project, rows: list) -> tuple:
    """For a write of rows without a snapshot (its file missing or damaged):
    the snapshot made from the development script, so the VIEW keeps a
    catalog. Where it cannot be made (no mariadb-lsp binary, a statement it
    cannot read), the VIEW's catalog stays as it is, with a warning.

    Returns:
        (the snapshot's row or None, the rows, the catalog row to keep or None).
    """
    try:
        _, rows, _ = _replace_snapshot(project, rows)
    except ValueError as e:
        _warn(
            f"The project has no schema snapshot and it could not be made: {e} The "
            "diagrams VIEW keeps its catalog as it was; make the snapshot with "
            "msm.updateSchemaDefinition."
        )
        catalog = next(
            (row for row in _view_rows(project) if row["format"] == diagrams.CATALOG_FORMAT),
            None,
        )
        return None, rows, catalog
    _warn(
        f"The project had no schema snapshot, so `{project.snapshot_file}` was made "
        "from the development script."
    )
    return _schema_row(rows), rows, None


def _write_targets(project: _Project) -> list:
    """The files _write may write: the script, the VIEW's breakout file and
    the snapshot's file."""
    return [
        project.dev_file,
        source.resolve_include_path(BREAKOUT_FILE, project.development),
        project.snapshot_file,
    ]


@changes_project
def write_diagram_rows(schema_project_path: str, rows: list) -> list:
    """Writes the rows of the project's diagrams VIEW into Section 160, see _write().

    Returns:
        The files written.
    """
    return _write(_Project.load(schema_project_path), rows)


def _outline_input(project: _Project) -> tuple:
    """The development script as the language server reads it for the snapshot.

    The snapshot must not describe the VIEW that holds it, so Section 160 is
    left out: blanked for the outline, its lines kept so that positions stay
    those of the file, and removed for the hash with its banner and the line
    break joining it to the next section, which then does not change when
    only the diagrams do, nor when msm adds the section to an older script.

    Returns:
        The script for the outline and the script for the hash.
    """
    script = hashed = project.script
    section = project.sections.get(DIAGRAMS_SECTION_ID)
    if section is not None:
        hashed = script[: section["start_position"]] + script[section["end_position"] + 1 :]
    return blank_diagrams_section(script, project.sections), hashed


def blank_diagrams_section(script: str, sections: dict) -> str:
    """A script with the SQL of its Section 160 blanked, its lines kept so
    that positions stay those of the file: the script as the snapshot (or a
    release's catalog) reads it.

    Args:
        script: The script.
        sections: Its sections, as script_format.get_script_sections gives them.
    """
    section = sections.get(DIAGRAMS_SECTION_ID)
    if section is None:
        return script
    start = section["start_position"] + section["sql_start"]
    end = section["end_position"]
    return script[:start] + "\n" * script.count("\n", start, end) + script[end:]


def _outline_files(project: _Project, outline: dict) -> list:
    """The names of the script and of each of the outline's includes,
    relative to development/ (the snapshot's `files`)."""
    return [os.path.basename(project.dev_file)] + [
        os.path.relpath(include["file"], project.development).replace(os.sep, "/")
        for include in outline.get("includes", [])
    ]


def check_banners(project: _Project, binary: str) -> None:
    """Refuses the project's development script where mariadb-lsp reads its
    banners differently from msm (sections.check_banners), outlined as the
    snapshot is (Section 160 blanked)."""
    script, _ = _outline_input(project)
    # Every include is checked before the binary reads it, as for the
    # snapshot; one that is refused or missing leaves msm's reading taken
    # (the snapshot refuses it).
    try:
        source.expand_source_directives(script, project.development, read=project.read)
    except (OSError, ValueError):
        return
    try:
        outlined = lsp.outline(binary, script, project.development)
    except lsp.LspError:
        # A binary that does not answer is as none: msm's reading is taken
        return
    sections_lib.check_banners(script, _outline_files(project, outlined), outlined, read=project.read)


def outline(project: _Project, binary: str) -> dict:
    """The binary's outline of the project's script, as the snapshot is made
    from it (Section 160 blanked)."""
    script, _ = _outline_input(project)
    return lsp.outline(binary, script, project.development)


def _source_hash(project: _Project, hashed: str) -> str:
    """The hash of the script without Section 160, its SOURCE files expanded."""
    expanded = source.expand_source_directives(hashed, project.development, read=project.read)[0]
    return diagrams.source_hash(expanded)


def _build_schema_definition(
    project: _Project, lsp_path: str = None, outline: dict = None
) -> dict:
    """Makes the msm-schema/1 snapshot of the project's development script.

    Args:
        project: The project, as it is on disk.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.
        outline: The binary's outline of the script as _outline_input()
            gives it, where the caller has one already (``mariadb-lsp edit``
            returns the outline of the texts it edited); without one the
            binary is run.

    Raises:
        ValueError: Without the binary, for an include that is refused, or
            when a statement could not be read: the snapshot would miss what
            it defines.
    """
    script, hashed = _outline_input(project)
    script_name = os.path.basename(project.dev_file)

    # Expanded first, so every include is checked before the binary reads it.
    hash_value = _source_hash(project, hashed)

    binary = lsp.find_lsp(lsp_path) if outline else lsp.require_lsp(lsp_path)
    if not outline:
        outline = lsp.outline(binary, script, project.development)
    files = _outline_files(project, outline)
    diagrams.refuse_unread(
        outline, script_name, ", so the schema snapshot would miss what they define"
    )
    # After the notes, which name a statement left open better; before
    # anything is written: a banner only one reader sees would split the
    # release differently from what the snapshot describes.
    sections_lib.check_banners(script, files, outline, read=project.read)

    schema_name = management.get_effective_schema_name(project.settings)
    document = diagrams.schema_document_from_outline(outline, schema_name, files, hash_value)
    # Whether its REST part tells what Section 180 creates (rest_objects)
    document[diagrams.REST_OUTLINE_MEMBER] = binary is not None and lsp.outlines_rest(binary)
    return document


def build_schema_definition(schema_project_path: str, lsp_path: str = None) -> dict:
    """Makes the msm-schema/1 snapshot of the project's development script,
    with its referenced schemas.

    Args:
        schema_project_path: The project folder.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.

    Returns:
        The snapshot document.
    """
    project = _Project.load(schema_project_path)
    document = _build_schema_definition(project, lsp_path)
    _refresh_references(project, document, None, lsp_path)
    return document


# -----------------------------------------------------------------------------
# The referenced schemas (lib/references.py)


def _reference_entry(
    dependency: references.Dependency, document: dict = None, error: str = None
) -> dict:
    """A referenced schema as the snapshot keeps it.

    Args:
        dependency: The schema's dependency.
        document: The snapshot (or one made alike) to take the objects from,
            with its `files` (a stored reference's file relative to the
            development folder, a linked project's files relative to ITS
            development folder) and `source_hash` (see _ReferenceSource);
            None for a stored reference without its file.
        error: Why the objects could not be read.
    """
    document = document or {}
    entry = {"name": dependency.schema, "origin": dependency.origin}
    if dependency.project is not None:
        entry["project"] = dependency.project
    entry["source_hash"] = document.get("source_hash")
    entry["files"] = document.get("files", [])
    entry["options"] = document.get("options", {})
    for kind in diagrams.SCHEMA_OBJECT_KINDS:
        entry[kind] = document.get(kind, [])
    if error is not None:
        entry["error"] = error
    return entry


@dataclass
class _ReferenceSource:
    """What a referenced schema is read from, read once per call.

    Attributes:
        hash: The source_hash its entry has when current: of a stored
            reference's file (None without one), of a linked project's
            development script (_current_hash).
        path: A stored reference's file.
        text: Its text; None where there is none.
        linked: A linked project, loaded.
    """

    hash: Optional[str]
    path: Optional[str] = None
    text: Optional[str] = None
    linked: Optional[_Project] = None

    @classmethod
    def read(cls, project: _Project, dependency: references.Dependency) -> "_ReferenceSource":
        """Reads the dependency's file or project.

        Raises:
            ValueError, OSError: Where it cannot be read: a folder that is
                no MSM project, the project itself, one the caller may not
                read (source.checked_include_path).
        """
        if dependency.project is None:
            path = source.checked_include_path(
                references.reference_file(project.development, dependency.schema)
            )
            text = sections_lib.read_if_exists(path)
            return cls(None if text is None else diagrams.source_hash(text), path, text)
        path = references.linked_project_path(project.path, dependency)
        if os.path.realpath(path) == os.path.realpath(project.path):
            raise ValueError(f"`{dependency.project}` is the project itself.")
        path = source.checked_include_path(path)
        # Every file load() opens itself is checked as an include is: a link
        # in an allowed folder may lead to one the caller may not read. The
        # settings first; the script's name is in them, so it is checked
        # after load(), before anything read from it is used.
        source.checked_include_path(os.path.join(path, "msm.project.json"))
        linked = _Project.load(path)
        source.checked_include_path(linked.dev_file)
        if linked.snapshot_text is not None:
            source.checked_include_path(linked.snapshot_file)
        return cls(_current_hash(linked), linked=linked)


def _same_dependency(entry, dependency: references.Dependency) -> bool:
    """Whether a snapshot's entry is of the dependency, as it is now."""
    return (
        isinstance(entry, dict) and diagrams.same_name(entry.get("name"), dependency.schema)
        and entry.get("origin") == dependency.origin
        and entry.get("project") == dependency.project
    )


def _entry_is_current(entry, dependency: references.Dependency, source_hash) -> bool:
    """Whether a snapshot's entry was made from the dependency as it is now
    (source_hash, see _ReferenceSource); never one that could not be read
    (`error`), so it is tried again."""
    return (
        _same_dependency(entry, dependency) and "error" not in entry
        and entry.get("source_hash") == source_hash
    )


def _stored_reference(
    dependency: references.Dependency, read: _ReferenceSource, lsp_path: str = None
) -> dict:
    """The entry of a stored reference, outlined from its file.

    Raises:
        ValueError: Without the binary, for a file with a SOURCE directive
            or a statement the binary could not read.
    """
    if read.text is None:
        return _reference_entry(dependency)
    member = references.reference_file_member(dependency.schema)
    references.refuse_source_directive(read.text, member)
    binary = lsp.require_lsp(lsp_path)
    outlined = lsp.outline(binary, read.text, os.path.dirname(read.path))
    diagrams.refuse_unread(outlined, member)
    others = sorted(
        schema["name"] for schema in outlined.get("schemas", [])
        if schema.get("name") is not None
        and not diagrams.same_name(schema["name"], dependency.schema)
        and any(schema.get(kind) for kind in diagrams.SCHEMA_OBJECT_KINDS)
    )
    if others:
        _warn(
            f"`{member}` holds the objects of `{dependency.schema}` only; those of "
            f"{', '.join(f'`{name}`' for name in others)} are left out."
        )
    return _reference_entry(dependency, diagrams.schema_document_from_outline(
        outlined, dependency.schema, [member], read.hash
    ))


def _linked_reference(
    dependency: references.Dependency, read: _ReferenceSource, lsp_path: str = None
) -> dict:
    """The entry of a linked project: its development state, from its
    snapshot file where that is current, else outlined in memory (the linked
    project is never written)."""
    linked = read.linked
    name = management.get_effective_schema_name(linked.settings)
    if not diagrams.same_name(name, dependency.schema):
        _warn(
            f"The project `{dependency.project}`, linked for the schema "
            f"`{dependency.schema}`, is of the schema `{name}`."
        )
    document = None
    if linked.snapshot_text is not None:
        try:
            document = diagrams.load_snapshot(linked.snapshot_text, linked.snapshot_file)
        except ValueError:
            # Damaged, or of another msm-schema version: outlined instead
            pass
    if document is None or document.get("source_hash") != read.hash:
        document = _build_schema_definition(linked, lsp_path)
    return _reference_entry(dependency, document)


def read_referenced_schema(
    project: _Project, dependency: references.Dependency, previous, lsp_path: str = None
) -> dict:
    """A referenced schema's entry: previous where it is current, else read
    again from its file or linked project.

    Raises:
        ValueError, OSError: Where it cannot be read.
    """
    read = _ReferenceSource.read(project, dependency)
    if _entry_is_current(previous, dependency, read.hash):
        return previous
    make = _stored_reference if dependency.project is None else _linked_reference
    return make(dependency, read, lsp_path)


def _referenced_schema(
    project: _Project, dependency: references.Dependency, previous, lsp_path: str = None
) -> dict:
    """A referenced schema's entry: previous where it is current, else read
    again. One that cannot be read keeps the objects previous had, marked
    with `error` and a warning, so a missing binary or a project moved away
    takes nothing from the diagrams."""
    try:
        return read_referenced_schema(project, dependency, previous, lsp_path)
    except (ValueError, OSError) as e:
        _warn(f"The referenced schema `{dependency.schema}` could not be read: {e}")
        if _same_dependency(previous, dependency):
            entry = {key: value for key, value in previous.items() if key != "error"}
            entry["error"] = str(e)
            return entry
        return _reference_entry(dependency, error=str(e))


def _refresh_references(
    project: _Project, document: dict, previous: Optional[dict], lsp_path: str = None
) -> bool:
    """Puts the entries of the project's referenced schemas into a snapshot,
    in the order of schemaDependencies; a project without dependencies keeps
    its snapshot without the member.

    Args:
        project: The project.
        document: The snapshot to put them in.
        previous: The snapshot made before (document itself, or None), whose
            entries are kept where they are current; None reads every one.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.

    Returns:
        Whether the snapshot's entries changed.
    """
    entries = diagrams.referenced_entries(previous or {})
    new = [
        _referenced_schema(project, dependency, entries.get(dependency.schema.lower()), lsp_path)
        for dependency in references.dependencies(project.settings)
    ]
    current = document.get(diagrams.REFERENCED_SCHEMAS_MEMBER) or []
    changed = len(new) != len(current) or any(a is not b for a, b in zip(new, current))
    if new:
        document[diagrams.REFERENCED_SCHEMAS_MEMBER] = new
    else:
        document.pop(diagrams.REFERENCED_SCHEMAS_MEMBER, None)
    return changed


def _referenced_schemas_info(project: _Project, document: dict) -> list:
    """What list_diagrams says about each referenced schema."""
    dependencies = {dependency.schema.lower(): dependency
                    for dependency in references.dependencies(project.settings)}
    info = []
    for entry in document.get(diagrams.REFERENCED_SCHEMAS_MEMBER) or []:
        if not isinstance(entry, dict):
            continue  # A snapshot edited by hand; the next refresh drops it
        dependency = dependencies.get(str(entry.get("name")).lower())
        item = {"name": entry.get("name"), "origin": entry.get("origin")}
        if entry.get("project") is not None:
            item["project"] = entry["project"]
        item["tables"] = len(entry.get("tables", []))
        try:
            item["current"] = dependency is not None and _entry_is_current(
                entry, dependency, _ReferenceSource.read(project, dependency).hash
            )
        except (ValueError, OSError):
            item["current"] = False
        if "error" in entry:
            item["error"] = entry["error"]
        info.append(item)
    return info


def _current_stored_references(project: _Project, document: dict) -> list:
    """The stored references whose snapshot entries are current, each
    (dependency, its entry's source_hash, its file's line count): what
    keeping_snapshot_current() carries over."""
    found = []
    entries = document.get(diagrams.REFERENCED_SCHEMAS_MEMBER) or []
    for dependency in references.dependencies(project.settings):
        entry = next((entry for entry in entries if _same_dependency(entry, dependency)), None)
        if dependency.project is not None or entry is None:
            continue
        try:
            read = _ReferenceSource.read(project, dependency)
        except (ValueError, OSError):
            continue
        if read.text is not None and _entry_is_current(entry, dependency, read.hash):
            found.append((dependency, read.hash, read.text.count("\n")))
    return found


@changes_project
def update_referenced_schemas(schema_project_path: str, lsp_path: str = None) -> list:
    """Makes the snapshot's referenced schemas again, where they are not
    current; the project's own objects stay as the snapshot has them.
    Diagrams lose the figures and connections of objects the referenced
    schemas no longer have, every figure of a schema that is no longer one
    among them (diagrams.reconcile_diagram).

    A project without a snapshot gets none: the next change makes it, with
    its referenced schemas.

    Returns:
        The files written.
    """
    project = _Project.load(schema_project_path)
    rows = _rows(project)
    schema = _schema_row(rows)
    if schema is None or not _refresh_references_in_rows(project, rows, schema["document"], lsp_path):
        return []
    return _write(project, rows)


def _refresh_references_in_rows(
    project: _Project, rows: list, document: dict, lsp_path: str = None
) -> bool:
    """_refresh_references() of the snapshot document, which keeps its own
    objects; where its entries changed, the diagrams of rows lose what the
    referenced schemas no longer have (diagrams.reconcile_diagram), every
    figure of a schema that is no longer one among them. The figures of the
    project's own objects are left alone: the snapshot's own objects did
    not change, and a stale snapshot reconciles no diagram unasked.

    Returns:
        Whether the snapshot's entries changed.
    """
    if not _refresh_references(project, document, document, lsp_path):
        return False
    for row in rows:
        if _is_diagram(row):
            diagrams.reconcile_diagram(row["document"], document, own_objects=False)
    return True


def update_references_only(schema_project_path: str, lsp_path: str = None) -> dict:
    """update_referenced_schemas() for update_schema_definition's
    `references_only`: after a linked project or a stored reference
    changed, without outlining the project's own script. One that cannot
    be read keeps its objects, marked with `error`, and is warned about.

    Not a changes_project function itself, so a call that writes nothing
    leaves the copyright years alone.

    Returns:
        {files: those written, none where every entry was current, warnings}.

    Raises:
        ValueError: For a project without a snapshot.
    """
    with collected_warnings() as warnings:
        if _schema_row(_rows(_Project.load(schema_project_path))) is None:
            raise ValueError(
                "The project has no schema snapshot yet, so it has no referenced schemas to "
                "update: make it with msm.update_schema_definition (without references_only)."
            )
        files = update_referenced_schemas(schema_project_path, lsp_path)
    return {"files": files, "warnings": warnings}


def _removal_diagrams(rows: list, document: dict, schema: str) -> list:
    """What each diagram loses when the snapshot no longer has the
    referenced schema, as _refresh_references_in_rows() reconciles it:
    [{name, figures: their figure_label()s, connections: how many}], for
    the diagrams that lose anything. Each is reconciled on a shallow copy
    of its lists, so the figures that stay are the same objects; the rows
    are read for the preview only and never written."""
    reduced = dict(document)
    reduced[diagrams.REFERENCED_SCHEMAS_MEMBER] = [
        entry for entry in document.get(diagrams.REFERENCED_SCHEMAS_MEMBER) or []
        if not (isinstance(entry, dict) and diagrams.same_name(entry.get("name"), schema))
    ]
    schema_name = document.get("schema")
    found = []
    for row in rows:
        if not _is_diagram(row):
            continue
        before = row["document"]
        after = dict(before, layers=[dict(layer) for layer in before.get("layers", [])])
        diagrams.reconcile_diagram(after, reduced, own_objects=False)
        kept = {id(figure) for figure in after["figures"]}
        figures = [
            diagrams.figure_label(figure, schema_name) for figure in before["figures"]
            if id(figure) not in kept
        ]
        connections = len(before["connections"]) - len(after["connections"])
        if figures or connections:
            found.append({"name": row["name"], "figures": figures, "connections": connections})
    return found


def _schema_uses(document: dict, schema: str) -> tuple:
    """The project's own foreign keys into schema ([{table, name,
    references: {schema, table}}]) and its own views that read it
    ([{name}]), as the snapshot has them."""
    keys = [
        {"table": table, "name": name, "references": {"schema": schema, "table": target}}
        for table, name, target, _ in references.project_keys(document, schema)
    ]
    views = [
        {"name": view.get("name")} for view in document.get("views") or []
        if any(
            isinstance(read, dict) and diagrams.same_name(read.get("schema"), schema)
            for read in view.get("reads") or []
        )
    ]
    return keys, views


def referenced_schema_removal(
    schema_project_path: str, removed: list, settings: dict, changed: list = ()
) -> dict:
    """What removing referenced schemas from schemaDependencies does, for
    set_project_settings' preview: read from the snapshot, nothing written.

    Args:
        schema_project_path: The project folder.
        removed: The references.Dependency entries that go
            (references.removed()).
        settings: The new settings: a schema they still reference (a stored
            reference become a linked project) loses its file here, and is
            one of changed.
        changed: The Dependency entries read from a new source
            (references.changed_sources()), which is not read here: the
            diagrams showing figures of such a schema are warned about.

    Returns:
        {removed_schemas: [{schema, origin, project? (as stored), file? (the
        stored reference's file that is deleted), diagrams: [{name,
        figures, connections}], foreign_keys: [{table, name, references:
        {schema, table}}] (the project's own keys into it), views: [{name}]
        (the project's own views that read it)}], warnings}.
    """
    if not removed and not changed:
        return {"removed_schemas": [], "warnings": []}
    project = _Project.load(schema_project_path)
    rows = _rows(project)
    schema_row = _schema_row(rows)
    document = schema_row["document"] if schema_row else None
    warnings = []
    if document is None:
        if removed:
            warnings.append(
                "The project has no schema snapshot yet, so the diagrams, foreign keys and "
                "views that use the removed schemas are not known."
            )
    elif removed and not _snapshot_is_current(project, schema_row):
        warnings.append(
            "The schema snapshot is not current with the development script, so the foreign "
            "keys and views listed are those of the snapshot: make it again with "
            "msm.update_schema_definition for an exact list."
        )
    lost = references.files_lost(project.development, removed, settings)
    found = []
    for dependency in removed:
        item = {"schema": dependency.schema, "origin": dependency.origin}
        if dependency.project is not None:
            item["project"] = dependency.project
        path = references.stored_file(project.development, dependency)
        if path in lost and os.path.isfile(path):
            item["file"] = os.path.abspath(path)
        item.update(diagrams=[], foreign_keys=[], views=[])
        found.append(item)
        if document is None or references.find(settings, dependency.schema) is not None:
            continue
        item["diagrams"] = _removal_diagrams(rows, document, dependency.schema)
        item["foreign_keys"], item["views"] = _schema_uses(document, dependency.schema)
    if document is not None:
        warnings += filter(None, (
            _changed_source_warning(rows, document, dependency) for dependency in changed
        ))
    return {"removed_schemas": found, "warnings": warnings}


def _changed_source_warning(rows: list, document: dict, dependency) -> Optional[str]:
    """The preview's warning for a referenced schema read from a new source,
    which the preview does not read: naming the diagrams that show figures
    of it, which follow the new source's objects. None where no diagram
    shows one."""
    schema_name = document.get("schema")
    shown = [
        row["name"] for row in rows
        if _is_diagram(row) and any(
            diagrams.figure_schema(figure, schema_name) == dependency.schema.lower()
            for figure in row["document"].get("figures", [])
        )
    ]
    if not shown:
        return None
    source = (
        f"the linked project `{dependency.project}`" if dependency.project is not None
        else f"its stored reference `{references.reference_file_member(dependency.schema)}`"
    )
    return (
        f"The referenced schema `{dependency.schema}` is read from {source} from now on, "
        "which this preview does not read: the figures of its objects on the diagrams "
        + ", ".join(f"`{name}`" for name in shown)
        + " follow the new source, so those of objects it does not have go, with their "
        "connections."
    )


def _current_hash(project: _Project) -> str:
    """The hash the snapshot of the development script as it is now would have."""
    return _source_hash(project, _outline_input(project)[1])


def current_source_hash(schema_project_path: str) -> str:
    """The hash the snapshot of the development script as it is now would have."""
    return _current_hash(_Project.load(schema_project_path))


def snapshot_is_current(schema_project_path: str) -> bool:
    """Whether the project's schema snapshot was made from its development
    script as it is; False where the script cannot be read."""
    try:
        project = _Project.load(schema_project_path)
        return _snapshot_is_current(project, _schema_row(_rows(project)))
    except (ValueError, OSError):
        return False


def keeping_snapshot_current(schema_project_path: str, change: Callable[[], list]) -> list:
    """Runs change, which rewrites only comments of the development script
    (and of the stored references), and gives a snapshot that matched the
    script before the hash of the script after: nothing it describes
    changed. A stored reference's entry that was current gets its file's new
    hash where no line of the file moved.

    Args:
        schema_project_path: The project folder.
        change: Writes the files and returns the ones it wrote.

    Returns:
        The files written, by change and for the snapshot.
    """
    current = snapshot_is_current(schema_project_path)
    stored = []
    if current:
        project = _Project.load(schema_project_path)
        stored = _current_stored_references(project, _schema_row(_rows(project))["document"])
    written = change()
    if current:
        project = _Project.load(schema_project_path)
        rows = _rows(project)
        document = _schema_row(rows)["document"]
        new_hash = _current_hash(project)
        changed = document.get("source_hash") != new_hash
        document["source_hash"] = new_hash
        # The notices of the stored references changed with the script's:
        # where no line of a file moved, its objects are where they were
        entries = document.get(diagrams.REFERENCED_SCHEMAS_MEMBER) or []
        for dependency, old_hash, lines in stored:
            entry = next((entry for entry in entries if _same_dependency(entry, dependency)), None)
            try:
                read = _ReferenceSource.read(project, dependency)
            except (ValueError, OSError):
                continue  # Left stale: the next snapshot reads it again
            if (
                entry is not None and entry.get("source_hash") == old_hash
                and read.text is not None and read.text.count("\n") == lines
                and read.hash != old_hash
            ):
                entry["source_hash"] = read.hash
                changed = True
        if changed:
            written += [path for path in _write(project, rows) if path not in written]
    return written


def _is_diagram(row: dict, name: str = None) -> bool:
    return row["format"] == diagrams.DIAGRAM_FORMAT and (name is None or row["name"] == name)


def _replace_snapshot(
    project: _Project, rows: list, lsp_path: str = None, outline: dict = None
) -> tuple:
    """Makes the snapshot again and puts it in the rows, first.

    Diagrams lose the figures and connections of objects the schema no
    longer has. The referenced schemas are read again where they are not
    current (_referenced_schemas).

    Args:
        project: The project, as it is on disk.
        rows: The rows of the diagrams VIEW.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.
        outline: The outline to make the snapshot from, see
            _build_schema_definition().

    Returns:
        The snapshot, the rows and the names of the diagrams that changed.
    """
    document = _build_schema_definition(project, lsp_path, outline)
    previous = _schema_row(rows)
    _refresh_references(project, document, previous and previous["document"], lsp_path)
    rows = _view_own_rows(rows)
    changed = [
        row["name"] for row in rows
        if _is_diagram(row) and diagrams.reconcile_diagram(row["document"], document)
    ]
    rows.insert(0, diagrams.schema_row(document))
    return document, rows, changed


@changes_project
def update_schema_definition(schema_project_path: str, lsp_path: str = None) -> dict:
    """Makes the snapshot again and writes it into the diagrams VIEW.

    Diagrams lose the figures and connections of objects the schema no longer
    has.

    Returns:
        {tables, views, routines, triggers, events, sequences} counts, the
        diagrams that changed, the files written and warnings about what
        the schema should not keep (diagrams.mysql_collation_warnings).
    """
    with collected_warnings() as warnings:
        project = _Project.load(schema_project_path)
        document, rows, changed = _replace_snapshot(project, _rows(project), lsp_path)
        result = {kind: len(document[kind]) for kind in diagrams.SCHEMA_OBJECT_KINDS}
        result["changed_diagrams"] = changed
        result["files"] = _write(project, rows)
    result["warnings"] = warnings + diagrams.mysql_collation_warnings(document)
    return result


def _schema_row(rows: list) -> Optional[dict]:
    """The schema snapshot's row, or None."""
    return next((row for row in rows if row["format"] == diagrams.SCHEMA_FORMAT), None)


def _snapshot_is_current(project: _Project, schema: Optional[dict]) -> bool:
    """Whether the snapshot row was made from the development script as it is."""
    return schema is not None and schema["document"].get("source_hash") == _current_hash(project)


@changes_project
def split_sections(schema_project_path: str, section_ids: list = None, lsp_path: str = None) -> dict:
    """Splits sections into breakout files by object kind (sections.split_sections).

    The snapshot records where each object is written, so one that matched
    the script before the split is made again; a stale one stays stale, so
    no diagram is reconciled unasked.

    Returns:
        The SplitResult's members, snapshot_updated, and snapshot_error
        where the snapshot could not be made again.
    """
    project = _Project.load(schema_project_path)
    current = _snapshot_is_current(project, _schema_row(_rows(project)))
    result = asdict(
        sections_lib.split_sections(schema_project_path, section_ids, lsp_path)
    )
    result["snapshot_updated"] = bool(result["split"]) and current
    if result["snapshot_updated"]:
        # The split is written already; a snapshot that cannot be made again
        # is reported, not raised, so that the caller learns what changed.
        try:
            written = update_schema_definition(schema_project_path, lsp_path)["files"]
        except ValueError as e:
            result["snapshot_updated"] = False
            result["snapshot_error"] = str(e)
        else:
            result["files"] = list(dict.fromkeys([*result["files"], *written]))
    return result


def list_diagrams(schema_project_path: str) -> dict:
    """Says what the project's diagrams VIEW holds.

    Returns:
        {schema_definition: {tables, current, source_hash,
        referenced_schemas?: [{name, origin, project?, tables, current,
        error?}] (only for a project with schemaDependencies)} or None, diagrams: [{name, figures, connections, hash}]};
        current says whether the snapshot was made from the development
        script as it is now (a referenced schema's: from its file or linked
        project), hash is diagrams.diagram_hash().
    """
    project = _Project.load(schema_project_path)
    rows = _rows(project)
    schema = _schema_row(rows)
    info = None
    if schema is not None:
        info = {
            "tables": len(schema["document"].get("tables", [])),
            "current": _snapshot_is_current(project, schema),
            "source_hash": schema["document"].get("source_hash"),
        }
        referenced = _referenced_schemas_info(project, schema["document"])
        if referenced:
            info["referenced_schemas"] = referenced
    return {
        "schema_definition": info,
        "diagrams": [
            {
                "name": row["name"],
                "figures": len(row["document"].get("figures", [])),
                "connections": len(row["document"].get("connections", [])),
                "hash": diagrams.diagram_hash(row["document"]),
            }
            for row in rows
            if _is_diagram(row)
        ],
    }


def get_diagram_rows(schema_project_path: str, name: str = None) -> list:
    """Returns the rows of the diagrams VIEW: all, or the schema row and one
    diagram; a diagram's row has its hash (diagrams.diagram_hash) besides.

    Raises:
        ValueError: For a diagram name the VIEW does not hold.
    """
    rows = read_diagram_rows(schema_project_path)
    if name is None:
        return diagrams.with_hashes(rows)
    found = [row for row in rows if _is_diagram(row, name)]
    if not found:
        raise ValueError(f"The project has no diagram `{name}`.")
    schema = _schema_row(rows)
    return ([schema] if schema is not None else []) + diagrams.with_hashes(found)


def diagram_hash(schema_project_path: str, name: str) -> Optional[str]:
    """The diagrams.diagram_hash() of a stored diagram; None for no such diagram."""
    row = next((row for row in read_diagram_rows(schema_project_path) if _is_diagram(row, name)),
               None)
    return None if row is None else diagrams.diagram_hash(row["document"])


def get_diagram_image(schema_project_path: str, name: str, figure_id: str) -> str:
    """Returns the picture of an image figure, which get_diagram_rows'
    callers that elide pictures (diagrams.elide_images) leave out.

    Returns:
        The picture, a data URL.

    Raises:
        ValueError: For a diagram, or an image figure with a picture, the
            VIEW does not hold.
    """
    document = next(
        row["document"] for row in get_diagram_rows(schema_project_path, name)
        if _is_diagram(row, name)
    )
    figure = next(
        (figure for figure in document.get("figures", [])
         if figure.get("id") == figure_id),
        None,
    )
    if figure is None:
        raise ValueError(f"The diagram `{name}` has no figure `{figure_id}`.")
    picture = figure.get("image")
    if diagrams.figure_type(figure) != diagrams.IMAGE_FIGURE or not isinstance(picture, str):
        raise ValueError(f"The figure `{figure_id}` of the diagram `{name}` holds no picture.")
    return picture


@changes_project
def set_diagram(schema_project_path: str, document: dict, base_hash: str = None) -> list:
    """Adds a diagram to the VIEW, or replaces the one of the same name.

    An image figure given without its picture keeps the one the replaced
    diagram holds for that figure id (get_diagram_rows' callers may leave
    the data URL out).

    Args:
        base_hash: The hash of the stored diagram the document was made
            from (diagrams.diagram_hash); None replaces whatever is stored.

    Raises:
        diagrams.StaleDiagramError: Where the stored diagram's hash is not
            base_hash.

    Returns:
        The files written.
    """
    diagrams.validate_diagram(document)
    project = _Project.load(schema_project_path)
    rows = _rows(project)
    row = {"name": document["name"], "format": diagrams.DIAGRAM_FORMAT, "document": document}
    index = next(
        (index for index, existing in enumerate(rows) if _is_diagram(existing, document["name"])),
        None,
    )
    diagrams.check_diagram_hash(
        document["name"], None if index is None else rows[index]["document"], base_hash
    )
    if index is None:
        rows.append(row)
    else:
        diagrams.keep_images(document, rows[index]["document"])
        rows[index] = row
    return _write(project, rows)


@changes_project
def edit_diagram(schema_project_path: str, name: str, edits: list, base_hash: str = None) -> dict:
    """Applies edits to a stored diagram, all or nothing (diagram_edits).

    Args:
        name: The diagram's name.
        edits: The edits, each {op, ...}.
        base_hash: The hash of the diagram the edits were made against
            (diagrams.diagram_hash); None edits it as it is stored.

    Raises:
        diagrams.StaleDiagramError: Where the stored diagram's hash is not
            base_hash.
        ValueError: For no diagram `name`, or an edit refused.

    Returns:
        files, the files written, changed, what changed (see
        diagram_edits.apply_edits), and hash, the diagram's afterwards.
    """
    project = _Project.load(schema_project_path)
    rows = _rows(project)
    row = next((row for row in rows if _is_diagram(row, name)), None)
    diagrams.check_diagram_hash(name, None if row is None else row["document"], base_hash)
    if row is None:
        raise ValueError(f"The project has no diagram `{name}`.")
    row["document"], changed = diagram_edits.apply_edits(
        row["document"], edits, management.get_effective_schema_name(project.settings),
        size_figure=_figure_sizer(rows),
    )
    return {
        "files": _write(project, rows) if changed else [],
        "changed": changed,
        "hash": diagrams.diagram_hash(row["document"]),
    }


@changes_project
def remove_diagram(schema_project_path: str, name: str) -> list:
    """Removes a diagram from the VIEW.

    Returns:
        The files written.
    """
    project = _Project.load(schema_project_path)
    rows = _rows(project)
    kept = [row for row in rows if not _is_diagram(row, name)]
    if len(kept) == len(rows):
        raise ValueError(f"The project has no diagram `{name}`.")
    return _write(project, kept)


@changes_project
def rename_diagram(schema_project_path: str, name: str, new_name: str) -> list:
    """Renames a diagram: its row's name and its document's. Everything else
    stays as stored (pictures and the rows' order included).

    Raises:
        ValueError: For no diagram `name`, an empty new name, the schema
            row's name, or a new name another diagram has already, whatever
            its case (a change of case of the diagram itself is a rename).

    Returns:
        The files written; none where the name stays as it is.
    """
    new_name = (new_name or "").strip() if isinstance(new_name, str) else ""
    if not new_name:
        raise ValueError("A diagram needs a name.")
    if new_name == diagrams.SCHEMA_ROW_NAME:
        raise ValueError(f"`{diagrams.SCHEMA_ROW_NAME}` is the name of the schema row.")
    project = _Project.load(schema_project_path)
    rows = _rows(project)
    row = next((row for row in rows if _is_diagram(row, name)), None)
    if row is None:
        raise ValueError(f"The project has no diagram `{name}`.")
    taken = next(
        (other["name"] for other in rows
         if other is not row and _is_diagram(other) and other["name"].lower() == new_name.lower()),
        None,
    )
    if taken is not None:
        raise ValueError(f"The project has a diagram `{taken}` already.")
    if new_name == name:
        return []
    row["name"] = new_name
    row["document"]["name"] = new_name
    return _write(project, rows)


# -----------------------------------------------------------------------------
# Laying diagrams out


def _current_snapshot(
    project: _Project, rows: list, lsp_path: str = None, with_references: bool = True
) -> tuple:
    """The snapshot of the script as it is now: the VIEW's, or made again.

    Its referenced schemas are read again where they are not current, unless
    with_references is False: a caller that writes makes the snapshot again
    with them anyway (editing._project_at).

    Returns:
        The snapshot and the rows, holding it.
    """
    schema = _schema_row(rows)
    if _snapshot_is_current(project, schema):
        # A snapshot written before foreign keys were named has unnamed ones.
        for table in schema["document"].get("tables", []):
            diagrams.name_foreign_keys(table)
        if with_references:
            _refresh_references_in_rows(project, rows, schema["document"], lsp_path)
        return schema["document"], rows
    document, rows, _ = _replace_snapshot(project, rows, lsp_path)
    return document, rows


def _require_known(what: str, objects: dict, names: list) -> None:
    unknown = [name for name in names if name.lower() not in objects]
    if unknown:
        raise ValueError(
            f"The schema has no {what} "
            + ", ".join(f"`{name}`" for name in unknown)
            + " (the snapshot is made from the development script's CREATE statements)."
        )


def _new_figure(figure_type: str, name: str, taken: set, **members) -> dict:
    """A figure msm adds: not placed or sized yet, expanded, in the kind's
    colour, with the members naming what it shows."""
    return {
        "id": diagrams.new_id(taken),
        "type": figure_type,
        "name": name,
        **members,
        "color": diagrams.FIGURE_KINDS[figure_type].color,
        "expanded": True,
        "manualSizing": False,
    }


def _add_object_figures(
    diagram: dict, figure_type: str, catalog: dict, names: list, taken: set,
    schema_name: str, schema: str = None,
) -> list:
    """Adds a figure, not placed or sized yet, for each of the named tables,
    views or sequences not on the diagram.

    Args:
        diagram: The diagram, changed in place.
        figure_type: diagrams.TABLE_FIGURE, VIEW_FIGURE or SEQUENCE_FIGURE.
        catalog: The objects of the schema, see diagrams.catalog.
        names: The objects to add.
        taken: The ids in use, which the new ones join.
        schema_name: The snapshot's schema.
        schema: None for objects of the snapshot's schema; for those of a
            referenced schema, its name as its entry spells it: the figures
            carry it, named `schema.name` and drawn in
            diagrams.REFERENCED_FIGURE_COLOR. A figure of the object in the
            other schema does not count as shown.

    Returns:
        The names of the figures added.
    """
    kind = diagrams.FIGURE_KINDS[figure_type]
    objects = catalog[kind.objects]
    _require_known(kind.object, objects, names)
    key = schema.lower() if schema is not None else None
    shown = {
        diagrams.figure_object_name(figure).lower()
        for figure in diagram["figures"]
        if diagrams.figure_type(figure) == figure_type
        and diagrams.figure_schema(figure, schema_name) == key
    }
    added = []
    for name in names:
        item = objects[name.lower()]
        if name.lower() in shown:
            continue
        shown.add(name.lower())
        members = {kind.key: item["name"]}
        if schema is not None:
            members["schema"] = schema
        figure = _new_figure(figure_type, item["name"], taken, **members)
        if schema is not None:
            figure["name"] = diagrams.figure_label(figure, schema_name)
            figure["color"] = diagrams.REFERENCED_FIGURE_COLOR
        diagram["figures"].append(figure)
        added.append(figure["name"])
    return added


# The figure kinds of another schema's objects, in the order a name is
# looked up (tables, views and sequences share one namespace)
_REFERENCED_FIGURES = (diagrams.TABLE_FIGURE, diagrams.VIEW_FIGURE, diagrams.SEQUENCE_FIGURE)


def _add_referenced_figures(
    diagram: dict, catalogs: "diagrams.Catalogs", referenced: dict, taken: set,
    schema_name: str,
) -> list:
    """Adds a figure, not placed or sized yet, for each of the named tables,
    views or sequences of the snapshot's referenced schemas that is not on
    the diagram (see _add_object_figures).

    Args:
        diagram: The diagram, changed in place.
        catalogs: The diagrams.Catalogs of the snapshot.
        referenced: {schema: [names]}, the schemas as schemaDependencies
            names them (case ignored).
        taken: The ids in use, which the new ones join.
        schema_name: The snapshot's schema.

    Returns:
        The objects added, each `schema.name`.

    Raises:
        ValueError: For a schema that is no referenced schema of the
            project, or a name it has no table, view or sequence of.
    """
    if not isinstance(referenced, dict):
        raise ValueError("referenced has to be an object of schema names and their objects.")
    unknown = [schema for schema in referenced if schema.lower() not in catalogs.entries]
    if unknown:
        raise ValueError(
            "The project references no schema "
            + ", ".join(f"`{schema}`" for schema in unknown)
            + " (msm.project.json's schemaDependencies)."
        )
    added = []
    for schema, names in referenced.items():
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError(f"The objects of `{schema}` have to be a list of names.")
        entry = catalogs.entries[schema.lower()]
        objects = catalogs.get(schema.lower())
        by_kind = {figure_type: [] for figure_type in _REFERENCED_FIGURES}
        for name in names:
            figure_type = next(
                (each for each in _REFERENCED_FIGURES
                 if name.lower() in objects[diagrams.FIGURE_KINDS[each].objects]),
                None,
            )
            if figure_type is None:
                hint = f" ({entry['error']})" if "error" in entry else ""
                raise ValueError(
                    f"The referenced schema `{entry['name']}` has no table, view or "
                    f"sequence `{name}`{hint}."
                )
            by_kind[figure_type].append(name)
        for figure_type, kind_names in by_kind.items():
            added += _add_object_figures(
                diagram, figure_type, objects, kind_names, taken, schema_name, entry["name"]
            )
    return added


def _add_group_members(
    diagram: dict, figure_type: str, catalog: dict, names: list, taken: set
) -> list:
    """Lists routines or events on the diagram's group figure of that kind,
    adding the figure (not placed yet) where there is none.

    Objects the diagram lists already, on any of its group figures of the
    kind, are left where they are. The figure grows with its list unless it
    is sized by hand.

    Args:
        figure_type: diagrams.ROUTINE_GROUP_FIGURE or EVENT_GROUP_FIGURE.

    Returns:
        The names of the objects added.
    """
    kind = diagrams.FIGURE_KINDS[figure_type]
    objects = catalog[kind.objects]
    _require_known(kind.object, objects, names)
    groups = [figure for figure in diagram["figures"] if diagrams.figure_type(figure) == figure_type]
    shown = {name.lower() for group in groups for name in diagrams.figure_members(group)}
    added = list(dict.fromkeys(
        objects[name.lower()]["name"] for name in names if name.lower() not in shown
    ))
    if not added:
        return []
    if groups:
        group = groups[0]
        group[kind.key] = diagrams.figure_members(group) + added
        # A placed group is not laid out again: its card grows here.
        _size_figure(group, diagrams.figure_objects(group, {None: catalog}),
                     diagrams.diagram_options(diagram), grow=True)
    else:
        diagram["figures"].append(
            _new_figure(figure_type, kind.group_name, taken, **{kind.key: added})
        )
    return added


def _add_connections(
    diagram: dict, catalogs: "diagrams.Catalogs", schema_name: str, taken: set
) -> int:
    """Adds a connection for every foreign key between two tables on the
    diagram that has none, in whichever of the schemas each is.

    Args:
        diagram: The diagram, changed in place.
        catalogs: The diagrams.Catalogs of the snapshot.
        schema_name: The snapshot's schema.
        taken: The ids in use, which the new ones join.

    Returns:
        How many were added.
    """
    figure_of = {}
    for figure in diagram["figures"]:
        if diagrams.is_table_figure(figure):
            figure_of.setdefault(diagrams.figure_table_key(figure, schema_name), figure)
    by_id = {figure.get("id"): figure for figure in diagram["figures"]}
    drawn = set()
    for connection in diagram["connections"]:
        start = by_id.get(connection.get("startFigure"))
        if start is not None:
            drawn.add((
                diagrams.figure_table_key(start, schema_name),
                (connection.get("foreignKey") or "").lower(),
            ))
    added = 0
    for child, start in figure_of.items():
        table = catalogs.table(child)
        for foreign_key in table.get("foreign_keys", []) if table is not None else []:
            end = figure_of.get(diagrams.foreign_key_parent(foreign_key, child[0], schema_name))
            key = (child, foreign_key["name"].lower())
            if end is None or key in drawn:
                continue
            drawn.add(key)
            diagram["connections"].append(
                {
                    "id": diagrams.new_id(taken),
                    "foreignKey": foreign_key["name"],
                    "table": table["name"],
                    "startFigure": start["id"],
                    "endFigure": end["id"],
                    "visible": True,
                }
            )
            added += 1
    return added


def _figure_sizer(rows: list):
    """A function of a figure and the diagram's options that sizes the
    figure as _size_figure does, by the stored snapshot (catalogued at its
    first call), for diagram_edits; it leaves a figure of an object the
    snapshot lacks, or any figure without one, as it is."""
    snapshot = (_schema_row(rows) or {}).get("document") or {}
    catalogs = None

    def size(figure: dict, options: dict) -> None:
        nonlocal catalogs
        if not snapshot:
            return
        if catalogs is None:
            catalogs = diagrams.Catalogs(snapshot)
        objects = diagrams.figure_objects(figure, catalogs, snapshot.get("schema"))
        if objects is not None:
            _size_figure(figure, objects, options, schema_name=snapshot.get("schema"))

    return size


def _size_figure(figure: dict, objects, options: dict, grow: bool = False,
                 schema_name: str = None) -> None:
    """Gives a figure the size its card needs for what it shows (see
    diagrams.figure_objects) on a diagram with these options
    (diagrams.diagram_options): the width where it has none, the height
    unless sized by hand. With grow, a width it has is kept only when it is
    wide enough. schema_name is the snapshot's: another schema's object has
    its schema in the title."""
    kind = diagrams.figure_kind(figure)
    title = diagrams.figure_label(figure, schema_name, objects)
    sections, headings = diagrams.card_body(kind, objects, figure, options)
    width, height = layout.card_size(title, kind.rows(objects), sections, figure, headings)
    manual = figure.get("manualSizing") is True
    if not diagrams.is_number(figure.get("width")) or (grow and not manual and figure["width"] < width):
        figure["width"] = width
    if not (manual and diagrams.is_number(figure.get("height"))):
        figure["height"] = height


def _place(diagram: dict, catalogs, keep_placed: bool, schema_name: str) -> list:
    """Lays out the figures of the diagram that are to move.

    Figures on a layer keep their place: the layer is the user's grouping
    and their positions are relative to it. With keep_placed, so does every
    figure that has a position. Notes, images and figures of objects the
    schema does not have are never moved. The others are laid out (see
    lib/layout.py), as one block below everything that stays, or at the
    diagram's corner.

    Args:
        diagram: The diagram, changed in place.
        catalogs: The diagrams.Catalogs of the snapshot.
        keep_placed: Whether placed figures stay.
        schema_name: The snapshot's schema.

    Returns:
        The names of the tables, views, sequences and groups placed.
    """
    layers = {layer.get("id"): layer for layer in diagram.get("layers", [])}
    member_of = {}
    for layer_id, layer in layers.items():
        for figure_id in layer.get("figures", []):
            member_of.setdefault(figure_id, layer_id)

    def layer_of(figure):
        layer_id = figure.get("layer")
        if layer_id is None:
            layer_id = member_of.get(figure.get("id"))
        return layers.get(layer_id) if layer_id is not None else None

    moving = []  # (figure, what it shows)
    staying = []
    for figure in diagram["figures"]:
        placed = diagrams.is_number(figure.get("left")) and diagrams.is_number(figure.get("top"))
        objects = diagrams.figure_objects(figure, catalogs, schema_name)
        if objects is not None and layer_of(figure) is None and not (keep_placed and placed):
            moving.append((figure, objects))
        elif placed:
            staying.append(figure)

    def extent(left, top, size):
        return (left, top, left + size[0], top + size[1])

    # What stays, in diagram coordinates.
    boxes = []
    for figure in staying:
        layer = layer_of(figure)
        left = figure["left"] + (layer.get("left", 0) if layer else 0)
        top = figure["top"] + (layer.get("top", 0) if layer else 0)
        boxes.append(extent(left, top, diagrams.footprint(figure)))
    boxes += [box for box in map(diagrams.layer_box, layers.values()) if box]

    if moving:
        options = diagrams.diagram_options(diagram)
        sizes = {}
        for figure, objects in moving:
            _size_figure(figure, objects, options, schema_name=schema_name)
            sizes[figure["id"]] = diagrams.footprint(figure)

        ids = set(sizes)
        edges = [
            (connection.get("startFigure"), connection.get("endFigure"))
            for connection in diagram["connections"]
            if connection.get("startFigure") in ids and connection.get("endFigure") in ids
        ]
        positions = layout.layout([figure["id"] for figure, _ in moving], sizes, edges)
        if boxes:
            origin_left = min(box[0] for box in boxes)
            origin_top = max(box[3] for box in boxes) + layout.ROW_GAP
        else:
            origin_left = origin_top = layout.MARGIN
        for figure, _ in moving:
            left, top = positions[figure["id"]]
            figure["left"] = float(origin_left + left)
            figure["top"] = float(origin_top + top)
            boxes.append(extent(figure["left"], figure["top"], sizes[figure["id"]]))

    diagrams.grow_page(diagram, boxes, layout.MARGIN)
    return [diagrams.figure_label(figure, schema_name) for figure, _ in moving]


# The figures a diagram shows besides its tables, in the order they are
# added; create_diagram and layout_diagram name their objects by the kind's
# `objects` (views=, sequences=, routines=, events=).
_OTHER_FIGURES = (
    diagrams.VIEW_FIGURE,
    diagrams.SEQUENCE_FIGURE,
    diagrams.ROUTINE_GROUP_FIGURE,
    diagrams.EVENT_GROUP_FIGURE,
)


def _fill(
    diagram: dict, document: dict, tables: list, keep_placed: bool,
    referenced: dict = None, **others
) -> tuple:
    """Adds the figures of the tables and of the other objects (lists named
    by the kinds' `objects`, see _OTHER_FIGURES; None for none), those of
    the referenced schemas' objects ({schema: [names]}, None for none), the
    missing connections, and lays the figures out.

    Returns:
        The objects added, the number of connections added and the figures
        placed (by what they show).
    """
    catalogs = diagrams.Catalogs(document)
    catalog = catalogs.get(None)
    schema_name = document["schema"]
    items = diagram["figures"] + diagram["connections"]
    taken = {item["id"] for item in items if item.get("id")}
    # The layout keys the figures by id; a document may leave one out.
    for item in items:
        if not item.get("id"):
            item["id"] = diagrams.new_id(taken)
    added = _add_object_figures(
        diagram, diagrams.TABLE_FIGURE, catalog, tables, taken, schema_name
    )
    for figure_type in _OTHER_FIGURES:
        kind = diagrams.FIGURE_KINDS[figure_type]
        names = others.get(kind.objects) or []
        if kind.many:
            added += _add_group_members(diagram, figure_type, catalog, names, taken)
        else:
            added += _add_object_figures(diagram, figure_type, catalog, names, taken, schema_name)
    if referenced:
        added += _add_referenced_figures(diagram, catalogs, referenced, taken, schema_name)
    connections_added = _add_connections(diagram, catalogs, schema_name, taken)
    placed = _place(diagram, catalogs, keep_placed, schema_name)
    return added, connections_added, placed


@changes_project
def create_diagram(
    schema_project_path: str,
    name: str,
    tables: list = None,
    lsp_path: str = None,
    views: list = None,
    routines: list = None,
    events: list = None,
    sequences: list = None,
    referenced: dict = None,
    setup: dict = None,
) -> dict:
    """Adds a diagram of the schema's tables, laid out.

    The snapshot is made again first where the development script changed
    since it was made.

    Args:
        schema_project_path: The project folder.
        name: The new diagram's name.
        tables: The tables to show; all of the schema's by default.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.
        views: Views to show as well; none by default.
        routines: Routines to list on a routine group figure; none by default.
        events: Events to list on an event group figure; none by default.
        sequences: Sequences to show; none by default.
        referenced: Tables, views and sequences of the referenced schemas
            (schemaDependencies) to show, {schema: [names]}; none by default.
        setup: The diagram's settings, what diagram_edits' set_diagram op
            takes: pageSettings, pages ({horizontal, vertical}, 1 x 1 by
            default; more where the figures need them), description and
            the diagram options (diagrams.DIAGRAM_OPTIONS).

    Returns:
        {name, figures, connections, files, hash}: hash is the diagram's
        (diagrams.diagram_hash).
    """
    project = _Project.load(schema_project_path)
    rows = _rows(project)
    if any(_is_diagram(row, name) for row in rows):
        raise ValueError(
            f"The project has a diagram `{name}` already; lay it out with "
            "layoutSchemaDiagram or remove it first."
        )
    document, rows = _current_snapshot(project, rows, lsp_path)
    diagram = {
        "format": diagrams.DIAGRAM_FORMAT,
        "name": name,
        "width": 0.0,
        "height": 0.0,
        "layers": [],
        "figures": [],
        "connections": [],
    }
    if setup:
        try:
            diagram, _ = diagram_edits.apply_edits(
                diagram, [{**setup, "op": "set_diagram"}], document.get("schema")
            )
        except diagram_edits.EditError as e:
            raise ValueError("setup: " + str(e).split(": ", 1)[-1]) from None
    names = [table["name"] for table in document["tables"]] if tables is None else list(tables)
    _fill(
        diagram, document, names, False, referenced,
        views=views, routines=routines, events=events, sequences=sequences,
    )
    # Whole pages, 1 x 1 at least, also for a diagram without figures
    diagrams.grow_page(diagram, [], layout.MARGIN)
    rows.append({"name": name, "format": diagrams.DIAGRAM_FORMAT, "document": diagram})
    return {
        "name": name,
        "figures": len(diagram["figures"]),
        "connections": len(diagram["connections"]),
        "files": _write(project, rows),
        "hash": diagrams.diagram_hash(diagram),
    }


@changes_project
def layout_diagram(
    schema_project_path: str,
    name: str,
    tables: list = None,
    keep_placed: bool = True,
    lsp_path: str = None,
    views: list = None,
    routines: list = None,
    events: list = None,
    sequences: list = None,
    referenced: dict = None,
) -> dict:
    """Adds tables, views, sequences, routines and events to a diagram and
    lays its figures out.

    The snapshot is made again first where the development script changed
    since it was made. Foreign keys between tables on the diagram that are
    not drawn get a connection.

    Args:
        schema_project_path: The project folder.
        name: The diagram.
        tables: Tables to add to the diagram; none by default.
        keep_placed: Whether figures that have a position keep it, so only
            the ones added or without a position are laid out; else all are.
            Figures on a layer always keep theirs.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.
        views: Views to add; none by default.
        routines: Routines to list on the diagram's routine group figure,
            added where it has none; none by default.
        events: Events to list on its event group figure, likewise.
        sequences: Sequences to add; none by default.
        referenced: Tables, views and sequences of the referenced schemas
            (schemaDependencies) to add, {schema: [names]}; none by default.

    Returns:
        {name, added: the objects added (another schema's as schema.name), placed: the figures laid out (the
        tables, views and sequences, and the groups they show),
        connections_added, files, hash: the diagram's (diagrams.diagram_hash)}.
    """
    project = _Project.load(schema_project_path)
    rows = _rows(project)
    if not any(_is_diagram(row, name) for row in rows):
        raise ValueError(f"The project has no diagram `{name}`.")
    document, rows = _current_snapshot(project, rows, lsp_path)
    diagram = next(row for row in rows if _is_diagram(row, name))["document"]
    added, connections_added, placed = _fill(
        diagram, document, tables or [], keep_placed, referenced,
        views=views, routines=routines, events=events, sequences=sequences,
    )
    return {
        "name": name,
        "added": added,
        "placed": placed,
        "connections_added": connections_added,
        "files": _write(project, rows),
        "hash": diagrams.diagram_hash(diagram),
    }


# -----------------------------------------------------------------------------
# MySQL Workbench models


def _write_imported(project_path: str, imported) -> list:
    """Writes imported SQL (statements.Imported) into a new project's
    script; the files written."""
    # The import's SQL by the object kinds each part takes (None: every kind)
    by_kinds = {
        frozenset({"TABLE"}): imported.tables,
        frozenset({"TABLE_ADDITION"}): imported.table_additions,
        frozenset({"INSERT"}): imported.inserts,
        frozenset({"PROCEDURE", "FUNCTION"}): imported.routines,
        frozenset({"VIEW"}): imported.views,
        frozenset({"TRIGGER"}): imported.triggers,
        frozenset({"EVENT"}): imported.events,
        None: imported.roles,
    }
    return sections_lib.write_sections_parts(project_path, {
        section_id: [
            sections_lib.Part(layout.file_name, layout.title, by_kinds[layout.kinds])
            for layout in layouts
        ]
        for section_id, layouts in sections_lib.SECTION_PARTS.items()
    })


def _imported_snapshot(project_path: str, lsp_path: str = None) -> tuple:
    """The schema snapshot of a new project's imported script: the project,
    the snapshot and the diagrams VIEW's rows, not written yet."""
    project = _Project.load(project_path)
    schema_document, rows, _ = _replace_snapshot(project, _rows(project), lsp_path)
    return project, schema_document, rows


def _new_imported_project(schema_name: str, target_path: str, fill, **options) -> dict:
    """Creates the project folder of an import (create_schema_project_folder
    with options) and fills it, fill(project_path) -> its result; a project
    that cannot be completed is removed again, and a project folder it was
    to overwrite is put back."""
    license = options.pop("license", None)
    # A folder to overwrite is moved aside until the new project is complete,
    # so that a failed or cancelled import does not lose it
    existing = management.project_folder_path(target_path, schema_name)
    backup = None
    if options.get("overwrite_existing") and os.path.exists(existing):
        backup = f"{existing}.{uuid.uuid4().hex}.replaced"
        os.rename(existing, backup)
    try:
        project_path = management.create_schema_project_folder(
            schema_name=schema_name,
            target_path=target_path,
            license=license if license is not None else "None",
            allow_special_chars=True,
            **options,
        )
    except BaseException:
        if backup is not None:
            os.rename(backup, existing)
        raise
    try:
        result = {"project_path": project_path, **fill(project_path)}
    except BaseException:
        shutil.rmtree(project_path, ignore_errors=True)
        if backup is not None:
            os.rename(backup, existing)
        raise
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)
    return result


def _shown_count(document: dict) -> int:
    """How many figures, connections and group members a diagram shows."""
    return (
        len(document["figures"])
        + len(document["connections"])
        + sum(len(diagrams.figure_members(figure)) for figure in document["figures"])
    )


def _import_into(project_path: str, model, schema: dict, lsp_path: str = None) -> dict:
    """Writes a schema of a Workbench model into a new project's script."""
    imported = workbench.schema_sql(model, schema)
    files = _write_imported(project_path, imported)
    project, schema_document, rows = _imported_snapshot(project_path, lsp_path)
    documents, warnings = workbench.diagram_documents(model, schema)
    warnings = imported.warnings + warnings
    for document in documents:
        diagrams.validate_diagram(document)
        # reconcile_diagram also reports names it rewrote (a key's case, a
        # key matched by definition): warn only for what it left out.
        shown = _shown_count(document)
        diagrams.reconcile_diagram(document, schema_document)
        if _shown_count(document) < shown:
            warnings.append(
                f"The diagram `{document['name']}` shows tables or foreign keys the "
                "imported SQL does not define; they were left out."
            )
        rows.append({"name": document["name"], "format": diagrams.DIAGRAM_FORMAT,
                     "document": document})
    files += _write(project, rows)

    result = dict(imported.counts)
    result["diagrams"] = [document["name"] for document in documents]
    result["warnings"] = warnings
    result["files"] = list(dict.fromkeys(files))
    return result


def create_project_from_workbench_model(
    model_path: str,
    target_path: str,
    copyright_holder: str = None,
    license: str = None,
    schema: str = None,
    overwrite_existing: bool = False,
    enforce_target_path: bool = False,
    copyrights: list = None,
    lsp_path: str = None,
    model: workbench.Model = None,
    year_of_creation: str = None,
) -> dict:
    """Creates a schema project from a schema of a MySQL Workbench model.

    The project's development script gets the schema's CREATE statements
    (tables, foreign keys, the model's rows as INSERTs in Section 140; views,
    routines, triggers and events in Section 150; roles and their GRANTs in
    Section 170), each section in breakout files where it is larger than
    maxInlineSectionSize. Then the schema snapshot is made from that SQL, and
    the model's EER diagrams are added. A project that cannot be completed is
    removed again.

    Args:
        model_path: The .mwb file.
        target_path: The folder to create the project folder in.
        copyright_holder: The project's copyright holder.
        license: The project's license.
        schema: The model's schema to import; needed when it has several.
        overwrite_existing: Replace an existing project folder.
        enforce_target_path: Create target_path where it is missing.
        copyrights: The copyright notices, instead of copyright_holder.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.
        model: The model read from model_path already (read_model), which
            is then not read again.
        year_of_creation: The year of creation of the copyright, defaulting
            to the current one.

    Returns:
        {project_path, schema, tables, views, routines, triggers, events,
        roles, inserted_rows, diagrams, scripts_not_imported, warnings,
        files}.
    """
    if model is None:
        model = workbench.read_model(model_path)
    model_schema = model.schema(schema)
    # Checked first: the snapshot needs the binary, and a project without
    # it would be removed again.
    lsp.require_lsp(lsp_path)

    result = _new_imported_project(
        model_schema["name"], target_path,
        lambda project_path: _import_into(project_path, model, model_schema, lsp_path),
        copyright_holder=copyright_holder, license=license,
        overwrite_existing=overwrite_existing, enforce_target_path=enforce_target_path,
        copyrights=copyrights, year_of_creation=year_of_creation,
    )
    return {
        "project_path": result.pop("project_path"),
        "schema": model_schema["name"],
        **result,
        "scripts_not_imported": model.scripts,
    }


# The stages of a live import after live_schema.READING_STAGE
LIVE_WRITING_STAGE = "Writing the project"
LIVE_SNAPSHOT_STAGE = "Making the schema snapshot"


def prepare_live_import(
    session,
    schema: str,
    target_path: str,
    objects: dict = None,
    copyright_holder: str = None,
    license: str = None,
    overwrite_existing: bool = False,
    enforce_target_path: bool = False,
    copyrights: list = None,
    lsp_path: str = None,
    year_of_creation: str = None,
) -> tuple:
    """What refuses an import of a live schema, checked before an object is
    read (the arguments are create_project_from_live_schema's): the new
    project (management.check_new_project), the binary the snapshot needs
    (one that tells what views read, where views are imported), the schema
    and the selection.

    Returns:
        (listed, selected): live_schema.list_schema_objects' listing and
        the names the import takes, for create_project_from_live_schema's
        prepared.

    Raises:
        ValueError: For what create_schema_project_folder refuses, a
            missing mariadb-lsp, an unknown schema or a bad selection.
    """
    from msm_plugin.lib import live_schema

    management.check_new_project(
        schema, target_path, copyright_holder, license, overwrite_existing,
        True, enforce_target_path, copyrights, year_of_creation,
    )
    binary = lsp.require_lsp(lsp_path)
    listed = live_schema.list_schema_objects(session, schema, binary)
    selected = live_schema.selected_objects(listed, objects)
    # The views are written in the order of what they read, which only the
    # binary's parser tells
    if selected["views"] and not lsp.outlines_view_reads(binary):
        raise ValueError(
            f"The mariadb-lsp binary `{binary}` does not tell what a view reads, which the "
            "import orders the views by: a newer MariaDB Shell brings one that does."
        )
    return listed, selected


def create_project_from_live_schema(
    session,
    schema: str,
    target_path: str,
    objects: dict = None,
    copyright_holder: str = None,
    license: str = None,
    overwrite_existing: bool = False,
    enforce_target_path: bool = False,
    copyrights: list = None,
    lsp_path: str = None,
    year_of_creation: str = None,
    task=None,
    prepared: tuple = None,
) -> dict:
    """Creates a schema project from a schema on a server (live_schema).

    The project's development script gets the CREATE statements the server
    gives for the schema's objects, or for the selected ones: tables and
    sequences in Section 140, views, routines, triggers and events in
    Section 150, each section in breakout files where it is larger than
    maxInlineSectionSize; then the schema snapshot is made from that SQL.
    Data, users, roles and grants are not imported, nor msm's own objects. A
    project that cannot be completed is removed again.

    Args:
        session: The session on the server.
        schema: The schema to import; the project gets its name.
        target_path: The folder to create the project folder in.
        objects: {tables?, views?, procedures?, functions?, triggers?,
            events?, sequences?: [names]}, the objects to import (a kind left
            out: none of it; no triggers list: the selected tables'
            triggers); None for all.
        copyright_holder: The project's copyright holder.
        license: The project's license.
        overwrite_existing: Replace an existing project folder.
        enforce_target_path: Create target_path where it is missing.
        copyrights: The copyright notices, instead of copyright_holder.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.
        year_of_creation: The year of creation of the copyright, defaulting
            to the current one.
        task: A task of the shell task manager to report to: the stages
            live_schema.READING_STAGE (a step per object), LIVE_WRITING_STAGE
            and LIVE_SNAPSHOT_STAGE; a cancel of it raises TaskCancelled, and
            the project is removed again.
        prepared: What prepare_live_import returned for these arguments,
            where the caller checked them already; None checks them here.

    Returns:
        {project_path, schema, tables, sequences, views, routines, triggers,
        events, schema_version: the version msm deployed of it or None,
        warnings, files}.
    """
    from msm_plugin.lib import live_schema

    options = dict(
        copyright_holder=copyright_holder, license=license,
        overwrite_existing=overwrite_existing, enforce_target_path=enforce_target_path,
        copyrights=copyrights, year_of_creation=year_of_creation,
    )
    if prepared is None:
        prepared = prepare_live_import(
            session, schema, target_path, objects, lsp_path=lsp_path, **options
        )
    listed, selected = prepared
    imported = live_schema.schema_sql(session, schema, selected, listed, task)

    def fill(project_path: str) -> dict:
        with live_schema.task_stage(task, LIVE_WRITING_STAGE):
            files = _write_imported(project_path, imported)
        with live_schema.task_stage(task, LIVE_SNAPSHOT_STAGE):
            project, _, rows = _imported_snapshot(project_path, lsp_path)
            files += _write(project, rows)
        return {"files": list(dict.fromkeys(files))}

    result = _new_imported_project(schema, target_path, fill, **options)
    return {
        "project_path": result["project_path"],
        "schema": schema,
        **imported.counts,
        "schema_version": listed["schema_version"],
        "warnings": imported.warnings,
        "files": result["files"],
    }
