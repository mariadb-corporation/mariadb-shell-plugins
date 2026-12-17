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

"""The audit log extension's run: msm_plugin.lib.extension_api calls around audit_log."""

from msm_audit_log_plugin import audit_log

DEFAULT_FILE_NAME = "150-50_audit_log_triggers.sql"
SECTION_ID = "150"


def _api():
    # Imported at call time: when this plugin is installed on its own, the
    # shell may load it before msm_plugin
    from msm_plugin.lib import extension_api

    return extension_api


def selected_tables(snapshot: dict, objects, warnings: list) -> list:
    """The tables to audit: those named, in their order, else every table
    the script creates; never one that opts out (audit_log.opts_out)."""
    names = None if objects is None else (objects.get("tables") or [])
    if names is None:
        tables = list(snapshot.get("tables", []))
    else:
        tables, unknown = [], []
        for name in names:
            table = audit_log.find_table(snapshot, name)
            (unknown.append(name) if table is None else tables.append(table))
        if unknown:
            raise ValueError(f"The schema has no table {', '.join(unknown)}.")
    chosen = []
    for table in tables:
        if audit_log.opts_out(table):
            if names is not None and table["name"].lower() != audit_log.AUDIT_LOG_TABLE:
                warnings.append(
                    f"`{table['name']}` is not audited: its comment says {audit_log.OPT_OUT_MARK}."
                )
            continue
        chosen.append(table)
    return chosen


def generate_triggers(schema_project_path, objects=None, row_id_type=None, file_name=None) -> dict:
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
