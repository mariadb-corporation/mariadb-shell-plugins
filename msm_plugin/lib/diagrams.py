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

"""The schema diagrams of an MSM project: the rows of its metadata VIEW.

MSM Section 160 creates the VIEW `msm_metadata` (`name`, `format`,
`document`), which was called `msm_schema_diagrams` before it held more than
diagrams (OLD_METADATA_VIEW). Each row is a JSON document:

- one row in format ``msm-catalog/1``, named ``schema_definition``, first:
  the catalog, the schema objects the development script's CREATE
  statements define, as the MariaDB SQL language server outlines them,
  without where they are written (catalog_document). It is what a server
  needs to draw the diagrams.
- one row per EER diagram in format ``msm-diagram/1``: its layers, figures
  and connections, which name tables and foreign keys of the catalog.

The development snapshot (``msm-schema/1``), the catalog with every object's
position, the files and the outline's notes, is a project file of its own
(development/schema_definition.json, see dump_snapshot); a VIEW written
before it moved there holds it in place of the catalog. The SQL is the
source of truth; both are made from it and never edited.

This module holds the format alone, with no file and no shell access: the
VIEW's SQL written and read back, the documents' layout, and the snapshot
made from an outline.
"""

import hashlib
import json
import math
import re
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

from msm_plugin.lib import core, rest_paths
from msm_plugin.lib.statements import quote_identifier

METADATA_VIEW = "msm_metadata"
# The VIEW's name until it was renamed: released version files are never
# rewritten, so old releases and the servers deployed from them keep it, and
# a development script has it until msm next writes its Section 160
OLD_METADATA_VIEW = "msm_schema_diagrams"
# Every name the VIEW is read by, the one to prefer first
METADATA_VIEW_NAMES = (METADATA_VIEW, OLD_METADATA_VIEW)
SCHEMA_FORMAT = "msm-schema/1"
_SCHEMA_FORMAT_PREFIX = SCHEMA_FORMAT.split("/")[0] + "/"
CATALOG_FORMAT = "msm-catalog/1"
DIAGRAM_FORMAT = "msm-diagram/1"
SCHEMA_ROW_NAME = "schema_definition"

# The outline format the snapshot is made from (lsp-server docs/outline-format.md).
OUTLINE_FORMAT = 1

# The members of an outline schema a snapshot keeps.
SCHEMA_OBJECT_KINDS = ("tables", "views", "routines", "triggers", "events", "sequences")

# The members that say where an object is written, at every depth of a
# snapshot; the catalog leaves them out.
POSITION_MEMBERS = ("range", "selection_range", "source")
# The snapshot's member holding the objects of the schemas the project
# references (lib/references.py): [{name, origin, project?, source_hash,
# files, options, <SCHEMA_OBJECT_KINDS>, error?}]. Not the schema's own, so
# no release's catalog has it.
REFERENCED_SCHEMAS_MEMBER = "referenced_schemas"
# The members of a snapshot about the files it was made from, and the
# referenced schemas; the catalog leaves them out.
CATALOG_DROPPED = ("files", "notes", "outline_format", REFERENCED_SCHEMAS_MEMBER)
# The members whose values are the SQL's own data (table and REST options,
# REST metadata): their keys are the user's, so a `source` or `range` there
# is no position.
USER_DATA_MEMBERS = ("options", "merge_options", "metadata")

# A JSON value goes on one line of its own when it is at most this long.
_ONE_LINE_WIDTH = 160


# -----------------------------------------------------------------------------
# The documents' layout


def dump_document(document) -> str:
    """Writes a document as JSON laid out for reading and for diffs.

    A value that fits on a line stays on one; otherwise its members go on
    lines of their own, so a table, column, figure or connection is one line
    where it is short enough and a change touches the lines it changes.

    Args:
        document: The JSON value.

    Returns:
        The JSON text, without a trailing line break.
    """

    def dump(value, indent: str) -> tuple:
        """The value's text, and the width it counts as on one line."""
        # Children first, so every value is written once: a container fits on
        # a line exactly when its children each do and the whole is short.
        if not isinstance(value, (dict, list)) or not value:
            text = json.dumps(value, ensure_ascii=False)
            return text, len(text)
        inner = indent + "  "
        if isinstance(value, dict):
            parts = []
            for key, item in value.items():
                text, width = dump(item, inner)
                key_text = f"{json.dumps(key, ensure_ascii=False)}: "
                parts.append((key_text + text, len(key_text) + width))
            opening, closing = "{", "}"
        else:
            parts = [dump(item, inner) for item in value]
            opening, closing = "[", "]"
        # A child on lines of its own counts as wider than a line.
        width = 2 + sum(width for _, width in parts) + 2 * (len(parts) - 1)
        if len(indent) + width <= _ONE_LINE_WIDTH:
            return opening + ", ".join(text for text, _ in parts) + closing, width
        return (
            f"{opening}\n{inner}" + f",\n{inner}".join(text for text, _ in parts)
            + f"\n{indent}{closing}",
            _ONE_LINE_WIDTH + 1,
        )

    return dump(document, "")[0]


def dump_snapshot(document: dict) -> str:
    """Writes the development snapshot as its project file has it: JSON, a
    member or item a line, in the outline's order, with a trailing line
    break. A readable diff matters more here than a byte."""
    return json.dumps(document, indent=1, ensure_ascii=False) + "\n"


class DamagedSnapshotError(ValueError):
    """The snapshot's file is no snapshot at all: not JSON (a merge's
    conflict markers, say), or JSON of something else."""


def load_snapshot(text: str, path: str) -> dict:
    """Reads the development snapshot's project file.

    Raises:
        DamagedSnapshotError: For a file that is no snapshot. It is made
            from the development script, so it can be made again.
        ValueError: For a snapshot of another msm-schema version: one a
            newer msm wrote is not to be overwritten by an older one.
    """
    try:
        document = json.loads(text)
    except ValueError as e:
        raise DamagedSnapshotError(
            f"The schema snapshot `{path}` is not valid JSON: {e}."
        ) from e
    found = document.get("format") if isinstance(document, dict) else None
    if not isinstance(found, str) or not found.startswith(_SCHEMA_FORMAT_PREFIX):
        raise DamagedSnapshotError(f"The schema snapshot `{path}` is not a {SCHEMA_FORMAT} document.")
    if found != SCHEMA_FORMAT:
        raise ValueError(
            f"The schema snapshot `{path}` is a {found} document, which this msm "
            f"does not read (it reads {SCHEMA_FORMAT}): update msm."
        )
    return document


def catalog_document(snapshot: dict) -> dict:
    """The catalog (msm-catalog/1) of a development snapshot: its objects
    and REST part without where they are written.

    Every POSITION_MEMBERS member goes at every depth, the REST items'
    statements (lsp's `rest_statements`) with them, and the snapshot's
    CATALOG_DROPPED members; routine, trigger and event bodies stay.

    Args:
        snapshot: The msm-schema/1 document; not changed.

    Returns:
        A new document.
    """
    document = {
        key: without_place(
            value, POSITION_MEMBERS + ("statements",) if key == "rest" else POSITION_MEMBERS
        )
        for key, value in snapshot.items()
        if key not in CATALOG_DROPPED + POSITION_MEMBERS
    }
    document["format"] = CATALOG_FORMAT
    return document


