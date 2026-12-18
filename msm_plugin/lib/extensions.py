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

"""MSM extensions: functions of other shell plugins that work on a schema project.

Any shell plugin offers a function as an MSM extension where it defines it::

    @plugin_function("auditLog.generateTriggers", msm={
        "caption": "Generate audit log triggers",
        "objects": {"kinds": ["tables"]},
    })
    def generate_triggers(schema_project_path, objects=None, row_id_type="UUID"):
        ...

The shell keeps the ``msm`` definition in its registry as the plugin gave
it (``mysqlsh.plugin_manager.registrar.get_registry()``); this module reads
the registry, checks each definition (:func:`check_definition`) and offers
the function to the clients of msm: ``msm.listExtensions`` /
``msm.runExtension`` in the shell, the MCP server's tools of the same names,
and through them the VS Code extension's wizard. A definition that breaks a
rule is not offered, and :func:`problems` says why.

What a client shows comes from two places. The docstring, as the shell
parsed it, gives the description and each parameter's type and text; the
signature gives the defaults. The ``msm`` dictionary gives what a
docstring cannot say:

* ``caption``: the extension's name in a list; the docstring's brief by default.
* ``icon``: the name of a codicon.
* ``targets``: where it is offered: ``project``, ``schema``, or the kind of
  an object (``table``, ``view``, ``procedure``, ``function``, ``trigger``,
  ``event``, ``sequence``). ``project`` by default; the kinds of ``object``
  where that is given.
* ``objects``: ``{"kinds": [...], "default": "all" | "none"}``: the
  extension works on a selection of objects of these kinds (``tables``,
  ``views``, ``procedures``, ``functions``, ``triggers``, ``events``,
  ``sequences``), which it takes as its parameter ``objects``,
  ``{kind: [names]}``. ``default`` is what a client selects at first.
* ``object``: ``{"kinds": [...]}``: it works on one object of one of these
  kinds (singular), its parameter ``object``, ``{kind, name, table?}``.
* ``parameters``: ``{name: {"caption": ..., "choices": [...], "input":
  "directory"}}`` for the parameters a client asks for; ``input``
  ``directory`` asks for a folder (a folder picker).

The function's first parameter is ``schema_project_path``. Every other one
(but ``objects`` and ``object``) is a value the client asks the user for;
the keys of ``**options`` documented under ``Keyword Args:`` are too.

A run holds the project's write lock. What the extension changes it changes
through :mod:`msm_plugin.lib.extension_api`, which notes the files written.
After a run msm records its arguments in the project's msm.project.json,
under ``extensions`` (:data:`SETTINGS_KEY`), so a client can offer them
again::

    "extensions": {
        "auditLog.generateTriggers": {
            "lastRun": {"objects": {...}, "options": {...}, "source_hash": "..."},
            "state": {...},
            "files": ["sections/150-45_audit_log_triggers.sql"]
        }
    }

``state`` is the extension's own (extension_api.get_state / set_state),
``files`` the generated files it owns (extension_api.write_generated_part).
``lastRun.source_hash`` is the development script's hash after the run: a
different one now means the schema changed since, and the extension may
have to run again (``stale`` in :func:`list_extensions`).
"""

import contextlib
import contextvars
import inspect
import os
from dataclasses import dataclass, field
from typing import Callable, Optional

from msm_plugin.lib import diagrams, management, project_changes, projects
from msm_plugin.lib.project_changes import changes_project

# The key of msm.project.json msm keeps the extensions' entries under
SETTINGS_KEY = "extensions"

PROJECT_PARAMETER = "schema_project_path"
OBJECTS_PARAMETER = "objects"
OBJECT_PARAMETER = "object"
DIAGRAM_PARAMETER = "diagram"
# The arguments msm fills in, never options
_FILLED_IN = (PROJECT_PARAMETER, OBJECTS_PARAMETER, OBJECT_PARAMETER, DIAGRAM_PARAMETER)

# The kinds of an object selection, and of one object
OBJECTS_KINDS = ("tables", "views", "procedures", "functions", "triggers", "events", "sequences")
OBJECT_KINDS = ("table", "view", "procedure", "function", "trigger", "event", "sequence")
TARGETS = ("project", "schema", *OBJECT_KINDS, "diagram")
SELECTION_DEFAULTS = ("all", "none")

