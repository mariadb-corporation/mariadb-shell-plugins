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

"""Tests for the schema diagrams: lib/diagrams.py and lib/modeling.py."""

import json
import os
import re
from typing import Optional

import pytest

from msm_plugin.tests.unit import helpers
from msm_plugin.lib import diagrams, editing, layout, lsp, management, modeling, sections, source
from msm_plugin.lib.management import create_schema_project_folder

LSP = lsp.find_lsp()
needs_lsp = pytest.mark.skipif(LSP is None, reason="no mariadb-lsp binary")

TABLES_SQL = """CREATE TABLE IF NOT EXISTS `customer` (
    `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
    `name` VARCHAR(100) NOT NULL COMMENT 'The customer''s name',
    PRIMARY KEY (`id`)
);

CREATE TABLE IF NOT EXISTS `orders` (
    `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
    `customer_id` INT UNSIGNED NOT NULL,
    `reviewer_id` INT UNSIGNED,
    PRIMARY KEY (`id`),
    CONSTRAINT `fk_orders_customer` FOREIGN KEY (`customer_id`)
        REFERENCES `customer` (`id`) ON DELETE CASCADE,
    CONSTRAINT `fk_orders_reviewer` FOREIGN KEY (`reviewer_id`)
        REFERENCES `customer` (`id`)
);

CREATE TABLE IF NOT EXISTS `invoice` (
    `order_id` INT UNSIGNED NOT NULL,
    UNIQUE KEY `uk_order` (`order_id`),
    CONSTRAINT `fk_invoice_order` FOREIGN KEY (`order_id`) REFERENCES `orders` (`id`)
);"""


def diagram(name="Main", tables=("customer", "orders")):
    """A diagram with a figure per table and the connection between the first two."""
    figures = [
        {
            "id": f"f-{table}",
            "type": "TableFigure",
            "name": table,
            "table": table,
            "left": 20.0 + 200 * index,
            "top": 20.0,
            "width": 160.0,
            "height": 100.0,
            "color": "#98BFDA",
        }
        for index, table in enumerate(tables)
    ]
    connections = []
    if "orders" in tables and "customer" in tables:
        connections.append(
            {
                "id": "c-1",
                "foreignKey": "fk_orders_customer",
                "table": "orders",
                "startFigure": "f-orders",
                "endFigure": "f-customer",
                "visible": True,
            }
        )
    return {
        "format": diagrams.DIAGRAM_FORMAT,
        "name": name,
        "width": 2000.0,
        "height": 1400.0,
        "layers": [],
        "figures": figures,
        "connections": connections,
    }


@pytest.fixture
def project(tmp_path):
    """A new project whose development script has three tables in section 140."""
    path = create_schema_project_folder(
        schema_name="shop", target_path=str(tmp_path), copyright_holder="Example Ltd.", license="MIT"
    )
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("140", "\n" + TABLES_SQL + "\n", dev_file)
    return path


def figures_by_type(document) -> dict:
    """A diagram's figures grouped by their type."""
    by_type = {}
    for figure in document["figures"]:
        by_type.setdefault(figure.get("type", "TableFigure"), []).append(figure)
    return by_type


def dev_script(project_path) -> str:
    with open(management.get_schema_development_file_path(project_path), encoding="utf-8") as f:
        return f.read()


def section_160(project_path) -> str:
    return management.get_script_sections(dev_script(project_path))["160"]["sql_content"]


snapshot_file = helpers.snapshot_file


def diagram_rows(project_path) -> list:
    """The project's diagram rows, without the snapshot's: a diagram write
    makes the snapshot where it can (with a mariadb-lsp binary)."""
    return [row for row in modeling.read_diagram_rows(project_path)
            if row["format"] == diagrams.DIAGRAM_FORMAT]


def view_rows(project_path) -> list:
    """The rows of the metadata VIEW as Section 160 holds them."""
    return modeling._view_rows(modeling._Project.load(project_path))


# -----------------------------------------------------------------------------
# The format


def test_the_view_reads_back_what_was_written():
    rows = [
        {"name": "schema_definition", "format": diagrams.SCHEMA_FORMAT, "document": {"tables": []}},
        {
            "name": "It's \\ \"quoted\"",
            "format": diagrams.DIAGRAM_FORMAT,
            "document": {
                "text": "a 'quote', a \\backslash\\, \\% and \\_, a line\nbreak, a tab\t, ü, ;",
                "nested": [{"a": 1, "b": [1, 2, 3]}] * 30,
            },
        },
    ]
    sql = diagrams.render_view_sql(rows)
    assert sql.startswith("CREATE OR REPLACE SQL SECURITY INVOKER\nVIEW `msm_metadata`")
    assert sql.endswith(";")
    assert diagrams.parse_view_sql(sql) == rows
    # Comments around the statement, with quotes in them, are not literals
    assert diagrams.parse_view_sql(f"-- It's the view\n/* 'x' */ {sql}\n# don't") == rows


def test_the_view_can_be_named_in_a_schema():
    rows = [{"name": "main", "format": diagrams.DIAGRAM_FORMAT, "document": {"a": 1}}]
    sql = diagrams.render_view_sql(rows, "it's `odd`")
    assert "VIEW `it's ``odd```.`msm_metadata` (" in sql
    assert diagrams.parse_view_sql(sql) == rows


def test_an_empty_view_has_no_rows():
    sql = diagrams.render_view_sql([])
    assert "WHERE FALSE" in sql
    assert diagrams.parse_view_sql(sql) == []
    assert diagrams.parse_view_sql("-- nothing here") == []


def test_the_view_is_read_under_its_old_name_too():
    rows = [{"name": "main", "format": diagrams.DIAGRAM_FORMAT, "document": {"a": 1}}]
    old = diagrams.render_view_sql(rows).replace("`msm_metadata`", "`msm_schema_diagrams`")
    assert diagrams.parse_view_sql(old) == rows


def test_a_view_that_is_not_msm_s_is_refused():
    with pytest.raises(ValueError, match="not valid JSON"):
        diagrams.parse_view_sql("CREATE VIEW msm_metadata AS SELECT 'a', 'b', 'c';")
    with pytest.raises(ValueError, match="string literals"):
        diagrams.parse_view_sql("CREATE VIEW msm_metadata AS SELECT 'a', 'b';")


def test_documents_are_laid_out_one_short_value_per_line():
    text = diagrams.dump_document(diagram())
    lines = text.splitlines()
    # Each figure, each connection is a line of its own
    assert sum('"type": "TableFigure"' in line for line in lines) == 2
    assert any('"foreignKey": "fk_orders_customer"' in line for line in lines)
    assert json.loads(text) == diagram()
    assert diagrams.dump_document({"a": []}) == '{"a": []}'


def _positioned_snapshot() -> dict:
    """A snapshot with positions at every depth the outline writes them."""
    position = {"start": {"line": 3, "character": 0}, "end": {"line": 9, "character": 2}}
    return {
        "format": diagrams.SCHEMA_FORMAT, "schema": "shop", "outline_format": 1,
        "source_hash": "abc", "files": ["shop_next.sql", "sections/a.sql"], "options": {},
        "range": position, "selection_range": position,
        "tables": [{
            "name": "customer", "range": position, "selection_range": position, "source": 0,
            "columns": [{"name": "id", "type": "INT", "range": position, "source": 0}],
            "indexes": [{"name": "PRIMARY", "columns": ["id"], "range": position}],
            "foreign_keys": [],
        }],
        "views": [], "sequences": [], "events": [],
        "routines": [{"name": "f", "kind": "FUNCTION", "body": "RETURN 1;  ",
                      "parameters": [{"name": "a", "range": position}], "range": position}],
        "triggers": [{"name": "t", "table": "customer", "body": "SET @a = 1;",
                      "range": position}],
        "rest": {"services": [{"path": "/svc", "range": position, "declared": True,
                               "statements": [{"kind": "create", "range": position,
                                               "leading_comments": position}],
                               "schemas": [{"path": "/shop", "selection_range": position}]}],
                 "auth_apps": [], "roles": [], "users": []},
        "rest_outline": True,
        "notes": [{"kind": "syntax-error", "applied": True, "range": position}],
    }


