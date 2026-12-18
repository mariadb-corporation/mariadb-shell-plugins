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

"""MSM extensions (lib/extensions.py, lib/extension_api.py) and the extensions
that come with msm (extensions/msm_core_extensions_plugin).

The registry entries are made here, from the shell's FunctionData without
the msm argument (which an older shell lacks) and the definition set after,
and handed to lib/extensions through its one seam, _registry. The tests that
write SQL run the real binary (MSM_TEST_LSP), as test_placement's do.
"""

import json
import os
import re
import shutil
import sys

import pytest

from msm_plugin.lib import extension_api, extensions, lsp, management, modeling, source
from msm_plugin.tests.unit import helpers

LSP = helpers.find_test_lsp(lsp.places_statements)
needs_lsp = pytest.mark.skipif(
    LSP is None, reason="no mariadb-lsp binary that places statements (lsp-server #49)"
)

sys.path.insert(0, extensions.BUNDLED_FOLDER)
from msm_core_extensions_plugin import audit_log, audit_log_triggers as audit_extension  # noqa: E402
from msm_core_extensions_plugin import figure_colors, schema_overview  # noqa: E402

TABLES = """CREATE TABLE `customer` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `name` VARCHAR(100) NOT NULL,
    `photo` BLOB NULL,
    `active` BIT(1) NOT NULL,
    `token` BINARY(16) NULL,
    PRIMARY KEY (`id`)
);

CREATE TABLE `orders` (
    `id` UUID NOT NULL,
    `note` TEXT NULL,
    PRIMARY KEY (`id`)
);

CREATE TABLE `session_cache` (
    `id` INT NOT NULL,
    PRIMARY KEY (`id`)
)
COMMENT = 'no_audit_log';"""


def registry_entry(function, name, msm):
    from mysqlsh.plugin_manager import registrar

    entry = registrar.PluginRegistrar.FunctionData(function, fully_qualified_name=name, shell=False)
    entry.msm = msm
    return entry


@pytest.fixture
def registry(monkeypatch):
    """The registry lib/extensions reads: a list the test fills."""
    entries = []
    monkeypatch.setattr(extensions, "_registry", lambda: list(entries))
    return entries


def make_project(tmp_path, tables: str = TABLES) -> str:
    path = management.create_schema_project_folder(
        schema_name="shop", target_path=str(tmp_path), copyright_holder="X", license="MIT")
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("140", "\n" + tables + "\n", dev_file)
    modeling.update_schema_definition(path, lsp_path=LSP)
    return path


def read(path, *parts) -> str:
    with open(os.path.join(path, *parts), encoding="utf-8") as f:
        return f.read()


def settings_entry(path, extension_id) -> dict:
    return helpers.read_project_settings_file(path).get("extensions", {}).get(extension_id, {})


# -----------------------------------------------------------------------------
# Definitions


def tag_tables(schema_project_path, objects=None, prefix="t_", strict=False):
    """Tags tables.

    Writes nothing.

    Args:
        schema_project_path (str): The project.
        objects (dict): The tables.
        prefix (str): The tag.
        strict (bool): Whether to be strict.

    Returns:
        What it did.
    """
    return {"message": f"tagged {objects}", "seen": prefix, "warnings": ["careful"]}


def check_view(schema_project_path, object, depth: int = 1):  # noqa: A002
    """Checks a view.

    Args:
        schema_project_path (str): The project.
        object (dict): The view.
        depth (int): How deep.
    """
    return f"checked {object['name']}"


def test_definitions_are_checked():
    checked = extensions.check_definition(
        {"caption": " Tag ", "objects": {"kinds": ["tables", "views"]}})
    assert checked["caption"] == "Tag"
    assert checked["objects"] == {"kinds": ["tables", "views"], "default": "all"}
    assert checked["targets"] is None and checked["parameters"] == {}
    for wrong, message in (
        ("x", "no dictionary"),
        ({"colour": "red"}, "unknown key(s) colour"),
        ({"objects": {"kinds": ["tables"]}, "object": {"kinds": ["view"]}}, "both"),
        ({"objects": {"kinds": ["rows"]}}, "names rows"),
        ({"objects": {"kinds": ["tables"], "default": "some"}}, "'all' or 'none'"),
        ({"object": {"kinds": ["views"]}}, "names views"),
        ({"targets": ["everything"]}, "names everything"),
        ({"parameters": {"prefix": {"choices": []}}}, "list of values"),
        ({"parameters": {"prefix": {"help": "x"}}}, "takes caption, choices, input"),
        ({"parameters": {"prefix": {"input": "file"}}}, "'input' of its parameter prefix must be one of directory"),
    ):
        with pytest.raises(ValueError, match=re.escape(message)):
            extensions.check_definition(wrong)