_KEYS = ("caption", "icon", "targets", OBJECTS_PARAMETER, OBJECT_PARAMETER, DIAGRAM_PARAMETER,
         "parameters")
_PARAMETER_KEYS = ("caption", "choices", "input")

# How a client asks for a parameter's value where a plain field is not
# enough: "directory", a folder of the user's machine (a folder picker)
PARAMETER_INPUTS = ("directory",)

# The parameter types of the shell's docstring grammar, as a client is told them
_TYPES = {
    "string": "string", "str": "string",
    "integer": "integer", "int": "integer",
    "bool": "boolean", "boolean": "boolean",
    "float": "number",
    "dictionary": "object", "dict": "object",
    "array": "array", "list": "array",
}
_PYTHON_TYPES = {
    "string": str, "integer": int, "boolean": bool, "number": (int, float),
    "object": dict, "array": list,
}


def _registry() -> list:
    """The shell's plugin function registry: every @plugin_function."""
    try:
        from mysqlsh.plugin_manager import registrar
    except ImportError:  # pragma: no cover - a shell without plugin support
        return []
    return list(registrar.get_registry())


def _strings(value, allowed: tuple, what: str) -> list:
    if (not isinstance(value, (list, tuple)) or not value
            or not all(isinstance(entry, str) for entry in value)):
        raise ValueError(f"{what} must be a list of names")
    unknown = [entry for entry in value if entry not in allowed]
    if unknown:
        raise ValueError(
            f"{what} names {', '.join(unknown)}; it takes {', '.join(allowed)}"
        )
    return list(dict.fromkeys(value))


def check_definition(msm) -> dict:
    """A plugin's ``msm`` definition, checked, with its defaults filled in
    except those that come from the function (caption, targets).

    Raises:
        ValueError: For a definition that breaks a rule, saying which.
    """
    if not isinstance(msm, dict):
        raise ValueError("its msm argument is no dictionary")
    unknown = sorted(str(key) for key in msm if key not in _KEYS)
    if unknown:
        raise ValueError(
            f"its msm argument has the unknown key(s) {', '.join(unknown)}; "
            f"the keys are {', '.join(_KEYS)}"
        )
    checked = {}
    for key in ("caption", "icon"):
        value = msm.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"its msm option '{key}' must be a text")
        checked[key] = value.strip() if value else None
    if msm.get(OBJECTS_PARAMETER) is not None and msm.get(OBJECT_PARAMETER) is not None:
        raise ValueError("its msm argument has both 'objects' and 'object'; an extension takes one")

    selection = msm.get(OBJECTS_PARAMETER)
    if selection is not None:
        if not isinstance(selection, dict) or set(selection) - {"kinds", "default"}:
            raise ValueError("its msm option 'objects' must be {'kinds': [...], 'default': ...}")
        default = selection.get("default", "all")
        if default not in SELECTION_DEFAULTS:
            raise ValueError("the 'default' of its msm option 'objects' must be 'all' or 'none'")
        selection = {
            "kinds": _strings(selection.get("kinds"), OBJECTS_KINDS, "the 'kinds' of its msm option 'objects'"),
            "default": default,
        }
    checked[OBJECTS_PARAMETER] = selection

    single = msm.get(OBJECT_PARAMETER)
    if single is not None:
        if not isinstance(single, dict) or set(single) - {"kinds"}:
            raise ValueError("its msm option 'object' must be {'kinds': [...]}")
        single = {"kinds": _strings(single.get("kinds"), OBJECT_KINDS, "the 'kinds' of its msm option 'object'")}
    checked[OBJECT_PARAMETER] = single

    diagram = msm.get(DIAGRAM_PARAMETER)
    if diagram is not None and diagram != {}:
        raise ValueError("its msm option 'diagram' must be {}")
    checked[DIAGRAM_PARAMETER] = diagram

    targets = msm.get("targets")
    if targets is not None:
        targets = _strings(targets, TARGETS, "its msm option 'targets'")
        if "diagram" in targets and diagram is None:
            # Started from a diagram, the wizard has nothing else to pass
            raise ValueError("its target 'diagram' needs its msm option 'diagram'")
    checked["targets"] = targets

    parameters = msm.get("parameters") or {}
    if not isinstance(parameters, dict):
        raise ValueError("its msm option 'parameters' must be a dictionary by parameter name")
    checked["parameters"] = {}
    for name, details in parameters.items():
        if not isinstance(details, dict) or set(details) - set(_PARAMETER_KEYS):
            raise ValueError(
                f"the msm option 'parameters' of {name} takes {', '.join(_PARAMETER_KEYS)}"
            )
        choices = details.get("choices")
        if choices is not None and (not isinstance(choices, (list, tuple)) or not choices):
            raise ValueError(f"the 'choices' of its parameter {name} must be a list of values")
        caption = details.get("caption")
        if caption is not None and not isinstance(caption, str):
            raise ValueError(f"the 'caption' of its parameter {name} must be a text")
        given_input = details.get("input")
        if given_input is not None and given_input not in PARAMETER_INPUTS:
            raise ValueError(
                f"the 'input' of its parameter {name} must be one of {', '.join(PARAMETER_INPUTS)}"
            )
        checked["parameters"][name] = {
            "caption": caption, "choices": list(choices) if choices else None, "input": given_input,
        }
    return checked


