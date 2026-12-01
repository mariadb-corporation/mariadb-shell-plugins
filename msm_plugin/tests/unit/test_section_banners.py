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

"""The section banner grammar of docs/script-format.md, read by
management.get_script_sections, against tests/fixtures/sections/.

The fixture folder is the contract the VS Code extension and lsp-server
copy: see its README.md.
"""

import bisect
import json
from pathlib import Path
from string import Template

import pytest

from msm_plugin.lib import editing, management, script_format, source

FIXTURES = Path(__file__).parents[1] / "fixtures" / "sections"
CASES = sorted(path.stem for path in FIXTURES.glob("*.sql"))

ERRORS = {
    "duplicate-section": "appears twice",
    "descending-section": "ascending order",
}


def read_fixture(name: str) -> str:
    # newline="": the CRLF case reaches the reader as it is on disk.
    with open(FIXTURES / f"{name}.sql", newline="") as f:
        return f.read()


def expectation(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def found_sections(script: str) -> list:
    """What get_script_sections finds, in the fixtures' shape (1-based lines)."""
    text = script_format.normalize_line_breaks(script)
    starts = source.line_starts(text)

    def line(offset: int) -> int:
        return bisect.bisect_right(starts, offset)

    return [
        {
            "id": section_id,
            "title": section["title"],
            "banner_line": line(section["start_position"]),
            "body_start_line": line(section["start_position"] + section["sql_start"]) + 1,
            # A section ends at the line break before the next banner, which
            # belongs to its last line; the last one ends with the text.
            "body_end_line": line(min(section["end_position"], len(text) - 1)),
        }
        for section_id, section in script_format.get_script_sections(script).items()
        if section_id != "license"
    ]


def test_every_case_has_its_expectation():
    assert CASES
    assert sorted(path.stem for path in FIXTURES.glob("*.json")) == CASES


@pytest.mark.parametrize("name", CASES)
def test_get_script_sections_reads_a_fixture(name):
    expected = expectation(name)
    if "error" in expected:
        with pytest.raises(ValueError, match=ERRORS[expected["error"]]):
            script_format.get_script_sections(read_fixture(name))
        # What a reader finds before it refuses: the banners themselves.
        found = [script_format.parse_banner(m) for m in script_format.find_banners(read_fixture(name))]
        assert found == [(s["id"], s["title"]) for s in expected["sections"]]
        return
    assert found_sections(read_fixture(name)) == expected["sections"]


@pytest.mark.parametrize("name", CASES)
def test_a_fixture_reads_the_same_as_msm_reads_files(name):
    # msm opens files in text mode, which turns \r\n and a lone \r into \n;
    # a script handed over as it is on disk must read the same.
    expected = expectation(name)
    if "error" in expected:
        return
    with open(FIXTURES / f"{name}.sql") as f:
        as_msm_reads = f.read()
    assert script_format.get_script_sections(read_fixture(name)) == (
        script_format.get_script_sections(as_msm_reads)
    )


def test_the_refusals_name_the_lines():
    with pytest.raises(ValueError, match="MSM Section 140 appears twice, at lines 4 and 10"):
        script_format.get_script_sections(read_fixture("duplicate_id"))
    with pytest.raises(ValueError, match=r"MSM Section 150 comes before 140 \(line 8\)"):
        script_format.get_script_sections(read_fixture("descending_id_development"))


def test_a_crlf_script_reads_as_its_lf_copy():
    lf, crlf = (
        script_format.get_script_sections(read_fixture(name))
        for name in ("template_next", "template_next_crlf")
    )
    assert crlf == lf


def test_the_crlf_fixture_is_still_crlf():
    # A checkout that converted it would test nothing (see .gitattributes).
    assert "\r\n" in read_fixture("template_next_crlf")


# The values the template fixture is rendered with: a raw template is no
# SQL (a tokenizer reads `${license}` as an unterminated statement).
TEMPLATE_VALUES = {
    "license": "-- License text.",
    "schema_name": "sakila",
    "schema_identifier": "`sakila`",
    "version_comma_str": "0, 0, 1",
}


def test_the_template_fixture_is_the_template():
    with open(management.DEVELOPMENT_SCRIPT_TEMPLATE, newline="") as f:
        rendered = Template(f.read()).substitute(TEMPLATE_VALUES)
        assert read_fixture("template_next") == rendered, (
            "templates/scripts/schema_next.sql changed: copy it to the fixture "
            "(and its CRLF copy) and update both .json files"
        )


@pytest.mark.parametrize("description", [(), ("One line.", "", "Two lines.")])
def test_banner_writes_what_the_reader_reads(description):
    text = script_format.banner("240", "Some Title", description) + "\nSELECT 1;\n"
    [match] = script_format.find_banners(text)
    assert script_format.parse_banner(match) == ("240", "Some Title")
    assert text[match.end():] == "\n\nSELECT 1;\n"


@pytest.mark.parametrize("section_id, title", [("24", "x"), ("2400", "x"), ("240", "a\nb")])
def test_banner_refuses_what_is_no_banner(section_id, title):
    with pytest.raises(ValueError):
        script_format.banner(section_id, title)


@pytest.mark.parametrize("line", ["###", "## ", "a\nb"])
def test_banner_refuses_a_description_line_that_ends_it(line):
    with pytest.raises(ValueError):
        script_format.banner("240", "x", (line,))


def test_the_pending_update_template_is_written_with_banner():
    template = editing._pending_update_template({"copyrights": []})
    read = script_format.get_script_sections(template)
    assert [i for i in read if i != "license"] == [editing.CHANGES_SECTION_ID, editing.REMOVALS_SECTION_ID]
