# Referenced schemas: other schemas' objects in a project

Status: planned and agreed 2026-12-15. PR 1 merged (#196, review fixes
#198), 2026-12-15. PR 2 merged (plugins #200; vscode-extension #102).
PR 3 split in two on 2026-12-16: 3a (writing references) merged
(plugins #201); 3b (foreign keys into referenced schemas) merged
(plugins #202). The drift side of compare_schema merged (plugins #203);
the deployment check merged (plugins #204); references_only merged
(plugins #205); compare_schema answers the `source_hash` of its development
side (plugins #206). Renaming a linked project merged (plugins #209;
vscode-extension #118, 2026-12-17). The extension side merged
(vscode-extension #102, #107-#118; #116 adds the Referenced Schemas tab of
Edit MSM Project, #117 the Overview's referenced schemas). The skills
merged (ai-plugins #118, 2026-12-17); renaming a linked project needs a
shell newer than 26.12.1. Open: only a shell release that contains #209.

## Why

An MSM project manages one schema. Its foreign keys, views and routines
often reference another schema's tables (`REFERENCES sakila.film`). Those
tables need to be on the project's diagrams and in the VS Code extension's
table editor, but they must never be created by the project's deployment:
something else deploys them.

Before this plan, `schemaDependencies` in `msm.project.json` was a list of
schema names that nothing read except a warning in `renameSchema`, and
`diagrams.foreign_key_parent` deliberately drew no connection for a foreign
key into another schema.

## Decisions (change here, not in the PRs)

- **Two kinds of dependency, one key.** `schemaDependencies` entries are
  either a name (a **stored reference**) or `{"schema": "sakila", "project":
  "../sakila.msm.project"}` (a **linked project**, its path relative to the
  project folder).
- **Stored references** keep the CREATE statements of the other schema's
  objects in `development/references/<file name>.sql`: unqualified, no
  `USE`, the project's notices as header, outlined on their own. No SOURCE
  directive names the file, so no release, update or deployment script holds
  it, and the project's own `source_hash` does not cover it.
- **Linked projects** store nothing in this project: the other project's
  **development** state is read from its folder (its snapshot where current,
  else its script outlined in memory). msm never writes into a linked
  project from the linking one, and does not follow a linked project's own
  dependencies.
- **Project format.** `formatVersion` is 2 only while an object entry is
  stored, so a project without links stays readable by an older msm, and an
  older msm refuses a project with links instead of reading the objects as
  names.
- **Snapshot.** `development/schema_definition.json` (still `msm-schema/1`,
  additive) gets `referenced_schemas: [{name, origin: file|project,
  project?, source_hash, files, options, tables, views, routines, triggers,
  events, sequences, error?}]`, only for a project with dependencies. Each
  entry has its own `source_hash` (of the reference file, or the linked
  project's own); `files` are relative to the development folder the
  entry's positions are in (the linked project's for a link). A foreign key
  with `references.schema` null points into the entry's own schema. The
  release catalog (`msm-catalog/1`) leaves the member out.
- **Failures never block.** A reference that cannot be read (no
  mariadb-lsp, a statement not applied, a SOURCE directive in a reference
  file, a linked project gone or refused by mcp's include check) keeps the
  objects the entry had, gets `error` and a warning, and is never counted as
  current, so it is tried again. A release does not depend on references.
- **Editing.** Stored references are editable through the table editor
  (`edit_schema` with a `schema`), keeping no migration. Linked projects
  are refused there with their `project_path`, so the extension opens the
  object in the owning project.
- **Drift of references** is in scope: `compare_schema` gains a side that
  compares a stored reference (or a linked project's development state) with
  the live schema of that name.
- **Deployment check**, optional: before a deployment, check that the
  referenced schemas and the referenced tables exist on the server.
  Section 010 turns foreign key checks off, so without the check a
  deployment succeeds without them.

## PR 1 (msm_plugin + mcp_plugin): setting, files, snapshot, read path

Merged as #196, with the review fixes of #198. As built:

- `lib/references.py` (no shell imports at module level): `Dependency`,
  `checked` (strict, for a value being set: an entry is a name or `{schema,
  project}`; names unique case ignored, not the project's own,
  server-valid; two stored references whose files would be one are
  refused), `dependencies` (lenient, for the stored value: entries
  `checked` refuses are left out, as format 1 took any non-empty name),
  `schema_names` (lenient names of another project's setting),
  `links_projects`, the reference file's path, the linked project's folder.
- `lib/management.py`: `BASE_FORMAT_VERSION` 1, `LINKS_FORMAT_VERSION` 2 =
  `PROJECT_FORMAT_VERSION` (what this msm reads); `project_settings_text`
  writes `required_format_version`. `set_project_settings` checks
  `schemaDependencies` strictly only when it is given, and when it
  changes calls `modeling.update_referenced_schemas` (a failure leaves the
  snapshot stale, never fails the write); reference files get their
  notices refreshed with the other development files.
- `lib/modeling.py`: `_ReferenceSource` reads a reference file, or loads a
  linked project, once per call; its hash decides whether an entry is
  current and the read builds the entry (`_stored_reference`,
  `_linked_reference`). `_refresh_references` puts the entries into a
  snapshot and says whether they changed; it runs with every snapshot
  (`_replace_snapshot`, `build_schema_definition`) and in
  `_current_snapshot` (not for `editing._project_at`, whose write makes
  the snapshot anyway). `update_referenced_schemas` writes only on a
  change. `keeping_snapshot_current` gives a stored reference whose notices
  changed without moving a line its new hash instead of outlining it
  again. `list_diagrams` reports `referenced_schemas` (`current`, `error`)
  for a project with dependencies. `_write` moves no position of a
  referenced schema when Section 160 changes its line count.
- Linked projects: the folder, `msm.project.json` (before the load), the
  development script and the snapshot file each go through
  `source.checked_include_path`, so mcp's include check (allowed paths,
  projects kept from LLMs) holds for every file, symlinks included.
- `diagrams.refuse_unread` is the one refusal of unapplied statements
  (project script and reference files).
- `lib/renaming.py`: the dependent-project warning reads both entry forms.
- Tests: `tests/unit/test_references.py`; mcp
  `test_a_linked_project_kept_from_llms_is_not_read`.

## PR 2 (msm_plugin + vscode-extension): diagrams

Merged as plugins #200. Decided 2026-12-15 with the plan below (the user took every
recommendation). As built:

- Table, view and sequence figures get an optional `schema`; missing,
  empty or the project's own name (case ignored) is the project's own
  (`diagrams.figure_schema`). A figure msm adds for another schema has
  `schema` and `table`/`view`/`sequence` as the entry spells them, `name`
  = `sakila.film` (the card's title, which the width estimate uses), and
  `REFERENCED_FIGURE_COLOR` `#D0D3D8`, one grey for every kind. Group
  figures always list the project's own routines and events.
- `diagrams.Catalogs(snapshot)` holds the catalog of the own schema (key
  None) and of each `referenced_schemas` entry (key: lower-case name, built
  when first asked for), an entry with `error` with the objects it kept,
  plus `unread` (the entries with `error`) and `table(table_key)`;
  `figure_objects(figure, catalogs, schema_name)` looks a figure up in its
  schema's. `figure_label(figure, schema_name)` is the one name rule
  (`schema.name` for another schema's object): card titles, the layout's
  answer and the names diagram edits find figures by, which get the
  project's schema.
- `foreign_key_parent(key, holder, schema_name)` returns `table_key()` =
  (lower-case other schema or None, lower-case table); `references.schema`
  null is the schema of the table holding the key, so lines between two
  referenced tables are drawn too (one generic rule). `_match_connections`,
  `modeling._add_connections` and `figure_table_key` use the pair; a
  connection's end needs only its figure, not the parent table's
  definition.
- `reconcile_diagram`: a figure of a schema that is no longer referenced
  goes, like one of a dropped table; every figure of an entry with `error`
  stays whatever its objects, and the connections that start at those
  figures are kept as they are (their keys cannot be checked).
  Connections from the project's own tables are matched as before.
- `editing.rename_in_diagram(..., schema_name)` renames only figures of
  the project's own schema.
- Diagram edits (`diagram_edits`) find another schema's figure as
  `schema.name`; `set_connection` takes `schema.table` for the child of
  such a figure.
- `create_diagram` / `layout_diagram` take `referenced={schema: [names]}`
  (also the shell wrappers and mcp `msm.edit_schema_diagram`'s create and
  layout); a name is looked up in tables, then views, then sequences (one
  namespace). A schema that is no dependency, or a name its entry lacks
  (its `error` named), is refused before anything is written.
- vscode-extension: `syncConnections` takes `referenced` (the snapshot's
  `referenced_schemas` tables, `ISchemaModel.referencedSchemas`, from
  `assembleSchemaModel`) and keys tables by (schema, table) the same way;
  a connection from a figure of a schema it has no readable tables of
  (`error`, or a server's catalog, which leaves the member out) is kept as
  it is. A referenced table's card shows the entry's columns under
  `schema.table`, not editable. The table editor, the diagram tools and
  views/sequences of other schemas are PR 4's.

## PR 3 (msm_plugin + mcp_plugin): writing references

The check (2026-12-16, mariadb-lsp 26.12.0): `edit` refuses
`add_foreign_key`, `add_table` and `replace_table` with a foreign key into
another schema (`unknown-object`, "there is no table `film` to
reference"), as it looks only in the script's own catalog; a drop, and
edits that keep such a key, work. So PR 3 is two:

### PR 3a: writing references

Decided 2026-12-16 (the user took every recommendation). As built
(`lib/reference_editing.py`):

- `import_schema_reference(session, project, schema, objects?)` (shell
  `msm.importSchemaReference`, mcp `msm.import_schema_reference`, db
  group, synchronous): SHOW CREATE of the schema's tables, sequences and
  views, cleaned as the live import cleans them (DEFINER, the schema's own
  qualifier, AUTO_INCREMENT counters), foreign keys kept only between the
  stored tables (`live_schema.table_sql(..., other_schemas=False)`; the
  others, those back into the project too, warned about). The whole file
  is written again under the project's notices; `objects` left out = the
  objects the file holds (those the server lacks now warned about), for a
  new reference every table and sequence; a refresh that changes the file
  warns that hand edits are gone. A schema that is no dependency yet is
  added to `schemaDependencies` as a stored reference (checked before
  anything is read); the project's own schema and a linked one are
  refused; routines, triggers and events are refused.
- `edit_schema(..., schema)`: the edits run on the reference file through
  `mariadb-lsp edit` with the request's `schema` null (the file names
  none); `base_hash` = the file's hash, which is the snapshot entry's
  `source_hash` while it is current; no migration, no pending update
  script; ops of routines, triggers, events and schemas refused. A new
  object goes after the last one of its kind, else after the file's last
  object, else after its header (`form` `create`).
- `set_schema_statements`: a CREATE or DROP qualified with a stored
  reference's schema goes into its file (tables, sequences and views
  only); `expect` takes `schema`; statement entries carry `schema`. A
  call may mix the project's and references' statements: one write.
  Renames and dropped columns (`renames`, `dropped_columns`) are the
  project's own tables'.
- Refused before anything is written: renames and drops of a referenced
  table or column the project's own foreign keys point at, also a
  `replace_table` without such a column (`refuse_referenced`).
- Renames in a reference move that schema's figures (`rename_in_diagram`
  with `in_schema`, `sakila.film` names too).
- A linked project's schema: `LinkedSchemaError` (a ValueError with
  `project_path`, absolute), text fixed for the extension: "The schema
  `<schema>` is kept in the linked project `<absolute path>`; change it
  there." The extension does not send edits for linked schemas (it reads
  `schemaDependencies` from `msm.get_project_information`), so the text is
  a fallback.

### PR 3b: foreign keys into referenced schemas

lsp-server #78 (decided 2026-12-16): the edit request's optional
`referenced_schemas` (the outline's shape; names of tables and columns
read, the rest ignored; `"referenced_schemas": true` in `edit --ops`; an
entry named like the request's schema is a bad request; written text in
the referenced entry's spelling). msm sends the snapshot's entries
unchanged where the binary has the flag; a key into a schema that is no
dependency gets msm's own message naming `schemaDependencies`.

As built (2026-12-16):

- `editing.referenced_schemas_request`: every edit of the project's own
  script (`plan_edit`, so `edit_schema` and `set_schema_statements`)
  sends the snapshot's `referenced_schemas` entries, reduced to the names
  of the schemas, tables and columns (`references.edit_request_entries`),
  where the binary says `"referenced_schemas": true` and the project has
  dependencies. Stored references and linked projects alike. The entries
  are made current first (`modeling._refresh_references`: a reference
  file or a linked project changed since the snapshot), and a
  `set_schema_statements` call plans its references' statements first, so
  a key may point at a table the same call adds to a reference.
- Refused before the binary runs, for a key that an `add_foreign_key`,
  `add_table` or `replace_table` adds with a qualified target other than
  the project's own schema (a key the snapshot's table has already is
  kept as it is, as the binary keeps it): a schema that is no dependency ("add `x` to
  the project's schemaDependencies setting"), and, for a dependency, a
  binary without the flag ("update mariadb-lsp"). A target the entry
  lacks (table or column) is the binary's `unknown-object`.
- Edits of a stored reference refuse a key into another schema: a
  reference keeps foreign keys between its own tables only, as the import
  leaves the others out. So the reference request sends no
  `referenced_schemas`.
- The renaming of the project's schema sends none (a rename edits no key
  target in another schema).
- Nothing changes in the snapshot or the answers the extension reads; the
  new refusals are plain ValueErrors.
- A key into a schema with a table named like one of the project's own
  (`REFERENCES sakila.film` beside the project's `film`) needs lsp-server
  #79 (merged 2026-12-16) for renames, column changes and index drops on
  the project's table; no `edit --ops` flag tells it apart.

## PR 4 (vscode-extension), PR 5 (ai-plugins)

Referenced schemas in the MSM Projects view, their cards, the table editor
on stored references and the hand-off to a linked project; the
schema-management skills.

## After: drift and the deployment check

- `compare_schema` side for a referenced schema against the live one:
  built, as follows (user decisions 2026-12-16).
  - `reference` (a name of `schemaDependencies`) on `compare_schema`
    (shell `reference`, mcp `reference`): expected is the reference's
    development state (`development`), actual `live`; other sides and
    `substitutions` are refused; `schema` defaults to the reference's name
    in the server's spelling. The answer has `reference: {name, origin,
    project?}`.
  - The development state is read now as the snapshot reads it
    (`modeling.read_referenced_schema`, the snapshot's entry where
    current); nothing is written. A stored reference without its file is
    refused (import it first).
  - Stored references: compared on the objects they hold only (an import
    may select some); the server's tables keep their foreign keys between
    those tables only (`live_catalog(..., keys_within=held tables)`, as the
    import). Routines, triggers, events, keys into third schemas: left out,
    no warning. Not equal: a warning names msm.import_schema_reference.
  - Linked projects: compared on all objects, their substitution
    placeholders replaced by their defaults; no hint.
- An optional deployment check (`check_references` on `deploy_schema`) that
  refuses a deployment where a referenced schema or table is missing:
  built, as follows (user decisions 2026-12-16).
  - `check_references` on deploy_schema (shell, mcp); None takes the
    project setting `checkReferences` (bool, default false).
  - Source: the deployed version's msm-catalog/1 row in Section 160 of its
    release file, substitutions applied (no mariadb-lsp): foreign keys into
    other schemas (schema, table, columns) and the other schemas' tables
    and views that views read (`reads`). Routines and triggers not checked.
  - Checked inside the deployment lock, after the version checks, before
    any script runs: the schema, each table or view, the key columns
    (information_schema.COLUMNS, names case ignored).
  - Missing: refused, listing each with what needs it; a missing schema
    that is a linked project names that project to deploy first; logged.
  - A release without a catalog row: a WARNING in the update log, the
    deployment goes on.
- Refreshing the references of a project after a project it links changed
  (asked by the extension): no new MCP tool; `references_only: true` on
  msm.update_schema_definition reads only the referenced schemas that are
  not current again, answering {files, warnings}; a project without a
  snapshot is refused (user decision 2026-12-16).
- The drift answer carries `source_hash`: the hash of the development side
  compared (the project's snapshot; with `reference` the entry's: the
  stored reference's file, the linked project's development hash), so the
  extension can tell when a diff is out of date (asked by the extension).
- `renameSchema` of a linked project updates the projects that link to it
  (user decisions 2026-12-16):
  - Which: the projects of the caller's project list with a linked entry
    whose path resolves to the renamed project's folder. A stored reference
    of the old name may be another server's schema: a warning only.
  - Each, in development only: the link names the new schema and folder
    (a relative path stays relative); the SQL that names the schema (the
    development script, its includes, the pending update script) through
    the language server's `rename_schema` op, which renames another
    schema's qualifiers too; the diagrams' figures (`schema`, the `sakila.`
    of their name), before the snapshot is made again where it was
    current. Releases are never touched; a project with releases gets a
    warning that its next release has to move its keys.
  - After the renamed project is in place, each under its own lock in a
    copy that takes its place; one that fails is left as it was with a
    warning, the rename stands. A dry run lists the files.
  - MCP: only projects with MCP access and paths the caller may write are
    changed; the others are counted in a warning, not named.
  - No parameter to leave them out. The answer gets
    `dependents: [{project_path, files, warnings}]`; `files` stays the
    project's own.
