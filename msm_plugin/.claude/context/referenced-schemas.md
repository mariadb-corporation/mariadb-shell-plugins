# Referenced schemas

Part of the [msm_plugin context](../PROJECT_CONTEXT.md). Design and the user's decisions: `docs/plans/referenced-schemas.md` (change decisions there, not here).

## Model

- `schemaDependencies` in msm.project.json: a name = a **stored reference** (`development/references/<file>.sql`: unqualified CREATE statements, no USE, the project's notices as header, never released or deployed), or `{schema, project}` = a **linked project** (its development state read from its folder; msm never writes into it). `references.dependencies(settings)` reads them leniently; `references.checked` is the strict check of the settings writer.
- The snapshot (`development/schema_definition.json`) holds `referenced_schemas` entries (`diagrams.REFERENCED_SCHEMAS_MEMBER`), each with its own `source_hash`. `modeling._refresh_references(project, document, previous, lsp_path)` keeps a current entry and reads a stale one again (`_referenced_schema`, `_ReferenceSource.read`); one that cannot be read keeps its old objects with `error` and a warning, never blocking. `diagrams.referenced_entries(document)` is the lenient reader of the member.

## Diagrams

- **Referenced schemas on diagrams** (design and decisions: `docs/plans/referenced-schemas.md`). Table, view and sequence figures may carry `schema`: missing, empty or the project's own name (case ignored) = the project's own, anything else = one of the snapshot's `referenced_schemas` entries (`diagrams.figure_schema`; group figures are always the project's own). `diagrams.Catalogs(snapshot)` holds the own catalog (key None) and builds a referenced schema's only when a figure asks (`get`, `table(table_key)`, `unread` = entries with `error`; `_readable_entry` cleans an entry first, as the snapshot file may be hand-edited). `reconcile_diagram`: figures of an unread schema and connections starting at them are kept untouched; figures of a schema no longer referenced go. `diagrams.figure_label(figure, schema_name)` is the one name rule (`sakila.film` for another schema's object; a figure without its `table` member falls back to its name without the prefix): card titles, `_place`'s answer, `_add_object_figures`' names and diagram edits, which therefore get the project's schema (`apply_edits(document, edits, schema_name)`). Renames (`editing.rename_in_diagram`) touch the project's own figures; a rename in a stored reference passes `in_schema` and moves that schema's figures only (`sakila.old` names too). create/layout take `referenced={schema: [names]}` (tables, views, sequences share one namespace; shell wrappers pass it through `_plain`); msm adds those figures only when named, grey `REFERENCED_FIGURE_COLOR` `#D0D3D8`, through `_add_object_figures(..., schema=entry name)`. The extension's `syncConnections` keys tables the same way: a rule change goes in both.

## Writing stored references (`lib/reference_editing.py`)

- `ReferenceFile(project, dependency, check=True)`: a reference file's text, hash and cached outline; `_at` places a new object after the last of its kind (objects the same request drops do not count), else after the file's last object, else at a line after the header (the binary takes `after` only at a statement's end). `check` refuses routine/trigger/event/schema ops and foreign keys into another schema (a reference keeps keys between its own tables, as its import does). `plan` runs `mariadb-lsp edit` with `schema` null.
- `edit_schema(..., schema)` routes a dependency's schema to `edit_reference`: `base_hash` is the file's hash, no migration, `refuse_referenced` keeps the tables and columns the project's own foreign keys point at.
- `set_schema_statements`: a CREATE/DROP qualified with a stored reference's schema goes to `ReferenceStatements` (prepared, i.e. refused, before the copyright years move; planned after, and before the project's own plan). A DROP naming objects of two schemas is refused. A drop goes before the creates.
- `import_schema_reference` (shell `msm.importSchemaReference`, mcp `msm.import_schema_reference`, db group): SHOW CREATE of the schema's tables, sequences and views under the server's spelling of the schema name (`live_schema.server_schema_name`), cleaned as the live import cleans them, keys only between the stored tables (`live_schema.table_sql(..., other_schemas=False)`). Writes the whole file anew; an old file msm cannot read is replaced with a warning. A failure puts back every file (`editing.project_originals` / `restore`) and a references folder it made.
- A linked schema is refused with `LinkedSchemaError` (`project_path` absolute) and the fixed text the VS Code extension relies on: "The schema `<schema>` is kept in the linked project `<absolute path>`; change it there."

