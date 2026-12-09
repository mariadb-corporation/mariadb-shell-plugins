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

"""Tests for the scripts a new schema object is started from:
lib/object_scripts.py. A query is read with the real binary (MSM_TEST_LSP,
else the binaries msm would find); those tests are skipped without one."""

from string import Template

import pytest

from msm_plugin.lib import lsp, object_scripts
from msm_plugin.tests.unit import helpers

LSP = helpers.find_test_lsp(lambda binary: True)
needs_lsp = pytest.mark.skipif(LSP is None, reason="no mariadb-lsp binary")

KINDS = ["view", "procedure", "function", "trigger", "event", "sequence"]


def script(kind="view", schema="shop", name="new_object", **kwargs):
    if kind == "trigger":
        kwargs.setdefault("table_name", "orders")
    return object_scripts.get_object_script(kind, schema, name, lsp_path=LSP, **kwargs)


def at(line, column):
    return {"line": line, "column": column}


def syntax_errors(sql):
    notes = lsp.outline(LSP, sql).get("notes", [])
    return [note for note in notes if note.get("kind") == "syntax-error"]


# -----------------------------------------------------------------------------
# The templates


def test_the_templates_are_listed_by_kind_and_language():
    result = object_scripts.get_object_script_templates()
    assert list(result["templates"]) == KINDS and list(result["placeholders"]) == KINDS
    assert all(list(by_language) == ["SQL"] for by_language in result["templates"].values())
    assert result["placeholders"]["view"] == ["schema", "name", "query", "cursor", "cursor_end"]
    assert result["placeholders"]["trigger"] == ["schema", "name", "table", "cursor", "cursor_end"]
    assert result["placeholders"]["event"] == ["schema", "name", "cursor", "cursor_end"]
    # The caller's copy is its own
    result["templates"]["view"]["SQL"] = "x"
    result["placeholders"]["view"].append("x")
    again = object_scripts.get_object_script_templates()
    assert again["templates"]["view"]["SQL"] != "x" and "x" not in again["placeholders"]["view"]


def test_the_project_templates_are_left_as_they_are():
    from msm_plugin.lib import editing

    assert editing.get_object_templates()["templates"]["view"] == "CREATE VIEW `${name}` AS\nSELECT 1"


@pytest.mark.parametrize("kind", KINDS)
def test_msms_template_is_filled_as_string_template_would(kind):
    template = object_scripts.SCRIPT_TEMPLATES[kind]["SQL"]
    expected = Template(template).substitute(
        schema="shop", name="new_object", table="orders", query="SELECT 1", cursor="", cursor_end=""
    )
    assert script(kind)["sql"] == expected
    assert "`shop`.`new_object`" in expected and "CREATE OR REPLACE" in expected


@needs_lsp
@pytest.mark.parametrize("kind", KINDS)
def test_msms_scripts_are_mariadb_sql(kind):
    assert syntax_errors(script(kind)["sql"]) == []


# -----------------------------------------------------------------------------
# Where the cursor goes


@pytest.mark.parametrize("kind, cursor, selection_end", [
    ("view", at(1, 0), at(1, len("SELECT 1"))),
    ("procedure", at(4, 4), at(4, 4 + len("SET arg2 = arg1 * 2;"))),
    ("function", at(5, 4), at(5, 4 + len("RETURN arg1;"))),
    ("trigger", at(5, 4), at(5, 4 + len("/* The trigger's statements. */"))),
    ("event", at(5, 4), at(5, 4 + len("/* The event's statements. */"))),
    ("sequence", at(1, 0), at(2, len("INCREMENT BY 1"))),
])
def test_the_sample_body_is_selected(kind, cursor, selection_end):
    result = script(kind)
    assert (result["cursor"], result["selection_end"]) == (cursor, selection_end)


def test_columns_count_utf16_units():
    # ö is one UTF-16 unit; 😀, which no name can hold, two
    result = script(
        "procedure", name="Größe",
        template="CALL `${schema}`.`${name}`(/* 😀 */ ${cursor}1${cursor_end});",
    )
    assert result["sql"] == "CALL `shop`.`Größe`(/* 😀 */ 1);"
    start = len("CALL `shop`.`Größe`(/* ") + 2 + len(" */ ")
    assert result["cursor"] == at(0, start) and result["selection_end"] == at(0, start + 1)