def test_the_catalog_is_the_snapshot_without_where_things_are_written():
    snapshot = _positioned_snapshot()
    original = json.loads(json.dumps(snapshot))
    catalog = diagrams.catalog_document(snapshot)
    assert snapshot == original

    def keys(node):
        if isinstance(node, dict):
            return set(node) | {key for value in node.values() for key in keys(value)}
        if isinstance(node, list):
            return {key for value in node for key in keys(value)}
        return set()

    assert not keys(catalog) & {"range", "selection_range", "source", "statements"}
    assert catalog["format"] == diagrams.CATALOG_FORMAT
    assert set(catalog) == {"format", "schema", "source_hash", "options", "tables", "views",
                            "routines", "triggers", "events", "sequences", "rest",
                            "rest_outline"}
    # Bodies stay as written, the REST part without its statements
    assert catalog["routines"][0]["body"] == "RETURN 1;  "
    assert catalog["triggers"][0]["body"] == "SET @a = 1;"
    assert catalog["tables"][0]["columns"] == [{"name": "id", "type": "INT"}]
    assert catalog["rest"]["services"][0] == {
        "path": "/svc", "declared": True, "schemas": [{"path": "/shop"}]
    }
    assert diagrams.catalog_row(snapshot) == {
        "name": diagrams.SCHEMA_ROW_NAME, "format": diagrams.CATALOG_FORMAT, "document": catalog
    }


def test_the_snapshot_file_reads_back_and_is_checked():
    snapshot = _positioned_snapshot()
    text = diagrams.dump_snapshot(snapshot)
    assert text.endswith("}\n")
    assert diagrams.load_snapshot(text, "s.json") == snapshot
    with pytest.raises(diagrams.DamagedSnapshotError, match="not valid JSON"):
        diagrams.load_snapshot("{", "s.json")
    with pytest.raises(diagrams.DamagedSnapshotError, match="not a msm-schema/1 document"):
        diagrams.load_snapshot(json.dumps(diagrams.catalog_document(snapshot)), "s.json")
    # A newer msm's snapshot is no damage: it is refused, never made again
    with pytest.raises(ValueError, match="msm-schema/2 document") as refused:
        diagrams.load_snapshot(json.dumps({**snapshot, "format": "msm-schema/2"}), "s.json")
    assert not isinstance(refused.value, diagrams.DamagedSnapshotError)


def test_a_diagram_is_checked():
    diagrams.validate_diagram(diagram())
    diagrams.validate_diagram({**diagram(), "showIndexes": True, "showSectionNames": False})
    for change, message in (
        ({"format": "mwb-diagram/1"}, "format"),
        ({"name": ""}, "name"),
        ({"name": diagrams.SCHEMA_ROW_NAME}, "schema row"),
        ({"figures": None}, "figures"),
        ({"showIndexes": "true"}, "showIndexes. has to be a boolean"),
    ):
        with pytest.raises(ValueError, match=message):
            diagrams.validate_diagram({**diagram(), **change})


def test_a_diagram_is_on_whole_pages():
    # Workbench's A4 portrait page: (210 - 2 x 6.35) x 5 by (297 - 6.35 - 14.46) x 5
    a4 = diagrams.printable_size({})
    assert a4 == pytest.approx((986.5, 1380.95))
    landscape = {"pageSettings": {"orientation": "landscape"}}
    assert diagrams.printable_size(landscape) == pytest.approx((1421.5, 945.95))
    letter = {"pageSettings": {"paper": "Letter", "marginLeft": 0, "marginRight": 0, "scale": 2}}
    assert diagrams.printable_size(letter)[0] == 432
    # Grown to whole pages that cover the boxes with the margin, never shrinking
    document = {}
    diagrams.grow_page(document, [], 40)
    assert (document["width"], document["height"]) == pytest.approx(a4)
    diagrams.grow_page(document, [(0, 0, 1000, 100)], 40)
    assert diagrams.page_count(document) == (2, 1)
    assert document["width"] == pytest.approx(2 * 986.5)
    diagrams.grow_page(document, [(0, 0, 10, 10)], 40)
    assert diagrams.page_count(document) == (2, 1)
    # A size stored between whole pages is rounded up
    document = {"width": 1500.0, "height": 1400.0}
    diagrams.grow_page(document, [], 40)
    assert diagrams.page_count(document) == (2, 2)
    assert diagrams.pages_needed({}, [(0, 0, 1900, 1400)], 40) == (2, 2)


def test_page_settings_are_checked():
    diagrams.check_page_settings({})
    diagrams.check_page_settings({"paper": "Legal", "orientation": "landscape", "future": 1})
    for settings, message in (
        ([], "an object"),
        ({"paper": "B5"}, "paper has to be one of A3, A4"),
        ({"orientation": "sideways"}, "orientation"),
        ({"marginTop": -1}, "marginTop has to be a number"),
        ({"scale": 0}, "scale has to be a positive number"),
        ({"marginLeft": 150, "marginRight": 150}, "leave nothing of the paper"),
    ):
        with pytest.raises(ValueError, match=message):
            diagrams.check_page_settings(settings)
    with pytest.raises(ValueError, match="paper"):
        diagrams.validate_diagram({**diagram(), "pageSettings": {"paper": "B5"}})


def test_foreign_keys_get_what_a_diagram_draws_them_with():
    outline = {
        "format": 1,
        "schemas": [
            {
                "name": None,
                "tables": [
                    {
                        "name": "orders",
                        "columns": [
                            {"name": "customer_id", "nullable": False},
                            {"name": "reviewer_id", "nullable": True},
                        ],
                        "indexes": [{"name": "uk", "kind": "unique", "columns": ["reviewer_id"]}],
                        "foreign_keys": [
                            {"name": "a", "columns": ["customer_id"]},
                            {"name": "b", "columns": ["reviewer_id"]},
                        ],
                    }
                ],
                "views": [{"name": "v"}],
            },
            {"name": "other", "tables": [{"name": "elsewhere"}]},
        ],
    }
    document = diagrams.schema_document_from_outline(
        outline, "shop", ["shop_next.sql"], diagrams.source_hash("x")
    )
    assert document["format"] == diagrams.SCHEMA_FORMAT
    assert document["schema"] == "shop"
    assert document["source_hash"] == diagrams.source_hash("x")
    assert [table["name"] for table in document["tables"]] == ["orders"]
    assert [view["name"] for view in document["views"]] == ["v"]
    a, b = document["tables"][0]["foreign_keys"]
    assert (a["many"], a["mandatory"], a["referenced_mandatory"]) == (True, True, True)
    assert (b["many"], b["mandatory"], b["referenced_mandatory"]) == (False, True, False)
    with pytest.raises(ValueError, match="outline format 2"):
        diagrams.schema_document_from_outline({"format": 2}, "shop", [], "sha256:")


def test_notes_on_statements_that_were_not_applied_are_found():
    notes = [
        {"kind": "syntax-error", "applied": False, "message": "not read: the statement has a syntax error"},
        {"kind": "unknown-table", "applied": False, "message": "ALTER TABLE t: the script does not create this table"},
        {"kind": "unknown-table", "applied": True, "message": "CREATE TABLE ... LIKE t, which the script does not create"},
        {"kind": "a-kind-added-later", "applied": False, "message": "anything"},
    ]
    assert [note["kind"] for note in diagrams.unread_statements({"notes": notes})] == [
        "syntax-error",
        "unknown-table",
        "a-kind-added-later",
    ]
    # A binary from before `applied`: by the message
    older = [
        {"message": "not read: the statement has a syntax error"},
        {"message": "ALTER TABLE t: the script does not create this table"},
    ]
    assert diagrams.unread_statements({"notes": older}) == older[:1]