def without_place(value, members=POSITION_MEMBERS):
    """An outline object (or list, or value) without the members that say
    where it is written, at every depth; the members holding what the SQL
    wrote as data (USER_DATA_MEMBERS) stay as they are, whatever their keys."""
    if isinstance(value, dict):
        return {key: member if key in USER_DATA_MEMBERS else without_place(member, members)
                for key, member in value.items()
                if key not in members}
    if isinstance(value, list):
        return [without_place(member, members) for member in value]
    return value


def schema_row(snapshot: dict) -> dict:
    """The rows' row of a development snapshot."""
    return {"name": SCHEMA_ROW_NAME, "format": SCHEMA_FORMAT, "document": snapshot}


def catalog_row(snapshot: dict) -> dict:
    """The VIEW's row of a snapshot's catalog."""
    return {"name": SCHEMA_ROW_NAME, "format": CATALOG_FORMAT,
            "document": catalog_document(snapshot)}


# -----------------------------------------------------------------------------
# The VIEW's SQL


def sql_string_literal(text: str) -> str:
    """Quotes a text as a MariaDB string literal.

    Backslashes are escaped, so the literal reads back the same in every
    sql_mode but NO_BACKSLASH_ESCAPES, which the MSM scripts do not set.
    """
    escaped = (
        text.replace("\\", "\\\\").replace("'", "\\'").replace("\0", "\\0")
    )
    return f"'{escaped}'"


def render_view_sql(rows: list, schema: Optional[str] = None) -> str:
    """Writes the CREATE statement of the metadata VIEW.

    Args:
        rows: The rows, each {name, format, document}; document is a JSON
            value or the JSON text.
        schema: The schema to name the VIEW in; None leaves it unqualified,
            as a script's Section 160 has it.

    Returns:
        The statement, ending with ";" and no line break.
    """
    view = quote_identifier(METADATA_VIEW) if schema is None else qualified_view(schema)
    head = (
        "CREATE OR REPLACE SQL SECURITY INVOKER\n"
        f"VIEW {view} (`name`, `format`, `document`) AS\n"
    )
    if not rows:
        return head + "SELECT NULL, NULL, NULL FROM DUAL WHERE FALSE;"

    selects = []
    for row in rows:
        document = row["document"]
        if not isinstance(document, str):
            document = dump_document(document)
        selects.append(
            f"SELECT {sql_string_literal(row['name'])}, "
            f"{sql_string_literal(row['format'])},\n{sql_string_literal(document)}"
        )
    return head + "\nUNION ALL\n".join(selects) + ";"


def qualified_view(schema: str, name: str = METADATA_VIEW) -> str:
    """The metadata VIEW's name in the schema, quoted."""
    return f"{quote_identifier(schema)}.{quote_identifier(name)}"


def view_text(value) -> str:
    """A column of the metadata VIEW as text, as the driver may give it bytes."""
    return value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value)


def view_document(value) -> dict:
    """A row's document read from the metadata VIEW, as a JSON object.

    Raises:
        ValueError: Where it is not JSON, or not an object.
    """
    if isinstance(value, dict):
        return value
    document = json.loads(view_text(value))
    if not isinstance(document, dict):
        raise ValueError("it is not a JSON object.")
    return document


class MetadataViewError(ValueError):
    """No metadata VIEW could be read; `missing` where the server has none
    (error 1146) under any of the names tried, so none is unreadable."""

    def __init__(self, message: str, missing: bool):
        super().__init__(message)
        self.missing = missing


# The server's error for a table or view that does not exist
_ER_NO_SUCH_TABLE = 1146


def metadata_rows(session, schema: str, formats=None, names=METADATA_VIEW_NAMES) -> tuple:
    """(the VIEW's name, its rows [{name, format, document}] as text, the
    documents unparsed, in the VIEW's order): of the first of the names the
    schema has a metadata VIEW under; only the rows of the formats given.

    Raises:
        MetadataViewError: Where none could be read, with the server's
            first error.
    """
    where = ""
    if formats:
        where = f" WHERE `format` IN ({', '.join('?' for _ in formats)})"
    first_error, missing = None, True
    for name in names:
        try:
            found = core.MsmDbExec(
                f"SELECT `name`, `format`, `document` FROM {qualified_view(schema, name)}{where}"
            ).exec(session, list(formats or [])).items
        except Exception as e:  # noqa: BLE001 - the other name is tried, then the first error told
            first_error = first_error or e
            missing = missing and getattr(e, "code", None) == _ER_NO_SUCH_TABLE
        else:
            return name, [
                {key: view_text(row[key]) for key in ("name", "format", "document")}
                for row in found
            ]
    raise MetadataViewError(str(first_error), missing) from first_error


def replace_view_row(session, schema: str, row: dict) -> None:
    """Makes the schema's metadata VIEW (under its name of today) again with
    its rows as they are, the documents' texts unchanged, and `row` last in
    place of the rows of its format.

    Raises:
        MetadataViewError: Where the VIEW cannot be read.
        Exception: The server's, where it cannot be made (no privilege).
    """
    _, rows = metadata_rows(session, schema, names=(METADATA_VIEW,))
    rows = [each for each in rows if each["format"] != row["format"]] + [row]
    # The literals escape backslashes (sql_string_literal): the session's
    # sql_mode, which the scripts' own no longer covers, must read them so
    mode = core.MsmDbExec("SELECT @@SESSION.sql_mode AS mode").exec(session).first["mode"]
    modes = [each for each in (mode or "").split(",") if each]
    plain = "NO_BACKSLASH_ESCAPES" not in (each.upper() for each in modes)
    if not plain:
        core.MsmDbExec("SET SESSION sql_mode = ?").exec(
            session, [",".join(each for each in modes if each.upper() != "NO_BACKSLASH_ESCAPES")]
        )
    try:
        core.MsmDbExec(render_view_sql(rows, schema)).exec(session)
    finally:
        if not plain:
            core.MsmDbExec("SET SESSION sql_mode = ?").exec(session, [mode])


_ESCAPES = {"0": "\0", "b": "\b", "n": "\n", "r": "\r", "t": "\t", "Z": "\x1a"}

# What a statement is scanned as: comments and quoted identifiers or strings
# are skipped, single-quoted strings are the literals (group "literal").
_TOKENS = re.compile(
    r"--(?=\s|$)[^\n]*|#[^\n]*|/\*.*?(?:\*/|\Z)"
    r"|`(?:[^`]++|``)*`|\"(?:[^\"\\]++|\\.|\"\")*\""
    r"|'(?P<literal>(?:[^'\\]++|\\.|'')*)'"
    r"|'",
    re.DOTALL,
)
_ESCAPE = re.compile(r"\\(.)|''", re.DOTALL)


def _unescape(match) -> str:
    following = match.group(1)
    if following is None:
        return "'"
    # \% and \_ keep their backslash, as the server reads them.
    if following in ("%", "_"):
        return "\\" + following
    return _ESCAPES.get(following, following)


def unescape_string(text: str) -> str:
    """The contents of a single-quoted SQL string, its escapes read as the
    server reads them."""
    return _ESCAPE.sub(_unescape, text)


def _string_literals(sql: str) -> list:
    """The string literals of a statement, in order, their contents unescaped.

    Comments, backtick-quoted identifiers and double-quoted strings are
    skipped; only single-quoted literals are returned.
    """
    literals = []
    for match in _TOKENS.finditer(sql):
        if match.group(0) == "'":
            raise ValueError("The metadata VIEW holds a string that is not closed.")
        literal = match.group("literal")
        if literal is not None:
            literals.append(unescape_string(literal))
    return literals


