# The restd group: MariaDB REST Daemon deployments

`restd.run_action` (configure, start, stop, delete, trust_certificate), `restd.get_status`
(deployments, certificate), and the hooks that make a
sandbox's daemon follow the sandbox. Built on `wip/restd_support` (2026-10-14)
for the VS Code extension's "Configure MariaDB REST Service" sandbox option.

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md).

## Architecture / key decisions

The user's decisions (2026-10-14), and why the code looks the way it does:

- **Where a deployment lives.** A sandbox's: `<sandboxDir>/<port>/mariadb-restd`.
  Any other server's: `~/.mariadb-restd/<host>_<port>` (Windows
  `%APPDATA%\MariaDB\mariadb-restd`). A metadata schema other than
  `mariadb_rest_service` adds `_<schema>` (`mariadb-restd_<schema>`,
  `<host>_<port>_<schema>`): a daemon serves a server's metadata schema,
  whatever account a connection uses, so the folder is not per connection
  (connections have no stable ID either; the user agreed, 2026-10-14).
  A server reached through a socket is named by itself, not by the socket
  (`restd.server_deployment`, 2026-10-15): `localhost_<@@port>`, so a TCP
  connection to it finds the same deployment; only a server listening on
  no port gets `socket_<file name>_<8 hex of sha256(path)>`. `deployment.json`
  records the socket either way, which the extension matches a socket
  connection on.
  The extension finds a connection's daemon by `deployment.json`'s host,
  server port and metadata schema, not by the folder name. `deployment.json` beside
  `mariadb-restd.conf` records the connection URI, host, server port and
  `sandbox_port`; the rest comes from the configuration.
