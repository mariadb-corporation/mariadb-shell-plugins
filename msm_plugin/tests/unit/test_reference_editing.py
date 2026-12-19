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

"""Writing stored references (lib/reference_editing.py): edit_schema with a
schema, qualified statements through change_statements, and the import from
a live schema."""

import os

import pytest

from msm_plugin.lib import (
    diagrams, editing, live_schema, lsp, management, modeling, reference_editing, references,
    statement_changes,
)
from msm_plugin.lib.diagrams import StaleSchemaError
from msm_plugin.lib.reference_editing import LinkedSchemaError
from msm_plugin.tests.unit import helpers
from msm_plugin.tests.unit.test_references import (
    SAKILA_SQL, new_project, referenced, table_names, write_reference,
)

EDIT_LSP = helpers.find_test_lsp(
    lambda binary: lsp.supports_edit(binary) and lsp.places_statements(binary)
    and lsp.edits_take_outline_objects(binary)
)
needs_edit_lsp = pytest.mark.skipif(
    EDIT_LSP is None,
    reason="no mariadb-lsp binary that edits and takes msm's placement (MSM_TEST_LSP names one)",
)

# The project's table refers to sakila.film; language is referenced by film only
SHOP_SQL = """CREATE TABLE IF NOT EXISTS `orders` (
    `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
    `film_id` SMALLINT UNSIGNED NOT NULL,
    PRIMARY KEY (`id`),
    CONSTRAINT `fk_orders_film` FOREIGN KEY (`film_id`) REFERENCES `sakila`.`film` (`film_id`)
);"""

ACTOR = {
    "name": "actor",
    "columns": [{"name": "actor_id", "type": "SMALLINT UNSIGNED", "nullable": False}],
    "indexes": [{"name": None, "kind": "primary", "columns": ["actor_id"]}],
    "foreign_keys": [],
}


@pytest.fixture
def project(tmp_path):
    """shop, with sakila as a stored reference and its snapshot."""
    path = new_project(tmp_path, "shop", SHOP_SQL)
    write_reference(path, "sakila", SAKILA_SQL)
    management.set_project_settings(path, {"schemaDependencies": ["sakila"]}, EDIT_LSP)
    modeling.update_schema_definition(path, lsp_path=EDIT_LSP)
    return path


def reference_text(project) -> str:
    with open(references.reference_file(os.path.join(project, "development"), "sakila"),
              encoding="utf-8") as f:
        return f.read()


def reference_hash(project) -> str:
    return referenced(project)["sakila"]["source_hash"]


def project_files(project) -> dict:
    found = {}
    for folder, _, names in os.walk(project):
        for name in names:
            path = os.path.join(folder, name)
            with open(path, "rb") as f:
                found[path] = f.read()
    return found


# -----------------------------------------------------------------------------
# Without the binary

def test_a_linked_schema_is_refused_with_its_project_path(tmp_path):
    error = LinkedSchemaError("sakila", "/work/sakila.msm.project")
    assert str(error) == ("The schema `sakila` is kept in the linked project "
                          "`/work/sakila.msm.project`; change it there.")
    assert error.project_path == "/work/sakila.msm.project"
    assert isinstance(error, ValueError)


def test_a_schema_the_project_does_not_refer_to_is_refused(tmp_path):
    path = new_project(tmp_path, "shop", SHOP_SQL)
    management.set_project_settings(
        path, {"schemaDependencies": [{"schema": "sakila", "project": "../sakila.msm.project"}]}
    )
    settings = management.get_project_settings(path)
    with pytest.raises(LinkedSchemaError) as error:
        reference_editing.stored_dependency(path, settings, "SAKILA")
    assert error.value.project_path == os.path.normpath(
        os.path.join(path, "..", "sakila.msm.project"))
    with pytest.raises(ValueError, match="does not refer to the schema `world`"):
        reference_editing.stored_dependency(path, settings, "world")
    assert reference_editing.find_dependency(path, settings, "world") is None
    assert reference_editing.is_own_schema(settings, "SHOP")
    assert not reference_editing.is_own_schema(settings, "sakila")