def _plain_text(line) -> str:
    """A line of the shell's help markup as plain text."""
    return str(line).replace("<b>", "").replace("</b>", "").replace("@li ", "- ").strip()


class Extension:
    """One registry entry offered as an MSM extension.

    Attributes:
        definition: The shell's FunctionData.
        id (str): The function's fully qualified name, e.g. auditLog.generateTriggers.
        msm (dict): The checked msm definition.
        parameters (list): What a client asks the user for, one dict each
            (name, type, required, default, description, caption, choices).
        problem (str): Why the function cannot be an extension, or None.
    """

    def __init__(self, definition):
        self.definition = definition
        self.id = definition.fully_qualified_name
        self.msm = {}
        self.parameters = []
        self.problem = None
        try:
            self.msm = check_definition(definition.msm)
            self._read_signature()
        except ValueError as e:
            self.problem = str(e)

    def _read_signature(self) -> None:
        documented = {
            parameter.definition.name: parameter for parameter in self.definition.parameters
        }
        details = self.msm["parameters"]
        signature = inspect.signature(self.definition.function)
        names = list(signature.parameters)
        if not names or names[0] != PROJECT_PARAMETER:
            raise ValueError(f"its first parameter is not {PROJECT_PARAMETER}")
        parameters = []
        for parameter in list(signature.parameters.values())[1:]:
            name = parameter.name
            if parameter.kind == inspect.Parameter.VAR_POSITIONAL:
                raise ValueError(f"it takes *{name}, which msm cannot pass")
            if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
                raise ValueError(f"its parameter {name} is positional-only")
            if parameter.kind == inspect.Parameter.VAR_KEYWORD:
                for option in getattr(documented.get(name), "options", []):
                    if option.name in _FILLED_IN:
                        raise ValueError(f"its option {option.name} is a name msm fills in")
                    parameters.append(self._parameter(
                        option.name, option.type, option.docs.brief,
                        inspect.Parameter.empty if option.required else None,
                    ))
                continue
            if name in _FILLED_IN:
                if name in (OBJECTS_PARAMETER, DIAGRAM_PARAMETER) and (
                        parameter.default is inspect.Parameter.empty):
                    # A run without a selection, or not started from a
                    # diagram, passes none
                    raise ValueError(f"its parameter {name} has no default (None)")
                continue
            doc = documented.get(name)
            parameters.append(self._parameter(
                name, doc.type if doc else "", doc.docs.brief if doc else "",
                parameter.default,
            ))
        for selection in (OBJECTS_PARAMETER, OBJECT_PARAMETER, DIAGRAM_PARAMETER):
            if (self.msm[selection] is not None) != (selection in names):
                raise ValueError(
                    f"its msm option '{selection}' and its parameter {selection} go together: "
                    "it has one without the other"
                )
        unknown = sorted(set(details) - {parameter["name"] for parameter in parameters})
        if unknown:
            raise ValueError(
                f"its msm option 'parameters' names {', '.join(unknown)}, which it does not take"
            )
        self.parameters = parameters

    def _parameter(self, name, documented_type, brief, default) -> dict:
        details = self.msm["parameters"].get(name, {})
        required = default is inspect.Parameter.empty
        return {
            "name": name,
            "type": _TYPES.get(documented_type or "", "any"),
            "required": required,
            "default": None if required else default,
            "description": brief or "",
            "caption": details.get("caption"),
            "choices": details.get("choices"),
            "input": details.get("input"),
        }

    @property
    def caption(self) -> str:
        return self.msm.get("caption") or self.definition.docs.brief or self.id

    @property
    def targets(self) -> list:
        if self.msm["targets"] is not None:
            return self.msm["targets"]
        if self.msm[OBJECT_PARAMETER] is not None:
            return list(self.msm[OBJECT_PARAMETER]["kinds"])
        if self.msm[DIAGRAM_PARAMETER] is not None:
            return ["diagram"]
        return ["project"]

    def description(self) -> str:
        docs = self.definition.docs
        lines = [docs.brief or self.id]
        details = []
        for line in docs.details or []:
            line = _plain_text(line)
            if line in ("Returns:", "Raises:"):
                # The sections the shell keeps in the details: for msm's
                # caller, not for the user choosing an extension
                break
            if line:
                details.append(line)
        if details:
            lines += ["", *details]
        return "\n".join(lines)

    def info(self) -> dict:
        """The extension as a client is told about it."""
        return {
            "extension": self.id,
            "caption": self.caption,
            "description": self.description(),
            "icon": self.msm["icon"],
            "targets": self.targets,
            OBJECTS_PARAMETER: self.msm[OBJECTS_PARAMETER],
            OBJECT_PARAMETER: self.msm[OBJECT_PARAMETER],
            DIAGRAM_PARAMETER: self.msm[DIAGRAM_PARAMETER],
            "parameters": [dict(parameter) for parameter in self.parameters],
        }

    def arguments(self, objects, single, options, diagram=None, schema_project_path=None) -> dict:
        """The keyword arguments of a run, checked against what the extension takes.

        A parameter asked for as a directory (`input`) is given as the
        absolute folder: `~` expanded, a relative one the project folder's
        (schema_project_path), so every client means the same folder.

        Raises:
            ValueError: For an argument the extension does not take, a
                missing one, or one of the wrong shape.
        """
        arguments = {}
        selection = self.msm[OBJECTS_PARAMETER]
        if objects is not None:
            if selection is None:
                raise ValueError(f"The extension {self.id} takes no selection of objects.")
            arguments[OBJECTS_PARAMETER] = _checked_objects(self.id, objects, selection["kinds"])
        spec = self.msm[OBJECT_PARAMETER]
        if spec is None and single is not None:
            raise ValueError(f"The extension {self.id} works on no single object.")
        if spec is not None:
            arguments[OBJECT_PARAMETER] = _checked_object(self.id, single, spec["kinds"])
        if diagram is not None:
            if self.msm[DIAGRAM_PARAMETER] is None:
                raise ValueError(f"The extension {self.id} works on no diagram.")
            arguments[DIAGRAM_PARAMETER] = _checked_diagram(diagram)

        options = dict(options or {})
        known = {parameter["name"]: parameter for parameter in self.parameters}
        unknown = sorted(set(options) - set(known))
        if unknown:
            raise ValueError(
                f"The extension {self.id} takes no {', '.join(unknown)}; "
                f"it takes {', '.join(known) or 'no options'}."
            )
        for name, parameter in known.items():
            if name not in options:
                if parameter["required"]:
                    raise ValueError(f"The extension {self.id} needs `{name}`.")
                continue
            value = options[name]
            expected = _PYTHON_TYPES.get(parameter["type"])
            wrong = (
                value is not None and expected is not None
                and (not isinstance(value, expected)
                     or (isinstance(value, bool) and parameter["type"] in ("integer", "number")))
            )
            if wrong or (value is None and parameter["required"]):
                raise ValueError(
                    f"`{name}` of the extension {self.id} must be a value of type {parameter['type']}."
                )
            if parameter["choices"] and value is not None and value not in parameter["choices"]:
                raise ValueError(
                    f"`{name}` of the extension {self.id} must be one of "
                    f"{', '.join(str(choice) for choice in parameter['choices'])}."
                )
            if parameter["input"] == "directory" and value is not None:
                if not str(value).strip():
                    raise ValueError(f"`{name}` of the extension {self.id} must name a folder.")
                value = directory_path(schema_project_path, value)
            arguments[name] = value
        return arguments