def test_a_non_ascii_schema_name_in_msms_template():
    result = script("sequence", schema="läden", name="zähler")
    assert result["sql"].startswith("CREATE OR REPLACE SEQUENCE `läden`.`zähler`\n")
    assert result["cursor"] == at(1, 0)


@pytest.mark.parametrize("template, cursor", [
    ("A\r\nB${cursor}", at(1, 1)),
    ("A\rB\nC${cursor}", at(2, 1)),
    ("A\n\rB${cursor}", at(2, 1)),
])
def test_every_line_break_counts(template, cursor):
    result = script("event", template=template)
    assert result["cursor"] == cursor == result["selection_end"]


def test_a_template_without_a_cursor_puts_it_at_its_end():
    result = script("event", template="CREATE EVENT `${name}`\nON SCHEDULE EVERY 1 DAY\nDO SET @a = 1;\n")
    assert result["cursor"] == result["selection_end"] == at(3, 0)


def test_only_the_first_mark_counts():
    result = script("event", template="${cursor}a${cursor_end}\n${cursor}b${cursor_end}")
    assert result["sql"] == "a\nb"
    assert (result["cursor"], result["selection_end"]) == (at(0, 0), at(0, 1))


# -----------------------------------------------------------------------------
# Names


def test_a_backtick_in_a_name_is_doubled():
    result = script("trigger", schema="s`1", name="t`r", table_name="o`rders")
    assert "CREATE OR REPLACE TRIGGER `s``1`.`t``r`\n" in result["sql"]
    assert "BEFORE INSERT ON `s``1`.`o``rders`\n" in result["sql"]


@pytest.mark.parametrize("name", ["", None, "x" * 65, "trailing ", "nul\0"])
def test_a_name_that_cannot_be_is_refused(name):
    with pytest.raises(ValueError, match="name"):
        script("view", name=name)
    with pytest.raises(ValueError, match="schema name"):
        script("view", schema=name)


@pytest.mark.parametrize("name", ["größe😀", "\U00020000"])
def test_a_name_outside_the_bmp_is_refused(name):
    """The server keeps names in utf8mb3 and refuses them (error 1300)."""
    for kwargs in ({"name": name}, {"schema": name}, {"kind": "trigger", "table_name": name}):
        with pytest.raises(ValueError, match="Basic Multilingual Plane"):
            script(**kwargs)


def test_a_trigger_needs_a_table_and_only_a_trigger_takes_one():
    with pytest.raises(ValueError, match="A trigger is on a table"):
        object_scripts.get_object_script("trigger", "shop", "tr")
    with pytest.raises(ValueError, match="Only a trigger takes a table_name"):
        script("view", table_name="orders")


def test_the_kind_is_one_of_six_case_ignored():
    assert script("VIEW")["sql"] == script("view")["sql"]
    with pytest.raises(ValueError, match="view, procedure, function"):
        script("table")


# -----------------------------------------------------------------------------
# Languages


@pytest.mark.parametrize("language", ["JavaScript", "javascript"])
def test_javascript_is_not_supported_yet(language):
    with pytest.raises(ValueError, match="not supported yet"):
        script("procedure", language=language)


def test_a_language_msm_knows_nothing_of_is_refused():
    with pytest.raises(ValueError, match="no language"):
        script("function", language="Python")
    assert script("function", language="sql")["sql"] == script("function")["sql"]


# -----------------------------------------------------------------------------
# A view's query


@needs_lsp
@pytest.mark.parametrize("query, written", [
    ("SELECT a FROM t;", "SELECT a FROM t"),
    ("  SELECT a FROM t ;;\n", "SELECT a FROM t"),
    ("SELECT ';' AS a FROM t;", "SELECT ';' AS a FROM t"),
    ("SELECT '--' AS a, '#' AS b", "SELECT '--' AS a, '#' AS b"),
    ("SELECT a\r\nFROM t;", "SELECT a\r\nFROM t"),
    ("DELIMITER //\nSELECT a FROM t//\n", "SELECT a FROM t"),
    ("-- the orders\nSELECT a FROM t;", "-- the orders\nSELECT a FROM t"),
])
def test_the_query_is_written_without_its_delimiter(query, written):
    result = script("view", query=query)
    assert result["sql"].startswith(f"CREATE OR REPLACE VIEW `shop`.`new_object` AS\n{written};\n")
    # After the user's query, nothing selected
    end = object_scripts._position("CREATE OR REPLACE VIEW `shop`.`new_object` AS\n" + written)
    assert result["cursor"] == result["selection_end"] == end


