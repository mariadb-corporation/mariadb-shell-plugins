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

"""Two versions of a schema compared: a server's, a deployment's, a
project's development snapshot or one of its releases.

compare_schema compares (schema_diff.compare_catalogs) the catalog of an
`expected` side with that of an `actual` side:

- `deployed` (expected only): the catalog the deployment left in the
  schema itself, the msm-catalog/1 row of its msm_metadata VIEW (or of
  msm_schema_diagrams, the VIEW's name in older releases).
- `live` (actual only): the schema on the server, read by
  live_schema.live_catalog.
- `development`: the project's development snapshot.
- `x.y.z`: a released version file of the project; `release` (expected
  only) the one the server says the schema has, `previous` (expected only)
  the last release before the development version.

deployed against live tells what was changed on the server by hand since;
a release against development what the next release changes, with no
server at all. With `objects`, only the objects named are compared.

With `reference`, one of the project's referenced schemas (its
schemaDependencies) is compared instead: its development state, a stored
reference's file or a linked project's development snapshot (`development`),
with the schema of its name on the server (`live`).

Nothing is written, on the server or in the project.
"""

import json
import os
import re
import threading
from collections import OrderedDict
from typing import Optional

from msm_plugin.lib import core, diagrams, live_schema, lsp, management, modeling, reference_editing
from msm_plugin.lib import references, rest_removal, schema_diff, script_format, source
from msm_plugin.lib.statements import quote_identifier

# The sides besides a release's version (x.y.z)
EXPECTED = ("deployed", "release", "development", "previous")
ACTUAL = ("live", "development")

# The sides read from a server, the others from a project
_SERVER_SIDES = ("deployed", "live")

_VERSION = re.compile(r"\d+\.\d+\.\d+")


def needs(expected: Optional[str], actual: Optional[str], reference: Optional[str] = None) -> tuple:
    """(whether the server is needed, whether the project is) to compare
    two sides, their defaults (deployed, live; development with a
    reference) where left out."""
    sides = (expected or ("development" if reference else "deployed"), actual or "live")
    return (
        any(side in _SERVER_SIDES or side == "release" for side in sides),
        any(side not in _SERVER_SIDES for side in sides),
    )

# The members of a catalog msm's own objects are left out of (the live
# catalog has none: live_schema's listing leaves them out)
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


class NoCatalogError(ValueError):
    """The schema on the server holds no catalog of its deployment: no
    metadata VIEW, or one without a catalog row. A VIEW that cannot be read
    is a plain ValueError: whether it holds one is not known."""


# The server's error for a table or view that does not exist
_ER_NO_SUCH_TABLE = 1146


def _deployed_rows(session, schema: str) -> tuple:
    """(the name of the schema's metadata VIEW, its catalog and snapshot
    rows): the VIEW under its name of today where the schema has it, else
    under its old one, as a deployment of an older release left it.

    Raises:
        NoCatalogError: Where the schema has neither.
        ValueError: Where one could not be read (no privilege on it, say).
    """
    first_error, unreadable = None, False
    for name in diagrams.METADATA_VIEW_NAMES:
        view = f"{quote_identifier(schema)}.{quote_identifier(name)}"
        try:
            rows = core.MsmDbExec(
                f"SELECT `format`, `document` FROM {view} WHERE `format` IN (?, ?)"
            ).exec(session, [diagrams.CATALOG_FORMAT, diagrams.SCHEMA_FORMAT]).items
        except Exception as e:  # noqa: BLE001 - the other name is tried, then the first error told
            first_error = first_error or e
            unreadable = unreadable or getattr(e, "code", None) != _ER_NO_SUCH_TABLE
        else:
            return name, rows
    raise (ValueError if unreadable else NoCatalogError)(
        f"The schema `{schema}` has no `{diagrams.METADATA_VIEW}` view that can be read "
        f"({first_error}), nor a `{diagrams.OLD_METADATA_VIEW}` view as older releases made "
        "it, so it holds no catalog to compare with: it was not deployed by msm, or "
        "this account cannot read the view. Compare it with a project or one of its "
        "releases instead."
    ) from first_error


