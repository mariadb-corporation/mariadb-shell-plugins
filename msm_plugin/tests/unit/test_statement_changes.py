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

"""Tests for schema and REST changes made as one: lib/statement_changes.py.

They run where a mariadb-lsp binary edits schemas and lists the statements
of REST items: MSM_TEST_LSP names one, the binary or its folder, else the
binaries msm would find are tried.
"""

import pytest

from msm_plugin.lib import lsp, management, modeling, rest_editing, statement_changes
from msm_plugin.tests.unit import helpers
from msm_plugin.tests.unit.test_editing import dev_script as script
from msm_plugin.tests.unit.test_rest_editing import base_hash, body, make_project, set_section_180


LSP = helpers.find_test_lsp(
    lambda binary: rest_editing.lists_statements(binary)
    and lsp.edits_take_outline_objects(binary)
    and "replace_table" in lsp.edit_ops(binary)
)
pytestmark = pytest.mark.skipif(
    LSP is None, reason="no mariadb-lsp binary that edits schemas and lists REST statements"
)

TABLE = "CREATE TABLE item (id INT PRIMARY KEY, name VARCHAR(100))"
REST_VIEW = "CREATE REST VIEW /item ON SERVICE /svc SCHEMA /shop AS `shop`.`item`"


def change(path, **kwargs):
    return statement_changes.change_statements(
        path, base_hash=base_hash(path), lsp_path=LSP, **kwargs
    )


def snapshot_tables(rows) -> list:
    return [table["name"] for table in modeling._schema_row(rows)["document"].get("tables", [])]


@pytest.fixture
def project(tmp_path):
    path = make_project(tmp_path, rest_sql=(
        "CREATE OR REPLACE REST SERVICE /svc;\n\n"
        "CREATE OR REPLACE REST SCHEMA /shop ON SERVICE /svc FROM `shop`;"
    ))
    statement_changes.set_schema_statements(path, ["CREATE TABLE old_item (id INT PRIMARY KEY)"],
                                  lsp_path=LSP)
    return path


def test_a_table_and_its_rest_view_go_in_one_change(project):
    result = change(project, schema_creates=[TABLE], rest_creates=[REST_VIEW])
    text = script(project)
    assert "CREATE TABLE item" in text or "CREATE TABLE `item`" in text
    assert body(project).endswith(
        "CREATE OR REPLACE REST VIEW /item ON SERVICE /svc SCHEMA /shop AS `shop`.`item`;"
    )
    (schema_entry,) = result["schema_statements"]
    assert schema_entry["kind"] == "table" and schema_entry["name"] == "item"
    assert schema_entry["replaced"] is False and schema_entry["line"] > 0
    (rest_entry,) = result["rest_statements"]
    assert rest_entry["object"] == "/item" and rest_entry["replaced"] is False
    # One snapshot, made from the script with both changes
    assert result["rows"][0]["document"]["source_hash"] == base_hash(project)
    assert "item" in snapshot_tables(result["rows"])
    assert result["files"].count(management.get_schema_development_file_path(project)) == 1


def test_drops_and_creates_of_both_kinds_go_in_one_change(project):
    change(project, schema_creates=[TABLE], rest_creates=[REST_VIEW])
    result = change(
        project,
        schema_drops=[{"kind": "table", "name": "item"}],
        rest_drops=[{"kind": "object", "service": "/svc", "schema": "/shop", "object": "/item"}],
        schema_creates=["CREATE VIEW item_names AS SELECT 1 AS name"],
    )
    tables = snapshot_tables(result["rows"])
    assert "item" not in tables and "old_item" in tables
    assert "REST VIEW /item" not in body(project)
    assert "item_names" in script(project)
    assert result["removed"] and result["schema_statements"][0]["kind"] == "view"


def test_a_rest_refusal_leaves_the_schema_change_unwritten(project):
    before = script(project)
    with pytest.raises(ValueError, match="no REST object"):
        change(project, schema_creates=[TABLE], rest_drops=[
            {"kind": "object", "service": "/svc", "schema": "/shop", "object": "/missing"}
        ])
    assert script(project) == before


def test_a_failure_after_writing_puts_every_file_back(project, monkeypatch):
    before = script(project)

    def fail(*args, **kwargs):
        raise RuntimeError("snapshot failed")

    monkeypatch.setattr(modeling, "_replace_snapshot", fail)
    with pytest.raises(RuntimeError, match="snapshot failed"):
        change(project, schema_creates=[TABLE], rest_creates=[REST_VIEW])
    assert script(project) == before


def test_a_drop_and_a_create_of_one_object_are_refused(project):
    with pytest.raises(ValueError, match="creates an object the same call drops"):
        change(project, schema_creates=["CREATE TABLE old_item (id INT PRIMARY KEY, x INT)"],
               schema_drops=[{"kind": "table", "name": "old_item"}])
    with pytest.raises(ValueError, match="creates or renames an item the same call drops"):
        change(project, rest_creates=[REST_VIEW],
               rest_drops=[{"kind": "service", "service": "/svc"}])


def test_a_drop_another_drop_takes_along_adds_nothing(project):
    change(project, rest_creates=[REST_VIEW])
    result = change(project, rest_drops=[
        {"kind": "object", "service": "/svc", "schema": "/shop", "object": "/item"},
        {"kind": "service", "service": "/svc"},
    ])
    assert "REST" not in body(project).replace("-- ", "")
    assert len(result["removed"]) == 3


def test_messages_name_the_statement_as_the_caller_counts(project):
    with pytest.raises(ValueError, match="Item 3"):
        change(project, schema_creates=[TABLE, "SELECT 1"],
               where=lambda group, index: f"Item {index + 2}")


def test_nothing_to_change_is_refused(project):
    with pytest.raises(ValueError, match="Nothing to change"):
        change(project)


def test_rest_notes_are_kept_apart_from_the_binarys(project):
    """A REST note is a string, the binary's a dict: a mixed call keeps them
    in members of their own."""
    change(project, schema_creates=[TABLE])
    # /shop is only named here, not created: dropping it gives a REST note
    set_section_180(project, (
        "CREATE OR REPLACE REST SERVICE /svc;\n\n"
        "USE REST SERVICE /svc SCHEMA /shop;\n\n"
        "CREATE OR REPLACE REST VIEW /item AS `shop`.`item`;"
    ))
    modeling.update_schema_definition(project, LSP)
    result = change(
        project,
        schema_drops=[{"kind": "table", "name": "item"}],
        rest_drops=[{"kind": "schema", "service": "/svc", "schema": "/shop"}],
    )
    assert all(isinstance(note, dict) for note in result["notes"])
    assert result["rest_notes"] and all(isinstance(note, str) for note in result["rest_notes"])