SNAPSHOT = {"tables": [{"name": "orders", "foreign_keys": [{
    "name": "fk_orders_film",
    "references": {"schema": "Sakila", "table": "film", "columns": ["film_id"]},
}]}]}


@pytest.mark.parametrize("edit, refused", [
    ({"op": "drop_table", "table": "FILM"}, "the table `sakila`.`film`"),
    ({"op": "rename_table", "table": "film", "new_name": "movie"}, "the table"),
    ({"op": "drop_column", "table": "film", "column": "film_id"}, "the column `sakila`.`film`.`film_id`"),
    ({"op": "rename_column", "table": "film", "column": "FILM_ID", "new_name": "id"}, "the column"),
    ({"op": "modify_column", "table": "film", "column": "film_id",
      "new_column": {"name": "id", "type": "INT"}}, "the column"),
    ({"op": "replace_table", "table": {"name": "film", "columns": [{"name": "title"}]}},
     "the column"),
    ({"op": "drop_column", "table": "film", "column": "title"}, None),
    ({"op": "modify_column", "table": "film", "column": "film_id",
      "new_column": {"name": "film_id", "type": "INT"}}, None),
    # A move keeps the column
    ({"op": "modify_column", "table": "film", "column": "film_id",
      "new_column": {"name": "film_id", "type": "INT"}, "after": "title"}, None),
    ({"op": "modify_column", "table": "film", "column": "FILM_ID",
      "new_column": {"name": "film_id", "type": "INT"}, "first": True}, None),
    ({"op": "modify_column", "table": "film", "column": "film_id",
      "new_column": {"name": "id", "type": "INT"}, "after": "title"}, "the column"),
    ({"op": "drop_table", "table": "language"}, None),
    ({"op": "replace_table", "table": {"name": "film", "columns": [{"name": "film_id"}]}}, None),
])
def test_what_the_projects_foreign_keys_point_at_is_kept(edit, refused):
    if refused is None:
        reference_editing.refuse_referenced(SNAPSHOT, "sakila", [edit])
        return
    with pytest.raises(ValueError, match="foreign key `fk_orders_film` of `orders` points at "
                       + refused.replace("`", "\\`").replace(".", "\\.")):
        reference_editing.refuse_referenced(SNAPSHOT, "sakila", [edit])
    # Another schema's tables of that name are not the ones pointed at
    reference_editing.refuse_referenced(SNAPSHOT, "world", [edit])


def test_a_rename_in_a_reference_moves_its_schemas_figures_only():
    diagram = {"figures": [
        {"id": "1", "type": diagrams.TABLE_FIGURE, "table": "film", "name": "film"},
        {"id": "2", "type": diagrams.TABLE_FIGURE, "table": "film", "schema": "sakila", "name": "sakila.film"},
        {"id": "3", "type": diagrams.TABLE_FIGURE, "table": "film", "schema": "world", "name": "world.film"},
    ]}
    edit = {"op": "rename_table", "table": "film", "new_name": "movie"}
    assert editing.rename_in_diagram(diagram, edit, "shop", in_schema="SAKILA")
    assert [(f["table"], f["name"]) for f in diagram["figures"]] == [
        ("film", "film"), ("movie", "sakila.movie"), ("film", "world.film")]


def test_a_reference_keeps_no_foreign_key_into_another_schema():
    sql = ("CREATE TABLE `rental` (\n"
           "  `id` int(11) NOT NULL,\n"
           "  `film_id` int(11) NOT NULL,\n"
           "  `order_id` int(11) NOT NULL,\n"
           "  PRIMARY KEY (`id`),\n"
           "  CONSTRAINT `fk_film` FOREIGN KEY (`film_id`) REFERENCES `film` (`film_id`),\n"
           "  CONSTRAINT `fk_order` FOREIGN KEY (`order_id`) REFERENCES `shop`.`orders` (`id`)\n"
           ") ENGINE=InnoDB AUTO_INCREMENT=7")
    kept, left_out = live_schema.table_sql(sql, "sakila", {"rental", "film"}, other_schemas=False)
    assert "fk_film" in kept and "fk_order" not in kept
    assert left_out == [("fk_order", "shop", "orders")]
    # The live import keeps them
    kept, left_out = live_schema.table_sql(sql, "sakila", {"rental", "film"})
    assert "fk_order" in kept and left_out == []