def test_a_diagram_loses_what_the_schema_no_longer_has():
    schema = {
        "tables": [
            {"name": "customer", "foreign_keys": []},
            {"name": "orders", "foreign_keys": []},
        ]
    }
    kept = diagram(tables=("customer", "orders", "gone"))
    kept["layers"] = [{"id": "l", "figures": ["f-gone", "f-orders"]}]
    assert diagrams.reconcile_diagram(kept, schema)
    assert [figure["table"] for figure in kept["figures"]] == ["customer", "orders"]
    # The foreign key is gone, so is its connection
    assert kept["connections"] == []
    assert kept["layers"][0]["figures"] == ["f-orders"]
    assert not diagrams.reconcile_diagram(kept, schema)


def _orders_schema(*keys):
    """customer, address and orders, whose foreign keys are (name, parent)
    or (name, parent, schema)."""
    return {
        "schema": "shop",
        "tables": [
            {"name": "customer", "foreign_keys": []},
            {"name": "address", "foreign_keys": []},
            {
                "name": "orders",
                "foreign_keys": [
                    {
                        "name": name,
                        "references": {"schema": (schema or [None])[0], "table": parent,
                                       "columns": ["id"]},
                    }
                    for name, parent, *schema in keys
                ],
            },
        ],
    }


def test_a_connection_follows_its_foreign_key_to_a_new_name():
    document = diagram()
    connection = document["connections"][0]
    connection.update(caption="places", middleSegmentOffset=12.5, drawSplit=True, visible=False)
    expected = {**connection, "foreignKey": "orders_ibfk_1"}
    # Dropped and added again under another name, as the table editor does
    schema = _orders_schema(("orders_ibfk_1", "customer"))
    assert diagrams.reconcile_diagram(document, schema)
    assert document["connections"] == [expected]
    assert not diagrams.reconcile_diagram(document, schema)


def test_a_connection_is_matched_by_name_first_then_in_the_order_of_the_keys():
    document = diagram(tables=("customer", "orders"))
    first = document["connections"][0]
    second = {**first, "id": "c-2", "foreignKey": "fk_gone"}
    third = {**first, "id": "c-3", "foreignKey": "fk_also_gone"}
    document["connections"] += [second, third]
    first["foreignKey"] = "FK_BILLED"  # its name, in another case
    schema = _orders_schema(
        ("fk_shipped", "customer"), ("fk_billed", "customer"), ("fk_other", "address")
    )
    assert diagrams.reconcile_diagram(document, schema)
    # c-1 keeps its key; c-2 takes the first key left; c-3 finds none to
    # the customer table (fk_other references address) and is dropped.
    assert [(c["id"], c["foreignKey"]) for c in document["connections"]] == [
        ("c-1", "fk_billed"),
        ("c-2", "fk_shipped"),
    ]


def test_a_connection_whose_key_now_references_another_table_is_re_pointed_or_dropped():
    document = diagram(tables=("customer", "orders", "address"))
    # The key of the connection's name now references address: the line to
    # customer draws the key that does reference customer.
    schema = _orders_schema(("fk_orders_customer", "address"), ("fk_buyer", "customer"))
    assert diagrams.reconcile_diagram(document, schema)
    assert [c["foreignKey"] for c in document["connections"]] == ["fk_buyer"]
    # No key to customer is left: the connection goes.
    schema = _orders_schema(("fk_orders_customer", "address"))
    assert diagrams.reconcile_diagram(document, schema)
    assert document["connections"] == []


def test_a_key_to_a_table_of_another_schema_draws_no_connection():
    document = diagram()
    assert not diagrams.reconcile_diagram(
        document, _orders_schema(("fk_orders_customer", "customer", "SHOP"))
    )
    assert diagrams.reconcile_diagram(
        document, _orders_schema(("fk_orders_customer", "customer", "crm"))
    )
    assert document["connections"] == []


# -----------------------------------------------------------------------------
# Section 160 of a project


def test_pictures_are_elided_and_kept():
    picture = "data:image/png;base64,iVBORw0KGgo="
    stored = diagram("D", tables=("customer",))
    stored["figures"].append({"id": "i", "type": "ImageFigure", "name": "Logo", "image": picture})
    elided = diagrams.elide_images(stored)
    assert "image" not in elided["figures"][1]
    assert elided["figures"][1]["image_size"] == len(picture)
    assert stored["figures"][1]["image"] == picture  # a copy
    assert "image_size" not in elided["figures"][0]

    sent = diagram("D", tables=("customer",))
    sent["figures"] += [
        {"id": "i", "type": "ImageFigure", "name": "Logo"},
        {"id": "new", "type": "ImageFigure", "name": "No picture"},
    ]
    diagrams.keep_images(sent, stored)
    assert sent["figures"][1]["image"] == picture
    assert "image" not in sent["figures"][2]
    diagrams.keep_images(sent, None)


def test_reconcile_keeps_views_routines_notes_and_images_the_schema_allows():
    schema = {"tables": [], "views": [{"name": "V"}], "routines": [{"name": "f"}]}
    document = diagram("D", tables=())
    document["figures"] = [
        {"id": "v", "type": "ViewFigure", "view": "v"},
        {"id": "gone", "type": "ViewFigure", "view": "gone"},
        {"id": "g", "type": "RoutineGroupFigure", "name": "G", "routines": ["F", "gone"]},
        {"id": "empty", "type": "RoutineGroupFigure", "name": "E", "routines": ["gone"]},
        {"id": "n", "type": "NoteFigure", "text": "kept as it is"},
        {"id": "i", "type": "ImageFigure", "image": "data:image/png;base64,AA=="},
    ]
    assert diagrams.reconcile_diagram(document, schema)
    assert [f["id"] for f in document["figures"]] == ["v", "g", "n", "i"]
    assert document["figures"][1]["routines"] == ["F"]
    assert not diagrams.reconcile_diagram(document, schema)


def rest_figure(figure_id, service, schema, rest_object, **members):
    return {
        "id": figure_id, "type": diagrams.REST_OBJECT_FIGURE, "name": rest_object,
        "restService": service, "restSchema": schema, "restObject": rest_object, **members,
    }


REST_PART = {"services": [{
    "path": "mike,anna@/notes", "declared": True,
    "schemas": [{"path": "/app", "declared": True, "objects": [{"kind": "view", "path": "/note"}]}],
}]}


def test_reconcile_keeps_the_rest_objects_section_180_creates():
    schema = {"tables": [], "rest": REST_PART, diagrams.REST_OUTLINE_MEMBER: True}
    document = diagram("D", tables=())
    document["figures"] = [
        # Paths compared as the server does: case ignored, quotes left out
        rest_figure("kept", "MIKE,anna@/Notes", "`/app`", "/NOTE"),
        rest_figure("gone", "mike,anna@/notes", "/app", "/gone"),
        rest_figure("other service", "mike@/notes", "/app", "/note"),
        # The shell sorts a service's developers
        rest_figure("developers", "anna,mike@/notes", "/app", "/note"),
    ]
    assert diagrams.reconcile_diagram(document, schema)
    assert [f["id"] for f in document["figures"]] == ["kept", "developers"]
    assert not diagrams.reconcile_diagram(document, schema)

    # Without Section 180's REST, none is left
    assert diagrams.reconcile_diagram(
        document, {"tables": [], "rest": {}, diagrams.REST_OUTLINE_MEMBER: True}
    )
    assert document["figures"] == []


