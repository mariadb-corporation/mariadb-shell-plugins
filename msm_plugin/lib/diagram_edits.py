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

"""Edits of a stored diagram: msm.edit_schema_diagram's action edit.

A list of edits ({op, ...}) is applied to a copy of an msm-diagram/1
document, all or nothing: the first edit refused refuses them all, naming
it. The format alone, no files: modeling.edit_diagram reads and writes.

Figures are named by the object they show (a table, view or sequence,
`schema.name` for one of another schema; a REST object by its restObject path; a note, an image or a group figure by
its name), case-insensitively, or by id; a name more than one figure has is
refused. Layers are named by name or id the same way.

Coordinates given and returned are those of the page. A figure on a layer
stores left and top relative to the layer; msm converts, and keeps the
figure's `layer` and the layer's `figures` in step. A layer that figures
are put on grows to cover them, with a margin, and never shrinks; so does
the page (the document's width and height).
"""

import copy
from typing import Callable, Optional

from msm_plugin.lib import diagrams, layout

# The space a layer keeps around the figures it is made for or grows to cover
LAYER_MARGIN = 20
# A new note's size where the edit leaves it open
NOTE_SIZE = (200.0, 100.0)

# The members set_figure changes, with the type each takes: on any figure...
_FIGURE_MEMBERS = {
    "color": str,
    "upright": bool,
    "depth": float,
    **{flag: bool for flag in diagrams.SECTION_FLAGS},
}
# ...and only on these types
_TYPE_MEMBERS = {
    "name": (str, (diagrams.ROUTINE_GROUP_FIGURE, diagrams.EVENT_GROUP_FIGURE,
                   diagrams.NOTE_FIGURE, diagrams.IMAGE_FIGURE)),
    "text": (str, (diagrams.NOTE_FIGURE,)),
}
_CONNECTION_MEMBERS = {
    "visible": bool,
    "caption": str,
    "middleSegmentOffset": float,
    "drawSplit": bool,
}

# Each op: the members it needs, and those it may have besides; an op in
# _NEEDS_ONE_MORE needs at least one of the latter
_OPS = {
    "move_figures": ({"figures"}, {"dx", "dy", "left", "top"}),
    "resize_figure": ({"figure"}, {"width", "height"}),
    "set_figure": ({"figure"}, set(_FIGURE_MEMBERS) | set(_TYPE_MEMBERS)),
    "remove_figures": ({"figures"}, set()),
    "add_note": ({"text", "left", "top"}, {"width", "height", "color"}),
    "add_layer": ({"name"}, {"color", "figures", "left", "top", "width", "height"}),
    "set_layer": ({"layer"}, {"name", "color", "left", "top", "width", "height"}),
    "move_layer": ({"layer", "dx", "dy"}, set()),
    "remove_layer": ({"layer"}, set()),
    "put_on_layer": ({"figures", "layer"}, set()),
    "set_connection": ({"table", "foreignKey"}, set(_CONNECTION_MEMBERS)),
    "set_diagram": (set(), set(diagrams.DIAGRAM_OPTIONS) | {"pageSettings", "pages", "description"}),
}
_NEEDS_ONE_MORE = {"resize_figure", "set_figure", "set_layer", "set_connection", "set_diagram"}


class EditError(ValueError):
    """An edit that cannot be applied; the message names it. reason is
    what is wrong, without the edit's number and op apply_edits puts first."""

    def __init__(self, message: str, reason: Optional[str] = None):
        super().__init__(message)
        self.reason = message if reason is None else reason


