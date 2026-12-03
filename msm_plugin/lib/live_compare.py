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

"""A schema on a server compared with what a project says it should be.

compare_live_schema reads the server's schema as a catalog
(live_schema.live_catalog) and compares it (schema_diff.compare_catalogs)
with the catalog of one of three sources:

- `deployed`: the catalog the deployment left in the schema itself, the
  msm-catalog/1 row of its msm_schema_diagrams VIEW. Tells what was changed
  on the server by hand since, and needs no project.
- `project`: the project's development snapshot, so what the development
  script would make of the schema.
- `release`: a released version file of the project, by default the
  version the server says it has.

Nothing is written, on the server or in the project.
"""

import os
from typing import Optional

from msm_plugin.lib import core, diagrams, live_schema, lsp, management, modeling, schema_diff
from msm_plugin.lib import script_format, source
from msm_plugin.lib.statements import quote_identifier

AGAINST = ("deployed", "project", "release")

# The members of a catalog msm's own objects are left out of, as
# live_schema's listing leaves them out
_OWN_OBJECT_KINDS = ("views", "routines")


def _without_own_objects(catalog: dict) -> dict:
    """The catalog without msm's own views and routines (msm_*): each
    deployment makes them, and the version view differs by design."""
    return {
        key: [item for item in value
              if not str(item.get("name", "")).lower().startswith(live_schema.MSM_PREFIX)]
        if key in _OWN_OBJECT_KINDS else value
        for key, value in catalog.items()
    }


def _substituted(value, values: dict):
    """A catalog value with the project's substitution placeholders
    replaced in every text of it, as a deployment replaces them in the
    script before it runs."""
    if isinstance(value, str):
        return management.apply_substitutions(value, values)
    if isinstance(value, dict):
        return {key: _substituted(member, values) for key, member in value.items()}
    if isinstance(value, list):
        return [_substituted(member, values) for member in value]
    return value


def _project_substitutions(schema_project_path: str, substitutions: Optional[dict]) -> dict:
    return management.resolve_substitutions(
        management.get_project_settings(schema_project_path), substitutions
    )


def _server_version(session, schema: str) -> Optional[str]:
    """The version msm deployed of a schema, or None where it has none."""
    try:
        return "%d.%d.%d" % tuple(core.get_db_schema_version(session, schema))
    except Exception:
        return None


def _deployed_catalog(session, schema: str) -> dict:
    """The catalog a deployment left in the schema's diagrams VIEW.

    Raises:
        ValueError: Where the schema has no such VIEW, or one without a
            catalog (deployed by an msm from before it wrote one).
    """
    view = f"{quote_identifier(schema)}.{quote_identifier(diagrams.DIAGRAMS_VIEW)}"
    try:
        rows = core.MsmDbExec(
            f"SELECT `format`, `document` FROM {view} WHERE `format` IN (?, ?)"
        ).exec(session, [diagrams.CATALOG_FORMAT, diagrams.SCHEMA_FORMAT]).items
    except Exception as e:
        raise ValueError(
            f"The schema `{schema}` has no `{diagrams.DIAGRAMS_VIEW}` view that can be read "
            f"({e}), so it holds no catalog to compare with: it was not deployed by msm. "
            "Compare it with a project or one of its releases instead."
        ) from e
    document = next(
        (row["document"] for row in rows if row["format"] == diagrams.CATALOG_FORMAT), None
    )
    if document is None:
        old = any(row["format"] == diagrams.SCHEMA_FORMAT for row in rows)
        raise ValueError(
            f"The `{diagrams.DIAGRAMS_VIEW}` view of the schema `{schema}` has no catalog "
            f"({diagrams.CATALOG_FORMAT})"
            + (": it was deployed by an msm from before it wrote one" if old else "")
            + ". Deploy the schema again with this msm, or compare it with a project or "
            "one of its releases instead."
        )
    if isinstance(document, (bytes, bytearray)):
        document = document.decode("utf-8")
    return document if isinstance(document, dict) else _json(str(document), schema)


def _json(text: str, schema: str) -> dict:
    import json

    try:
        document = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(
            f"The catalog in the `{diagrams.DIAGRAMS_VIEW}` view of the schema `{schema}` is "
            f"not JSON: {e}"
        ) from e
    if not isinstance(document, dict):
        raise ValueError(
            f"The catalog in the `{diagrams.DIAGRAMS_VIEW}` view of the schema `{schema}` is "
            "not a JSON object."
        )
    return document