## Foreign keys from the project into referenced schemas

- `editing.referenced_schemas_request` (called by `plan_edit`, so by `edit_schema` and `set_schema_statements`): where `lsp.takes_referenced_schemas` (`"referenced_schemas": true` in `edit --ops`, lsp-server #78) and the project has dependencies, sends the entries made current (`_refresh_references`), with the tables a stored reference gets in the same call (`pending`), reduced to schema/table/column names (`references.edit_request_entries`, never the request's own schema).
- Refused in msm before the binary runs, for a key an edit adds (`references.keys_into_other_schemas`, through `diagrams.foreign_key_parent`): a schema that is no dependency, or a dependency with a binary without the flag. A key the snapshot's table has already is kept as is: the binary keeps an unchanged key into an unknown schema too. A missing target table or column is the binary's `unknown-object`.

## Drift of a referenced schema

- `compare_schema(..., reference=name)` (`lib/live_compare.py`): `_reference_catalog` reads the dependency's entry (`references.find`) through `modeling.read_referenced_schema` (raising; `_referenced_schema` is its lenient wrapper for the snapshot) and makes it a catalog named after the dependency; expected `development` against `live` only, no substitutions, `needs()` says both server and project. A stored reference narrows `objects` to what it holds (`_held_objects`; routines, triggers and events none) and reads the server with `live_catalog(..., keys_within=held tables)` (keys between the tables it holds only, whichever `objects` reads, as `import_schema_reference`); a linked project compares every object, its substitutions' defaults put in (`_substituted`). A stored reference that differs gets the re-import hint.

## Deployment check (`lib/reference_check.py`)

- `management.deploy_schema(..., check_references)`: None takes msm.project.json's `checkReferences` (`reference_check.SETTING`, read by `reference_check.setting`, a bool, optional). Inside the deployment lock, after the version checks and before the backup and scripts, `reference_check.check_references` reads the version's catalog (`stored_release_catalog`: the msm-catalog/1 row of Section 160 of its release file, SOURCE directives expanded, substitutions applied; no binary), collects `referenced_objects` (foreign key targets into other schemas with their columns, views' `reads` of other schemas) and asks the server (`information_schema.COLUMNS` per schema, case ignored). Missing → ValueError naming each with what needs it, plus "Deploy the linked project ... first" for a linked dependency; logged as ERROR. Substitution values go into the parsed catalog (`live_compare._substituted`), never into the raw VIEW SQL (a quote in a value breaks its literals). The server's system schemas (mysql, sys, information_schema, performance_schema) are never required: the deploying account may not see them. A release without a catalog row: the returned warning is logged as WARNING and the deployment goes on. Routine, trigger and event bodies are not checked.

## Gotchas

- A key into a schema with a table named like one of the project's own (`sakila.film` beside the project's `film`) needs lsp-server #79 for renames, column changes and index drops on the project's table; `edit --ops` has no flag for it.
- `source.contains_source_directive` only matches a quoted path (`SOURCE 'x.sql';`): an unquoted one is not a directive to msm.
- Code-review and simplify skills forked from the session read the main checkout, not a PR's worktree: apply their findings in the worktree by hand.

## Next steps

1. VS Code extension: the table editor on stored references, the hand-off to a linked project, cards and diagram tools for referenced views and sequences, a compare action on a referenced schema (`compare_schema` with `reference`).
2. ai-plugins: the schema-management skills (import a reference, keys into it).
3. `renameSchema` of a linked project updates the links of the projects naming it (today a warning).