# -----------------------------------------------------------------------------
# edit_schema with a schema

@needs_edit_lsp
def test_edits_with_a_schema_change_its_reference(project):
    dev_before = open(management.get_schema_development_file_path(project), encoding="utf-8").read()
    with pytest.raises(StaleSchemaError, match="stored reference of `sakila` changed"):
        editing.edit_schema(project, [{"op": "add_table", "table": ACTOR}], "0" * 64,
                            EDIT_LSP, schema="sakila")
    result = editing.edit_schema(
        project, [{"op": "add_table", "table": ACTOR},
                  {"op": "add_column", "table": "language",
                   "column": {"name": "note", "type": "VARCHAR(20)", "nullable": True}}],
        reference_hash(project), EDIT_LSP, schema="SAKILA",
    )
    assert result["schema"] == "sakila"
    assert result["migration"] == [] and result["migration_file"] is None
    text = reference_text(project)
    assert "CREATE TABLE `actor`" in text and "`note` VARCHAR(20)" in text
    # The new table after the file's last one, the project's script untouched
    assert text.index("`language`") < text.index("`actor`")
    assert open(management.get_schema_development_file_path(project),
                encoding="utf-8").read() == dev_before
    assert table_names(referenced(project)["sakila"]) == ["film", "language", "actor"]
    assert not os.path.exists(editing.pending_update_path(
        project, management.get_project_settings(project)))
    # Its rows carry the new hash for the next edit
    schema = modeling._schema_row(result["rows"])["document"]
    assert diagrams.referenced_entries(schema)["sakila"]["source_hash"] == reference_hash(project)


@needs_edit_lsp
def test_a_rename_in_a_reference_moves_the_diagrams_figures(project):
    modeling.create_diagram(project, "d", referenced={"sakila": ["film", "language"]},
                            lsp_path=EDIT_LSP)
    editing.edit_schema(project, [{"op": "rename_table", "table": "language", "new_name": "lang"}],
                        reference_hash(project), EDIT_LSP, schema="sakila")
    diagram = modeling.get_diagram_rows(project, "d")[-1]["document"]
    assert sorted(figure["name"] for figure in diagram["figures"]) == [
        "orders", "sakila.film", "sakila.lang"]
    # film -> lang is still drawn
    assert len(diagram["connections"]) == 2


@needs_edit_lsp
def test_a_reference_edit_the_project_relies_on_is_refused(project):
    before = project_files(project)
    with pytest.raises(ValueError, match="`fk_orders_film` of `orders` points at"):
        editing.edit_schema(project, [{"op": "drop_table", "table": "film"}],
                            reference_hash(project), EDIT_LSP, schema="sakila")
    with pytest.raises(ValueError, match="holds tables, sequences and views only"):
        editing.edit_schema(project, [{"op": "drop_routine", "routine": "p",
                                       "kind": "procedure"}],
                            reference_hash(project), EDIT_LSP, schema="sakila")
    assert project_files(project) == before


@needs_edit_lsp
def test_a_column_the_project_refers_to_may_move_in_its_reference(project, monkeypatch):
    # film_id, which the project's fk_orders_film points at, after title
    move = {"op": "modify_column", "table": "film", "column": "film_id",
            "new_column": {"name": "film_id", "type": "SMALLINT UNSIGNED", "nullable": False,
                           "auto_increment": True},
            "after": "title"}
    calls = []
    monkeypatch.setattr(lsp, "edit", lambda binary, sql, source_dir, request: calls.append(
        request) or {"format": 1, "files": [], "migration": [], "notes": []})
    result = editing.edit_schema(project, [move], reference_hash(project), EDIT_LSP,
                                 schema="sakila")
    # Not refused, and sent as it is: msm places add ops only
    assert calls[0]["edits"] == [move]
    assert result["migration"] == [] and result["migration_file"] is None


# -----------------------------------------------------------------------------
# Qualified statements