def test_reconcile_keeps_rest_figures_where_the_snapshot_cannot_tell():
    # A snapshot of a mariadb-lsp without the REST outline features, one with
    # no REST part at all, or one made before msm recorded which it was
    document = diagram("D", tables=())
    document["figures"] = [rest_figure("r", "/notes", "/app", "/note")]
    for schema in (
        {"tables": [], "rest": REST_PART, diagrams.REST_OUTLINE_MEMBER: False},
        {"tables": [], "rest": {}, diagrams.REST_OUTLINE_MEMBER: False},
        {"tables": [], "rest": {"services": [{"path": "/notes", "schemas": None}]}},
    ):
        assert not diagrams.reconcile_diagram(document, schema)
        assert [f["id"] for f in document["figures"]] == ["r"]
    # A REST part with null lists
    assert diagrams.rest_objects(
        {"rest": {"services": [{"path": "/n", "schemas": None}]}, diagrams.REST_OUTLINE_MEMBER: True}
    ) == set()


def test_a_rest_figure_covers_its_depth_and_stays_in_place():
    standing = rest_figure("r", "/s", "/a", "/o", left=40, top=40, width=220, height=160,
                           depth=24)
    assert diagrams.footprint(standing) == (220, 24)
    assert diagrams.footprint({"width": 100, "height": 80}) == (100, 80)
    assert diagrams.footprint({"width": None, "height": None}) == (0, 0)

    document = diagram("D", tables=())
    document["figures"] = [
        dict(standing),
        {"id": "t", "type": "TableFigure", "name": "t", "table": "t"},
    ]
    catalog = diagrams.catalog({"tables": [{"name": "t", "columns": []}]})
    assert modeling._place(document, {None: catalog}, keep_placed=False, schema_name="shop") == ["t"]
    assert document["figures"][0] == standing
    # Below the card's footprint, not below how high it stands
    assert document["figures"][1]["top"] == 40 + 24 + layout.ROW_GAP


def test_reconcile_keeps_the_events_and_sequences_the_schema_has():
    schema = {"tables": [], "events": [{"name": "nightly"}], "sequences": [{"name": "S"}]}
    document = diagram("D", tables=())
    document["figures"] = [
        {"id": "e", "type": "EventGroupFigure", "name": "Events", "events": ["NIGHTLY", "gone"]},
        {"id": "empty", "type": "EventGroupFigure", "name": "E", "events": ["gone"]},
        {"id": "s", "type": "SequenceFigure", "sequence": "s"},
        {"id": "gone", "type": "SequenceFigure", "sequence": "gone"},
    ]
    assert diagrams.reconcile_diagram(document, schema)
    assert [f["id"] for f in document["figures"]] == ["e", "s"]
    assert document["figures"][0]["events"] == ["NIGHTLY"]
    assert not diagrams.reconcile_diagram(document, schema)


def test_a_sequence_card_shows_its_type_start_and_increment():
    rows = diagrams.sequence_rows
    assert rows({"name": "s", "type": None, "start": None, "increment": None}) == [
        "BIGINT", "START WITH 1", "INCREMENT BY 1"]
    assert rows({"name": "s", "type": "INT UNSIGNED", "start": "1000", "increment": "10",
                 "cache": "0", "cycle": True}) == [
        "INT UNSIGNED", "START WITH 1000", "INCREMENT BY 10"]
    assert diagrams.card_body(diagrams.FIGURE_KINDS["SequenceFigure"], {"name": "s"}, {}, None) == (
        [(3, True)], True)


def test_a_tables_card_counts_its_triggers():
    schema = {"tables": [{"name": "orders", "columns": [{"name": "id"}]}, {"name": "other"}],
              "triggers": [{"name": "a", "table": "ORDERS"}, {"name": "b", "table": "orders"},
                           {"name": "c", "table": "gone"}]}
    tables = diagrams.catalog(schema)["tables"]
    assert [trigger["name"] for trigger in tables["orders"]["triggers"]] == ["a", "b"]
    assert "triggers" not in schema["tables"][0]  # the snapshot stays as it is
    def sections(table, figure, options=None):
        return diagrams.card_body(diagrams.FIGURE_KINDS["TableFigure"], table, figure, options)[0]

    # (members, open): the columns and triggers open; the indexes and
    # foreign keys only where the diagram shows them, closed
    assert sections(tables["orders"], {}) == [(1, True), (2, True)]
    assert sections(tables["orders"], {"triggersExpanded": False})[1] == (2, False)
    shown = {"showIndexes": True, "showForeignKeys": True}
    assert sections(tables["orders"], {}, shown) == [(1, True), (0, False), (0, False), (2, True)]
    assert sections(tables["other"], {}, {"showForeignKeys": True}) == [
        (0, True), (0, False), (0, True)]


def test_diagram_options_and_the_cards_they_size():
    assert diagrams.diagram_options(None) == {
        "showIndexes": False, "showForeignKeys": False, "showSectionNames": True}
    assert diagrams.diagram_options({"showIndexes": True, "showSectionNames": "no"}) == {
        "showIndexes": True, "showForeignKeys": False, "showSectionNames": True}
    # 3 columns, 2 indexes, 1 trigger: the numbers agreed with the extension
    table = {"name": "t", "columns": [{"name": c} for c in "abc"],
             "indexes": [{"name": "PRIMARY"}, {"name": "i"}], "triggers": [{"name": "tr"}]}
    assert layout.figure_height(table) == 156
    assert layout.figure_height(table, None, {"showIndexes": True}) == 178
    assert layout.figure_height(table, None, {"showSectionNames": False}) == 126
    # Only table and view cards may go without headings
    assert [kind for kind, figure_kind in diagrams.FIGURE_KINDS.items()
            if figure_kind.optional_headings] == ["TableFigure", "ViewFigure"]


def test_a_picture_is_read_by_its_figure(project):
    picture = "data:image/svg+xml;base64,PHN2Zy8+"
    document = diagram()
    document["figures"] += [
        {"id": "logo", "type": "ImageFigure", "name": "Logo", "image": picture},
        {"id": "empty", "type": "ImageFigure", "name": "Empty"},
    ]
    modeling.set_diagram(project, document)
    assert modeling.get_diagram_image(project, "Main", "logo") == picture
    with pytest.raises(ValueError, match="no diagram `Other`"):
        modeling.get_diagram_image(project, "Other", "logo")
    with pytest.raises(ValueError, match="no figure `gone`"):
        modeling.get_diagram_image(project, "Main", "gone")
    with pytest.raises(ValueError, match="holds no picture"):
        modeling.get_diagram_image(project, "Main", "empty")
    table_figure = document["figures"][0]["id"]
    with pytest.raises(ValueError, match="holds no picture"):
        modeling.get_diagram_image(project, "Main", table_figure)


def test_a_new_project_has_an_empty_diagrams_section(project):
    assert "MSM Section 160: Schema Diagrams" in dev_script(project)
    assert modeling.read_diagram_rows(project) == []


def test_only_script_positions_after_section_160_move():
    def at(line):
        return {"start": {"line": line, "character": 0}, "end": {"line": line, "character": 1}}

    document = {"range": at(3), "tables": [
        # Included, but a column an ALTER TABLE of the script adds is in the script
        {"source": 0, "range": at(20), "columns": [
            {"range": at(30)}, {"source": 0, "range": at(40)}]},
        {"range": at(50), "columns": [{"source": 1, "range": at(60)}]},
    ], "notes": [{"start": {"line": 70, "character": 0}},
                 {"source": 0, "start": {"line": 80, "character": 0}}]}
    modeling._shift_script_lines(document, 10, 5)
    lines = [
        document["range"]["start"]["line"],
        document["tables"][0]["range"]["start"]["line"],
        document["tables"][0]["columns"][0]["range"]["start"]["line"],
        document["tables"][0]["columns"][1]["range"]["start"]["line"],
        document["tables"][1]["range"]["end"]["line"],
        document["tables"][1]["columns"][0]["range"]["start"]["line"],
        document["notes"][0]["start"]["line"],
        document["notes"][1]["start"]["line"],
    ]
    assert lines == [3, 20, 35, 40, 55, 60, 75, 80]