def parse_view_sql(sql: str, skip_formats=()) -> list:
    """Reads the rows back from the metadata VIEW's CREATE statement.

    The statement is read as render_view_sql() writes it: every row a SELECT
    of three string literals, name, format and document.

    Args:
        sql: The SQL holding the statement; comments around it are fine.
        skip_formats: The formats of rows to leave out, unparsed.

    Returns:
        The rows, each {name, format, document} with the document parsed.
        An SQL text without the statement has none.
    """
    if not any(name in sql for name in METADATA_VIEW_NAMES):
        return []
    literals = _string_literals(sql)
    if len(literals) % 3 != 0:
        raise ValueError(
            f"The `{METADATA_VIEW}` VIEW does not select a name, a format and a "
            "document as string literals in every row."
        )
    rows = []
    for index in range(0, len(literals), 3):
        name, row_format, text = literals[index : index + 3]
        if row_format in skip_formats:
            continue
        try:
            document = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(
                f"The document of the diagram row `{name}` is not valid JSON: {e}"
            )
        rows.append({"name": name, "format": row_format, "document": document})
    return rows


# -----------------------------------------------------------------------------
# The schema snapshot


class StaleSchemaError(ValueError):
    """The development script changed since the snapshot the edits are for."""


class StaleDiagramError(StaleSchemaError):
    """A diagram changed since the version a change was made against."""


def diagram_hash(document: dict) -> str:
    """The hash of a stored diagram, as its readers get it: without the
    pictures (elide_images), whose sizes still count. A caller hands it back
    as base_hash; it is opaque to them."""
    return source_hash(json.dumps(elide_images(document), sort_keys=True, ensure_ascii=False,
                                  separators=(",", ":")))


def with_hashes(rows: list) -> list:
    """The rows of the metadata VIEW, each diagram's with its hash (diagram_hash)."""
    return [
        {**row, "hash": diagram_hash(row["document"])} if row["format"] == DIAGRAM_FORMAT else row
        for row in rows
    ]


def check_diagram_hash(name: str, document: Optional[dict], base_hash: Optional[str]) -> None:
    """Refuses a change made against another version of a diagram.

    Args:
        name: The diagram's name.
        document: The stored document, or None where there is no such diagram.
        base_hash: The diagram_hash() the change was made against; None
            checks nothing.

    Raises:
        StaleDiagramError: Where the stored diagram's hash is another.
    """
    if base_hash is None:
        return
    if document is None:
        raise StaleDiagramError(f"The diagram `{name}` does not exist, so no base_hash matches.")
    stored = diagram_hash(document)
    if base_hash != stored:
        raise StaleDiagramError(
            f"The diagram `{name}` changed since the version the change was made against "
            f"(`{base_hash}`, now `{stored}`): read it again and redo the change."
        )


