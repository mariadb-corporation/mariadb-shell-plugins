# The sibling plugins

`msm_plugin` and `rest_plugin`: what was changed in them from here, how to run
their suites, and the failures that are theirs rather than ours.

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md).

## Current state

- **msm_plugin's project list (2026-11-04, `wip/msm-project-list`):** the schema
  projects a user works with, for the VS Code extension's MSM Projects view, kept by
  `msm_plugin/lib/projects.py` in `plugin_data/msm_plugin/projects.json` (the shell
  user) and `projects/<mcp_user_id>.json` (one per tenant), keyed by the project
  folder's absolute path with `folder` / `caption` / `color` details - the same
  rules and the same six color names as `connections.json`
  (`test_the_project_colors_are_the_connection_colors` pins `projects.COLORS ==
  config.CONNECTION_COLORS`). mcp imports `lib.projects` DIRECTLY (like
  `lib.source`) because the owner has no place in the shell-facing wrappers;
  the owner is the client identity's user (`general.get_client_identity(ctx).user`). Tools:
  `msm.get_project` for its detail `projects` (`project_path`, `folder`, `caption`, `color`, `schema_name`,
  `exists`, `last_released_version` from `projects.list_projects` itself, plus `development_version` read by the tool, null where unreadable), `msm.add_project` (through `require_allowed_path`), `msm.update_project`
  (`folder`/`caption`/`color`/`mcp_access` as `msm.add_project`, left out keeps, `""` clears; the project is `schema_project_path` in all three),
  `msm.remove_project` (list only, disk untouched); `msm.create_project` (with `folder`/`caption`/`color`,
  checked by `projects.normalize_details` before the folder is made) calls the
  wrapper with `add_to_project_list=False` and adds the result to the CALLER's list
  itself, so a tenant's project never lands in the server's own list. Registered in
  every mode, not gated on `--gui` (no secret in them, and multi-tenant mode refuses
  `--gui`). The msm plugin's own `ValueError`s reach the client as `ToolError`s
  through the registrar. Tests: `test_msm.py` (in-process, `ToolRecorder`, ctx None)
  and the "project list per user" block of `test_multi_tenant.py`; both monkeypatch
  `projects.get_data_path` to a tmp dir. With it the msm group is back in
  multi-tenant mode (multi-tenant.md decision 5).
- **A project left out** is the server's working directory, `os.getcwd()`. `_authorize_project`
  resolves it, checks it as if it had been given (allowed paths, MCP access) and returns the
  path the tool must hand on. Never call an msm function without `schema_project_path`: msm
  then takes its own working directory, the one `msm.cd` stored, which nobody checked: an agent
  could read and change a project kept from LLMs that way. The shell functions do use the
  `msm.cd` folder. Tests: `_WITHOUT_A_PROJECT` in `test_msm.py` calls every agent tool that takes
  a project without one; a new tool goes in there.
- **Schema rename (`msm.rename_schema`, msm_plugin `lib/renaming.py`, design in msm_plugin's
  PROJECT_CONTEXT):** called with the path normalized (`os.getcwd()` for none). On a
  non-gui server a project kept from LLMs gets the dry-run answer `reason: "restricted"`
  (message from `general.project_refusal`) and a `ToolError` from `require_project_access`
  for a real call; with a name it also authorizes the PARENT folder
  (`require_allowed_path`), as the rename works in a sibling copy and may move the folder;
  runs through `_with_checked_includes` with `lsp_path=_lsp_path()`, `owner` = the caller
  and `mcp_access_only=not is_gui_mode()` (dependency warnings never name hidden projects).
  Tests in `test_msm.py`: restricted, released, and a real rename when a binary with the
  `rename_schema` edit op is found (`MSM_TEST_LSP`, patched into `config.get_lsp_path`).
