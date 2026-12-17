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

"""msm_audit_log_plugin: an MSM extension that keeps an audit log of a schema.

A MariaDB Shell plugin. It comes with msm_plugin, which loads it, and works
as well copied into the shell's plugins folder on its own.
"""

import inspect

from mysqlsh.plugin_manager import plugin, plugin_function

if "msm" not in inspect.signature(plugin_function).parameters:
    raise ImportError(
        "msm_audit_log_plugin needs a MariaDB Shell whose @plugin_function takes msm=."
    )

# Imported while the plugin loads: the shell takes the plugins folder off
# sys.path again afterwards
from msm_audit_log_plugin import audit_log, extension  # noqa: F401


@plugin
class msmAuditLog:
    """An MSM extension keeping an audit log of a schema's tables.

    msmAuditLog.generateTriggers writes, for each audited table of an MSM
    schema project, triggers that log every change into the audit_log
    table. Run it with msm.runExtension("msmAuditLog.generateTriggers"), or
    from the MSM Projects view of the VS Code extension.
    """


@plugin_function(
    "msmAuditLog.generateTriggers",
    shell=True,
    cli=True,
    msm={
        "caption": "Generate audit log triggers",
        "icon": "history",
        "targets": ["project", "schema", "table"],
        "objects": {"kinds": ["tables"], "default": "all"},
        "parameters": {
            "row_id_type": {"caption": "Row id type", "choices": list(audit_log.ROW_ID_TYPES)},
            "file_name": {"caption": "Breakout file"},
        },
    },
)
def generate_triggers(schema_project_path, objects=None, row_id_type=None, file_name=None):
    """Generates the audit log triggers of an MSM schema project.

    Creates the audit_log table where the schema has none, then writes an
    AFTER INSERT, AFTER UPDATE and AFTER DELETE trigger for each audited
    table into a breakout file of Section 150, which the extension owns and
    writes again on every run. Each trigger logs the table, the kind of
    change, the old and the new row as JSON, the row's id, the session user
    and the time. A table whose comment contains no_audit_log is never
    audited.

    Args:
        schema_project_path (str): The path to the schema project.
        objects (dict): The tables to audit, {"tables": [names]}, in the
            order their triggers are written. Defaults to every table.
        row_id_type (str): The type of the row id columns of a new audit_log
            table: UUID, BIGINT or VARCHAR(255). An existing table keeps
            its own. Defaults to UUID.
        file_name (str): The breakout file in development/sections. Defaults
            to the file of the last run, else 150-50_audit_log_triggers.sql.

    Returns:
        A message, the warnings and the tables audited.
    """
    return extension.generate_triggers(schema_project_path, objects, row_id_type, file_name)
