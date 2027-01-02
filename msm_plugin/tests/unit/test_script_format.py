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

"""The templates' section ids against docs/script-format.md.

The section ids are public API, so the document lists them and these tests
keep the templates and the document in step. They read the templates with
msm's own section and placeholder patterns, and need no server and no
language server binary.
"""

import functools
import re
from pathlib import Path
from typing import NamedTuple

import pytest

from msm_plugin.lib import management, script_format

TEMPLATES_DIR = Path(management.DEVELOPMENT_SCRIPT_TEMPLATE).parent
FORMAT_DOC = Path(management.__file__).parents[1] / "docs" / "script-format.md"


class Kind(NamedTuple):
    template: str
    kind_id: str
    ranges: frozenset  # the first digits of the ids the kind may use


# Keyed by the kind's column in the document's id table.
KINDS = {
    "dev": Kind("schema_next.sql", "000", frozenset("019")),
    "ver": Kind("schema_a.b.c.sql", "001", frozenset("019")),
    "upd": Kind("schema_x.y.z_to_a.b.c.sql", "002", frozenset("029")),
    "dep": Kind("schema_deployment_a.b.c.sql", "003", frozenset("0139")),
}
RETIRED_IDS = {"250"}


@functools.cache
def template_text(kind: str) -> str:
    return (TEMPLATES_DIR / KINDS[kind].template).read_text(encoding="utf-8")


def banners(kind: str) -> list[re.Match]:
    return script_format.find_banners(template_text(kind))


def template_ids(kind: str) -> list[str]:
    return [banner.group(1) for banner in banners(kind)]


@functools.cache
def id_table() -> list[dict[str, str]]:
    """The rows of the document's id table, each by column name."""
    lines = FORMAT_DOC.read_text(encoding="utf-8").splitlines()
    start = lines.index(next(line for line in lines if line.startswith("| Id |")))
    rows = []
    for line in lines[start:]:
        if not line.startswith("|"):
            break
        rows.append([cell.strip() for cell in line.strip("|").split("|")])
    header, _, *cells = rows
    # A "|" inside a cell or a missing one would shift the columns silently.
    assert [row[0] for row in cells if len(row) != len(header)] == []
    return [dict(zip(header, row)) for row in cells]


@pytest.mark.parametrize("kind", KINDS)
def test_the_document_lists_every_id_of_a_template(kind):
    assert set(template_ids(kind)) == {row["Id"] for row in id_table() if row[kind] == "x"}


@pytest.mark.parametrize("kind", KINDS)
def test_a_template_uses_only_its_kind_s_ranges(kind):
    ids = template_ids(kind)
    assert ids[0] == KINDS[kind].kind_id
    assert [i for i in ids if len(i) != 3 or i[0] not in KINDS[kind].ranges] == []
    assert len(ids) == len(set(ids)), "an id appears twice"
    assert RETIRED_IDS.isdisjoint(ids)


@pytest.mark.parametrize("kind", [kind for kind in KINDS if kind != "dep"])
def test_the_ids_ascend(kind):
    ids = template_ids(kind)
    assert ids == sorted(ids)


def test_the_deployment_template_copies_each_section_where_the_document_says():
    """Each placeholder sits in the section the table's Goes to column names,
    and every section with a Goes to has its placeholder."""
    starts = [(banner.start(), banner.group(1)) for banner in banners("dep")]
    copied = []
    for placeholder in re.finditer(management.MSM_SECTION_PLACEHOLDER_REGEX, template_text("dep")):
        section = [section for start, section in starts if start < placeholder.start()][-1]
        copied.append((placeholder.group(1), section))
    assert len(copied) == len(set(copied)), "a section is copied twice into the same section"
    documented = {(row["Id"], row["Goes to"]) for row in id_table() if row["Goes to"]}
    assert set(copied) == documented


def test_each_copied_section_follows_the_pairing_rule():
    """Section NNN goes to Section NNN or to Section 3 + its last two digits."""
    unpaired = [
        (row["Id"], row["Goes to"])
        for row in id_table()
        if row["Goes to"] and row["Goes to"] not in (row["Id"], "3" + row["Id"][1:])
    ]
    assert unpaired == []


def test_indent_sql_leaves_quoted_text_as_it_is():
    """Blanks within a string are part of its value, those after it are not."""
    sql = (
        "-- it's a comment\n"
        "ALTER TABLE t ADD CHECK (JSON_SCHEMA_VALID('{\n"
        "  \"a\": \"it''s\",\n"
        "\n"
        "  \"b\": \"\\'\"\n"
        "}', a)\n"
        ");\n"
        "\n"
        "/* it's\n"
        "another */\n"
        "SELECT \"x\n"
        "y\", 5--1,\n"
        "  `a\n"
        "b`; # don't\n"
        "SELECT 1;"
    )
    assert script_format.indent_sql(sql, 2) == (
        "  -- it's a comment\n"
        "  ALTER TABLE t ADD CHECK (JSON_SCHEMA_VALID('{\n"
        "  \"a\": \"it''s\",\n"
        "\n"
        "  \"b\": \"\\'\"\n"
        "}', a)\n"
        "  );\n"
        "\n"
        "  /* it's\n"
        "  another */\n"
        "  SELECT \"x\n"
        "y\", 5--1,\n"
        "    `a\n"
        "b`; # don't\n"
        "  SELECT 1;"
    )


@pytest.mark.parametrize("start", ["/*!50001", "/*M!100100"])
def test_indent_sql_reads_an_executable_comment_as_sql(start):
    sql = f"{start} CREATE TABLE t (\na TEXT DEFAULT 'one\n two') */;\nSELECT 1;"
    assert script_format.indent_sql(sql, 2) == (
        f"  {start} CREATE TABLE t (\n  a TEXT DEFAULT 'one\n two') */;\n  SELECT 1;")


def test_indent_sql_without_a_string_indents_every_line():
    assert script_format.indent_sql("SELECT 1,\n  2;\n", 4) == "    SELECT 1,\n      2;\n"
    assert script_format.indent_sql("", 4) == ""
