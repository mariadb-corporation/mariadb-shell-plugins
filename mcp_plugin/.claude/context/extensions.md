# Extension groups: MCP tools of other shell plugins

Any shell plugin offers a function as an MCP tool with
`@plugin_function(..., mcp={"group": ...})`; this plugin serves it. Built on
branch `mcp-extension-tools` in both repos (2026-11-12), from the plan the user
approved (artifact https://claude.ai/artifact/V9zamb6H2gtrhTM4ejfwmX).

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). The server wiring it plugs
into is in [server.md](server.md), the sessions in [connections.md](connections.md),
the tasks in [util.md](util.md) and [dba.md](dba.md).

## Architecture / key decisions

- **Declared in the shell, checked here** (user decisions: the declaration on
  `@plugin_function`; then, after the simplify review, the rules moved here).
  mariadb-shell's `registrar.py`: `plugin_function(..., mcp=None)` ->
  `FunctionData.mcp`, stored AS GIVEN like `web=`; `_mcp_definition` only
  refuses a non-dict (`mcp=True`). This plugin owns the meaning, so a new
  option needs no shell release: `check_definition` (keys `group` required, not
  a built-in group; `name` default `_snake_case` of the FQN's last part;
  `readOnly`, `destructive`, `task`, `gui` bools; `paths` a list) and
  `ExtensionTool._read_signature` (each path a PUBLISHED parameter - so not
  `session`, nor `task` in a task tool). A broken definition is logged at every
  server build (`server: the MCP tool of <FQN> is not served: <why>`) and left
  out of `available_groups()`; a typo shows at server start, not plugin load
  (the accepted trade-off). Shell test: `plugin_decorator_norecord.py`, the
  `MCP` chunks (stored as given, MCP-only not in the shell, a non-dict).
