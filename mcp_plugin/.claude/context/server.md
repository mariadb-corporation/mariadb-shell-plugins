# The server: building it, serving it, securing it

`mcp.startServer` end to end — GUI mode, the function groups, the two
transports, the uvicorn server the plugin runs itself, the Host/Origin
validation, and the path guard the msm and sandbox tools elicit through.

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). The connection and
session machinery the db tools sit on is in
[connections.md](connections.md).

## Architecture / key decisions

- **Which exception to raise: `ToolError` in MCP tool code, `mysqlsh.Error` only in
  shell plugin code.** Decided in Rene's PR #30 review (general comment, fixed in PR #31,
  `88c06aa4`) after new tool code kept raising `mysqlsh.Error`. The rule, by module:
  - **`ToolError`, via `tool_registrar.tool_error("...")`** — everything that only serves
    MCP tools: `db_functions.py`, `sandbox_functions.py`, `sandbox_servers.py`,
    `msm_functions.py`'s own checks, `general.require_allowed_path`, and any NEW tool
    module or helper. Write `raise tool_error(...)` (or `raise tool_error(...) from e`);
    document it as `ToolError:` under Raises.
  - **Never `from mcp.server.mcpserver.exceptions import ToolError` at module scope** in
    these modules: all of `mcp_plugin.lib` is imported when the shell loads the plugin,
    and that import pulls in ~110 SDK modules, `mcp.client.stdio` among them (see
    environment.md). `tool_error()` imports it when called. `migrator_functions` is the
    one module allowed a module-scope import, because `server._registrar` imports it
    lazily; `test_loading_the_plugin_imports_no_mcp_sdk_module` catches a mistake here.
  - **`mysqlsh.Error`** — shell plugin functions and what only they use: `server.py`
    (`mcp.startServer`), `setup.py`/`setup_cli.py`/`setup_migrator.py`/`setup_prompts.py`
    (`mcp.setup`), and `config.py`, which `mcp.setup` shares with the tools. If tool
    code turns into a `@plugin_function`, it switches to `mysqlsh.Error`.
  - **`tool_registrar` still converts** whatever else reaches a tool — `config.py`'s
    checks, the shell APIs' `mysqlsh.Error`/`mysqlsh.DBError` (`open_session`, `run_sql`,
    the msm plugin) — to `ToolError(str(e))`, so that SDK 2.1 does not strip the message.
    It is the safety net, not the way to raise your own refusals.
  - A converted `mysqlsh.Error` reads as its `str()` (older shells prefix it with
    `Shell Error: `), a `tool_error` as its own text. Nothing may match on a prefix.

- **GUI mode (`mcp start-server --gui`)** — the server is being driven by the MariaDB
  VS Code extension (`code_ext`) rather than by an autonomous agent. Set by
  `lib/server.start()` via `general.set_gui_mode()` **before the tools are built**,
  because it decides which tools exist; read by these places:
  - `config.is_path_allowed()` returns True for everything. This is the ONE chokepoint —
    both `db.execute_sql_script`'s own check and `general.require_allowed_path()` go
    through it, so there is no second place to keep in step. The allowed-path list on
    disk is left untouched, so turning the mode off restores the old answers exactly.
  - `db_functions.register_db_tools()` registers `_register_connection_management_tools`
    instead of the plain `db.list_connections`, adding `db.add_connection` and
    `db.delete_connection`.
  - `read_only=True` / `destructive=True` on `tool_registrar`'s decorator publish the
    tool's `readOnlyHint` / `destructiveHint`, so a client may run a read without asking
    (the SDK's attributes are `read_only_hint` and so on; the constructor takes the wire
    names). Pass these, never `annotations=`. Every built-in group marks its reads (tools
    that change nothing on the machine, the server or a cloud; not `migrator.plan`, which writes its
    artifacts, nor `db.test_connection`, whose failed logins count toward the server's
    `max_connect_errors` / `max_password_errors`); `_READS` in `tests/unit/test_tool_names.py` lists them and
    `test_every_group_publishes_its_reads_as_read_only` checks, with `--gui` and without,
    that exactly those carry it and that every listed read of a served group is served,
    so a new read goes into both. Extension groups pass `mcp["readOnly"]` /
    `["destructive"]` through.
  - `tool_registrar.serves_gui_only_tools()`: a tool registered with `gui_only=True` is
    left unregistered without `--gui`, as every tool counts against a client's limit
    (GitHub Copilot in VS Code: 128 per request). msm marks its 15 tools for the
    extension's views so (project list add/update/remove, `get_schema_diagram_image`,
    `update_schema_definition`, `split_sections`, `get_object_templates`,
    `get_object_script`, `get_object_script_templates`,
    `dump_rest_sdk`, `rename_schema`, the online-ALTER
    settings/defaults, `set_project_settings`, `online_alter_table`); an agent gets the
    others, `edit_schema` among them since agents edit diagrams and columns too, and
    `import_schema`, so an agent can migrate a Workbench model (`AGENT_TOOLS` in `tests/unit/test_msm.py`). `rest` uses the flag too; db (`is_gui_mode()` branch) and extension
    groups (`mcp["gui"]`) gate their own way, a candidate to move onto it. The
    in-process msm tests register every tool through `helpers.msm_tools()`, which
    patches `serves_gui_only_tools`.

  It is deliberately NOT something a client can ask for over the protocol: it is decided
  on the command line that started the server. Over HTTP it is allowed but WARNED about
  (`_warn_if_gui_mode_over_http`) — there is no authentication, so it would hand full
  file access to whoever reaches the port.