@needs_edit_lsp
def test_qualified_statements_go_into_the_reference(project):
    result = statement_changes.apply_statements(
        project,
        ["CREATE TABLE sakila.actor (actor_id SMALLINT UNSIGNED NOT NULL PRIMARY KEY)",
         "CREATE TABLE `customer` (`id` INT NOT NULL PRIMARY KEY)",
         "CREATE VIEW sakila.film_titles AS SELECT title FROM film",
         "DROP TABLE IF EXISTS sakila.nothing"],
        lsp_path=EDIT_LSP,
    )
    entries = result["statements"]
    assert [(e["action"], e.get("schema"), e.get("name") or e.get("names")) for e in entries] == [
        ("added", "sakila", "actor"), ("added", None, "customer"),
        ("added", "sakila", "film_titles"), ("skipped", "sakila", ["nothing"]),
    ]
    reference_file = references.reference_file(os.path.join(project, "development"), "sakila")
    assert entries[0]["file"] == reference_file and entries[0]["line"] > 1
    assert entries[1]["file"] == management.get_schema_development_file_path(project)
    text = reference_text(project)
    assert "CREATE TABLE `actor`" in text and "CREATE VIEW `film_titles`" in text
    # Written unqualified, as the file's own statements are
    assert "sakila" not in text
    entry = referenced(project)["sakila"]
    assert table_names(entry) == ["film", "language", "actor"]
    assert [view["name"] for view in entry["views"]] == ["film_titles"]
    assert [table["name"] for table in helpers.snapshot_file(project)["tables"]] == [
        "orders", "customer"]

    # Again: replaced, unchanged
    again = statement_changes.apply_statements(
        project, ["CREATE TABLE sakila.actor (actor_id SMALLINT UNSIGNED NOT NULL PRIMARY KEY)"],
        lsp_path=EDIT_LSP,
    )
    assert again["statements"][0]["action"] == "unchanged"
    dropped = statement_changes.apply_statements(
        project, ["DROP TABLE sakila.actor", "DROP VIEW sakila.film_titles"], lsp_path=EDIT_LSP,
    )
    assert [e["action"] for e in dropped["statements"]] == ["dropped", "dropped"]
    assert table_names(referenced(project)["sakila"]) == ["film", "language"]


@needs_edit_lsp
def test_a_reference_drop_goes_before_its_creates(project):
    statement_changes.apply_statements(
        project, ["CREATE TABLE sakila.actor (actor_id SMALLINT UNSIGNED NOT NULL PRIMARY KEY)"],
        lsp_path=EDIT_LSP,
    )
    # actor, the last table, is dropped: the new one does not go after it
    result = statement_changes.apply_statements(
        project, ["CREATE TABLE sakila.store (store_id INT NOT NULL PRIMARY KEY)",
                  "DROP TABLE sakila.actor"],
        lsp_path=EDIT_LSP,
    )
    assert [e["action"] for e in result["statements"]] == ["added", "dropped"]
    text = reference_text(project)
    assert "`actor`" not in text and "CREATE TABLE `store`" in text
    assert table_names(referenced(project)["sakila"]) == ["film", "language", "store"]


@needs_edit_lsp
def test_a_reference_without_its_file_gets_one(tmp_path):
    path = new_project(tmp_path, "shop", SHOP_SQL)
    management.set_project_settings(path, {"schemaDependencies": ["sakila"]}, EDIT_LSP)
    statement_changes.apply_statements(
        path, ["CREATE TABLE sakila.film (film_id SMALLINT UNSIGNED NOT NULL PRIMARY KEY)"],
        lsp_path=EDIT_LSP,
    )
    text = reference_text(path)
    assert text.startswith("-- Copyright (c) ")
    assert "-- The objects of the schema `sakila` this project refers to." in text
    assert table_names(referenced(path)["sakila"]) == ["film"]


@needs_edit_lsp
@pytest.mark.parametrize("statements, error, message", [
    (["CREATE TABLE world.city (id INT PRIMARY KEY)"], ValueError,
     "does not refer to the schema `world`"),
    (["CREATE TABLE shop.t (id INT PRIMARY KEY)"], ValueError, "names the schema `shop`"),
    (["CREATE PROCEDURE sakila.p() SELECT 1"], ValueError,
     "holds tables, sequences and views only; `p` is a procedure"),
    (["DROP TABLE sakila.film"], ValueError, "`fk_orders_film` of `orders` points at"),
    (["CREATE TABLE sakila.film (id SMALLINT UNSIGNED NOT NULL PRIMARY KEY)"], ValueError,
     "points at the column `sakila`.`film`.`film_id`"),
    (["DROP TABLE orders, sakila.language"], ValueError, "drops objects of more than one schema"),
])
def test_qualified_statements_msm_does_not_take_are_refused(project, statements, error, message):
    before = project_files(project)
    with pytest.raises(error, match=message):
        statement_changes.apply_statements(project, statements, lsp_path=EDIT_LSP)
    assert project_files(project) == before