def _project_catalog(schema_project_path: str) -> tuple:
    """(catalog, whether the snapshot it is made from is current) of a
    project's development snapshot.

    Raises:
        ValueError: Where the project has no snapshot.
    """
    project = modeling._Project.load(schema_project_path)
    snapshot = modeling._schema_row(modeling._rows(project))
    if snapshot is None:
        raise ValueError(
            "The project has no schema snapshot yet, so there is nothing to compare with: "
            "make it with msm.updateSchemaDefinition."
        )
    return (
        diagrams.catalog_document(snapshot["document"]),
        modeling._snapshot_is_current(project, snapshot),
    )


def _release_catalog(schema_project_path: str, version: str, lsp_path: Optional[str]) -> tuple:
    """(catalog, warnings) of a released version file of a project, read as
    the development snapshot is: Section 160 left out.

    Raises:
        ValueError: Where the project has no such release, or without the
            mariadb-lsp binary.
    """
    settings = management.get_project_settings(schema_project_path)
    file_name = f"{settings.get('schemaFileName')}_{version}.sql"
    path = os.path.join(schema_project_path, "releases", "versions", file_name)
    if not os.path.isfile(path):
        released = ", ".join(
            "%d.%d.%d" % tuple(each) for each in management.get_released_versions(schema_project_path)
        )
        raise ValueError(
            f"The project has no release {version} (`releases/versions/{file_name}`); "
            f"its releases: {released or 'none'}."
        )
    binary = lsp.require_lsp(lsp_path)
    with open(path, "r", encoding="utf-8") as f:
        script = script_format.normalize_line_breaks(f.read())
    section = script_format.get_script_sections(script).get(modeling.DIAGRAMS_SECTION_ID)
    if section is not None:
        start = section["start_position"] + section["sql_start"]
        end = section["end_position"]
        script = script[:start] + "\n" * script.count("\n", start, end) + script[end:]
    folder = os.path.dirname(path)
    # Expanded first, so every include is checked before the binary reads it
    source.expand_source_directives(script, folder)
    outlined = lsp.outline(binary, script, folder)
    warnings = [
        f"A statement of `{file_name}` was not read, so what it defines is not compared: "
        + (note["message"] if "source" in note or "start" not in note
           else f"line {note['start']['line'] + 1}: {note['message']}")
        for note in diagrams.unread_statements(outlined)
    ]
    document = diagrams.schema_document_from_outline(
        outlined, management.get_effective_schema_name(settings), [file_name], ""
    )
    return diagrams.catalog_document(document), warnings