def test_extensions_are_listed_with_their_parameters(registry):
    registry.append(registry_entry(tag_tables, "tagger.tagTables", {
        "icon": "tag", "objects": {"kinds": ["tables"]},
        "parameters": {"prefix": {"caption": "Prefix", "choices": ["t_", "x_"]}},
    }))
    registry.append(registry_entry(check_view, "checker.checkView", {"object": {"kinds": ["view"]}}))
    listed = extensions.list_extensions()
    assert listed["problems"] == []
    tagger, checker = listed["extensions"]
    assert tagger["extension"] == "tagger.tagTables"
    assert tagger["caption"] == "Tags tables."
    # The Returns section is for msm, not for the user choosing
    assert tagger["description"] == "Tags tables.\n\nWrites nothing."
    assert tagger["targets"] == ["project"]
    assert tagger["objects"] == {"kinds": ["tables"], "default": "all"}
    assert tagger["parameters"] == [
        {"name": "prefix", "type": "string", "required": False, "default": "t_",
         "description": "The tag.", "caption": "Prefix", "choices": ["t_", "x_"], "input": None},
        {"name": "strict", "type": "boolean", "required": False, "default": False,
         "description": "Whether to be strict.", "caption": None, "choices": None, "input": None},
    ]
    # One object: offered on the items of its kinds
    assert checker["targets"] == ["view"]
    assert [e["extension"] for e in extensions.list_extensions(target="view")["extensions"]] == [
        "checker.checkView"]
    assert extensions.list_extensions(target="table")["extensions"] == []
    with pytest.raises(ValueError, match="Unknown target"):
        extensions.list_extensions(target="row")


def test_functions_that_cannot_be_extensions_are_reported(registry):
    def no_project(objects=None):
        """No project.

        Args:
            objects (dict): The tables.
        """

    def selection_without_definition(schema_project_path, objects=None):
        """A selection msm does not know of.

        Args:
            schema_project_path (str): The project.
            objects (dict): The tables.
        """

    registry.append(registry_entry(no_project, "bad.noProject", {"objects": {"kinds": ["tables"]}}))
    registry.append(registry_entry(selection_without_definition, "bad.selection", {}))
    registry.append(registry_entry(tag_tables, "bad.parameters", {
        "objects": {"kinds": ["tables"]}, "parameters": {"suffix": {"caption": "S"}}}))
    listed = extensions.list_extensions()
    assert listed["extensions"] == []
    assert listed["problems"] == [
        "The MSM extension bad.noProject is not offered: its first parameter is not schema_project_path.",
        "The MSM extension bad.selection is not offered: its msm option 'objects' and its "
        "parameter objects go together: it has one without the other.",
        "The MSM extension bad.parameters is not offered: its msm option 'parameters' names "
        "suffix, which it does not take.",
    ]
    with pytest.raises(ValueError, match="bad.noProject is not offered"):
        extensions.get_extension("bad.noProject")
    with pytest.raises(ValueError, match="No installed shell plugin offers one"):
        extensions.get_extension("other.thing")


def test_run_arguments_are_checked(registry, tmp_path):
    registry.append(registry_entry(tag_tables, "tagger.tagTables", {
        "objects": {"kinds": ["tables"]},
        "parameters": {"prefix": {"choices": ["t_", "x_"]}},
    }))
    registry.append(registry_entry(check_view, "checker.checkView", {"object": {"kinds": ["view"]}}))
    path = management.create_schema_project_folder(
        schema_name="shop", target_path=str(tmp_path), copyright_holder="X", license="MIT")
    for extension_id, arguments, message in (
        ("tagger.tagTables", {"objects": {"views": ["v"]}}, "takes no views"),
        ("tagger.tagTables", {"objects": {"tables": "t"}}, "list of names"),
        ("tagger.tagTables", {"objects": {"tables": ["t", "T"]}}, "name one twice"),
        ("tagger.tagTables", {"options": {"suffix": "s"}}, "takes no suffix"),
        ("tagger.tagTables", {"options": {"prefix": "y_"}}, "must be one of t_, x_"),
        ("tagger.tagTables", {"options": {"strict": "yes"}}, "of type boolean"),
        ("tagger.tagTables", {"object": {"kind": "view", "name": "v"}}, "works on no single object"),
        ("checker.checkView", {}, "works on one object"),
        ("checker.checkView", {"object": {"kind": "table", "name": "t"}}, "not on a table"),
        ("checker.checkView", {"object": {"kind": "view", "name": "v"}, "options": {"depth": True}},
         "of type integer"),
    ):
        with pytest.raises(ValueError, match=message):
            extensions.run_extension(extension_id, path, **arguments)
    # Nothing was recorded for the refused runs
    assert "extensions" not in helpers.read_project_settings_file(path)