def apply_edits(document: dict, edits, schema_name: Optional[str],
                size_figure: Optional[Callable[[dict, dict], None]] = None) -> tuple:
    """Applies edits to a copy of a diagram document.

    Args:
        document: The stored msm-diagram/1 document; not changed.
        edits: The edits, a list of {op, ...}.
        schema_name: The project's schema: a figure whose `schema` names
            it shows one of its objects (diagrams.figure_schema).
        size_figure: Gives a figure the height its card needs on a diagram
            with the options given (diagrams.diagram_options), keeping one
            sized by hand: set_figure calls it when the edit changes one of
            diagrams.SECTION_FLAGS, set_diagram for every figure when the
            edit changes an option.

    Returns:
        (the new document, changed): changed lists {type: figure, layer,
        connection or diagram, id, action: added, changed or removed}, in
        the order
        first touched; a figure's page position that moved with its layer
        counts as changed.

    Raises:
        EditError: For the first edit refused, by its number (from 1) and op.
    """
    if not isinstance(edits, list) or not edits:
        raise EditError("edits has to be a list of at least one edit, each {op, ...}.")
    diagram = _Diagram(copy.deepcopy(document), schema_name, size_figure)
    for number, edit in enumerate(edits, 1):
        op = edit.get("op") if isinstance(edit, dict) else None
        try:
            if op not in _OPS:
                raise EditError(f"op has to be one of {', '.join(_OPS)}.")
            needs, may = _OPS[op]
            missing = sorted(needs - set(edit))
            if missing:
                raise EditError(f"it needs {', '.join(missing)}.")
            extra = sorted(set(edit) - needs - may - {"op"})
            if extra:
                raise EditError(
                    f"{', '.join(extra)} does not go with it; it takes "
                    f"{', '.join(sorted(needs | may))}."
                )
            if op in _NEEDS_ONE_MORE and not may & set(edit):
                raise EditError(f"give at least one of {', '.join(sorted(may))}.")
            getattr(diagram, op)(edit)
        except EditError as e:
            raise EditError(f"Edit {number} ({op or 'no op'}): {e}", e.reason) from None
    diagram.grow_page()
    return diagram.document, diagram.changes()


def _number(edit: dict, key: str, positive: bool = False,
            required: bool = False) -> Optional[float]:
    """An edit's number, or None where it has none (refused where required)."""
    value = edit.get(key)
    if value is None:
        if required:
            raise EditError(f"{key} has to be a number.")
        return None
    number = _typed(key, value, float)
    if positive and number <= 0:
        raise EditError(f"{key} has to be a positive number.")
    return number


def _typed(key: str, value, kind):
    if kind is float:
        if not diagrams.is_number(value):
            raise EditError(f"{key} has to be a number.")
        return float(value)
    if not isinstance(value, kind):
        raise EditError(f"{key} has to be a {'string' if kind is str else 'boolean'}.")
    return value


def _names(edit: dict, key: str) -> list:
    value = edit[key]
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise EditError(f"{key} has to be a list of figure names or ids.")
    return value


