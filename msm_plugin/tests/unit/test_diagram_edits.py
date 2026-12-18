# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful,  but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""Tests for editing a stored diagram while another server may write the
project: lib/diagram_edits.py, the diagram hashes and base_hash, the
project write lock and the atomic writes."""

import os
import stat
import threading
import time

import pytest

from msm_plugin import modeling as msm_modeling
from msm_plugin.lib import diagram_edits, diagrams, modeling, project_changes, sections
from msm_plugin.tests.unit.test_diagrams import diagram, project  # noqa: F401 - fixture


def layered():
    """The Main diagram with customer on a layer at (100, 300); stored
    relative to it, the figure is at (120, 320) on the page."""
    document = diagram()
    document["layers"] = [{
        "id": "l-1", "name": "Core", "left": 100.0, "top": 300.0, "width": 400.0,
        "height": 300.0, "color": "#F0F1FE", "description": "", "figures": ["f-customer"],
    }]
    customer = document["figures"][0]
    customer.update(layer="l-1", left=20.0, top=20.0)
    return document


def edit(document, *edits):
    return diagram_edits.apply_edits(document, list(edits), "shop")


def by_id(document, figure_id):
    return next(figure for figure in document["figures"] if figure["id"] == figure_id)


# --- The ops ---------------------------------------------------------------------


def test_figures_move_by_page_coordinates_whatever_their_layer():
    document, changed = edit(layered(), {"op": "move_figures", "figures": ["customer", "orders"],
                                         "dx": 10, "dy": -5})
    layer, customer = document["layers"][0], by_id(document, "f-customer")
    # (130, 315) on the page; the layer grew up to keep its margin around it
    assert (customer["left"] + layer["left"], customer["top"] + layer["top"]) == (130, 315)
    assert layer["top"] == 315 - diagram_edits.LAYER_MARGIN
    assert (by_id(document, "f-orders")["left"], by_id(document, "f-orders")["top"]) == (230, 15)
    assert {"type": "figure", "id": "f-orders", "action": "changed"} in changed


def test_figures_moved_to_a_place_keep_their_arrangement():
    document, _ = edit(diagram(), {"op": "move_figures", "figures": ["orders", "customer"],
                                   "left": 500, "top": 600})
    assert (by_id(document, "f-customer")["left"], by_id(document, "f-customer")["top"]) == (500, 600)
    assert by_id(document, "f-orders")["left"] == 700


def test_a_figure_moved_off_its_layer_grows_the_layer():
    document, changed = edit(layered(), {"op": "move_figures", "figures": ["customer"],
                                         "left": 50, "top": 300})
    layer = document["layers"][0]
    assert (layer["left"], layer["top"]) == (30, 280)
    assert layer["width"] == 470 and layer["height"] == 320
    # Still at (50, 300) on the page, now relative to the grown layer
    figure = by_id(document, "f-customer")
    assert (figure["left"] + layer["left"], figure["top"] + layer["top"]) == (50, 300)
    assert {"type": "layer", "id": "l-1", "action": "changed"} in changed


def test_the_page_grows_and_never_shrinks():
    document, _ = edit(diagram(), {"op": "move_figures", "figures": ["orders"], "dx": 3000, "dy": 0})
    # Whole pages: 4 of 986.5 cover the figure's right edge and the margin
    page = diagrams.printable_size({})[0]
    assert document["width"] == pytest.approx(4 * page)
    assert document["width"] >= 20 + 200 + 3000 + 160 + 40
    document, _ = edit(diagram(), {"op": "move_figures", "figures": ["orders"], "dx": -100, "dy": 0})
    # 2000, stored between pages, is rounded up, never down
    assert document["width"] == pytest.approx(3 * page)


def test_a_resized_figure_is_sized_by_hand():
    document, _ = edit(diagram(), {"op": "resize_figure", "figure": "f-orders", "width": 300})
    figure = by_id(document, "f-orders")
    assert (figure["width"], figure["height"], figure["manualSizing"]) == (300, 100, True)


def test_set_figure_changes_only_what_it_may():
    document, _ = edit(diagram(), {"op": "set_figure", "figure": "orders", "color": "#FF0000",
                                   "expanded": False, "upright": True})
    figure = by_id(document, "f-orders")
    assert (figure["color"], figure["expanded"], figure["upright"]) == ("#FF0000", False, True)
    with pytest.raises(ValueError, match=r"Edit 1 \(set_figure\): text goes only with NoteFigure"):
        edit(diagram(), {"op": "set_figure", "figure": "orders", "text": "x"})
    with pytest.raises(ValueError, match="table does not go with it"):
        edit(diagram(), {"op": "set_figure", "figure": "orders", "table": "invoice"})


def test_a_toggled_section_sizes_the_figure_and_grows_its_layer():
    sized = []

    def size_figure(figure, options):
        sized.append(figure["id"])
        figure["height"] = 500.0

    document, _ = diagram_edits.apply_edits(layered(), [
        {"op": "set_figure", "figure": "customer", "color": "#00AA00"},
        {"op": "set_figure", "figure": "customer", "indicesExpanded": True},
    ], "shop", size_figure=size_figure)
    # Only the flag change sizes; the layer grows to cover the taller card
    assert sized == ["f-customer"]
    layer = document["layers"][0]
    assert layer["height"] == 20 + 500 + diagram_edits.LAYER_MARGIN
    assert document["height"] >= layer["top"] + layer["height"]


def test_set_diagram_changes_the_options_and_sizes_every_figure():
    sized = []

    def size_figure(figure, options):
        sized.append((figure["id"], options["showSectionNames"]))
        if figure["id"] == "f-customer":
            figure["height"] = 500.0

    document, changed = diagram_edits.apply_edits(layered(), [
        {"op": "set_diagram", "showIndexes": False},  # as it was: nothing to size
        {"op": "set_diagram", "showSectionNames": False},
    ], "shop", size_figure=size_figure)
    assert (document["showIndexes"], document["showSectionNames"]) == (False, False)
    assert sized == [("f-customer", False), ("f-orders", False)]
    # The diagram changed, and the figure whose size did; its layer grew
    assert {"type": "diagram", "id": "Main", "action": "changed"} in changed
    assert {"type": "figure", "id": "f-customer", "action": "changed"} in changed
    assert {"type": "figure", "id": "f-orders", "action": "changed"} not in changed
    assert document["layers"][0]["height"] == 20 + 500 + diagram_edits.LAYER_MARGIN
    with pytest.raises(ValueError, match="showIndexes has to be a boolean"):
        edit(diagram(), {"op": "set_diagram", "showIndexes": 1})
    with pytest.raises(ValueError, match="give at least one of"):
        edit(diagram(), {"op": "set_diagram"})


def test_set_diagram_sets_the_pages_and_the_description():
    a4 = diagrams.printable_size({})
    document, changed = edit(diagram(), {"op": "set_diagram", "pages": {"horizontal": 1, "vertical": 1},
                                         "description": "The shop"})
    assert (document["width"], document["height"]) == pytest.approx(a4)
    assert document["description"] == "The shop"
    assert changed == [{"type": "diagram", "id": "Main", "action": "changed"}]
    document, _ = edit(document, {"op": "set_diagram", "description": "", "pages": {"horizontal": 3}})
    assert "description" not in document
    assert diagrams.page_count(document) == (3, 1)
    # Other paper keeps the number of pages
    document, _ = edit(document, {"op": "set_diagram", "pageSettings": {"orientation": "landscape"}})
    assert document["pageSettings"] == {"orientation": "landscape"}
    assert diagrams.page_count(document) == (3, 1)
    assert document["width"] == pytest.approx(3 * 1421.5)
    # Too few pages for the figures: the message names the fewest
    far = diagram()
    far["figures"][1]["left"] = 1500.0
    with pytest.raises(ValueError, match="1 x 1 pages would cut figures off: they need at least "
                                         "2 across and 1 down"):
        edit(far, {"op": "set_diagram", "pages": {"horizontal": 1, "vertical": 1}})
    # A size stored before pages, 1.4 across: the count left out covers it
    far["width"] = 1.4 * diagrams.printable_size({})[0]
    document, _ = edit(far, {"op": "set_diagram", "pages": {"vertical": 2}})
    assert diagrams.page_count(document) == (2, 2)
    with pytest.raises(ValueError, match="paper has to be one of"):
        edit(diagram(), {"op": "set_diagram", "pageSettings": {"paper": ["A4"]}})
    # Stored settings msm would refuse count as the default ones
    stored = diagram()
    stored["pageSettings"] = {"paper": "B5", "scale": 0}
    document, _ = edit(stored, {"op": "set_diagram", "description": "x"})
    assert diagrams.printable_size(document) == diagrams.printable_size({})
    for margin in (float("nan"), float("inf")):
        with pytest.raises(ValueError, match="marginLeft"):
            edit(diagram(), {"op": "set_diagram", "pageSettings": {"marginLeft": margin}})
    for pages in ({"horizontal": 0}, {"vertical": 1.5}, {"horizontal": True}, {"across": 2}, {}):
        with pytest.raises(ValueError, match="pages"):
            edit(diagram(), {"op": "set_diagram", "pages": pages})
    with pytest.raises(ValueError, match="paper has to be one of"):
        edit(diagram(), {"op": "set_diagram", "pageSettings": {"paper": "B5"}})


def test_a_moved_figure_grows_the_page_a_page_at_a_time():
    document, _ = edit(diagram(), {"op": "set_diagram", "pages": {"horizontal": 1, "vertical": 1}})
    document, _ = edit(document, {"op": "move_figures", "figures": ["orders"], "left": 950, "top": 20})
    assert diagrams.page_count(document) == (2, 1)
    assert document["width"] == pytest.approx(2 * diagrams.printable_size({})[0])


def test_removed_figures_take_their_connections_and_layer_places_along():
    document, changed = edit(layered(), {"op": "remove_figures", "figures": ["customer"]})
    assert [figure["id"] for figure in document["figures"]] == ["f-orders"]
    assert document["connections"] == [] and document["layers"][0]["figures"] == []
    assert {"type": "connection", "id": "c-1", "action": "removed"} in changed
    assert {"type": "figure", "id": "f-customer", "action": "removed"} in changed


def test_a_note_is_added_and_named_in_changed():
    document, changed = edit(diagram(), {"op": "add_note", "text": "Orders flow", "left": 40,
                                         "top": 400})
    note = document["figures"][-1]
    assert (note["type"], note["text"], note["width"]) == ("NoteFigure", "Orders flow", 200)
    assert changed == [{"type": "figure", "id": note["id"], "action": "added"}]


def test_a_layer_is_made_around_its_figures():
    document, changed = edit(diagram(), {"op": "add_layer", "name": "Sales",
                                         "figures": ["customer", "orders"]})
    layer = document["layers"][0]
    m = diagram_edits.LAYER_MARGIN
    assert (layer["left"], layer["top"]) == (20 - m, 20 - m)
    assert (layer["width"], layer["height"]) == (360 + 2 * m, 100 + 2 * m)
    assert layer["figures"] == ["f-customer", "f-orders"]
    assert by_id(document, "f-customer")["layer"] == layer["id"]
    assert (by_id(document, "f-customer")["left"], by_id(document, "f-customer")["top"]) == (m, m)
    assert changed[0] == {"type": "layer", "id": layer["id"], "action": "added"}


@pytest.mark.parametrize("op, message", [
    ({"op": "add_layer", "name": "Empty"}, "give the layer's figures"),
    ({"op": "add_layer", "name": "Core", "figures": ["orders"]}, "has a layer `Core` already"),
    ({"op": "add_layer", "name": "Half", "left": 0, "top": 0}, "together, or none"),
])
def test_a_layer_is_refused(op, message):
    with pytest.raises(ValueError, match=message):
        edit(layered(), op)


def test_a_moved_layer_takes_its_figures_along():
    document, changed = edit(layered(), {"op": "move_layer", "layer": "core", "dx": 50, "dy": 0})
    assert document["layers"][0]["left"] == 150
    assert by_id(document, "f-customer")["left"] == 20  # relative: moved with it
    assert {"type": "figure", "id": "f-customer", "action": "changed"} in changed


def test_set_layer_keeps_its_figures_where_they_are_on_the_page():
    document, _ = edit(layered(), {"op": "set_layer", "layer": "l-1", "left": 0, "name": "Base"})
    layer = document["layers"][0]
    assert (layer["name"], layer["left"]) == ("Base", 0)
    assert by_id(document, "f-customer")["left"] == 120


def test_a_removed_layer_leaves_its_figures_on_the_page():
    document, _ = edit(layered(), {"op": "remove_layer", "layer": "Core"})
    figure = by_id(document, "f-customer")
    assert document["layers"] == [] and "layer" not in figure
    assert (figure["left"], figure["top"]) == (120, 320)


def test_figures_put_on_and_taken_off_a_layer_stay_where_they_are():
    document, _ = edit(layered(), {"op": "put_on_layer", "figures": ["orders"], "layer": "Core"})
    layer, figure = document["layers"][0], by_id(document, "f-orders")
    assert figure["layer"] == "l-1" and layer["figures"] == ["f-customer", "f-orders"]
    assert (figure["left"] + layer["left"], figure["top"] + layer["top"]) == (220, 20)
    # The layer grew to cover it
    assert layer["top"] == 20 - diagram_edits.LAYER_MARGIN

    document, _ = edit(document, {"op": "put_on_layer", "figures": ["orders"], "layer": None})
    figure = by_id(document, "f-orders")
    assert "layer" not in figure and (figure["left"], figure["top"]) == (220, 20)
    assert document["layers"][0]["figures"] == ["f-customer"]


def test_a_connection_is_set_by_its_foreign_key():
    document, changed = edit(diagram(), {"op": "set_connection", "table": "Orders",
                                         "foreignKey": "fk_orders_customer", "visible": False,
                                         "caption": "places"})
    assert document["connections"][0]["visible"] is False
    assert changed == [{"type": "connection", "id": "c-1", "action": "changed"}]
    with pytest.raises(ValueError, match="action layout adds"):
        edit(diagram(), {"op": "set_connection", "table": "orders",
                         "foreignKey": "fk_orders_reviewer", "visible": True})


def test_an_ambiguous_figure_is_refused_naming_the_ids():
    document = diagram()
    document["figures"].append({**document["figures"][0], "id": "f-customer-2"})
    with pytest.raises(ValueError, match="`f-customer`, `f-customer-2`"):
        edit(document, {"op": "remove_figures", "figures": ["customer"]})
    edited, _ = edit(document, {"op": "remove_figures", "figures": ["f-customer-2"]})
    assert len(edited["figures"]) == 2


def test_edits_apply_all_or_nothing():
    document = diagram()
    with pytest.raises(ValueError, match=r"Edit 2 \(move_figures\): the diagram has no figure"):
        edit(document, {"op": "move_figures", "figures": ["orders"], "dx": 5, "dy": 0},
             {"op": "move_figures", "figures": ["nope"], "dx": 5, "dy": 0})
    assert document == diagram()


def test_an_unplaced_figure_cannot_be_moved():
    document = diagram()
    del document["figures"][0]["left"]
    with pytest.raises(ValueError, match="no position yet; lay it out first"):
        edit(document, {"op": "move_figures", "figures": ["customer"], "dx": 1, "dy": 1})


# --- Hashes and base_hash, in a project -------------------------------------------


def test_the_hash_leaves_pictures_out_and_follows_everything_else():
    document = diagram()
    document["figures"].append({"id": "i", "type": "ImageFigure", "name": "logo",
                                "image": "data:image/png;base64,AAAA"})
    elided = diagrams.elide_images(document)
    assert diagrams.diagram_hash(document) != diagrams.diagram_hash({**document, "width": 1.0})
    assert diagrams.diagram_hash(document) == diagrams.diagram_hash(
        {**document, "figures": [dict(f) for f in document["figures"]]}
    )
    assert "image" not in elided["figures"][-1]


def test_every_reader_gets_the_same_hash(project):
    modeling.set_diagram(project, diagram())
    stored = diagrams.diagram_hash(diagram())
    listing = modeling.list_diagrams(project)
    assert listing["diagrams"][0]["hash"] == stored
    rows = modeling.get_diagram_rows(project, "Main")
    assert rows[-1]["hash"] == stored == modeling.diagram_hash(project, "Main")


def test_a_set_against_another_version_is_refused(project):
    modeling.set_diagram(project, diagram())
    base = modeling.diagram_hash(project, "Main")
    modeling.set_diagram(project, {**diagram(), "width": 10.0}, base)
    with pytest.raises(diagrams.StaleDiagramError) as error:
        modeling.set_diagram(project, {**diagram(), "width": 20.0}, base)
    assert str(error.value).startswith(
        "The diagram `Main` changed since the version the change was made against"
    )
    with pytest.raises(diagrams.StaleDiagramError, match="does not exist, so no base_hash"):
        modeling.set_diagram(project, diagram("Other"), base)


def test_the_action_answers_with_the_hash_of_what_it_wrote(project):
    result = msm_modeling.edit_schema_diagram("set", document=diagram(), schema_project_path=project)
    assert result["hash"] == diagrams.diagram_hash(diagram())
    result = msm_modeling.edit_schema_diagram(
        "edit", "Main", edits=[{"op": "add_note", "text": "hi", "left": 0, "top": 500}],
        base_hash=result["hash"], schema_project_path=project,
    )
    assert result["files"] and result["changed"][0]["action"] == "added"
    assert result["hash"] == modeling.diagram_hash(project, "Main")
    stored = modeling.get_diagram_rows(project, "Main")[-1]["document"]
    assert stored["figures"][-1]["text"] == "hi"

    with pytest.raises(diagrams.StaleDiagramError):
        msm_modeling.edit_schema_diagram(
            "edit", "Main", edits=[{"op": "remove_figures", "figures": ["orders"]}],
            base_hash=diagrams.diagram_hash(diagram()), schema_project_path=project,
        )
    renamed = msm_modeling.edit_schema_diagram("rename", "Main", new_name="Sales",
                                               schema_project_path=project)
    assert renamed["hash"] == modeling.diagram_hash(project, "Sales")
    assert "hash" not in msm_modeling.edit_schema_diagram("remove", "Sales",
                                                         schema_project_path=project)


# --- The lock and the writes ------------------------------------------------------


def test_a_second_writer_waits_for_the_project_lock(project):
    entered = threading.Event()
    order = []

    def hold():
        with project_changes.project_lock(project):
            entered.set()
            time.sleep(0.3)
            order.append("first")

    thread = threading.Thread(target=hold)
    thread.start()
    entered.wait()
    modeling.set_diagram(project, diagram())  # @changes_project: waits for it
    order.append("second")
    thread.join()
    assert order == ["first", "second"]


def test_the_lock_is_held_once_inside_itself(project):
    with project_changes.project_lock(project):
        with project_changes.project_lock(project):
            modeling.set_diagram(project, diagram())
    assert not any(name.endswith(".lock") for name in os.listdir(project))


def test_files_are_replaced_whole_keeping_their_permissions(tmp_path):
    path = tmp_path / "development" / "x.sql"
    sections.write_text(str(path), "one")
    os.chmod(path, 0o640)
    before = os.stat(path).st_ino
    sections.write_text(str(path), "two")
    assert path.read_text() == "two" and os.stat(path).st_ino != before
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o640
    assert os.listdir(path.parent) == ["x.sql"]


@pytest.mark.parametrize("op", [
    {"op": "move_layer", "layer": "Core", "dx": None, "dy": 5},
    {"op": "add_note", "text": "x", "left": None, "top": 0},
])
def test_a_required_number_may_not_be_null(op):
    with pytest.raises(ValueError, match=r"Edit 1 \(\w+\): \w+ has to be a number"):
        edit(layered(), op)


def test_a_linked_file_stays_a_link(tmp_path):
    target, link = tmp_path / "shared.sql", tmp_path / "linked.sql"
    target.write_text("one")
    link.symlink_to(target)
    sections.write_text(str(link), "two")
    assert link.is_symlink() and target.read_text() == "two"


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX permissions")
def test_a_lock_folder_others_may_write_to_is_refused(project, tmp_path, monkeypatch):
    monkeypatch.setattr(project_changes.tempfile, "gettempdir", lambda: str(tmp_path))
    folder = tmp_path / f"mariadb-shell-msm-locks-{os.getuid()}"
    folder.mkdir()
    folder.chmod(0o777)
    with pytest.raises(PermissionError, match="not a folder only this user can write to"):
        modeling.set_diagram(project, diagram())