def test_diagram_extensions_are_checked(registry):
    assert extensions.check_definition({"diagram": {}})["diagram"] == {}
    for wrong, message in (
        ({"diagram": {"figures": True}}, "'diagram' must be {}"),
        ({"targets": ["diagram"]}, "target 'diagram' needs its msm option 'diagram'"),
    ):
        with pytest.raises(ValueError, match=re.escape(message)):
            extensions.check_definition(wrong)

    def no_default(schema_project_path, diagram):
        """A diagram it always needs.

        Args:
            schema_project_path (str): The project.
            diagram (dict): The diagram.
        """

    def undeclared(schema_project_path, diagram=None):
        """A diagram msm does not know of.

        Args:
            schema_project_path (str): The project.
            diagram (dict): The diagram.
        """

    registry.append(registry_entry(no_default, "bad.noDefault", {"diagram": {}}))
    registry.append(registry_entry(undeclared, "bad.undeclared", {}))
    registry.append(registry_entry(mark_figures, "marker.markFigures", {
        "diagram": {}, "objects": {"kinds": ["tables", "views"]}}))
    listed = extensions.list_extensions()
    assert listed["problems"] == [
        "The MSM extension bad.noDefault is not offered: its parameter diagram has no default "
        "(None).",
        "The MSM extension bad.undeclared is not offered: its msm option 'diagram' and its "
        "parameter diagram go together: it has one without the other.",
    ]
    [info] = listed["extensions"]
    # A diagram extension is offered on diagrams unless it names its targets
    assert info["targets"] == ["diagram"] and info["diagram"] == {}
    assert [parameter["name"] for parameter in info["parameters"]] == []


def mark_figures(schema_project_path, objects=None, diagram=None):
    """Marks the figures selected on a diagram.

    Args:
        schema_project_path (str): The project.
        objects (dict): The objects.
        diagram (dict): The diagram and its figures.

    Returns:
        What it saw.
    """
    seen = extension_api.get_diagram(schema_project_path, diagram["name"])
    edited = extension_api.edit_diagram(
        schema_project_path, diagram["name"],
        [{"op": "set_figure", "figure": "orders", "color": "#FF0000"}], seen["hash"])
    return {"message": "marked", "diagram": diagram, "objects": objects,
            "hash_changed": edited["hash"] != seen["hash"]}


@needs_lsp
def test_a_diagram_extension_gets_its_figures_objects_and_edits_the_diagram(registry, tmp_path):
    registry.append(registry_entry(mark_figures, "marker.markFigures", {
        "diagram": {}, "objects": {"kinds": ["tables", "views"]}, "targets": ["diagram", "table"]}))
    path = make_project(tmp_path)
    modeling.create_diagram(path, "main", tables=["customer", "orders"], lsp_path=LSP)
    assert extension_api.list_diagrams(path) == [
        {"name": "main", "hash": modeling.diagram_hash(path, "main")}]
    figures = {
        figure.get("table"): figure["id"]
        for figure in extension_api.get_diagram(path, "main")["document"]["figures"]
    }

    with pytest.raises(ValueError, match="has no diagram `other`"):
        extensions.run_extension("marker.markFigures", path, diagram={"name": "other"},
                                 lsp_path=LSP)
    with pytest.raises(ValueError, match="list of figure ids"):
        extensions.run_extension("marker.markFigures", path,
                                 diagram={"name": "main", "figures": "x"}, lsp_path=LSP)

    result = extensions.run_extension(
        "marker.markFigures", path, objects={"tables": ["orders"]},
        diagram={"name": "main", "figures": [figures["customer"], "no-such-id"]}, lsp_path=LSP)
    # The figures selected come with the objects they show; an id the diagram
    # lacks is left out
    assert result["result"]["diagram"] == {
        "name": "main", "figures": [figures["customer"]], "objects": {"tables": ["customer"]}}
    assert result["result"]["objects"] == {"tables": ["orders"]}
    assert result["result"]["hash_changed"] is True
    assert result["diagrams"] == ["main"]
    assert any("no figure no-such-id" in warning for warning in result["warnings"])
    # Only the diagram's name is recorded: a selection of figures is the moment's
    last = settings_entry(path, "marker.markFigures")["lastRun"]
    assert last["diagram"] == {"name": "main"}
    [listed] = extensions.list_extensions(path)["extensions"]
    assert listed["last_run"]["diagram"] == {"name": "main"}
    assert listed["last_run"]["objects"] == {"tables": ["orders"]}

    # An extension that works on no diagram refuses one
    registry.append(registry_entry(tag_tables, "tagger.tagTables", {"objects": {"kinds": ["tables"]}}))
    with pytest.raises(ValueError, match="works on no diagram"):
        extensions.run_extension("tagger.tagTables", path, diagram={"name": "main"})


ROUTINES = """DELIMITER %%

CREATE FUNCTION `order_count`() RETURNS INT
BEGIN
    RETURN (SELECT COUNT(*) FROM `orders`);
END%%

CREATE PROCEDURE `add_order`(IN `note` TEXT)
BEGIN
    INSERT INTO `orders` (`id`, `note`) VALUES (UUID(), `note`);
END%%

DELIMITER ;
"""


