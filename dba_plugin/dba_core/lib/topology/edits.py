# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""Edits of a topology document (dba_plugin/docs/topology-manager-contract.md,
section 5.1).

:func:`apply_edits` applies a list of edits to a copy of a document, in
order and all or nothing: the first edit that is refused refuses the list,
and the document given is never changed.

An edit is a dict with ``op`` and the members of that op. A value of
``None`` (JSON ``null``) removes a key; a dict given for a key that holds a
dict is merged into it, at any depth, so ``{"groups": {"db": {"size":
"cx32"}}}`` changes one size and keeps the rest. Lists are replaced whole.

Edits check what they address - that a group to change exists, that a name
is free - and what a deployment rules out: names, the kind of a set and the
settings that place a target are fixed while one exists, since labels and
node names carry them. Whether the values make a deployable design is
validation's to say (:mod:`.validation`), so a design can be built up over
several edits.
"""

# cSpell:ignore mysqlsh MariaDB

import copy
import re

from dba_plugin.dba_core.lib.general import DbaError, as_dict, quoted
from dba_plugin.dba_core.lib.topology import document as doc_lib


class EditError(DbaError):
    """An edit that cannot be applied, worded for the user."""


# Each op: the members naming what it changes (required), those that are the
# change (optional), and whether at least one of the optional ones is needed.
_OPS = {
    "set_set": (("set",), ("kind", "version", "packages", "tls", "options"), True),
    "add_group": (("group", "count", "components"), ("set",), False),
    "set_group": (("group",), ("count", "components", "set"), True),
    "rename_group": (("group", "new_name"), (), False),
    "remove_group": (("group",), (), False),
    "set_component": (("component", "settings"), (), False),
    "add_target": (("target", "vendor"), ("settings",), False),
    "set_target": (("target", "settings"), (), False),
    "rename_target": (("target", "new_name"), (), False),
    "remove_target": (("target",), (), False),
    "set_ssh_key": (("name", "public_key"), (), False),
    "set_layout": (("view", "figures"), ("target",), False),
}
RESERVED_OPS = ("add_set", "remove_set", "add_link", "remove_link")
OPS = tuple(_OPS) + RESERVED_OPS

_SERIES = re.compile(r"(\d+)\.(\d+)")


def ops() -> dict:
    """Each op with the members it takes: ``required`` and ``optional``."""
    described = {op: {"required": list(required), "optional": list(optional)}
                 for op, (required, optional, _) in _OPS.items()}
    for op in RESERVED_OPS:
        described[op] = {"reserved": True}
    return described


def merge(into: dict, changes: dict) -> None:
    """Merges changes into a dict: ``None`` removes a key, a dict merges into
    a dict, anything else replaces."""
    for key, value in changes.items():
        if value is None:
            into.pop(key, None)
        elif isinstance(value, dict) and isinstance(into.get(key), dict):
            merge(into[key], value)
        else:
            into[key] = copy.deepcopy(_without_nulls(value))


def _without_nulls(value):
    """A value to store new: keys given as None are left out, as they would
    be removed from a value that was there."""
    if isinstance(value, dict):
        return {k: _without_nulls(v) for k, v in value.items() if v is not None}
    return value


def _series(version):
    match = _SERIES.match(version) if isinstance(version, str) else None
    return (int(match.group(1)), int(match.group(2))) if match else None


def figure_group(figure: str):
    """The group a figure id names - ``group:<g>``, ``node:<g>-<i>`` or
    ``component:<g>-<i>/<c>`` - or None for a figure of no group."""
    kind, _, rest = figure.partition(":")
    if kind == "group":
        return rest
    if kind in ("node", "component"):
        group, _, index = rest.partition("/")[0].rpartition("-")
        return group if group and index.isdigit() else None
    return None


def _renamed_figure(figure: str, old: str, new: str) -> str:
    if figure_group(figure) != old:
        return figure
    kind, _, rest = figure.partition(":")
    return f"{kind}:{new}{rest[len(old):]}"


class _Editor:
    """Applies edits to one document, in place."""

    def __init__(self, document: dict, deployed):
        self.doc = document
        # The targets with a deployment, from the file's records and the store.
        self.deployed = frozenset(deployed)

    # --- addressing ---------------------------------------------------------------

    def section(self, *keys) -> dict:
        """The dict at a path of keys, made where it is missing."""
        current = self.doc
        for depth, key in enumerate(keys):
            value = current.setdefault(key, {})
            if not isinstance(value, dict):
                where = ".".join(keys[:depth + 1])
                raise EditError(
                    f"`{where}` in the file is no JSON object, so it cannot be edited. "
                    "Replace the document with the set action to repair it."
                )
            current = value
        return current

    @staticmethod
    def entry(mapping: dict, name) -> dict:
        """The dict under a name, made one in place where it is something else."""
        if not isinstance(mapping.get(name), dict):
            mapping[name] = {}
        return mapping[name]

    @staticmethod
    def name(edit, member) -> str:
        value = edit[member]
        if not isinstance(value, str) or not value:
            raise EditError(f"`{member}` must be a name.")
        return value

    def existing(self, mapping: dict, edit, member, what) -> str:
        name = self.name(edit, member)
        if name not in mapping:
            raise EditError(f"The topology has no {what} `{name}`. It has: {quoted(mapping) or 'none'}.")
        return name

    def free(self, mapping: dict, edit, member, what) -> str:
        name = self.name(edit, member)
        if name in mapping:
            raise EditError(f"The topology already has a {what} `{name}`.")
        return name

    def refuse_while_deployed(self, what, targets=None) -> None:
        deployed = sorted(self.deployed if targets is None else self.deployed & set(targets))
        if deployed:
            raise EditError(
                f"{what} cannot change while {quoted(deployed)} is deployed. "
                "Delete the deployment first, or keep it."
            )

    def physical_layouts(self) -> dict:
        return as_dict(as_dict(self.doc.get("layouts")).get("physical"))

    # --- the ops -----------------------------------------------------------------

    def apply(self, edit) -> None:
        if not isinstance(edit, dict):
            raise EditError("An edit is a JSON object with `op`.")
        op = edit.get("op")
        if op in RESERVED_OPS:
            raise EditError(f"`{op}` is reserved for a later version of the format; "
                            "this version takes one database set and no links.")
        if op not in _OPS:
            raise EditError(f"`{op}` is no edit. Use one of {quoted(OPS)}.")
        required, optional, one_needed = _OPS[op]
        members = set(edit) - {"op"}
        unknown = sorted(members - set(required) - set(optional))
        if unknown:
            raise EditError(f"`{op}` takes {quoted(required + optional)}, not {quoted(unknown)}.")
        missing = [m for m in required if m not in edit]
        if missing:
            raise EditError(f"`{op}` needs {quoted(missing)}.")
        if one_needed and not members & set(optional):
            raise EditError(f"`{op}` needs at least one of {quoted(optional)}.")
        getattr(self, op)(edit)

    def set_set(self, edit) -> None:
        sets = self.section("design", "sets")
        name = self.existing(sets, edit, "set", "database set")
        current = self.entry(sets, name)
        for key in ("kind", "packages"):
            if key in edit and edit[key] != current.get(key):
                self.refuse_while_deployed(f"The `{key}` of the set `{name}`")
        if "version" in edit:
            old, new = _series(current.get("version")), _series(edit["version"])
            if old and new and new < old:
                raise EditError(
                    f"The set `{name}` cannot go from {current['version']} back to {edit['version']}: "
                    "a server cannot be downgraded to an older series."
                )
        merge(current, {key: edit[key] for key in edit if key not in ("op", "set")})

    def add_group(self, edit) -> None:
        groups = self.section("design", "groups")
        name = self.free(groups, edit, "group", "group")
        groups[name] = _without_nulls({key: edit[key] for key in edit if key not in ("op", "group")})

    def set_group(self, edit) -> None:
        groups = self.section("design", "groups")
        name = self.existing(groups, edit, "group", "group")
        current = self.entry(groups, name)
        if "set" in edit and edit["set"] != current.get("set"):
            self.refuse_while_deployed(f"The set of the group `{name}`")
        merge(current, {key: edit[key] for key in edit if key not in ("op", "group")})

    def rename_group(self, edit) -> None:
        groups = self.section("design", "groups")
        name = self.existing(groups, edit, "group", "group")
        new = self.free(groups, edit, "new_name", "group")
        self.refuse_while_deployed(f"The name of the group `{name}`")
        groups[new] = groups.pop(name)
        for target in self.target_entries():
            target_groups = as_dict(target.get("groups"))
            if name in target_groups:
                target_groups[new] = target_groups.pop(name)
            if target.get("gateway") == name:
                target["gateway"] = new
        self.rename_figures(lambda figure: _renamed_figure(figure, name, new))

    def remove_group(self, edit) -> None:
        groups = self.section("design", "groups")
        name = self.existing(groups, edit, "group", "group")
        del groups[name]
        for target in self.target_entries():
            as_dict(target.get("groups")).pop(name, None)
        self.rename_figures(lambda figure: None if figure_group(figure) == name else figure)

    def set_component(self, edit) -> None:
        components = self.section("design", "components")
        name = self.name(edit, "component")
        settings = edit["settings"]
        if settings is None:
            components.pop(name, None)
        elif isinstance(settings, dict):
            merge(self.entry(components, name), settings)
        else:
            raise EditError("`settings` must be a JSON object, or null to remove them.")

    def add_target(self, edit) -> None:
        targets = self.section("targets")
        name = self.free(targets, edit, "target", "target")
        settings = edit.get("settings") or {}
        if not isinstance(settings, dict):
            raise EditError("`settings` must be a JSON object.")
        if "vendor" in settings:
            raise EditError("The vendor is given as `vendor`, not in `settings`.")
        targets[name] = _without_nulls({"vendor": edit["vendor"], **settings})

    def set_target(self, edit) -> None:
        targets = self.section("targets")
        name = self.existing(targets, edit, "target", "target")
        settings = edit["settings"]
        if not isinstance(settings, dict):
            raise EditError("`settings` must be a JSON object.")
        current = self.entry(targets, name)
        merge(current, settings)

    def rename_target(self, edit) -> None:
        targets = self.section("targets")
        name = self.existing(targets, edit, "target", "target")
        new = self.free(targets, edit, "new_name", "target")
        self.refuse_while_deployed(f"The name of the target `{name}`", [name])
        targets[new] = targets.pop(name)
        physical = self.physical_layouts()
        if name in physical:
            physical[new] = physical.pop(name)

    def remove_target(self, edit) -> None:
        targets = self.section("targets")
        name = self.existing(targets, edit, "target", "target")
        if name in self.deployed:
            raise EditError(f"The target `{name}` is deployed. Delete its deployment first.")
        del targets[name]
        self.physical_layouts().pop(name, None)

    def set_ssh_key(self, edit) -> None:
        keys = self.section("design", "ssh_keys")
        name = self.name(edit, "name")
        if edit["public_key"] is None:
            keys.pop(name, None)
        else:
            keys[name] = edit["public_key"]

    def set_layout(self, edit) -> None:
        view = edit["view"]
        if view == "logical":
            if "target" in edit:
                raise EditError("The logical view is one for all targets; leave out `target`.")
            figures = self.section("layouts", "logical", "figures")
        elif view == "physical":
            if "target" not in edit:
                raise EditError("A physical layout is per target; name the `target`.")
            target = self.existing(self.section("targets"), edit, "target", "target")
            figures = self.section("layouts", "physical", target, "figures")
        else:
            raise EditError("`view` is `logical` or `physical`.")
        if not isinstance(edit["figures"], dict):
            raise EditError("`figures` must be a JSON object, by figure id.")
        for figure, entry in edit["figures"].items():
            if entry is None:
                figures.pop(figure, None)
            else:
                figures[figure] = copy.deepcopy(entry)

    # --- helpers -----------------------------------------------------------------

    def target_entries(self):
        return [t for t in as_dict(self.doc.get("targets")).values() if isinstance(t, dict)]

    def rename_figures(self, rename) -> None:
        """Applies ``rename(figure id)`` - a new id, or None to drop it - to
        the figures of every layout."""
        layouts = as_dict(self.doc.get("layouts"))
        found = [as_dict(layouts.get("logical"))] + list(self.physical_layouts().values())
        for layout in found:
            figures = layout.get("figures") if isinstance(layout, dict) else None
            if isinstance(figures, dict):
                layout["figures"] = {new: entry for new, entry in
                                     ((rename(figure), entry) for figure, entry in figures.items())
                                     if new is not None}


def apply_edits(document: dict, edits, deployed=()) -> dict:
    """A document with a list of edits applied, in order, all or nothing.

    Args:
        document (dict): The document; it is not changed.
        edits (list): The edits, as section 5.1 of the contract lists them.
        deployed: The targets that have a deployment.

    Returns:
        dict: The edited copy.

    Raises:
        EditError: An edit cannot be applied; its message names which.
    """
    if not isinstance(edits, list) or not edits:
        raise EditError("`edits` must be a list of at least one edit.")
    editor = _Editor(copy.deepcopy(document), deployed)
    for number, edit in enumerate(edits, 1):
        try:
            editor.apply(edit)
        except EditError as e:
            op = edit.get("op") if isinstance(edit, dict) else None
            label = f" (`{op}`)" if isinstance(op, str) else ""
            raise EditError(f"Edit {number}{label}: {e} No edit was applied.") from e
    # once every edit is made: a target's gateway follows from the design too, which one edit alone may leave undecided
    for name in sorted(editor.deployed):
        for key in doc_lib.changed_while_fixed(document, editor.doc, name):
            try:
                editor.refuse_while_deployed(f"The `{key}` of the target `{name}`", [name])
            except EditError as e:
                raise EditError(f"{e} No edit was applied.") from e
    return editor.doc
