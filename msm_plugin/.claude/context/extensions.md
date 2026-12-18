# MSM extensions

Back to [`../PROJECT_CONTEXT.md`](../PROJECT_CONTEXT.md).

Functions of other MariaDB Shell plugins that work on a schema project,
declared with `msm={...}` on the shell's `@plugin_function`, the way `mcp=`
declares MCP tools. Users run them from the shell (`msm.listExtensions`,
`msm.runExtension`), from agents (MCP `msm.list_extensions`,
`msm.run_extension`) and from the VS Code extension's puzzle-piece wizard.
The pilot replaces the MRS metadata project's Workbench plugin
`development/wb/Audit_Log_Triggers_grt.py`.

The decisions, the PR order and the wizard's contract are in
`docs/plans/extensions.md`; the reference for authors is `docs/extensions.md`.
The ai-plugins skill `mariadb-schema-management-extension` tells agents how
to write one.

## Architecture / key decisions

- **Declaration (user decision 2026-12-17).** The shell's registrar only
  checks that `msm=` is a dict and stores it as given (`FunctionData.msm`;
  mariadb-shell `registrar._dict_definition`, shared with `mcp=`). msm owns
  the meaning, so a new key needs no shell release. There is no metadata
  function: description, parameters, types and defaults come from the
  docstring and signature. `msm={}` adds only what a docstring cannot say:
  `caption`, `icon`, `targets`, `objects` ({kinds, default all|none}) or
  `object` ({kinds}), and `parameters` ({name: {caption, choices}}).
- **Registry reading** (`lib/extensions.py`). `_registry()` is the test seam
  (tests patch it). `Extension(definition)` runs `check_definition` and
  `_read_signature`, and any failure is stored in `.problem`. The rules: the
  first parameter is `schema_project_path`; `objects` or `object` is in the
  signature exactly when the definition has it; an `objects` parameter needs
  a default; `**kwargs` options documented under `Keyword Args:` become
  parameters; no `*args` and no positional-only parameters. A broken
  extension is listed under `problems` and never raises.
  `_offered_and_problems()` reads the registry once per request. The id is
  the fully qualified name, e.g. `msmCoreExt.generateAuditLogTriggers`.
- **Run** (`run_extension`, `@changes_project`: holds the project lock and
  moves the copyright years once). It checks the arguments
  (`Extension.arguments`: kinds, types, choices, required), runs the
  function inside `running()` (a contextvar `Run` that collects files and
  warnings, so `extension_api` knows the extension and the lsp path), pops
  `message` and `warnings` from a dict answer, and records `lastRun`
  ({objects|object, options, source_hash}) under
  `msm.project.json` → `extensions.<id>`. The same entry also holds `state`
  (the extension's own, via `extension_api.get_state`/`set_state`) and
  `files` (the generated parts it owns). `list_extensions(path, target)`
  adds each extension's `last_run` and `stale` (the development script's
  hash differs from the hash of the last run). It works without a project
  (no path, and the working directory is not a project).
- **`extension_api`** (`lib/extension_api.py`), the only msm surface an
  extension should use: `warn`, `get_project_settings`, `get_schema_snapshot`
  (msm-schema/1, own schema only, a deep copy), `get_state`/`set_state`,
  `apply_statements` (`msm.set.schemaStatements` semantics, e.g. to create
  the audit table) and `write_generated_part`.
- **Generated parts (user decision 2026-12-17).** `write_generated_part(path,
  section_id, file_name, sql, title)` writes a whole breakout file under
  `development/sections/` that the extension owns. It is not a set of single
  statements.
  - The section and its SOURCE directive are read from **mariadb-lsp's
    outline** (`sections`, `includes`: file, range, slice), never by regex.
    The user corrected an early regex draft.
  - A new file gets msm's breakout header and a directive at the end of the
    section.
  - An included file keeps the header its `[lnN:]` slice leaves out, so the
    MRS file is taken over as it is.
  - A slice with an end is refused, and so is an existing file that the
    section does not include.
  - Once the project has a release, the views, triggers, events and routines
    the file no longer creates get a DROP in the pending update script
    through `editing.migration_statements`, which adds IF EXISTS and puts
    routines into 260. Tables and sequences are only warned about.
  - A snapshot that was current is made again.
  - Allowed sections: `GENERATED_SECTIONS` 130/140/150/170/180/190.