def test_small_diagrams_stay_inline(project):
    modeling.set_diagram(project, diagram())
    assert "CREATE OR REPLACE SQL SECURITY INVOKER" in section_160(project)
    assert not os.path.exists(
        os.path.join(project, "development", "sections", "160_schema_diagrams.sql")
    )
    assert [row["name"] for row in diagram_rows(project)] == ["Main"]
    # The next section's banner keeps its blank lines
    assert "}';\n\n\n-- ####" in dev_script(project)

    # Nothing changes, nothing is written
    assert modeling.set_diagram(project, diagram()) == []
    modeling.set_diagram(project, {**diagram(), "width": 10.0})
    modeling.set_diagram(project, diagram("Second"))
    rows = diagram_rows(project)
    assert [row["name"] for row in rows] == ["Main", "Second"]
    assert rows[0]["document"]["width"] == 10.0

    modeling.remove_diagram(project, "Main")
    assert [row["name"] for row in diagram_rows(project)] == ["Second"]
    with pytest.raises(ValueError, match="no diagram `Main`"):
        modeling.remove_diagram(project, "Main")


def test_a_diagram_is_renamed_with_its_pictures_and_place(project):
    picture = "data:image/png;base64,iVBORw0KGgo="
    first = diagram("Main", tables=("customer",))
    first["figures"].append({"id": "i", "type": "ImageFigure", "name": "Logo", "image": picture})
    modeling.set_diagram(project, first)
    modeling.set_diagram(project, diagram("Second"))
    modeling.set_diagram(project, diagram("Third"))

    assert modeling.rename_diagram(project, "Second", "  Orders  ") != []
    rows = diagram_rows(project)
    assert [row["name"] for row in rows] == ["Main", "Orders", "Third"]
    assert rows[1]["document"] == {**diagram("Second"), "name": "Orders"}

    # A change of case of the diagram itself; the picture stays
    modeling.rename_diagram(project, "Main", "main")
    rows = diagram_rows(project)
    assert [row["name"] for row in rows] == ["main", "Orders", "Third"]
    assert rows[0]["document"]["figures"][1]["image"] == picture
    assert rows[0]["document"]["name"] == "main"

    # The same name: nothing is written
    assert modeling.rename_diagram(project, "Third", "Third") == []


@pytest.mark.parametrize("name, new_name, message", [
    ("Gone", "New", "The project has no diagram `Gone`."),
    ("Main", "   ", "A diagram needs a name."),
    ("Main", None, "A diagram needs a name."),
    ("Main", "schema_definition", "`schema_definition` is the name of the schema row."),
    ("Main", "SECOND", "The project has a diagram `Second` already."),
    ("schema_definition", "New", "The project has no diagram `schema_definition`."),
])
def test_a_rename_is_refused(project, name, new_name, message):
    modeling.set_diagram(project, diagram("Main"))
    modeling.set_diagram(project, diagram("Second"))
    with pytest.raises(ValueError, match=re.escape(message)):
        modeling.rename_diagram(project, name, new_name)
    assert [row["name"] for row in diagram_rows(project)] == ["Main", "Second"]


@needs_lsp
@pytest.mark.parametrize("breaks_out", [False, True])
def test_the_snapshot_positions_follow_a_section_160_that_changes_size(project, breaks_out):
    # Inline, the VIEW holding the snapshot grows with every diagram, which
    # moves everything after it (the version VIEW of Section 910); past the
    # limit it moves into the breakout file and shrinks to one line.
    modeling.update_schema_definition(project)
    # Just above the snapshot alone: the first diagram moves the VIEW out
    limit = len(section_160(project)) + 100 if breaks_out else 10**7
    helpers.set_project_setting(project, "maxInlineSectionSize", limit)

    for name in ("Main", "Second", "Third"):
        modeling.create_diagram(project, name)
        stored = modeling.read_diagram_rows(project)[0]["document"]
        assert stored == modeling.build_schema_definition(project)
        # The file holds what the rows give
        assert stored == snapshot_file(project)
    version_view = next(view for view in stored["views"] if view["name"] == "msm_schema_version")
    line = version_view["range"]["start"]["line"]
    assert dev_script(project).split("\n")[line].startswith("CREATE OR REPLACE")
    if breaks_out:
        assert "SOURCE './sections/160_schema_diagrams.sql'" in section_160(project)


def test_large_diagrams_move_into_a_breakout_file(project):
    helpers.set_project_setting(project, "maxInlineSectionSize", 200)

    modeling.set_diagram(project, diagram())
    body = section_160(project)
    assert "SOURCE './sections/160_schema_diagrams.sql'[ln" in body
    breakout = os.path.join(project, "development", "sections", "160_schema_diagrams.sql")
    with open(breakout, encoding="utf-8") as f:
        content = f.read()
    assert content.startswith("-- Copyright (c) ")
    assert "Example Ltd." in content

    # It stays there, its header kept, whatever its size
    modeling.set_diagram(project, diagram("Second"))
    with open(breakout, encoding="utf-8") as f:
        second = f.read()
    assert second.splitlines()[:3] == content.splitlines()[:3]
    assert [row["name"] for row in diagram_rows(project)] == ["Main", "Second"]
    # The release's expansion of the development script sees the same rows
    expanded = source.expand_source_directives(
        dev_script(project), os.path.join(project, "development")
    )[0]
    view = diagrams.parse_view_sql(management.get_script_sections(expanded)["160"]["sql_content"])
    assert [row["name"] for row in view if row["format"] == diagrams.DIAGRAM_FORMAT] == [
        "Main", "Second"
    ]


def test_a_project_without_the_section_gets_it(project):
    dev_file = management.get_schema_development_file_path(project)
    sections = management.get_file_sections(dev_file)
    del sections["160"]
    management.write_sections_to_file(dev_file, sections, overwrite_existing=True)
    assert "Section 160" not in dev_script(project)

    hash_without = modeling.current_source_hash(project)
    modeling.set_diagram(project, diagram())
    ids = list(management.get_script_sections(dev_script(project)))
    assert ids.index("160") == ids.index("150") + 1
    # The section msm added does not make a snapshot out of date
    assert modeling.current_source_hash(project) == hash_without


def test_an_include_that_would_cut_the_view_is_refused(project):
    sections_dir = os.path.join(project, "development", "sections")
    os.makedirs(sections_dir)
    with open(os.path.join(sections_dir, "160.sql"), "w", encoding="utf-8") as f:
        f.write("-- header\n" + diagrams.render_view_sql([]) + "\n-- footer\n")
    dev_file = management.get_schema_development_file_path(project)
    # An end line counted from the start does not move with a larger VIEW
    # (written by hand: msm.set.sectionSqlContent refuses an include that
    # leaves the VIEW open over the next banner)
    helpers.write_section_unchecked(dev_file, "160", "SOURCE './sections/160.sql'[ln2:ln3];")
    with pytest.raises(ValueError, match="whole metadata VIEW"):
        modeling.set_diagram(project, diagram())
    # Counted from the end, it does
    management.set_section_sql_content("160", "SOURCE './sections/160.sql'[ln2:ln-2];", dev_file)
    modeling.set_diagram(project, diagram())
    assert [row["name"] for row in diagram_rows(project)] == ["Main"]
    with open(os.path.join(sections_dir, "160.sql"), encoding="utf-8") as f:
        content = f.read()
    assert content.startswith("-- header\n") and content.endswith("\n-- footer\n")