- Server runs **foreground on the main thread**; `start()` sets `useWizards=False`.

- **streamable-http is served on OUR OWN uvicorn server** (`_serve_streamable_http`), NOT
  via `mcp_server.run(transport=...)`. Verified on the bundled SDK: 2.0.0's
  `run_streamable_http_async` builds `uvicorn.Config(app, host=, port=, log_level=)`
  internally and forwards NOTHING else, so `proxy_headers` cannot be reached through
  `run()`. `_serve_streamable_http` does exactly what the SDK does (same
  `streamable_http_app`, same `settings.log_level`) plus TWO deliberate differences, both
  security fixes and neither a style choice — see Gotchas:
  - **`proxy_headers=False`** on the `uvicorn.Config` (S1).
    `--trustedProxies` (branch `mcp-trusted-proxies`) does NOT turn it back on: our own
    `TrustedProxyMiddleware`, OUTERMOST (outside `AuthFailureThrottle`), rewrites a COPY
    of `scope["client"]` to `(address, 0)` only when the TCP peer is in a trusted
    network, reading `X-Forwarded-For` right to left past trusted hops; a non-IP entry
    leaves the scope alone (fail closed), all-trusted takes the leftmost. `/0` refused,
    stdio refused, one `[mcp] server:` log line at start. Loopback peers match a loopback
    network of either IP version. Tests: `tests/unit/test_trusted_proxies.py`.
  - **an explicit `transport_security=`** built by `_transport_security_settings` (S4),
    instead of letting `streamable_http_app` decide.

- **DNS-rebinding / Host+Origin validation is configured HERE, never left to the SDK**
  (`_transport_security_settings` + `_dialable_host_names`). Verified on the bundled SDK:
  `TransportSecuritySettings.enable_dns_rebinding_protection` defaults to **True**, but
  `TransportSecurityMiddleware.__init__` does
  `settings or TransportSecuritySettings(enable_dns_rebinding_protection=False)` — so
  passing None means OFF. 2.0 did NOT drop the 1.x auto-enable, it moved it into
  `lowlevel/server.py streamable_http_app()`:
  `if transport_security is None and host in ("127.0.0.1", "localhost", "::1")`. `host` DOES
  reach it, so the plugin's DEFAULT bind was already protected before this change — the
  defect is the CONDITION: a case-sensitive test over three literal strings, so `LOCALHOST`,
  `[::1]`, `127.0.0.2` (still loopback!) and EVERY non-loopback bind served with no
  validation at all. Now always enabled, allow list derived from the real bind host:
  loopback bind -> all of `general.LOOPBACK_HOST_NAMES`; a single address/name -> only that
  one (loopback deliberately NOT added, it is genuinely unreachable then), bare IPv6
  bracketed; wildcard (`general.is_wildcard_host`) -> loopback + `socket.gethostname()` /
  `getfqdn()` / its resolved addresses. Every name is allowed BARE and with `:{port}` — the
  SDK's own list had only `host:*`, which 421s a Host without a port (i.e. `--port=80`).
  Origins mirror the hosts over http+https with `:*`.

- **`allowed_hosts` option on `mcp.startServer`** (list or comma-separated string): extra
  Host values, for a server reached under a name that cannot be derived from the bind
  address — a reverse proxy, a port forward, a DNS alias. NEEDED, not decoration: without
  it, enabling the validation on a wildcard bind would 421 legitimate remote clients, which
  is worse than the status quo it replaced.