@needs_lsp
@pytest.mark.parametrize("query, written", [
    ("SELECT a FROM t -- the orders", "SELECT a FROM t -- the orders"),
    ("SELECT a FROM t # the orders\n", "SELECT a FROM t # the orders"),
    ("SELECT a FROM t; -- the orders", "SELECT a FROM t -- the orders"),
])
def test_a_line_comment_ending_the_query_does_not_hide_the_delimiter(query, written):
    result = script("view", query=query)
    assert f"AS\n{written}\n;\n\nSELECT * FROM" in result["sql"]
    # At the end of the comment, before the line break
    assert result["cursor"] == result["selection_end"] == at(1, len(written))
    assert syntax_errors(result["sql"]) == []


@needs_lsp
def test_a_delimiter_line_between_the_query_and_a_comment_is_left_out():
    result = script("view", query="SELECT a FROM t;\nDELIMITER //\n-- the orders")
    assert "AS\nSELECT a FROM t\n-- the orders\n;\n" in result["sql"]
    assert "DELIMITER" not in result["sql"]
    assert result["cursor"] == result["selection_end"] == at(2, len("-- the orders"))


@needs_lsp
@pytest.mark.parametrize("query", [
    "SELECT 1; SELECT 2", "-- nothing\n", "   ",
    # One statement under //, two once the template's ; is back
    "DELIMITER //\nSELECT 1; DROP TABLE t//",
])
def test_a_query_is_one_statement(query):
    with pytest.raises(ValueError, match="one SELECT statement|must be a SELECT"):
        script("view", query=query)


@needs_lsp
def test_a_query_ending_inside_a_comment_is_refused():
    with pytest.raises(ValueError, match="cannot be read"):
        script("view", query="SELECT 1 /* open")


def test_only_a_view_takes_a_query():
    with pytest.raises(ValueError, match="Only a view takes a query"):
        script("procedure", query="SELECT 1")


@needs_lsp
def test_a_query_in_a_template_without_query_is_left_out():
    result = script("view", query="SELECT 2", template="CREATE VIEW `${name}` AS SELECT 1${cursor};")
    assert result["sql"] == "CREATE VIEW `new_object` AS SELECT 1;"
    assert result["cursor"] == at(0, len("CREATE VIEW `new_object` AS SELECT 1"))


# -----------------------------------------------------------------------------
# A template of the user's


def test_a_placeholder_the_kind_does_not_take_is_refused_with_its_line():
    with pytest.raises(ValueError) as refused:
        script("view", template="CREATE VIEW `${name}` AS\nSELECT * FROM `${table}`")
    message = str(refused.value)
    assert "Line 2" in message and "${table}" in message
    assert "${schema}, ${name}, ${query}, ${cursor}, ${cursor_end}" in message
    with pytest.raises(ValueError, match="Line 1 .*\\$\\{query\\}, which a procedure"):
        script("procedure", template="$query")


@pytest.mark.parametrize("template, line", [
    ("CREATE VIEW `${name}` AS\nSELECT $ 1", 2),
    ("SELECT 1\r\n\r\n${ name}", 3),
    ("SELECT 1 $", 1),
])
def test_a_stray_dollar_is_refused_with_its_line(template, line):
    with pytest.raises(ValueError, match=f"Line {line} .* starts no placeholder.*\\$\\$ for a \\$"):
        script("view", template=template)


def test_a_double_dollar_is_a_dollar():
    result = script("event", template="SELECT '$$' AS `${name}`${cursor};")
    assert result["sql"] == "SELECT '$' AS `new_object`;"
    assert result["cursor"] == at(0, len("SELECT '$' AS `new_object`"))


@pytest.mark.parametrize("template", ["", "  \n", 7])
def test_an_empty_template_is_refused(template):
    with pytest.raises(ValueError, match="template is empty"):
        script("event", template=template)