@needs_lsp
def test_a_routine_group_figure_gives_its_procedures_and_functions(tmp_path):
    path = make_project(tmp_path)
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("150", ROUTINES, dev_file)
    modeling.create_diagram(path, "main", tables=["orders"], routines=["ADD_ORDER", "order_count"],
                            lsp_path=LSP)
    ids = [figure["id"] for figure in extension_api.get_diagram(path, "main")["document"]["figures"]]
    # The same figure twice gives its objects once
    resolved = extensions.resolved_diagram(path, {"name": "main", "figures": ids + ids[:1]}, print)
    assert resolved["objects"] == {
        "tables": ["orders"], "procedures": ["add_order"], "functions": ["order_count"]}


def test_a_run_is_recorded_as_the_last_one(registry, tmp_path):
    registry.append(registry_entry(tag_tables, "tagger.tagTables", {"objects": {"kinds": ["tables"]}}))
    registry.append(registry_entry(check_view, "checker.checkView", {"object": {"kinds": ["view"]}}))
    path = management.create_schema_project_folder(
        schema_name="shop", target_path=str(tmp_path), copyright_holder="X", license="MIT")
    result = extensions.run_extension(
        "tagger.tagTables", path, objects={"tables": ["b", "a"]}, options={"prefix": "x_"})
    assert result["message"] == "tagged {'tables': ['b', 'a']}"
    assert result["warnings"] == ["careful"]
    assert result["result"] == {"seen": "x_"}
    assert result["files"] == [os.path.join(path, "msm.project.json")]
    last = settings_entry(path, "tagger.tagTables")["lastRun"]
    assert last["objects"] == {"tables": ["b", "a"]} and last["options"] == {"prefix": "x_"}

    result = extensions.run_extension("checker.checkView", path, object={"kind": "view", "name": "v"})
    assert result["message"] == "checked v" and result["result"] == {}

    listed = {e["extension"]: e for e in extensions.list_extensions(path)["extensions"]}
    assert listed["tagger.tagTables"]["last_run"] == {
        "objects": {"tables": ["b", "a"]}, "object": None, "diagram": None,
        "options": {"prefix": "x_"}}
    assert listed["checker.checkView"]["last_run"]["object"] == {"kind": "view", "name": "v"}


@needs_lsp
def test_a_changed_schema_makes_the_last_run_stale(registry, tmp_path):
    registry.append(registry_entry(tag_tables, "tagger.tagTables", {"objects": {"kinds": ["tables"]}}))
    path = make_project(tmp_path)
    extensions.run_extension("tagger.tagTables", path)
    assert extensions.list_extensions(path)["extensions"][0]["stale"] is False
    helpers.set_schema_statements(path, ["CREATE TABLE `extra` (`id` INT PRIMARY KEY)"])
    assert extensions.list_extensions(path)["extensions"][0]["stale"] is True


# -----------------------------------------------------------------------------
# Generated parts


TRIGGERS = """DELIMITER %%

CREATE TRIGGER `customer_ai` AFTER INSERT ON `customer` FOR EACH ROW
BEGIN
    SET @n = 1;
END%%

CREATE TRIGGER `orders_ai` AFTER INSERT ON `orders` FOR EACH ROW
BEGIN
    SET @n = 2;
END%%

DELIMITER ;"""


@needs_lsp
def test_a_generated_part_goes_into_a_breakout_file_of_its_own(tmp_path):
    path = make_project(tmp_path)
    written = extension_api.write_generated_part(
        path, "150", "150-50_generated.sql", TRIGGERS, title="Generated TRIGGERs",
        extension_id="gen.triggers", lsp_path=LSP)
    file = os.path.join(path, "development", "sections", "150-50_generated.sql")
    dev_file = management.get_schema_development_file_path(path)
    assert file in written and dev_file in written
    text = read(path, "development", "sections", "150-50_generated.sql")
    assert "-- MSM Section 150: Generated TRIGGERs\n" in text
    assert text.endswith(TRIGGERS + "\n")
    body = management.get_file_sections(dev_file)["150"]["sql_content"]
    # The directive ends the section and leaves the header out
    (_, included, start, end), = source.directive_slices(body)
    assert body.strip().endswith("-- Without the header")
    assert included == "./sections/150-50_generated.sql" and end == ""
    assert source.get_source_slice(text, start, end) == TRIGGERS + "\n"
    assert settings_entry(path, "gen.triggers")["files"] == ["sections/150-50_generated.sql"]
    # The snapshot was current, and is again: it has the triggers
    snapshot = helpers.snapshot_file(path)
    assert snapshot["source_hash"] == modeling.current_source_hash(path)
    assert sorted(t["name"] for t in snapshot["triggers"]) == ["customer_ai", "orders_ai"]

    # The same part again writes nothing
    assert extension_api.write_generated_part(
        path, "150", "150-50_generated.sql", TRIGGERS, extension_id="gen.triggers", lsp_path=LSP
    ) == []
    # Another extension's file is refused
    with pytest.raises(ValueError, match="generated by the extension gen.triggers"):
        extension_api.write_generated_part(
            path, "150", "150-50_generated.sql", TRIGGERS, extension_id="other.one", lsp_path=LSP)
    # A file the section does not include is not taken over
    with open(os.path.join(path, "development", "sections", "150-60_mine.sql"), "w", encoding="utf-8") as f:
        f.write("-- mine\n")
    with pytest.raises(ValueError, match="does not include it"):
        extension_api.write_generated_part(
            path, "150", "150-60_mine.sql", TRIGGERS, extension_id="gen.triggers", lsp_path=LSP)
    for section_id, file_name, message in (
        ("160", "x.sql", "one of the sections"),
        ("150", "../x.sql", "no breakout file name"),
        ("150", "x.txt", "no breakout file name"),
    ):
        with pytest.raises(ValueError, match=message):
            extension_api.write_generated_part(
                path, section_id, file_name, TRIGGERS, extension_id="gen.triggers", lsp_path=LSP)