- **There is NO authentication.** Anyone who can reach the port can `db.list_connections` +
  `db.connect` and get a session on the stored credentials; the connection binding stops
  takeover, not unauthorized use. Stated outright in the README (its own section, placed
  BEFORE the connection-handling one), and `_warn_if_reachable_from_the_network` prints a
  stderr warning naming that risk when `--host` is not loopback
  (`general.is_loopback_host`).

- Transports: `streamable-http` (default) and `stdio`. **stdio hardened** (`_serve_stdio`):
  real stdout (fd 1) dup'd for the transport, then fd 1 AND `sys.stdout` redirected to
  stderr so tool/shell/C output can't corrupt JSON-RPC. Uses low-level
  `mcp_server._lowlevel_server.run(...)`.

- **Few agent tools, by decision.** VS Code and other clients limit how many tools
  may be active across all servers, so merged tools take an `action`, `detail`, `scope` or `kind`:
  an agent is served 46 with all groups, 31 of them `dba`, `sandbox`, `restd`, `util`, `rest` and `msm`. `test_tool_names._AGENT_TOOLS`
  pins the exact list: think of an action or a detail of an existing tool before adding one.
  - `tool_registrar.check_arguments` refuses by name what a choice needs or does not take. It
    tests for None: `false`, `""` and `[]` are given values.
  - A merged tool carries the strictest hint of its actions, and answers one shape for all.
  - A renamed or merged tool keeps no alias, not even with `--gui`: the extension is released in parallel.
  - `rest`: `dump_service` and `load_service` take a `kind` (script, project); the readers, the
    version and `dump_audit_log` are `gui_only`, as no agent skill uses them.
  - `msm`: `get_project` (`detail`), `run_release_action` (`action`), `import_schema` (`source`,
    `dry_run`). `import_schema` is served without the `db` group for its source `workbench`, and
    refuses the other two there; only with `db` does it bring the task tools (`starts_tasks`).
- **Function groups** (`function_groups`): `db`, `msm`, `rest`, `sandbox`, `migrator`, `util`, `restd` (the REST Daemon, see [restd.md](restd.md)), `sql` (registered only where `mariadb-lsp` is found, see [sql.md](sql.md)); `_FUNCTION_GROUP_REGISTRARS`. **Renamed 2026-10-19**: the REST Service group was `mrs` (tools `mrs.*`, `lib/mrs_functions.py`) and the REST Daemon group was `rest` (tools `rest.*`); now `rest` and `restd`, with no aliases, before the daemon group's first release. `rest` (`lib/rest_functions.py`, 2026-10-09) wraps the 15 file-based rest_plugin functions (SDK, service and project dump/load, content set upload, MRS script analysis, audit log); REST SQL itself goes through `db.execute_sql`. Its session tools need the `db` group, like `msm.deploy_schema`.
  Accepted as a LIST or as a comma-separated STRING (split+stripped in `server.py`);
  omitting it loads them all (`DEFAULT_FUNCTION_GROUPS = SUPPORTED_FUNCTION_GROUPS`).

- **Cross-group dependency mechanism**: `build_mcp_server` passes the full enabled-group
  list to EVERY registrar, so `register_db_tools`/`register_msm_tools`/
  `register_sandbox_tools` all take `(server, function_groups=())`. db and sandbox ignore
  it. msm uses it to register `msm.deploy_schema`, `msm.online_alter_table` and `msm.compare_schema` ONLY when `db` is also served — those tools
  need a `connection_id` from `db.connect`, so with msm alone it is left UNADVERTISED
  rather than exposed as something that cannot succeed. It is therefore registered LAST in
  the registrar, inside an `if` (see Gotchas — an early `return` there silently drops the
  tools defined after it).

- **Allowed paths**: `settings.json` under `general.get_plugin_data_path()`.
  `config.is_path_allowed()` via `os.path.commonpath` (reads disk fresh each call — NO
  in-memory cache); empty list => deny all.