- **Diagram target (user decision).** `msm={"diagram": {}}` plus a
  `diagram` parameter (default None) makes an extension work on a diagram;
  only such an extension may list the target `diagram`, which is its default
  target when it has no `object`. A run's `diagram: {name, figures}` is
  checked (`_checked_diagram`), then `resolved_diagram` refuses an unknown
  diagram, drops figure ids the diagram lacks with a warning, and adds
  `objects`: the own-schema tables, views and sequences the figures show and
  the routines (split into procedures and functions by the snapshot) and
  events of group figures; other schemas' figures, notes, images and REST
  objects give none. It combines with `objects`. `lastRun` keeps only
  `{"diagram": {"name"}}`. Diagram changes go through `extension_api`'s
  `create_diagram`, `layout_diagram` and `edit_diagram`, thin wrappers of
  modeling's (nested `@changes_project` runs inside the run's change), which
  note the files and the diagram for the answer's `diagrams`; reading is
  `list_diagrams` / `get_diagram`. No inverse edits: a run's diagram changes
  are not undoable in the viewer.
- **Placement skips generated files** (`lib/placement.py`). `_Placer` builds
  `generated_includes` from `extensions.generated_paths`, and objects in
  those files are no anchors. `section_includes` leaves them out, so a
  user's new object never lands in a file that the next run rewrites.