def directory_path(schema_project_path: Optional[str], directory: str) -> str:
    """A folder as a directory parameter means it: `~` expanded, a relative
    one in the project folder."""
    folder = os.path.expanduser(str(directory))
    if not os.path.isabs(folder) and schema_project_path:
        folder = os.path.join(schema_project_path, folder)
    return os.path.normpath(os.path.abspath(folder))


def _checked_objects(extension_id: str, objects, kinds: list) -> dict:
    if not isinstance(objects, dict):
        raise ValueError("`objects` must be a dictionary of names by kind, e.g. {\"tables\": [\"t\"]}.")
    checked = {}
    for kind, names in objects.items():
        if kind not in kinds:
            raise ValueError(
                f"The extension {extension_id} takes no {kind}; it takes {', '.join(kinds)}."
            )
        if not isinstance(names, (list, tuple)) or not all(
                isinstance(name, str) and name for name in names):
            raise ValueError(f"The {kind} of `objects` must be a list of names.")
        if len({name.lower() for name in names}) != len(names):
            raise ValueError(f"The {kind} of `objects` name one twice.")
        checked[kind] = list(names)
    return checked


def _checked_object(extension_id: str, single, kinds: list) -> dict:
    if not isinstance(single, dict) or set(single) - {"kind", "name", "table"}:
        raise ValueError(
            f"The extension {extension_id} works on one object: give `object` as "
            "{\"kind\": ..., \"name\": ...}."
        )
    kind, name = single.get("kind"), single.get("name")
    if kind not in kinds:
        raise ValueError(
            f"The extension {extension_id} works on a {' or '.join(kinds)}, not on a {kind}."
        )
    if not isinstance(name, str) or not name:
        raise ValueError("`object` needs the object's `name`.")
    checked = {"kind": kind, "name": name}
    if single.get("table") is not None:
        if kind != "trigger" or not isinstance(single["table"], str):
            raise ValueError("`table` of `object` is the table of a trigger.")
        checked["table"] = single["table"]
    return checked


