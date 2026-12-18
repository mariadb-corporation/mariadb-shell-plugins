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

"""The audit log of a schema: its table and the triggers that fill it.

Pure Python, no shell imports: it works on an MSM schema snapshot
(msm-schema/1, what msm_plugin.lib.extension_api.get_schema_snapshot
returns). Ported from the MySQL Workbench plugin Audit_Log_Triggers_grt.py
of the MariaDB REST Service metadata schema, whose script it writes byte for
byte.

For each audited table three triggers, AFTER INSERT, AFTER UPDATE and AFTER
DELETE, write one row into `audit_log` with the table's name, the kind of
change, the old and the new row as JSON objects of its columns, the row's
id, the session user and the time. A column's value goes into the JSON as
it is, except:

* BLOB and TEXT columns are left out (too large for an audit row);
* a BIT(1) column becomes 1 or 0;
* a BINARY or VARBINARY column becomes its hex digits after `0x`.

The row id is the first column of the table's primary key, converted to the
type of `audit_log`'s row id columns (ROW_ID_TYPES); a table without a
primary key logs NULL. Where those columns are generated (from the JSON),
the triggers leave them out.

A table whose comment contains `no_audit_log` is never audited, and
`audit_log` itself neither.
"""

AUDIT_LOG_TABLE = "audit_log"
OPT_OUT_MARK = "no_audit_log"
TRIGGER_SUFFIX = "_AUDIT_LOG"

# The types the row id columns of a new audit_log table can have
ROW_ID_TYPES = ("UUID", "BIGINT", "VARCHAR(255)")
DEFAULT_ROW_ID_TYPE = "UUID"

_INTEGER_TYPES = ("TINYINT", "SMALLINT", "MEDIUMINT", "INT", "INTEGER", "BIGINT")
_MAX_NAME_LENGTH = 64


def _upper_type(column: dict) -> str:
    return (column.get("type") or "").upper()


def base_type(type_text: str) -> str:
    """A column type's name without its length and attributes, upper-cased:
    VARCHAR for `varchar(255) not null`."""
    return type_text.upper().split("(")[0].split(" ")[0]


def _is_plain_name(name: str) -> bool:
    return bool(name) and all(c.isascii() and (c.isalnum() or c in "_$") for c in name) \
        and not name.isdigit()


def column_reference(prefix: str, name: str) -> str:
    """OLD.<column> / NEW.<column>, the name quoted where it has to be."""
    return f"{prefix}.{name}" if _is_plain_name(name) else f"{prefix}.`{name.replace('`', '``')}`"


def _string(text: str) -> str:
    """A double-quoted SQL string, as the triggers write names."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _quoted(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def table_comment(table: dict) -> str:
    return ((table.get("options") or {}).get("comment")) or ""


def opts_out(table: dict) -> bool:
    """Whether a table is never audited: audit_log itself, or a comment with no_audit_log."""
    return table["name"].lower() == AUDIT_LOG_TABLE or OPT_OUT_MARK in table_comment(table)


def find_table(snapshot: dict, name: str):
    return next((table for table in snapshot.get("tables", []) if table["name"].lower() == name.lower()), None)


def row_id_type(audit_log: dict):
    """The type of an audit_log table's row id columns, upper-cased; None
    where it has none."""
    column = next((c for c in audit_log.get("columns", []) if c["name"].lower() == "old_row_id"), None)
    return _upper_type(column) if column is not None else None


def generated_row_ids(audit_log: dict) -> bool:
    """Whether an audit_log table's row id columns are generated columns."""
    column = next((c for c in audit_log.get("columns", []) if c["name"].lower() == "old_row_id"), None)
    return column is not None and bool(column.get("generated"))


def audit_log_table_sql(id_type: str = DEFAULT_ROW_ID_TYPE) -> str:
    """The CREATE TABLE of a new audit_log table."""
    if id_type not in ROW_ID_TYPES:
        raise ValueError(f"The row id type must be one of {', '.join(ROW_ID_TYPES)}, not {id_type}.")
    return f"""CREATE TABLE IF NOT EXISTS `audit_log` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `table_name` VARCHAR(255) NOT NULL,
  `dml_type` ENUM('INSERT', 'UPDATE', 'DELETE') NOT NULL,
  `old_row_data` JSON NULL,
  `new_row_data` JSON NULL,
  `changed_by` VARCHAR(255) NOT NULL,
  `changed_at` TIMESTAMP(6) NOT NULL,
  `old_row_id` {id_type} NULL,
  `new_row_id` {id_type} NULL,
  PRIMARY KEY (`id`),
  INDEX `idx_table_name` (`table_name` ASC),
  INDEX `idx_changed_at` (`changed_at` ASC),
  INDEX `idx_changed_by` (`changed_by` ASC),
  INDEX `idx_new_row_id` (`new_row_id` ASC),
  INDEX `idx_old_row_id` (`old_row_id` ASC))
ENGINE = InnoDB;"""


def _primary_key_column(table: dict):
    primary = next((index for index in table.get("indexes", []) if index.get("kind") == "primary"), None)
    if primary is None:
        primary = next((
            {"columns": [column["name"]]} for column in table.get("columns", [])
            if column.get("primary_key")
        ), None)
    if not primary or not primary.get("columns"):
        return None
    name = primary["columns"][0]
    return next((c for c in table.get("columns", []) if c["name"].lower() == name.lower()), None)