@needs_lsp
def test_an_included_file_keeps_its_header(tmp_path):
    path = make_project(tmp_path)
    dev_file = management.get_schema_development_file_path(path)
    sections_folder = os.path.join(path, "development", "sections")
    os.makedirs(sections_folder, exist_ok=True)
    with open(os.path.join(sections_folder, "150-40_old.sql"), "w", encoding="utf-8") as f:
        f.write("-- Copyright (c) 2025, Someone.\n-- by hand\n-- old body\n")
    management.set_section_sql_content(
        "150", "\nSOURCE './sections/150-40_old.sql'[ln3:]; -- Without the header\n", dev_file)
    before = read(path, "development", os.path.basename(dev_file))
    extension_api.write_generated_part(
        path, "150", "150-40_old.sql", TRIGGERS, extension_id="gen.triggers", lsp_path=LSP)
    assert read(path, "development", "sections", "150-40_old.sql") == (
        "-- Copyright (c) 2025, Someone.\n-- by hand\n" + TRIGGERS + "\n")
    # The script is left as it was: the section includes the file already
    assert read(path, "development", os.path.basename(dev_file)) == before


@needs_lsp
def test_objects_that_leave_a_released_part_are_dropped_on_upgrade(tmp_path):
    path = make_project(tmp_path)
    extension_api.write_generated_part(
        path, "150", "150-50_generated.sql", TRIGGERS, extension_id="gen.triggers", lsp_path=LSP)
    management.prepare_release(path, "1.0.0", "1.0.1", lsp_path=LSP)
    one_left = TRIGGERS.split("CREATE TRIGGER `orders_ai`")[0].rstrip() + "\n\nDELIMITER ;"
    written = extension_api.write_generated_part(
        path, "150", "150-50_generated.sql", one_left, extension_id="gen.triggers", lsp_path=LSP)
    pending = os.path.join(path, "development", "shop_update_next.sql")
    assert pending in written
    body = management.get_file_sections(pending)["240"]["sql_content"]
    assert body.strip() == (
        "-- gen.triggers: no longer in sections/150-50_generated.sql\n"
        "DROP TRIGGER IF EXISTS `orders_ai`;"
    )


@needs_lsp
def test_new_objects_are_not_placed_into_a_generated_file(tmp_path):
    path = make_project(tmp_path)
    extension_api.write_generated_part(
        path, "150", "150-50_generated.sql", TRIGGERS, extension_id="gen.triggers", lsp_path=LSP)
    helpers.set_schema_statements(path, [
        "CREATE TRIGGER `customer_bi` BEFORE INSERT ON `customer` FOR EACH ROW SET NEW.`name` = NEW.`name`"
    ], lsp_path=LSP)
    assert "customer_bi" not in read(path, "development", "sections", "150-50_generated.sql")
    dev_file = management.get_schema_development_file_path(path)
    assert "customer_bi" in management.get_file_sections(dev_file)["150"]["sql_content"]


# -----------------------------------------------------------------------------
# The audit log extension


def snapshot_of(sql_tables: str) -> dict:
    return {"tables": [
        table for schema in lsp.outline(LSP, sql_tables).get("schemas", [])
        for table in schema.get("tables", [])
    ]}


@needs_lsp
def test_audit_log_triggers_follow_the_column_rules():
    snapshot = snapshot_of(TABLES)
    warnings = []
    tables = audit_extension.selected_tables(snapshot, None, warnings)
    assert [t["name"] for t in tables] == ["customer", "orders"]
    sql = audit_log.triggers_sql(tables, "UUID", False, warnings)
    assert warnings == []
    insert = sql.split("DROP TRIGGER IF EXISTS `customer_AFTER_UPDATE_AUDIT_LOG`")[0]
    assert '"name", NEW.name,' in insert
    assert "photo" not in insert                                   # a BLOB is left out
    assert '"active", IF(NEW.active, 1, 0),' in insert             # BIT(1)
    assert '"token", CONCAT("0x", HEX(NEW.token))),' in insert     # BINARY
    assert "CAST(LPAD(HEX(NEW.id), 32, '0') AS UUID)," in insert   # an integer key as UUID
    orders = sql.split("CREATE TRIGGER `orders_AFTER_DELETE_AUDIT_LOG`")[1]
    assert "note" not in orders                                    # TEXT
    assert "        OLD.id,\n        NULL," in orders              # a UUID key as it is
    assert "session_cache" not in sql
    # Named by the user, an opted-out table is still left out, with a warning
    warnings = []
    tables = audit_extension.selected_tables(
        snapshot, {"tables": ["orders", "session_cache"]}, warnings)
    assert [t["name"] for t in tables] == ["orders"]
    assert warnings == ["`session_cache` is not audited: its comment says no_audit_log."]
    with pytest.raises(ValueError, match="no table nope"):
        audit_extension.selected_tables(snapshot, {"tables": ["nope"]}, [])