def _deployed_catalog(session, schema: str) -> dict:
    """The catalog a deployment left in the schema's metadata VIEW.

    Raises:
        ValueError: Where the schema has no such VIEW, or one without a
            catalog (deployed by an msm from before it wrote one).
    """
    view_name, rows = _deployed_rows(session, schema)
    document = next(
        (row["document"] for row in rows if row["format"] == diagrams.CATALOG_FORMAT), None
    )
    if document is None:
        old = any(row["format"] == diagrams.SCHEMA_FORMAT for row in rows)
        raise NoCatalogError(
            f"The `{view_name}` view of the schema `{schema}` has no catalog "
            f"({diagrams.CATALOG_FORMAT})"
            + (": it was deployed by an msm from before it wrote one" if old else "")
            + ". Deploy the schema again with this msm, or compare it with a project or "
            "one of its releases instead."
        )
    if isinstance(document, (bytes, bytearray)):
        document = document.decode("utf-8")
    if not isinstance(document, dict):
        where = f"The catalog in the `{view_name}` view of the schema `{schema}`"
        try:
            document = json.loads(str(document))
        except json.JSONDecodeError as e:
            raise ValueError(f"{where} is not JSON: {e}") from e
        if not isinstance(document, dict):
            raise ValueError(f"{where} is not a JSON object.")
    return document


