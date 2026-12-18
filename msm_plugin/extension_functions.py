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

"""The MariaDB Shell Schema Management Plugin - MSM extensions

Functions of other shell plugins that work on a schema project, offered
with @plugin_function(..., msm={...}): see lib/extensions.py and
docs/extensions.md.
"""

from mysqlsh.plugin_manager import plugin_function
from msm_plugin import lib
from msm_plugin.modeling import _json_argument, _plain, _project


@plugin_function("msm.listExtensions", shell=True, cli=True, web=True)
def list_extensions(**kwargs) -> dict:
    """Lists the MSM extensions the installed shell plugins offer

    An MSM extension is a function of a shell plugin that works on a schema project, e.g. one
    that generates audit log triggers for the tables of the schema. A plugin offers one with
    @plugin_function(..., msm={...}).

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project, for the arguments of each
            extension's last run there. Defaults to the working directory, where it is one.
        target (str): Only the extensions offered for this target: project, schema, or the kind
            of an object (table, view, procedure, function, trigger, event, sequence).

    Returns:
        extensions: each one's id (extension), caption, description, icon, targets, the
        objects or object it works on, its parameters, its last_run in the project and
        whether it is stale (the schema changed since); problems: why functions are not
        offered.
    """
    # Outside a project (no path given, a working directory that is none)
    # the extensions are listed without their last runs
    path = _project(kwargs)
    if not kwargs.get("schema_project_path") and not lib.projects.is_project_folder(path):
        path = None
    result = lib.extensions.list_extensions(path, kwargs.get("target"))
    if not lib.core.get_interactive_default():
        return result
    if not result["extensions"]:
        print("No installed shell plugin offers an MSM extension.")
    for extension in result["extensions"]:
        stale = " (the schema changed since its last run)" if extension.get("stale") else ""
        print(f"{extension['extension']}: {extension['caption']}{stale}")
    for problem in result["problems"]:
        print(f"WARNING: {problem}")


@plugin_function("msm.runExtension", shell=True, cli=True, web=True)
def run_extension(extension: str, **kwargs) -> dict:
    """Runs an MSM extension on a schema project

    The extension changes the project's files, e.g. writes a part of a section it generates.
    Its arguments are stored as its last run in msm.project.json, so they can be offered
    again.

    Args:
        extension (str): The extension's id, e.g. msmCoreExt.generateAuditLogTriggers (see
            msm.listExtensions).
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        objects (dict): For an extension that works on a selection of objects, the names by
            kind, e.g. {"tables": ["orders"]}. Defaults to the extension's own selection.
        object (dict): For an extension that works on one object, {kind, name, table?}.
        diagram (dict): For an extension that works on a diagram, {name, figures: [figure ids]}.
        options (dict): The extension's other parameters, by name.
        options_file (str): The options as a JSON file, for the command line.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        extension, message, the files written, warnings, the diagrams changed and the
        extension's own result.
    """
    options = _json_argument(kwargs.get("options"), kwargs, "options", "options")
    result = lib.extensions.run_extension(
        extension,
        _project(kwargs),
        objects=_plain(kwargs.get("objects")),
        object=_plain(kwargs.get("object")),
        diagram=_plain(kwargs.get("diagram")),
        options=_plain(options),
        lsp_path=kwargs.get("lsp_path"),
    )
    if not lib.core.get_interactive_default():
        return result
    print(result["message"])
    for path in result["files"]:
        print(f"  written: {path}")
    for warning in result["warnings"]:
        print(f"WARNING: {warning}")