class _Diagram:
    """A diagram document being edited, with its figures and layers by id."""

    def __init__(self, document: dict, schema_name: Optional[str],
                 size_figure: Optional[Callable[[dict, dict], None]] = None):
        self.document = document
        self.schema_name = schema_name
        self.size_figure = size_figure
        document.setdefault("layers", [])
        document.setdefault("figures", [])
        document.setdefault("connections", [])
        self._changed = {}
        self._taken = {
            item.get("id")
            for member in ("layers", "figures", "connections")
            for item in document[member]
        }

    # --- What changed --------------------------------------------------------

    def _mark(self, kind: str, item_id: str, action: str) -> None:
        key = (kind, item_id)
        before = self._changed.get(key)
        if before == "added":
            if action == "removed":
                del self._changed[key]
            return
        self._changed[key] = action

    def changes(self) -> list:
        return [
            {"type": kind, "id": item_id, "action": action}
            for (kind, item_id), action in self._changed.items()
        ]

    # --- Finding figures and layers -----------------------------------------

    def label(self, figure: dict) -> str:
        """The name a figure is found by: its REST object's path, or
        diagrams.figure_label (`schema.name` for one of another schema)."""
        if diagrams.figure_type(figure) == diagrams.REST_OBJECT_FIGURE:
            return figure.get("restObject") or figure.get("name") or ""
        return diagrams.figure_label(figure, self.schema_name)

    @property
    def figures(self) -> list:
        return self.document["figures"]

    @property
    def layers(self) -> list:
        return self.document["layers"]

    def figure(self, ref) -> dict:
        return _find(self.figures, ref, self.label, "figure",
                     "its object's name, its own name or its id")

    def figure_list(self, edit: dict, key: str = "figures") -> list:
        found = {}
        for ref in _names(edit, key):
            figure = self.figure(ref)
            found.setdefault(id(figure), figure)
        return list(found.values())

    def layer(self, ref) -> dict:
        return _find(self.layers, ref, lambda layer: layer.get("name") or "", "layer",
                     "its name or its id")

    def layer_name(self, edit: dict, keep: Optional[dict] = None) -> str:
        """An edit's name for a layer: not empty, nor another layer's."""
        name = _typed("name", edit["name"], str).strip()
        if not name:
            raise EditError("a layer needs a name.")
        if any(other is not keep and (other.get("name") or "").lower() == name.lower()
               for other in self.layers):
            raise EditError(f"the diagram has a layer `{name}` already.")
        return name

    def layer_of(self, figure: dict) -> Optional[dict]:
        layer_id = figure.get("layer")
        if layer_id is not None:
            return next((layer for layer in self.layers if layer.get("id") == layer_id), None)
        return next((layer for layer in self.layers
                     if figure.get("id") in (layer.get("figures") or [])), None)

    def members(self, layer: dict) -> list:
        return [figure for figure in self.figures if self.layer_of(figure) is layer]

    # --- Coordinates ----------------------------------------------------------

    def page_position(self, figure: dict) -> tuple:
        left, top = figure.get("left"), figure.get("top")
        if not (diagrams.is_number(left) and diagrams.is_number(top)):
            raise EditError(
                f"the figure `{self.label(figure) or figure.get('id')}` has no position "
                "yet; lay it out first (action layout)."
            )
        layer = self.layer_of(figure)
        offset = _layer_origin(layer)
        return left + offset[0], top + offset[1]

    def place(self, figure: dict, left: float, top: float) -> None:
        """Puts a figure at a page position, stored relative to its layer."""
        offset = _layer_origin(self.layer_of(figure))
        figure["left"], figure["top"] = float(left - offset[0]), float(top - offset[1])
        self._mark("figure", figure.get("id"), "changed")

    def box(self, figure: dict) -> tuple:
        left, top = self.page_position(figure)
        width, height = diagrams.footprint(figure)
        return left, top, left + width, top + height

    def _set_layer_rect(self, layer: dict, left, top, width, height) -> None:
        """Changes a layer's rectangle; its figures keep their page positions."""
        members = [(figure, self.page_position(figure)) for figure in self.members(layer)
                   if _placed(figure)]
        layer.update(left=float(left), top=float(top), width=float(width), height=float(height))
        for figure, (page_left, page_top) in members:
            before = (figure["left"], figure["top"])
            figure["left"], figure["top"] = float(page_left - left), float(page_top - top)
            if (figure["left"], figure["top"]) != before:
                self._mark("figure", figure.get("id"), "changed")
        self._mark("layer", layer.get("id"), "changed")

    def _cover(self, layer: dict) -> None:
        """Grows a layer to cover its figures with a margin; never shrinks it."""
        boxes = [self.box(figure) for figure in self.members(layer) if _placed(figure)]
        if not boxes:
            return
        left, top = _layer_origin(layer)
        right = left + _size(layer.get("width"))
        bottom = top + _size(layer.get("height"))
        new_left = min(left, min(box[0] for box in boxes) - LAYER_MARGIN)
        new_top = min(top, min(box[1] for box in boxes) - LAYER_MARGIN)
        new_right = max(right, max(box[2] for box in boxes) + LAYER_MARGIN)
        new_bottom = max(bottom, max(box[3] for box in boxes) + LAYER_MARGIN)
        if (new_left, new_top, new_right, new_bottom) != (left, top, right, bottom):
            self._set_layer_rect(layer, new_left, new_top, new_right - new_left,
                                 new_bottom - new_top)

    def _move_to_layer(self, figure: dict, layer: Optional[dict]) -> None:
        """Takes a figure off its layer onto another, or none, keeping its
        page position."""
        position = self.page_position(figure)
        for each in self.layers:
            if figure.get("id") in (each.get("figures") or []):
                each["figures"] = [f for f in each["figures"] if f != figure.get("id")]
                if each is not layer:
                    self._mark("layer", each.get("id"), "changed")
        if layer is None:
            figure.pop("layer", None)
        else:
            figure["layer"] = layer.get("id")
            layer.setdefault("figures", []).append(figure.get("id"))
            self._mark("layer", layer.get("id"), "changed")
        self.place(figure, *position)

    def boxes(self) -> list:
        """What the page has to cover: the placed figures and the layers."""
        boxes = [self.box(figure) for figure in self.figures if _placed(figure)]
        return boxes + [box for box in map(diagrams.layer_box, self.layers) if box]

    def grow_page(self) -> None:
        if self._changed:
            diagrams.grow_page(self.document, self.boxes(), layout.MARGIN)

    # --- The ops ----------------------------------------------------------------

    def move_figures(self, edit: dict) -> None:
        figures = self.figure_list(edit)
        dx, dy = _number(edit, "dx"), _number(edit, "dy")
        left, top = _number(edit, "left"), _number(edit, "top")
        by, to = (dx, dy) != (None, None), (left, top) != (None, None)
        if by == to or (by and None in (dx, dy)) or (to and None in (left, top)):
            raise EditError("give dx and dy, or left and top.")
        positions = [self.page_position(figure) for figure in figures]
        if to:
            # The figures keep their arrangement; its top left corner goes there
            dx = left - min(position[0] for position in positions)
            dy = top - min(position[1] for position in positions)
        for figure, (page_left, page_top) in zip(figures, positions):
            self.place(figure, page_left + dx, page_top + dy)
        for layer in {id(layer): layer for layer in map(self.layer_of, figures) if layer}.values():
            self._cover(layer)

    def resize_figure(self, edit: dict) -> None:
        figure = self.figure(edit["figure"])
        width, height = _number(edit, "width", True), _number(edit, "height", True)
        if width is not None:
            figure["width"] = width
        if height is not None:
            figure["height"] = height
        figure["manualSizing"] = True
        self._resized(figure)

    def set_figure(self, edit: dict) -> None:
        figure = self.figure(edit["figure"])
        changes = {key: value for key, value in edit.items() if key not in ("op", "figure")}
        kind = diagrams.figure_type(figure)
        flags_before = _section_flags(figure)
        for key, value in changes.items():
            if key in _TYPE_MEMBERS:
                value_kind, types = _TYPE_MEMBERS[key]
                if kind not in types:
                    raise EditError(f"{key} goes only with {', '.join(types)}, not {kind}.")
            else:
                value_kind = _FIGURE_MEMBERS[key]
            figure[key] = _typed(key, value, value_kind)
        self._mark("figure", figure.get("id"), "changed")
        # A figure opened, closed or a section of it toggled gets the height
        # its card now needs (the hook keeps a height sized by hand)
        if _section_flags(figure) != flags_before and self._resize(
                figure, diagrams.diagram_options(self.document)):
            self._resized(figure)

    def set_diagram(self, edit: dict) -> None:
        document = self.document
        if "description" in edit:
            description = _typed("description", edit["description"], str)
            if description:
                document["description"] = description
            else:
                document.pop("description", None)
        if "pageSettings" in edit:
            settings = edit["pageSettings"]
            try:
                diagrams.check_page_settings(settings)
            except ValueError as e:
                raise EditError(str(e)) from None
            # As many pages as before, of the new size; grow_page adds any
            # the figures need
            pages = diagrams.page_count(document)
            document["pageSettings"] = copy.deepcopy(settings)
            diagrams.set_page_count(document, *pages)
        self._mark("diagram", document.get("name"), "changed")
        self._set_options(edit)
        if "pages" in edit:
            pages = _page_count(edit["pages"], diagrams.pages_covered(document))
            needed = diagrams.pages_needed(document, self.boxes(), layout.MARGIN)
            if pages[0] < needed[0] or pages[1] < needed[1]:
                raise EditError(
                    f"{pages[0]} x {pages[1]} pages would cut figures off: they need at least "
                    f"{needed[0]} across and {needed[1]} down."
                )
            diagrams.set_page_count(document, *pages)

    def _set_options(self, edit: dict) -> None:
        """Sets the diagram options the edit gives and sizes every figure for
        them where they changed."""
        before = diagrams.diagram_options(self.document)
        for option in diagrams.DIAGRAM_OPTIONS:
            if option in edit:
                self.document[option] = _typed(option, edit[option], bool)
        options = diagrams.diagram_options(self.document)
        if options == before:
            return
        resized = [figure for figure in self.figures if self._resize(figure, options)]
        for figure in resized:
            self._mark("figure", figure.get("id"), "changed")
        # Each layer covers its grown figures once
        layers = {}
        for figure in resized:
            layer = self.layer_of(figure)
            if layer is not None and _placed(figure):
                layers[id(layer)] = layer
        for layer in layers.values():
            self._cover(layer)

    def _resize(self, figure: dict, options: dict) -> bool:
        """Sizes a figure for what its card shows on a diagram with these
        options (size_figure); whether its size changed."""
        if self.size_figure is None:
            return False
        size = (figure.get("width"), figure.get("height"))
        self.size_figure(figure, options)
        return (figure.get("width"), figure.get("height")) != size

    def _resized(self, figure: dict) -> None:
        """Marks a figure whose size changed and covers it with its layer."""
        self._mark("figure", figure.get("id"), "changed")
        layer = self.layer_of(figure)
        if layer is not None and _placed(figure):
            self._cover(layer)

    def remove_figures(self, edit: dict) -> None:
        figures = self.figure_list(edit)
        gone = {figure.get("id") for figure in figures}
        self.document["figures"] = [f for f in self.figures if f.get("id") not in gone]
        for layer in self.layers:
            kept = [f for f in layer.get("figures") or [] if f not in gone]
            if kept != (layer.get("figures") or []):
                layer["figures"] = kept
                self._mark("layer", layer.get("id"), "changed")
        kept = []
        for connection in self.document["connections"]:
            if connection.get("startFigure") in gone or connection.get("endFigure") in gone:
                self._mark("connection", connection.get("id"), "removed")
            else:
                kept.append(connection)
        self.document["connections"] = kept
        for figure_id in gone:
            self._mark("figure", figure_id, "removed")

    def add_note(self, edit: dict) -> None:
        text = _typed("text", edit["text"], str)
        left = _number(edit, "left", required=True)
        top = _number(edit, "top", required=True)
        width = _number(edit, "width", True) or NOTE_SIZE[0]
        height = _number(edit, "height", True) or NOTE_SIZE[1]
        color = _typed("color", edit.get("color", diagrams.NOTE_FIGURE_COLOR), str)
        figure = {
            "id": diagrams.new_id(self._taken), "type": diagrams.NOTE_FIGURE, "name": "",
            "left": left, "top": top, "width": width, "height": height,
            "color": color, "manualSizing": True, "text": text,
        }
        self.figures.append(figure)
        self._mark("figure", figure["id"], "added")

    def add_layer(self, edit: dict) -> None:
        name = self.layer_name(edit)
        rect = [_number(edit, key, key in ("width", "height"))
                for key in ("left", "top", "width", "height")]
        figures = self.figure_list(edit) if "figures" in edit else []
        if any(value is not None for value in rect) and None in rect:
            raise EditError("give left, top, width and height together, or none of them.")
        if rect[0] is None:
            if not figures:
                raise EditError(
                    "give the layer's figures, its left, top, width and height, or both."
                )
            # Empty at the figures' top left corner: covering them grows it
            boxes = [self.box(figure) for figure in figures]
            rect = [min(box[0] for box in boxes) - LAYER_MARGIN,
                    min(box[1] for box in boxes) - LAYER_MARGIN, 0.0, 0.0]
        layer = {
            "id": diagrams.new_id(self._taken), "name": name,
            **{key: float(value) for key, value in zip(("left", "top", "width", "height"), rect)},
            "color": _typed("color", edit.get("color", diagrams.LAYER_COLOR), str),
            "description": "", "figures": [],
        }
        self.layers.append(layer)
        self._mark("layer", layer["id"], "added")
        for figure in figures:
            self._move_to_layer(figure, layer)
        self._cover(layer)

    def set_layer(self, edit: dict) -> None:
        layer = self.layer(edit["layer"])
        if "name" in edit:
            layer["name"] = self.layer_name(edit, keep=layer)
        if "color" in edit:
            layer["color"] = _typed("color", edit["color"], str)
        rect = {key: _number(edit, key, key in ("width", "height"))
                for key in ("left", "top", "width", "height")}
        if any(value is not None for value in rect.values()):
            current = dict(zip(("left", "top"), _layer_origin(layer)),
                           width=_size(layer.get("width")), height=_size(layer.get("height")))
            self._set_layer_rect(layer, **{
                key: current[key] if value is None else value for key, value in rect.items()
            })
        self._mark("layer", layer.get("id"), "changed")

    def move_layer(self, edit: dict) -> None:
        layer = self.layer(edit["layer"])
        dx, dy = _number(edit, "dx", required=True), _number(edit, "dy", required=True)
        left, top = _layer_origin(layer)
        layer["left"], layer["top"] = float(left + dx), float(top + dy)
        self._mark("layer", layer.get("id"), "changed")
        # Stored relative to the layer, its figures move with it on the page
        for figure in self.members(layer):
            self._mark("figure", figure.get("id"), "changed")

    def remove_layer(self, edit: dict) -> None:
        layer = self.layer(edit["layer"])
        for figure in self.members(layer):
            if _placed(figure):
                self._move_to_layer(figure, None)
            else:
                figure.pop("layer", None)
        self.document["layers"] = [each for each in self.layers if each is not layer]
        self._mark("layer", layer.get("id"), "removed")

    def put_on_layer(self, edit: dict) -> None:
        figures = self.figure_list(edit)
        layer = None if edit["layer"] is None else self.layer(edit["layer"])
        for figure in figures:
            self._move_to_layer(figure, layer)
        if layer is not None:
            self._cover(layer)

    def set_connection(self, edit: dict) -> None:
        table = _typed("table", edit["table"], str)
        foreign_key = _typed("foreignKey", edit["foreignKey"], str)
        by_id = {figure.get("id"): figure for figure in self.figures}

        def child(connection):
            # The start figure's label: `schema.table` for another schema's
            start = by_id.get(connection.get("startFigure"))
            return self.label(start) if start is not None else connection.get("table") or ""

        found = [
            connection for connection in self.document["connections"]
            if child(connection).lower() == table.lower()
            and (connection.get("foreignKey") or "").lower() == foreign_key.lower()
        ]
        if not found:
            raise EditError(
                f"the diagram has no connection of the foreign key `{foreign_key}` of "
                f"`{table}`; action layout adds the connections of the tables shown."
            )
        changes = {key: value for key, value in edit.items() if key in _CONNECTION_MEMBERS}
        for connection in found:
            for key, value in changes.items():
                connection[key] = _typed(key, value, _CONNECTION_MEMBERS[key])
            self._mark("connection", connection.get("id"), "changed")