def row_id_value(prefix: str, table: dict, id_type: str, warnings: list) -> str:
    """The row id a trigger logs: the first primary key column, as id_type takes it."""
    column = _primary_key_column(table)
    if column is None:
        return "NULL"
    reference = column_reference(prefix, column["name"])
    key_type = base_type(_upper_type(column))
    target = base_type(id_type or DEFAULT_ROW_ID_TYPE)
    if target == "UUID":
        if key_type == "UUID":
            return reference
        if key_type in _INTEGER_TYPES:
            # An integer key is stored as a UUID with the number in its low
            # bytes, so MariaDB does not reject the value.
            return f"CAST(LPAD(HEX({reference}), 32, '0') AS UUID)"
    elif target in _INTEGER_TYPES:
        if key_type in _INTEGER_TYPES:
            return reference
    else:
        return reference
    message = (
        f"The primary key `{column['name']}` of `{table['name']}` ({column.get('type')}) does "
        f"not fit the audit log's row ids ({id_type}): its rows are logged without an id."
    )
    if message not in warnings:
        warnings.append(message)
    return "NULL"


def _json_members(prefix: str, table: dict) -> str:
    rows = ""
    for column in table.get("columns", []):
        data_type = _upper_type(column)
        if "BLOB" in data_type or "TEXT" in data_type:
            continue
        name, reference = column["name"], column_reference(prefix, column["name"])
        if "BIT(1)" in data_type:
            value = f"IF({reference}, 1, 0)"
        elif "BINARY" in data_type:
            value = f'CONCAT("0x", HEX({reference}))'
        else:
            value = reference
        rows += f'{" ":12}{_string(name)}, {value},\n'
    return rows[:-2] + "),"


def trigger_names(table_name: str) -> list:
    return [f"{table_name}_AFTER_{event}{TRIGGER_SUFFIX}" for event in ("INSERT", "UPDATE", "DELETE")]


def triggers_sql(tables: list, id_type: str = DEFAULT_ROW_ID_TYPE, generated_ids: bool = False,
                 warnings: list = None) -> str:
    """The script of the audit log triggers of tables, in their order.

    Args:
        tables: The tables of the snapshot to audit.
        id_type: The type of audit_log's row id columns.
        generated_ids: Whether those columns are generated (then not written).
        warnings: Where warnings about row ids go.

    Returns:
        The script, its own DELIMITER %% block.
    """
    warnings = [] if warnings is None else warnings
    sql_script = """-- -----------------------------------------------------
-- Create audit_log triggers

"""
    sql_script += "DELIMITER %%\n\n"
    trigger_footer = """
        SESSION_USER(),
        CURRENT_TIMESTAMP
    );
END%%"""
    insert_header = """
    INSERT INTO `audit_log` (
        table_name, dml_type, old_row_data, new_row_data"""
    if not generated_ids:
        insert_header += ", old_row_id, new_row_id"
    insert_header += """, changed_by, changed_at)
    VALUES ("""

    def head(trigger, event, on, table_string, first):
        return (
            f"DROP TRIGGER IF EXISTS {trigger}%%\n"
            f"CREATE TRIGGER {trigger}\n"
            f"    AFTER {event} ON {on} FOR EACH ROW\nBEGIN{insert_header}\n"
            f'{" ":8}{table_string},\n{" ":8}"{event}",\n{first}'
        )

    for table in tables:
        name = table["name"]
        names = trigger_names(name)
        for trigger in names:
            if len(trigger) > _MAX_NAME_LENGTH:
                raise ValueError(
                    f"The trigger name {trigger} is longer than {_MAX_NAME_LENGTH} characters: "
                    f"the table `{name}` cannot be audited."
                )
        insert_name, update_name, delete_name = (_quoted(t) for t in names)
        on, table_string = _quoted(name), _string(name)

        insert_trigger = head(insert_name, "INSERT", on, table_string, f'{" ":8}NULL,\n{" ":8}JSON_OBJECT(\n')
        update_trigger = head(update_name, "UPDATE", on, table_string, f'{" ":8}JSON_OBJECT(\n')
        delete_trigger = head(delete_name, "DELETE", on, table_string, f'{" ":8}JSON_OBJECT(\n')
        old_rows = _json_members("OLD", table)
        new_rows = _json_members("NEW", table)
        old_row_id = row_id_value("OLD", table, id_type, warnings) + ","
        new_row_id = row_id_value("NEW", table, id_type, warnings) + ","

        insert_trigger += (
            new_rows
            + (f'\n{" ":8}NULL,\n{" ":8}{new_row_id}' if not generated_ids else "")
            + trigger_footer
        )
        update_trigger += (
            old_rows
            + f'\n{" ":8}JSON_OBJECT(\n'
            + new_rows
            + (f'\n{" ":8}{old_row_id}\n{" ":8}{new_row_id}' if not generated_ids else "")
            + trigger_footer
        )
        delete_trigger += (
            old_rows
            + f'\n{" ":8}NULL,'
            + (f'\n{" ":8}{old_row_id}\n{" ":8}NULL,' if not generated_ids else "")
            + trigger_footer
        )
        sql_script += insert_trigger + "\n\n" + update_trigger + "\n\n" + delete_trigger + "\n\n"
    sql_script += "DELIMITER ;\n"
    return sql_script