def source_hash(text: str) -> str:
    """The hash a snapshot records of the SQL it was made from."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _covering_unique_key(table: dict, columns: list) -> bool:
    """Whether a primary or unique key of the table has exactly these columns."""
    wanted = sorted(column.lower() for column in columns)
    for index in table.get("indexes", []):
        if index.get("kind") in ("primary", "unique") and wanted == sorted(
            column.lower() for column in index.get("columns", [])
        ):
            return True
    return False


def _add_relationship_members(table: dict) -> None:
    """Adds what a diagram draws a foreign key with, derived from the SQL.

    The members mean what MySQL Workbench's do, so a diagram draws them as
    Workbench did. many: whether more than one row may refer to the same
    parent row, so no primary or unique key covers exactly the foreign key's
    columns. referenced_mandatory: whether every row has to refer to a parent
    row, so none of the columns is nullable. mandatory: whether a parent row
    needs a child row, which SQL cannot state; True, Workbench's default.
    """
    nullable = {
        column["name"].lower(): column.get("nullable", True)
        for column in table.get("columns", [])
    }
    for foreign_key in table.get("foreign_keys", []):
        columns = foreign_key.get("columns", [])
        foreign_key["many"] = not _covering_unique_key(table, columns)
        foreign_key["mandatory"] = True
        foreign_key["referenced_mandatory"] = bool(columns) and not any(
            nullable.get(column.lower(), True) for column in columns
        )


def name_foreign_keys(table: dict) -> None:
    """Gives every foreign key the SQL leaves unnamed the name MariaDB gives it.

    A diagram's connection names its foreign key, so each needs one. A
    foreign key with neither a CONSTRAINT name nor an index name is named
    `<table>_ibfk_<n>` by InnoDB, n one more than the highest such number the
    table has so far (ha_innodb.cc: dict_table_get_foreign_id), so 1, 2, ...
    in a CREATE TABLE, continued by each ALTER TABLE. The outline lists them
    in that order. Such a name is marked ``generated_name``, as the SQL does
    not have it.
    """
    prefix = f"{table['name']}_ibfk_"
    foreign_keys = table.get("foreign_keys", [])
    # A name the SQL gives one already is not given to another.
    taken = {fk["name"].lower() for fk in foreign_keys if fk.get("name") is not None}
    used = 0
    for foreign_key in foreign_keys:
        if foreign_key.get("name") is None:
            used += 1
            while f"{prefix}{used}".lower() in taken:
                used += 1
            foreign_key["name"] = f"{prefix}{used}"
            foreign_key["generated_name"] = True


def same_name(a, b) -> bool:
    """Whether two names are the same, ignoring case; never for a non-name."""
    return isinstance(a, str) and isinstance(b, str) and a.lower() == b.lower()


# MySQL 8's utf8mb4 collations on UCA 9.0.0 (`utf8mb4_0900_ai_ci`,
# `utf8mb4_de_pb_0900_ai_ci`, ...). MariaDB accepts them from 11.4.5 only, and
# refuses them before, the 10.11 the MariaDB Shell supports among them.
MYSQL_COLLATION_MARKER = "_0900_"

# The MariaDB collation that sorts and compares exactly as each generic one,
# from 10.10 on: the same weights for every character of the BMP and NO PAD,
# checked on 13.1.1. The language-specific ones have a
# utf8mb4_uca1400_<language>_nopad_* counterpart instead.
_MARIADB_COLLATIONS = {
    "utf8mb4_0900_ai_ci": "utf8mb4_uca1400_nopad_ai_ci",
    "utf8mb4_0900_as_ci": "utf8mb4_uca1400_nopad_as_ci",
    "utf8mb4_0900_as_cs": "utf8mb4_uca1400_nopad_as_cs",
    "utf8mb4_0900_bin": "utf8mb4_nopad_bin",
}


def mysql_collation_warnings(schema_document: dict) -> list:
    """Warnings about the MySQL-only collations an msm-schema/1 snapshot's
    schema, tables and columns name, as the language server read them: a
    deployment of such a script fails on MariaDB before 11.4.5.

    Returns:
        One message per place, each naming the MariaDB collation to use
        where there is one; none where every collation is MariaDB's.
    """

    places = [("The schema", (schema_document.get("options") or {}).get("collation"))]
    for table in schema_document.get("tables", []):
        name = table.get("name")
        places.append((f"Table `{name}`", (table.get("options") or {}).get("collation")))
        places += [
            (f"Column `{name}`.`{column.get('name')}`", column.get("collation"))
            for column in table.get("columns", [])
        ]

    found = []
    for where, collation in places:
        lowered = collation.lower() if isinstance(collation, str) else ""
        if MYSQL_COLLATION_MARKER not in lowered:
            continue
        replacement = _MARIADB_COLLATIONS.get(lowered)
        instead = (
            f"use {replacement}, which sorts and compares the same"
            if replacement else "use the utf8mb4_uca1400_*_nopad_* collation of its language"
        )
        found.append(
            f"{where} uses {collation}, a MySQL collation that MariaDB before 11.4.5 "
            f"refuses; {instead}."
        )
    return found


def schema_document_from_outline(
    outline: dict,
    schema_name: str,
    files: list,
    hash_value: str,
) -> dict:
    """Makes the msm-schema/1 snapshot from an outline of the development script.

    The objects of the outline's schema of that name are kept as the outline
    writes them, together with the objects of the part of the script that
    names no schema (before the first USE); the caller leaves the diagrams
    VIEW out of the outlined script. Foreign keys get the members a
    diagram draws them with (see _add_relationship_members), and a foreign key
    that leaves its schema out names this one.

    Args:
        outline: The outline, as the binary writes it.
        schema_name: The project's schema, its substitutions at their defaults.
        files: The files the positions are in: the development script first,
            then each of the outline's includes in order, each a path
            relative to the project's development folder. An object's
            ``source`` n is files[n + 1].
        hash_value: The source_hash() of the SQL the snapshot stands for.

    Returns:
        The document.
    """
    if outline.get("format") != OUTLINE_FORMAT:
        raise ValueError(
            f"The language server writes outline format {outline.get('format')}, "
            f"msm reads format {OUTLINE_FORMAT}."
        )

    document = {
        "format": SCHEMA_FORMAT,
        "schema": schema_name,
        "outline_format": OUTLINE_FORMAT,
        "source_hash": hash_value,
        "files": files,
        "options": {},
    }
    for kind in SCHEMA_OBJECT_KINDS:
        document[kind] = []

    for schema in outline.get("schemas", []):
        name = schema.get("name")
        if name is not None:
            if not same_name(name, schema_name):
                continue
            document["options"] = schema.get("options", {})
            for key in ("range", "selection_range"):
                if key in schema:
                    document[key] = schema[key]
        for kind in SCHEMA_OBJECT_KINDS:
            document[kind].extend(schema.get(kind, []))

    for table in document["tables"]:
        name_foreign_keys(table)
        _add_relationship_members(table)

    document["rest"] = outline.get("rest", {})
    document["notes"] = outline.get("notes", [])
    return document


def unread_statements(outline: dict) -> list:
    """The outline's notes on statements it did not apply.

    A statement with a syntax error, an ALTER TABLE of a table the script
    does not create, an include that cannot be read and so on is left out of
    the outline, so a snapshot made from it would silently miss what it
    defines. The language server says so with each note's ``applied``; a
    binary from before that member is judged by its message.
    """
    return [
        note
        for note in outline.get("notes", [])
        if (not note["applied"] if "applied" in note else "not read" in note.get("message", ""))
    ]


def refuse_unread(outline: dict, name: str, consequence: str = "") -> None:
    """Refuses an outline with statements it did not apply (unread_statements).

    Args:
        outline: The outline.
        name: The file it is of, for the message.
        consequence: What follows, for the message (", so ...").

    Raises:
        ValueError: Naming the first ten such statements.
    """
    unread = unread_statements(outline)
    if unread:
        details = "; ".join(unread_note_text(note) for note in unread[:10])
        raise ValueError(
            f"{len(unread)} statement(s) of `{name}` were not applied{consequence}: {details}"
        )


def unread_note_text(note: dict) -> str:
    """A note of unread_statements as told: with its line, but for a note on
    an included statement, whose message starts with its file and line."""
    if "source" in note or "start" not in note:
        return note["message"]
    return f"line {note['start']['line'] + 1}: {note['message']}"


# -----------------------------------------------------------------------------
# Diagrams


def validate_diagram(document) -> None:
    """Checks that a document is an msm-diagram/1 diagram.

    Raises:
        ValueError: Naming what is wrong.
    """
    if not isinstance(document, dict):
        raise ValueError("A diagram has to be a JSON object.")
    if document.get("format") != DIAGRAM_FORMAT:
        raise ValueError(f"A diagram has the format `{DIAGRAM_FORMAT}`.")
    name = document.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A diagram needs a name.")
    if name == SCHEMA_ROW_NAME:
        raise ValueError(f"`{SCHEMA_ROW_NAME}` is the name of the schema row.")
    for member in ("layers", "figures", "connections"):
        if not isinstance(document.get(member), list):
            raise ValueError(f"A diagram's `{member}` has to be a list.")
    if "pageSettings" in document:
        check_page_settings(document["pageSettings"])
    for option in DIAGRAM_OPTIONS:
        if option in document and not isinstance(document[option], bool):
            raise ValueError(f"A diagram's `{option}` has to be a boolean.")


TABLE_FIGURE = "TableFigure"
VIEW_FIGURE = "ViewFigure"
ROUTINE_GROUP_FIGURE = "RoutineGroupFigure"
EVENT_GROUP_FIGURE = "EventGroupFigure"
SEQUENCE_FIGURE = "SequenceFigure"
# A note's text and an image embedded as a data URL: msm keeps them as they
# are, the schema has no say in them.
NOTE_FIGURE = "NoteFigure"
IMAGE_FIGURE = "ImageFigure"
# A REST object Section 180 creates, keyed by restService, restSchema and
# restObject (the paths as Section 180 writes them). The schema snapshot's
# `rest` tells whether the object is still there.
REST_OBJECT_FIGURE = "RestObjectFigure"
# A card figure stands upright on the page where its `upright` is true, or
# missing for a REST object figure; any other lies flat. An upright card
# covers width x `depth` of the page (UPRIGHT_DEPTH where `depth` is
# missing), and its `height` is how high it stands. Agreed with the VS Code
# extension, which draws it.
UPRIGHT_DEPTH = 20

# The member of a table in catalog() listing its triggers, for the card.
TABLE_TRIGGERS = "triggers"

# The colours new figures get, Workbench's.
FIGURE_COLOR = "#98BFDA"
VIEW_FIGURE_COLOR = "#FEDE58"
ROUTINE_FIGURE_COLOR = "#98D8A5"
# Workbench has neither: msm's own.
EVENT_FIGURE_COLOR = "#F5C39A"
SEQUENCE_FIGURE_COLOR = "#C9B8E8"
NOTE_FIGURE_COLOR = "#FEFDED"
# The colour of a new figure of another schema's table, view or sequence
# (referenced_schemas), whatever its kind
REFERENCED_FIGURE_COLOR = "#D0D3D8"
LAYER_COLOR = "#F0F1FE"
# The names of the group figures msm adds to a diagram.
ROUTINE_GROUP_NAME = "Routines"
EVENT_GROUP_NAME = "Events"


def routine_label(routine: dict) -> str:
    """The row a routine group figure shows for a routine: its name with the
    parameters' types, and what a function returns."""
    parameters = ", ".join(
        parameter.get("type") or "" for parameter in routine.get("parameters") or []
    )
    label = f"{routine.get('name', '')}({parameters})"
    if routine.get("returns"):
        label += f": {routine['returns']}"
    return label