def _checked_diagram(diagram) -> dict:
    if (not isinstance(diagram, dict) or set(diagram) - {"name", "figures"}
            or not isinstance(diagram.get("name"), str) or not diagram["name"]):
        raise ValueError("`diagram` must be {\"name\": ..., \"figures\": [figure ids]}.")
    figures = diagram.get("figures") or []
    if not isinstance(figures, (list, tuple)) or not all(
            isinstance(figure, str) and figure for figure in figures):
        raise ValueError("The figures of `diagram` must be a list of figure ids.")
    return {"name": diagram["name"], "figures": list(dict.fromkeys(figures))}


def resolved_diagram(schema_project_path: str, diagram: dict, warn: Callable) -> dict:
    """A run's `diagram` with the objects its figures show: {name, figures
    (the ids the diagram has, in the order given), objects: {kind: [names]}}.

    A figure of the project's own table, view or sequence gives that
    object, a routine or event group the routines and events it lists; a
    figure of another schema, a note, an image or a REST object gives no
    object (its id stays in `figures`). An id the diagram does not have is
    left out, with a warning.

    Raises:
        ValueError: Where the project has no diagram of that name.
    """
    from msm_plugin.lib import extension_api  # it imports this module

    stored = extension_api.get_diagram(schema_project_path, diagram["name"])
    document = stored["document"]
    routine_kinds = {
        (routine.get("name") or "").lower(): routine.get("kind")
        for routine in (stored["schema"] or {}).get("routines", [])
    }
    schema_name = management.get_effective_schema_name(
        management.get_project_settings(schema_project_path))
    by_id = {figure.get("id"): figure for figure in document.get("figures", [])}
    figures, objects = [], {}
    for figure_id in diagram["figures"]:
        figure = by_id.get(figure_id)
        if figure is None:
            warn(f"The diagram `{diagram['name']}` has no figure {figure_id}; it is left out.")
            continue
        figures.append(figure_id)
        kind = diagrams.figure_kind(figure)
        if kind is None or diagrams.figure_schema(figure, schema_name) is not None:
            continue
        names = diagrams.figure_members(figure) if kind.many else [
            diagrams.figure_object_name(figure)]
        for name in names:
            # A routine group's members are split into the run's procedures
            # and functions; every other kind's snapshot list is the run's
            member = kind.objects if kind.objects != "routines" else (
                "functions" if routine_kinds.get(name.lower()) == "function" else "procedures")
            objects.setdefault(member, []).append(name)
    return {
        "name": diagram["name"],
        "figures": figures,
        OBJECTS_PARAMETER: {kind: list(dict.fromkeys(names)) for kind, names in objects.items()},
    }