@needs_lsp
def test_audit_log_row_ids_fit_their_type():
    tables = audit_extension.selected_tables(snapshot_of(TABLES), None, [])
    warnings = []
    sql = audit_log.triggers_sql(tables, "BIGINT", False, warnings)
    assert "        NEW.id,\n        SESSION_USER()" in sql
    assert warnings == [
        "The primary key `id` of `orders` (UUID) does not fit the audit log's row ids "
        "(BIGINT): its rows are logged without an id."
    ]
    assert "old_row_id" not in audit_log.triggers_sql(tables, "UUID", True, [])
    with pytest.raises(ValueError, match="one of UUID, BIGINT"):
        audit_log.audit_log_table_sql("TEXT")


@needs_lsp
@pytest.mark.parametrize("row_id_type", ["BIGINT", None])
def test_the_audit_log_extension_creates_its_table_and_triggers(tmp_path, row_id_type):
    path = make_project(tmp_path)
    with extensions.running("msmCoreExt.generateAuditLogTriggers", path, LSP) as run:
        result = audit_extension.generate_audit_log_triggers(path, None, row_id_type)
    assert result["tables"] == ["customer", "orders"]
    assert result["message"] == (
        "2 table(s) audited: 6 trigger(s) in sections/150-50_audit_log_triggers.sql.")
    snapshot = helpers.snapshot_file(path)
    audit = next(t for t in snapshot["tables"] if t["name"] == "audit_log")
    assert audit_log.row_id_type(audit) == (row_id_type or "UUID")
    assert len(snapshot["triggers"]) == 6
    assert os.path.join(path, "development", "sections", "150-50_audit_log_triggers.sql") in run.files
    # The audit_log table is not audited, and a second run keeps the file
    with extensions.running("msmCoreExt.generateAuditLogTriggers", path, LSP):
        again = audit_extension.generate_audit_log_triggers(path, None, "UUID" if row_id_type else None)
    assert again["tables"] == ["customer", "orders"]
    assert again["warnings"] == ([
        "The audit_log table has row ids of type BIGINT, which it keeps; "
        "change its CREATE TABLE to use UUID.",
        "The primary key `id` of `orders` (UUID) does not fit the audit log's row ids "
        "(BIGINT): its rows are logged without an id.",
    ] if row_id_type else [])
    state = settings_entry(path, "msmCoreExt.generateAuditLogTriggers")
    assert state["state"] == {"file": "150-50_audit_log_triggers.sql"}


MRS_PROJECT = os.environ.get("MSM_TEST_MRS_PROJECT") or os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "..", "mariadb-shell", "mysqlshdk", "libs",
    "mrs", "db_schema", "mariadb_rest_service.msm.project")
MRS_TRIGGERS = os.path.join("development", "sections", "150-40_audit_log_triggers.sql")


@needs_lsp
@pytest.mark.skipif(
    not os.path.isfile(os.path.join(MRS_PROJECT, MRS_TRIGGERS)),
    reason="no MRS metadata project (MSM_TEST_MRS_PROJECT) with audit log triggers")
def test_the_audit_log_extension_writes_the_mrs_triggers_as_they_are(tmp_path):
    project = str(tmp_path / "mrs")
    shutil.copytree(MRS_PROJECT, project)
    expected = read(project, MRS_TRIGGERS)
    # The order of the tables is the triggers' as they were written
    order = [line.split("ON `")[1].split("`")[0]
             for line in expected.splitlines() if "AFTER INSERT ON" in line]
    with extensions.running("msmCoreExt.generateAuditLogTriggers", project, LSP):
        result = audit_extension.generate_audit_log_triggers(
            project, {"tables": order}, None, "150-40_audit_log_triggers.sql")
    assert result["warnings"] == []
    assert read(project, MRS_TRIGGERS) == expected
    # And every table the script creates but those that opt out is in it
    with extensions.running("msmCoreExt.generateAuditLogTriggers", project, LSP):
        result = audit_extension.generate_audit_log_triggers(project)
    assert sorted(result["tables"]) == sorted(order)


