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

import json
from pathlib import Path

import pytest

from msm_plugin.lib import management, sections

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


def found_sections(script: str) -> list:
    """What the banner reader finds, in the fixtures' shape (1-based lines)."""
    script = script.replace("\r\n", "\n")
    matches = list(sections.SECTION_BANNER.finditer(script))
    line_count = script.count("\n") + (0 if script.endswith("\n") else 1)
    found = []
    for index, match in enumerate(matches):
        section_id, title = sections.parse_banner(match)
        banner_line = script.count("\n", 0, match.start()) + 1
        next_line = (
            script.count("\n", 0, matches[index + 1].start()) + 1
            if index + 1 < len(matches) else line_count + 1
        )
        found.append({
            "id": section_id,
            "title": title,
            "banner_line": banner_line,
            "body_start_line": script.count("\n", 0, match.end()) + 2,
            "body_end_line": next_line - 1,
        })
    return found


def test_every_case_has_its_expectation():
    assert CASES
    assert sorted(path.stem for path in FIXTURES.glob("*.json")) == CASES


@pytest.mark.parametrize("name", CASES)
def test_the_banners_of_a_fixture(name):
    expected = json.loads((FIXTURES / f"{name}.json").read_text())
    assert found_sections(read_fixture(name)) == expected["sections"]


@pytest.mark.parametrize("name", CASES)
def test_get_script_sections_reads_a_fixture(name):
    expected = json.loads((FIXTURES / f"{name}.json").read_text())
    script = read_fixture(name)
    if "error" in expected:
        with pytest.raises(ValueError, match=ERRORS[expected["error"]]):
            management.get_script_sections(script, ordered=expected["ordered"])
        return
    read = management.get_script_sections(script, ordered=expected["ordered"])
    assert [i for i in read if i != "license"] == [s["id"] for s in expected["sections"]]
    for section in read.values():
        assert "\r" not in section["full_content"]


def test_a_duplicate_id_is_refused_even_unordered():
    with pytest.raises(ValueError, match="MSM Section 140 appears twice, at lines 4 and 10"):
        management.get_script_sections(read_fixture("duplicate_id"))


def test_a_descending_id_names_both():
    with pytest.raises(ValueError, match="MSM Section 150 comes before 140"):
        management.get_script_sections(read_fixture("descending_id_development"), ordered=True)


def test_a_crlf_script_reads_as_its_lf_copy():
    lf, crlf = (
        management.get_script_sections(read_fixture(name), ordered=True)
        for name in ("template_next", "template_next_crlf")
    )
    assert crlf == lf


def test_the_crlf_fixture_is_still_crlf():
    # A checkout that converted it would test nothing (see .gitattributes).
    assert "\r\n" in read_fixture("template_next_crlf")


def test_the_template_fixture_is_the_template():
    with open(management.DEVELOPMENT_SCRIPT_TEMPLATE, newline="") as f:
        assert read_fixture("template_next") == f.read(), (
            "templates/scripts/schema_next.sql changed: copy it to the fixture "
            "(and its CRLF copy) and update both .json files"
        )


def test_a_description_line_with_a_hash_keeps_the_banner_whole():
    read = management.get_script_sections(read_fixture("hash_line_in_description"))
    assert read["140"]["sql_content"].strip() == "CREATE TABLE a (id INT);"


@pytest.mark.parametrize("description", [(), ("One line.", "", "Two lines.")])
def test_banner_writes_what_the_reader_reads(description):
    text = sections.banner("240", "Some Title", description) + "\nSELECT 1;\n"
    [match] = sections.SECTION_BANNER.finditer(text)
    assert sections.parse_banner(match) == ("240", "Some Title")
    assert text[match.end():] == "\n\nSELECT 1;\n"
    assert "\n--\n" in text or not description


@pytest.mark.parametrize("section_id, title", [("24", "x"), ("2400", "x"), ("240", "a\nb")])
def test_banner_refuses_what_is_no_banner(section_id, title):
    with pytest.raises(ValueError):
        sections.banner(section_id, title)


def test_the_pending_update_template_is_written_with_banner():
    from msm_plugin.lib import editing

    template = editing._pending_update_template({"copyrights": []})
    read = management.get_script_sections(template, ordered=True)
    assert [i for i in read if i != "license"] == [editing.CHANGES_SECTION_ID, editing.REMOVALS_SECTION_ID]