def event_label(event: dict) -> str:
    """The row an event group figure shows for an event: its name and schedule."""
    schedule = event.get("schedule")
    return f"{event.get('name', '')} {schedule}" if schedule else event.get("name", "")


def sequence_rows(sequence: dict) -> list:
    """The rows a sequence figure shows, as the VS Code extension's modeler
    draws them: the type, START WITH and INCREMENT BY, BIGINT and 1 where
    the CREATE SEQUENCE does not write them (the server's default type and
    increment; its START is then MINVALUE, or MAXVALUE for a negative
    INCREMENT, which the card does not work out)."""
    return [
        sequence.get("type") or "BIGINT",
        f"START WITH {sequence.get('start') or 1}",
        f"INCREMENT BY {sequence.get('increment') or 1}",
    ]


# The figure flags that decide which parts of a card show
SECTION_FLAGS = ("expanded", "columnsExpanded", "indicesExpanded", "foreignKeysExpanded",
                 "triggersExpanded")


# The diagram's own options for every card on it, top-level members of the
# document, with the value a diagram without the member has: whether table
# cards have an Indexes and a Foreign Keys section at all, and whether the
# sections of table and view cards show their heading (without, a separator
# line parts them and a closed section is left out). Agreed with the VS Code
# extension, which draws them.
DIAGRAM_OPTIONS = {"showIndexes": False, "showForeignKeys": False, "showSectionNames": True}


def diagram_options(document: Optional[dict]) -> dict:
    """The diagram's options (DIAGRAM_OPTIONS), a missing or non-boolean
    member taking its default; document may be the options alone."""
    document = document or {}
    return {
        option: document[option] if isinstance(document.get(option), bool) else default
        for option, default in DIAGRAM_OPTIONS.items()
    }


def _table_sections(table: dict, figure: dict, options: dict) -> list:
    """The table card's sections, each (members, open): the columns and
    triggers open unless collapsed, the indexes and foreign keys open where
    expanded (Workbench's defaults, the triggers shown like the columns).
    The indexes and the foreign keys are there only where the diagram's
    options (diagram_options) show them."""
    sections = [(len(table.get("columns", [])), figure.get("columnsExpanded") is not False)]
    if options["showIndexes"]:
        sections.append((len(table.get("indexes", [])), figure.get("indicesExpanded") is True))
    if options["showForeignKeys"]:
        sections.append(
            (len(table.get("foreign_keys", [])), figure.get("foreignKeysExpanded") is True)
        )
    sections.append(
        (len(table.get(TABLE_TRIGGERS, [])), figure.get("triggersExpanded") is not False)
    )
    return sections


@dataclass(frozen=True)
class FigureKind:
    """A kind of figure that shows objects of the snapshot, and what its
    card shows of them.

    Attributes:
        object: What one of its objects is called: an edit's member naming
            it (rename_<object>) and the word in messages.
        key: The figure's member naming what it shows: the object's name
            (Workbench's link key as well), or for a group the names listed
            (Workbench links the group instead, ``routineGroup``).
        objects: The snapshot list the objects are in, a catalog() key.
        many: Whether the figure lists several objects (a routine group).
        color: The colour a new figure gets.
        rows: The card's rows for the object (or the objects), a text each.
        sections: Each section of the card, (members, open), for the
            object(s), the figure's flags and the diagram's options
            (diagram_options), see card_body.
        group_name: The name of the group figure msm adds (many only).
        optional_headings: Whether the diagram's showSectionNames applies
            to the card (card_body); the others always show their headings.
    """

    object: str
    key: str
    objects: str
    many: bool
    color: str
    rows: Callable
    sections: Callable
    group_name: str = ""
    optional_headings: bool = False


FIGURE_KINDS = {
    TABLE_FIGURE: FigureKind(
        "table", "table", "tables", False, FIGURE_COLOR,
        # The triggers' rows as well (name, timing and events), so the card
        # is wide enough for them.
        rows=lambda table: [
            column.get("name", "") + (column.get("type") or "")
            for column in table.get("columns", [])
        ] + [
            " ".join((trigger.get("name", ""), trigger.get("timing") or "",
                      trigger.get("events") or ""))
            for trigger in table.get(TABLE_TRIGGERS, [])
        ],
        sections=_table_sections,
        optional_headings=True,
    ),
    VIEW_FIGURE: FigureKind(
        "view", "view", "views", False, VIEW_FIGURE_COLOR,
        rows=lambda view: [str(column) for column in view.get("columns") or []],
        sections=lambda view, figure, options: [
            (len(view.get("columns") or []), figure.get("columnsExpanded") is not False)
        ],
        optional_headings=True,
    ),
    ROUTINE_GROUP_FIGURE: FigureKind(
        "routine", "routines", "routines", True, ROUTINE_FIGURE_COLOR,
        rows=lambda routines: [routine_label(routine) for routine in routines],
        sections=lambda routines, figure, options: [(len(routines), True)],
        group_name=ROUTINE_GROUP_NAME,
    ),
    EVENT_GROUP_FIGURE: FigureKind(
        "event", "events", "events", True, EVENT_FIGURE_COLOR,
        rows=lambda events: [event_label(event) for event in events],
        sections=lambda events, figure, options: [(len(events), True)],
        group_name=EVENT_GROUP_NAME,
    ),
    SEQUENCE_FIGURE: FigureKind(
        "sequence", "sequence", "sequences", False, SEQUENCE_FIGURE_COLOR,
        rows=sequence_rows,
        sections=lambda sequence, figure, options: [(len(sequence_rows(sequence)), True)],
    ),
}


def figure_type(figure: dict) -> str:
    """A figure's type: a table (the default), a view, a sequence, a group
    of routines or events, or something msm leaves alone."""
    return figure.get("type") or TABLE_FIGURE


def card_body(kind: FigureKind, objects, figure: dict, options: Optional[dict]) -> tuple:
    """What a card of this kind shows on a diagram with these options (see
    diagram_options; the missing ones a new diagram's): (sections, headings),
    each section (members, open) and headings whether they show. A section
    with members shows its heading, and its rows where open; an empty one
    takes no room. Without headings only the open sections with members
    show."""
    options = diagram_options(options)
    return (kind.sections(objects, figure, options),
            options["showSectionNames"] or not kind.optional_headings)


def figure_kind(figure: dict) -> Optional[FigureKind]:
    """The kind of a figure that shows snapshot objects; None for a note, an
    image or a type msm does not know."""
    return FIGURE_KINDS.get(figure_type(figure))


def is_number(value) -> bool:
    """Whether a document's value is a number (a bool is none)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_upright(figure: dict) -> bool:
    """Whether a figure's card stands upright on the page: its `upright`,
    else its kind's default (a REST object stands, the others lie flat)."""
    upright = figure.get("upright")
    if isinstance(upright, bool):
        return upright
    return figure_type(figure) == REST_OBJECT_FIGURE


def new_id(taken: set) -> str:
    """A new figure, layer or connection id, not among those taken; it joins them."""
    while True:
        new = str(uuid.uuid4())
        if new not in taken:
            taken.add(new)
            return new


