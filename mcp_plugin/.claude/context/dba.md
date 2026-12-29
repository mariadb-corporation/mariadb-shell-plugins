# The dba group, and the task tools

The MCP side of the dba plugin (cloud deployments, see
[`dba_plugin/.claude/PROJECT_CONTEXT.md`](../../../dba_plugin/.claude/PROJECT_CONTEXT.md)):
the `dba.*` tools, the MCP API keys `mcp setup` stores, and the `task.*`
tools every background task is followed with.

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). The util tasks are in
[util.md](util.md).

## Architecture / key decisions

- `lib/dba_functions.py` (`FUNCTION_GROUP_DBA = "dba"`, in
  `SUPPORTED_FUNCTION_GROUPS`, not in `MULTI_TENANT_FUNCTION_GROUPS`: the keys
  are the server's, so every tenant would reach the same vendor accounts).
  Registers nothing (a `log_event`) where `dba_plugin.dba_core.lib` does not
  import. The dba plugin is a shell plugin group (`dba_plugin/dba_core`,
  `dba_plugin/vendor_<name>`), so its modules are `dba_plugin.dba_core.*`;
  `setup_dba.is_available()` asks `find_spec("dba_plugin.dba_core")`, which
  imports the group package and raises `ImportError` without it (-> False).
  `run_tests.py` links the whole group folder into the config home's
  `plugins/`, so the real vendor plugins load next to the tests' stub vendor.
- **Who gets what:** every client gets `dba.get_vendor_info(detail)` and
  `dba.change_vendor_object(action, dry_run)`, an agent with the `MCP:` keys,
  `--gui` with the `GUI:` keys. An agent's `update` is refused but for
  `dry_run`, which validates. `_check_arguments` refuses what a detail or
  action (`_INFO_DETAILS`, `_CHANGE_ACTIONS`) needs and lacks, or does not
  take. List answers are wrapped (`{"vendors": [...]}`), so the tool always
  answers an object (user decision 2026-12-29). With `--gui` also
  `dba.set_api_key`, and the ten vendor tool names published in 26.12.2
  (`gui_only`) with their old parameters and answers, until the extension has
  moved. The shell functions (`dba.list.vendors` and so on) keep their names.
- **Agents create and delete only objects that are pay-per-use at their
  smallest** (user decision 2026-12-11; nothing is truly free: MariaDB Cloud
  serverless bills compute past a monthly allowance and storage per GB-hour): every
  dba tool passes `**_policy_args(gui, ctx)` (an agent `Caller` unless
  `--gui`, `DefaultPolicy(allow_billed=config.get_dba_allow_billed_objects())`);
  `operations.create_object` / `delete_object` refuse an agent's billed object
  (`Vendor.is_free_to_create` / `is_free`) with `BilledRefusal`, a
  `BilledObjectError`, before any task starts; `_run` adds
  `BILLED_HINT` (the user's `mcp setup --allowDbaBilledObjects=true`, not the
  agent's). The setting `dbaAllowBilledObjects` in settings.json (stored only
  when true) is read at every call. The extension (`--gui`) is never limited.
  Since create/delete are task tools, an agent now gets the `task.*` tools
  with the dba group.
- **A created MariaDB server becomes a connection** (plan agreed
  2026-12-11): `dba.change_vendor_object`'s create passes
  `on_ready=store_connection(kind)` - the `GUI` kind with `--gui` (the user
  grants agents access in the extension), else `MCP` - which asks the vendor's
  `connection_address` and `connection_credentials`, stores
  `mariadb://<user>@<host>:<port>` with the password in the secret store,
  filed in `/<vendor display name>` with the object's name as caption, and adds
  only `connection` (the URI) to the task result. Its delete
  passes `on_deleted=drop_connections`, which drops every stored connection of
  any kind at that host and port (stored URIs normalized first, so one without
  the default port matches) once the object is gone - not when the delete
  fails - and ends the sessions open on them (`db_functions._drop_connections_on`,
  as `db.delete_connection` does); `store_connection` does the same for the
  spellings it supersedes. Objects without an address (VMs) get none.
- **The four topology tools** (`_register_topology_tools`, see dba_plugin's
  `context/topology-manager.md`): `dba.get_topology`, `dba.edit_topology`,
  `dba.get_deployment`, `dba.run_action` (`starts_tasks`, destructive: the
  delete is one of its actions, a merged tool carries its strictest
  action's hint), served to every client; the two reads are `read_only`. Async: `_call` authorizes
  `topology_path` with `general.require_allowed_path` (as msm does; a
  deployment named by id is authorized by the project file its record
  names), then runs the library off the event loop through the same `_run`
  as the vendor tools. The caller is a person with `--gui`, else an agent;
  the policy is `DefaultPolicy(allow_billed=config.get_dba_allow_billed_objects())`;
  a policy `ask` goes to the user through `general.confirm` via
  `anyio.from_thread.run`. The deployment tools pass `context` (GUI keys
  with `--gui`, else MCP keys) and the client's task `owner`. Defaults
  (`detail`, `lines`, `limit`) are the library's: the wrappers pass None.
- **Create, update and delete start a task** owned by the client
  (`tasks.owner(general.get_client_identity(ctx))`, so both tools take `ctx`)
  and return `{task_id, status}`; `DbaError` -> `tool_error`.
- **Server instructions** get rules when dba is served and
  `setup_dba.is_available()`: never ask for a vendor API key or S3
  credentials; point to
  `mariadb-shell -- mcp setup --setDbaApiKey=<vendor> --dbaApiKeyStdin` and
  `--setDbaS3Target=<name> ...`;
  create/delete only pay-per-use objects at their smallest, and say it costs
  what it uses past the free allowance, unless the user runs
  `--allowDbaBilledObjects=true` (never the agent); and, only where `db` is
  served (it names `db.connect`), that a created server is a stored
  connection. `_check_dba_combination` refuses every dba option - keys and the
  switch - in multi-tenant mode with one message.
- **S3 targets of backups** (`setup_dba.check_s3_target`,
  `store_s3_target`, `delete_s3_target`, `list_s3_targets`): `--setDbaS3Target=<name>`
  with `--dbaS3Bucket`, `--dbaS3AccessKeyId`, `--dbaS3Region` (only with
  it) and `--dbaEndpoint` (shared with `--setDbaApiKey`); the secret access
  key from `--dbaApiKeyStdin`/`--dbaApiKeyEnv` or a prompt
  (`_resolve_dba_api_key(options, what)`), so it cannot go with
  `--setDbaApiKey` in one call; checked before the secret is read;
  `--deleteDbaS3Target=<name>`; `--show` lists them (never the secret).
  The store is dba_plugin's `lib/s3_targets.py`.
- **The package repository** has no tools of its own: `dba.get_topology` and
  `dba.run_action` carry it (dba_plugin's topology-nodes context). The
  paths in a package action's `options` are authorized like topology paths
  (`service.local_paths`). `mcp setup --setDbaPackageRepository`,
  `--dbaPackageDownloads` and `--dbaPackageRequireChecksums` each change one
  setting; a user's to set, never an agent's.
- **`mcp setup`** (`lib/setup_dba.py`, `lib/setup_cli.py`):
  `--setDbaApiKey=<vendor>`, `--deleteDbaApiKey=<vendor>`, `--dbaProject`,
  `--dbaApiKeyEnv=<VAR>`, `--dbaApiKeyStdin`, `--dbaOrganization=<id>` (only
  with `--setDbaApiKey`; MariaDB Cloud's `X-MDB-Org`, stored next to the key,
  see dba_plugin's context "Organizations"). For a vendor with
  `needs_endpoint` (Proxmox VE): `--dbaEndpoint=<url>` (required),
  `--dbaTlsCaFile=<pem>` or `--dbaTlsFingerprint=<sha256>`, and
  `--dbaAddressRange=<range>` (fixed addresses), each only with
  `--setDbaApiKey`, the last three only with `--dbaEndpoint`; dba_plugin's
  `lib/endpoints.py` holds the rules and `operations.check_api_key_options`
  applies them. `_check_dba_combination` calls
  `setup_dba.check_api_key` (vendor, project, organization, endpoint and
  its options) before `_resolve_dba_api_key` reads the key, and the CA file is
  read before it too, so a wrong value never costs a typed key.
  `store_api_key` prints what the vendor's API said of the key
  (`describe_check`: user, version, privileges by path); a rejected key
  stores nothing. `--show` and the menu list the keys with project,
  organization and endpoint (`describe_api_key`, `print_vendors`).
  - The menu (`setup_dba.menu_entries`): "Add a deployment vendor" picks the
    vendor, always asks the project (a second key of one vendor needs its
    own), then for an endpoint vendor the URL, the CA file or - left empty -
    the server's fingerprint to confirm (hints from the vendor's
    `endpoint_help`), and the address range (`_ask_endpoint`,
    re-asked until valid, empty = DHCP); then the key, in parts where the
    vendor has `api_key_fields` (`ask_api_key`, the secret hidden), then the
    organization where the vendor `supports_organization`. Deleting a key is
    in the menu's "Delete an entry" step (`delete_entries`), the billed
    switch in "Advanced settings" (`advanced_entries`).
  - The `--gui` tool `dba.set_api_key` takes `organization`, `endpoint`,
    `tls_ca_certificate`, `tls_fingerprint` and `address_range`.
  - The key sources reuse `_password_from_stdin` / `_password_from_env`
    with the option name passed.
  - `--allowDbaBilledObjects=true|false` (a presence action, `_as_bool`;
    refused in multi-tenant mode and without the dba plugin;
    `setup_dba.set_allow_billed_objects`);
    `configuration()["dba_allow_billed_objects"]` (None without the plugin).
    `configuration()["dba_api_keys"]` lists vendor/project, never keys (None
    without the plugin).
- **Task tools** (`lib/task_functions.py`): `task.get(task_id, since, wait_ms)`,
  `task.list(task_type)`, `task.cancel(task_id)`, registered in
  `build_mcp_server` once, when a registered tool starts tasks: each such
  tool is registered with `tool(..., starts_tasks=True)` and
  `tool_registrar.starts_tasks(server)` says so afterwards (util's tools,
  dba's create and delete - an agent's too - and update (`--gui` only),
  `msm.online_alter_table`,
  `msm.import_live_schema`, extension task tools) - not a group of their own.
  `TASK_FUNCTION_GROUPS` / `general.serves_tasks` are gone (2026-11-12).
  There are no `util.*` task
  tools and no aliases for them: the user's call, as the VS Code extension
  has not been released and moves to `task.*` itself.
- **`lib/tasks.py`** is a thin layer over the shell's `mysqlsh.task_manager`
  (shipped with the shell): `create(task_type, kind, title, client,
  max_running, attributes)`, `get`, `list_for(client, task_type)`,
  `start(task, work)` (a failed start -> `tool_error`), `owner(client)`; the
  util tasks use type `util`, max 4 running per client, attribute
  `connection_id`; `msm.online_alter_table` type `msm`, kind
  `online_alter_table`, max 4 (`MAX_RUNNING_MSM_TASKS`, two sessions
  each), attributes `connection_id`, `schema`, `table`. The registry's own tests live in the shell.
- **Stage statuses** (`task.get`'s `stages`): `running`, then `completed`
  or `skipped` (`mysqlsh.task_manager.SKIPPED`, a stage status only, set
  through `stage_finished(stage, seconds, status=...)`); stages still
  running when a task fails or is cancelled take the task's status. The
  online ALTER task ends refused and limit-skipped steps `skipped`. The
  task manager is a Python package of the shell
  (`python/packages/mysqlsh/task_manager.py` in mariadb-shell): a change
  there reaches a shell build's `python-packages` copy without rebuilding
  the binary.
- **A task counts from its start:** the task manager lists it, finds it and
  counts it against the owner's `max_running` from `Task.start()` on, not
  from `create()`, which only refuses one too many early. A task created and
  never started holds nothing - so a failure between the two leaves no
  phantom. A test of listing, ownership or the cap must start its tasks
  (`test_util.py`'s `_started`, work waiting on an event the test releases).

## Files that matter

- `lib/dba_functions.py`, `lib/task_functions.py`, `lib/tasks.py`,
  `lib/setup_dba.py`; `lib/setup_cli.py` (`DBA_API_KEY_OPTIONS`,
  `_check_dba_combination`, `_resolve_dba_api_key`).
- `tests/unit/test_dba.py` (stub vendor `stubcloud`, a stdio `SimpleNamespace`
  ctx, `_ended()` waits for a task; `_call(tools, name, **args)` runs an async
  topology tool; `deployed_shop` writes a record into the test home's store), `tests/unit/test_util.py` (of the
  registry only what the MCP side adds: client ownership, the cap and a
  failed start as tool errors).

## Gotchas / things not to repeat

- The MCP server itself runs as a command-line call (`mcp start-server`), so
  `task_manager.answer()` matches the CLI function by NAME: the dba tools never
  block. Do not reintroduce a plain "this is a CLI call" flag.
- `task.list` in the shell and `task.list` here see different tasks: the
  shell's own (owner None) vs. the client's. An MCP server never waits for
  its tasks at exit.
- `test_tool_names.py` lists every read-only tool (`_READS`) and pins every
  tool an agent is served (`_AGENT_TOOLS`, with the total): clients limit how
  many may be active, so add an action or a detail before a new tool.
- The `--gui` server's `owner` for stdio is `ClientIdentity(None, None, None)`
  normalized - not None - which is what keeps the exit wait away from it.
- `drop_connections` deliberately drops the connections of both kinds, also
  when an agent deletes the server: they point at a server that is gone. Do not
  limit it to `config.usable_connection_kinds()` (the user's decision).
- The connection hooks run in the task's thread, after the vendor's work: a
  failure there is only a task warning (`operations._after`), never a failed
  create or delete - the object exists, or is gone, either way.
- Ctrl+C on the HTTP server prints `ERROR: KeyboardInterrupt ...` and exits 1:
  uvicorn's doing, not the shell's command-line interrupt handler (the same
  without it).

## Next steps

- The ai-plugins CLI guard (`hooks/mariadb-cli-guard.sh` and its Pi, OpenCode
  and Hermes mirrors) must map the shell's `dba` CLI calls to the dba tools:
  `mariadb-shell -- dba create vendor object` uses the extension's keys
  without the free-only limit, so an agent could otherwise get around it.
- The vscode-extension moves to the `task.*` tools: `src/mcp/utilApi.ts`
  (`util.get_task` etc.), `src/util/taskMonitor.ts`, their tests, the
  task_type in the Tasks view, its minimum shell version. No `util.*` fallback.
