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

"""Object scripts: the SQL file a user starts a new schema object from.

A client that adds a view, routine, trigger, event or sequence to a schema
on a server asks for its script here: a template filled with the schema's
and the object's names, ready to run, with the place the user goes on
typing at.

These are not the templates of a schema project's objects
(``editing.OBJECT_TEMPLATES``): those are plain CREATE statements msm places
in a project's script, their names unqualified. A script runs as it is, so
it names the schema, changes the DELIMITER where a body needs it, is written
to run again (CREATE OR REPLACE) and tries the object out.

A template is a string.Template: ``$$`` is a ``$``, ``${name}`` (or
``$name``) a placeholder. Besides the names, ``${cursor}`` says where the
cursor goes and ``${cursor_end}`` where the selection from there ends, so
the first key typed replaces the sample body. Both expand to nothing.
"""

from string import Template
from typing import Optional

from msm_plugin.lib import lsp

SCRIPT_LANGUAGES = ("SQL",)
# The languages a routine will be written in once msm has their templates
# (CREATE ... LANGUAGE JAVASCRIPT AS $$ ... $$)
LANGUAGES_TO_COME = ("JAVASCRIPT",)

SCRIPT_KINDS = ("view", "procedure", "function", "trigger", "event", "sequence")

# msm's script of each kind, by language
SCRIPT_TEMPLATES = {
    "view": {
        "SQL": (
            "CREATE OR REPLACE VIEW `${schema}`.`${name}` AS\n"
            "${cursor}${query}${cursor_end};\n"
            "\n"
            "SELECT * FROM `${schema}`.`${name}`;\n"
        ),
    },
    "procedure": {
        "SQL": (
            "DELIMITER //\n"
            "CREATE OR REPLACE PROCEDURE `${schema}`.`${name}`(IN arg1 INT, OUT arg2 INT)\n"
            "SQL SECURITY DEFINER\n"
            "BEGIN\n"
            "    ${cursor}SET arg2 = arg1 * 2;${cursor_end}\n"
            "END//\n"
            "DELIMITER ;\n"
            "\n"
            "CALL `${schema}`.`${name}`(1, @arg2);\n"
            "SELECT @arg2;\n"
        ),
    },
    "function": {
        "SQL": (
            "DELIMITER //\n"
            "CREATE OR REPLACE FUNCTION `${schema}`.`${name}`(arg1 INT)\n"
            "RETURNS INT\n"
            "DETERMINISTIC\n"
            "BEGIN\n"
            "    ${cursor}RETURN arg1;${cursor_end}\n"
            "END//\n"
            "DELIMITER ;\n"
            "\n"
            "SELECT `${schema}`.`${name}`(1);\n"
        ),
    },
    "trigger": {
        "SQL": (
            "DELIMITER //\n"
            "CREATE OR REPLACE TRIGGER `${schema}`.`${name}`\n"
            "BEFORE INSERT ON `${schema}`.`${table}`\n"
            "FOR EACH ROW\n"
            "BEGIN\n"
            "    ${cursor}/* The trigger's statements. */${cursor_end}\n"
            "END//\n"
            "DELIMITER ;\n"
        ),
    },
    "event": {
        "SQL": (
            "DELIMITER //\n"
            "CREATE OR REPLACE EVENT `${schema}`.`${name}`\n"
            "ON SCHEDULE EVERY 1 DAY\n"
            "DO\n"
            "BEGIN\n"
            "    ${cursor}/* The event's statements. */${cursor_end}\n"
            "END//\n"
            "DELIMITER ;\n"
        ),
    },
    "sequence": {
        "SQL": (
            "CREATE OR REPLACE SEQUENCE `${schema}`.`${name}`\n"
            "${cursor}START WITH 1\n"
            "INCREMENT BY 1${cursor_end};\n"
        ),
    },
}

# What a view selects where no query is given
DEFAULT_QUERY = "SELECT 1"

_MARKS = ("cursor", "cursor_end")
SCRIPT_PLACEHOLDERS = {
    "view": ("schema", "name", "query", *_MARKS),
    "procedure": ("schema", "name", *_MARKS),
    "function": ("schema", "name", *_MARKS),
    "trigger": ("schema", "name", "table", *_MARKS),
    "event": ("schema", "name", *_MARKS),
    "sequence": ("schema", "name", *_MARKS),
}


