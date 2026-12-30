# Sandbox servers

`sandbox.run_action`'s `deploy` asked for a server VERSION: where a server is looked for,
the pinned index it is downloaded from, and how it is checked and unpacked.

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md).

## Architecture / key decisions

- **`sandbox.run_action`'s `deploy` can be asked for a server VERSION** (`server_version`), and
  `sandbox.get_info`'s detail `available_versions` says what is on offer. All of it lives in the dba
  plugin's `dba_plugin/dba_core/lib/server_packages.py`, which the topology manager reads
  too (see `dba_plugin/.claude/context/topology-manager.md`); `lib/sandbox_servers.py` is
  the sandbox tools' thin side of it (DbaError -> ToolError with the same message, log
  lines through `general.log_event`, a refusal naming the dba plugin when it is not
  installed, the `SOURCE_*` names so the tools register without it). The sandbox tools
  only call `resolve()` and format the answer.
  - **Three places, searched in this order, and the order IS the design**: the PATH (a
    machine that already satisfies the request downloads nothing), then
    `<root>/<version>/` (one directory per version, the version as its name), then the
    published index (download, checksum, extract into 2., then use).
  - **The request may leave levels off**: `11.8.9`, `11.8` or `11`, and each level omitted
    is satisfied by the NEWEST release below it. One rule, not three: `parse_version`
    returns None per missing level and `matches()` treats None as "any". A leading `v` is
    accepted.
  - **The PATH is deliberately NOT held to "newest".** It holds one server; the only
    question is whether it satisfies the request. A machine with 11.8.9 installed must not
    fetch 11.8.10 because a client said `11`. Installed copies and the index DO take the
    newest match.
  - **The index is a static file** (`dba_plugin/dba_core/lib/sandbox_server_versions.json`), not fetched at run
    time: what a plugin version can install is then reproducible and reviewable in a diff,
    and a lookup costs no network. Publishing a new server version means shipping a plugin.
  - **The series are MariaDB's, not one per major.** `tools/update_version` takes them from
    mariadb.org's release API: every Stable LTS series not past end of life from 11.4 on, the
    newest Stable rolling series, and the newest Preview/RC series that has a
    `mariadb-X.Y.Z` tag, written with MariaDB's maturity word, `"maturity": "RC"` or
    `"Preview"` (never "pre-release": that is how GitHub calls our own shell releases). The
    reader lists it and takes it when named (`13.2`, `13.2.1`), but a bare major (`13`) and
    `newest_series()` pass over it while anything else is there (`series_maturity()`,
    `maturity()`, `is_prerelease()`); `sandbox.get_info(available_versions)` also answers
    `maturity: {"13.2.1": "RC"}`, which the extension shows as "13.2.1 RC".
  - **Every package's SHA-256 is pinned there and checked as the body streams past.** This
    ends in running a downloaded executable as a database server. A mismatch is discarded
    with nothing installed — and this is NOT theoretical, it fired for real this session
    (see Gotchas: the v26.9.1 assets were re-uploaded mid-session).
  - **Extraction uses tarfile's `data` filter**, unlike the migrator's hand-rolled zip
    walk: the packages contain symlinks, which a per-member loop would have to handle
    itself, and the filter already refuses absolute paths, `..` and escaping links. Mode
    handling is what the filter gives (owner execute preserved, setuid/setgid stripped),
    verified against a real package — `bin/mariadbd` comes out 0755.
  - **The package's one wrapping directory is stripped** (`mariadb-11.8.9-macos26-arm-64bit-sandbox/`)
    so `<version>/bin/mariadbd` is true of every platform. Done by renaming the sole
    top-level entry, not by rewriting member names.
  - **Staged beside the target, swapped in only once complete and checked**, same shape as
    the migrator's download, including the put-the-old-copy-back on a failed swap.
  - **Install root is NOT `get_data_home()` on Windows.** XDG is a Unix convention;
    `server_packages.server_root()` returns `%LOCALAPPDATA%\Programs\mariadb-sandbox-server`
    there, `~/.local/share/mariadb-sandbox-server` elsewhere. Verified live on Windows.
  - **`xattr -cr` on macOS only**, best-effort: without it Gatekeeper refuses a binary that
    arrived over the network, with an error naming none of this. A failure is logged with
    the command to run by hand, never raised — the install is otherwise complete.
  - **Platform keys are Node-style** (`darwin-arm64`, `linux-x64`, `win32-arm64`) because
    the index is shared with tooling that speaks those. `platform_key()` maps every Python
    spelling onto them (`arm64`/`aarch64`, `x86_64`/`AMD64`) in one place.
  - `server_version` and `mariadbd_path` are REFUSED together: both name the server to run.
  - The deploy's message names the source (`found on the PATH` / `already downloaded` /
    `downloaded now`) — two seconds and two minutes deserve different explanations — and,
    for a non-PATH server, the `mariadbd_path` that the action `start` needs (the shell's `stop` takes none, see Gotchas).

- **Two tools** (clients limit how many may be active): `sandbox.get_info`
  (`detail`) and `sandbox.run_action` (`action`: deploy, start, stop, kill, delete). `tool_registrar.check_arguments` refuses by name what a detail
  or action does not take, testing for None: `allow_root_from=""` and `ssl=False` are values.
  Every action answers `{message, restd}`. The vendor is only in the detail `instance`, as it
  costs another server start and the extension refreshes one row with `instances` and `port`.

- **`sandbox.get_info`'s detail `instances` lists the default sandbox path**, or the
  `sandbox_dir` given, which is authorized (without one nothing is asked). Returns
  `{"instances": [{port, version, status}]}` sorted by port. The shell has no
  listing, so the plugin reads its layout: an instance is `<sandboxDir>/<port>/my.cnf`
  (the shell's own test in `sandbox.version`), which skips the non-numeric boilerplate
  directory. The path is `shell.options["sandboxDir"]` — the shell's
  `default_sandbox_base_dir()` reads the same option. `version` comes from
  `sandbox.version(port)` (None when undeterminable); `status` is `running` when
  localhost:port accepts a TCP connection, the same check `stop`/`delete` make. An optional
  `port` asks about that one instance alone - no directory walk, one version
  lookup, one probe - for the extension to refresh a single row; the answer
  is still a LIST (one entry, or `[]` when there is no sandbox there), so a
  caller reads it the same way. An older plugin drops the undeclared argument
  and answers with every instance, which is why the extension picks the port
  out of the answer rather than trusting it to be the only entry. Tested
  in-process in `tests/unit/test_sandbox.py` against stand-in `sandbox`/`shell`
  globals, and verified by hand against two real instances (one running, one stopped).

- **`sandbox.run_action`'s `deploy` GENERATES the root password when none is passed** (user
  decision, 2026-12-02). Until then `password` was "Required" and the agent was
  told to make up a random one, which put it in the tool call, the transcript and
  the client's logs; a session took that as "a deploy needs a password".
  Now `password=None` -> `_generate_password()` (24 letters+digits from
  `secrets`, URI- and option-file-safe), passed to the shell and stored with the
  connection, never returned. The description and the server instructions tell
  the agent to LEAVE IT OUT and pass one only when the user explicitly asks for a
  particular password. `""` still means "no root password" (explicit request
  only). The VS Code extension's New Sandbox dialog passes its own password, so
  it is unaffected. Tests: `test_deploy_without_a_password_generates_and_stores_one`,
  `test_deploy_description_recommends_no_password`, the instruction markers in
  `test_server_instructions.py`.

- **`sandbox.run_action`'s `deploy` takes `mcp_access` in `--gui` mode ONLY** (default
  True = the shared `mcp` list, as before; False = the extension's own `gui`
  list, still in `/Sandboxes`). Without `--gui` it is not ADVERTISED:
  `tool_registrar.register_with_gui_argument` (shared with the msm tools'
  GUI-only arguments) trims it from the function's `__signature__` (which
  the SDK builds the schema from; `functools.wraps` in `tool_registrar`
  carries it) and its `{gui_argument_doc}` line from the docstring, and the
  function keeps the parameter at its default - an agent's sandbox must be
  one the agent can open. `test_deploy_offers_mcp_access_only_with_gui`
  checks both advertised schemas over stdio. `delete` now removes
  the sandbox's connection from BOTH lists. Verified live: deploy with
  `mcp_access=False` lands in `gui` / `/Sandboxes`, delete removes it.