def test_an_include_can_be_refused(project):
    helpers.set_project_setting(project, "maxInlineSectionSize", 0)

    def refuse(path):
        raise ValueError(f"not allowed: {path}")

    with pytest.raises(ValueError, match="not allowed"), source.checked_includes(refuse):
        modeling.set_diagram(project, diagram())
    modeling.set_diagram(project, diagram())
    with pytest.raises(ValueError, match="not allowed"), source.checked_includes(refuse):
        modeling.read_diagram_rows(project)
    # The check gives the path to use
    with source.checked_includes(lambda path: path):
        assert [row["name"] for row in diagram_rows(project)] == ["Main"]


def test_a_bad_inline_size_setting_is_refused():
    for value in (-1, "16k", True):
        with pytest.raises(ValueError, match="maxInlineSectionSize"):
            sections.get_max_inline_section_size({"maxInlineSectionSize": value})
    assert sections.get_max_inline_section_size({}) == sections.DEFAULT_MAX_INLINE_SECTION_SIZE


# -----------------------------------------------------------------------------
# The snapshot, by the language server


def test_without_the_binary_there_is_no_snapshot(project, tmp_path):
    with pytest.raises(lsp.LspError, match="could not be found"):
        modeling.update_schema_definition(project, lsp_path=str(tmp_path / "nothing"))


@needs_lsp
def test_the_snapshot_is_made_from_the_create_statements(project):
    result = modeling.update_schema_definition(project)
    modeling.set_diagram(project, diagram(tables=("customer", "orders")))
    assert result["tables"] == 3
    assert result["changed_diagrams"] == []
    # A new project names MariaDB's collations only
    assert result["warnings"] == []

    rows = modeling.read_diagram_rows(project)
    assert [row["name"] for row in rows] == ["schema_definition", "Main"]
    schema = rows[0]["document"]
    assert schema["format"] == diagrams.SCHEMA_FORMAT
    assert result["files"] == [
        management.get_schema_development_file_path(project), helpers.snapshot_path(project)
    ]
    # The snapshot is the file's; the VIEW holds its catalog, first
    assert snapshot_file(project) == schema
    assert [(row["name"], row["format"]) for row in view_rows(project)] == [
        ("schema_definition", diagrams.CATALOG_FORMAT), ("Main", diagrams.DIAGRAM_FORMAT)
    ]
    assert view_rows(project)[0]["document"] == diagrams.catalog_document(schema)
    # Made again from an unchanged script, nothing is written
    assert modeling.update_schema_definition(project)["files"] == []
    assert schema["schema"] == "shop"
    assert schema["files"] == ["shop_next.sql"]
    tables = {table["name"]: table for table in schema["tables"]}
    assert set(tables) == {"customer", "orders", "invoice"}
    # The objects of the VIEW and the version are kept, the metadata VIEW is not
    assert [view["name"] for view in schema["views"]] == ["msm_schema_version"]
    assert tables["customer"]["columns"][1]["comment"] == "The customer's name"
    by_name = {fk["name"]: fk for fk in tables["orders"]["foreign_keys"]}
    assert by_name["fk_orders_customer"]["on_delete"] == "CASCADE"
    assert by_name["fk_orders_customer"]["referenced_mandatory"] is True
    assert by_name["fk_orders_reviewer"]["referenced_mandatory"] is False
    assert tables["invoice"]["foreign_keys"][0]["many"] is False
    # Positions are those of the development script
    lines = dev_script(project).splitlines()
    start = tables["orders"]["selection_range"]["start"]
    assert lines[start["line"]][start["character"] :].startswith("`orders`")

    listing = modeling.list_diagrams(project)
    assert listing["schema_definition"] == {
        "tables": 3, "current": True, "source_hash": schema["source_hash"]
    }
    management.set_section_sql_content(
        "140",
        TABLES_SQL.replace("`reviewer_id` INT UNSIGNED,", "`reviewer_id` INT UNSIGNED NOT NULL,"),
        management.get_schema_development_file_path(project),
    )
    assert modeling.list_diagrams(project)["schema_definition"]["current"] is False


@needs_lsp
def test_a_snapshot_in_the_view_moves_into_its_file(project):
    # A VIEW written before the snapshot had a file of its own holds the
    # snapshot itself, in place of the catalog: it is taken as the snapshot
    # until the next write moves it out.
    modeling.set_diagram(project, diagram())
    modeling.update_schema_definition(project)
    snapshot = snapshot_file(project)
    old_view = diagrams.render_view_sql(
        [diagrams.schema_row(snapshot)]
        + [row for row in view_rows(project) if row["format"] == diagrams.DIAGRAM_FORMAT]
    )
    management.set_section_sql_content(
        "160", "\n" + old_view + "\n", management.get_schema_development_file_path(project)
    )
    os.remove(helpers.snapshot_path(project))

    assert modeling.read_diagram_rows(project)[0]["document"] == snapshot
    listing = modeling.list_diagrams(project)
    assert listing["schema_definition"]["current"] is True
    assert listing["schema_definition"]["source_hash"] == snapshot["source_hash"]
    assert editing.check_base_hash(modeling._Project.load(project), snapshot["source_hash"])

    # The next write puts the file down and the catalog in the VIEW
    modeling.create_diagram(project, "Second")
    assert snapshot_file(project)["source_hash"] == snapshot["source_hash"]
    assert [row["format"] for row in view_rows(project)] == [
        diagrams.CATALOG_FORMAT, diagrams.DIAGRAM_FORMAT, diagrams.DIAGRAM_FORMAT
    ]


def catalog_of(project_path) -> Optional[dict]:
    """The catalog row's document in the metadata VIEW, or None."""
    return next((row["document"] for row in view_rows(project_path)
                 if row["format"] == diagrams.CATALOG_FORMAT), None)


@needs_lsp
def test_a_damaged_snapshot_file_is_ignored_and_made_again(project):
    modeling.update_schema_definition(project)
    snapshot = snapshot_file(project)
    with open(helpers.snapshot_path(project), "w", encoding="utf-8") as f:
        f.write("<<<<<<< HEAD\n{ not json")

    # Read: no snapshot, and a warning that says why
    with modeling.collected_warnings() as warnings:
        assert modeling.list_diagrams(project)["schema_definition"] is None
    assert len(warnings) == 1 and "is not valid JSON" in warnings[0]

    # The next write makes it again, and says so
    with modeling.collected_warnings() as warnings:
        files = modeling.set_diagram(project, diagram())
    assert helpers.snapshot_path(project) in files
    assert diagrams.without_place(snapshot_file(project)) == diagrams.without_place(snapshot)
    assert catalog_of(project) == diagrams.catalog_document(snapshot)
    assert len(warnings) == 2 and "was made from the development script" in warnings[1]

    # update_schema_definition answers with it among its warnings
    with open(helpers.snapshot_path(project), "w", encoding="utf-8") as f:
        f.write("[]")
    result = modeling.update_schema_definition(project)
    assert any("is not a msm-schema/1 document" in warning for warning in result["warnings"])
    assert diagrams.without_place(snapshot_file(project)) == diagrams.without_place(snapshot)


@needs_lsp
def test_a_diagram_write_without_a_snapshot_file_makes_it(project):
    modeling.update_schema_definition(project)
    snapshot = snapshot_file(project)
    # A clone that has not got the file: the VIEW still holds the catalog
    os.remove(helpers.snapshot_path(project))
    modeling.set_diagram(project, diagram())
    assert diagrams.without_place(snapshot_file(project)) == diagrams.without_place(snapshot)
    assert catalog_of(project) == diagrams.catalog_document(snapshot)


@needs_lsp
def test_a_snapshot_that_cannot_be_made_leaves_the_catalog(project, monkeypatch):
    modeling.update_schema_definition(project)
    catalog = catalog_of(project)
    os.remove(helpers.snapshot_path(project))

    def no_binary(lsp_path=None):
        raise ValueError("No mariadb-lsp binary.")

    monkeypatch.setattr(lsp, "require_lsp", no_binary)
    with modeling.collected_warnings() as warnings:
        modeling.set_diagram(project, diagram())
    assert snapshot_file(project) is None
    assert catalog_of(project) == catalog
    assert len(warnings) == 1 and "No mariadb-lsp binary." in warnings[0]