def _find(items: list, ref, label, what: str, named_by: str) -> dict:
    """A figure or layer by its id, else by its label (case ignored); one
    label more than one has is refused, naming their ids."""
    if not isinstance(ref, str) or not ref:
        raise EditError(f"a {what} is named by {named_by}.")
    for item in items:
        if item.get("id") == ref:
            return item
    found = [item for item in items if label(item).lower() == ref.lower()]
    if not found:
        raise EditError(f"the diagram has no {what} `{ref}`.")
    if len(found) > 1:
        raise EditError(
            f"more than one {what} is `{ref}`: name one by its id, "
            + ", ".join(f"`{item.get('id')}`" for item in found) + "."
        )
    return found[0]


def _section_flags(figure: dict) -> tuple:
    return tuple(figure.get(flag) for flag in diagrams.SECTION_FLAGS)


def _page_count(pages, have: tuple) -> tuple:
    """An edit's pages, {horizontal, vertical}, as (across, down); one it
    leaves out stays as the diagram has it."""
    if not isinstance(pages, dict) or not pages or set(pages) - {"horizontal", "vertical"}:
        raise EditError("pages has to be {horizontal, vertical}, each a number of pages.")
    count = []
    for key, current in zip(("horizontal", "vertical"), have):
        value = pages.get(key, current)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise EditError(f"pages' {key} has to be a whole number, 1 or more.")
        count.append(value)
    return tuple(count)


def _placed(figure: dict) -> bool:
    return diagrams.is_number(figure.get("left")) and diagrams.is_number(figure.get("top"))


def _size(value) -> float:
    return float(value) if diagrams.is_number(value) else 0.0


def _layer_origin(layer: Optional[dict]) -> tuple:
    if layer is None:
        return 0.0, 0.0
    return _size(layer.get("left")), _size(layer.get("top"))