## Files that matter

- lib/sandbox_servers.py -> the adapter over `dba_plugin/dba_core/lib/server_packages.py`
  (`available_versions`, `resolve`, `_packages()`, `_as_tool_errors()`, `SOURCE_*`).
  The library, its index (`sandbox_server_versions.json`: `sandboxServerIndexVersion` 1,
  `serverVersions[]` of `{major, minor, maturity?, latestPatch, patches[{"<patch>":
  [{os, url, sha256sum}]}]}`, flattened once in `_series_versions`) and their stubbed tests
  (`dba_plugin/dba_core/tests/unit/test_server_packages.py`) are the dba plugin's. **The
  checksums track the published assets** — if the release is re-cut they go stale and the
  e2e test is what says so.

- tests/unit/test_sandbox_servers.py -> the adapter (error conversion, the log, the
  refusal without the dba plugin) and the tools: the deploy-message tests drive the tool
  IN-PROCESS through a `ToolRecorder` + `asyncio.run` rather than paying for three real
  server starts to read a string back. One `e2e` test really downloads and really deploys
  (`run_tests.py --e2e`); it patches `server_packages.server_root` so the developer's home
  is left alone.

## Gotchas / things not to repeat

- **A PUBLISHED RELEASE ASSET CAN CHANGE UNDER YOU, and the pinned checksum is the only
  thing that notices.** Mid-session, all twelve v26.9.1 sandbox packages were re-uploaded:
  the same URL that had matched `3cf3848f…` at 18:44 served `ae77f8d5…` (and a different
  size, 26,266,593 -> 28,769,442) at 20:00. The `--e2e` test failed on the checksum, which
  is exactly what it is for. **Do NOT silently re-pin to whatever is published now** —
  trusting a fresh upload is the user's decision, and if the release is still being re-cut
  the new pins go stale again within the hour. Report it and wait to be handed the sums.