def layer_box(layer: dict) -> Optional[tuple]:
    """A layer's (left, top, right, bottom) on the page; None where its
    rectangle is not four numbers."""
    if not all(is_number(layer.get(key)) for key in ("left", "top", "width", "height")):
        return None
    return (layer["left"], layer["top"], layer["left"] + layer["width"],
            layer["top"] + layer["height"])


# The papers a diagram's pages may have: (width, height) in mm, portrait
PAPER_SIZES = {
    "A3": (297.0, 420.0),
    "A4": (210.0, 297.0),
    "A5": (148.0, 210.0),
    "Letter": (216.0, 279.0),
    "Legal": (216.0, 356.0),
    "Tabloid": (279.0, 432.0),
}
PAGE_ORIENTATIONS = ("portrait", "landscape")
_PAGE_MARGINS = ("marginLeft", "marginTop", "marginRight", "marginBottom")
# A diagram's pageSettings where it has none, or a member it leaves out:
# Workbench's (app.PageSettings), margins in mm, scale in diagram units per
# mm. Agreed with the VS Code extension, which draws the pages.
DEFAULT_PAGE_SETTINGS = {
    "paper": "A4",
    "orientation": "portrait",
    "marginLeft": 6.35,
    "marginTop": 6.35,
    "marginRight": 6.35,
    "marginBottom": 14.46,
    "scale": 5.0,
}


def page_settings(document: Optional[dict]) -> dict:
    """The diagram's page settings, DEFAULT_PAGE_SETTINGS for what it leaves
    out (check_page_settings tells whether the rest is right)."""
    return _with_page_defaults((document or {}).get("pageSettings"))


def _with_page_defaults(settings) -> dict:
    settings = settings if isinstance(settings, dict) else {}
    return {key: settings.get(key, default) for key, default in DEFAULT_PAGE_SETTINGS.items()}


def check_page_settings(settings) -> None:
    """Checks a diagram's pageSettings: members it does not know are kept
    as they are.

    Raises:
        ValueError: Naming what is wrong.
    """
    if not isinstance(settings, dict):
        raise ValueError("pageSettings has to be an object.")
    full = _with_page_defaults(settings)
    if not isinstance(full["paper"], str) or full["paper"] not in PAPER_SIZES:
        raise ValueError(f"pageSettings' paper has to be one of {', '.join(PAPER_SIZES)}.")
    if full["orientation"] not in PAGE_ORIENTATIONS:
        raise ValueError(
            f"pageSettings' orientation has to be one of {', '.join(PAGE_ORIENTATIONS)}.")
    for margin in _PAGE_MARGINS:
        if not _is_finite(full[margin]) or full[margin] < 0:
            raise ValueError(f"pageSettings' {margin} has to be a number of mm, 0 or more.")
    if not _is_finite(full["scale"]) or full["scale"] <= 0:
        raise ValueError("pageSettings' scale has to be a positive number.")
    if min(_printable(full)) <= 0:
        raise ValueError("pageSettings' margins leave nothing of the paper to print on.")


def _is_finite(value) -> bool:
    return is_number(value) and math.isfinite(value)


def _printable(settings: dict) -> tuple:
    width, height = PAPER_SIZES[settings["paper"]]
    if settings["orientation"] == "landscape":
        width, height = height, width
    return (
        (width - settings["marginLeft"] - settings["marginRight"]) * settings["scale"],
        (height - settings["marginTop"] - settings["marginBottom"]) * settings["scale"],
    )


def printable_size(document: Optional[dict]) -> tuple:
    """The (width, height) of a page's printable area in diagram units: the
    pages tile the diagram from its top left corner. Settings
    check_page_settings refuses, as a hand-edited project file may store,
    count as DEFAULT_PAGE_SETTINGS."""
    settings = page_settings(document)
    try:
        check_page_settings(settings)
    except ValueError:
        settings = DEFAULT_PAGE_SETTINGS
    return _printable(settings)


def page_count(document: dict) -> tuple:
    """The diagram's pages, (across, down), as its width and height give
    them: rounded, at least 1."""
    return _page_count((document.get("width"), document.get("height")), document, round)


def pages_covered(document: dict) -> tuple:
    """The whole pages, (across, down), the diagram's width and height
    cover: a size between whole pages, as one stored before them, rounded
    up; at least 1."""
    return _page_count((document.get("width"), document.get("height")), document, _ceil)


def _page_count(sizes: tuple, document: dict, whole: Callable) -> tuple:
    """The pages (across, down) that sizes take on the diagram's pages, made
    whole by whole (round, or _ceil to cover them), at least 1."""
    return tuple(
        max(1, whole(size / page)) if is_number(size) else 1
        for size, page in zip(sizes, printable_size(document))
    )


def _ceil(pages: float) -> int:
    """Whole pages that cover a size, a float's error left aside."""
    return math.ceil(pages - 1e-9)


def set_page_count(document: dict, across: int, down: int) -> None:
    """Sizes the diagram to so many pages across and down."""
    width, height = printable_size(document)
    document["width"], document["height"] = float(across * width), float(down * height)


def pages_needed(document: dict, boxes: list, margin: float) -> tuple:
    """The fewest pages, (across, down), that cover boxes ((left, top,
    right, bottom) on the page) with a margin."""
    if not boxes:
        return 1, 1
    right = max(box[2] for box in boxes) + margin
    bottom = max(box[3] for box in boxes) + margin
    return _page_count((right, bottom), document, _ceil)


def grow_page(diagram: dict, boxes: list, margin: float) -> None:
    """Grows a diagram (width, height) to whole pages (printable_size) that
    cover boxes ((left, top, right, bottom) on the page) with a margin; it
    never shrinks, and a size between whole pages, as one stored before
    them, is rounded up."""
    set_page_count(diagram, *map(max, pages_covered(diagram), pages_needed(diagram, boxes, margin)))


def footprint(figure: dict) -> tuple:
    """The (width, height) a figure covers on the page: an upright card
    covers its depth."""
    width, height = (
        value if is_number(value) else 0
        for value in (figure.get("width"), figure.get("height"))
    )
    if is_upright(figure):
        depth = figure.get("depth")
        height = depth if is_number(depth) else UPRIGHT_DEPTH
    return width, height


# The snapshot's member saying whether the mariadb-lsp that made it outlines
# the REST definition as msm needs (lsp.outlines_rest)
REST_OUTLINE_MEMBER = "rest_outline"


def rest_objects(schema_document: dict) -> Optional[set]:
    """The rest_paths.object_key()s of the REST objects the snapshot's Section
    180 creates; None where its REST part cannot tell: a snapshot made
    without a mariadb-lsp that outlines REST as msm needs (REST_OUTLINE_MEMBER
    not true), whose REST part can be empty or put an object under the wrong
    schema."""
    if schema_document.get(REST_OUTLINE_MEMBER) is not True:
        return None
    return {
        rest_paths.object_key(
            service.get("path") or "", schema.get("path") or "", item.get("path") or ""
        )
        for service in (schema_document.get("rest") or {}).get("services") or []
        for schema in service.get("schemas") or []
        for item in schema.get("objects") or []
    }


def figure_rest_object_key(figure: dict) -> tuple:
    """The rest_paths.object_key() of the REST object a figure shows."""
    return rest_paths.object_key(*(
        value if isinstance(value := figure.get(member), str) else ""
        for member in ("restService", "restSchema", "restObject")
    ))


def is_table_figure(figure: dict) -> bool:
    """Whether a diagram figure shows a table (the default type)."""
    return figure_type(figure) == TABLE_FIGURE


