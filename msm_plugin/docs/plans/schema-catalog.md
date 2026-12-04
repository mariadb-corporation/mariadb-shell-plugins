# Schema snapshot out of the SQL, catalog on the server, drift in the diagrams

Status: PR 0 released (vscode-extension 26.12.0, #82) and PR 1 merged
(#170), 2026-12-03. PR 2 in review (see "As built" there). PR 3 not
started. Planned 2026-11-26.

## Why

MSM Section 160 of a development script holds the `msm_schema_diagrams`
VIEW with one `schema_definition` row (format `msm-schema/1`) and one row per
diagram. The `schema_definition` row is the **development snapshot**: the
objects the CREATE statements define, as `mariadb-lsp outline` writes them,
plus every object's `range` / `selection_range` / `source` (0-based lines in
the files of this checkout), the `files` list, the outline's `notes`,
`rest_outline` and the `source_hash` that schema edits are checked against.

That whole document goes to every server and into every released version
file. Measured on the MRS metadata project
(`mariadb-shell/mysqlshdk/libs/mrs/db_schema/mariadb_rest_service.msm.project`):

| `schema_definition` row | bytes |
| --- | --- |
| as deployed today | 414,507 |
| without `range`, `selection_range`, `source` | 300,966 |
| also without `files`, `notes`, `rest`, `rest_outline` | 300,354 |
| the two diagram rows together | 31,420 |

The server does need a catalog: the extension's live viewer
(`ConnectionModelSource.read()` → `assembleSchemaModel`,
`vscode-extension/src/modeler/modelFormat.ts`) draws every table card's
columns, indexes, foreign keys and triggers from that row and throws without
it. It never reads INFORMATION_SCHEMA. But it uses none of the positions,
files or notes; the only members it reads outside the object lists are
`schema` and `source_hash`.

So the change is not "no snapshot", it is **two documents, one shape**:

1. The **development snapshot** (`msm-schema/1`, everything it has today)
   lives in a project file, not in SQL. It is a cache of the parser's
   output keyed by `source_hash`; it carries checkout-specific paths and
   line numbers and belongs to the project alone.
2. The **catalog** (`msm-catalog/1`): the same object lists with positions,
   files, notes and REST outline stripped, written as the `schema_definition`
   row of `msm_schema_diagrams`. It is what a server needs to draw diagrams
   and what a drift check compares the live schema against.

What it buys: Section 160 stops changing on every edit (positions no longer
live in it), so the `_shift_script_lines` dance of #89 mostly goes, diffs of
the development script are quiet, releases stop freezing file positions,
the yearly copyright bump no longer rewrites Section 160, and servers carry
25% less (more if routine bodies were left out; this plan keeps them, as a
hand-edited trigger body is drift too).

Drift ("the live schema differs from what was deployed / from the project")
becomes a comparison of two catalogs made by the same parser: the live
side is `SHOW CREATE` per object run through `mariadb-lsp outline`, which
`lib/live_schema.py` already does for views (`_view_reads`).

## Decisions taken in this plan (change here, not in the PRs)

- Snapshot file: `development/schema_definition.json`, the `msm-schema/1`
  document as is (`files` paths are already relative to `development/`).
  Committed to git like the row is today, so `base_hash` is stable across
  machines; it is derived and may be deleted, `msm.updateSchemaDefinition`
  makes it again.
- Catalog row: name `schema_definition` (unchanged, `workbench.py` reserves
  it), format `msm-catalog/1`, first row of the VIEW as today. Members:
  `format`, `schema`, `source_hash` (so a client can tell which snapshot a
  deployment came from), `options`, the six object lists, and `rest` with
  `rest_outline` (decided 2026-12-03: `rest` stays, so a server-side
  diagram or drift check can tell a gone endpoint), with
  `range` / `selection_range` / `source` removed at every depth and the REST
  items' `statements` (where each REST statement is written) dropped.
  `files`, `notes`, `outline_format` are dropped. Routine, trigger and
  event bodies stay.
- The mcp / shell answers of `get_schema_diagrams`, `edit_schema`,
  `set_schema_statements` and friends keep returning
  the rows **with the `msm-schema/1` snapshot first**, built from the file.
  Clients see no change; only the storage moves.
- `source_hash` keeps excluding Section 160 (diagram changes must not
  invalidate the snapshot). The snapshot file is not hashed either.
- Migration is on load, silent: a project whose VIEW still has an
  `msm-schema/1` row and no snapshot file takes that row as the snapshot;
  the next write puts the file down and replaces the row by the catalog.
  No format-version bump, no explicit command (though
  `msm.updateSchemaDefinition` does it too).
- The deployment template and the released files' layout are unchanged:
  Section 160 of a version file is still copied from the development script
  and still runs after 150 in the deployment script.

Settled 2026-12-03:

- `rest` stays in the catalog (see above).
- `compare_live_schema(against="deployed")` refuses a server whose VIEW has
  only the old `msm-schema/1` row (PR 2), as written below.
- Whether a fresh clone without `development/schema_definition.json` and
  without the binary should still be able to **read** diagrams: yes, since
  the rows are in the SQL; edits refuse with the existing "no snapshot yet"
  message.

## PR 0 (vscode-extension): accept `msm-catalog/1`

Ships first; backward compatible. Without it a server deployed by the new
msm shows "The msm_schema_diagrams view has no schema snapshot".

- `src/modeler/modelFormat.ts`: `CATALOG_FORMAT = "msm-catalog/1"`;
  `ISchemaDefinition.format` is either; `assembleSchemaModel` and
  `schemaDefinitionOf` take a row of either format (snapshot preferred where
  both are present, which only happens on an un-migrated project read through
  msm, never on a server).
- `src/modeler/diagramQueries.ts`: `listDiagramsSql`'s
  `LIKE '%diagram%'` already excludes `msm-catalog/1`; leave it, add a test
  that says so.
- Tests: `src/test/modeler/modelerPanel.test.ts` and `modelSources.test.ts`
  get one connection-source case with a catalog row.
- Doc: `.claude/context/modeler.md` (theirs) notes the two formats.

## PR 1 (msm_plugin + mcp_plugin): snapshot file, catalog row

As built (this section was rewritten to match the code).

### `lib/diagrams.py` (format only, no I/O)

- `CATALOG_FORMAT = "msm-catalog/1"`, `POSITION_MEMBERS = ("range",
  "selection_range", "source")`, `CATALOG_DROPPED = ("files", "notes",
  "outline_format")`: `rest` and `rest_outline` stay in the catalog (user
  decision 2026-12-03).
- `without_place(value, members=POSITION_MEMBERS)`: the one walk that drops
  where an outline value is written, at every depth; `rest_editing`'s
  fingerprints use it too.
- `catalog_document(snapshot)`: the snapshot without `CATALOG_DROPPED`,
  `without_place` on every member, and on `rest` the REST items'
  `statements` dropped as well; `format` set to `CATALOG_FORMAT`. Bodies
  stay.
- `schema_row(snapshot)` / `catalog_row(snapshot)`: the two rows named
  `schema_definition`.
- `dump_snapshot(document)` for the file: `json.dumps(indent=1)`, outline
  order, trailing newline; `load_snapshot(text, path)` reads it strictly
  (not JSON, or not `msm-schema/1`, raises: the file is msm's own).
- `parse_view_sql(sql, skip_formats=())` leaves the rows of the given
  formats out unparsed, so the catalog's JSON is not read only to be
  dropped.
- `dump_document`'s fixed-width positions (`_POSITION_NUMBER_WIDTH`) are
  removed in this PR: no VIEW msm writes holds positions any more (an old
  snapshot row is only read, and replaced by the next write).

### `lib/modeling.py`

- `SNAPSHOT_FILE_NAME = "schema_definition.json"`; `_Project.snapshot_file`
  and `_Project.snapshot_text` (the file as read, for `write_if_changed`).
- No `project.snapshot` member: in memory the project's rows stay one list,
  the snapshot's row (`msm-schema/1`) first. `_rows` reads the diagram rows
  from the VIEW and the snapshot from the file (or, without the file, the
  VIEW's old snapshot row: the silent migration); `_view_own_rows` is the
  one filter for "the rows but the snapshot's and the catalog's".
  `_schema_row(rows)` stays. Every caller (`editing`, `statement_changes`,
  `rest_editing`, the answers) keeps working on rows unchanged.
- `_write(project, rows)` puts the snapshot into the file and
  `[catalog_row] + diagrams` into the VIEW; `_plan_write` runs once, and
  the line delta of Section 160 still moves the snapshot's positions. The
  file joins `files` only when written. `_write_targets(project)` lists the
  files `_write` may write, so `editing.write_texts` puts back exactly
  those on failure.
- A write without a snapshot (its file missing, e.g. a clone without it,
  or damaged, e.g. merge conflict markers) makes it first
  (`_snapshot_for_write`); without mariadb-lsp the VIEW keeps its catalog
  row and the answer warns. A damaged file is ignored on reads with a
  warning; another `msm-schema/N` is refused. Warnings reach dict answers
  as `warnings` (`modeling.collected_warnings`, the wrappers' `_warned`).
- `keeping_snapshot_current` writes the catalog's new `source_hash` into the
  VIEW too, so the VIEW's catalog and the file never disagree; the
  development script is rewritten for the copyright years anyway.

### `lib/management.py`, `lib/renaming.py`, `lib/sections.py`

- `prepare_release`: unchanged in substance (`update_schema_definition`
  then copy the sections). Add the snapshot file to the "files the release
  rewrote" note in the docstring, not to the returned list (it is not a
  release file).
- `set_project_settings` → `keeping_snapshot_current`: already covered.
- `renaming.rename_schema`: the file moves with the folder copy; the final
  `update_schema_definition` (renaming.py:432) writes it in the copy. Add it
  to the `files` mapping test.
- `sections.split_sections`: `snapshot_updated` semantics unchanged.
- `templates/scripts/schema_next.sql`, `schema_a.b.c.sql`,
  `schema_deployment_a.b.c.sql`: the Section 160 description says the VIEW
  holds the catalog (`msm-catalog/1`) and the diagrams, and that the
  development snapshot is in `development/schema_definition.json`.
  `templates/msm.project/development/README.md` gets a line for the file.

### `msm_plugin/modeling.py` (shell wrappers), `mcp_plugin`

- Wrapper docstrings and `mcp_plugin/lib/msm_functions.py`
  (`list_schema_diagrams`, `get_schema_diagrams`, `update_schema_definition`,
  the tool table in `mcp_plugin/README.md` around line 333): say where the
  snapshot lives and that the VIEW's first row is the catalog. The answers'
  shape stays.
- mcp `require_project_access` / allowed paths: the file is inside the
  project, nothing to add.

### Tests

- `tests/unit/test_diagrams.py`: `catalog_document` (no positions anywhere,
  counts and bodies kept); `render_view_sql` with a catalog row; the
  snapshot tests (real binary) read the file instead of the row, one asserts
  the VIEW written has `msm-catalog/1` first and no `msm-schema/1`; the
  "VIEW over 1 MB deploys on the sandbox" test deploys a catalog row and
  reads it back with the extension's `readDiagramsSql` shape.
- Migration test: a project fixture whose Section 160 holds a legacy
  `msm-schema/1` row and no file → `list_diagrams` reports `current` as
  before, `edit_schema` with the row's `source_hash` succeeds, and after it
  the file exists and the VIEW has the catalog row.
- `test_editing.py`, `test_layout.py`, `test_sections.py`,
  `test_workbench.py`, `test_placement.py`, `test_rest_editing.py`,
  `test_renaming.py`: the row lookups (`SCHEMA_ROW_NAME` / `schema_definition`
  in rows) move to the helper that reads the file; count today: 19 + 5 + 5 +
  6 + 5 + 2 + 2 + 1 references.
- `test_management.py`: a release + deploy on the sandbox, then
  `SELECT format FROM msm_schema_diagrams` gives `msm-catalog/1` first.
- mcp `tests/unit/test_msm.py`: `get_schema_diagrams` still returns the
  `msm-schema/1` row first.

### Docs

- `ai-plugins` schema-management skills (overview, develop): the snapshot
  file and the catalog row; re-run `sync-skills.sh`.
- `msm_plugin/.claude/PROJECT_CONTEXT.md`: the Schema diagrams bullet.

### Order inside the PR

diagrams.py (pure, tested first) → modeling.py load/write/migration →
editing/rest_editing → management/renaming → wrappers and mcp docstrings →
templates → tests → docs. Run the suite with `MSM_TEST_LSP` set, since the
snapshot tests need the binary.

## PR 2 (msm_plugin + mcp_plugin): `compareLiveSchema`

As built (this section was rewritten to match the code). A comparison of
a live schema with a catalog, both in the outline's shape, made by the
same parser. Nothing is written, on the server or in the project.

### The live catalog, `lib/live_schema.py`

- `live_catalog(session, schema, lsp_path=None) -> (catalog, warnings)`:
  the `msm-catalog/1` document of a live schema.
  1. `_listed_objects` (the listing of `list_schema_objects` without the
     views' reads) for the names; `_show_create` per sequence, table, view,
     routine, trigger and event. msm's own objects (views and routines
     named `msm_*`) are left out, as the listing leaves them out.
  2. One script: `USE <schema>;`, the sequences and tables, then the
     other kinds in a DELIMITER block whose delimiter none of the
     statements contains. Each statement goes through the import's
     cleaners: `statements.without_definer`, `statements.unqualified`,
     `table_sql(sql, schema, None)` (AUTO_INCREMENT off; `None` keeps
     every foreign key, unlike the import).
  3. `lsp.outline(binary, script)` → `diagrams.schema_document_from_outline`
     → `diagrams.catalog_document`. An object the server gives no CREATE
     for, or the parser does not read, is a warning (it is then missing
     from the catalog, not silently equal).

### The comparison, `lib/schema_diff.py` (no shell imports)

- `compare_catalogs(expected, actual) -> dict`:
  ```
  {
    "tables": {"added": [name], "dropped": [name], "changed": [TableDiff]},
    "views": {..., "changed": [ObjectDiff]}, "procedures": {...},
    "functions": {...}, "triggers": {...}, "events": {...},
    "sequences": {...},
    "equal": bool,
    "uncertain": [Uncertain]
  }
  TableDiff  = {"name", "columns": {"added", "dropped", "changed": [MemberDiff],
                "reordered": bool}, "indexes": {...}, "foreign_keys": {...},
                "checks": {...}, "options": [Change]}
  MemberDiff = {"name", "member", "expected", "actual"}
  ObjectDiff = {"name", "changes": [Change]}
  Change     = {"member", "expected", "actual"}
  Uncertain  = {"kind", "name", "part", "item", "member", "expected", "actual"}
  ```
  `added` is on the server only, `dropped` is in the catalog but not on
  the server. Procedures and functions are two kinds (a catalog has
  `routines`): their names are apart on a server, and
  `list_live_schema_objects` names the kinds so.
- Names match case-insensitively. An index, check or foreign key the
  expected side leaves unnamed is found by what it is made of: MariaDB
  12.3 names an unnamed foreign key `1`, not `<table>_ibfk_1`, so the
  generated name is only tried first.
- Normalization rules (the module's docstring has them in full):
  - What the expected side leaves unset and the server fills with a
    default of its own is not compared: a table's engine, character set,
    collation and row format, a sequence's bounds, an index's algorithm.
  - What has a known default compares with it filled in: no DEFAULT is
    DEFAULT NULL, a view is ALGORITHM=UNDEFINED / SQL SECURITY DEFINER, a
    generated column VIRTUAL, an event enabled, a foreign key RESTRICT, a
    sequence INCREMENT BY 1 / CACHE 1000 / NOCYCLE.
  - Types compare by the outline's `column_type` (feature `column_types`)
    where both sides have it, else as written without display widths,
    with a warning.
  - Defaults: `CURRENT_TIMESTAMP` / `NOW()` / `current_timestamp()`, a
    number however written (`0`, `b'0'`, `'0'`, `FALSE`), a string however
    quoted.
  - The server's own additions are no differences: the index it makes for
    a foreign key, the unique key of a SERIAL column, the JSON_VALID check
    and binary collation of a JSON column, the name `CONSTRAINT_n` of an
    unnamed check, `STARTS` on an event's schedule.
  - Bodies (routine, trigger, event) compare as written but for line
    ends and trailing white space.
- **`uncertain`** (not in the plan; found on the MRS project). The server
  keeps only its own form of some texts, rewritten beyond what a text rule
  undoes: a view's SELECT always (`SELECT id FROM t` comes back as
  ``select `t`.`id` AS `id` from `t` ``), and so the expression of a check,
  a generated column, an expression DEFAULT or a partitioning (`INSTR(a, b)`
  becomes `locate(b, a)`, `LENGTH` becomes `octet_length`). Where two such
  texts still differ after normalization (no spacing, quotes, case,
  introducers, outer parentheses), nothing here can tell a rewrite from a
  change: the difference goes to `uncertain`, with both texts, and does
  not make the schemas unequal. Otherwise every comparison would report
  drift right after a deployment. A hand-edited view body or check
  expression is therefore listed as uncertain, not as drift.
- Table options compared: those the expected side states (but
  `AUTO_INCREMENT`, `AVG_ROW_LENGTH`, `STATS_*`), `comment`, partitioning,
  system versioning.

### The expected side and the function, `lib/live_compare.py`

A module of its own: `live_schema` cannot import `modeling` (which imports
it).

- `compare_live_schema(session, schema, against="deployed" | "project" |
  "release", version=None, schema_project_path=None, lsp_path=None,
  substitutions=None) -> dict`:
  - `deployed`: the `msm-catalog/1` row of `<schema>.msm_schema_diagrams`
    on the same session; refused when the VIEW is missing (not deployed
    by msm) or has only the old `msm-schema/1` row.
  - `project`: the project's snapshot → `catalog_document`; the answer
    carries `snapshot_current`, and a stale snapshot warns (a release
    leaves it stale: the script moves on to the next version). A missing
    snapshot is refused.
  - `release`: `releases/versions/<file>_<version>.sql` outlined with
    Section 160 blanked → catalog. Default `version` = the server's
    `msm_schema_version`.
  - `project` and `release` get the project's substitution placeholders
    replaced in every text (`substitutions`, else their defaults), as a
    deployment replaces them in the script: a body with
    `/*<msm:schema_prefix>*/` would differ otherwise.
  - msm's own views and routines (`msm_*`) are left out of both sides.
  - Answer: `{schema, against, version (server's msm_schema_version or
    None), expected_version (release), snapshot_current (project), diff
    (without `uncertain`), equal, uncertain, warnings}`.
- `summary_lines(result)`: the lines an interactive shell prints.
- Shell: `msm.compareLiveSchema(schema, against=, version=,
  schema_project_path=, substitutions=, session=, lsp_path=)` in
  `msm_plugin/modeling.py`, next to the other live schema functions; CLI
  `mariadb-shell -- msm compare-live-schema <schema> --against=project`.
- mcp: `msm.compare_live_schema(connection_id, schema, against, version?,
  schema_project_path?, substitutions?)` in `msm_functions.py`, read-only,
  with the `db` group, served without `--gui` too. The project is
  authorized only for `project` / `release`. Synchronous: the MRS
  project's objects take 0.12 s on a local server.

### Tests, `tests/unit/test_live_compare.py`

- Without a server: the text rules, the server's own additions, a table's
  parts, `uncertain`, routines of one name, bodies, the summary.
- On the sandbox, with a binary that has `column_types`: a project with
  every kind of object and the types and defaults a server spells its
  own way (the normalization guard) is released and deployed; `deployed`,
  `project` and `release` are equal, with only the view's SELECT
  uncertain. Fifteen drift cases, each one statement by hand, assert the
  exact differences and that the undo restores equality.
- Without `column_types` (outline patched): types compare as written,
  with the warning.
- The refusals; the shell function.
- mcp `test_msm.py`: the tool over the sandbox connection, all three
  sources, a column added by hand, an unknown release.

### Settled: views and expressions by canonical keys

Done after PR 2: mariadb-lsp's `canonical` command (lsp-server #70,
docs/canonical-format.md) keys a view's query or an expression by what it
means, the server's rewrites folded. `compare_live_schema` sends both
texts of every `uncertain` pair in one request
(`schema_diff.canonical_request`: the server's tables, views and functions
plus those only the expected side has; a DEFAULT names its column, a view
query the expected side's column list) and compares again with the
verdicts: equal keys drop the pair, different keys make it a change, a
missing key keeps it uncertain with the binary's `reason` and `detail`. A
table's `partitioning` is a whole PARTITION BY clause, not one expression:
it is sent as a `partitioning` item where the binary lists that kind in its
`--help` line `canonical kinds:` (lsp-server #72, `lsp.canonical_kinds`),
else left uncertain. lsp drops a partition's `ENGINE` from the key, so the
table's engine is compared as a table option. Without the command the comparison is as before, and the
warning says a newer mariadb-lsp settles most of them.

The two ways that were weighed:

- **In lsp-server** (preferred, user's direction 2026-12-03): compare the
  two SELECTs or expressions by parse tree, with the names resolved
  against the outline's tables (so `id` is `` `t`.`id` AS `id` `` and `*`
  is its columns) and the server's known rewrites folded. Three results:
  equal, differs, cannot tell. No server access, fast enough for the main
  comparison; `compare_catalogs` would ask it for each `uncertain` entry.
- **On the server**: `EXPLAIN EXTENDED` of both SELECTs with the schema
  as current schema, comparing the rewritten text of `SHOW WARNINGS`
  (tried on 12.3: both spellings give one text). Exact, but two
  statements per view, a changed current schema, SELECT rights on what
  the view reads, and views only. Would be an optional, slow step run as
  a task with progress (user's request, should it be built).

### Docs

- `mcp_plugin/README.md` tool table, `PROJECT_CONTEXT.md`, the mcp
  context files. The ai-plugins develop/deploy skills ("to see whether a
  deployed schema was changed by hand, ...") follow once a shell release
  has the tool.

## PR 2b (msm_plugin + mcp_plugin): `compare_schema`, two sides and some objects

Asked for by the extension for PR 3 and decided with the user on
2026-12-04: one function, no new tool. `compare_live_schema` (unreleased)
becomes `compare_schema` (shell `msm.compareSchema`, mcp
`msm.compare_schema`), `against`/`version` give way to two sides:

- `expected`: `deployed` (default) | `release` (the version the server's
  `msm_schema_version` names; with a server) | `development` | `previous`
  (the last release before the development version; no server) | `x.y.z`.
- `actual`: `live` (default) | `development` | `x.y.z`.
- `connection_id`/`schema` where a side is `deployed`, `live` or
  `release`; `schema_project_path` where a side is of the project.
  `substitutions` only where a side of the project meets `deployed` or
  `live`: two versions of a project have the same placeholders.
- `objects` `{kind: [names]}`: only these are compared, on both sides;
  a table brings its triggers without a `triggers` list; a name only one
  side has is added or dropped (a rename: both), one neither has is left
  out. On the server only these are read (`live_catalog(objects=)`); the
  canonical step reads afterwards only the tables and views the uncertain
  views read, and lists the routines by name. The answer has `partial:
  true`, and echoes the resolved `expected` and `actual`.
- A release file's catalog is cached by its content, binary and schema
  name: the viewer recomputes the drift of the objects each diagram edit
  touches, by default previous release against development.
- Between two versions of a project `uncertain` stays possible (a
  reformatted SELECT), and is settled by the canonical keys as well.

## PR 3 (vscode-extension): drift in the viewer

Read-only painting; generating the ALTERs to reconcile is out of scope.

### Where it is triggered

- Viewer toolbar: a **Drift** toggle, per diagram, kept in `IDiagramView`.
  - Connection source: compares `against: "deployed"` on the diagram's own
    connection and schema.
  - Project source: asks for a connection (QuickPick over the Connections
    model, remembered per project in workspace state) and compares
    `against: "project"`; the Drift bar offers "against release x.y.z"
    where the server reports a version.
- Drift runs only when the user asks for it; no Connections tree badge
  (user's decision 2026-12-04). While it is shown, a diagram edit
  recomputes it for the objects the edit touched (`objects`).
- Project source without a server: two versions of the project, by
  default the previous release against development (PR 2b).
- `src/mcp/msmApi.ts`: `compareSchema(connectionId, schema, expected,
  actual, options)` → `IDriftReport` (the PR 2 answer, typed in
  `src/modeler/modelFormat.ts` next to `ISchemaDefinition`). Its
  `uncertain` entries (a view's SELECT, an expression the server may only
  have rewritten) are painted apart from the differences, e.g. in a
  neutral colour with both texts in the tooltip, and do not count in the
  Drift bar's "n objects differ".

### Protocol and webview

- `src/modeler/modelerProtocol.ts`: host → webview `{ kind: "drift";
  report: IDriftReport | undefined }` (undefined clears); webview → host
  `{ kind: "requestDrift" }` and `{ kind: "clearDrift" }`.
- `webview/src/modeler/tableCard.ts`: card content takes an optional
  `drift` for its table:
  - changed column / index / FK / check: the row in the warning colour
    with a tooltip "expected … / live …" (both texts from `MemberDiff`);
  - dropped (in catalog, not live): the row struck through;
  - added (live only): an extra row appended under its section in a
    dashed style, labelled from the live catalog;
  - a table dropped on the server: the card's border in the error colour
    and a "missing on server" badge in its title;
  - column order changed: a small "reordered" note under the Columns
    heading.
- Connections: an FK the server lacks draws its line dashed in the error
  colour; an FK the server has and the diagram does not is listed, not
  drawn (the diagram's figures are not changed by a drift view).
- A **Drift bar** above the canvas: "n objects differ on <connection>",
  live-only objects listed by name (tables, views, routines, triggers,
  events, sequences the catalog lacks), "Refresh" and "Hide". Objects that
  differ but have no figure on this diagram are listed there too, so a
  diagram that shows three tables still says the schema has drift
  elsewhere.
- Routine group / event group / view / sequence cards: a changed body or
  definition marks the row; a dropped one strikes it; added ones go in the
  bar.
- Legend entry in the viewer's existing legend.

### Tests

- `src/test/modeler/diagramService.test.ts`: the API call and its
  arguments for both sources; a stale snapshot (`snapshot_current: false`)
  shows a notice offering `msm.update_schema_definition` first.
- `webview/test/modeler/tableCard.test.tsx`: every painting case above on
  one fixture table.
- `ui-test/tests/09-msm.test.ts`: optional e2e: deploy, ALTER, toggle
  Drift, assert the Drift bar.

## Sequence and dependencies

```text
PR 0  extension accepts msm-catalog/1          (no dependency)
PR 1  msm: snapshot file + catalog row         after PR 0 is released
PR 2  msm + mcp: compare_live_schema           after PR 1 (reads the catalog row)
PR 2b msm + mcp: compare_schema                after PR 2 (and #176, canonical keys)
PR 3  extension: drift painting                with PR 2b; shell and extension release together
```

lsp-server needs no change for PR 0–3. Later improvements that make the
comparison finer, and belong to lsp-server: `view_columns` (view columns
compared), and an outline of the server's own `SHOW CREATE` output that is
guaranteed to round-trip (today's cleaners in `live_schema.py` handle the
known differences).

## What to leave alone

- Section 160's inline / breakout rule and `maxInlineSectionSize`: images in
  diagrams still make MB-sized VIEWs.
- `source_hash` semantics, `base_hash` checks, every mcp answer shape.
- The deployment template, the update template, released files.
- `rest_sdk_data`, `rest_removal`, `placement`: they outline afresh and
  never read the snapshot row.
