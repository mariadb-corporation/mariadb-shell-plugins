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

"""msmCoreExt.generateAuditLogTriggers: msm_plugin.lib.extension_api calls around audit_log."""

from mysqlsh.plugin_manager import plugin_function

from msm_core_extensions_plugin import audit_log
from msm_core_extensions_plugin.common import api as _api

DEFAULT_FILE_NAME = "150-50_audit_log_triggers.sql"
SECTION_ID = "150"


def selected_tables(snapshot: dict, objects, warnings: list) -> list:
    """The tables to audit: those named, in their order, else every table
    the script creates; never one that opts out (audit_log.opts_out)."""
    tables = _api().select_objects(snapshot, objects, ["tables"]).get("tables", [])
    chosen = []
    for table in tables:
        if audit_log.opts_out(table):
            if objects is not None and table["name"].lower() != audit_log.AUDIT_LOG_TABLE:
                warnings.append(
                    f"`{table['name']}` is not audited: its comment says {audit_log.OPT_OUT_MARK}."
                )
            continue
        chosen.append(table)
    return chosen


@plugin_function(
    "msmCoreExt.generateAuditLogTriggers",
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
def generate_audit_log_triggers(schema_project_path, objects=None, row_id_type=None, file_name=None):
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
    api = _api()
    warnings = []
    if row_id_type is not None and row_id_type not in audit_log.ROW_ID_TYPES:
        raise ValueError(
            f"The row id type must be one of {', '.join(audit_log.ROW_ID_TYPES)}, not {row_id_type}."
        )
    snapshot = api.get_schema_snapshot(schema_project_path)
    # The selection and the trigger names are checked before the audit_log
    # table is added: a run refused later would leave it behind
    audit_log.triggers_sql(selected_tables(snapshot, objects, []))
    table = audit_log.find_table(snapshot, audit_log.AUDIT_LOG_TABLE)
    if table is None:
        api.apply_statements(
            schema_project_path,
            [audit_log.audit_log_table_sql(row_id_type or audit_log.DEFAULT_ROW_ID_TYPE)],
            expect=[{"kind": "table", "name": audit_log.AUDIT_LOG_TABLE}],
        )
        snapshot = api.get_schema_snapshot(schema_project_path)
        table = audit_log.find_table(snapshot, audit_log.AUDIT_LOG_TABLE)
    id_type = audit_log.row_id_type(table) or audit_log.DEFAULT_ROW_ID_TYPE
    if row_id_type is not None and audit_log.base_type(row_id_type) != audit_log.base_type(id_type):
        warnings.append(
            f"The audit_log table has row ids of type {id_type}, which it keeps; "
            f"change its CREATE TABLE to use {row_id_type}."
        )

    tables = selected_tables(snapshot, objects, warnings)
    sql = audit_log.triggers_sql(tables, id_type, audit_log.generated_row_ids(table), warnings)

    state = api.get_state(schema_project_path) or {}
    file_name = file_name or state.get("file") or DEFAULT_FILE_NAME
    api.write_generated_part(
        schema_project_path, SECTION_ID, file_name, sql, title="Audit log TRIGGERs"
    )
    if state.get("file") != file_name:
        if state.get("file"):
            # The earlier file is still included in the section and creates
            # the same triggers: msm does not take it out
            warnings.append(
                f"The triggers now go into sections/{file_name}; sections/{state['file']} still "
                "holds those of the earlier runs: remove its SOURCE line from Section "
                f"{SECTION_ID} and the file."
            )
        api.set_state(schema_project_path, {**state, "file": file_name})
    names = [t["name"] for t in tables]
    return {
        "message": f"{len(names)} table(s) audited: {3 * len(names)} trigger(s) in sections/{file_name}.",
        "warnings": warnings,
        "tables": names,
    }