def figure_object_name(figure: dict) -> str:
    """The name of the table, view or sequence a figure shows, as written;
    the figure's own name for every other kind."""
    kind = figure_kind(figure)
    if kind is not None and not kind.many:
        return figure.get(kind.key) or _unqualified_name(figure)
    return figure.get("name") or ""


def _unqualified_name(figure: dict) -> str:
    """A figure's own name without the `schema.` its `schema` puts before
    it (figure_label), for a figure that leaves out the member naming its
    object."""
    name = figure.get("name") or ""
    schema = figure.get("schema")
    if (
        isinstance(schema, str) and schema and isinstance(name, str)
        and name.lower().startswith(schema.lower() + ".")
    ):
        return name[len(schema) + 1:]
    return name


def figure_table(figure: dict) -> str:
    """The lower-case name of the table a figure shows, without its schema."""
    return (figure.get("table") or _unqualified_name(figure)).lower()


def figure_schema(figure: dict, schema_name) -> Optional[str]:
    """The lower-case name of the other schema whose table, view or sequence
    a figure shows (its `schema`, one of the snapshot's referenced_schemas);
    None for one of the project's own schema: `schema` missing, empty or the
    project's own name. A group figure always lists the project's own
    routines or events."""
    kind = figure_kind(figure)
    other = figure.get("schema")
    if kind is None or kind.many or not isinstance(other, str) or not other:
        return None
    if schema_name is not None and same_name(other, schema_name):
        return None
    return other.lower()


def table_key(schema: Optional[str], name: str) -> tuple:
    """A table's key across the project's schema and its referenced ones:
    (the lower-case other schema or None for the project's own, the
    lower-case name)."""
    return (schema.lower() if schema is not None else None, (name or "").lower())


def figure_table_key(figure: dict, schema_name) -> tuple:
    """The table_key() of the table a figure shows."""
    return (figure_schema(figure, schema_name), figure_table(figure))


def figure_label(figure: dict, schema_name, objects=None) -> str:
    """The name msm gives a figure, which edits find it by and its card
    shows as its title: the object it shows (as objects, its
    figure_objects, spells it where given), `schema.name` for one of
    another schema; a group's, a note's or an image's own name."""
    kind = figure_kind(figure)
    if kind is None or kind.many:
        return figure.get("name") or ""
    name = (objects or {}).get("name") or figure_object_name(figure)
    if figure_schema(figure, schema_name) is not None:
        return f"{figure['schema']}.{name}"
    return name


def figure_members(figure: dict) -> list:
    """The names of the objects a group figure (routines, events) lists, as
    written; none for other figures."""
    kind = figure_kind(figure)
    if kind is None or not kind.many:
        return []
    return [name for name in figure.get(kind.key) or [] if isinstance(name, str)]


def elide_images(document: dict) -> dict:
    """A copy of a diagram document without the pictures of its image
    figures: each `image` (a data URL of up to hundreds of KB) is replaced
    by `image_size`, its length. For a reader that cannot use the bytes."""
    figures = []
    for figure in document.get("figures", []):
        picture = figure.get("image")
        if isinstance(picture, str):
            figure = {key: value for key, value in figure.items() if key != "image"}
            figure["image_size"] = len(picture)
        figures.append(figure)
    return {**document, "figures": figures}


def elide_row_images(rows: list) -> list:
    """The rows of the metadata VIEW with the diagrams' pictures left out,
    see elide_images."""
    return [
        {**row, "document": elide_images(row["document"])}
        if row["format"] == DIAGRAM_FORMAT else row
        for row in rows
    ]


def keep_images(document: dict, stored: Optional[dict]) -> None:
    """Gives an image figure that comes without its picture the one the
    stored diagram holds for the figure of the same id, in place."""
    pictures = {
        figure.get("id"): figure["image"]
        for figure in (stored or {}).get("figures", [])
        if isinstance(figure.get("image"), str) and figure.get("id")
    }
    for figure in document.get("figures", []):
        if figure_type(figure) == IMAGE_FIGURE and not figure.get("image"):
            if figure.get("id") in pictures:
                figure["image"] = pictures[figure["id"]]


def catalog(schema_document: dict) -> dict:
    """The snapshot's tables, views, routines, events and sequences by their
    lower-case name; a table with triggers lists them as TABLE_TRIGGERS."""
    objects = {
        kind: {item["name"].lower(): item for item in schema_document.get(kind, [])}
        for kind in dict.fromkeys(each.objects for each in FIGURE_KINDS.values())
    }
    tables = objects["tables"]
    by_table = {}
    for trigger in schema_document.get("triggers", []):
        by_table.setdefault((trigger.get("table") or "").lower(), []).append(trigger)
    for name, triggers in by_table.items():
        if name in tables:
            # A copy: the snapshot's table stays as the outline has it.
            tables[name] = {**tables[name], TABLE_TRIGGERS: triggers}
    return objects


class Catalogs:
    """The catalog() of the project's own schema (key None) and of each of
    the snapshot's referenced schemas (key: its lower-case name; an entry
    with `error` with the objects it kept), each built when first asked
    for: most diagrams show none of another schema.

    Attributes:
        entries: The snapshot's referenced schema entries, see
            referenced_entries.
        unread: The lower-case names of the referenced schemas that could
            not be read (`error`): their figures are kept, whatever their
            objects.
    """

    def __init__(self, schema_document: dict):
        self.entries = referenced_entries(schema_document)
        self.unread = {name for name, entry in self.entries.items() if "error" in entry}
        self._built = {None: catalog(schema_document)}

    def get(self, schema: Optional[str]) -> Optional[dict]:
        """The catalog of a schema (None for the project's own), or None for
        one that is no referenced schema."""
        if schema not in self._built:
            entry = self.entries.get(schema)
            if entry is None:
                return None
            self._built[schema] = catalog(_readable_entry(entry))
        return self._built[schema]

    def table(self, key: tuple) -> Optional[dict]:
        """The table of a table_key(), or None."""
        found = self.get(key[0])
        return None if found is None else found["tables"].get(key[1])


def _readable_entry(entry: dict) -> dict:
    """A referenced schema's entry with what catalog() and the connections
    cannot read left out: objects and foreign keys that are no object with
    a name, a key whose `references` is no object. An entry is kept from
    the snapshot file as it is while current, and the file may have been
    edited by hand."""
    def named(items) -> list:
        if not isinstance(items, list):
            return []
        return [item for item in items
                if isinstance(item, dict) and isinstance(item.get("name"), str)]

    readable = {kind: named(entry.get(kind)) for kind in SCHEMA_OBJECT_KINDS}
    readable["triggers"] = [
        trigger for trigger in readable["triggers"]
        if isinstance(trigger.get("table") or "", str)
    ]
    readable["tables"] = [
        {**table, "foreign_keys": [
            key for key in named(table.get("foreign_keys"))
            if isinstance(key.get("references") or {}, dict)
        ]}
        for table in readable["tables"]
    ]
    return readable


def referenced_entries(schema_document: dict) -> dict:
    """The snapshot's referenced schema entries by lower-case name."""
    found = {}
    for entry in schema_document.get(REFERENCED_SCHEMAS_MEMBER) or []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            found.setdefault(entry["name"].lower(), entry)
    return found