@needs_edit_lsp
def test_a_linked_schemas_statement_is_refused(project, tmp_path):
    (tmp_path / "other").mkdir()
    new_project(tmp_path / "other", "world", "CREATE TABLE `city` (`id` INT PRIMARY KEY);")
    management.set_project_settings(project, {"schemaDependencies": [
        "sakila", {"schema": "world", "project": os.path.join(
            "..", "other", "world.msm.project")}]}, EDIT_LSP)
    with pytest.raises(LinkedSchemaError, match="kept in the linked project `"
                       + str(tmp_path / "other" / "world.msm.project")):
        statement_changes.apply_statements(
            project, ["CREATE TABLE world.town (id INT PRIMARY KEY)"], lsp_path=EDIT_LSP)
    with pytest.raises(LinkedSchemaError):
        editing.edit_schema(project, [{"op": "drop_table", "table": "city"}], "x", EDIT_LSP,
                            schema="world")


@needs_edit_lsp
def test_expect_names_the_schema_of_the_object(project):
    with pytest.raises(ValueError, match="creates an object of the schema `sakila`, while its "
                       "expect entry names no schema"):
        statement_changes.apply_statements(
            project, ["CREATE TABLE sakila.actor (actor_id INT PRIMARY KEY)"],
            expect=[{"kind": "table", "name": "actor"}], lsp_path=EDIT_LSP)
    result = statement_changes.apply_statements(
        project, ["CREATE TABLE sakila.actor (actor_id INT PRIMARY KEY)"],
        expect=[{"kind": "table", "name": "actor", "schema": "sakila"}], lsp_path=EDIT_LSP)
    assert result["statements"][0]["schema"] == "sakila"


# -----------------------------------------------------------------------------
# The import from a server

LIVE = "msm_pytest_reference"
OTHER = "msm_pytest_reference_other"


@pytest.fixture
def live(sandbox_session):
    for schema in (LIVE, OTHER):
        sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{schema}`")
        sandbox_session.run_sql(f"CREATE SCHEMA `{schema}`")
    for sql in (
        f"CREATE TABLE `{OTHER}`.`thing` (`id` INT NOT NULL PRIMARY KEY)",
        f"CREATE SEQUENCE `{LIVE}`.`ids`",
        f"CREATE TABLE `{LIVE}`.`language` (`language_id` TINYINT UNSIGNED NOT NULL "
        "AUTO_INCREMENT PRIMARY KEY, `name` CHAR(20) NOT NULL) AUTO_INCREMENT=9",
        f"CREATE TABLE `{LIVE}`.`film` (`film_id` SMALLINT UNSIGNED NOT NULL PRIMARY KEY, "
        "`language_id` TINYINT UNSIGNED NOT NULL, `other_id` INT NOT NULL, "
        "CONSTRAINT `fk_film_language` FOREIGN KEY (`language_id`) "
        f"REFERENCES `{LIVE}`.`language` (`language_id`), "
        f"CONSTRAINT `fk_film_other` FOREIGN KEY (`other_id`) REFERENCES `{OTHER}`.`thing` (`id`))",
        f"CREATE VIEW `{LIVE}`.`titles` AS SELECT `film_id` FROM `{LIVE}`.`film`",
    ):
        sandbox_session.run_sql(sql)
    yield sandbox_session
    for schema in (LIVE, OTHER):
        sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{schema}`")