def get_object_script_templates() -> dict:
    """msm's templates of the scripts get_object_script fills.

    Returns:
        {templates: {kind: {language: the script, with string.Template
        placeholders}}, placeholders: {kind: the placeholders it takes}}.
    """
    return {
        "templates": {kind: dict(by_language) for kind, by_language in SCRIPT_TEMPLATES.items()},
        "placeholders": {kind: list(names) for kind, names in SCRIPT_PLACEHOLDERS.items()},
    }


def _name_problem(what: str, name) -> Optional[str]:
    """editing._object_name_problem's rules, a backtick allowed: the
    templates write a name between backticks, a backtick in it doubled.
    A character outside the BMP is refused, as the server refuses it."""
    if not isinstance(name, str) or not name:
        return f"A {what} name is needed."
    if len(name) > 64 or name.endswith(" ") or "\0" in name:
        return (
            f"`{name}` cannot be a {what} name: at most 64 characters, no NUL, "
            "no space at its end."
        )
    if any(ord(character) > 0xFFFF for character in name):
        # The server keeps names in utf8mb3 (error 1300 otherwise)
        return (
            f"`{name}` cannot be a {what} name: MariaDB names take no character outside "
            "the Basic Multilingual Plane, such as an emoji."
        )
    return None


def _in_backticks(name: str) -> str:
    """A name as it stands between the backticks a template writes."""
    return name.replace("`", "``")


def _position(text: str) -> dict:
    """Where a text ends, as an editor counts: {line, column}, both from 0,
    lines broken at \\r\\n, \\n or a lone \\r, the column in UTF-16 units."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return {"line": len(lines) - 1, "column": len(lines[-1].encode("utf-16-le")) // 2}


def _statements(binary: str, sql: str) -> list:
    try:
        return lsp.split(binary, sql)
    except lsp.LspError as e:
        raise ValueError(f"The query of the view cannot be read: {e}") from None


def _query_text(query, lsp_path: Optional[str]) -> str:
    """The query a view selects: the one statement of the text given,
    without its delimiter, comments kept. Read with mariadb-lsp's splitter,
    so a `;` or `--` in a string or a comment counts for nothing. A text
    ending in a line comment, which would hide the `;` the template writes
    after it, gets a line break."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("The query of the view must be a SELECT statement.")
    binary = lsp.require_lsp(lsp_path)
    raw = query.encode("utf-8")
    statements = _statements(binary, query)
    if [statement["kind"] for statement in statements].count("sql") != 1:
        raise ValueError("The query of the view must be one SELECT statement.")
    # From the first statement (a DELIMITER line before it is no statement)
    # to the end of the last one's body, each delimiter cut out
    pieces, start = [], statements[0]["begin"]
    for statement in statements:
        pieces.append(raw[start:statement["body_end"]])
        start = statement["end"]
    text = b"".join(pieces).decode("utf-8").strip()

    closed = _statements(binary, text + ";")
    if not closed or closed[-1]["kind"] != "sql" or closed[-1]["delimiter"] != ";":
        text += "\n"
    return text


def _fill(template: str, kind: str, values: dict) -> tuple:
    """A template filled: (the text, {mark: its offset in the text}, the
    offset the first query ends at or None).

    string.Template's rules, so `$$` is a `$`; a placeholder the kind does
    not take, or a `$` that starts none, is refused, naming the line and
    the placeholders the kind takes.
    """
    allowed = SCRIPT_PLACEHOLDERS[kind]
    parts, length, marks, query_end, last = [], 0, {}, None, 0

    def put(text: str) -> None:
        nonlocal length
        parts.append(text)
        length += len(text)

    def refuse(match, what: str) -> None:
        line = _position(template[:match.start()])["line"] + 1
        raise ValueError(
            f"Line {line} of the template has {what}. A {kind} template takes "
            + ", ".join(f"${{{name}}}" for name in allowed)
            + "; write $$ for a $."
        )

    for match in Template.pattern.finditer(template):
        put(template[last:match.start()])
        last = match.end()
        if match.group("escaped") is not None:
            put("$")
            continue
        placeholder = match.group("named") or match.group("braced")
        if placeholder is None:
            refuse(match, "a $ that starts no placeholder")
        if placeholder not in allowed:
            refuse(match, f"${{{placeholder}}}, which a {kind} does not take")
        if placeholder in _MARKS:
            # The first of each counts
            marks.setdefault(placeholder, length)
            continue
        put(values[placeholder])
        if placeholder == "query" and query_end is None:
            query_end = length
    put(template[last:])
    return "".join(parts), marks, query_end