def test_a_newer_snapshot_file_is_not_overwritten(project):
    with open(helpers.snapshot_path(project), "w", encoding="utf-8") as f:
        f.write(json.dumps({"format": "msm-schema/2"}))
    with pytest.raises(ValueError, match="update msm"):
        modeling.set_diagram(project, diagram())
    assert snapshot_file(project) == {"format": "msm-schema/2"}


def test_the_shell_answers_carry_the_warnings(project):
    from msm_plugin import modeling as msm_modeling

    with open(helpers.snapshot_path(project), "w", encoding="utf-8") as f:
        f.write("{")
    listing = msm_modeling.list_schema_diagrams(schema_project_path=project)
    assert "is not valid JSON" in listing["warnings"][0]
    # Without warnings the answer is as it was
    os.remove(helpers.snapshot_path(project))
    assert "warnings" not in msm_modeling.list_schema_diagrams(schema_project_path=project)


def test_mysql_collations_are_warned_about_with_their_mariadb_counterpart():
    snapshot = {
        "options": {"charset": "utf8mb4", "collation": "utf8mb4_0900_ai_ci"},
        "tables": [
            {"name": "t", "options": {"collation": "UTF8MB4_0900_AS_CS"}, "columns": [
                {"name": "a", "collation": "utf8mb4_de_pb_0900_ai_ci"},
                {"name": "b", "collation": "utf8mb4_0900_bin"},
                {"name": "c", "collation": "utf8mb4_uca1400_nopad_ai_ci"},
                {"name": "d", "collation": None},
            ]},
            {"name": "u", "options": {}, "columns": []},
        ],
    }
    assert diagrams.mysql_collation_warnings(snapshot) == [
        "The schema uses utf8mb4_0900_ai_ci, a MySQL collation that MariaDB before 11.4.5 "
        "refuses; use utf8mb4_uca1400_nopad_ai_ci, which sorts and compares the same.",
        "Table `t` uses UTF8MB4_0900_AS_CS, a MySQL collation that MariaDB before 11.4.5 "
        "refuses; use utf8mb4_uca1400_nopad_as_cs, which sorts and compares the same.",
        "Column `t`.`a` uses utf8mb4_de_pb_0900_ai_ci, a MySQL collation that MariaDB before "
        "11.4.5 refuses; use the utf8mb4_uca1400_*_nopad_* collation of its language.",
        "Column `t`.`b` uses utf8mb4_0900_bin, a MySQL collation that MariaDB before 11.4.5 "
        "refuses; use utf8mb4_nopad_bin, which sorts and compares the same.",
    ]
    assert diagrams.mysql_collation_warnings({"tables": []}) == []


@needs_lsp
def test_a_release_of_a_script_with_a_mysql_collation_is_warned_about(project):
    # The collation as the language server reads it from Section 110, as a
    # project made before MariaDB's counterpart was the template's has it
    dev_file = management.get_schema_development_file_path(project)
    sections = management.get_script_sections(dev_script(project))
    management.set_section_sql_content(
        "110",
        sections["110"]["sql_content"].replace(
            "utf8mb4_uca1400_nopad_ai_ci", "utf8mb4_0900_ai_ci"
        ),
        dev_file,
    )
    result = modeling.update_schema_definition(project)
    assert result["warnings"] == [
        "The schema uses utf8mb4_0900_ai_ci, a MySQL collation that MariaDB before 11.4.5 "
        "refuses; use utf8mb4_uca1400_nopad_ai_ci, which sorts and compares the same."
    ]
    # The release makes the snapshot again and hands its warnings on
    warnings = []
    management.prepare_release(
        schema_project_path=project, version="1.0.0", next_version="1.1.0", warnings=warnings
    )
    assert warnings == result["warnings"]


@needs_lsp
def test_dropped_tables_leave_the_diagrams(project):
    modeling.set_diagram(project, diagram(tables=("customer", "orders", "invoice")))
    management.set_section_sql_content(
        "140",
        TABLES_SQL.split("CREATE TABLE IF NOT EXISTS `orders`")[0],
        management.get_schema_development_file_path(project),
    )
    result = modeling.update_schema_definition(project)
    assert result["changed_diagrams"] == ["Main"]
    figures = modeling.get_diagram_rows(project, "Main")[1]["document"]["figures"]
    assert [figure["table"] for figure in figures] == ["customer"]


def test_any_card_can_stand_or_lie():
    table = {"type": "TableFigure", "width": 200, "height": 120}
    rest = rest_figure("r", "/s", "/a", "/o", width=220, height=160)
    # By kind where `upright` is missing: a REST object stands, a table lies
    assert diagrams.footprint(table) == (200, 120)
    assert diagrams.footprint(rest) == (220, diagrams.UPRIGHT_DEPTH)
    # Either way round where it is set
    assert diagrams.footprint({**table, "upright": True, "depth": 24}) == (200, 24)
    assert diagrams.footprint({**rest, "upright": False}) == (220, 160)
    assert diagrams.footprint({**table, "upright": "yes"}) == (200, 120)


def test_an_upright_table_is_laid_out_by_its_footprint():
    document = {**diagram("D", tables=()), "height": 0}
    document["figures"] = [
        {"id": "up", "type": "TableFigure", "name": "a", "table": "a", "upright": True},
    ]
    catalog = diagrams.catalog({"tables": [{"name": "a", "columns": [{"name": "id", "type": "INT"}]}]})
    assert modeling._place(document, {None: catalog}, keep_placed=False, schema_name="shop") == ["a"]
    (up,) = document["figures"]
    # Sized as a card, laid out by what it covers
    assert up["height"] > diagrams.UPRIGHT_DEPTH
    # One page covers the footprint and the margin
    assert document["height"] == pytest.approx(diagrams.printable_size(document)[1])
    assert diagrams.pages_needed(
        document, [(0, 0, 0, up["top"] + diagrams.UPRIGHT_DEPTH)], layout.MARGIN) == (1, 1)


@needs_lsp
def test_a_rest_object_section_180_drops_leaves_the_diagrams(project):
    if not lsp.outlines_rest(LSP):
        pytest.skip("a mariadb-lsp without the REST outline features")
    dev_file = management.get_schema_development_file_path(project)
    rest = (
        "CREATE OR REPLACE REST SERVICE /notes;\n"
        "CREATE OR REPLACE REST SCHEMA /app ON SERVICE /notes FROM `shop`;\n"
        "CREATE OR REPLACE REST VIEW /customer ON SERVICE /notes SCHEMA /app AS `customer`;\n"
    )
    orders = "CREATE OR REPLACE REST VIEW /orders ON SERVICE /notes SCHEMA /app AS `orders`;\n"
    management.set_section_sql_content("180", "\n" + rest + orders, dev_file)
    document = diagram(tables=("customer",))
    document["figures"] += [
        rest_figure("c", "/notes", "/app", "/customer", left=0, top=300, width=220,
                    height=160, depth=20),
        rest_figure("o", "/notes", "/app", "/orders", left=240, top=300, width=220,
                    height=160, depth=20),
    ]
    modeling.set_diagram(project, document)
    kept = modeling.get_diagram_rows(project, "Main")[-1]["document"]["figures"]
    assert [figure["id"] for figure in kept][-2:] == ["c", "o"]
    assert kept[-1] == document["figures"][-1]  # kept as it was sent

    management.set_section_sql_content("180", "\n" + rest, dev_file)
    result = modeling.update_schema_definition(project)
    assert modeling.read_diagram_rows(project)[0]["document"][diagrams.REST_OUTLINE_MEMBER]
    assert result["changed_diagrams"] == ["Main"]
    figures = modeling.get_diagram_rows(project, "Main")[-1]["document"]["figures"]
    assert [figure["id"] for figure in figures if figure["type"] == "RestObjectFigure"] == ["c"]