def test_the_bundled_extensions_are_registered():
    from mysqlsh.plugin_manager import registrar

    ids = ("msmCoreExt.generateAuditLogTriggers", "msmCoreExt.exportSchemaOverview",
           "msmCoreExt.colorFigures")
    entries = [e for e in registrar.get_registry() if e.fully_qualified_name in ids]
    if not entries or getattr(entries[0], "msm", None) is None:
        pytest.skip("a shell without @plugin_function(msm=...)")
    registered = extensions.extensions()
    assert [i for i in ids if i in registered] == list(ids)
    infos = {i: registered[i].info() for i in ids}
    assert json.dumps(infos)
    overview = {p["name"]: p for p in infos["msmCoreExt.exportSchemaOverview"]["parameters"]}
    assert overview["directory"]["required"] is True and overview["directory"]["input"] == "directory"
    assert overview["format"]["choices"] == ["markdown", "html"]
    assert infos["msmCoreExt.colorFigures"]["targets"] == ["diagram"]


# -----------------------------------------------------------------------------
# The schema overview extension and get_object_sql

OVERVIEW_TABLES = """-- -----------------------------------------------------
-- Table `customer`
-- The people who order.
-- -----------------------------------------------------
CREATE TABLE `customer` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `name` VARCHAR(100) NOT NULL COMMENT 'Shown | on <invoices>',
    PRIMARY KEY (`id`)
) COMMENT = 'Who orders';

CREATE TABLE `orders` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `customer_id` INT NOT NULL,
    PRIMARY KEY (`id`),
    CONSTRAINT `fk_orders_customer` FOREIGN KEY (`customer_id`) REFERENCES `customer` (`id`)
);"""

OVERVIEW_ROUTINES = """/* Counts the orders
   of a customer. */
DELIMITER %%
CREATE FUNCTION `order_count`(`customer` INT) RETURNS INT
BEGIN
    RETURN (SELECT COUNT(*) FROM `orders` WHERE `customer_id` = `customer`);
END%%

-- -----------------------------------------------------------------------------
-- PROCEDUREs
-- -----------------------------------------------------------------------------

DROP PROCEDURE IF EXISTS `no_op`%%
CREATE PROCEDURE `no_op`()
BEGIN
END%%

-- -----------------------------------------------------------------------------
-- CREATE PROCEDURE `add_order`
-- -----------------------------------------------------------------------------
-- Adds an order of a customer.

DROP PROCEDURE IF EXISTS `add_order`%%
CREATE PROCEDURE `add_order`(IN `customer` INT)
BEGIN
    INSERT INTO `orders` (`customer_id`) VALUES (`customer`);
END%%
DELIMITER ;
"""


def overview_project(tmp_path) -> str:
    path = make_project(tmp_path, OVERVIEW_TABLES)
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("150", "\n" + OVERVIEW_ROUTINES, dev_file)
    modeling.update_schema_definition(path, lsp_path=LSP)
    return path


def test_comment_text_drops_the_marks_and_rules():
    assert schema_overview.comment_text(
        "-- ----------\n-- Table `customer`\n-- The people.\n-- ----------") == (
        "Table `customer`\nThe people.")
    assert schema_overview.comment_text("/* Counts the orders\n   of a customer. */") == (
        "Counts the orders\nof a customer.")
    assert schema_overview.comment_text("") == ""


@needs_lsp
def test_get_object_sql_reads_the_statement_and_its_comment(tmp_path):
    path = overview_project(tmp_path)
    snapshot = extension_api.get_schema_snapshot(path, LSP)
    table = extension_api.get_object_sql(path, "table", "CUSTOMER", snapshot=snapshot)
    assert table["sql"].startswith("CREATE TABLE `customer` (")
    assert table["sql"].endswith("COMMENT = 'Who orders'")
    # The comment right above it, without msm's section banner and without
    # the banner naming the object with the rule above it
    assert table["comment"].splitlines()[0] == "-- The people who order."
    assert "MSM Section" not in table["comment"] and "####" not in table["comment"]
    assert "`customer`" not in table["comment"]
    assert table["file"] == os.path.join("development", os.path.basename(
        management.get_schema_development_file_path(path)))
    # A blank line ends the comment: orders has none
    assert extension_api.get_object_sql(path, "table", "orders", snapshot=snapshot)["comment"] == ""
    # The DELIMITER line between a routine and its comment is passed over
    function = extension_api.get_object_sql(path, "function", "order_count", snapshot=snapshot)
    assert function["sql"].startswith("CREATE FUNCTION `order_count`") and function["sql"].endswith("END")
    assert function["comment"] == "/* Counts the orders\n   of a customer. */"
    assert extension_api.get_object_sql(path, "procedure", "order_count", snapshot=snapshot) is None
    # The object's DROP ... IF EXISTS and a blank line are passed over, as
    # msm's placement does, and the banner naming it is left out
    procedure = extension_api.get_object_sql(path, "procedure", "add_order", snapshot=snapshot)
    assert procedure["comment"] == "-- Adds an order of a customer."
    # A box of rules a blank line apart heads the group: no comment of no_op
    assert extension_api.get_object_sql(path, "procedure", "no_op", snapshot=snapshot)["comment"] == ""
    with pytest.raises(ValueError, match="no kind of schema object"):
        extension_api.get_object_sql(path, "tables", "orders", snapshot=snapshot)