@needs_edit_lsp
def test_a_live_schema_becomes_a_stored_reference(live, tmp_path):
    path = new_project(tmp_path, "shop", "CREATE TABLE `t` (`id` INT PRIMARY KEY);")
    modeling.update_schema_definition(path, lsp_path=EDIT_LSP)
    with modeling.collected_warnings() as warnings:
        result = reference_editing.import_schema_reference(live, path, LIVE, lsp_path=EDIT_LSP)
    assert (result["schema"], result["dependency_added"]) == (LIVE, True)
    assert (result["tables"], result["sequences"], result["views"]) == (2, 1, 0)
    assert result["file"] in result["files"]
    assert management.get_project_settings(path)["schemaDependencies"] == [LIVE]
    with open(result["file"], encoding="utf-8") as f:
        text = f.read()
    assert f"`{LIVE}`" not in text.split("refers to")[1]
    assert "AUTO_INCREMENT=9" not in text and "DEFINER" not in text
    assert "CONSTRAINT `fk_film_language`" in text and "CONSTRAINT `fk_film_other`" not in text
    assert any("`fk_film_other`" in warning and f"`{OTHER}`.`thing`" in warning
               for warning in warnings)
    entry = referenced(path)[LIVE]
    assert sorted(table_names(entry)) == ["film", "language"]
    assert [sequence["name"] for sequence in entry["sequences"]] == ["ids"]

    # A refresh takes what the file holds, and says what the server lacks now
    live.run_sql(f"DROP SEQUENCE `{LIVE}`.`ids`")
    with modeling.collected_warnings() as warnings:
        again = reference_editing.import_schema_reference(live, path, LIVE, lsp_path=EDIT_LSP)
    assert again["dependency_added"] is False
    assert (again["tables"], again["sequences"]) == (2, 0)
    assert any("sequence `ids` is in the stored reference" in warning for warning in warnings)
    assert any("written anew from the server" in warning for warning in warnings)

    # Some objects only, views too
    only = reference_editing.import_schema_reference(
        live, path, LIVE, {"tables": ["film"], "views": ["titles"]}, lsp_path=EDIT_LSP)
    assert (only["tables"], only["views"]) == (1, 1)
    entry = referenced(path)[LIVE]
    assert table_names(entry) == ["film"] and entry["views"][0]["name"] == "titles"


@needs_edit_lsp
@pytest.mark.parametrize("schema, objects, error, message", [
    ("shop", None, ValueError, "the project's own schema"),
    ("msm_pytest_nothing_here", None, ValueError, "msm_pytest_nothing_here"),
    (LIVE, {"procedures": ["p"]}, ValueError, "tables, sequences and views only"),
    (LIVE, {"tables": ["nothing"]}, ValueError, "has no table `nothing`"),
    (LIVE, {"tables": "film"}, ValueError, "objects.tables has to be a list of names"),
])
def test_an_import_msm_does_not_take_is_refused(live, tmp_path, schema, objects, error, message):
    path = new_project(tmp_path, "shop", "CREATE TABLE `t` (`id` INT PRIMARY KEY);")
    before = project_files(path)
    with pytest.raises(error, match=message):
        reference_editing.import_schema_reference(live, path, schema, objects, lsp_path=EDIT_LSP)
    assert project_files(path) == before


@needs_edit_lsp
def test_an_import_writes_a_reference_msm_cannot_read_anew(live, tmp_path):
    path = new_project(tmp_path, "shop", "CREATE TABLE `t` (`id` INT PRIMARY KEY);")
    reference_editing.import_schema_reference(live, path, LIVE, lsp_path=EDIT_LSP)
    write_reference(path, LIVE, "SOURCE 'elsewhere.sql';\n")
    with modeling.collected_warnings() as warnings:
        result = reference_editing.import_schema_reference(live, path, LIVE, lsp_path=EDIT_LSP)
    assert (result["tables"], result["sequences"]) == (2, 1)
    assert any("was not read" in warning for warning in warnings)


@needs_edit_lsp
def test_a_failed_import_puts_every_file_back(live, tmp_path, monkeypatch):
    path = new_project(tmp_path, "shop", "CREATE TABLE `t` (`id` INT PRIMARY KEY);")
    modeling.update_schema_definition(path, lsp_path=EDIT_LSP)
    before = project_files(path)
    set_settings = management.set_project_settings

    def failing(*args, **kwargs):
        set_settings(*args, **kwargs)
        raise RuntimeError("after the settings were written")

    monkeypatch.setattr(management, "set_project_settings", failing)
    with pytest.raises(RuntimeError):
        reference_editing.import_schema_reference(live, path, LIVE, lsp_path=EDIT_LSP)
    assert project_files(path) == before
    assert not os.path.exists(os.path.join(path, "development", "references"))