- **`curl -w` WRITES TO STDOUT, so piping it into `shasum` corrupts every digest.** The
  first sweep of all twelve packages reported 12/12 mismatched with digests that were
  pure artefact (`e528cb67…` where a clean download gives `ae77f8d5…`). Nearly reported it
  as "the assets are changing between my own downloads". Verify with
  `curl -sL "$url" | shasum -a 256` and NO `-w`; if a byte count is wanted, use `-o` to a
  file and stat it.

- **The shell's `sandbox.stop` accepts NO `mariadbdPath`** — probed option by option
  against shell 26.9.1: `deploy`/`start`/`vendor`/`version` take one, `stop`/`kill`/
  `delete` do not (`stop` takes sandboxDir+password+timeout, `kill` and `delete` take
  sandboxDir alone). Its error message says "Use the 'mariadbdPath' option" anyway, which
  is a shell-side bug. The shell's `stop` does not depend on a server being on the PATH, so a
  sandbox on a DOWNLOADED server stops gracefully, and the deploy message only explains
  what `start` needs. `sandbox.run_action` refuses `mariadbd_path` for the actions that
  do not take it; do not pass it on for `stop`, the shell rejects it at Argument #2.

- **Sandbox port required** — never None/omit ("Argument #1 is expected to be an integer").

## Next steps

1. **DECIDE: should `sandbox.run_action`'s `deploy` and `delete` survive an unusable secret store?**
   Found on Windows, NOT fixed, because it is pre-existing code outside the feature and
   changing it is the user's call. Both do their real work and THEN raise — `deploy` on
   `config.store_connection`, `delete` on `config.resolve_connection_uri` (it was
   `list_connection_uris` before the scheme change) — so a successful
   deploy is reported as a failure while leaving a server running, and the client is never
   told the port. The download feature makes this far likelier to bite: machines with no
   MariaDB are exactly the ones that have not run `mcp.setup`. Options if the user wants
   it: catch around the config call and append "the sandbox is up but could not be
   registered" to the success message.