def figure_objects(figure: dict, catalogs, schema_name=None):
    """What of the snapshot a figure shows: the table, view or sequence (of
    its schema, see figure_schema), the routines or events a group lists
    (those the schema has), or None for a figure of nothing the snapshot
    has, a note or an image.

    Args:
        figure: The figure.
        catalogs: The Catalogs of the snapshot, or a dict of the same keys.
        schema_name: The snapshot's schema.
    """
    kind = figure_kind(figure)
    if kind is None:
        return None
    schema_catalog = catalogs.get(figure_schema(figure, schema_name))
    if schema_catalog is None:
        return None
    objects = schema_catalog[kind.objects]
    if kind.many:
        found = [
            objects[name.lower()] for name in figure_members(figure) if name.lower() in objects
        ]
        return found or None
    return objects.get(figure_object_name(figure).lower())


def foreign_key_parent(foreign_key: dict, holder: Optional[str], schema_name) -> tuple:
    """The table_key() of the table a foreign key references, the table a
    connection draws it to.

    Args:
        foreign_key: The key, as the outline writes it.
        holder: The schema of the table holding the key, as table_key()
            has it: None for the project's own. A key whose `references`
            name no schema points into it.
        schema_name: The snapshot's (the project's) schema.
    """
    references = foreign_key.get("references") or {}
    other = references.get("schema")
    if other is None or other == "":
        schema = holder
    elif schema_name is not None and same_name(other, schema_name):
        schema = None
    else:
        schema = other
    return table_key(schema, references.get("table") or "")


def _match_connections(
    connections: list, figures: dict, catalogs: Catalogs, schema_name, own_objects: bool = True
) -> list:
    """Matches the connections to the foreign keys they draw (see
    reconcile_diagram).

    Args:
        connections: The diagram's connections, in order.
        figures: The figures kept, by id.
        catalogs: The Catalogs of the snapshot: a connection from a figure
            of one of its unread schemas is kept as it is.
        schema_name: The snapshot's schema.
        own_objects: False keeps a connection from a figure of the own
            schema as it is, as one from an unread schema.

    Returns:
        (connection, foreign key name, child table name) for each connection
        matched, in the order of the connections.
    """
    matched = [None] * len(connections)
    unmatched, taken = [], set()

    def match(index, pair, child, foreign_key):
        matched[index] = (connections[index], foreign_key["name"], child["name"])
        taken.add((*pair, foreign_key["name"].lower()))

    # First by name: the key of the connection's name, if it still joins
    # the two tables.
    for index, connection in enumerate(connections):
        start = figures.get(connection.get("startFigure"))
        end = figures.get(connection.get("endFigure"))
        if not (start and end and is_table_figure(start) and is_table_figure(end)):
            continue
        holder = figure_schema(start, schema_name)
        if holder in catalogs.unread or (holder is None and not own_objects):
            matched[index] = (
                connection, connection.get("foreignKey"), connection.get("table")
            )
            continue
        child = catalogs.table(figure_table_key(start, schema_name))
        parent = figure_table_key(end, schema_name)
        if child is None:
            continue
        pair = (connection.get("startFigure"), connection.get("endFigure"))
        foreign_key = next(
            (
                key for key in child.get("foreign_keys", [])
                if same_name(key.get("name"), connection.get("foreignKey"))
            ),
            None,
        )
        if (
            foreign_key is not None
            and foreign_key_parent(foreign_key, holder, schema_name) == parent
        ):
            match(index, pair, child, foreign_key)
        else:
            unmatched.append((index, pair, holder, child, parent))
    # Then by definition: a key between the two tables that no connection
    # between the two figures draws yet.
    for index, pair, holder, child, parent in unmatched:
        foreign_key = next(
            (
                key for key in child.get("foreign_keys", [])
                if (*pair, key["name"].lower()) not in taken
                and foreign_key_parent(key, holder, schema_name) == parent
            ),
            None,
        )
        if foreign_key is not None:
            match(index, pair, child, foreign_key)
    return [item for item in matched if item is not None]


def reconcile_diagram(diagram: dict, schema_document: dict, own_objects: bool = True) -> bool:
    """Drops the figures and connections of objects the schema no longer has.

    A table figure shows a table, a view figure a view, a sequence figure a
    sequence, of the project's schema or, with `schema`, of one of the
    snapshot's referenced schemas (a figure of a schema that is no longer
    one goes; every figure of one that could not be read, `error`, stays,
    and so do the connections from its tables). A group figure lists
    routines or events, losing the ones
    the schema no longer has and going with the last of them. A REST object
    figure goes with its object, where the snapshot's REST part can tell
    (rest_objects). Figures of other types are left alone. New objects are
    not added: placing them is up to the user or the layout.

    A connection draws a foreign key of the table of its start figure (the
    child) that references the table of its end figure (the parent), in
    whichever of the schemas each is. It is
    matched to the key by its definition, not by its name alone: first to
    the key of its name, then, where that key is gone or references another
    table, to a key between the two tables that has no connection between
    the two figures yet, in the order the child defines them. A matched
    connection is kept with all its settings, `foreignKey` and `table`
    rewritten to the key's and the child's current names, so a key dropped
    and added again under another name keeps its line. Only a connection
    with no key left to match, or with a figure gone, is dropped.

    Args:
        diagram: The msm-diagram/1 document, changed in place.
        schema_document: The msm-schema/1 snapshot.
        own_objects: False leaves the figures of the project's own schema
            (its groups and REST objects too) and the connections starting
            at them alone, as those of a schema that could not be read: for
            a snapshot whose own objects may be stale, when only its
            referenced schemas were read again.

    Returns:
        Whether anything was dropped or a connection's names rewritten.
    """
    schema_name = schema_document.get("schema")
    found = Catalogs(schema_document)
    objects = found.get(None)
    figures, connections = diagram["figures"], diagram["connections"]

    changed = False
    kept_figures = []
    rest = rest_objects(schema_document)
    for figure in figures:
        if not own_objects and figure_schema(figure, schema_name) is None:
            kept_figures.append(figure)
            continue
        if figure_type(figure) == REST_OBJECT_FIGURE:
            if rest is None or figure_rest_object_key(figure) in rest:
                kept_figures.append(figure)
            continue
        kind = figure_kind(figure)
        if kind is not None and kind.many:
            shown = [
                name for name in figure_members(figure) if name.lower() in objects[kind.objects]
            ]
            if shown != (figure.get(kind.key) or []):
                figure[kind.key] = shown
                changed = True
            if not shown:
                continue
        elif (
            kind is not None
            and figure_schema(figure, schema_name) not in found.unread
            and figure_objects(figure, found, schema_name) is None
        ):
            continue
        kept_figures.append(figure)
    kept_by_id = {figure.get("id"): figure for figure in kept_figures}

    matches = _match_connections(connections, kept_by_id, found, schema_name, own_objects)
    for connection, key_name, table_name in matches:
        if (connection.get("foreignKey"), connection.get("table")) != (key_name, table_name):
            connection.update(foreignKey=key_name, table=table_name)
            changed = True

    if len(kept_figures) != len(figures) or len(matches) != len(connections):
        changed = True
        diagram["figures"] = kept_figures
        diagram["connections"] = [connection for connection, _, _ in matches]
        for layer in diagram.get("layers", []):
            layer["figures"] = [
                figure for figure in layer.get("figures", []) if figure in kept_by_id
            ]
    return changed