@needs_lsp
def test_the_schema_overview_is_exported_as_markdown_and_html(tmp_path):
    path = overview_project(tmp_path)
    with extensions.running("msmCoreExt.exportSchemaOverview", path, LSP) as run:
        result = schema_overview.export_schema_overview(path, "docs")
    target = os.path.join(path, "docs", "shop_overview.md")
    # The template's msm_schema_version view is one of the schema's objects
    assert result == {"message": f"The overview of 6 object(s) is in {target}.", "file": target}
    # The file is named in the run's answer; nothing of the project changed
    assert run.files == [target]
    markdown = read(target)
    assert markdown.startswith("# Schema shop\n")
    assert "- [Tables](#section-tables) (2)" in markdown
    assert "### Table `customer`" in markdown and "### Function `order_count`" in markdown
    # A comment line that only names the object is left out
    assert "Who orders" in markdown and "> The people who order.\n" in markdown
    assert "> Table `customer`" not in markdown
    assert "| name | VARCHAR(100) |  | NO |  | Shown \\| on <invoices> |" in markdown
    assert "| fk_orders_customer | customer_id | customer (id) |" in markdown
    assert "- **Parameters:** customer INT" in markdown and "- **Returns:** INT" in markdown
    assert "```sql\nCREATE FUNCTION `order_count`" in markdown

    # A selection, as HTML, into a folder given in full
    folder = str(tmp_path / "out")
    with extensions.running("msmCoreExt.exportSchemaOverview", path, LSP):
        result = schema_overview.export_schema_overview(
            path, folder, {"tables": ["customer"]}, "html", "schema")
    page = read(os.path.join(folder, "schema.html"))
    assert result["file"] == os.path.join(folder, "schema.html")
    assert page.startswith("<!DOCTYPE html>") and "order_count" not in page
    assert "Shown | on &lt;invoices&gt;" in page
    # The statements are collapsed, the icons inline, the page filterable
    assert '<details class="sql"><summary>SQL (development/' in page
    assert "<pre><code>CREATE TABLE `customer`" in page
    assert '.icon-table{background-image:url("data:image/svg+xml;base64,' in page
    assert 'id="filter"' in page and "showSql(true)" in page

    for objects, fmt, message in (
        ({"tables": ["nope"]}, "markdown", "The schema has no table nope."),
        (None, "pdf", "The format must be one of markdown, html"),
    ):
        with pytest.raises(ValueError, match=re.escape(message)):
            schema_overview.export_schema_overview(path, "docs", objects, fmt)


@needs_lsp
def test_msm_resolves_a_directory_parameter(registry, tmp_path):
    registry.append(registry_entry(schema_overview.export_schema_overview, "msmCoreExt.exportSchemaOverview", {
        "objects": {"kinds": list(schema_overview.KINDS)},
        "parameters": {"directory": {"input": "directory"}}}))
    path = make_project(tmp_path)
    with pytest.raises(ValueError, match="`directory` of the extension msmCoreExt.exportSchemaOverview must name a folder"):
        extensions.run_extension("msmCoreExt.exportSchemaOverview", path, options={"directory": " "})
    result = extensions.run_extension(
        "msmCoreExt.exportSchemaOverview", path, options={"directory": "out/docs"}, lsp_path=LSP)
    target = os.path.join(path, "out", "docs", "shop_overview.md")
    assert result["result"]["file"] == target and target in result["files"]
    # lastRun keeps the folder as it was given, for the wizard to show
    last = settings_entry(path, "msmCoreExt.exportSchemaOverview")["lastRun"]
    assert last["options"]["directory"] == "out/docs"


@needs_lsp
def test_the_selected_figures_are_coloured(tmp_path):
    path = make_project(tmp_path)
    modeling.create_diagram(path, "main", tables=["customer", "orders"], lsp_path=LSP)
    figures = {
        figure.get("table"): figure
        for figure in extension_api.get_diagram(path, "main")["document"]["figures"]
    }
    with extensions.running("msmCoreExt.colorFigures", path, LSP) as run:
        result = figure_colors.color_figures(
            path, {"name": "main", "figures": [figures["orders"]["id"]]}, "#00AA00")
    assert result["message"] == "1 figure(s) coloured #00AA00 on main."
    assert run.diagrams == ["main"]
    colors = {
        figure.get("table"): figure.get("color")
        for figure in extension_api.get_diagram(path, "main")["document"]["figures"]
    }
    assert colors["orders"] == "#00AA00" and colors["customer"] == figures["customer"].get("color")
    for diagram, color, message in (
        ({"name": "main", "figures": []}, "#00AA00", "Select the figures"),
        ({"name": "main", "figures": ["x"]}, "red", "#RRGGBB"),
    ):
        with pytest.raises(ValueError, match=re.escape(message)):
            figure_colors.color_figures(path, diagram, color)