def get_object_script(
    object_type: str,
    schema_name: str,
    object_name: str,
    language: str = "SQL",
    table_name: Optional[str] = None,
    query: Optional[str] = None,
    template: Optional[str] = None,
    lsp_path: Optional[str] = None,
) -> dict:
    """The script a new schema object is started from: a template filled.

    Args:
        object_type: view, procedure, function, trigger, event or sequence.
        schema_name: The schema the object goes into.
        object_name: The object's name.
        language: The language of the object's body. SQL, the default, is
            the only one so far; JavaScript is refused as not supported yet.
        table_name: The table of a trigger: needed for one, refused for the
            other kinds.
        query: For a view only, the SELECT it is of; its delimiter is left
            out. Defaults to SELECT 1. Read with mariadb-lsp (lsp_path).
        template: The template to fill in place of msm's of that kind and
            language (the format of get_object_script_templates).
        lsp_path: The mariadb-lsp binary or its folder, for a query.

    Returns:
        {sql: the script, cursor: {line, column} where the cursor goes,
        selection_end: {line, column} where the selection from there ends
        (the cursor's place for none)}. Lines and columns count from 0,
        lines broken at \\r\\n, \\n or a lone \\r, a column in UTF-16 units.
        The selection is the sample body; with a query given, the cursor
        stands after it and nothing is selected. A template without
        ${cursor} has the cursor at its end.
    """
    kind = object_type.lower() if isinstance(object_type, str) else object_type
    if kind not in SCRIPT_KINDS:
        raise ValueError(
            f"`{object_type}` is no kind of object a script is made for: one of "
            + ", ".join(SCRIPT_KINDS) + "."
        )
    language_key = str(language).upper() if language is not None else "SQL"
    if language_key in LANGUAGES_TO_COME:
        raise ValueError(
            f"{language} is not supported yet for a {kind} script: SQL is the only language so far."
        )
    if language_key not in SCRIPT_LANGUAGES:
        raise ValueError(f"`{language}` is no language of a {kind} script: SQL is the only one.")

    for what, name in (("schema", schema_name), (kind, object_name)):
        problem = _name_problem(what, name)
        if problem:
            raise ValueError(problem)
    values = {"schema": _in_backticks(schema_name), "name": _in_backticks(object_name)}
    if kind == "trigger":
        problem = _name_problem("table", table_name)
        if problem:
            raise ValueError("A trigger is on a table. " + problem)
        values["table"] = _in_backticks(table_name)
    elif table_name is not None:
        raise ValueError(f"Only a trigger takes a table_name, not a {kind}.")
    if kind == "view":
        values["query"] = DEFAULT_QUERY if query is None else _query_text(query, lsp_path)
    elif query is not None:
        raise ValueError(f"Only a view takes a query, not a {kind}.")

    if template is None:
        template = SCRIPT_TEMPLATES[kind][language_key]
    elif not isinstance(template, str) or not template.strip():
        raise ValueError("The template is empty.")

    sql, marks, query_end = _fill(template, kind, values)
    cursor = marks.get("cursor", len(sql))
    end = max(marks.get("cursor_end", cursor), cursor)
    if query is not None and query_end is not None:
        # The user's own query is not to be typed over; before the line
        # break that closes a line comment ending it
        cursor = end = query_end - (1 if values["query"].endswith("\n") else 0)
    return {
        "sql": sql,
        "cursor": _position(sql[:cursor]),
        "selection_end": _position(sql[:end]),
    }