# The folder of the MSM extensions that come with msm, each a shell plugin
BUNDLED_FOLDER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "extensions")


def load_bundled_extensions(folder: str = BUNDLED_FOLDER) -> list:
    """Loads the shell plugins in msm's extensions folder, as the shell loads
    a plugin: its init.py run as a script with the folder on sys.path.

    The shell does not look into a plugin's sub-folders, so msm does. A
    plugin whose package is imported already - installed as a plugin of its
    own, which the shell loaded first - is left out, and so is one that
    fails, with a log line: msm itself still loads.

    Returns:
        The names of the plugins loaded.
    """
    import runpy
    import sys

    loaded = []
    if not os.path.isdir(folder):
        return loaded
    for name in sorted(os.listdir(folder)):
        init_file = os.path.join(folder, name, "init.py")
        if name.startswith((".", "_")) or not os.path.isfile(init_file) or name in sys.modules:
            continue
        sys.path.insert(0, folder)
        try:
            runpy.run_path(init_file, run_name=f"{name}.init")
            loaded.append(name)
        except Exception as e:  # noqa: BLE001 - a broken extension must not stop msm
            _log(f"The MSM extension plugin {name} could not be loaded: {e}")
        finally:
            sys.path.remove(folder)
    return loaded


def _log(message: str) -> None:
    try:
        import mysqlsh

        from msm_plugin.lib.core import LogLevel

        mysqlsh.globals.shell.log(LogLevel.WARNING.name, f"[msm] {message}")
    except Exception:  # noqa: BLE001 - outside a shell
        pass


def _entries() -> list:
    return [
        Extension(definition) for definition in _registry()
        if getattr(definition, "msm", None) is not None
    ]


def _offered_and_problems() -> tuple:
    """({id: Extension} offered, in the plugins' order, [{extension, problem}]
    of the functions with an msm definition that are not), from one read of
    the registry."""
    offered, problems_found = {}, []
    for entry in _entries():
        if entry.problem is None:
            offered[entry.id] = entry
        else:
            problems_found.append({
                "extension": entry.id,
                "problem": f"The MSM extension {entry.id} is not offered: {entry.problem}.",
            })
    return offered, problems_found


def extensions() -> dict:
    """The extensions the loaded plugins offer, by id, in the plugins' order."""
    return _offered_and_problems()[0]


def get_extension(extension_id: str) -> Extension:
    """An extension by its id.

    Raises:
        ValueError: Where no loaded plugin offers it, naming those offered.
    """
    offered, problems_found = _offered_and_problems()
    if extension_id not in offered:
        for problem in problems_found:
            if problem["extension"] == extension_id:
                raise ValueError(problem["problem"])
        raise ValueError(
            f"There is no MSM extension `{extension_id}`. "
            + (f"The extensions are {', '.join(offered)}." if offered
               else "No installed shell plugin offers one.")
        )
    return offered[extension_id]


# -----------------------------------------------------------------------------
# An extension's entry in msm.project.json