- **Path enforcement + elicitation** (commit 6e12ad68): shared guard
  `general.require_allowed_path(ctx, path)` (ASYNC; skips when arg is None), used by msm.*
  (target/file/schema_project) and sandbox.* (sandbox_dir). When a path is NOT allowed it
  MCP-elicits (`ctx.elicit`, schema=one-bool `ConfirmTrustPath`) asking the user to trust
  it; on accept+trust it `config.add_allowed_path()` (persists to settings.json,
  abspath+expanduser, dedup) and proceeds; on decline/cancel/elicit-failure it raises the
  "not allowed" ToolError. Because elicit is async, ALL msm (12) + sandbox (7) tools are
  `async def` with a leading `ctx: Context` param (`from mcp.server.mcpserver import Context`,
  imported inside the registrar; the server strips it from the client-facing schema).
  db.* tools stay SYNC — none of them elicit (`db.execute_sql_script` checks
  `config.is_path_allowed` directly and just errors out) — but they DO take `ctx` now, see
  the connection-safeguards bullet above.

- **Paths allowed without asking, for one run** (`lib/session_paths.py`; single-tenant,
  not `--gui`, where every path is allowed): `config.is_path_allowed` also accepts
  `session_paths.paths()`, kept in memory and never written to the allow-list.
  - The client's roots, stdio only (an HTTP client's roots are folders on its machine):
    `RootsMiddleware` (on `server.middleware`) marks them stale on
    `notifications/initialized` and `notifications/roots/list_changed` and fetches
    `roots/list` before the next `tools/call`, mid-request like elicitation; calls sent
    side by side wait on one fetch (an `asyncio.Lock`), and a client that does not answer
    within 10 s (`_ROOTS_TIMEOUT`) has none. Claude Code
    answers with the project folder the user trusted, VS Code with its workspace folders. A
    client without the capability, or on 2026-07-28 (roots deprecated, SEP-2577, no
    back-channel), has none; the `MCPDeprecationWarning` is silenced. Not the server's
    working directory: no trust signal (Claude Desktop starts servers in `/`).
  - The user's scratch folder, `mariadb-shell-mcp-<uid>` in the temp folder, made at `start`
    (mode 0700) and named in the server instructions; the same folder every run (a server
    killed by its client runs no cleanup, so one per run piled up), never emptied by the
    server. An existing one is used only if it is a real folder of this user nobody else
    may write to (a shared /tmp: someone may have made the name first or planted a link);
    one others may only read or enter is made 0700 first. Otherwise a fresh `mkdtemp`
    one: a folder others could write to may hold their files already, which chmod would
    not remove. Root URIs are decoded once (`url2pathname`; an extra `unquote` turned
    `a%41` into `aA`).
  - Tests: `tests/unit/test_session_paths.py` (stdio through `helpers.mcp_session(roots=)`).

- **dba group and task tools:** `general.FUNCTION_GROUP_DBA`; the
  `task.*` tools are registered once after the group loop when
  `tool_registrar.starts_tasks(server)`: a tool registered with
  `starts_tasks=True` (see dba.md); a server-instructions rule against
  asking for vendor API keys. See [dba.md](dba.md).
- **msm server-instructions rule** (`server.server_instructions`, whenever msm is
  served): work on projects through the msm tools, not `mariadb-shell -- msm ...` or
  hand edits of msm.project.json / Section 160 (the shell commands skip the
  `mcp_access` check), and change objects with `msm.set_schema_statements`.

## Files that matter

- lib/server.py -> build/serve; `_FUNCTION_GROUP_REGISTRARS` (a (module, function) NAME
  pair per group) + `_registrar()`, which resolves it with `importlib` when the group is
  served — the laziness that lets `migrator_functions` import the SDK at module scope;
  `_serve_stdio` hardening; `_serve_streamable_http`
  (own uvicorn, `proxy_headers=False`, explicit `transport_security`);
  `_transport_security_settings` + `_dialable_host_names` (the Host/Origin allow list);
  `_warn_if_reachable_from_the_network`; passes function_groups to the registrars.

