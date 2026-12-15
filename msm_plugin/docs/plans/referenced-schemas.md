# Referenced schemas: other schemas' objects in a project

Status: planned and agreed 2026-12-15. PR 1 merged (#196, review fixes
#198), 2026-12-15. Next: PR 2.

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

- Table, view and sequence figures get an optional `schema` (missing = the
  project's own); `reconcile_diagram` looks such a figure up in
  `referenced_schemas` and keeps the figures of an entry with `error`.
- `foreign_key_parent` returns a (schema, table) key, so a foreign key into
  a referenced schema gets a connection; the extension's
  `webview/src/modeler/connectionSync.ts` changes with it.
- `create_diagram` / `layout_diagram` take referenced objects as `{schema:
  [names]}`, only when named. Their cards get their own default colour and
  the schema name in the title.

## PR 3 (msm_plugin + mcp_plugin): writing references

- First check that `mariadb-lsp edit` takes `add_foreign_key` to a table of
  another schema; if it refuses (`unknown-object`), lsp-server needs to take
  the referenced catalogs as context first.
- `msm.import_schema_reference(connection_id, schema, objects?)`: the live
  import's SHOW CREATE cleaning, into the reference file; again = refresh.
  Default: tables and sequences.
- `set_schema_statements`: a qualified CREATE of a stored dependency's
  schema goes into its reference file; refused for a linked project or a
  schema that is no dependency.
- `edit_schema` gains `schema`, see Decisions.

## PR 4 (vscode-extension), PR 5 (ai-plugins)

Referenced schemas in the MSM Projects view, their cards, the table editor
on stored references and the hand-off to a linked project; the
schema-management skills.

## After: drift and the deployment check

- `compare_schema` side for a referenced schema against the live one.
- An optional deployment check (`check_references` on `deploy_schema`) that
  refuses a deployment where a referenced schema or table is missing.
- `renameSchema` of a linked project updates the links of the projects
  that name it (today: a warning).