- **Ports.** Every daemon, a sandbox's included: the first free port from
  8443 up (the user's call, 2026-10-14; a sandbox's used to get ten times
  the sandbox's port). A stopped deployment's port counts as taken
  (`restd.taken_ports`).
- **Metadata.** One schema: used. Several and none named: refused, listing
  them. None: `CONFIGURE REST METADATA ENABLED` (with `SCHEMA` when named).
- **Password.** The given one, else the connection's stored one
  (`db_functions.connection_credentials`). It is tested by opening a session of
  its own with it, then the privileges `--setup` needs are checked from
  `SHOW GRANTS` (`restd_functions._missing_privileges`).
- **Two tools since 2026-12-29** (clients limit how many may be active), in place of the seven of
  26.12.2 and without aliases. `run_action` always answers `{message, deployment, certificate}`,
  null where the action is not about one; `configure` adds `installed`, `setup_output` and, where
  they apply, `install_output` and `install_warning`. The certificate is a detail of its own, as
  it asks the system's trust store. The extension shows `delete`'s message as it is.
- **Install.** `restd.find_restd` follows the extension's shell locator
  (`src/shell/locator.ts`) step for step: the PATH, then the folders under
  `~/.local/share/mariadb-restd` that name a version, newest first (Windows
  `%LOCALAPPDATA%\Programs\mariadb-restd`, an empty `LOCALAPPDATA` taken as
  set, as the extension does), the shell's install layout. No `~/.local/bin`:
  the shell's locator does not look there. With `minimum_version`
  (the action configure's `restd_version`, else the default below) a folder named
  older is skipped unrun, and each other is probed with `--version`, stdout and
  stderr, read as the extension reads the shell's (`Ver x.y.z` first, else
  any x.y.z; a non-zero exit is "could not be run"). Unlike the extension's
  parser, no `x.y`: a mariadb-restd version is always year.month.patch;
  one older, or silent, is passed over. Its `log` gets the locator's lines
  (what was looked at, why it was not used), which configure adds to its
  not-found errors. If none:
  `restd_install.install` runs the rest-daemon repo's `install.sh` /
  `install.ps1` (`MARIADB_RESTD_TAG`, `_PREFIX`, `_BINDIR`, as the shell's),
  from `restd_install.script_url`. The same two schemes as the shell's installs:
  - **Pinned** (`restd_version`, which the extension always sends as its
    `MINIMUM_RESTD_VERSION`): `MARIADB_RESTD_TAG=v<version>`, one run, with
    the script at that tag (`raw/v<version>/`), as the extension takes the
    shell's (`installScriptUrl`). v26.10.0 and v26.10.1 carry no scripts (they
    reached `main` after v26.10.1), so a pin to either fails to download; the
    pin has to name a release that has them.
  - **Not pinned**: the script from `main`, as the launchers take the shell's.
  - **Not pinned**, as the ai-plugins launchers: lowest version
    `MARIADB_RESTD_VERSION` (the ai-plugins MCP configs set it beside
    `MARIADB_SHELL_VERSION`), else `restd.DEFAULT_MINIMUM_VERSION` (26.11.0;
    the launchers' `MARIADB_SHELL_VERSION` default). The default is raised by
    `tools/update_version` to the newest rest-daemon release (stable
    preferred, never lowered; `--restd-version` to set it), as the ai-plugins
    `/release` raises the shell's floor. Older ones passed over;
    the newest release installed; if that is still below, used anyway with
    `install_warning` in the result (the launchers log a warning and start
    it). Install: stable first, then a retry
    with `--pre-release` (POSIX) or `MARIADB_RESTD_PRERELEASE=1` in the
    environment (Windows, as the `.cmd` launcher) - `/releases/latest` skips
    prereleases, and every release is one so far - but only when the first
    run said so (`_NO_STABLE_RELEASE`, the scripts' "A prerelease is never
    'latest'" hint); any other failure is reported as it is, not repeated as
    a prerelease. `MARIADB_RESTD_PRERELEASE`
    from the caller: truthy = prerelease straight away, 0/false/no/off =
    stable only; it is popped from the script's env, since the scripts treat
    any non-empty value as truthy.
  `install.sh` runs as `/bin/sh <file>`, `install.ps1` as `powershell.exe
  -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File <file>`,
  both as the extension runs the shell's (`buildInstallCommand`). Not
  `Bypass`: it does no more here (a file urllib writes has no
  Zone.Identifier, so RemoteSigned runs it unsigned; Group Policy overrides
  either) and is what malware asks for. Checked on the Windows VM on
  2026-11-06: both v26.11.0 scripts install under RemoteSigned, and the same
  script with ZoneId=3 added is refused as "not digitally signed".
  Its log, as the extension's for the shell (installer.ts): `Installing <name>
  with <url>.`, `Running the installer: MARIADB_RESTD_TAG=... <command>`,
  `  installer: <line>` per line (stdout and stderr merged in order, split as
  the extension's LineReader; `clean_line` = `cleanInstallerLine`, curl's
  redraws and bars dropped - the pipe is read as bytes and decoded by
  `_decode`, since text mode's universal newlines would turn each `\r` into
  a newline first), `The installer exited with code N after X.Xs.`.
  `install()` returns it, and configure answers it as `install_output`
  (before, the return value was dropped and a successful install left no
  record). A failure: `<name> could not be installed: <reason> (the installer
  exited with code N).` + the log, the reason from `summarize_failure` =
  `summarizeInstallerFailure`. The "install it and put it on the PATH, or
  pass restd_path" advice is `restd_functions._install`'s, on the agent path
  only: the extension's user passes no restd_path. `install_output` is the
  whole of configure's log: the search (what `find_restd` looked at
  and passed over), the turn, the installer, the search afterwards.
  Both paths are `restd_functions._install(tag, minimum, strict, lines)`.
  Agent path (no `restd_version`, `strict=False`) = the ai-plugins launchers'
  step 4 and after: `restd_install.InstallTurn` (POSIX
  only, as the launchers; `.mcp-plugin.lock` in the prefix holding the
  server's and the installer's PIDs, waits for install.sh's `.install.lock`,
  stale = no PID alive / no PID and over a minute old, renamed then removed,
  `MARIADB_RESTD_LOCK_WAIT` 180), then looks again with the minimum - only
  having waited (`InstallTurn.waited`), the search before the turn being a
  moment old otherwise - installs,
  and the version decides: new enough (even after a failed install) → used;
  else any → used with `install_warning`; none → the install's error. The
  installer's PID goes into the lock too (`add_installer`), so a server that
  dies mid-install leaves it busy while the installer runs; `release` removes
  it, the installer having ended (`_run` waits for it, or stops its group).
  `installed` in the result is true only when this call's install ran and
  succeeded, not when another's binary was used. `MARIADB_RESTD_TAG` in the
  environment pins the agent path (Hermes exports it, as `MARIADB_SHELL_TAG`):
  script at that tag; the floor stays `MARIADB_RESTD_VERSION`.
  `MARIADB_RESTD_SHA256SUMS` reaches the script only with its own tag. The
  extension's `restd_version` path (`strict=True`) stays strict: no turn, no
  fallback. `restd.require_version(text, source)` is the one place a version
  given as text (`restd_version`, `MARIADB_RESTD_VERSION`, `MARIADB_RESTD_TAG`,
  `find_restd`'s minimum) is normalised (`v` dropped) and refused
  (`<source> has to be <major>.<minor>.<patch>`).
  Accepted differences from the shell's install (decided 2026-11-06, as they
  would need large changes on both sides): no streamed progress, no cancel,
  the 900s/60s limits stay (with no cancel they are what stops a hang). The
  script runs in its own process group (`start_new_session`) and the timeout
  kills the group (`_stop`; `taskkill /T` on Windows): killing `sh` alone
  leaves its curl holding the output pipe, and the read of the rest of the
  output waits for it - a hang in place of the timeout error.
  `--gui`: without asking. Agent mode: MCP elicitation first.
- **Sandbox hooks live in the `sandbox.*` tools**, not only in the extension,
  so an agent deleting a sandbox never leaves a daemon serving from a deleted
  folder. They work whether or not `restd` is served. The sandbox action `start` starts
  the daemon after the server; stop/kill stop it first; delete stops it (only
  if the server is not running, else the delete is refused and nothing is
  touched) and the sandbox's rmtree removes the folder. A daemon that fails
  never fails the sandbox's call. The four tools answer `{message, restd}`:
  `restd` has one entry per daemon (`restd.status` of it, plus `error`, None
  where it worked), which the extension makes its Actions rows of, so it
  makes no daemon calls of its own (2026-10-14).
- **Delete drops the generated account** (`mariadb_restd_<random>`, matched by
  pattern, so an account the user named is never dropped) and the
  `rest_daemon` row, through a `connection_id`; `drop_accounts=False` deletes
  the folder only. A failed row delete (FKs from `rest_daemon_status`) is
  reported, not fatal.

- **Paths.** start/stop/delete take a deployment `directory`. One the
  server lists (`restd.deployment_dirs`: the default sandbox path's and
  the deployments root's) needs no allowed path - configure made it
  without asking, so an agent would otherwise be asked to trust a folder
  the user never chose. Any other folder goes through
  `require_allowed_path` (found by the mariadb-shell docs-ref review,
  2026-10-14).

## How mariadb-restd is driven (verified against the source and a real 26.10.0)

- **`--setup` has no password option**: the admin password goes to its stdin.
  It prompts on stdout and reads a line, with or without a TTY.
- **Always pass `--jwt-secret=<hex>`**: without it the setup prompts and loops
  until it reads a non-empty line - forever at EOF.
- **`start.sh` is not used.** It runs the daemon with a bare `&` (no detach,
  inherits stdout, exit code always 0). `restd.start` spawns
  `mariadb-restd -c <conf>` itself, `MARIADB_RESTD_PID=<dir>/run/mariadb-restd.pid`
  (and `ROUTER_PID`, the name a daemon older than 26.10.0 reads),
  `start_new_session` (POSIX) / `CREATE_NO_WINDOW` (Windows) like the shell's
  sandbox, console output to `log/console.log`, then waits until the port
  accepts connections or the process exits.
- **A stale pid file blocks a start** ("PID file ... found. Already
  running?"), so `start` removes one whose process is gone. `stop` sends
  SIGTERM, waits 30 s, then kills, and removes the pid file.
- `--setup` needs the REST metadata to exist and MariaDB 11.7+. It creates no
  REST service and no REST user. On failure it rolls back its files and
  accounts but NOT the `rest_daemon` row (an upsert keyed on name+address).

## Files that matter

- `lib/restd.py`: folders, finding the executable, ports, `setup`, `start`,
  `stop`, `status`, `delete_directory`, `deployment_dirs`.
- `lib/restd_install.py`: the install script download and run.
- `lib/restd_functions.py`: the tools; the action `configure` is refused without
  `db`. `_parse_uri` / `_open_session` are the test seams.
- `lib/sandbox_functions.py`: `_restd_dirs` (one per metadata schema, from
  `restd.sandbox_deployment_dirs`) and the hooks, which follow every one.
- `tests/unit/test_restd.py`: a fake `mariadb-restd` (a Python script behind a
  `/bin/sh` wrapper, like test_util's fake shell) that writes a config and
  listens on its port; and `test_a_sandbox_really_gets_a_rest_daemon`
  (`--e2e`), which uses the real binary.

## The HTTPS certificate (2026-10-14)

- **One certificate for every daemon** (the user's design): `lib/restd_certs.py`
  makes a local CA and a `localhost` server certificate, which the first
  `configure` creates in `<deployments root>/web-certs`.
  - The server certificate names `localhost`, `127.0.0.1` and `::1`.
  - Both are valid for 824 days, under macOS's 825-day limit, and are made
    anew 30 days before they end.
  - The CA's private key is not kept.
  - `restd.setup(..., certificate=)` passes `http_server.ssl_cert` and
    `ssl_key`, so the setup makes no certificate of its own.
- **Why not restd's own certificate:** its CA's common name is
  `MySQL_Router_Auto_Generated_CA_Certificate` in every deployment. Its
  server certificate has no subject alternative names, which browsers
  require for `localhost`.
- **Registering it:** The action `trust_certificate` does what the MySQL Shell
  for VS Code's welcome wizard did.
  - macOS: `security add-trusted-cert -r trustRoot -k <login keychain>`,
    with the system's authorization dialog.
  - Windows: `certutil.exe -addstore -user -f ROOT`, with the Security
    Warning dialog.
  - Linux: NSS `certutil` into `~/.pki/nssdb`, without a dialog.
  - Unlike the wizard, it checks the exit code and then whether the CA is
    trusted, so a cancelled dialog is an error. The wizard took one for
    success. A dialog may wait 600 s.
  - An agent is asked first, through elicitation; in `--gui` mode the user's
    ticked box is the consent.
- **`restd.get_status`'s detail `certificate`** makes nothing. The dialogs ask it so
  that they offer the box only while the CA is not trusted.
- **Trust is checked with the system itself:**
  - macOS: `security verify-cert -c server.crt -p ssl -s localhost`. A
    cancelled authorization leaves the certificate in the keychain,
    untrusted.
  - Windows: the SHA-1 fingerprint from `certutil -verifystore -user ROOT`.
  - Linux: the SHA-1 fingerprint from NSS `certutil -L`.
- **Tested:** the real-daemon e2e test checks that the daemon serves exactly
  `web-certs/server.crt`. The OS dialogs were not exercised by a test.

## Behind a TLS proxy (2026-10-28)

For the MariaDB Cloud Workbench, a server several Linux users share (one
Theia per user, `mariadb-workbench` repo, `deploy/hetzner/`). The local CA
does not work there: it is trusted only by browsers on the server itself, and
the server's own certificate key cannot be given to the users' daemons (any
user could then impersonate the whole site, its login page included). The
user chose TLS termination in nginx over a shared certificate path.

- **Switched on by `MARIADB_RESTD_PROXY_HOST`** (`restd.proxy()`), with
  `MARIADB_RESTD_PROXY_PORTS` (`8443-8462` by default) and
  `MARIADB_RESTD_PROXY_PORT_OFFSET` (`10000`, has to exceed the range so no
  daemon port is a public one). Read from the environment when it names a
  host, else whole from `/etc/mariadb-restd/proxy.conf` (`restd.PROXY_FILE`,
  `NAME=value` lines), never mixed. The file exists because the environment
  does not reach the MCP server: the VS Code extension starts it through the
  MCP SDK's `StdioClientTransport` without `env`, which passes on only `HOME`,
  `LOGNAME`, `PATH`, `SHELL`, `TERM`, `USER`. Unset, nothing changes.
  `proxy(strict=False)` (used by `public_port`, so by `read_deployment`) gives
  None for wrong settings instead of raising, so they never hide a deployment
  from the status, a stop or a delete; a setup still reports them.
- **The host must be outside the site's cookie domain** (security review of
  PR #73): nothing ties a daemon port to a Linux user (`taken_ports` sees only
  the caller's own deployments, `is_port_free` is a probe), so any user can
  listen on a stopped daemon's port, for example after the Workbench stopped
  an idle IDE and its daemons with it, and get the proxy to serve their
  content under the host's certificate. Under the Workbench's own name (or
  below it: oauth2-proxy's cookie is set for `.<host>`) browsers would send
  that content the login cookie, and a replayed cookie opens the victim's IDE.
  The Workbench serves the daemons as `webapps.0bject.space` beside
  `webapp-1.0bject.space`. Sub-paths under the site's name were rejected: the
  same origin as the IDE, and MRS's root-relative links would break. Ports
  cannot be bound to users with Unix sockets: restd's `http_server` has only
  `bind_address`, `port` and `ssl`.
- **A daemon listens on its public port plus the offset**, on `127.0.0.1`,
  `ssl=0` (`--conf-set-option` for `bind_address` and `ssl`; the setup gets no
  certificate). nginx has one static server block per public port, with the
  REST host's certificate, passing to `http://127.0.0.1:<port + offset>`: no
  nginx reload when a daemon is set up.
- **`deployment["port"]` stays the daemon's own port**: start, stop and the
  port checks use it. `public_port` and `url` (`https://<host>:<public>`) are
  what users see; the extension shows and opens the `url`.
- **`choose_port` checks the daemon port**, not the public one: nginx listens
  on every public port, so those always look taken. A named `port` is a public
  one (`restd.proxied_port`), refused when the proxy does not serve it.
- **A deployment made before the proxy keeps its address**: `public_port` is
  only derived for `ssl=0` daemons whose port is in the proxied range.
- **The certificate tools** answer `trusted` (and `proxied: True`) and make or
  add nothing.
- **MRS's links are relative** (`/myService/v1/.../?offset=1&limit=1`), checked
  against a real 26.10.0 daemon behind nginx: the proxy needs no rewriting and
  the daemon no public-address option. Firefox accepted the server's
  certificate on the public port.

## Gotchas

- **A JWT secret from `token_urlsafe` can start with `-`**, which restd's
  option parser takes for the next option ("option '--jwt-secret' expects a
  value, got nothing"). Only the real binary showed it; the secret is now hex
  and attached with `=`.
- **`helpers.tool_payload` turns a one-element list into the element.** A test
  reading `restd.get_status` had to wrap a dict back into a list.
- **A daemon this server started is its child**: once it exits it is a zombie
  that still answers `kill(pid, 0)`. `restd._is_alive` reaps it with
  `waitpid(WNOHANG)` first.

## Current state

- Built and tested on macOS: 29 unit tests plus the e2e test pass; the full
  suite 793 passed, 4 skipped on 2026-10-14.
- Not run on Windows or Linux yet. The Windows branches (`_is_alive` through
  `OpenProcess`, the `.exe` lookup, `install.ps1`) are untested.
- The rest-daemon repository is private, has no releases and no install script
  yet (2026-10-14), so the automatic install cannot work end to end; the user
  installed 26.10.0 by hand into the expected layout.

## Next steps

- The extension side (plan steps 2-5, see code_ext's context).
- mariadb-shell docs-ref: the tool group lists (separate PR).