@needs_lsp
def test_included_objects_name_their_file(project):
    sections = os.path.join(project, "development", "sections")
    os.makedirs(sections)
    with open(os.path.join(sections, "140-10_tables.sql"), "w", encoding="utf-8") as f:
        f.write("-- Copyright (c) 2026, Example Ltd.\n" + TABLES_SQL + "\n")
    management.set_section_sql_content(
        "140",
        "SOURCE './sections/140-10_tables.sql'[ln2:];",
        management.get_schema_development_file_path(project),
    )
    modeling.update_schema_definition(project)
    schema = modeling.read_diagram_rows(project)[0]["document"]
    assert schema["files"] == ["shop_next.sql", "sections/140-10_tables.sql"]
    customer = next(table for table in schema["tables"] if table["name"] == "customer")
    assert customer["source"] == 0
    assert customer["selection_range"]["start"]["line"] == 1

    def refuse(path):
        raise ValueError(f"not allowed: {path}")

    with pytest.raises(ValueError, match="not allowed"), source.checked_includes(refuse):
        modeling.update_schema_definition(project)


@needs_lsp
def test_a_statement_that_cannot_be_read_stops_the_snapshot(project):
    management.set_section_sql_content(
        "140",
        TABLES_SQL + "\nCREATE TABLE broken (id INT,);",
        management.get_schema_development_file_path(project),
    )
    with pytest.raises(ValueError, match="were not applied"):
        modeling.update_schema_definition(project)
    assert modeling.read_diagram_rows(project) == []


# -----------------------------------------------------------------------------
# Releases and deployments


@needs_lsp
def test_releases_carry_the_diagrams_to_the_server(sandbox_session, tmp_path):
    from msm_plugin import lib as msm_lib
    from msm_plugin.management import (
        deploy_schema,
        generate_deployment_script,
        prepare_release,
    )

    schema_name = "msm_diagrams_test"
    path = create_schema_project_folder(
        schema_name=schema_name,
        target_path=str(tmp_path),
        copyright_holder="Example Ltd.",
        license="MIT",
    )
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("140", "\n" + TABLES_SQL + "\n", dev_file)
    modeling.set_diagram(path, diagram())

    def rows_on_server():
        return [
            (row["name"], row["format"], row["size"])
            for row in msm_lib.core.MsmDbExec(
                f"SELECT `name`, `format`, LENGTH(`document`) AS size "
                f"FROM `{schema_name}`.`msm_metadata`"
            )
            .exec(sandbox_session)
            .items
        ]

    # A release makes the snapshot first; it ships inlined in the version
    prepare_release(schema_project_path=path, version="1.0.0", next_version="1.1.0")
    version_file = os.path.join(path, "releases", "versions", f"{schema_name}_1.0.0.sql")
    with open(version_file, encoding="utf-8") as f:
        released = management.get_script_sections(f.read())
    released_rows = diagrams.parse_view_sql(released["160"]["sql_content"])
    assert [(row["name"], row["format"]) for row in released_rows] == [
        ("schema_definition", diagrams.CATALOG_FORMAT),
        ("Main", diagrams.DIAGRAM_FORMAT),
    ]

    # The second release's diagrams are large: a breakout file, a big VIEW
    large = diagram("Large")
    large["description"] = "x" * 1_000_000
    modeling.set_diagram(path, large)
    assert source.contains_source_directive(section_160(path))
    prepare_release(schema_project_path=path, version="1.1.0", next_version="1.2.0")
    for version in ("1.0.0", "1.1.0"):
        generate_deployment_script(schema_project_path=path, version=version)

    sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{schema_name}`")
    try:
        deploy_schema(schema_project_path=path, version="1.0.0", verify=False)
        assert [row[:2] for row in rows_on_server()] == [
            ("schema_definition", diagrams.CATALOG_FORMAT),
            ("Main", diagrams.DIAGRAM_FORMAT),
        ]
        # The server's catalog is the project's, positions left out
        catalog = json.loads(
            msm_lib.core.MsmDbExec(
                f"SELECT `document` FROM `{schema_name}`.`msm_metadata` "
                "WHERE `format` = 'msm-catalog/1'"
            ).exec(sandbox_session).items[0]["document"]
        )
        assert catalog == released_rows[0]["document"]
        assert '"range"' not in json.dumps(catalog)
        deploy_schema(schema_project_path=path, version="1.1.0", verify=False)
        rows = rows_on_server()
        assert [row[0] for row in rows] == ["schema_definition", "Main", "Large"]
        assert rows[2][2] > 1_000_000
    finally:
        sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{schema_name}`")


def test_a_release_needs_the_snapshot(tmp_path, monkeypatch):
    from msm_plugin.management import prepare_release

    path = create_schema_project_folder(
        schema_name="shop", target_path=str(tmp_path), copyright_holder="Example Ltd.", license="MIT"
    )
    monkeypatch.setattr(lsp, "find_lsp", lambda lsp_path=None: None)
    with pytest.raises(lsp.LspError, match="could not be found"):
        prepare_release(schema_project_path=path, version="1.0.0", next_version="1.0.1")
    assert os.listdir(os.path.join(path, "releases", "versions")) == ["README.md"]


def test_a_diagram_can_be_given_as_a_file(project, tmp_path):
    """The command line parses every option value as JSON it can, so a whole
    document is given as a file."""
    from msm_plugin import modeling as wrappers

    path = tmp_path / "diagram.json"
    path.write_text(json.dumps(diagram("File")))
    wrappers.set_schema_diagram(document_file=str(path), schema_project_path=project)
    assert [row["name"] for row in diagram_rows(project)] == ["File"]
    with pytest.raises(ValueError, match="not both"):
        wrappers.set_schema_diagram(diagram(), document_file=str(path), schema_project_path=project)
    path.write_text("{")
    with pytest.raises(ValueError, match="not valid JSON"):
        wrappers.set_schema_diagram(document_file=str(path), schema_project_path=project)
    with pytest.raises(ValueError, match="could not be read"):
        wrappers.set_schema_diagram(document_file=str(tmp_path / "missing.json"), schema_project_path=project)
    with pytest.raises(ValueError, match="No diagram"):
        wrappers.set_schema_diagram(schema_project_path=project)


def test_one_function_takes_every_diagram_action(project):
    """edit_schema_diagram: set, rename and remove answer with files, and an
    argument of another action is refused before anything is written."""
    from msm_plugin import modeling as wrappers

    edit = wrappers.edit_schema_diagram
    assert edit("set", document=diagram("Main"), schema_project_path=project)["files"]
    assert edit("rename", "Main", new_name="Orders", schema_project_path=project)["files"]
    assert [row["name"] for row in diagram_rows(project)] == ["Orders"]

    refusals = [
        (("layout", "Orders"), {"new_name": "X"},
         "new_name does not go with action layout, which takes events, keep_placed"),
        (("remove", "Orders"), {"tables": ["t"]}, "tables does not go with action remove[.]"),
        (("set", "Orders"), {"document": diagram("Orders")}, "from the document"),
        (("set",), {}, "set needs the document"),
        (("remove",), {}, "remove needs the diagram's name"),
        (("rename", "Orders"), {}, "rename needs new_name"),
        (("draw", "Orders"), {}, "Unknown action `draw`"),
    ]
    for args, kwargs, message in refusals:
        with pytest.raises(ValueError, match=message):
            edit(*args, schema_project_path=project, **kwargs)
    assert [row["name"] for row in diagram_rows(project)] == ["Orders"]

    assert edit("remove", "Orders", schema_project_path=project, lsp_path=None)["files"]
    assert diagram_rows(project) == []