def compare_live_schema(
    session,
    schema: str,
    against: str = "deployed",
    version: Optional[str] = None,
    schema_project_path: Optional[str] = None,
    lsp_path: Optional[str] = None,
    substitutions: Optional[dict] = None,
) -> dict:
    """Compares a schema on a server with what it should be.

    Args:
        session: The session to the server.
        schema: The schema on the server.
        against: What to compare it with: `deployed` (the catalog its
            deployment left in its msm_schema_diagrams VIEW), `project`
            (the project's development snapshot) or `release` (a released
            version of the project).
        version: With `release`, the version; by default the one the
            server says the schema has (its msm_schema_version).
        schema_project_path: The project, for `project` and `release`.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.
        substitutions: With `project` and `release`, the values the schema
            was deployed with for the project's substitutions, as
            deploy_schema takes them; their defaults where left out.

    Returns:
        {schema, against, version: the version msm deployed of the schema
        or None, expected_version: the release compared with (`release`
        only), snapshot_current: whether the project's snapshot was made
        from its development script as it is (`project` only), diff:
        schema_diff.compare_catalogs' result without its `uncertain`,
        `added` being what only the server has, equal: diff.equal,
        uncertain: the texts that may only be rewritten by the server (a
        view's SELECT, an expression), as compare_catalogs lists them,
        warnings}.

    Raises:
        ValueError: For an unknown `against`, a schema the server does not
            have, an expected side that is missing (no catalog on the
            server, no snapshot, no such release, no project given), or
            without the mariadb-lsp binary.
    """
    if against not in AGAINST:
        raise ValueError(f"`against` must be one of {', '.join(AGAINST)}, not `{against}`.")
    if against != "deployed" and not schema_project_path:
        raise ValueError(f"Comparing with a {against} needs the project (schema_project_path).")
    if version is not None and against != "release":
        raise ValueError("A `version` is only given with `against` = `release`.")
    if not core.db_schema_exists(session, schema):
        raise ValueError(f"The server has no schema `{schema}`, or this account cannot see it.")

    result = {"schema": schema, "against": against, "version": _server_version(session, schema)}
    warnings = []
    if against == "deployed":
        expected = _deployed_catalog(session, schema)
    elif against == "project":
        # What msm warns about on its way to the snapshot (a damaged file) is told too
        with modeling.collected_warnings() as collected:
            expected, result["snapshot_current"] = _project_catalog(schema_project_path)
        warnings.extend(collected)
        if not result["snapshot_current"]:
            warnings.append(
                "The project's schema snapshot is not current: the development script changed "
                "since it was made. Make it again with msm.updateSchemaDefinition to compare "
                "with the script as it is."
            )
    else:
        version = version or result["version"]
        if version is None:
            raise ValueError(
                f"The schema `{schema}` has no msm_schema_version to tell its version by; "
                "give the `version` of the release to compare with."
            )
        result["expected_version"] = version
        expected, warnings = _release_catalog(schema_project_path, version, lsp_path)
    if against != "deployed":
        # The server has the script with its placeholders replaced
        expected = _substituted(
            expected, _project_substitutions(schema_project_path, substitutions)
        )

    actual, live_warnings = live_schema.live_catalog(session, schema, lsp_path)
    binary = lsp.find_lsp(lsp_path)
    if binary is not None and "column_types" not in _outline_features(binary):
        warnings.append(
            "This mariadb-lsp does not tell the server's spelling of a type (outline feature "
            "column_types), so types are compared as written: a type the server spells "
            "differently (BOOLEAN, SERIAL, ...) is reported as changed."
        )
    expected, actual = _without_own_objects(expected), _without_own_objects(actual)
    diff = schema_diff.compare_catalogs(expected, actual)
    result["uncertain"] = diff.pop("uncertain")
    result["diff"] = diff
    result["equal"] = diff["equal"]
    if result["uncertain"]:
        views = sum(1 for each in result["uncertain"] if each["kind"] == "views")
        warnings.append(
            f"{len(result['uncertain'])} text(s) are written differently on the server and "
            f"could not be told changed from rewritten ({views} view SELECT(s), "
            f"{len(result['uncertain']) - views} expression(s)): the server keeps only its "
            "own form of them. They are listed as `uncertain` and not counted as differences."
        )
    result["warnings"] = warnings + live_warnings
    return result


def _outline_features(binary: str) -> frozenset:
    try:
        return lsp.outline_features(binary)
    except lsp.LspError:
        return frozenset()


_AGAINST_TEXT = {
    "deployed": "the catalog its deployment left",
    "project": "the project's development snapshot",
}


def _short(value) -> str:
    text = "nothing" if value is None else " ".join(str(value).split())
    return text if len(text) <= 60 else text[:57] + "..."


def summary_lines(result: dict) -> list:
    """What compare_live_schema found, as lines to print: one for the
    whole, then one per object that differs."""
    against = _AGAINST_TEXT.get(
        result["against"], f"release {result.get('expected_version')} of the project"
    )
    version = f" (version {result['version']})" if result.get("version") else ""
    head = f"The schema `{result['schema']}`{version} compared with {against}: "
    diff = result["diff"]
    lines = []
    for kind in schema_diff.DIFF_KINDS:
        what = kind[:-1]
        lines += [f"  {what} `{name}`: only on the server" for name in diff[kind]["added"]]
        lines += [f"  {what} `{name}`: missing on the server" for name in diff[kind]["dropped"]]
        for changed in diff[kind]["changed"]:
            if kind != "tables":
                parts = [
                    f"{change['member']} ({_short(change['expected'])} -> {_short(change['actual'])})"
                    for change in changed["changes"]
                ]
            else:
                parts = [
                    f"option {change['member']} "
                    f"({_short(change['expected'])} -> {_short(change['actual'])})"
                    for change in changed["options"]
                ]
                for part in schema_diff.TABLE_PARTS:
                    item = part[:-1].replace("_", " ").replace("indexe", "index")
                    of_part = changed[part]
                    parts += [f"{item} `{name}` only on the server" for name in of_part["added"]]
                    parts += [f"{item} `{name}` missing on the server" for name in of_part["dropped"]]
                    parts += [
                        f"{item} `{change['name']}` {change['member']} "
                        f"({_short(change['expected'])} -> {_short(change['actual'])})"
                        for change in of_part["changed"]
                    ]
                if changed["columns"]["reordered"]:
                    parts.append("columns in another order")
            lines.append(f"  {what} `{changed['name']}`: " + "; ".join(parts))
    if not lines:
        return [head + "no differences."]
    return [head + f"{len(lines)} object(s) differ."] + lines