def project_entries(project_settings: dict) -> dict:
    """The extensions' entries of a project's settings, by extension id;
    anything but a dictionary reads as none."""
    entries = project_settings.get(SETTINGS_KEY)
    if not isinstance(entries, dict):
        return {}
    return {key: value for key, value in entries.items() if isinstance(value, dict)}


def project_entry(schema_project_path: str, extension_id: str) -> dict:
    """An extension's entry in a project: lastRun, state, files, each where set."""
    settings = management.get_project_settings(schema_project_path)
    return dict(project_entries(settings).get(extension_id, {}))


def update_project_entry(schema_project_path: str, extension_id: str, **members) -> bool:
    """Sets members of an extension's entry in msm.project.json; None, or an
    empty value, removes one, and an entry left empty goes.

    Returns:
        Whether the file was written.
    """
    with project_changes.project_lock(schema_project_path):
        settings = management.get_project_settings(schema_project_path)
        entries = project_entries(settings)
        entry = dict(entries.get(extension_id, {}))
        for key, value in members.items():
            if value is None or value == {} or value == []:
                entry.pop(key, None)
            else:
                entry[key] = value
        if entry == entries.get(extension_id, {}):
            return False
        if entry:
            entries[extension_id] = entry
        else:
            entries.pop(extension_id, None)
        if entries:
            settings[SETTINGS_KEY] = entries
        else:
            settings.pop(SETTINGS_KEY, None)
        management.write_project_settings(schema_project_path, settings)
        return True


def generated_files(project_settings: dict) -> dict:
    """The generated files extensions own in a project, as written in the
    entries (relative to the development folder), each with its extension."""
    owned = {}
    for extension_id, entry in project_entries(project_settings).items():
        files = entry.get("files")
        for file in files if isinstance(files, list) else []:
            if isinstance(file, str):
                owned[file] = extension_id
    return owned


def generated_paths(schema_project_path: str, project_settings: dict) -> set:
    """The real paths of the generated files extensions own in a project."""
    development = os.path.join(schema_project_path, "development")
    return {
        os.path.realpath(os.path.join(development, file))
        for file in generated_files(project_settings)
    }


# -----------------------------------------------------------------------------
# Running


@dataclass
class Run:
    """A run of an extension: what extension_api notes on its way."""

    extension: str
    schema_project_path: str
    lsp_path: Optional[str] = None
    files: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    diagrams: list = field(default_factory=list)

    def changed_diagram(self, name: str) -> None:
        if name not in self.diagrams:
            self.diagrams.append(name)

    def wrote(self, paths) -> None:
        for path in paths or []:
            if path not in self.files:
                self.files.append(path)

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)


_run = contextvars.ContextVar("msm_extension_run", default=None)


def current_run() -> Optional[Run]:
    """The run this context is in, or None."""
    return _run.get()


@contextlib.contextmanager
def running(extension_id: str, schema_project_path: str, lsp_path: str = None):
    """Makes this context a run of an extension, as run_extension does; for
    code that calls extension_api outside one (tests, a plugin's own tools)."""
    run = Run(extension_id, schema_project_path, lsp_path)
    token = _run.set(run)
    try:
        yield run
    finally:
        _run.reset(token)


def _current_hash(schema_project_path: str) -> Optional[str]:
    from msm_plugin.lib import modeling

    try:
        return modeling.current_source_hash(schema_project_path)
    except (ValueError, OSError):
        return None