def _project_catalog(schema_project_path: str) -> tuple:
    """(catalog, whether the snapshot it is made from is current, the
    snapshot's source_hash) of a project's development snapshot.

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
        snapshot["document"].get("source_hash"),
    )


# The catalogs of release files, by what made them (the file's path and
# expanded text, the binary, the schema name): compare_schema runs again for
# each edit of a diagram that shows its drift, and a release file can be long
_RELEASE_CATALOGS = OrderedDict()
_RELEASE_CATALOGS_KEPT = 8
# MCP tools run in worker threads, so the cache is changed under a lock
_RELEASE_CATALOGS_LOCK = threading.Lock()


def _release_script(schema_project_path: str, version: str) -> tuple:
    """(path, script, expanded script, schema name) of a released version
    file of a project: its text with Section 160 blanked, as the development
    snapshot is read, and that text with its includes expanded.

    Raises:
        ValueError: Where the project has no such release.
    """
    settings = management.get_project_settings(schema_project_path)
    path = rest_removal.released_version_file(
        schema_project_path, settings.get("schemaFileName"), version
    )
    if path is None:
        released = ", ".join(
            core.convert_version_list_to_str(each)
            for each in management.get_released_versions(schema_project_path)
        )
        raise ValueError(
            f"The project has no release {version} (`releases/versions/"
            f"{settings.get('schemaFileName')}_{version}.sql`); "
            f"its releases: {released or 'none'}."
        )
    with open(path, "r", encoding="utf-8") as f:
        script = script_format.normalize_line_breaks(f.read())
    script = modeling.blank_diagrams_section(script, script_format.get_script_sections(script))
    expanded, _ = source.expand_source_directives(script, os.path.dirname(path))
    return path, script, expanded, management.get_effective_schema_name(settings)


def release_hash(schema_project_path: str, version: str) -> str:
    """The source_hash of a released version file as _release_catalog reads
    it (Section 160 blanked, the includes expanded): what a deployment
    fingerprint records of the release it deployed.

    Raises:
        ValueError: Where the project has no such release.
    """
    return diagrams.source_hash(_release_script(schema_project_path, version)[2])


def _release_catalog(schema_project_path: str, version: str, lsp_path: Optional[str]) -> tuple:
    """(catalog, warnings) of a released version file of a project, read as
    the development snapshot is: Section 160 left out. Outlined once per
    content of the file (its includes in it) and binary; the catalog is
    shared with later calls, so it is only read, never changed.

    Raises:
        ValueError: Where the project has no such release, or without the
            mariadb-lsp binary.
    """
    # Expanded first, so every include is checked before the binary reads it, cached or not
    path, script, expanded, schema_name = _release_script(schema_project_path, version)
    file_name = os.path.basename(path)
    folder = os.path.dirname(path)
    binary = lsp.require_lsp(lsp_path)
    key = (
        os.path.realpath(path), binary, os.stat(binary).st_mtime_ns, schema_name,
        diagrams.source_hash(expanded),
    )
    with _RELEASE_CATALOGS_LOCK:
        made = _RELEASE_CATALOGS.get(key)
        if made is not None:
            _RELEASE_CATALOGS.move_to_end(key)
    if made is None:
        outlined = lsp.outline(binary, script, folder)
        warnings = [
            f"A statement of `{file_name}` was not read, so what it defines is not compared: "
            + diagrams.unread_note_text(note)
            for note in diagrams.unread_statements(outlined)
        ]
        document = diagrams.schema_document_from_outline(outlined, schema_name, [file_name], "")
        made = (diagrams.catalog_document(document), warnings)
        with _RELEASE_CATALOGS_LOCK:
            _RELEASE_CATALOGS[key] = made
            while len(_RELEASE_CATALOGS) > _RELEASE_CATALOGS_KEPT:
                _RELEASE_CATALOGS.popitem(last=False)
    catalog, warnings = made
    return catalog, list(warnings)


def _reference_catalog(project, dependency: references.Dependency,
                       lsp_path: Optional[str]) -> tuple:
    """(catalog, warnings, source_hash) of one of a project's referenced
    schemas: its development state, read now as the project's snapshot
    reads it (the snapshot's entry where that is current). Nothing is
    written. The source_hash is the entry's: of a stored reference's file,
    or a linked project's development hash (its snapshot's when current).

    Raises:
        ValueError: For a stored reference without its file, or one that
            cannot be read.
    """
    previous = None
    if project.snapshot_text is not None:
        try:
            snapshot = diagrams.load_snapshot(project.snapshot_text, project.snapshot_file)
            previous = diagrams.referenced_entries(snapshot).get(dependency.schema.lower())
        except ValueError:
            pass  # Damaged or of another version: read anew
    with modeling.collected_warnings() as warnings:
        try:
            entry = modeling.read_referenced_schema(project, dependency, previous, lsp_path)
        except (ValueError, OSError) as e:
            raise ValueError(
                f"The referenced schema `{dependency.schema}` could not be read: {e}"
            ) from e
    if dependency.project is None and entry.get("source_hash") is None:
        raise ValueError(
            f"The stored reference of `{dependency.schema}` has no file yet "
            f"(`{references.reference_file_member(dependency.schema)}`): store its tables "
            "from the server with msm.import_schema_reference first."
        )
    catalog = diagrams.catalog_document(
        {"schema": dependency.schema,
         **{kind: entry.get(kind) or [] for kind in diagrams.SCHEMA_OBJECT_KINDS}}
    )
    if dependency.project is not None:
        # The server has the linked project's script deployed with its
        # placeholders replaced, by their defaults as far as msm can tell
        values = management.resolve_substitutions(management.get_project_settings(
            references.linked_project_path(project.path, dependency)
        ))
        if values:
            catalog = _substituted(catalog, values)
    return _without_own_objects(catalog), list(warnings), entry.get("source_hash")


def _held_objects(catalog: dict, objects: Optional[dict]) -> dict:
    """`objects` (checked) for a stored reference: the objects it holds, of
    those named where objects is given; no routines, triggers or events."""
    wanted = schema_diff.wanted_names(objects) if objects is not None else None
    held = {kind: [] for kind in schema_diff.DIFF_KINDS}
    for kind in reference_editing.REFERENCE_MEMBERS:
        held[kind] = [
            item["name"] for item in catalog.get(kind) or []
            if wanted is None or schema_diff.is_wanted(wanted, kind, item["name"])
        ]
    return held


def _previous_release(schema_project_path: str) -> str:
    """The last release of a project before its development version.

    Raises:
        ValueError: Where it has none.
    """
    development = management.get_schema_development_version(schema_project_path)
    before = core.convert_version_str_to_list(development)
    earlier = [
        version for version in management.get_released_versions(schema_project_path)
        if list(version) < before
    ]
    if not earlier:
        raise ValueError(
            f"The project has no release before its development version {development}, so "
            "there is no previous release to compare with."
        )
    return core.convert_version_list_to_str(max(earlier))


def _settled(
    uncertain: list, expected: dict, actual: dict, binary: str, warnings: list,
) -> Optional[dict]:
    """The verdicts on the uncertain texts of a comparison, from the
    canonical keys of both texts of each by the binary, which has the
    command. None where it failed, which is told in `warnings`."""
    request = schema_diff.canonical_request(
        uncertain, expected, actual, lsp.canonical_kinds(binary)
    )
    if request is None:
        return {}
    try:
        return schema_diff.verdicts(uncertain, lsp.canonical_keys(binary, request))
    except lsp.LspError as e:
        warnings.append(f"The uncertain texts could not be keyed: {e}")
        return None


def _live_context(
    session, schema: str, live: dict, listed: dict, expected: dict, uncertain: list,
    lsp_path: Optional[str],
) -> dict:
    """The live catalog of a comparison of some objects (its schema's
    listing `listed`), with what the canonical request needs besides to
    resolve the names of its uncertain texts: the tables and views the
    uncertain views read, through the views of either side, read from the
    server now in one go, and the schema's procedures and functions by name
    and kind, from the listing. Not compared."""
    uncertain_views = {each["name"].lower() for each in uncertain if each["kind"] == "views"}
    views = [
        view for view in (live.get("views") or []) + (expected.get("views") or [])
        if str(view.get("name")).lower() in uncertain_views
    ]
    have = {
        str(item.get("name")).lower()
        for item in (live.get("tables") or []) + (live.get("views") or [])
    }
    context = dict(live)
    for kind in ("tables", "views"):
        context[kind] = list(live.get(kind) or [])
    # A view read now may read others again that neither catalog had
    names = sorted(schema_diff.view_reads(views, live, expected) - have)
    while names:
        extra, _ = live_schema.live_catalog(
            session, schema, lsp_path, {"tables": names, "views": names, "triggers": []}, listed
        )
        for kind in ("tables", "views"):
            context[kind] += extra.get(kind) or []
        have |= set(names)
        names = sorted(schema_diff.view_reads(views, context, expected) - have)
    named = {str(routine.get("name")).lower() for routine in live.get("routines") or []}
    context["routines"] = list(live.get("routines") or []) + [
        {"name": item["name"], "kind": kind[:-1]}
        for kind in ("procedures", "functions") for item in listed[kind]
        if item["name"].lower() not in named
    ]
    return context


def _checked_side(name: str, side: str, sides: tuple) -> str:
    if side in sides or _VERSION.fullmatch(side):
        return side
    raise ValueError(
        f"`{name}` must be one of {', '.join(sides)} or a release's version (x.y.z), "
        f"not `{side}`."
    )


def compare_schema(
    session=None,
    schema: Optional[str] = None,
    expected: Optional[str] = None,
    actual: Optional[str] = None,
    schema_project_path: Optional[str] = None,
    lsp_path: Optional[str] = None,
    substitutions: Optional[dict] = None,
    objects: Optional[dict] = None,
    reference: Optional[str] = None,
) -> dict:
    """Compares two versions of a schema.

    Args:
        session: The session to the server, for the sides `deployed`,
            `live` and `release`.
        schema: The schema on the server, for those sides.
        expected: What the schema should be: `deployed` (the catalog its
            deployment left in its msm_metadata VIEW), `release`
            (the released version the server says it has, its
            msm_schema_version), `development` (the project's development
            snapshot), `previous` (the last release before the development
            version) or a release's version, x.y.z.
        actual: What it is: `live` (the schema on the server),
            `development` or a release's version.
        schema_project_path: The project, for every side but `deployed`
            and `live`.
        lsp_path: The mariadb-lsp binary or its folder, instead of searching.
        substitutions: Where a side of the project is compared with one of
            the server, the values the schema was deployed with for the
            project's substitutions, as deploy_schema takes them; their
            defaults where left out.
        objects: Only these objects, on both sides: {tables, views,
            procedures, functions, triggers, events, sequences: [name]},
            each kind optional; the tables bring their triggers without a
            `triggers` list. A name only one side has is added or dropped,
            one neither has is left out. None for all.
        reference: One of the project's referenced schemas (a name of its
            schemaDependencies), compared instead of the project's own:
            expected is its development state (`development`, the default
            then), actual the schema on the server (`live`); `schema`
            defaults to the reference's name. A stored reference is
            compared on the objects it holds only (tables, views,
            sequences), the server's tables with their foreign keys between
            those tables only, as msm.import_schema_reference stores them;
            a linked project's development snapshot on all objects.

    Returns:
        {schema, expected, actual: the two sides, a release named by its
        version, version: the version msm deployed of the schema on the
        server or None, expected_version: the release compared with where
        expected is one, snapshot_current: whether the project's snapshot
        was made from its development script as it is (where a side is
        `development`), source_hash: the source_hash of the development
        side compared (the project's snapshot, as current or not; with
        reference the entry's: the stored reference's file, the linked
        project's development hash), left out without one, partial: True
        with objects, diff:
        schema_diff.compare_catalogs' result without its `uncertain`,
        `added` being what only the actual side has, equal: diff.equal,
        uncertain: the texts that may only be written differently (a
        view's SELECT, an expression), as compare_catalogs lists them,
        warnings; with reference also reference: {name, origin: file or
        project, project: a linked project's folder as stored}}. With a
        mariadb-lsp that keys texts (`canonical`), a
        pair of texts that mean the same is no longer listed, one whose
        meanings differ is a change in `diff`, and only those it could not
        key stay `uncertain`, each with the binary's `reason`.

    Raises:
        ValueError: For an unknown side, the same side twice, a side of
            the server without a session and schema or one of the project
            without the project, `substitutions` without a side of each, a
            schema the server does not have, a side that is missing (no
            catalog on the server, no snapshot, no such release, no
            release before the development version), malformed `objects`,
            or without the mariadb-lsp binary; with reference, another
            side than development against live, substitutions, or a schema
            the project does not refer to or that cannot be read.
    """
    if reference:
        if (expected or "development") != "development" or (actual or "live") != "live":
            raise ValueError(
                "A referenced schema is compared as the project keeps it (`expected` "
                "development) with the server (`actual` live) only."
            )
        if substitutions:
            raise ValueError(
                "`substitutions` are not given with `reference`: a referenced schema has no "
                "placeholders of the project."
            )
        if session is None or not schema_project_path:
            raise ValueError(
                f"Comparing the referenced schema `{reference}` with the server needs a "
                "connection to the server and the project (schema_project_path)."
            )
        project = modeling._Project.load(schema_project_path)
        dependency = references.find(project.settings, reference)
        if dependency is None:
            raise references.not_referred(reference)
        schema = schema or live_schema.server_schema_name(session, dependency.schema)
        expected = "development"
    else:
        dependency = None
    expected = _checked_side("expected", expected or "deployed", EXPECTED)
    actual = _checked_side("actual", actual or "live", ACTUAL)
    on_server, of_project = needs(expected, actual)
    if on_server and (session is None or not schema):
        raise ValueError(
            f"Comparing `{expected}` with `{actual}` needs a connection to the server and the "
            "schema on it."
        )
    if of_project and not schema_project_path:
        raise ValueError(
            f"Comparing `{expected}` with `{actual}` needs the project (schema_project_path)."
        )
    with_substitutions = of_project and any(
        side in _SERVER_SIDES for side in (expected, actual)
    )
    if substitutions and not with_substitutions:
        raise ValueError(
            "`substitutions` are only given where a version of the project is compared with "
            "the server or its deployed catalog: the deployed catalog already has the values "
            "the schema was deployed with, and two versions of the project have the same "
            "placeholders."
        )
    objects = schema_diff.checked_objects(objects)
    partial = objects is not None
    if on_server and not core.db_schema_exists(session, schema):
        raise ValueError(f"The server has no schema `{schema}`, or this account cannot see it.")
    stored_reference = dependency is not None and dependency.project is None
    warnings, live_warnings = [], []
    # A stored reference's tables keep their keys between the tables it holds
    keys_within = None
    if dependency is not None:
        reference_catalog, warnings, reference_hash = _reference_catalog(
            project, dependency, lsp_path
        )
        if stored_reference:
            objects = _held_objects(reference_catalog, objects)
            keys_within = {
                table["name"].lower() for table in reference_catalog.get("tables") or []
            }

    deployed_version = live_schema.deployed_version(session, schema) if on_server else None
    if expected == "release":
        if deployed_version is None:
            raise ValueError(
                f"The schema `{schema}` has no msm_schema_version to tell its version by; "
                "give the version of the release to compare with as `expected`."
            )
        expected = deployed_version
    elif expected == "previous":
        expected = _previous_release(schema_project_path)
    if expected == actual:
        raise ValueError(
            f"`expected` and `actual` are both `{expected}`: compare two different versions."
        )
    if not schema:
        schema = management.get_effective_schema_name(
            management.get_project_settings(schema_project_path)
        )
    result = {"schema": schema, "expected": expected, "actual": actual,
              "version": deployed_version}
    if _VERSION.fullmatch(expected):
        result["expected_version"] = expected
    if partial:
        result["partial"] = True
    if dependency is not None:
        result["reference"] = {"name": dependency.schema, "origin": dependency.origin}
        if dependency.project is not None:
            result["reference"]["project"] = dependency.project
    listed = live_schema.listing(session, schema) if actual == "live" else None

    def catalog_of(side: str) -> dict:
        if dependency is not None and side == "development":
            result["source_hash"] = reference_hash
            return reference_catalog
        if side == "deployed":
            return _without_own_objects(_deployed_catalog(session, schema))
        if side == "live":
            catalog, found = live_schema.live_catalog(
                session, schema, lsp_path, objects, listed, keys_within
            )
            live_warnings.extend(found)
            return catalog
        if side == "development":
            # What msm warns about on its way to the snapshot (a damaged file) is told too
            with modeling.collected_warnings() as collected:
                catalog, result["snapshot_current"], result["source_hash"] = _project_catalog(
                    schema_project_path
                )
            warnings.extend(collected)
            if not result["snapshot_current"]:
                warnings.append(
                    "The project's schema snapshot is not current: the development script "
                    "changed since it was made. Make it again with msm.updateSchemaDefinition "
                    "to compare with the script as it is."
                )
        else:
            catalog, found = _release_catalog(schema_project_path, side, lsp_path)
            warnings.extend(found)
        catalog = _without_own_objects(catalog)
        if with_substitutions:
            # The server has the script with its placeholders replaced
            values = management.resolve_substitutions(
                management.get_project_settings(schema_project_path), substitutions
            )
            if values:
                catalog = _substituted(catalog, values)
        return catalog

    stated, found = catalog_of(expected), catalog_of(actual)
    compared = (schema_diff.restricted(stated, objects), schema_diff.restricted(found, objects))
    diff = schema_diff.compare_catalogs(*compared)
    binary = lsp.require_lsp(lsp_path)
    # How the warning on what stays uncertain ends
    ending = (
        ". A mariadb-lsp with the `canonical` command (lsp-server #70) settles most of them: "
        "update it, or the MariaDB Shell, which comes with it."
    )
    if diff["uncertain"] and lsp.keys_canonically(binary):
        context = found
        if actual == "live" and objects is not None:
            context = _live_context(
                session, schema, found, listed, stated, diff["uncertain"], lsp_path
            )
        verdicts = _settled(diff["uncertain"], stated, context, binary, warnings)
        if verdicts:
            diff = schema_diff.compare_catalogs(*compared, verdicts)
        # Only an entry the binary was asked about and could not key has a reason
        ending = (
            ", with mariadb-lsp's reason where it could not key one."
            if any("reason" in entry for entry in diff["uncertain"]) else "."
        )
    result["uncertain"] = diff.pop("uncertain")
    result["diff"] = diff
    result["equal"] = diff["equal"]
    if result["uncertain"]:
        count = len(result["uncertain"])
        views = sum(1 for each in result["uncertain"] if each["kind"] == "views")
        if actual == "live":
            where = "on the server and could not be told changed from rewritten"
            why = " the server keeps only its own form of them."
        else:
            where, why = "in the two versions and could not be told changed", ""
        warnings.append(
            f"{count} text(s) are written differently {where} ({views} view SELECT(s), "
            f"{count - views} expression(s)):{why} They are listed as `uncertain` and not "
            "counted as differences" + ending
        )
    if stored_reference and not result["equal"]:
        warnings.append(
            f"The stored reference of `{dependency.schema}` differs from the server: "
            "msm.import_schema_reference stores the server's objects again (it replaces the "
            "file, and changes made to it in the project are gone)."
        )
    result["warnings"] = warnings + live_warnings
    return result


# How summary_lines names a side of a comparison, a release apart
_SIDE_TEXT = {
    "deployed": "the catalog its deployment left",
    "live": "the server",
    "development": "the project's development snapshot",
}


def _side_text(side: str, reference: Optional[dict] = None) -> str:
    if reference and side == "development":
        if reference.get("origin") == references.PROJECT_ORIGIN:
            return f"the linked project `{reference.get('project')}`"
        return f"the project's stored reference of `{reference.get('name')}`"
    return _SIDE_TEXT.get(side, f"release {side} of the project")


def _short(value) -> str:
    text = "nothing" if value is None else " ".join(str(value).split())
    return text if len(text) <= 60 else text[:57] + "..."


def _values(change: dict) -> str:
    return f"({_short(change['expected'])} -> {_short(change['actual'])})"


# What summary_lines calls one of a table's parts
_PART_TEXT = {"columns": "column", "indexes": "index", "foreign_keys": "foreign key", "checks": "check"}


def differing_objects(result: dict) -> list:
    """The objects a comparison found different: [{kind, name}], kind as
    the diff names it (e.g. tables), in schema_diff.differing_objects'
    order."""
    return [
        {"kind": kind, "name": entry if member != "changed" else entry["name"]}
        for kind, member, entry in schema_diff.differing_objects(result["diff"])
    ]


# How many objects a message names before it counts the rest
_NAMES_SHOWN = 5


def compare_hint(expected: str, actual: str) -> str:
    """Where a message sends the reader for the details: the snake_case name
    is the MCP tool's and the shell's Python mode's alike."""
    return f"msm.compare_schema with `expected` {expected} and `actual` {actual} lists them."


def uncertain_clause(count: int) -> str:
    """The clause that tells uncertain texts, for a message."""
    return (
        f"{count} text(s) the server keeps in its own form (view SELECTs, expressions) "
        "could not be told rewritten from changed"
    )


def named_objects(objects: list) -> str:
    """differing_objects' list for a message: "2 object(s): table `a`, view `b`"."""
    shown = ", ".join(
        f"{each['kind'][:-1]} `{each['name']}`" for each in objects[:_NAMES_SHOWN]
    )
    if len(objects) > _NAMES_SHOWN:
        shown += f" and {len(objects) - _NAMES_SHOWN} more"
    return f"{len(objects)} object(s): {shown}"


def summary_lines(result: dict) -> list:
    """What compare_schema found, as lines to print: one for the whole,
    then one per object that differs."""
    actual = result["actual"]
    version = f" (version {result['version']})" if result.get("version") else ""
    head = f"The schema `{result['schema']}`{version}"
    if actual == "live":
        head, where = head + " ", "on the server"
    else:
        head, where = head + f": {_side_text(actual)} ", f"in {_side_text(actual)}"
    head += f"compared with {_side_text(result['expected'], result.get('reference'))}: "
    only, missing = f"only {where}", f"missing {where}"
    diff = result["diff"]
    lines = []
    for kind, member, changed in schema_diff.differing_objects(diff):
        what = kind[:-1]
        if member != "changed":
            name = changed
            lines.append(f"  {what} `{name}`: {only if member == 'added' else missing}")
            continue
        if kind != "tables":
            parts = [f"{change['member']} {_values(change)}" for change in changed["changes"]]
        else:
            parts = [
                f"option {change['member']} {_values(change)}" for change in changed["options"]
            ]
            for part in schema_diff.TABLE_PARTS:
                item = _PART_TEXT[part]
                of_part = changed[part]
                parts += [f"{item} `{name}` {only}" for name in of_part["added"]]
                parts += [f"{item} `{name}` {missing}" for name in of_part["dropped"]]
                parts += [
                    f"{item} `{change['name']}` {change['member']} {_values(change)}"
                    for change in of_part["changed"]
                ]
            if changed["columns"]["reordered"]:
                parts.append("columns in another order")
        lines.append(f"  {what} `{changed['name']}`: " + "; ".join(parts))
    if not lines:
        return [head + "no differences."]
    return [head + f"{len(lines)} object(s) differ."] + lines