- **Task tools follow what was registered**: `tool_registrar`'s `tool(...,
  starts_tasks=True)` marks the server (`tool_registrar.starts_tasks`), and
  `build_mcp_server` adds `task.*` when one was; extension task tools pass
  `starts_tasks=tool.mcp["task"]`. Replaced `general.TASK_FUNCTION_GROUPS` /
  `serves_tasks` (see dba.md).
- **Discovery** (`lib/extension_functions.py`): `registrar.get_registry()` read
  when a server is built; `getattr(definition, "mcp", None)` so an older shell
  reads as none. `_registry()` is the one seam the tests patch.
- **Group names**: the user's choice, `mcp={"group": ...}`. A built-in group or
  `task` is never an extension group (`_RESERVED_GROUPS`): left out of
  `available_groups()`, refused by `check_group_name` (which
  `check_definition` uses), logged at build.
- **Switching on: all three ways** (user decision): `--functionGroups` names one
  for a run (an unknown name is an error listing the groups offered);
  `settings.json` `extensionGroups` is served when no groups are named
  (`config.get/set_extension_groups`); `mcp setup --extensionGroups=<list>` and
  the menu entry "Switch an extension group on or off" (only shown where a group
  is offered or set) edit it. A set group no plugin offers is skipped with a log
  line (`server._default_extension_groups`), not an error. `--show` reports
  `extension_groups: {served_by_default, available}`.
- **Multi-tenant serves none** (first version): `_check_multi_tenant` refuses an
  extension group with its own message, and the multi-tenant default never adds
  them.
- **Publishing** (`ExtensionTool`): the SDK builds the schema from the
  function's signature and calls it with keywords, so `_make_tool_function`
  gives a plain `async def function(ctx: Context, **arguments)` a
  `__signature__` (as `register_with_gui_argument` does): `ctx`, then every
  published parameter keyword-only (so required/optional order cannot clash),
  types from the docstring's `(type)` via `_TYPES` (`Optional[...]` for a
  `None` default, `Any` untyped). `ctx` keeps its real annotation, which is
  how the SDK finds it (`get_type_hints`). Description = brief,
  details (shell markup `<b>`/`@li` made plain), an `Args:` block of the
  PUBLISHED parameters (connection_id line, `options` with its Keyword Args),
  the task sentence. Over 4,096 characters is logged.
- **Filled-in parameters**: `session` -> published `connection_id` (required,
  first), call wrapped in `db_functions.use_session(connection_id, client)` on a
  worker thread; served only with the db group, else logged and left out.
  `task` (only with `mcp.task`) -> the shell `Task`. `**options` -> `options`
  object spread back; an option naming a real argument is refused. `ctx`,
  `connection_id`, `options`, `_x` as plugin parameter names, `*args` and
  positional-only parameters make the tool unservable (logged).
- **Order inside a call**: `require_allowed_path` for each `paths` parameter
  first (it may elicit, so never under a connection's lock), then the session.
- **Tasks**: `tasks.create(group, name, tool_name, client, 4, {"tool",
  "connection_id"})`; `session_opener` resolved before the task starts (a wrong
  connection fails the call), a fresh session per task, closed in `finally`.
  Registered with `starts_tasks=True`, so the `task.*` tools come with it.
- **Results** go through `_plain`: a run_sql result -> its rows exactly as
  `db.execute_sql` reads them (`db_functions._read_result_set`), the shell's
  Dict/List, dates (isoformat), Decimals (str), anything else `str`.
- **Which groups are extension groups**: `extension_functions.extension_groups_in`
  (not in `SUPPORTED_FUNCTION_GROUPS`), used by `build_mcp_server` and the one
  multi-tenant refusal, which names built-in and extension groups each with
  its reason. `available_groups()` reads the registry entries only (no
  signature inspection); `setup_cli.extension_group_rows()` is the listing the
  menu and `--show` share.
- **Errors**: the plugin raises `mysqlsh.Error`; `tool_registrar` converts it
  (client sees `str()` of it). Our own refusals use `tool_error`.
- **Logging**: one `[mcp] server: serving extension tool <tool> of <FQN>` line
  per tool, one `... not served: <why>` per refusal. `gui` tools without
  `--gui` are left out silently.

- **MSM extensions** (`msm=` on `@plugin_function`, msm_plugin's
  `context/extensions.md`) are not extension groups. They are served by two
  tools in `lib/msm_functions.py`: `msm.list_extensions` (read-only) and
  `msm.run_extension` (both through `_in_project`, `lsp_path=_lsp_path()`;
  outside a project `list_extensions` calls msm's `lib.extensions` with the
  project None, so it answers without last runs).
  **`run_extension` checks every option declared `input: "directory"`** like
  any other path: resolved as msm resolves it (`extensions.directory_path`,
  a relative one in the project folder), then `general.require_allowed_path`.
  Unchecked, an allowed extension could write outside the allowed paths or
  into a project kept from LLMs. A new parameter kind that names a file or
  folder needs the same check.
  They follow the same rule (user decision 2026-12-17): installing a plugin
  gives agents nothing. The `--gui` server lists and runs every extension. A
  server without `--gui` serves only the ids in the `msmExtensions` setting
  (`mcp setup --msmExtensions`, `config.get/set_msm_extensions`). The setting
  is read once when the server starts, like `extensionGroups`. With an empty
  setting the two tools are not registered at all, since every tool counts
  against a client's limit. A run of an id not on the list is refused with
  "...not allowed on this server: the user allows one with `mcp setup
  --msmExtensions`." The ai-plugins CLI guards map `msm list-extensions` and
  `msm run-extension` to these tools, so the shell CLI is no way around the
  list.
- **`config._get_names` / `_set_names(setting, names, check)`** are shared by
  `extensionGroups` and `msmExtensions`. They read leniently, store each name
  once, and a `check` that raises ValueError becomes `mysqlsh.Error`. A third
  list setting should use them too.

## Files that matter

- mariadb-shell `python/packages/mysqlsh/plugin_manager/registrar.py`
  (`_dict_definition` for `mcp=` and `msm=`, `_python_name`), refreshed into the build by the
  `python_extensions` target.
- `lib/extension_functions.py` - everything above.
- `lib/server.py` - `start()` (available groups read once, defaults, unknown
  names), `build_mcp_server` (built-ins by `_FUNCTION_GROUP_REGISTRARS`, the
  rest as extensions), `_default_extension_groups`, `_check_multi_tenant`.
- `lib/config.py` `get/set_extension_groups`, `get/set_msm_extensions`,
  `_get_names`/`_set_names`; `lib/setup_cli.py` `_set_extension_groups`,
  `_extension_groups`, `_print_extension_groups`, and `_set_msm_extensions`,
  `_msm_extensions` ({allowed, available}), `_print_msm_extensions`;
  `lib/setup.py` `_extension_groups_menu_entries`, `_toggle_extension_group`.
- `tests/unit/test_extension_tools.py` (22; `saved_settings` in conftest,
  `helpers.finished` shared with test_util) and the fixture plugin
  `tests/fixtures/extension_plugins/mcp_ext_test/` (group `ext_test`).
- Docs: README "Tools of other shell plugins (extension groups)"; mariadb-shell
  `docs-ref/.../extending-mariadb-shell/plugins.md` "Offering a Function as an
  MCP Tool" and `.claude/skills/create-shell-plugin/SKILL.md`.

## Gotchas

- **`MARIADB_SHELL_PLUGINS_PATH` replaces the user plugin folder.** The stdio
  tests add the fixture folder to it (`fixture_plugin` fixture), and include the
  user folder (where run_tests.py links mcp_plugin) when it is unset. The shell's
  `plugin_decorator_norecord` test fails wholesale in a terminal that exports
  it: run the shell tests with `env -u MARIADB_SHELL_PLUGINS_PATH -u
  MARIADB_SHELL_DISABLE_BUILTIN_PLUGINS`.
- **Shell scripted tests run line by line**: a `def` with blank lines in its
  body ends early (IndentationError on the next lines). The shell test builds
  ONE plugin with every invalid definition, each `plugin_function(...)(f)` in
  a `try` (it prints, then raises), so one shell run checks them all.
- **`--quiet-start=2` hides what plugins print while loading** (the
  "Could not register function" lines), so the shell test's error checks call
  `testutil.call_mysqlsh` without it, not `__call_mysqlsh`.
- One row comes back from `helpers.tool_payload` as the row itself (one content
  block per list element).
- `FunctionData(function, fully_qualified_name=..., shell=False, mcp=...)` builds
  a registry entry without touching the shell's objects: what the tests use.

## Next steps

- A demo plugin, as a separate project (user decision): `session`, `paths`,
  `task` and `**options` once each, with a README.
- The ai-plugins copies of `create-shell-plugin` (`additional-skills`, vendored;
  re-run `sync-skills.sh`) do not have the `mcp=` section yet.
- Later, not in v1: tenants, server instructions from extensions, moving the
  wrapper modules (`rest_functions.py` and others) onto this, elicitation from
  plugin code.