@needs_edit_lsp
def test_the_server_spells_the_schemas_name(live):
    assert live_schema.server_schema_name(live, LIVE.upper()) == LIVE
    assert live_schema.server_schema_name(live, LIVE) == LIVE
    assert live_schema.server_schema_name(live, "msm_pytest_nothing_here") == \
        "msm_pytest_nothing_here"


# -----------------------------------------------------------------------------
# Foreign keys into referenced schemas (lsp-server #78)

REFERENCED_LSP = helpers.find_test_lsp(
    lambda binary: lsp.supports_edit(binary) and lsp.places_statements(binary)
    and lsp.takes_referenced_schemas(binary)
)
needs_referenced_lsp = pytest.mark.skipif(
    REFERENCED_LSP is None,
    reason="no mariadb-lsp binary that takes referenced_schemas (MSM_TEST_LSP names one)",
)

RENTAL = ("CREATE TABLE {name} (`id` INT NOT NULL PRIMARY KEY, "
          "`film_id` SMALLINT UNSIGNED NOT NULL, "
          "CONSTRAINT `fk_rental_film` FOREIGN KEY (`film_id`) "
          "REFERENCES `{schema}`.`{table}` (`{column}`))")


def rental(schema="sakila", table="film", column="film_id", name="`rental`") -> str:
    return RENTAL.format(schema=schema, table=table, column=column, name=name)


def key_edit(schema: str, table: str, column: str, into: str = "orders") -> dict:
    return {"op": "add_foreign_key", "table": into, "foreign_key": {
        "columns": [column], "references": {"schema": schema, "table": table,
                                            "columns": [column]}}}


def test_the_request_takes_names_of_tables_and_columns_only():
    document = {"referenced_schemas": [
        {"name": "sakila", "origin": "file", "source_hash": "x", "views": [{"name": "v"}],
         "tables": [{"name": "film", "range": {}, "indexes": [],
                     "columns": [{"name": "film_id", "type": "INT"}]}]},
        {"origin": "file", "tables": []},
    ]}
    assert references.edit_request_entries(document, "shop") == [
        {"name": "sakila", "tables": [{"name": "film", "columns": [{"name": "film_id"}]}]}]
    # Never the schema the request is of
    assert references.edit_request_entries(document, "SAKILA") == []
    assert references.edit_request_entries(None, "shop") == []


def test_the_foreign_keys_edits_add_into_other_schemas_are_found():
    key = {"name": "fk", "columns": ["a"], "references": {"schema": "s", "table": "t"}}
    own = [{"references": {"table": "t"}}, {"references": {"schema": "", "table": "t"}},
           {"references": {"schema": "SHOP", "table": "t"}}]
    edits = [
        {"op": "add_foreign_key", "table": "t1", "foreign_key": key},
        {"op": "replace_table", "table": {"name": "t2", "foreign_keys": [key, *own]}},
        {"op": "drop_foreign_key", "table": "t3", "name": "fk"},
    ]
    assert references.keys_into_other_schemas(edits, "shop") == [
        ("t1", key, "s"), ("t2", key, "s")]


@needs_referenced_lsp
def test_a_table_refers_to_a_referenced_schemas_table(project):
    result = statement_changes.apply_statements(project, [rental()], lsp_path=REFERENCED_LSP)
    assert result["statements"][0]["action"] == "added"
    with open(management.get_schema_development_file_path(project), encoding="utf-8") as f:
        assert "REFERENCES `sakila`.`film` (`film_id`)" in f.read()
    table = next(t for t in helpers.snapshot_file(project)["tables"] if t["name"] == "rental")
    assert table["foreign_keys"][0]["references"]["schema"] == "sakila"

    # And a key added to an existing table, through edit_schema
    hash_ = helpers.snapshot_file(project)["source_hash"]
    editing.edit_schema(project, [
        {"op": "add_column", "table": "orders",
         "column": {"name": "language_id", "type": "TINYINT UNSIGNED", "nullable": False}},
        key_edit("sakila", "language", "language_id"),
    ], hash_, REFERENCED_LSP)
    orders = next(t for t in helpers.snapshot_file(project)["tables"] if t["name"] == "orders")
    assert {key["references"]["table"] for key in orders["foreign_keys"]} == {"film", "language"}