def list_extensions(schema_project_path: str = None, target: str = None) -> dict:
    """The extensions the loaded plugins offer.

    Args:
        schema_project_path: A project: each extension then comes with its
            `last_run` there (objects, object, diagram name, options; None before the first run)
            and `stale`, whether the development script changed since.
        target: Only the extensions offered for this target (TARGETS).

    Returns:
        {extensions: [Extension.info(), plus last_run and stale with a
        project], problems: why functions with an msm definition are not
        offered}.
    """
    if target is not None and target not in TARGETS:
        raise ValueError(f"Unknown target `{target}`; the targets are {', '.join(TARGETS)}.")
    entries, current = {}, None
    if schema_project_path is not None:
        management.require_project_folder(schema_project_path)
        entries = project_entries(management.get_project_settings(schema_project_path))
    offered, problems_found = _offered_and_problems()
    listed = []
    for extension in offered.values():
        if target is not None and target not in extension.targets:
            continue
        info = extension.info()
        if schema_project_path is not None:
            last = entries.get(extension.id, {}).get("lastRun")
            last = last if isinstance(last, dict) else None
            info["last_run"] = None if last is None else {
                OBJECTS_PARAMETER: last.get(OBJECTS_PARAMETER),
                OBJECT_PARAMETER: last.get(OBJECT_PARAMETER),
                DIAGRAM_PARAMETER: last.get(DIAGRAM_PARAMETER),
                "options": last.get("options") or {},
            }
            info["stale"] = False
            if last is not None and last.get("source_hash"):
                if current is None:
                    current = _current_hash(schema_project_path) or ""
                info["stale"] = bool(current) and current != last["source_hash"]
        listed.append(info)
    return {"extensions": listed, "problems": [problem["problem"] for problem in problems_found]}


@changes_project
def run_extension(
    extension_id: str,
    schema_project_path: str,
    objects: dict = None,
    object: dict = None,  # noqa: A002 - the extension's own parameter name
    options: dict = None,
    lsp_path: str = None,
    diagram: dict = None,
) -> dict:
    """Runs an extension on a project.

    The run is one change of the project (@changes_project): it holds the
    project's write lock, and the copyright years move once, after it. Its
    arguments are recorded as the extension's last run in msm.project.json
    once it succeeded.

    Args:
        extension_id: The extension, e.g. auditLog.generateTriggers.
        schema_project_path: The project folder.
        objects: The selection of an extension that takes one, {kind:
            [names]}; left out, the extension's own default.
        object: The one object of an extension that works on one, {kind,
            name, table?}.
        options: The extension's other parameters, by name.
        lsp_path: The mariadb-lsp binary or its folder, for extension_api.
        diagram: The diagram an extension that works on one was started
            from, {name, figures: [the ids of the figures selected]}; the
            function gets it with the objects those figures show
            (resolved_diagram). Only its name is recorded in lastRun.

    Returns:
        {extension, message, files (written, the extension's own and
        msm.project.json), warnings, diagrams (the names of those it
        changed through extension_api), result: what the function returned
        beyond message and warnings}.

    Raises:
        ValueError: For an unknown extension or arguments it does not take.
    """
    extension = get_extension(extension_id)
    management.require_project_folder(schema_project_path)
    arguments = extension.arguments(objects, object, options, diagram, schema_project_path)
    with running(extension.id, schema_project_path, lsp_path) as run:
        if DIAGRAM_PARAMETER in arguments:
            arguments[DIAGRAM_PARAMETER] = resolved_diagram(
                schema_project_path, arguments[DIAGRAM_PARAMETER], run.warn)
        returned = extension.definition.function(schema_project_path, **arguments)
        if isinstance(returned, dict):
            result = dict(returned)
            message = result.pop("message", None)
        else:
            result, message = {}, returned
        for warning in result.pop("warnings", None) or []:
            run.warn(str(warning))
        last = {
            key: arguments[key]
            for key in (OBJECTS_PARAMETER, OBJECT_PARAMETER) if key in arguments
        }
        if DIAGRAM_PARAMETER in arguments:
            # The figures selected only mean something when they are chosen
            last[DIAGRAM_PARAMETER] = {"name": arguments[DIAGRAM_PARAMETER]["name"]}
        # An option as it was given: a directory as typed, not resolved
        last["options"] = {
            key: (options or {}).get(key, value)
            for key, value in arguments.items() if key not in _FILLED_IN
        }
        last.update(result.pop("last_run", None) or {})
        last["source_hash"] = _current_hash(schema_project_path)
        if update_project_entry(schema_project_path, extension.id, lastRun=last):
            run.wrote([os.path.join(schema_project_path, projects.PROJECT_SETTINGS_FILE_NAME)])
        return {
            "extension": extension.id,
            "message": str(message) if message is not None else f"{extension.caption}: done.",
            "files": list(run.files),
            "warnings": list(run.warnings),
            "diagrams": list(run.diagrams),
            "result": result,
        }