- **Schema diagrams (#82 section 160, #83 layout, #84 Workbench import, #85 views/routines/notes/images):** six tools in
  `lib/msm_functions.py` over `msm_plugin.modeling` (imported as `msm_modeling`):
  `msm.get_schema_diagrams` (the summary by default, `list_schema_diagrams`; with
  `diagram` that row and the snapshot, with `all_rows` every row: reads only),
  `msm.get_schema_diagram_image`
  (one ImageFigure's picture, the data URL `get_schema_diagrams` elides; for the VS Code
  extension's diagram viewer), `msm.edit_schema` (schema edits made in the SQL through
  `mariadb-lsp edit`, rows returned with pictures elided like `get_schema_diagrams`; the
  `lsp_path` is passed as for the snapshot tools), `msm.update_schema_definition`,
  `msm.edit_schema_diagram(action, diagram, ...)` (every write: `create`, `layout`,
  `set`, `rename`, `remove`; forwarded to msm's `modeling.edit_schema_diagram`, which
  holds the rules (`_DIAGRAM_ACTIONS`): an argument of another action is refused, naming
  the action and what it takes; set takes the name from the document; every answer a
  dict with `files`; create and layout pass
  `lsp_path`: they make the snapshot again when the script changed; `tables`, `views`,
  `routines`, `events`, `sequences` name what to show, tables only by default), and `msm.import_schema` with the source `workbench` (authorized like
  `msm.create_project`: the .mwb and target_path through `require_allowed_path`, the
  project folder - its name from the model's schema, so the model is read first in a
  worker thread - through `require_project_access`; registered with the `mcp_access` GUI
  argument; the msm call inside `checked_includes`, then `projects.add_project` with the
  client as owner; new-project steps shared with `msm.create_project` through
  `_require_new_project_access`, `_add_new_project` and `_with_checked_includes`).
  The diagram tools name the diagram with `diagram`, never `name`; the section reader is
  `msm.get_project` for its detail `section`, beside `msm.set_section_sql_content`.
  `msm.get_schema_diagrams` returns diagrams through `diagrams.elide_images` (an
  ImageFigure's data URL replaced by `image_size`, so no base64 reaches the LLM), and
  `msm.edit_schema_diagram`'s `set` keeps the stored picture of a figure sent without one (by id, in
  msm's `set_diagram`). `msm.split_sections(sections=None, schema_project_path=None)`
  wraps `msm_plugin.management.split_sections` (imported as `msm`) with `lsp_path`: it
  moves Sections 140/150/170 into breakout files by object kind (routines before views)
  and writes those files, so it goes through `_in_project` too. They and
  `msm.run_release_action` go through `_in_project(ctx, path, function, ...)`: `_authorize_project`, then the
  msm call in a worker thread inside `msm_plugin.lib.source.checked_includes(...)`
  with `db_functions.allowed_include` for the client's user, so EVERY file a SOURCE
  directive names is checked where msm reads (`source.read_include`) or writes it -
  the release's own expansion included. The contextvar is set inside the thread, not
  around `run_sync`. `lsp_path` is only `mcp setup --lspPath` (`config.get_lsp_path()`);
  without it msm searches itself (shell folder, PATH, ~/.local/bin), so no `--version`
  probe on the event loop. Tests: the "schema diagrams" block of `test_msm.py`.
- **The MCP docs live in the mariadb-shell repository**, `docs-ref/content/community/mariadb-shell/`.
  The pages in `mcp-server/` are written by hand: a tool, group or `mcp setup` option added,
  renamed or removed here needs its change there, in a PR of its own. `api-reference/` is generated
  from the plugins' `release/candidate` branch: never edit it, regenerate it for a release.
- **The msm tool set** (the user's rules: never merge a read with a write, as clients
  approve per tool - with one exception, the `dry_run` of `msm.import_schema`, to stay
  under the clients' tool limits; merge only where one call does what several could not; one tool name
  for agents and `--gui`, no aliases; the shell functions stay apart). Every read carries
  `readOnlyHint` (`read_only=True` on `tool_registrar`'s decorator; listed in `_READS` of
  `tests/unit/test_tool_names.py`, see server.md); a new read gets it too.
- **Project information:** `msm.get_project` returns for its detail `project` the settings and every
  version (`releasedVersions`, `deploymentScriptVersions`, `missingDeploymentScripts`,
  `unreleasedDeploymentScripts`, ...; msm's `lib.management.get_project_info`). There are no separate version tools.
- **Schema statement tool:** `msm.set_schema_statements(statements, base_hash?, expect?,
  renames?, dropped_columns?, replaces?)` is the one SQL-in tool for schema objects AND
  REST items: CREATE and DROP statements of both, mixed, one change (msm's
  `lib/statement_changes.apply_statements`, routed by mariadb-lsp `describe`, lsp-server
  #59). There is no separate drop or REST tool, in mcp or as a shell function: drops
  are DROP statements, REST items CREATE / DROP REST statements, both in this call.
  Wraps `msm_plugin.modeling.set_schema_statements` through `_in_project` with
  `lsp_path`, rows elided as for `msm.edit_schema`. Agents use it, not
  `msm.set_section_sql_content`, for objects and REST items. Tests:
  `test_schema_objects_are_set_and_dropped_through_the_tools` and
  `test_rest_items_are_set_and_dropped_through_the_tools` (a binary with the edit ops,
  REST `rest_statements` and `describe`, patched into `config.get_lsp_path`; skipped
  without one).
- **REST client SDK of a project's service:** `msm.dump_rest_sdk(service, directory,
  options?, schema_project_path?)` wraps `msm_plugin.modeling.dump_rest_sdk` through
  `_in_project` with `lsp_path`, after `require_allowed_path` on `directory` (it writes
  there). It writes the files `rest.dump_sdk_service_files` writes for a live service,
  made from Section 180 (see msm_plugin's PROJECT_CONTEXT, "REST client SDK of a project's
  service"); the VS Code extension's MSM Projects view calls it, and its Rebuild MRS SDK
  calls it again for a folder whose `mrs.config.json` has `msmProject`. The REST tools
  test also dumps through it where the binary's outline has `rest_object_details` and
  `rest_settings`.
- **MCP access per project (user):** every entry carries `mcpAccess`
  (file key, camelCase like `msm.project.json`; `mcp_access` in the listing),
  default False for what a `--gui` server adds or creates, True everywhere else, and
  True for an entry without it (pre-setting files). Enforcement is one place:
  `general.project_refusal(path, user)` (`require_project_access(ctx, path)` raises
  it; `path_refusal` adds the allow-list for `db.execute_sql_script`'s `file_path`,
  `source_dir` and SOURCE includes, which check paths without `require_allowed_path`), called from `require_allowed_path`
  outside GUI mode (so EVERY group's path arguments are covered, also in
  multi-tenant mode where None is checked as the cwd), plus directly by
  `msm.update_project` / `msm.remove_project` (no allowed-path check there: a
  missing project can be moved) and for the cwd when an msm tool's
  `schema_project_path` is left out (`_authorize_project`, outside multi-tenant mode only, where
  `require_allowed_path` already checks the cwd for None). `msm.create_project`
  checks the folder it makes or replaces, with or without `overwrite_existing`:
  a restricted entry whose folder went missing must not be re-added with access. It asks
  `projects.find_restricted_project(path, owner)`, which compares `realpath`s with
  `commonpath`, `""` taken as the cwd, case folded where the disk ignores it
  (macOS by default, not only Windows as `os.path.normcase` assumes). The argument is hidden outside `--gui` by
  `tool_registrar.register_with_gui_argument`, shared with `sandbox.run_action` (signature + `{gui_argument_doc}` placeholder at
  column 0, as `sandbox.run_action` does), not refused. Tests: the "MCP access to a
  project" block of `test_msm.py`, the "MCP access" block of `test_projects.py`.
- **Sibling `msm_plugin` was changed in an EARLIER session** (own commit, own suite: 9 pass
  — see the invocation note in Gotchas):
  - MySQL -> MariaDB rebrand of all PROSE/branding. Legal notices were NOT word-substituted;
    the USER instead ADDED a second line `Copyright (c) 2026, MariaDB plc.` under the
    existing Oracle line, leaving Oracle's notice and the "authors of MySQL hereby grant"
    FOSS exception intact. **Follow that additive pattern**; do not rewrite Oracle's LICENSE
    or the exception paragraph.
  - **The MariaDB notice is exactly `Copyright (c) 2026, MariaDB plc.`** — NOT "MariaDB plc
    and/or its affiliates." (that phrasing is Oracle's and is wrong for MariaDB) and not a
    bare "MariaDB". Both wrong forms existed and were normalized across 55 occurrences in 50
    files. Only the MariaDB line is ever rewritten; Oracle's "and/or its affiliates" stays.
  - `tests/conftest.py` now uses `from mysqlsh.globals import sandbox` +
    `sandbox.deploy/kill` instead of `mysqlsh.globals.dba.deploy_sandbox_instance` (this
    build of mariadb-shell has NO `dba` global), with `ssl: False` and an `int()` port.
  - `run_tests.py` prefers `mariadb-shell` over `mysqlsh`.
  - `lib/management.py deploy_schema` gained `backup: bool = False` (see Gotchas).

- **`msm_plugin` deployment fixes (2026-10-05, PR #36 `wip/msm_mrs_fixes`):** section 180 (REST) is now part of every deployment script (`33ca5919`), and section 010 of all templates sets `NO_AUTO_CREATE_USER` (`948ef4eb`) — without it a `GRANT` to a missing role created a passwordless user. Both reach the MCP `msm.*` tools unchanged; suite 16 pass. Details in `msm_plugin/.claude/PROJECT_CONTEXT.md`.
- **`rest_plugin` queries made valid under MariaDB's `ONLY_FULL_GROUP_BY` (2026-10-05, from the msm_plugin session, `d1c82c8c` on `wip/msm_mrs_fixes`):** `lib/content_files.py` and `lib/db_objects.py` dropped a redundant outer `GROUP BY <pk>` (selecting `al.changed_at` instead of `MAX(...)`), `lib/roles.py` lists every selected column in its `GROUP BY`. MySQL 8 accepts columns that depend on a grouped primary key; MariaDB does not, so `CREATE REST VIEW` failed (1055) inside MSM deployment scripts, which set that mode. `tests/conftest.py` now uses `sql_mode='ONLY_FULL_GROUP_BY'` instead of `''`: 247 pass, 2 skipped. Details in `msm_plugin/.claude/PROJECT_CONTEXT.md` (issue 12).

- **Sibling plugins touched again THIS session** (rebranding cherry-pick from
  `mariadb/rennox/rebranding` — 759c375d/7f119fd6/f11a3897 — plus follow-up fixes):
  - **`msm_plugin`: 9 pass.** `run_tests.py` fully de-`MYSQLSH`'d, `dot_mariadb_shell`,
    `pip install -r requirements.txt` + a return-code check. A `pip install ... msm` line
    was removed: `msm` is an unrelated PyPI package (a Minecraft server manager), and this
    plugin's own code comes from the runner's symlink.
  - **`rest_plugin`: 228 pass, 20 fail, 0 errors** (was 72 pass / 15 fail / 161 errors).
    `run_tests.py` gained the missing `pip install -r requirements.txt` step (it had NONE,
    so the declared `pytest-mock` was never installed -> 81 `fixture 'mocker' not found`
    errors), `pytest-asyncio` added to requirements (`asyncio_mode = auto` was already set
    in both ini files, so the plugin was the only thing missing -> 9 async failures), and
    the stale `"name": "mrs"` service expectation fixed in 12 places (see Gotchas).
    `--mysqlsh` renamed to `--shell-options`; `MYSQLSH_FLAGS` -> `SHELL_FLAGS`.
  - **All three `requirements.txt` had `pytest >= 6.1.2, <= 7.0`**, which resolves to
    exactly 7.0.0 — and 7.0.0 crashes on Python 3.14 with
    `AttributeError: module 'ast' has no attribute 'Str'` (`ast.Str` was removed in 3.12).
    Now `pytest >= 7.4`, no upper bound. Verified by bisecting on a real suite: 7.0.0
    crashes, 7.4.4 / 8.4.2 / 9.1.1 all pass. The inline package lists in the runners
    existed to dodge this pin; fixing the pin is what let them switch to `-r`.

- **`rest_plugin` reworked on `wip/mrs_schema_improvements` (2026-10-08, pushed, no PR yet;
  commits `35c80f6a`, `58714069`, plus uncommitted shell-option changes):**
  - Both suites deploy their OWN MariaDB sandbox on a free port and delete it afterwards
    (also on a failed setup): `tests/conftest.py` `init_mrs` publishes MYSQL_PORT /
    MYSQL_PASSWORD to `helpers.get_connection_data`; `scripts/run_grammar_test.sh` uses a
    temp config home with plugin symlinks, loads `grammar/test/sakila-schema.sql`, exits 1
    on any `ERROR`/`Syntax` statement result, takes `MARIADB_SHELL_OPTIONS`.
    `run_tests.py` was rewritten after this plugin's runner. No more fixed port 3388, so the
    "leaked sandbox on 3388" gotcha below is history for rest_plugin.
  - **MRS metadata schema 5.0.0**: every id/FK column `UUID` (was `BINARY(16)`), PKs
    `DEFAULT UUID_v7()`, `get_sequence_id()` returns `UUID_v7()`, ids in JSON are UUID
    strings, `*_SWAP` functions gone, `NO_AUTO_CREATE_USER` in section 010. Releases before
    4.1.6 deleted (MySQL-only DDL); release files generated with the msm functions.
    Python ids are canonical UUID strings: `lib.core.id_to_uuid` (was `id_to_binary`,
    accepts UUID / `0x` / base64 / bytes), `convert_ids_to_uuid`, `NIL_UUID`;
    `interactive.py` resolvers detect ids by value (`_as_id`). `DB_VERSION = [5, 0, 0]`.
    The mcp REST SQL tests pass against it unchanged.
  - Results (new shell, with the since removed `--disable-modules=mrs`): mrs 248 passed / 2 skipped, grammar
    test passed, `--mdupgrade` 4.1.6 -> 5.0.0 passed, mcp 596 passed.
  - Workbench: UUID is set via a `db.UserDatatype` and the new `UUID_Columns` plugin in
    `development/wb/Audit_Log_Triggers_grt.py` (the table editor's grammar rejects UUID).

- **The shell's global session (2026-10-10, `wip/mcp_dump_load`).**
  - `msm.deploy_schema`'s backup ran `util.dump_schemas` / `util.load_dump`.
    It switched the global session to the given one with `shell.set_session`
    first, without a lock and without switching back, so two deployments at
    once on an MCP server could run on each other's session.
  - msm now calls `lib.core.run_util(session, function, *args, options=)`,
    which switches the global session under a lock and switches it back.
    (It first passed the session in the utility's `session` option of
    mariadb-shell #73; #73 was dropped on 2026-10-12, see `util.md`.)
    - The lock lives in a module object in `sys.modules`
      (`_mariadb_shell_plugins_global_session`), so another plugin can share
      it.
    - `shell.set_session(None)` clears it again without closing anything.
  - **rest_plugin has its own `run_util`** (`lib/core.py`, same lock module
    name), used by the project dump/load in `lib/services.py`. It came with
    PR #41, now on main; this branch was rebased onto it on 2026-10-12, and
    msm's `lib/core.py` / `lib/management.py` are main's since then.
  - Tests: `msm_plugin/tests/unit/test_run_util.py` (5, fakes for
    `mysqlsh`). The msm suite: 20 pass, backup restore included (2026-10-12).
    Before the rebase, `test_the_lock_is_shared_by_every_plugin` failed
    against a shell with the built-in MRS module (#71): importing the old
    `rest_plugin.lib.core` raised "An SQL Handler named 'MRS' already
    exists", not an ImportError. On #44/#45, which have #41's rest_plugin,
    all 23 pass. On the rebased branch (2026-10-12, shell 26.10.2): msm 25
    passed, the lock test included; mcp 700 passed / 4 skipped; code_ext
    1368 passed.
  - The utilities still run in the shell's own process here, on whatever
    thread calls `msm.deploy_schema` (an MCP worker thread). #73 added a
    `Mysys_thread_guard` for utilities called from a script's thread,
    against a mysys segfault (no thread state for `my_errno`). It was not
    reproduced on mariadb-shell `main` (2026-10-12): all nine utilities,
    including their error paths, ran from a Python thread without a
    crash. The guard and a test for it sat on a local mariadb-shell branch,
    deleted on 2026-10-13 (the user's call); #73's diff on GitHub still
    has the code, should the crash ever turn up.

## Gotchas / things not to repeat

- **msm_plugin / rest_plugin suites**: run each as `mariadb-shell --py -f run_tests.py` from
  ITS OWN plugin dir, with `/opt/homebrew/bin` on PATH for `mariadbd`.
  On a shell with the built-in `mrs` module no extra option is needed: the rest_plugin
  registers no `MRS` SQL handler anymore. `-s <path>` is no
  longer needed now that the runners default from `MARIADB_SHELL` or
  `shutil.which("mariadb-shell")`.

- **`rest_plugin`'s suite leaks its sandbox on port 3388** whenever a run errors out, and the
  NEXT run then fails ~80 tests with `Port '3388' is already in use`. Two measurements were
  wasted on that echo. Kill the listener (`lsof -tnP -iTCP:3388 -sTCP:LISTEN`) and confirm
  the port is free BEFORE trusting any rest_plugin pass/fail count.

- **`service.name` is a DB DEFAULT EXPRESSION**, not a trigger and not set by
  `add_service`: `regexp_replace(url_context_root, '[^0-9a-zA-Z ]', '')`. Reading the table
  DDL and the triggers does NOT reveal it — only
  `INFORMATION_SCHEMA.COLUMNS.COLUMN_DEFAULT` does. So a service at `/test` is named
  `test`, and `/service_to_delete` becomes `servicetodelete` (`_` is stripped too).
  `"name": "mrs"` was only ever right for the table's default `/mrs` context root, which
  `add_service` now REJECTS as reserved. It was stale in 12 places across
  `tests/unit/helpers.py`, `test_core.py`, `test_services.py`, `lib/test_services.py` and
  blocked 80 tests in fixture setup. When a whole suite errors in one fixture, fix the
  fixture first and re-measure — the failure count went UP (6 -> 25) because unblocked
  tests then failed on their own merits.

- **`REGEXP_LIKE` does not exist in MariaDB** (MySQL 8 only). `mysql_tasks`' SQL calls it
  (e.g. `mysql_tasks_3.0.2.sql:1809`), so 3 rest_plugin tests die with
  `(1305) FUNCTION ... REGEXP_LIKE does not exist`. MariaDB form is the
  `REGEXP` operator / `REGEXP_REPLACE`. (The pattern `';[:space:]*$'` there also looks like
  a typo for `';[[:space:]]*$'`.) A real portability bug, not a test issue.

## Next steps

2. **Dump & Load is ported to the shell** (shell `5ca02fc70`, 2026-10-01), so
   `util.dump_schemas` / `load_dump` exist in builds from then on. NOTE: the
   `~/.local/bin/mariadb-shell` install (Sep 29) predates it and still lacks them; use
   `~/dev/shell/bld/bin/mariadb-shell` (`MARIADB_SHELL=...`) until it is reinstalled.
   - msm `deploy_schema(backup=True)` works: `test_deployment_backup_restores_failed_update`
     breaks an update and checks the dump is loaded back. `backup` still defaults to False.
   - `rest_plugin/lib/general.py` passes `backup=True` for the MRS metadata deploy again
     (the `mysql_tasks` deploy is skipped on MariaDB). Not exercisable yet: every metadata
     version before 4.1.6 is MySQL DDL (`VISIBLE`/`INVISIBLE` indexes) that MariaDB
     rejects, so no upgrade can run until a 4.1.7 exists. `test_md_upgrade` (`--mdupgrade`)
     fails installing 4.1.5 for that reason; its MariaDB role handling is fixed.
   - The two `test_service_as_project` skips are removed and both pass. They needed the
     shell fix `4aaf294c6` (routines/events of mixed-case schemas were silently left out
     of dumps on lctn=2 MariaDB, i.e. macOS). The `lib/` variant's GitHub steps no longer
     download `migueltadeu/tests-mrs-project` (a former Oracle employee's repo holding a
     MySQL dump, which the shell refuses to load into MariaDB): `mock_github_archive`
     patches `urllib.request.urlopen` to serve the just-stored project as a GitHub branch
     archive and checks the resolved archive URLs.

3. **`rest_plugin` suite (2026-10-02, bld shell with `4aaf294c6`): 247 pass, 0 fail, 2
   skipped** (`--mdupgrade` and a content-set test that needs a built project). msm: 14 pass.

10. Project list review leftovers on the mcp side (the msm_plugin side is in its
    PROJECT_CONTEXT Next steps): `msm.update_project` / `msm.remove_project` skip the
    allowed paths (they touch only the list; intended?), and `msm.get_project`'s list
    reads every project's files on the event loop, like the other msm tools.

9. (Optional) `gui/extension/package.json:1192` still labels the plugin "MySQL Schema
   Management" in the VS Code UI — outside msm_plugin, so left inconsistent by the rebrand.