@needs_referenced_lsp
@pytest.mark.parametrize("statement, message", [
    (rental("world", "city", "id"),
     "`fk_rental_film` of `rental` refers to `world`.`city`, a schema the project does not "
     "refer to: add `world` to the project's schemaDependencies"),
    (rental(column="nothing"), "nothing"),
    (rental(table="actor"), "actor"),
])
def test_a_foreign_key_into_another_schema_msm_cannot_check_is_refused(project, statement,
                                                                       message):
    before = project_files(project)
    with pytest.raises(ValueError, match=message):
        statement_changes.apply_statements(project, [statement], lsp_path=REFERENCED_LSP)
    assert project_files(project) == before


def test_an_older_binary_is_refused_for_a_referenced_schemas_key(project, monkeypatch):
    monkeypatch.setattr(lsp, "takes_referenced_schemas", lambda binary: False)
    project_ = modeling._Project.load(project)
    with pytest.raises(ValueError, match="cannot look up the tables of another schema"):
        editing.referenced_schemas_request(
            project_, "mariadb-lsp", [key_edit("sakila", "language", "language_id")], "shop")
    # The key orders has already is kept
    assert editing.referenced_schemas_request(
        project_, "mariadb-lsp", [key_edit("sakila", "film", "film_id")], "shop") == []
    # A key in the project's own schema needs nothing
    assert editing.referenced_schemas_request(
        project_, "mariadb-lsp", [key_edit("SHOP", "orders", "id")], "shop") == []


@needs_referenced_lsp
def test_a_reference_keeps_its_foreign_keys_between_its_own_tables(project):
    before = project_files(project)
    with pytest.raises(ValueError, match="keeps the foreign keys between its own tables only"):
        statement_changes.apply_statements(
            project, [rental("shop", "orders", "id", name="sakila.rental")],
            lsp_path=REFERENCED_LSP)
    assert project_files(project) == before


@needs_referenced_lsp
def test_a_key_may_refer_to_a_table_the_same_call_adds_to_the_reference(project):
    result = statement_changes.apply_statements(
        project, [rental(table="actor", column="actor_id"),
                  "CREATE TABLE sakila.actor (actor_id SMALLINT UNSIGNED NOT NULL PRIMARY KEY)"],
        lsp_path=REFERENCED_LSP,
    )
    assert [e["action"] for e in result["statements"]] == ["added", "added"]
    assert "CREATE TABLE `actor`" in reference_text(project)


@needs_referenced_lsp
def test_a_key_may_refer_to_a_table_the_snapshot_does_not_have_yet(project):
    path = references.reference_file(os.path.join(project, "development"), "sakila")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\nCREATE TABLE `actor` (`actor_id` SMALLINT UNSIGNED NOT NULL PRIMARY KEY);\n")
    result = statement_changes.apply_statements(
        project, [rental(table="actor", column="actor_id")], lsp_path=REFERENCED_LSP)
    assert result["statements"][0]["action"] == "added"


@needs_referenced_lsp
def test_a_key_the_table_has_already_is_kept_without_a_dependency(tmp_path, monkeypatch):
    table = rental("world", "city", "id")
    path = new_project(tmp_path, "shop", table + ";")
    modeling.update_schema_definition(path, lsp_path=REFERENCED_LSP)
    changed = table.replace("PRIMARY KEY, ", "PRIMARY KEY, `note` INT, ")
    result = statement_changes.apply_statements(path, [changed], lsp_path=REFERENCED_LSP)
    assert result["statements"][0]["action"] == "replaced"
    # An older binary too
    monkeypatch.setattr(lsp, "takes_referenced_schemas", lambda binary: False)
    statement_changes.apply_statements(
        path, [changed.replace("`note` INT", "`note` BIGINT")], lsp_path=REFERENCED_LSP)
