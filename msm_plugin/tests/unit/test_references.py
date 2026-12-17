# Copyright (c) 2026, MariaDB plc.
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
# This program is designed to work with certain software (including
# but not limited to OpenSSL) that is licensed under separate terms, as
# designated in a particular file or component or in included license
# documentation.  The authors of MySQL hereby grant you an additional
# permission to link the program and your derivative works with the
# separately licensed software that they have either included with
# the program or referenced in the documentation.
# This program is distributed in the hope that it will be useful,  but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""The schemas a project references (lib/references.py) and their objects
in the development snapshot (modeling's referenced_schemas)."""

import os
import shutil

import pytest

from msm_plugin.lib import diagrams, lsp, management, modeling, references, source
from msm_plugin.lib.management import create_schema_project_folder
from msm_plugin.tests.unit import helpers

LSP = lsp.find_lsp()
needs_lsp = pytest.mark.skipif(LSP is None, reason="no mariadb-lsp binary")

SHOP_SQL = """CREATE TABLE IF NOT EXISTS `orders` (
    `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
    `film_id` SMALLINT UNSIGNED NOT NULL,
    PRIMARY KEY (`id`),
    CONSTRAINT `fk_orders_film` FOREIGN KEY (`film_id`) REFERENCES `sakila`.`film` (`film_id`)
);"""

SAKILA_SQL = """CREATE TABLE `film` (
    `film_id` SMALLINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `title` VARCHAR(128) NOT NULL,
    `language_id` TINYINT UNSIGNED NOT NULL,
    PRIMARY KEY (`film_id`),
    CONSTRAINT `fk_film_language` FOREIGN KEY (`language_id`) REFERENCES `language` (`language_id`)
);

CREATE TABLE `language` (
    `language_id` TINYINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `name` CHAR(20) NOT NULL,
    PRIMARY KEY (`language_id`)
);
"""


def new_project(parent, schema_name, sql) -> str:
    path = create_schema_project_folder(
        schema_name=schema_name, target_path=str(parent), copyright_holder="Example Ltd.",
        license="MIT",
    )
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("140", "\n" + sql + "\n", dev_file)
    return path


@pytest.fixture
def project(tmp_path):
    """The project of `shop`, whose table references sakila's film."""
    return new_project(tmp_path, "shop", SHOP_SQL)


def write_reference(project_path, schema, sql) -> str:
    path = references.reference_file(os.path.join(project_path, "development"), schema)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(sql)
    return path


def referenced(project_path) -> dict:
    """The snapshot's referenced schemas, by name."""
    return {
        entry["name"]: entry
        for entry in helpers.snapshot_file(project_path).get(diagrams.REFERENCED_SCHEMAS_MEMBER, [])
    }


def table_names(entry) -> list:
    return [table["name"] for table in entry["tables"]]


# -----------------------------------------------------------------------------
# The setting


@pytest.mark.parametrize("value, message", [
    ("sakila", "must be a list"),
    ([""], "cannot be empty"),
    ([3], "a schema name or an object"),
    ([{"schema": "sakila"}], "needs `project`"),
    ([{"schema": "sakila", "project": "../s", "x": 1}], "not x"),
    (["sakila", "SAKILA"], "twice"),
    (["sakila", {"schema": "Sakila", "project": "../s"}], "twice"),
    (["Shop"], "own schema"),
    (["a b", "a_b"], "would both be kept in `a_b.sql`"),
    (["bad "], "no space at its end"),
])
def test_dependencies_msm_cannot_read_are_refused(project, value, message):
    before = helpers.read_project_settings_file(project)
    with pytest.raises(ValueError, match=message):
        management.set_project_settings(project, {"schemaDependencies": value})
    assert helpers.read_project_settings_file(project) == before


def test_a_linked_project_makes_the_project_format_2(project):
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    assert helpers.read_project_settings_file(project)["formatVersion"] == management.BASE_FORMAT_VERSION

    linked = [{"schema": "sakila", "project": "../sakila.msm.project"}]
    management.set_project_settings(project, {"schemaDependencies": linked})
    stored = helpers.read_project_settings_file(project)
    assert stored["formatVersion"] == management.LINKS_FORMAT_VERSION
    assert stored["schemaDependencies"] == linked
    assert management.get_project_settings(project)["schemaDependencies"] == linked

    # Back to names only: readable by an older msm again
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    assert helpers.read_project_settings_file(project)["formatVersion"] == management.BASE_FORMAT_VERSION


def test_references_are_read_from_both_forms():
    found = references.checked(["a", {"schema": "b", "project": "../b.msm.project"}])
    assert [(d.schema, d.origin, d.project) for d in found] == [
        ("a", "file", None), ("b", "project", "../b.msm.project")
    ]
    assert references.checked(None) == []


# -----------------------------------------------------------------------------
# Stored references


@needs_lsp
def test_a_stored_reference_is_in_the_snapshot_not_in_the_catalog(project):
    write_reference(project, "sakila", SAKILA_SQL)
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    modeling.update_schema_definition(project)

    entry = referenced(project)["sakila"]
    assert entry["origin"] == "file"
    assert entry["files"] == ["references/sakila.sql"]
    assert "error" not in entry
    assert table_names(entry) == ["film", "language"]
    film = entry["tables"][0]
    # An unqualified foreign key of a referenced schema is into that schema
    assert film["foreign_keys"][0]["references"]["schema"] is None
    assert film["range"]["start"]["line"] == 0
    # The project's own objects are its own only
    assert [table["name"] for table in helpers.snapshot_file(project)["tables"]] == ["orders"]

    catalog = next(
        row for row in modeling._view_rows(modeling._Project.load(project))
        if row["format"] == diagrams.CATALOG_FORMAT
    )
    assert diagrams.REFERENCED_SCHEMAS_MEMBER not in catalog["document"]

    info = modeling.list_diagrams(project)["schema_definition"]
    assert info["current"] is True
    assert info["referenced_schemas"] == [
        {"name": "sakila", "origin": "file", "tables": 2, "current": True}
    ]


@needs_lsp
def test_a_changed_reference_is_read_again(project):
    write_reference(project, "sakila", SAKILA_SQL)
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    modeling.update_schema_definition(project)

    write_reference(project, "sakila", SAKILA_SQL + "\nCREATE TABLE `actor` (`actor_id` INT PRIMARY KEY);\n")
    info = modeling.list_diagrams(project)["schema_definition"]
    # The project's own snapshot is still current; the reference is not
    assert info["current"] is True
    assert info["referenced_schemas"][0]["current"] is False

    written = modeling.update_referenced_schemas(project)
    assert helpers.snapshot_path(project) in written
    assert table_names(referenced(project)["sakila"]) == ["film", "language", "actor"]
    assert modeling.update_referenced_schemas(project) == []


@needs_lsp
def test_a_dependency_without_its_file_has_no_objects(project):
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    modeling.update_schema_definition(project)
    entry = referenced(project)["sakila"]
    assert entry["source_hash"] is None and entry["tables"] == [] and "error" not in entry
    assert modeling.list_diagrams(project)["schema_definition"]["referenced_schemas"][0]["current"]


@needs_lsp
def test_dependencies_set_later_reach_a_current_snapshot(project):
    modeling.update_schema_definition(project)
    assert diagrams.REFERENCED_SCHEMAS_MEMBER not in helpers.snapshot_file(project)

    write_reference(project, "sakila", SAKILA_SQL)
    written = management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    assert helpers.snapshot_path(project) in written
    assert table_names(referenced(project)["sakila"]) == ["film", "language"]

    management.set_project_settings(project, {"schemaDependencies": None})
    assert diagrams.REFERENCED_SCHEMAS_MEMBER not in helpers.snapshot_file(project)


@needs_lsp
def test_a_reference_that_cannot_be_read_keeps_its_objects(project):
    write_reference(project, "sakila", SAKILA_SQL)
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    modeling.update_schema_definition(project)

    write_reference(project, "sakila", "SOURCE './other.sql';\n")
    result = modeling.update_schema_definition(project)
    assert any("`sakila` could not be read" in warning for warning in result["warnings"])
    entry = referenced(project)["sakila"]
    assert "SOURCE directive" in entry["error"]
    assert table_names(entry) == ["film", "language"]
    assert modeling.list_diagrams(project)["schema_definition"]["referenced_schemas"][0][
        "current"] is False

    write_reference(project, "sakila", "CREATE TABLE `film` (`film_id` INT PRIMARY KEY;\n")
    modeling.update_schema_definition(project)
    assert "were not applied" in referenced(project)["sakila"]["error"]


@needs_lsp
def test_another_schema_in_a_reference_is_left_out(project):
    write_reference(project, "sakila", SAKILA_SQL + "CREATE TABLE `other`.`t` (`id` INT);\n")
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    result = modeling.update_schema_definition(project)
    assert any("those of `other` are left out" in warning for warning in result["warnings"])
    assert table_names(referenced(project)["sakila"]) == ["film", "language"]


@needs_lsp
def test_referenced_positions_stay_when_section_160_grows(project):
    write_reference(project, "sakila", SAKILA_SQL)
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    modeling.update_schema_definition(project)
    before = referenced(project)["sakila"]

    # A diagram makes the inline VIEW longer: the script's later lines move
    modeling.create_diagram(project, "Main")
    assert referenced(project)["sakila"] == before


@needs_lsp
def test_a_release_holds_no_reference(project):
    write_reference(project, "sakila", SAKILA_SQL)
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    files = management.prepare_release(
        schema_project_path=project, version="0.0.1", next_version="0.0.2"
    )
    version_file = next(path for path in files if "versions" in path)
    with open(version_file, encoding="utf-8") as f:
        released = f.read()
    assert "`language`" not in released
    assert "msm_schema_diagrams" in released and "referenced_schemas" not in released


# -----------------------------------------------------------------------------
# Linked projects


@needs_lsp
def test_a_linked_project_is_read_where_it_is(tmp_path, project):
    sakila = new_project(tmp_path, "sakila", SAKILA_SQL)
    modeling.update_schema_definition(sakila)
    stored = helpers.snapshot_file(sakila)
    link = os.path.relpath(sakila, project)

    management.set_project_settings(
        project, {"schemaDependencies": [{"schema": "sakila", "project": link}]}
    )
    modeling.update_schema_definition(project)
    entry = referenced(project)["sakila"]
    assert entry["origin"] == "project" and entry["project"] == link
    assert entry["source_hash"] == stored["source_hash"]
    assert entry["files"] == stored["files"]
    assert entry["tables"] == stored["tables"]
    assert diagrams.REFERENCED_SCHEMAS_MEMBER not in stored


@needs_lsp
def test_a_stale_linked_project_is_outlined_not_written(tmp_path, project):
    sakila = new_project(tmp_path, "sakila", SAKILA_SQL)
    management.set_project_settings(
        project,
        {"schemaDependencies": [{"schema": "sakila", "project": os.path.relpath(sakila, project)}]},
    )
    assert not os.path.exists(helpers.snapshot_path(sakila))
    modeling.update_schema_definition(project)
    assert table_names(referenced(project)["sakila"]) == ["film", "language"]
    assert not os.path.exists(helpers.snapshot_path(sakila))

    dev_file = management.get_schema_development_file_path(sakila)
    management.set_section_sql_content(
        "140", "\n" + SAKILA_SQL + "\nCREATE TABLE `actor` (`actor_id` INT PRIMARY KEY);\n",
        dev_file,
    )
    assert modeling.list_diagrams(project)["schema_definition"]["referenced_schemas"][0][
        "current"] is False
    modeling.update_referenced_schemas(project)
    assert table_names(referenced(project)["sakila"]) == ["film", "language", "actor"]


@needs_lsp
def test_references_only_reads_the_referenced_schemas_again(tmp_path, project):
    with pytest.raises(ValueError, match="has no schema snapshot yet.*without references_only"):
        modeling.update_references_only(project)
    sakila = new_project(tmp_path, "sakila", SAKILA_SQL)
    management.set_project_settings(
        project,
        {"schemaDependencies": [{"schema": "sakila", "project": os.path.relpath(sakila, project)}]},
    )
    modeling.update_schema_definition(project)
    assert modeling.update_references_only(project) == {
        "files": [], "warnings": []
    }

    # The linked project and the project's own script change
    actor = "\nCREATE TABLE `actor` (`actor_id` INT PRIMARY KEY);\n"
    management.set_section_sql_content(
        "140", "\n" + SAKILA_SQL + actor, management.get_schema_development_file_path(sakila)
    )
    management.set_section_sql_content(
        "140", "\n" + SHOP_SQL + actor, management.get_schema_development_file_path(project)
    )
    result = modeling.update_references_only(project)
    assert helpers.snapshot_path(project) in result["files"] and result["warnings"] == []
    assert table_names(referenced(project)["sakila"]) == ["film", "language", "actor"]
    # The project's own objects stay as the snapshot had them
    assert "actor" not in [table["name"] for table in helpers.snapshot_file(project)["tables"]]

    shutil.rmtree(sakila)
    result = modeling.update_references_only(project)
    assert any("`sakila` could not be read" in warning for warning in result["warnings"])
    entry = referenced(project)["sakila"]
    assert "error" in entry and table_names(entry) == ["film", "language", "actor"]


@needs_lsp
def test_a_missing_linked_project_is_an_error_not_a_failure(tmp_path, project):
    management.set_project_settings(
        project, {"schemaDependencies": [{"schema": "sakila", "project": "../gone.msm.project"}]}
    )
    result = modeling.update_schema_definition(project)
    assert any("`sakila` could not be read" in warning for warning in result["warnings"])
    entry = referenced(project)["sakila"]
    assert entry["tables"] == [] and "error" in entry

    management.set_project_settings(
        project, {"schemaDependencies": [{"schema": "sakila", "project": "."}]}
    )
    assert "the project itself" in referenced(project)["sakila"]["error"]


@needs_lsp
def test_a_linked_project_of_another_schema_is_warned_about(tmp_path, project):
    other = new_project(tmp_path, "films", SAKILA_SQL)
    management.set_project_settings(
        project,
        {"schemaDependencies": [{"schema": "sakila", "project": os.path.relpath(other, project)}]},
    )
    result = modeling.update_schema_definition(project)
    assert any("is of the schema `films`" in warning for warning in result["warnings"])
    assert table_names(referenced(project)["sakila"]) == ["film", "language"]


@needs_lsp
def test_reading_a_linked_project_goes_through_the_include_check(tmp_path, project):
    sakila = new_project(tmp_path, "sakila", SAKILA_SQL)
    management.set_project_settings(
        project,
        {"schemaDependencies": [{"schema": "sakila", "project": os.path.relpath(sakila, project)}]},
    )

    def check(path):
        if os.path.realpath(path).startswith(os.path.realpath(sakila)):
            raise ValueError("not allowed")
        return path

    with source.checked_includes(check):
        modeling.update_schema_definition(project)
    assert referenced(project)["sakila"]["error"] == "not allowed"


@needs_lsp
def test_a_notice_change_keeps_a_reference_current(project, monkeypatch):
    """Reference files carry the project's notices: a change of the years
    that moves no line keeps their entries current, outlined once."""
    dev_file = management.get_schema_development_file_path(project)
    with open(dev_file, encoding="utf-8") as f:
        notices = f.read().split("\n\n", 1)[0]
    path = write_reference(project, "sakila", notices + "\n\n" + SAKILA_SQL)
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    modeling.update_schema_definition(project)
    before = referenced(project)["sakila"]

    copyrights = management.get_project_settings(project)["copyrights"]
    copyrights[0]["yearOfCreation"] = "2020"

    def outlined(*args):
        raise AssertionError("the reference was outlined again")

    monkeypatch.setattr(modeling, "_stored_reference", outlined)
    written = management.set_project_settings(project, {"copyrights": copyrights})
    assert path in written
    with open(path, encoding="utf-8") as f:
        assert "2020, " in f.read()

    after = referenced(project)["sakila"]
    assert after["source_hash"] != before["source_hash"]
    assert {**after, "source_hash": None} == {**before, "source_hash": None}
    info = modeling.list_diagrams(project)["schema_definition"]
    assert info["current"] and info["referenced_schemas"][0]["current"]


def test_stored_dependencies_are_read_leniently():
    """A setting written before checked() (format 1 took any non-empty
    string) or by hand never blocks the project: what checked() refuses is
    left out."""
    settings = {"schemaDependencies": ["sakila", "SAKILA", "bad ", 3, "a b", "a_b",
                                       {"schema": "films", "project": "../f"}]}
    assert [(d.schema, d.project) for d in references.dependencies(settings)] == [
        ("sakila", None), ("a b", None), ("films", "../f")
    ]
    assert references.dependencies({"schemaDependencies": "sakila"}) == []


@needs_lsp
@pytest.mark.parametrize("refused", ["msm.project.json", "development/sakila_next.sql"])
def test_every_file_of_a_linked_project_goes_through_the_include_check(
    tmp_path, project, refused
):
    """Not only its folder: a file in an allowed folder may be a link to one
    the caller may not read."""
    sakila = new_project(tmp_path, "sakila", SAKILA_SQL)
    management.set_project_settings(
        project,
        {"schemaDependencies": [{"schema": "sakila", "project": os.path.relpath(sakila, project)}]},
    )
    refused_path = os.path.realpath(os.path.join(sakila, refused))

    def check(path):
        if os.path.realpath(path) == refused_path:
            raise ValueError("not allowed")
        return path

    with source.checked_includes(check):
        modeling.update_schema_definition(project)
    entry = referenced(project)["sakila"]
    assert entry["error"] == "not allowed" and entry["tables"] == []


def test_stored_dependencies_msm_refuses_now_do_not_block_other_settings(project):
    """Format 1 took any non-empty names; only a value given is checked."""
    helpers.set_project_setting(project, "schemaDependencies", ["sakila", "Sakila", "shop"])
    management.set_project_settings(project, {"maxInlineSectionSize": 20000})
    assert management.get_project_settings(project)["maxInlineSectionSize"] == 20000
    with pytest.raises(ValueError, match="twice"):
        management.set_project_settings(project, {"schemaDependencies": ["sakila", "Sakila"]})


@needs_lsp
def test_a_hand_edited_referenced_schemas_member_is_listed_without_failing(project):
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    modeling.update_schema_definition(project)
    path = helpers.snapshot_path(project)
    document = helpers.snapshot_file(project)
    document[diagrams.REFERENCED_SCHEMAS_MEMBER].insert(0, "sakila")
    with open(path, "w", encoding="utf-8") as f:
        f.write(diagrams.dump_snapshot(document))

    listed = modeling.list_diagrams(project)["schema_definition"]["referenced_schemas"]
    assert [item["name"] for item in listed] == ["sakila"]


# -----------------------------------------------------------------------------
# Diagrams: figures and connections of referenced schemas


def _fk(name, table, schema=None, column="x"):
    return {
        "name": name, "columns": [column],
        "references": {"schema": schema, "table": table, "columns": [column]},
    }


# The snapshot of `shop`: orders references sakila's film, which references
# sakila's language (the key names no schema: it is into sakila)
SNAPSHOT = {
    "schema": "shop",
    "tables": [
        {"name": "orders", "columns": [], "foreign_keys": [_fk("fk_orders_film", "film", "sakila")]},
        {"name": "film", "columns": [], "foreign_keys": []},
    ],
    diagrams.REFERENCED_SCHEMAS_MEMBER: [{
        "name": "sakila", "origin": "file",
        "tables": [
            {"name": "film", "columns": [], "foreign_keys": [_fk("fk_film_language", "language")]},
            {"name": "language", "columns": [], "foreign_keys": []},
        ],
    }],
}


def _snapshot(**entry_changes) -> dict:
    snapshot = dict(SNAPSHOT)
    snapshot[diagrams.REFERENCED_SCHEMAS_MEMBER] = [
        {**SNAPSHOT[diagrams.REFERENCED_SCHEMAS_MEMBER][0], **entry_changes}
    ]
    return snapshot


def _figure(figure_id, table, schema=None) -> dict:
    figure = {"id": figure_id, "type": diagrams.TABLE_FIGURE, "name": table, "table": table}
    if schema is not None:
        figure.update(schema=schema, name=f"{schema}.{table}")
    return figure


def _connection(connection_id, start, end, foreign_key, table) -> dict:
    return {"id": connection_id, "startFigure": start, "endFigure": end,
            "foreignKey": foreign_key, "table": table}


def _diagram() -> dict:
    return {
        "format": diagrams.DIAGRAM_FORMAT, "name": "d", "layers": [],
        "figures": [
            _figure("o", "orders"), _figure("f", "film", "sakila"),
            _figure("l", "language", "Sakila"), _figure("own", "film"),
        ],
        "connections": [
            _connection("c1", "o", "f", "old_name", "orders"),
            _connection("c2", "f", "l", "fk_film_language", "film"),
        ],
    }


def test_a_foreign_key_parent_is_keyed_by_its_schema():
    assert diagrams.foreign_key_parent(_fk("k", "Film"), None, "shop") == (None, "film")
    assert diagrams.foreign_key_parent(_fk("k", "film", "Sakila"), None, "shop") == (
        "sakila", "film")
    assert diagrams.foreign_key_parent(_fk("k", "orders", "SHOP"), "sakila", "shop") == (
        None, "orders")
    # A referenced table's key that names no schema is into its own
    assert diagrams.foreign_key_parent(_fk("k", "language"), "sakila", "shop") == (
        "sakila", "language")


def test_a_figure_of_the_projects_own_schema_has_no_other_schema():
    assert diagrams.figure_schema(_figure("a", "film"), "shop") is None
    assert diagrams.figure_schema(_figure("a", "film", "SHOP"), "shop") is None
    assert diagrams.figure_schema(_figure("a", "film", "Sakila"), "shop") == "sakila"
    group = {"type": diagrams.ROUTINE_GROUP_FIGURE, "schema": "sakila", "routines": []}
    assert diagrams.figure_schema(group, "shop") is None


def test_figures_of_referenced_schemas_are_reconciled_with_their_connections():
    diagram = _diagram()
    diagram["figures"].append(_figure("gone", "actor", "sakila"))
    diagram["figures"].append(_figure("other", "film", "world"))
    assert diagrams.reconcile_diagram(diagram, SNAPSHOT)

    assert [figure["id"] for figure in diagram["figures"]] == ["o", "f", "l", "own"]
    # The key into sakila's film keeps its line, renamed; so does the key
    # between two of sakila's tables
    assert [(c["id"], c["foreignKey"], c["table"]) for c in diagram["connections"]] == [
        ("c1", "fk_orders_film", "orders"), ("c2", "fk_film_language", "film")
    ]


def test_a_connection_to_the_own_table_of_a_referenced_name_is_dropped():
    diagram = _diagram()
    # orders' key is into sakila's film, not into shop's film
    diagram["connections"] = [_connection("c1", "o", "own", "fk_orders_film", "orders")]
    assert diagrams.reconcile_diagram(diagram, SNAPSHOT)
    assert diagram["connections"] == []


def test_a_referenced_schema_that_cannot_be_read_keeps_its_figures():
    diagram = _diagram()
    diagram["figures"].append(_figure("a", "actor", "sakila"))
    diagram["connections"].append(_connection("c3", "a", "f", "fk_any", "actor"))
    snapshot = _snapshot(tables=[], error="gone")
    diagrams.reconcile_diagram(diagram, snapshot)

    assert [figure["id"] for figure in diagram["figures"]] == ["o", "f", "l", "own", "a"]
    # The connections from its tables stay as they are; one from the
    # project's own table is matched, as it needs only the key
    assert [(c["id"], c["foreignKey"]) for c in diagram["connections"]] == [
        ("c1", "fk_orders_film"), ("c2", "fk_film_language"), ("c3", "fk_any")
    ]


def test_a_damaged_referenced_entry_does_not_stop_the_reconcile():
    diagram = _diagram()
    tables = SNAPSHOT[diagrams.REFERENCED_SCHEMAS_MEMBER][0]["tables"]
    damaged = [5, {"noname": 1}, {**tables[0], "foreign_keys": [7, *tables[0]["foreign_keys"]]},
               tables[1]]
    diagrams.reconcile_diagram(diagram, _snapshot(tables=damaged))
    assert [figure["id"] for figure in diagram["figures"]] == ["o", "f", "l", "own"]
    assert [c["id"] for c in diagram["connections"]] == ["c1", "c2"]


def test_a_referenced_figure_without_its_table_member_is_found_by_its_name():
    diagram = _diagram()
    del diagram["figures"][1]["table"]  # name sakila.film, schema sakila
    diagrams.reconcile_diagram(diagram, SNAPSHOT)
    assert [figure["id"] for figure in diagram["figures"]] == ["o", "f", "l", "own"]
    assert diagrams.figure_label(diagram["figures"][1], "shop") == "sakila.film"


def test_the_figures_of_a_schema_no_longer_referenced_go():
    diagram = _diagram()
    snapshot = {key: value for key, value in SNAPSHOT.items()
                if key != diagrams.REFERENCED_SCHEMAS_MEMBER}
    assert diagrams.reconcile_diagram(diagram, snapshot)
    assert [figure["id"] for figure in diagram["figures"]] == ["o", "own"]
    assert diagram["connections"] == []


def test_a_rename_leaves_a_referenced_schemas_figure_alone():
    from msm_plugin.lib import editing

    diagram = _diagram()
    assert editing.rename_in_diagram(
        diagram, {"op": "rename_table", "table": "film", "new_name": "movie"}, "shop"
    )
    assert [(figure["id"], figure["table"]) for figure in diagram["figures"]] == [
        ("o", "orders"), ("f", "film"), ("l", "language"), ("own", "movie")
    ]


def test_diagram_edits_name_a_referenced_figure_by_its_schema():
    from msm_plugin.lib import diagram_edits

    diagram = _diagram()
    for figure in diagram["figures"]:
        figure.update(left=0.0, top=0.0, width=100.0, height=50.0)
    document, changed = diagram_edits.apply_edits(diagram, [
        {"op": "set_figure", "figure": "sakila.film", "color": "#FFFFFF"},
        {"op": "set_connection", "table": "sakila.film", "foreignKey": "fk_film_language",
         "visible": False},
    ], "shop")
    assert [figure["id"] for figure in document["figures"] if figure.get("color")] == ["f"]
    assert [c["id"] for c in document["connections"] if c.get("visible") is False] == ["c2"]
    # The bare name is the project's own table
    document, _ = diagram_edits.apply_edits(
        diagram, [{"op": "set_figure", "figure": "FILM", "color": "#000000"}], "shop"
    )
    assert [figure["id"] for figure in document["figures"] if figure.get("color")] == ["own"]
    # A figure whose schema is the project's own is found by its bare name
    diagram["figures"][3]["schema"] = "SHOP"
    document, _ = diagram_edits.apply_edits(
        diagram, [{"op": "set_figure", "figure": "film", "color": "#000000"}], "shop"
    )
    assert [figure["id"] for figure in document["figures"] if figure.get("color")] == ["own"]


def _sakila_project(project):
    """The project with a stored reference of sakila and its snapshot."""
    write_reference(project, "sakila", SAKILA_SQL)
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    modeling.update_schema_definition(project)
    return project


def _stored_diagram(project, name) -> dict:
    return modeling.get_diagram_rows(project, name)[-1]["document"]


@needs_lsp
def test_a_diagram_shows_referenced_objects_only_when_named(project):
    _sakila_project(project)
    modeling.create_diagram(project, "plain")
    plain = _stored_diagram(project, "plain")
    assert [figure["name"] for figure in plain["figures"]] == ["orders"]
    assert plain["connections"] == []

    result = modeling.create_diagram(
        project, "with sakila", referenced={"SAKILA": ["film", "Language"]}
    )
    assert result["connections"] == 2
    diagram = _stored_diagram(project, "with sakila")
    figures = {figure["name"]: figure for figure in diagram["figures"]}
    assert list(figures) == ["orders", "sakila.film", "sakila.language"]
    film = figures["sakila.film"]
    assert (film["schema"], film["table"], film["color"]) == (
        "sakila", "film", diagrams.REFERENCED_FIGURE_COLOR)
    # The card is wide enough for its qualified title
    assert film["width"] >= figures["sakila.language"]["width"]
    ids = {figure["id"]: name for name, figure in figures.items()}
    assert sorted(
        (ids[c["startFigure"]], ids[c["endFigure"]], c["foreignKey"])
        for c in diagram["connections"]
    ) == [
        ("orders", "sakila.film", "fk_orders_film"),
        ("sakila.film", "sakila.language", "fk_film_language"),
    ]
    # Referenced tables are on top: film above orders
    assert film["top"] < figures["orders"]["top"]


@needs_lsp
def test_layout_adds_referenced_objects_and_their_connections(project):
    _sakila_project(project)
    modeling.create_diagram(project, "d")
    result = modeling.layout_diagram(project, "d", referenced={"sakila": ["film"]})
    assert result["added"] == ["sakila.film"]
    assert result["placed"] == ["sakila.film"]
    assert result["connections_added"] == 1
    # Again: nothing to add
    result = modeling.layout_diagram(project, "d", referenced={"sakila": ["film"]})
    assert result["added"] == [] and result["connections_added"] == 0


@needs_lsp
def test_an_own_table_of_a_referenced_tables_name_is_its_own_figure(project):
    dev_file = management.get_schema_development_file_path(project)
    management.set_section_sql_content(
        "140", "\n" + SHOP_SQL + "\n\nCREATE TABLE `film` (`id` INT PRIMARY KEY);\n", dev_file
    )
    _sakila_project(project)
    modeling.create_diagram(project, "d", tables=["film"], referenced={"sakila": ["film"]})
    diagram = _stored_diagram(project, "d")
    assert sorted(figure["name"] for figure in diagram["figures"]) == ["film", "sakila.film"]

    # Renaming the own table renames its figure only
    from msm_plugin.lib import editing

    if not lsp.supports_edit(LSP):
        return
    editing.edit_schema(
        project, [{"op": "rename_table", "table": "film", "new_name": "movie"}],
        helpers.snapshot_file(project)["source_hash"],
    )
    diagram = _stored_diagram(project, "d")
    assert sorted(figure["name"] for figure in diagram["figures"]) == ["movie", "sakila.film"]


@needs_lsp
@pytest.mark.parametrize("referenced, message", [
    ({"world": ["city"]}, "references no schema `world`"),
    ({"sakila": ["actor"]}, "has no table, view or sequence `actor`"),
    ({"sakila": "film"}, "have to be a list of names"),
])
def test_unknown_referenced_objects_are_refused(project, referenced, message):
    _sakila_project(project)
    with pytest.raises(ValueError, match=message):
        modeling.create_diagram(project, "d", referenced=referenced)
    assert not any(row["name"] == "d" for row in modeling.list_diagrams(project)["diagrams"])


@needs_lsp
def test_a_linked_projects_tables_are_drawn(tmp_path, project):
    sakila = new_project(tmp_path, "sakila", SAKILA_SQL)
    management.set_project_settings(
        project,
        {"schemaDependencies": [{"schema": "sakila", "project": os.path.relpath(sakila, project)}]},
    )
    result = modeling.create_diagram(project, "d", referenced={"sakila": ["film", "language"]})
    assert result["figures"] == 3 and result["connections"] == 2

    # The linked project gone: its figures and their connections stay
    os.rename(sakila, sakila + ".moved")
    modeling.update_schema_definition(project)
    diagram = _stored_diagram(project, "d")
    assert len(diagram["figures"]) == 3 and len(diagram["connections"]) == 2

    # No longer referenced: they go
    management.set_project_settings(project, {"schemaDependencies": None})
    modeling.update_schema_definition(project)
    diagram = _stored_diagram(project, "d")
    assert [figure["name"] for figure in diagram["figures"]] == ["orders"]
    assert diagram["connections"] == []


# -----------------------------------------------------------------------------
# Removing a referenced schema (set_project_settings, its preview)

ORDER_TITLES_SQL = """CREATE VIEW `order_titles` AS
    SELECT o.`id`, f.`title` FROM `orders` o JOIN `sakila`.`film` f ON f.`film_id` = o.`film_id`;"""


def _shop_with_view(project):
    """The sakila project, a view of shop reading sakila's film and a
    diagram showing film and language."""
    dev_file = management.get_schema_development_file_path(project)
    management.set_section_sql_content("140", "\n" + SHOP_SQL + "\n", dev_file)
    management.set_section_sql_content("150", "\n" + ORDER_TITLES_SQL + "\n", dev_file)
    _sakila_project(project)
    modeling.create_diagram(project, "d", referenced={"sakila": ["film", "language"]})
    return references.reference_file(os.path.join(project, "development"), "sakila")


@needs_lsp
def test_a_preview_tells_what_removing_a_stored_reference_does(project):
    file = _shop_with_view(project)
    before = helpers.snapshot_file(project), _stored_diagram(project, "d")

    preview = management.set_project_settings(
        project, {"schemaDependencies": None}, preview=True
    )
    assert preview == {
        "removed_schemas": [{
            "schema": "sakila", "origin": "file", "file": os.path.abspath(file),
            "diagrams": [{"name": "d", "figures": ["sakila.film", "sakila.language"],
                          "connections": 2}],
            "foreign_keys": [{"table": "orders", "name": "fk_orders_film",
                              "references": {"schema": "sakila", "table": "film"}}],
            "views": [{"name": "order_titles"}],
        }],
        "warnings": [],
    }
    # Nothing written
    assert management.get_project_settings(project)["schemaDependencies"] == ["sakila"]
    assert os.path.isfile(file)
    assert (helpers.snapshot_file(project), _stored_diagram(project, "d")) == before

    assert management.set_project_settings(
        project, {"checkReferences": True}, preview=True
    ) == {"removed_schemas": [], "warnings": []}


@needs_lsp
def test_removing_a_stored_reference_drops_its_figures_and_file(project):
    file = _shop_with_view(project)

    written = management.set_project_settings(project, {"schemaDependencies": None})
    assert file in written
    assert not os.path.exists(file)
    diagram = _stored_diagram(project, "d")
    assert not any(figure.get("schema") for figure in diagram["figures"])
    assert diagram["connections"] == []
    assert diagrams.REFERENCED_SCHEMAS_MEMBER not in helpers.snapshot_file(project)


@needs_lsp
def test_a_stored_reference_that_becomes_a_linked_project_loses_its_file(tmp_path, project):
    file = _shop_with_view(project)
    (tmp_path / "other").mkdir()
    linked = new_project(tmp_path / "other", "sakila", SAKILA_SQL)
    link = [{"schema": "sakila", "project": os.path.relpath(linked, project)}]

    preview = management.set_project_settings(project, {"schemaDependencies": link}, preview=True)
    assert preview["removed_schemas"] == [{
        "schema": "sakila", "origin": "file", "file": os.path.abspath(file),
        "diagrams": [], "foreign_keys": [], "views": [],
    }]
    # The new source is not read: its objects may differ
    assert len(preview["warnings"]) == 1
    assert "`sakila` is read from the linked project" in preview["warnings"][0]

    written = management.set_project_settings(project, {"schemaDependencies": link})
    assert file in written and not os.path.exists(file)
    # The linked project has the same tables: the figures stay
    assert [figure["name"] for figure in _stored_diagram(project, "d")["figures"]
            if figure.get("schema")] == ["sakila.film", "sakila.language"]


def test_a_preview_without_a_snapshot_warns(project):
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    preview = management.set_project_settings(project, {"schemaDependencies": []}, preview=True)
    assert preview["removed_schemas"] == [{
        "schema": "sakila", "origin": "file", "diagrams": [], "foreign_keys": [], "views": [],
    }]
    assert "no schema snapshot" in preview["warnings"][0]


def test_a_preview_moves_no_copyright_years(project, monkeypatch):
    management.set_project_settings(project, {"schemaDependencies": ["sakila"]})
    before = management.get_project_settings(project)
    later = str(int(management.current_year()) + 1)
    monkeypatch.setattr(management, "current_year", lambda: later)

    management.set_project_settings(project, {"schemaDependencies": None}, preview=True)
    assert management.get_project_settings(project) == before


def test_a_stored_reference_spelled_anew_keeps_its_file(project):
    development = os.path.join(project, "development")
    management.set_project_settings(project, {"schemaDependencies": ["my schema"]})
    file = references.reference_file(development, "my schema")
    os.makedirs(os.path.dirname(file), exist_ok=True)
    with open(file, "w", encoding="utf-8") as f:
        f.write("CREATE TABLE `t` (`id` INT PRIMARY KEY);\n")
    assert file == references.reference_file(development, "my_schema")

    preview = management.set_project_settings(
        project, {"schemaDependencies": ["my_schema"]}, preview=True
    )
    assert "file" not in preview["removed_schemas"][0]
    written = management.set_project_settings(project, {"schemaDependencies": ["my_schema"]})
    assert file not in written and os.path.isfile(file)


@needs_lsp
def test_removing_a_reference_leaves_own_figures_of_a_stale_snapshot_alone(project):
    _shop_with_view(project)
    # An own figure the snapshot does not know: added by hand, or the
    # snapshot is stale
    rows = modeling._rows(modeling._Project.load(project))
    diagram = next(row for row in rows if row["name"] == "d")["document"]
    diagram["figures"].append(_figure("ghost", "ghost"))
    modeling.write_diagram_rows(project, rows)

    preview = management.set_project_settings(project, {"schemaDependencies": None}, preview=True)
    assert preview["removed_schemas"][0]["diagrams"][0]["figures"] == [
        "sakila.film", "sakila.language"]

    management.set_project_settings(project, {"schemaDependencies": None})
    assert [figure["name"] for figure in _stored_diagram(project, "d")["figures"]
            if not figure.get("schema")] == ["orders", "ghost"]


@needs_lsp
def test_a_link_to_another_folder_is_warned_about_in_a_preview(tmp_path, project):
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        new_project(tmp_path / name, "sakila", SAKILA_SQL)
    a, b = (os.path.relpath(tmp_path / name / "sakila.msm.project", project) for name in "ab")
    management.set_project_settings(
        project, {"schemaDependencies": [{"schema": "sakila", "project": a}]}
    )
    modeling.update_schema_definition(project)
    to_b = {"schemaDependencies": [{"schema": "sakila", "project": b}]}

    # No diagram shows sakila: nothing to lose
    assert management.set_project_settings(project, to_b, preview=True) == {
        "removed_schemas": [], "warnings": []}

    modeling.create_diagram(project, "d", referenced={"sakila": ["film"]})
    modeling.create_diagram(project, "plain")
    preview = management.set_project_settings(project, to_b, preview=True)
    assert preview["removed_schemas"] == []
    assert len(preview["warnings"]) == 1
    assert f"the linked project `{b}`" in preview["warnings"][0]
    assert "on the diagrams `d` follow" in preview["warnings"][0]

    # The same folder, spelled another way, is no new source
    same = os.path.join(a, "..", "sakila.msm.project")
    assert management.set_project_settings(
        project, {"schemaDependencies": [{"schema": "sakila", "project": same}]}, preview=True
    ) == {"removed_schemas": [], "warnings": []}