- **Bundled extensions.** `extensions/<name>/init.py` files are loaded by
  `load_bundled_extensions()` from msm's `init.py`, because the shell does
  not scan the subfolders of a plugin that has its own `init.py`. Each one
  runs with `runpy.run_path`, with its folder put on `sys.path` for the
  call. An extension already in `sys.modules` is skipped, and errors are
  only logged. A shell release ships them the same way: mariadb-shell's
  `scripts/stage_external_plugins.sh` copies `msm_plugin` whole (it strips
  only dot, `internal` and `__pycache__` folders, and tests and runner files
  at the plugin's root, since msm has its own `init.py`), and
  `install_bundled_plugins()` installs the tree recursively.
- **Agents (user decision).** These follow the standard for other plugins'
  MCP tools: the `--gui` server serves every extension; a server without
  `--gui` serves only those named in `mcp setup --msmExtensions`. Details are
  in mcp_plugin's `context/extensions.md`.
- **Two MCP tools (user decision).** `msm.list_extensions` (read-only) and
  `msm.run_extension` stay separate, not one `msm.extension(action=...)`: the
  read-only hint is per tool, and clients auto-approve by it. Later write
  actions (removing an extension's output, resetting its state) go into one
  write tool with `action`, as `msm.edit_schema_diagram` does.
- **The selection is the whole state (user decision).** A run regenerates
  the extension's file from the selection it gets, so an object left out
  loses its generated part. The wizard pre-selects `lastRun.objects` plus the
  item it was started from (`docs/plans/extensions.md` § "Contract for the
  wizard"); msm needs no merge rule. What a client relies on:
  - `lastRun` is not filtered: a name the schema lacks makes the run fail
    ("The schema has no table x.") before anything is written, so the
    client checks names against the snapshot.
  - An empty selection (`{tables: []}`) is valid: it removes every
    generated trigger. `objects` null means the extension's default and is
    stored as a null `lastRun.objects`, so clients send the explicit list.
  - A required parameter refuses both a missing value and null; an optional
    one left out takes its default.
  - The run holds the project lock (a blocking flock), so a concurrent
    diagram save waits instead of being refused.
  - Extensions and their `targets` are the same for every project (they
    come from the loaded plugins); a plugin installed later needs a server
    restart.

## The core extensions (`extensions/msm_core_extensions_plugin/`)

- **A collection that ships by default** (user decision): class `msmCoreExt`
  in `init.py`, one module per extension that carries its own
  `@plugin_function` (init.py imports them after the msm= check);
  `common.api()` imports `extension_api` at call time. New useful
  extensions go here. Selections go through `extension_api.select_objects`.
- **`exportSchemaOverview`** (`schema_overview.py`): Markdown or HTML of the
  objects by kind, each with its COMMENT, the comment lines above its
  statement, columns,
  indexes, FKs, routine parameters, trigger/event facts, and its statement
  from `extension_api.get_object_sql`. `directory` is required and has
  `input: "directory"`: `Extension.arguments` resolves such a parameter
  (`directory_path`: `~`, relative = the project folder's) and lastRun keeps
  the raw value. The HTML is one file:
  `icons/*.svg` (the VS Code extension's MSM view icons, minified) as CSS
  data URIs, `<details>` per statement, filter and expand/collapse-all JS,
  `prefers-color-scheme` dark theme. It writes nothing into the project.
- **`get_object_sql`** cuts the statement by the snapshot object's `range`
  (UTF-16 positions, `source.position_offset`) in its file
  (`editing.object_file`), read through `source.read_include` and cached per
  file while unchanged. The comment is the run of line comments
  (`statements._is_comment_line`) and /* */ blocks right above, up to a
  blank line; blank, DELIMITER and the object's `DROP ... IF EXISTS` lines
  in between are passed over, as msm's placement does. It never goes above
  the floor placement uses: the section banner (`script_format.find_banners`)
  in the script, the header an include's SOURCE slice leaves out
  (`source.directive_slices`). msm's object banner (`statements.banner`,
  also `-- CREATE PROCEDURE \`x\`` and Workbench's `-- Table \`x\``) is
  dropped with its rules, and a comment under a rule line a blank line
  apart is a group heading (`-- CREATE PROCEDUREs`), not the object's. On
  the MRS project only the real doc comments remain.
- **`colorFigures`** (`figure_colors.py`): `set_figure` color on the
  selected figure ids.

### The audit log triggers

- It is a port of the GRT script. `audit_log.py` is pure code that takes
  snapshot dicts, so it is testable without lsp. `audit_log_triggers.py`
  holds the run, and `init.py` the `@plugin_function("msmCoreExt.generateAuditLogTriggers",
  msm={...})`, with targets project/schema/table and `objects` {kinds
  [tables], default all}.
- Every selected table gets 3 triggers, `<table>_AFTER_{INSERT,UPDATE,DELETE}_AUDIT_LOG`,
  in a file in Section 150. The default file is
  `150-50_audit_log_triggers.sql`; the MRS project keeps `150-40_...` through
  `state.file`. A table opts out with `no_audit_log` in its comment. BLOB and
  TEXT columns are left out of the JSON; `BIT(1)` becomes IF;
  `BINARY` becomes `CONCAT("0x", HEX())`. A trigger name over 64 characters
  is refused.
- **`row_id_type`** (user decision): UUID (the default, as in MRS), BIGINT or
  VARCHAR(255). With UUID, a UUID key is kept as it is and an integer key
  becomes `CAST(LPAD(HEX(x), 32, '0') AS UUID)`. BIGINT takes integer keys
  only; VARCHAR takes any key as it is. Any other key gets NULL and a
  warning.
- The extension creates `audit_log` with `apply_statements` when the table is
  missing. If it exists, the extension reads the id type from it and warns
  when it differs from the option. The selection and the trigger names are
  checked before the table is created.
- Changing `file_name` from one run to the next only warns about the
  earlier file: msm does not remove it.
- **Byte-for-byte test**: `MSM_TEST_MRS_PROJECT=<mariadb-shell>/mysqlshdk/libs/mrs/db_schema/mariadb_rest_service.msm.project`
  compares the output with the committed `150-40_audit_log_triggers.sql`.
  It needs the old trigger table order as the selection, which is the old
  Workbench model's order. The test is skipped without the variable.

## Files

- `lib/extensions.py`: registry, checks, project entries, `Run`,
  `list_extensions`, `run_extension`, `load_bundled_extensions`.
- `lib/extension_api.py`: what extensions call, the diagram calls too.
- `extension_functions.py`: shell `msm.listExtensions`, `msm.runExtension`
  (`objects`, `object`, `options`, `options_file`, `lsp_path`).
- `extensions/msm_core_extensions_plugin/`: `init.py`, `common.py`,
  `audit_log.py` + `audit_log_triggers.py`, `schema_overview.py` +
  `icons/`, `figure_colors.py`, `README.md` (the collection's list).
- `tests/unit/test_extensions.py`: definitions, listing, runs, `lastRun` and
  stale, generated parts (new, included, released drops), placement, audit
  rules, the MRS byte-for-byte test, `get_object_sql`, the overview and
  the figure colours.
- `docs/extensions.md` (authors), `docs/plans/extensions.md` (decisions, PRs,
  the wizard contract).

## Next steps

1. MRS metadata project in mariadb-shell, after a shell release with `msm=`:
   run `msmCoreExt.generateAuditLogTriggers` once to store `lastRun` and
   `state.file`, remove
   `development/wb/Audit_Log_Triggers_grt.py`, and take the project's
   one-time move of the snapshot into `schema_definition.json` with it. This
   keeps the project's versions (memory: project updates keep versions).
2. Automatic re-runs of stale extensions, for example before
   `prepareRelease`. For now there is only the `stale` hint (user decision
   2026-12-17).
3. More useful extensions for the `msmCoreExt` collection.
4. Possibly: refuse rename/replace edits of objects inside a generated file
   (today placement only skips them as anchors).

## Gotchas

- **The shell needs `msm=` in its registrar.** On an older shell,
  `@plugin_function(..., msm=...)` raises a TypeError. The bundled core
  plugin checks for the parameter and raises ImportError, so it is skipped
  and msm itself still loads. Tests need a shell build with the new
  registrar: after pulling mariadb-shell, build its `python_extensions`
  target, which copies the Python packages into the build.
- **Never hand-edit a generated file.** The next run replaces everything
  after the header. Change the extension's input (selection, options,
  table comments) instead.
- A docstring line ending in `:` inside `Args` breaks the shell's parser, and
  an undocumented parameter makes the shell refuse the function ("Missing
  arguments documentation"). This applies to test fixtures' inner functions
  too.