- lib/tool_registrar.py -> `tool_error(message)`, the lazily-importing `ToolError`
  factory every MCP-only module raises its refusals with (see the testing.md gotcha);
  and the `server.tool` replacement db/msm/sandbox register through,
  converting a shell API's `mysqlsh.Error` into a `ToolError` so SDK 2.1 does not strip its message
  (see the SDK-error gotcha — this module was deleted once and had to come back).
  `ToolError`, `ResourceError` and `MCPError` pass through unconverted. Also the published
  tool names (2026-10-06): `use_tool_name_separator` (before the registrars) replaces
  `server.tool` so `db.connect` registers as `db_connect` when `mcp setup
  --toolNameSeparator=_` (settings.json `toolNameSeparator`, `config.get_tool_name_separator`)
  or `mcp start-server --toolNameSeparator=_` (that process only, wins over the setting;
  `server.resolve_tool_name_separator`; a `--gui` server without it keeps dots whatever is
  saved, because the VS Code extension calls the dotted names while its agent-mode server
  for Copilot, whose client accepts only `[a-z0-9_-]`, needs `_`; both checked by
  `config.check_tool_name_separator`; `mcp setup --show` reports the saved one only)
  and wraps each tool so its ToolError text is rewritten; `finish_tool_names` (after)
  rewrites descriptions and parameter schemas through the SDK's PRIVATE `_tool_manager`.
  Only dotted words that are registered tool names are rewritten. `finish_tool_names`
  also trims every published schema, whatever the separator (2026-10-21,
  `_trim_schema`, tests `test_the_published_schemas_are_trimmed`,
  `test_an_explicit_null_is_still_accepted`, `test_a_nullable_enum_and_list_keep...`):
  the `title` the SDK puts on every parameter and schema goes, and so does the null
  alternative of every optional parameter (`Optional[str] = None` is published as
  `anyOf [string, null], default null`; now `type: string`, no default). SAFE because
  the SDK validates a call with the pydantic `arg_model` built from the signature
  (`func_metadata.py` `model_validate`), never with `tool.parameters`, which it builds
  once at registration and only publishes: an explicit null is still accepted. The
  `{"type": "null"}` member is dropped from any `anyOf`; one type left stands for
  itself, several stay an `anyOf` (`Union[str, int, None]` -> `anyOf [string,
  integer]`), so `urls: Union[str, list]` keeps its `anyOf`, and an enum or `items`
  survives. The keys of
  `properties`, `$defs` and the like are names, never trimmed: a parameter called
  `title` stays (`test_a_parameter_called_title_is_kept`). Real defaults (`false`,
  `"json"`) stay.
