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

"""The deployment check of referenced schemas (deploy_schema's
check_references): before a version's scripts run, the other schemas'
tables, views and columns its foreign keys and views name must be on the
server. Section 010 turns the foreign key checks off, so without it a
deployment succeeds without them.

What the version references is read from the msm-catalog/1 row in Section
160 of its release file (no mariadb-lsp): the targets of the foreign keys
into other schemas (schema, table, columns) and the other schemas' tables
and views its views read. Routine, trigger and event bodies are not
checked: the catalog does not tell what they read.
"""

import os
from typing import Optional

from msm_plugin.lib import core, diagrams, references, script_format

# msm.project.json's setting: whether deploy_schema checks by default
SETTING = "checkReferences"

# The server's own schemas: never a project's dependency, and some only
# visible with privileges a deploying account need not have
_SYSTEM_SCHEMAS = ("information_schema", "performance_schema", "mysql", "sys")


def setting(project_settings: dict) -> bool:
    """The project's `checkReferences`: False where it has none.

    Raises:
        ValueError: For a value but true, false or null.
    """
    value = project_settings.get(SETTING)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"`{SETTING}` must be true or false, or null to remove it.")
    return value is True


def stored_release_catalog(
    schema_project_path: str, file_name: str, version: str, substitution_values: dict,
) -> Optional[dict]:
    """The catalog (msm-catalog/1) a released version stores in the diagrams
    VIEW of its version file, the substitution values put in as the scripts
    get them; None for a release without one (made by an msm from before it
    wrote one, or without its version file). Read without mariadb-lsp, unlike
    live_compare's outlined release catalogs.

    Raises:
        ValueError: For a diagrams VIEW msm cannot read.
    """
    # Imported here: they import management, which imports this module
    from msm_plugin.lib import live_compare, modeling, rest_removal

    path = rest_removal.released_version_file(schema_project_path, file_name, version)
    if path is None:
        return None
    with open(path, "r", encoding="utf-8") as f:
        script = script_format.normalize_line_breaks(f.read())
    rows = modeling.view_rows(
        script_format.get_script_sections(script), os.path.dirname(path),
        (diagrams.SCHEMA_FORMAT, diagrams.DIAGRAM_FORMAT),
    )
    catalog = next(
        (row["document"] for row in rows if row["format"] == diagrams.CATALOG_FORMAT), None
    )
    # Put into the parsed catalog, not the script's text: a value with a
    # quote or a backslash would break the VIEW's literals or their JSON
    return None if catalog is None else live_compare._substituted(catalog, substitution_values)


def referenced_objects(catalog: dict, own_schemas: tuple) -> dict:
    """What a catalog needs of other schemas: {schema: {table: {"columns":
    {column}, "by": [what needs it]}}}, the names as the catalog writes
    them; the own schemas' (own_schemas, case ignored) left out."""

    def other(schema) -> Optional[str]:
        if not isinstance(schema, str) or not schema:
            return None
        if schema.lower() in _SYSTEM_SCHEMAS:
            return None
        return None if any(diagrams.same_name(schema, own) for own in own_schemas) else schema

    needed = {}

    def need(schema: str, table: str, columns: list, by: str) -> None:
        entry = needed.setdefault(schema, {}).setdefault(table, {"columns": set(), "by": []})
        entry["columns"].update(column for column in columns if isinstance(column, str))
        if by not in entry["by"]:
            entry["by"].append(by)

    for table in catalog.get("tables") or []:
        for key in table.get("foreign_keys") or []:
            target = key.get("references") or {}
            schema = other(target.get("schema"))
            if schema and isinstance(target.get("table"), str):
                label = f"the foreign key `{key.get('name') or ''}` of `{table.get('name')}`"
                need(schema, target["table"], target.get("columns") or [], label)
    for view in catalog.get("views") or []:
        for read in view.get("reads") or []:
            schema = other(read.get("schema"))
            if schema and isinstance(read.get("name"), str):
                need(schema, read["name"], [], f"the view `{view.get('name')}`")
    return needed


def _server_columns(session, schema: str) -> Optional[dict]:
    """{lower-cased table or view name: {lower-cased column}} of a schema on
    the server; None where it has no schema of that name (or this account
    cannot see it)."""
    rows = core.MsmDbExec(
        "SELECT TABLE_NAME AS t, COLUMN_NAME AS c FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = ?"
    ).exec(session, [schema]).items
    if not rows and not core.db_schema_exists(session, schema):
        return None
    found = {}
    for row in rows:
        found.setdefault(str(row["t"]).lower(), set()).add(str(row["c"]).lower())
    return found


def missing_references(session, needed: dict) -> list:
    """What of `needed` (referenced_objects) the server lacks: (schema, text)
    for a schema, a table or view, or columns of one."""
    missing = []
    for schema, tables in needed.items():
        found = _server_columns(session, schema)
        if found is None:
            missing.append((schema, f"the schema `{schema}`"))
            continue
        for table, entry in tables.items():
            columns = found.get(table.lower())
            by = ", ".join(entry["by"])
            if columns is None:
                missing.append((schema, f"`{schema}`.`{table}` (needed by {by})"))
                continue
            lacking = sorted(column for column in entry["columns"] if column.lower() not in columns)
            if lacking:
                names = ", ".join(f"`{column}`" for column in lacking)
                missing.append(
                    (schema, f"the column(s) {names} of `{schema}`.`{table}` (needed by {by})")
                )
    return missing


def check_references(
    session, schema_project_path: str, settings: dict, version: str, schema_name: str,
    substitution_values: dict,
) -> Optional[str]:
    """Checks that the server has what the version references in other
    schemas.

    Returns:
        A warning where the release has no catalog to check with; None
        where the check passed.

    Raises:
        ValueError: Naming what is missing.
    """
    catalog = stored_release_catalog(
        schema_project_path, settings.get("schemaFileName"), version, substitution_values
    )
    if catalog is None:
        return (
            f"The release {version} has no catalog (its diagrams VIEW has no "
            f"{diagrams.CATALOG_FORMAT} row: it was made by an older msm), so its references "
            "to other schemas were not checked."
        )
    needed = referenced_objects(catalog, (schema_name, catalog.get("schema") or ""))
    missing = missing_references(session, needed)
    if not missing:
        return None
    linked = {
        dependency.schema.lower(): references.linked_project_path(
            schema_project_path, dependency
        )
        for dependency in references.dependencies(settings) if dependency.project is not None
    }
    hints = sorted({
        f" Deploy the linked project `{linked[schema.lower()]}` of `{schema}` first."
        for schema, _ in missing if schema.lower() in linked
    })
    raise ValueError(
        f"The deployment of `{schema_name}` version {version} needs what the server does not "
        f"have: {'; '.join(text for _, text in missing)}." + "".join(hints)
        + " Make them first, or deploy without check_references."
    )