- **The tool listing is a per-request cost** (2026-10-21, PR #69, merged 2026-10-23): with every group served
  it was 82k characters, about 20k tokens, and is 59k after the trim of that day:
  titles gone (5.4k), the null alternatives gone (5.8k), `sandbox.deploy` dedented (its `{gui_argument_doc}` placeholder
  at column 0 had defeated the compiler's docstring dedent, so every line kept 8
  spaces; `register_with_gui_argument` now runs `inspect.cleandoc` after filling it), and the
  long descriptions cut by the rule "keep what changes the agent's choice or prevents
  a wrong call, drop repeated explanation, justification of defaults and detail an
  error message would give". `db.execute_sql_script` says "as db.execute_sql" instead
  of restating its result shape, and the `sql` tools point at it for SOURCE. Measure
  with a script that builds the server and sums `tool.description` and
  `json.dumps(tool.input_schema)` over `list_tools()` before adding prose. **Keep
  every description under 4,096 characters**: Claude Code cuts a description there
  when it loads tools upfront (`ENABLE_TOOL_SEARCH=false`, older models, HIPAA) and at
  16,384 when it comes through tool search; `CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH`
  moves both. `db.execute_sql_script` at 7,490 lost its whole Returns section that
  way, IMPORTANT note included. With tool search on (Claude Code's default) only the
  names and the server instructions load at session start and a description loads
  when the model searches for the tool (lexical, regex or BM25, over names,
  descriptions and argument names), so the listing's per-request cost falls in full
  on clients that load everything upfront: Cursor, VS Code Copilot, Arcade/OpenAI,
  local models. The one exposure of the null trim: a model that used to send null for `sandbox.run_action`'s
  `password` and reaches for `""` instead would deploy a root without a password;
  the description forbids the empty string in plain words. `tool_group()` reads the
  group from either form (scopes, `auth.filtered_tools`). Arcade and OpenAI refuse dots;
  SEP-986 allows them, so `.` stays the default. Tests: `test_tool_names.py` (resets the
  module's `_separator` after each test). Imports the SDK
  inside `decorator`, never at module scope. **100% covered.**

- tests/unit/test_tool_registrar.py -> the 6 wrapper tests. `_FakeServer.tool` returns the
  wrapper instead of registering it, so these call it DIRECTLY: no server, no protocol,
  0.6s. They cover the passthrough types no tool group raises today — which is the half
  the stdio round trips cannot reach.

- tests/unit/test_server_binding.py -> the bind address: loopback/wildcard classification,
  the no-authentication warning, and the derived Host/Origin allow lists. Pure in-process,
  no server started, so it is fast and needs no sandbox.

- tests/unit/test_gui_mode.py -> the 28 GUI-mode tests: the flag, the path bypass (both
  that it is on AND that the allow-list is not written to), which tools are served,
  the two lists through the tools, `db.connect` preferring the GUI entry, per-list
  revocation, and the HTTP warning. `_empty_both_connection_lists()` is needed because
  `clean_config` restores but does NOT clear, so a developer's own connections would
  otherwise show up in the exact-list assertions. One test starts a REAL shell
  (`helpers.list_tool_names(["db"], gui=True)`) and is the only thing that pins the
  actual `--gui` command-line spelling; everything else drives the plugin in-process.

## Gotchas / things not to repeat

- **NEVER serve streamable-http with `mcp_server.run(transport=...)` again.** It re-opens
  S1: the SDK builds its own `uvicorn.Config` with uvicorn's `proxy_headers=True` default,
  and `ProxyHeadersMiddleware` then rewrites the peer address from `X-Forwarded-For` for
  every request from a trusted peer — which, on the default `127.0.0.1` bind, is every
  request. `_serve_streamable_http` exists solely to pass `proxy_headers=False`. Equally:
  do NOT "simplify" it to the `FORWARDED_ALLOW_IPS` env var — what an empty trust list
  means is uvicorn-version-dependent (in 0.52.1 it happens to become `trusted_literals =
  {""}`, matching nothing, but that is incidental), whereas `proxy_headers=False` keeps the
  middleware from being installed at all.

- **NEVER let the SDK decide the DNS-rebinding protection.** That was S4: pass
  `transport_security=` explicitly. `streamable_http_app` enables it only for the exact,
  case-sensitive strings `"127.0.0.1"`, `"localhost"`, `"::1"`, so `LOCALHOST`, `[::1]`,
  `127.0.0.2` and every non-loopback bind serve with NO Host or Origin validation. Do not
  "simplify" `_transport_security_settings` away because the default bind happens to be
  covered by the SDK — the whole point is that the coverage is a string match.
  `test_streamable_http_rejects_a_foreign_host_header` binds `--host=LOCALHOST` precisely to
  sit outside that match; do not "fix" it to 127.0.0.1, it would then pass on the SDK's
  behaviour and stop testing ours.

- **An argument that names a file the shell runs goes through
  `general.require_allowed_executable`** (None or empty skipped: the tool finds its own;
  any other path checked like `require_allowed_path`): `mariadbd_path` of `sandbox.run_action`
  (deploy, start) and `sandbox.get_info`, `openssl_path` of deploy (with `ssl` only, when it is run), `restd_path` of restd.run_action; the docstrings say it must lie within the allowed paths. A path the
  tool resolves itself (deploy's `server_version`) is not checked. Known limit:
  `mariadbd_options` passes `[mysqld]` options as given, so `plugin_dir`, `plugin_load`
  or `init_file` can still point the server at files outside the allowed paths.

- **Never guard a tool registration with an early `return` in a registrar** — the tools
  defined AFTER it silently stop being registered. `msm.deploy_schema`'s gate first used
  `if db not in function_groups: return` placed mid-registrar, which would have dropped
  every tool defined after it from every msm-only server. Register conditional
  tools LAST, inside an `if`, and assert the neighbouring tools still exist in both
  configurations (`test_stdio_deploy_schema_requires_the_db_group` does).

- **Elicitation is async**: `await ctx.elicit(message, schema=BaseModel)` ->
  ElicitationResult with `.action` ("accept"/"decline"/"cancel") and `.data`. Tools must be
  `async def` and declare `ctx: Context`.

- **No-hang for elicit**: a ClientSession without an elicitation_callback does NOT advertise
  the capability; server's elicit sends anyway and the client's default callback returns
  `ErrorData("Elicitation not supported")` -> server raises McpError -> guard `except` ->
  returns False -> "not allowed" error. In tests, pass `elicitation_callback` to answer
  (`types.ElicitResult(action="accept", content={"trust": True})`).

- **stdio needs clean stdout** — don't add prints to the stdio path.

- Don't reintroduce bg-thread+SIGTERM serving nor the interactive guard in `start()`.
  Plain GPLv2+MariaDB header. tests/ has no `__init__` (namespace pkg + `PYTHONPATH=..`).

## Next steps

- (Idea from the review of #134) accept the canonical dotted name on `tools/call` whatever
  the separator a server publishes: internal callers (the VS Code extension) would then
  not need to know it, and the `--gui` dots default and the extension's `msm[._]`
  matching could go. The separator would then only decide what `tools/list` publishes.
