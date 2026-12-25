# dba_plugin: the topology manager

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). Paths are relative to
`dba_core/` unless they say otherwise.

## Project

Deploy and manage whole MariaDB topologies (async replication and Galera
sets, MaxScale, REST Daemons, a management node with monitoring and the
Workbench) on containers and cloud VMs, driven entirely through MCP tools by
both the GUI (VS Code extension, Workbench) and agents. Open source part of a
larger product direction; never name confidential product plans in repo
files, commits or PRs.

- `../docs/topology-manager-analysis.md`: phase 1 analysis (scope, risks,
  phases 0-7, decisions, the management node, central-host alignment).
- `../docs/topology-manager-contract.md`: phase 2 contract (file format,
  the five tools, status, actions, interfaces, open decisions). Section 11
  says what of phase 2 is built.

## Architecture / key decisions

- **Topology project file** (`lib/topology/`, contract sections 3.x):
  - `<name>.topology.json`, format `mariadb-topology/1`, written with sorted
    keys and 2-space indentation; `document.save` is atomic (temp file in the
    same folder + `os.replace`), keeps the old file's mode (0644 for a new
    one) and returns the hash. `document.resolve_path` / `creation_path`
    hold the path rules (suffix, a folder given for `create`).
  - `document_hash` (whole document, the `base_hash` of an edit) and
    `design_revision(document, target)` (design + that target's entry): sha256
    of compact sorted JSON, first 16 hex chars.
  - Design = database sets (kind `async`/`galera`; `raft` reserved; one set
    and no links in version 1), node groups (count, components, set), ssh
    keys; targets per vendor (`container`, `hetzner`, `upcloud`,
    `mariadb_cloud`) may override a group's count.
  - `catalogue.py` is data, not code: `COMPONENTS` (member, set_kinds, key,
    needs, single, with, settings), `VENDORS` (settings, group_settings,
    ssh_key, `managed`), `PACKAGE_SOURCES`, engine-owned server options.
    Settings are `settings_fields.field()` dicts; a field with
    `fixed_while_deployed` places a deployment. `fixed_while_deployed(vendor)`,
    `is_managed(vendor)`, `has_projects(vendor)` are what the edits and tools
    read, so no code names a vendor. `AVAILABLE_KINDS` /
    `AVAILABLE_COMPONENTS` gate what the engine can deploy yet (empty).
  - `validation.validate(document, download_key=, available_kinds=,
    available_components=)` never raises: findings `{code, path (JSON
    pointer), message, severity, targets?}`; an error without `targets`
    blocks every target, with `targets` only those (`blocking(findings,
    target)` lists those, `deployable` is its negation). Galera votes (database nodes + garbd) must be >= 3; even is a
    warning. Values of the wrong JSON type are checked before any dict/set
    lookup (unhashable values would crash it). A file is stricter than a
    dialog: validation checks the JSON type before `field_errors`.
  - `is_engine_option` strips `loose-` and one of `enable-`/`disable-`/
    `skip-`/`maximum-` before checking, so `skip-log-bin` is refused.
    `ENGINE_OPTIONS` must hold every option `lib/cluster/` writes into a
    node's configuration (e.g. `default_storage_engine`, `log_basename`,
    `sync_binlog`); a new option written there goes into it too.
- **Edits** (`lib/topology/edits.py`): `apply_edits(document, edits,
  deployed)` on a copy, in order, all or nothing ("Edit N (`op`): ... No edit
  was applied."). `null` removes a key, a dict merges into a dict at any
  depth, lists are replaced. Renaming or removing a group carries its target
  settings and figures (`group:<g>`, `node:<g>-<i>`,
  `component:<g>-<i>/<c>`; `figure_group` parses them) along. While a target
  is deployed: no renames, no kind/packages/group-set change, no change of
  the target's `fixed_while_deployed` settings; a series never goes back.
  `add_set`/`remove_set`/`add_link`/`remove_link` are reserved.
- **Options and actions** (`lib/topology/options.py`): `ACTIONS` (scopes,
  kinds, options, what it does) is the action table of
  `dba.change_deployment`; `COMMON_OPTIONS` adds `break_lock`.
  `options()` is `dba.get_topology`'s `detail: "options"`; fields have the
  `dba.get_vendor_object_settings_info` shape (key, position, defaults);
  each action has `class`, `available` (offered for a set of some kind
  somewhere) and `available_scopes`.
- **What each action and detail needs** (`lib/topology/needs.py`): one
  table `NEEDS`, keyed `(ACTION|DETAIL|TOOL, name)` (the tool row is
  `delete_deployment`), rows `Need(target, engine, policy, scopes, file,
  confirm, deployed)`: `target` = `PROVISION` (not a managed service) plus
  provisioner capabilities (`node_access`, ...), `engine` = None,
  `ENGINE_KIND` (a module for the set's kind), `ENGINE_ACTION` (the action
  is in the kind module's `ACTIONS`: `switchover`, `failover`, run by
  `deployments._engine_action` -> `engine.act`) or a hook name, `policy` the
  class, `scopes` those this version carries out (none = not built),
  `confirm` = `CONFIRM_NODE`. `needs.refusal(name, what, vendor=, kind=,
  capabilities=, scope=)` judges only what is given, in this order:
  vendor (managed -> "not supported by this target"), not built, missing
  capability (`COMING` = node_access -> "not available yet", else not
  supported), scope, engine for the kind (not yet). `options.offered_actions
  (kind, vendor, capabilities, file)`, the status's per-set `actions`
  (`status.build(capabilities=)`), `deployments._refuse` (both tools and the
  delete) read it; messages: "`<action>` is not offered for `<name>`: it is
  not available in this version yet: ... Offered: ...".
- **Policy** (`lib/policy.py`): action classes read/operate/change/
  provision/destroy live here. `check_call(policy, caller, tool, class,
  action, labels=, billed=, subject=, ask=)` (a person and `DefaultPolicy`
  without them) -> `enforce(policy, PolicyRequest, ask)`;
  `Decision(outcome, message, billed)`. `PolicyRequest.billed` may be a
  function, read only through the cached `is_billed` (it may ask the
  vendor); `subject` names the call in messages. `DefaultPolicy(allow_billed)`:
  a person may do anything; an agent may not provision billed objects unless
  allowed (`BilledRefusal`, a `BilledObjectError` too, so the MCP
  `BILLED_HINT` applies), and an agent's destroy is asked. Callers: the
  topology tools (`deployments.py`) and the vendor tools
  (`operations.create_object` / `delete_object` as `provision`, billed
  unless `Vendor.is_free_to_create` / `is_free`; `update_object` as
  `change`; `caller`/`policy` arguments, a person by default). Gap: an
  agent's resize to a billed size is a `change`, not refused.
- **Store** (`lib/store.py`): `Store` keyed by deployment id; `FileStore`
  keeps this machine's records in `deployments.json` in the shell's plugin
  data folder (`dba_plugin`) and each deployment's history in
  `<name>.topology.history.jsonl` next to its project file (found through the
  record's `topology_path`; at most 500 per deployment; ids `op-NNNNNN`).
  `create` adds the history pattern to the folder's `.gitignore`. An
  unchanged record is not rewritten.
- **The five tools** (`lib/deployments.py`, shell functions in
  `functions.py` under `dba.get/edit/change/delete`, MCP wrappers in
  `mcp_plugin/lib/dba_functions.py` `_register_topology_tools`): every
  function takes `caller`, `policy` and `store` (defaults: a person, the
  default policy, the machine's file store), and `ask` where the policy can
  ask. `get_topology` / `edit_topology` are complete (`create`, `edit`
  against `base_hash`, `set` keeping the file's deployment records and
  refusing what the edits refuse while deployed, `dry_run`,
  `changed_targets`). A target's record is this machine's, else the one in
  the file's `deployments`. `get/change/delete_deployment` also take
  `context` (whose vendor API keys; MCP passes its own) and `owner` (task
  owner).
- **Deployments on the provisioner** (`deployments.py`; a target whose
  vendor `cat.can_provision`, i.e. has a catalogue `image`):
  - `get_deployment`: `plan` (`_plan`: validation errors and a held lock
    go into `blocked`, never raised; `not_applied` always ends with the
    "components come with the engine" entry), `resources`, `status`
    (`_status` gathers the document's parts, the lock's operation and
    `provider.nodes()` for the status builder, and sets each set's summary to
    `ENGINE_SET_SUMMARY`), `history`, `logs` (where node access exists:
    `{component, lines}`, at most 10000). Reads use
    `operations.shared_vendor`. The list at a vendor stays `NotOffered`.
  - `deploy`: plan,
    refuse `blocked`, policy again with `billed`, `_remember` the record,
    then `_run_locked` -> a task that plans again under the lock (refuses if
    the changes differ), applies, writes `design_revision` to the record and
    the file's `deployments` entry (`vendor`, `project`, `design_revision`
    added only after success; an entry with `vendor` is a deployment,
    `doc_lib.is_deployed`). Deployment ids (branch `dba/deployment-uuid`,
    decision (e)): `edit_topology` (every action) runs
    `doc_lib.with_deployment_ids`, giving each target on a shared vendor
    without one a `uuid4` in `deployments.<target>.deployment_id` - new,
    renamed and copied targets (by name) get a fresh one; entries of gone
    targets and undeployed local targets are dropped. `_deployment_id`:
    record's, else the file's for shared targets (a file from before the
    ids gets a new one, which the deploy's task writes into the file first
    thing under the lock - to review), else for local (containers)
    `provider.labelled_deployment` (kept volumes) or
    `doc_lib.new_local_deployment_id()` (`dp-` + 12 random hex, its own
    label, only in the record). Labels and the Galera cluster name carry
    `doc_lib.deployment_label(id)` = `dp-` + first 12 hex of the UUID
    (`NodeProvider.label`; a non-UUID id is its own label, so old `dp-`
    8-hex records still work - no migration). Validation: `deployment_id`
    must be a lowercase UUID; `vendor`/`project`/`design_revision` all or
    none; `deployment_id_twice` blocks every target holding a shared id.
    `_plan` adds `provider.label_conflicts` (shared targets): objects with
    the id's label under other topology/target names (a copied file or
    target), or objects with the target's names under another label -
    `blocked` with `what: "deployment_id"`. `_record` takes this machine's
    record only if its id is the file's (`_records` lists several per
    target). `record_by_id` finds a record by id or label (also used by the
    MCP plugin's path authorization). Two first deploys of one target from
    clones of the file share the id and meet on its lock.
    A deploy whose task never started keeps the record it made, as a
    failed deploy does: another first deploy of the target (same id) may
    run with it and keep its history through it. Deploying again completes
    the target; `delete_deployment` removes it.
  - `delete_deployment`: confirmations, policy (an agent is asked), then a
    task: `destroy` (returns the kept volumes), and `finish` strips the
    file entry to `{deployment_id}` (only if it names this id; a non-UUID
    id's entry goes) - the next deploy finds kept volumes by it - and
    removes the record after the history.
  - `_run_locked`: lock, history record (`running` -> `succeeded`/`failed`/
    `cancelled`, `lock_taken_over` when it broke one), a renewal thread
    (`_renewing`, once a minute), lock released in `finally`; the task kind
    is `<action>_deployment`, claimed on `("deployments", id)`.
- **Node commands** (`lib/cluster/commands.py`, `deployments._node_action`,
  contract 7.1): `start`, `stop`, `restart`, `kill` of a node or one
  component (`node` / `component` arguments), each a task
  `<action>_deployment` under the lock with history (`scope`: set, node,
  component) and stages; the result is the status after it plus `summary`.
  They act on the components' services (`NodeAccess.service`), never on the
  VM or node container: server first up, last down, `wait_ready` after a
  server's start/restart; a service already where the command leaves it is
  `skipped`; `kill` = SIGKILL (containers: engine kill, which the restart
  policy leaves alone). Before anyone is asked (shared vendor): the node
  (by name), its set's kind as labelled, capabilities, the writer check,
  the lock; then the policy (labels `dba_set`/`dba_group` of the node), then
  the task's own vendor; the writer check runs again under the lock.
  Writer check (`default_check`, a kind may replace it with
  `check_node_command(action, set_name, node, nodes)`): stop/restart of the
  writer of a set with other members is refused ("switch over first"); a
  one-member set may stop its writer; `may_be_writer` fails closed (read_only
  unreadable while the server runs = writer). Galera needs its own check
  (every member has read_only off). `rebuild`: class `destroy` (wipes data;
  analysis 17.2), `confirm` = the node, an agent's is asked; runs the kind's
  `rebuild_member(stages, set_name, spec, node, nodes, donor)` (async:
  seed from a replica, else the writer, never the writer; Galera: wipe,
  initialize, start once with `wsrep_sst_donor`); refused "not available
  yet" for a kind without one. Removing members
  by name: `deploy` with `remove_nodes`; where the engine runs the kind the
  plan has a `leave` per member and blocks the last members, the writer
  (`may_be_writer`) and a kind without `remove_member(stages, set_name,
  spec, node, nodes)` (async and Galera have one); the task runs the hooks before
  `provider.apply`. Kinds the engine does not run are removed as before.
  Hooks are optional module attributes looked up by `commands.hook`, so
  `engine.py` is unchanged. Tests: `tests/unit/test_node_commands.py`;
  live `run_tests.py --containers -k test_node_commands_on_a_single_node`
  (publishes nothing).
- **Status builder** (`lib/topology/status.py`, contract 6.1): pure, no
  vendor or node; the provisioner's caller and the engine both hand it what
  they read. `build(..., nodes, group_counts, sets, readings)`: readings are
  `{"sets": {name: {version, members, failover_candidates}}, "components":
  {instance id: state}, "endpoints", "findings"}`; a set or component without
  a reading is `unknown`. A set read that the design lacks (no file at hand)
  is reported too, of the `kind` its reading names, `unknown` without one.
  It trusts its readers (they map what they read to
  the contract's words; `NodeAccess` already checks component states).
  `set_state(kind, members, failover_candidates)`: Galera votes are the
  members in the primary view whatever their state (a donor or joiner is in
  the primary component), arbiters included; writes need an `online`
  database member in it, and the summary counts only those; `ok` needs
  every member online. Async: writer
  online; tolerates = `failover_candidates`, `unknown` without it.
  `deployment_state`: changing > down > degraded (findings, a node not
  ready, a set partial/no_tolerance, a component stopped/failed/missing) >
  unknown (anything unknown, or nothing read) > ok. Per set `actions` is
  `options.offered_actions(kind, vendor)`, the same `change_deployment`
  refuses with, and none for a set whose kind is not one of `cat.KINDS`
  (its state is `unknown`); it reads `needs` with the provisioner's
  capabilities, and without the file leaves out what needs it (deploy).
  `not_deployed` shares the answer skeleton `_answer`.
- **Lock** (`Store.get/take/update/release_lock`, contract 10.2): one
  protocol in `lib/lock_file.py` (`LockFile` over `Files`: create, read,
  link, rename, overwrite, remove; `LocalFiles` here, `SftpFiles` on a
  node), so the store's lock and the node lock are the same code. The
  holder keeps a name of its own, `<path>.<token>` (tokens checked: letters,
  digits, `-`, `_`): the lock is written whole under it and hard-linked to
  the lock's path (fails where one is there); an expired, released or
  broken lock is moved aside to a random name, compared with what was read
  and linked back if it changed, and the former holder's name is removed.
  Renewal and release write in place under the holder's name (from offset
  0, no truncate, padded with spaces to the old length): after a takeover
  that is the file moved aside, so a renewal never writes over a new lock
  (SFTP keeps no file handle, which the first version relied on). A
  release marks `"released": true`, removes the holder's name and leaves
  the lock: `lock_released` is the one test, `get_lock` reads it as no
  lock, `take_lock` replaces it without reporting a takeover. The file
  store keeps `locks/<id>.lock`, 15 minutes, `token`-owned, writes
  serialised in-process (`_guard`); `store.py` re-exports the lock terms
  (`LockHeld`, `LOCK_HELD_HINT`, `lock_expired`, `timestamp`, ...).
  The node lock (`access/node_lock.py`): `NodeLock(access)` has the
  store's four lock methods over `/var/lib/mariadb-dba/lock` via SFTP
  (`ensure_work_dir` first); `lock_nodes(nodes, sets, monitoring_groups)`
  orders the candidates (monitoring's group, then the first set, lowest
  index). Wired in (2026-12-24, to review): `NodeProvider.node_lock(nodes,
  sets, avoid)` takes the first ready one that connects (unreachable,
  refused login or a changed host key: the next one); `deployments._locks`
  uses it, else the store: containers, a first deploy (no node yet), no
  node answering, and while the store holds an unexpired lock (a first
  deploy that made the nodes since, so another process does not lock a
  node beside it). A deploy avoids nodes its plan creates, replaces or
  deletes; a delete holds the lock on a node it deletes (the release fails
  quietly; the lock goes with the node). The history names `lock_node`; a
  node lock that cannot be released is a warning (runs out in 15 min);
  `update_lock(task_id)` runs inside the task before the renewals.
- **Node access** (`lib/access/`, contract 9.1): `base.NodeAccess`'s public
  methods check their arguments for every implementation (argv a list of
  strings, absolute paths, owner `user[:group]` by name or number, bytes,
  positive timeouts, env names, a status in `COMPONENT_STATES`) and call
  `_run`, `_put_file`, ...; what is not in `capabilities` raises
  `NotOffered`. `Result` (a failed command is a result), `NodeUnreachable`,
  `NodeTimeout`, `FileExists`, `FileMissing`. Streaming (decided: long work
  shows progress and can be cancelled): `start(argv, stdin=, env=,
  component=, as_root=, on_output=)` -> `RunningCommand` (`write`,
  `close_stdin`, `read_new`, `poll` with `COMMAND_STATE_KEYS` incl.
  `last_output_at`, `wait(timeout)`, `cancel`), and `put_local_file(local,
  path, mode=, owner=, exclusive=, on_progress=)` -> `Transfer` (`poll` with
  `TRANSFER_STATE_KEYS`, `wait`, `cancel`); capabilities `start`,
  `put_local_file`. `fake.FakeAccess`: `expect(...)` scripts calls in order
  (only the named arguments compared, values or predicates; answers as
  `Result`, exit code, stdout, `FakeCommand` (chunks, exit, `hang` until
  cancelled), `FakeTransfer`, or a callable), `stub(...)` standing answers
  for polling, `assert_done()` also reports unexpected calls the code under
  test swallowed; one `FakeAccess` per node.
- **SshAccess** (`access/ssh.py`, over `mysqlsh.open_ssh_session`): one
  session per node, lazily opened, reopened after 54604/54606. Host key:
  the record's is required (`HostKeyChanged`), else accept-new on first
  contact, handed to `on_host_key(host, key)` (host None for the node,
  the jump host's `host:port` - IPv6 in brackets - for it); a key the
  callback refuses closes the new session unused; later sessions of the
  access are strict; a jump host (`jump`: host, port, user, key_file,
  host_key) the same way. Host keys in the record (built 2026-12-24, to
  review): `host_keys` {node: key}, `jump_host_keys` {"host:port": key},
  this machine's record only (not the project file); `deployments._login`
  builds `provider.Login` (the design's keys and `jump_host` from the file,
  else the record's `ssh_keys`/`jump_host`, kept by `_remember` and each
  deploy) and `keep` writes a first key under `_HOST_KEYS`, refusing one
  that differs from the key kept in memory or in the record (another
  session or process); without a local record keys are kept for the call
  only. Forgotten: nodes a deploy creates, replaces or deletes, after
  `provider.apply`; the deploy option `forget_host_keys` (node names, jump
  hosts `host[:port]`), inside the task, so a refused deploy forgets
  nothing. **Made host keys** (branch `dba/host-keys`, decision (d), to
  review): `access/host_keys.py` (`new_pair()` ed25519 via `cryptography`,
  OpenSSH private format; `fingerprint(public)` = the shell's
  `SHA256:<b64>`). A deploy, in its task under the lock
  (`deployments._making_host_keys` sets `Login.made`; never while
  planning), makes a pair per node it creates: `NodeProvider._with_host_key`
  puts it into the VM's cloud-init user data (`with_host_key`: `ssh_keys`
  ed25519_private/public, `ssh_deletekeys`; Hetzner, UpCloud) after calling
  `made(node, public)`; on Proxmox (no user data) the SSH bootstrap
  (`SshAccess(on_host_key_made=...)`) makes it, installs it as root
  (`_HOST_KEY`: private key on stdin, `systemctl try-restart ssh`) and
  calls `made` once installed; its root session is the only unchecked one
  (`_connect(keep=False)`). `_keep_made_host_key` writes the public key to
  the file's `deployments.<target>.host_keys` {node: "ssh-ed25519 ..."}
  and the record's `made_host_keys` (a copy for by-id calls, refreshed from
  the file by `_login`), dropping a TOFU key of that node. `_login`: file
  (else record copy) fingerprints win over the record's TOFU `host_keys`.
  After apply, renewed nodes whose key the apply did not make are
  forgotten (record and file); `forget_host_keys` drops file keys too;
  delete strips the entry to the id. The private key is never stored
  (test checks file, record, history). Live 2026-12-24 on Proxmox: an
  LXC's bootstrap installed the made key, a second machine's store reached
  it checking it without TOFU. Login: `find_key_file`
  (the private key next to a `~/.ssh/*.pub` holding one of the design's
  keys) or the agent; no passphrase or password passes through the plugin.
  User `dba`; `as_root` = `sudo -n -- [env -- K=V ...] argv`. Bootstrap:
  where a vendor's VMs take no cloud-init user data, a login refused to
  `dba` logs in as `bootstrap_user` (the vendor's `login_user`, root) and
  runs `_ADMIN_USER` (sudo installed if missing, user, the design's keys on
  stdin as authorized_keys, sudoers checked with visudo). Files: SFTP
  `write_file`/`start_upload` (atomic, exclusive, mode) where the login
  user owns the file and may write; else staged in
  `/var/lib/mariadb-dba/staging` (dba, 0700) and placed by the root script
  `_PLACE` (temp file in the target folder, chmod, chown by name on the
  node, `mv -T` or `ln -T` for exclusive -> exit 17 = FileExists).
  `get_file` falls back to `sudo cat`. Services: units
  `dba-<component>.service`; status via `systemctl show` as root (without
  D-Bus only root reaches systemd; `activating`/`deactivating` stay
  `unknown` there - decided 2026-12-24, the engine's readers say more, e.g.
  a Galera joiner); logs via `journalctl`; `run_offline`
  refuses while the component runs. Shell errors -> `NodeUnreachable`
  (54600, 54601, 54604, 54606), `NodeTimeout` (54605),
  `AuthenticationFailed`, `HostKeyChanged`, `FileExists`, `FileMissing`,
  `PermissionDenied`, `DbaError`. `NodeProvider.access(node, public_keys=,
  host_key=, jump=)` answers it (bootstrap user from the vendor's
  `login_user` where `user_data` is not a VM field; after the rebase onto
  main use `NodeProvider.login_user()`; done in the rebase).
- **VM install step** (`lib/vm_install.py`, A 6.5 and 7; stages the engine
  calls, each skipped where done): `upload_package` (package from
  `fetch_package` to `/var/lib/mariadb-dba/packages/`, skipped when the
  node's sha256 matches, progress to the task, cancel through
  `task.set_canceller`, checked after), `unpack_server`
  (`/opt/mariadb-dba/server/<version>-<sha12>`, decided 2026-12-24: one
  folder per package, so a package rebuilt for a version never replaces a
  folder a running server uses; a folder of that name holding another
  package is refused, never removed; top folder stripped, root-owned, no
  setuid, marker `.dba-package-sha256`), `select_server(folder)` (`current`
  symlink, one rename), `install_os_packages` (socat, iproute2, rsync,
  openssl; dpkg-query first, apt via `start` with the task's cancel),
  `ensure_service_user` (`mysql`, home `/nonexistent` so no `~/.my.cnf`
  is read; also makes `/var/lib/mysql` 0750 and gives an existing one to
  `mysql`, not recursively), `install_unit` / `define_service`
  (`service_unit(component, argv, user)`; the server's: ExecStart
  `server.SERVICE_COMMAND` - `/bin/sh -c START_SCRIPT mariadbd
  /opt/mariadb/bin/mariadbd`, the engine's argv from `server.define`, no
  `--defaults-file`: `/etc/my.cnf` is read by default; argv quoted for
  systemd, CR/LF/NUL refused; the PATH extra names the server's `bin`, not
  argv[0]'s folder; User mysql,
  RuntimeDirectory `mysqld`, 900 s start/stop, SendSIGKILL=no,
  `Restart=on-abnormal` with `RestartSec=5s` (`vm_install.RESTART_SEC`;
  user decision 2026-12-24 (a), branch `dba/vm-restart`: a crashed server
  starts again; the node command `kill` runs `systemctl kill -s KILL` and
  `systemctl stop` in one shell command (`ssh._KILL`), the stop cancelling
  the scheduled restart, no stop where the kill failed); a deploy rewrites
  a unit still holding `Restart=no` (`server.define` every deploy) and a
  running server keeps running; written only when changed, then
  daemon-reload); `select_server` also points the engine's `/opt/mariadb`
  at `current`, so the VM layout is the engine's (`/etc/my.cnf`,
  `/run/mysqld`, `/opt/mariadb/bin/mariadbd` for `--wsrep-recover` through
  `SshAccess.run_offline`, a plain command once the unit is stopped;
  checked live by `--ssh`);
  `select_server` also links `PROGRAMS` (`mariadb`, `mariadb-backup`,
  `mbstream`) into `/usr/local/bin` through `/opt/mariadb` (sudo's PATH;
  the container image has them on PATH) - a file or link of another
  origin there is left alone. `ensure_server(access, version, task=)` is
  the engine's install step (`NodeProvider.prepare`, per database member,
  after "Wait until X lets node access in", up to 300 s): platform from
  `uname -m`, `images.release` for the series, package from
  `fetch_package`, stages 1-4 where no server is selected; a node with
  another server keeps it and the plan's `not_applied` says to upgrade.
  `install_server` (all stages) stays for the `--ssh` test. The config and
  the data folder are the engine's. The unit is `Type=exec` (the package's `mariadbd` sends no
  systemd notification). `/var/lib/mariadb-dba` is `dba`'s (0700); the TLS
  authority's key (10.3) goes root-only to `/etc/mariadb-dba/ca/` (0700
  root), never there (decided 2026-12-24).
- **Provisioner** (`lib/provider.py`, contract 9.2): one `NodeProvider`
  over the vendor contract; capabilities (`firewalls`, `host_spreading`,
  `volumes`, `ssh_key_store`) are read from the types a vendor creates and
  its VM settings, and what a vendor lacks goes into `Plan.not_applied`.
  - Objects are found again only by the `dba_deployment` label; names are
    `<topology>-<target>[-<group>-<i>[-data]]`. Names must end in a letter
    or digit (validation's `_NAME`), since they become label values.
  - `plan` diffs wanted against labelled objects: new size = `replace`
    (data volume kept), volume grows only, firewall rules `update` (not
    billed), new design revision = `relabel` (not billed), lowest free indexes for new
    nodes, highest (or `remove_nodes`) removed; orphan volumes are kept and
    reported, never deleted by a plan.
  - SSH keys: a key the project holds (same material) is named, never
    stored twice or deleted; one key listed twice in the design is stored
    once. Every node gets cloud-init user `dba` (`cloud_config`) where the
    vendor's VMs take `user_data`; otherwise the keys go to the vendor's
    `login_user` (Proxmox: root), which `NodeProvider.login_user` names, and
    node access must create `dba` as that user first.
  - Offer-driven, never by vendor name: a private network only where the
    vendor creates `networking` and VMs take `networks`, else a `network`
    entry in `not_applied`; spreading by placement group, or - where
    `Vendor.locations_are_hosts` (Proxmox) - by giving each new spread node
    the host (target `locations`, else the vendor's, sorted) with the fewest
    of them, an existing node keeping its own (every node the plan keeps is
    counted before the first new one is placed; with no host at all,
    spreading is a `placement_group` entry in `not_applied`, never a
    `placement_group` setting); a catalogue group setting
    that is also a VM field of the vendor (Proxmox `disk_gb`) is passed to
    each VM.
  - Proxmox targets are the LAN layout of analysis 7.1: containers on the
    user's network bridge, no network or firewall objects. The private
    layout (SDN VXLAN VNet, management node as NAT gateway and jump host)
    comes with the management node.
  - `apply` re-lists, skips what exists or is gone (safe to repeat), runs a
    step's objects side by side but the changes of one object in turn
    (vendors lock an object while an action runs), then
    `operations.wait_ready` for created VMs. `destroy` keeps volumes unless
    asked; `access` answers `SshAccess` (see below).
  - A VM's own `firewall_rules` (UpCloud, no firewall objects):
    `_read_vm_rules` reads the status of the VMs the plan keeps with rules
    (side by side), puts the rules into their `properties`, and `_diff`
    compares them like a firewall's -> `update` of the VM. UpCloud:
    `firewall_rules` updatable, `PUT /server/{uuid}/firewall_rule` replaces
    the chain then turns the firewall on; an empty list turns it off (no
    PUT); `_status_vms` reports the rules (`rules_from_api`; `[]` when off,
    None for rules a firewall cannot express) once out of maintenance. A
    vendor whose VM rules cannot change gets a `not_applied` note.
  - Placement groups: the VM field `placement_group` may carry
    `max_members` (Hetzner 10, `PLACEMENT_GROUP_SIZE`); `_placement_groups`
    spreads over `<prefix>`, `<prefix>-spread-2`, ...: a node stays in its
    group (from the groups' `servers`: VM listings do not tell the group), a
    new node takes the first group with room, counting nodes being removed
    (apply creates VMs before deleting them), a group left empty is deleted
    except the first; with several groups the plan says nodes of different
    groups may share a host.
  - A data volume reaches the node raw (unformatted) and its device name
    is not stable: on Hetzner a volume taken again came back as `/dev/sda`,
    the boot disk as `/dev/sdb`. The engine finds it by id (Hetzner
    `/dev/disk/by-id/scsi-0HC_Volume_<volume id>`, UpCloud the storage's
    serial under `/dev/disk/by-id/`), never by name.
  - Needs a live check: UpCloud - changing `firewall` on a started server,
    the real `GET /server/{uuid}/firewall_rule` reading back through
    `rules_from_api`, deploy -> new `ssh_sources` -> deploy shows `update`s
    and SSH works from the new source after 10-30 s. Hetzner - the group's
    `servers` match the VM ids, an 11th spread node goes to
    `<prefix>-spread-2` (costs 11+ servers), an empty `-spread-N` is
    deleted after its VMs.
  - Open: UpCloud with firewall on and no rules is undocumented (we turn it
    off for an empty list); `labelled_deployment` raises where two
    deployments carry a target's labels.
- **Server packages** (`lib/server_packages.py`, contract section 11 item
  8). The published Linux packages (26.12.2: 11.8.10, 12.3.4, 13.2.1)
  already carry Galera, `wsrep_info`, the state transfer scripts and
  `mariadb-backup` (checked live 2026-12-23; analysis 6.5). The downloader and its index (`lib/sandbox_server_versions.json`,
  written by `tools/update_version`) live here; `mcp_plugin`'s sandbox tools
  reach them through the thin `mcp_plugin/lib/sandbox_servers.py` (ToolError,
  `log_event`, refusal without the dba plugin). Functions take platform keys
  (`LINUX_PLATFORMS` for nodes: a release counts only with packages for both
  architectures): `published_versions`, `newest_series`, `fetch_package`
  (download, check, keep under `<server_root>/packages/<key>/`, re-checked on
  reuse; no caller until the engine). The PATH and installed copies are the
  sandbox's (`resolve`), never a node's.
  - `create` without `version` writes `newest_series()`; any version is then
    judged by validation alone (`_new_document` refuses on the set's
    `/version` error finding).
  - `validate(published=)` takes the published releases as data (read once
    per answer by `deployments.published_server_versions`, None when the
    index cannot be read). The index keeps only the latest patch per series,
    so a series gone is a `not_published` error, an exact pin the index moved
    past only a warning: a deployment pinned to it must stay deployable.
  - The options list the releases under `package_sources.<source>.versions`.
  - The REST Daemon installer stays in `mcp_plugin` until phase 6: it runs
    the daemon's install script on the user's machine, not what a node needs.
- **Engine, the ported part** (`lib/cluster/`, analysis 3.2 group A): pure
  functions translated from the MIT-licensed mariadb-operator, no node and no
  vendor; the engine reads the nodes and hands the readings in.
  - `gtid.py` (parse, compare within one domain, merge by domain),
    `galera_state.py` (`grastate.dat`, `--wsrep-recover` position),
    `galera_recovery_state.py` (`RecoveryStatus` with `as_dict`/`from_dict`
    to keep it between stages, `bootstrap_source`), `galera_config.py` and
    `replication_config.py` (option files from typed inputs),
    `async_failover.py` (candidates and the replica to promote, from a
    documented dict per replica).
  - Our facts in place of Kubernetes: provider `<package>/lib/libgalera_smm.so`
    (`provider_path`), state transfer `mariabackup` (`rsync` allowed,
    `mysqldump` refused: no `mariadb-dump` in the package), TLS per contract
    10.3 (`socket.dynamic` only for `on`), `wsrep_sst_auth` left out for
    `unix_socket`; values that would break an option file are refused.
  - Deliberate departures from upstream are listed in each module's
    docstrings (e.g. a lone GTID of another domain is not taken for the one
    asked for; engine-set provider options cannot be overridden; IPv6
    members in brackets). Upstream defaults are kept where the translated
    test tables depend on them (`semi_sync_boot_as_replica=False`): the
    engine passes its choice explicitly.
  - Upstream tracking (analysis 3.3): `lib/cluster/operator/UPSTREAM` (the
    pinned commit), `PORTMAP.json` (ported file -> Go files and functions,
    what is not ported and why, watched folders; written with
    `json.dumps(indent=2, sort_keys=True)`), `LICENSE` (MIT); every ported
    function and test carries `# operator: <file> <func>`, and
    `test_cluster_port_map.py` checks map and markers agree, so a new
    module with markers needs its `PORTMAP.json` entry.
    `tools/operator_port/check.py [--checkout] [--from] [--to] [--diff]
    [--no-fetch]` (repo root) reports what changed upstream since the pin.
  - Differential test (2026-12-24): `tests/unit/test_cluster_differential.py`
    runs 34 ported functions and their Go originals
    (`tools/operator_port/differential`: `main.go` reads JSON vectors on
    stdin; `overlay/*.go.txt` reach unexported functions via `go build
    -overlay`; `build.py` points a copy of `go.mod` at the checkout, which
    stays untouched) on 3000 inputs each (galera config file 2000; edges
    plus random, seed 20261224). Run: `cd dba_plugin/dba_core &&
    MARIADB_OPERATOR_DIR=<checkout at the pin> mariadb-shell --py -f
    run_tests.py --go -k differential` (Go on PATH, `GO`, or
    `/usr/local/go/bin/go`; default checkout `../mariadb-operator`; skipped
    without either, fails on a checkout at another commit). Run it after
    every upstream sync (README there, check.py's notes).
  - Its `DEVIATIONS` table (each difference accepted only for the inputs a
    row names): lone GTID of another domain not taken (parse_for_domain,
    relay log, promotion); canonical UUIDs only; IPv4-mapped IPv6 in
    brackets and `::` (upstream bug: To4() writes it unbracketed); empty
    provider option parts skipped (upstream fails on a trailing `;`);
    update_config checks the address first (upstream writes it unchecked);
    Galera file: typed inputs, values breaking the file, engine provider
    options, no mysqldump refused, client cert/key default to the node's
    (upstream writes empty tcert/tkey); node names `-<digits>`, server id
    1..2^32-1 and start >= 0; replication options' ranges and log base
    name; Gtid.diff past 2^63-1 (upstream bug: int overflow). Not compared:
    `BootstrapSource.__str__` (own format), `server_ids` (no upstream).
  - Port bugs it found, fixed "as the operator does" (`lib/cluster/go_text.py`
    has Go's TrimSpace, Fields, ScanLines, Atoi): Python's
    strip/split/splitlines took \x1c-\x1f, \v, \f, \x85, \u2028 as space or
    line breaks; a lone GTID was trimmed; seqno and node index had no
    64-bit bound; an IPv6 zone (`fe80::1%eth0`) passed as an address.
- **Container backend** (phase 3 start, no engine yet; analysis 6,
  `lib/container/`, `lib/access/container.py`, `../vendor_container/`):
  - `engine.EngineClient`: Docker Engine API over httpx2 on Unix sockets and
    `tcp://` (TLS), API negotiated (1.44, down to 1.41). `discover`: explicit
    `endpoint`, `DOCKER_HOST`, the active Docker context, platform defaults.
    `npipe://` is a `NotOffered` seam. Exec/attach take the connection over
    and half-close for EOF; over TLS (no half-close) stdin goes through a
    0600 file in `/tmp` (`_reading_file`), unit-tested only.
  - `preflight.check`: `/_ping` + `/info`: Linux mode, architecture, memory
    (512 MiB per server node, 128 MiB other, 256 MiB reserve: estimates),
    host-port conflicts; problems go into `Plan.blocked`.
  - `images`: node image built with `POST /build` from debian:13-slim, the
    checksum-checked server package (`server_packages.fetch_package`,
    `package_info`) and socat/iproute2/rsync/openssl; tag
    `mariadb-dba-node:<version>-<sha12>`.
  - `layout`: every object carries `dba_managed=true` plus the VM labels;
    a node is an idle node container (`sleep infinity`, Init, restart
    unless-stopped) holding the network namespace on network
    `<topology>-<target>` under its name, data volume `<node>-data` at
    `/var/lib/mysql` where it hosts MariaDB; component containers
    `<node>-<component>` join with `NetworkMode container:<node>` (the
    engine creates them; MariaDB is not started yet).
  - `ContainerAccess` (NodeAccess): run = exec; put_file = copy aside then
    `ln` (exclusive) or `mv -T`, a stopped container gets the archive in
    place (owner by number); run_offline = one-off container with
    VolumesFrom, no network, refused only while the component's own
    container runs; get_file raises `FileMissing`. start =
    `EngineClient.start_exec` (stdin attached, the connection held as an
    `ExecSession`) of `setsid -w sh -c 'echo "dba-pid:$$" >&2; exec "$@"'`:
    the marker line is taken out of stderr, cancel kills the group with
    the shell's `kill -9 "-<pid>"` (images without procps have no kill
    program; dash's kill takes no `--`); output moves while a thread
    waits, polls or reads, no thread of its own. Over TLS `close_stdin`
    is refused: input given at start goes through a file
    (`_reading_file`). put_local_file = a thread streaming a tar
    (`streamed_file_tar`, Content-Length known) to `.dba-put-<hex>` in
    the target folder, then the same placement as put_file (`_placed`);
    a running container only. Live-checked on colima
    (`test_commands_stream_and_files_copy_into_a_container`).
  - Containers are a vendor (`vendor_container`, `api_key_required =
    False`, types containers/volumes/networking in feature set
    `Containers`) plus `ContainerProvider(NodeProvider)` named by the
    vendor's `node_provider` (`deployments._provider`), so labelled
    finding, resources, apply and destroy are NodeProvider's; it overrides
    plan, apply (image first), nodes, capabilities and access. Catalogue
    `container`: `image` (so `can_provision`), `target_endpoint: True`
    (the target's `endpoint` is the vendor's `endpoint`, `{"url"}`, passed
    to `open_vendor`/`shared_vendor`; the record keeps it as `endpoint`),
    `local: True` (decided 2026-12-23: container deployments stay this
    machine's, never written into the file's `deployments`). Changes are
    never billed (`change` class: an agent may deploy). Labels cannot change,
    so nothing is relabelled: the record holds the revision. Different
    ports/volumes = replace (data and TLS volumes kept); another image is
    `not_applied` (upgrade action); volumes left by a scale-down are kept.
  - The vendor lists, finds and deletes only `dba_managed` objects; it
    refuses `vendor_settings` setting HostConfig/Labels/NetworkingConfig,
    mounts only volumes it made, refuses a volume name the engine has.
  - `publish`: decided 2026-12-23: sequential host ports per hosting node,
    MariaDB from 3310 by default (`cat.DEFAULT_PUBLISH`; `{}` publishes
    nothing), bound to 127.0.0.1. Only `mariadb` and `nginx` have ports yet.
  - Tests: `tests/fake_docker.py` (mocked engine, `docker`/`packages`
    fixtures), `test_container_engine/images/access/deployments.py`,
    `../vendor_container/tests/unit/test_container.py`; live:
    `run_tests.py --containers -k test_container_live` (labels `dba_test`,
    removed afterwards).
- `api_keys.download_key_registered()` is False until the commercial key
  exists; the key will live in the secret store beside the vendors' keys.
- **Engine SQL** (`lib/cluster/node_sql.py`, contract 10.1, decided): the
  only place that builds the client command and reads its answer.
  - Transport: `Client(program, socket, defaults_file).argv()` runs
    `mariadb [--defaults-file] --batch --xml --skip-print-query-on-error
    --binary-as-hex --default-character-set=utf8mb4 [--socket]` through
    `access.run(..., stdin=<statements>, component="mariadb",
    as_root=True)`; root logs in over the Unix socket, no password.
    `execute` (list of `ResultSet(statement, columns, rows)`, NULL is None),
    `query`, `script`, `parse`, `error`. `SqlError(code, state, message,
    line, node, exit_code, result_sets)`; `.server_down` for client errors
    2002/2003/2006/2013.
  - Quoting: `identifier`, `literal`, `account`; variable names, privileges
    and GTID lists are checked. Literals use backslash escapes; a call whose
    statements hold a backslash first takes `NO_BACKSLASH_ESCAPES` out of
    the session's `sql_mode` (an error's `line` still counts the caller's
    statements). Secrets go only on stdin; `secrets=` masks them in errors
    as given and as a literal writes them, and replaces a syntax error's
    `near '...'` fragment (the server cuts it at 80 characters).
  - Typed functions ported from the operator's `pkg/sql/sql.go` (each with
    an `# operator:` marker): variables and status, `read_only`, semi-sync,
    GTID positions (one call), CHANGE MASTER (also demote and TLS),
    start/stop/reset replica, accounts (`ensure_account`: CREATE IF NOT
    EXISTS + ALTER + GRANT in one call; `ensure_replication_account`,
    `ensure_sst_account` with `SST_PRIVILEGES`; `alter_user`'s
    `require_ssl` False is `REQUIRE NONE`, None leaves it), `wsrep_status`
    (status, `wsrep_on`, the `wsrep_info` tables in one call; without the
    plugin, error 1109, it keeps what came before).
  - Status readers (contract 6.1): `read_member(access, kind)` is one round
    trip and never raises for a node or server that does not answer
    (`unreachable` / `offline` / `unknown`); `async_member`,
    `galera_member`, `arbiter_members` (garbd by name in the primary
    component's `WSREP_MEMBERSHIP`), `set_reading` (lowest version, members,
    `failover_candidates` from the caller). Mapping choices to review: a
    replica 60 s or more behind (`CATCHING_UP_SECONDS`) is `joining`; I/O
    thread `Connecting` with an error number is `error`, without one
    `joining`; the writer is the member with `read_only` off (analysis 4.3);
    an unreachable member is reported as `reader`.
  - Live checks (local debian:13 containers, published arm64 packages):
    the `--xml` output is complete on 11.8.10, 12.3.4 and 13.2.1 (captured
    under `tests/unit/node_sql/<series>/`). Findings: one XML document per
    result set; the client echoes a failing statement (with its secrets)
    unless `--skip-print-query-on-error`; binary values are raw without
    `--binary-as-hex`; control characters come raw (the parser carries them
    as private-use characters U+F700-F71F and back, so real characters in
    that range would come back as control characters); `SHOW REPLICA
    STATUS` has 54 columns on 11.8, 56 on 12.3/13.2, names still
    `Slave_*`/`Master_*`; a Galera node outside the primary component
    answers `SHOW`/`information_schema` but refuses tables (1047).
  - The published 26.12.2 Linux sandbox packages already carry Galera
    (`libgalera_smm.so` 26.4.27, `wsrep_info`, `wsrep_sst_*`,
    `mariadb-backup`): a three-node cluster ran on them, so analysis 6.5's
    "published packages were built before the PR" is out of date.

- **The engine** (phase 3, `lib/cluster/engine.py`, `server.py`,
  `async_set.py`): task stages each safe to repeat (`engine.Stages`: a
  step answers whether it changed anything, else the stage is `skipped`;
  the records go into the history's `stages`), written only against
  `Node` + `NodeAccess` (`engine.Nodes` opens each node's access once).
  `deployments.py` drives it where the provider offers `node_access`
  (`provider.CAP_NODE_ACCESS`: containers; VMs once the `Login` has the
  design's public keys, built 2026-12-24):
  `_plan` adds `engine.plan`'s member/component changes (`install`,
  `configure`) and `not_applied` (sets of a kind without a module), `deploy`
  runs `engine.deploy` after `provider.apply` and remembers the server ids
  (`record.server_ids`, by set and node, written before any server gets
  one) and the set kinds (`record.sets`, for the status by id), `_status`
  hands `engine.read`'s readings to `status.build`. A kind's module
  (`engine.handler(kind)`) has `plan`, `deploy`, `read`; Galera adds its
  own. On a node: `/opt/mariadb` (package), `/var/lib/mysql`, one
  `/etc/my.cnf` read by `mariadbd` and the client (socket
  `/run/mysqld/mysqld.sock`), `mariadbd` as `mysql` through
  `NodeAccess.define_service` (containers: `<node>-mariadb` from the node
  image, `NetworkMode container:<node id>`, `VolumesFrom` the node, not
  started; made again when the node container was replaced);
  `mariadb-install-db --auth-root-authentication-method=socket` through
  `run_offline`, whose one-off container gets the component's `/etc/my.cnf`
  (`layout.CONFIG_FILES`). A set of one member is `ok` while online.
  Tests: `FakeNodes`/`fake_node` (`access/fake.py`), `tests/fake_server.py`
  (`FakeServer` answering node_sql's SQL; `serve(docker)` puts one behind
  each fake container node), `test_cluster_engine.py`; live:
  `run_tests.py --containers -k test_the_engine_deploys_a_single_node`
  (publishes 3310, or the next free port where a server of the user's
  holds it).

- **Async sets on the engine** (phase 3, `async_set.py` with the group B
  ports `async_topology.py`, `async_switchover.py`, `async_provision.py`;
  markers and `not_ported` reasons in `operator/PORTMAP.json`):
  - Every member: `replication_config` plus `log_slave_updates=ON` (every
    binary log holds the set's history, so replicas are pointed at a new
    primary at their own position, `MASTER_DEMOTE_TO_SLAVE` where their
    binary log is not empty), GTID strict mode; with more than one member
    semi-sync `AFTER_SYNC` and `semi_sync_boot_as_replica` (every member
    boots read-only, primary side off). Going from one member to several
    or back changes only options the server takes at run time (see
    "Options at run time" below), so the primary runs on; a set left with
    one member gets semi-sync's primary side turned off.
  - Options at run time (user decision 2026-12-24 (b), branch
    `dba/semi-sync-online`): `server.option_values` reads an option file
    (server groups by option name, `-` as `_`, bare flag `ON`; every other
    group's line as itself), `server.online_options(current, wanted,
    boot_only)` gives what differs as name -> value (None: `DEFAULT`) where
    every difference is in `server.DYNAMIC_OPTIONS` (`read_only`, the five
    `rpl_semi_sync_master/slave_*` options, `sync_binlog`,
    `gtid_strict_mode`) or in the kind's `BOOT_ONLY` (skipped), else None
    (restart). `server.set_online` sends them in one client call
    (`node_sql.set_globals`). Each kind's `_online_options` reads it for a
    running member; deploy sets them in a stage "Set the changed options
    on the running server of X" BEFORE it writes the file (a deploy
    failing between finds the file still differing and sets them again),
    and restarts only where it got None. Async `BOOT_ONLY`: `read_only`,
    `rpl_semi_sync_master_enabled` (start values the engine keeps itself).
    Galera `BOOT_ONLY`: `wsrep_cluster_address`, `wsrep_new_cluster`,
    `read_only` - so a new member list is written without the rolling
    restart (to review); a member with a pending restart mark keeps it.
    The plan's reason says which of the three happens.
  - Bind (shared with Galera): `NodeAccess.listen_address()`: a VM's
    private address; `0.0.0.0` where `is_container`.
  - Server ids: `replication_config.server_ids`, kept from the option
    files, remembered in `record.server_ids` for nodes that do not answer.
  - Writer (`writer_of`): the member with `read_only` off; else the one
    the replicas replicate from once it answers (a restarted primary); else
    for a new set the one holding transactions, or the first. None (a
    `not_applied` "no writer: failover") where the primary is gone. Two
    writers, or several holding transactions with no replication, are
    refused with what to do.
  - Replication account `dba_replication@'%'` (mysql_native_password),
    its password kept on each member in `/var/lib/mysql/.dba-replication`
    (0600, root), never in a record; checked by hash against the writer's
    account (`node_sql.account_has_password`); a new one re-points the
    replicas.
  - Joining (`_join`, from `replica_problem`): a member holding
    transactions is demoted onto the writer; a fresh one replicates from an
    empty start where the writer's binary logs reach back
    (`node_sql.binary_logs_complete`), else it is seeded; `broken` (1236,
    SQL errors) is a `not_applied` asking for `rebuild`. A member that
    fails does not stop the others: the writer is armed again, then deploy
    fails naming the member.
  - Seed (`async_provision.seed`): server stopped (also a restarting one),
    data directory emptied (marker first), the member listens with `socat`
    on 4444 piping into `mbstream -x`, the donor runs `mariadb-backup
    --backup --stream=mbstream` into `socat` (both under `timeout`, socat
    `-T 600`), `--prepare --use-memory=64M`, `chown`, marker, start, and the
    seeded binary log started at the backup's GTID (`RESET MASTER`,
    `gtid_binlog_state`), so that made the primary it serves the others and
    its binary logs do not count as reaching back. A primary counts its
    binary log as applied (`configure_primary`: `gtid_slave_pos` set to
    `gtid_binlog_pos`); else `gtid_current_pos`, which mariadb-backup
    records, misses each domain whose last transaction another server
    wrote, and a seed from it would start from nothing (found live).
  - Data directory marker `/var/lib/mysql/.dba-initialized`: without it a
    directory with a running server is adopted, an empty one initialized,
    one with only install-db or unfinished-seed leftovers wiped and done
    again, anything else refused.
  - Actions (`async_set.ACTIONS`, run by `engine.act`, offered through
    `needs.NEEDS` rows with `ENGINE_ACTION` where the provisioner offers
    `node_access`): `switchover` (undone on failure before the new primary
    takes the writes), `failover` (no automatic failover; refused while a
    writer answers or the old primary answers again, unless confirmed;
    relay logs applied first; run again it finishes a half-done promotion).
    `rebuild` is the node command (`rebuild_member`: never the writer;
    donor an online replica, else the writer; `confirm` = the node).
  - Scaling: new members `join`; removed ones `leave` through
    `commands.plan_removal` / `remove_members` (`remove_member`: a replica
    stops replicating and forgets its primary), never the writer
    (`commands.may_be_writer`); `engine.plan(removed=)` only plans the sets
    without the removed nodes. `check_node_command` uses the default.
  - Tests: `tests/unit/test_container_async.py` (deploy 3, failover and
    rejoin, switchover and its undo, rebuild, seeded primary, scale,
    hooks), `test_cluster_async.py`; `FakeServer` models replication,
    accounts, binary log state and seeds. Live: `run_tests.py --containers
    -k test_the_engine_runs_an_async_set` (publishes from 3340).
- **The Galera engine** (phase 4, `lib/cluster/galera_set.py`, kind
  `galera` in `engine._kinds()` and `AVAILABLE_KINDS`; branch
  `dba/engine-galera`): every member's option file from `galera_config`
  (package provider, members' private addresses as `gcomm://`, cluster
  name `<set>-<deployment label>` (at most 12 + 16 characters), `wsrep_sst_method=mariabackup` reading the
  donor as `mysql` over the socket - no `wsrep_sst_auth`; 11.8's donor makes
  its own temporary SST user), `read_only=ON` at boot and one writer kept by
  deploy (the first member with `read_only` off, else the first member;
  kept across a rolling restart), on containers `bind_address=0.0.0.0` and
  `gcache.size=32M` (`NodeAccess.is_container`), on VMs the private
  address. Deploy, each stage safe to repeat, no monitor (user decision):
  define, write configs (a running member whose file changes in more
  than run-time and start-only options is marked `/etc/my.cnf.restart`
  first; run-time ones are set before the write), initialize; then `_form_primary`: nothing
  to do if a member is primary; refuse if a member's state is unknown or a
  running server does not answer; stop failed members (restart policy);
  survivors outside a primary component -> `pc.bootstrap` on the one with
  the highest `wsrep_last_committed` only if all survivors share the
  cluster uuid and no stopped member (grastate, else `--wsrep-recover`) is
  further on or of another uuid, else stop them and recover; nobody runs ->
  a new cluster on the first member only if no member has history
  (grastate/galera.cache, or `--wsrep-recover` on data this deploy did not
  initialize), else `RecoveryStatus.bootstrap_source` (grastate, else
  `--wsrep-recover` on all; tie -> the later node, as upstream), refusing
  different cluster uuids; every member read again right before the
  bootstrap or `pc.bootstrap`. The bootstrap writes `safe_to_bootstrap`
  and the position, starts with `wsrep_new_cluster` and puts the plain
  option file back as soon as the server answers (fails if it cannot).
  Then every other member started one at a time until SYNCED (crashed ones
  get the recovered seqno into grastate.dat first, so they join by IST);
  one outside the component restarted; rolling restart of marked members,
  readers first. 11.8 loads Galera as the `wsrep_provider` plugin and
  refuses `wsrep_provider_options` changes: `pc.bootstrap` is
  `SET GLOBAL wsrep_provider_pc_bootstrap=ON` (fallback to the options on
  servers without the plugin). The node image has `procps` (the joiner's
  SST script checks its parent with `ps`). Node-command hooks for
  `dba/node-commands`: `check_node_command` (stop/restart refused without
  a majority of designed votes or the last online member), `remove_member`
  (clean stop, >= 3 votes left), `rebuild_member` (stop, empty the data dir,
  initialize, start once with `wsrep_sst_donor`). The data directory
  marker (`server.INIT_MARKER`, from the async stream) is written again by
  `wait_synced` where a full state transfer emptied the directory, so a
  later deploy does not take the member's data for foreign. Tests:
  `test_cluster_galera_set.py` (a simulated cluster behind `FakeAccess`),
  `FakeServer` with wsrep status and a refusing `on_set`; live:
  `run_tests.py --containers -k test_the_engine_deploys_and_repairs_a_galera_set`
  (deploy, kill one -> degraded -> rejoin, stop all -> recover with rows
  kept, kill two -> no_quorum -> re-form, delete; about 2 minutes).

- **TLS** (contract 10.3, `lib/cluster/tls.py`, branch
  `dba/tls-authority`, 2026-12-24). Decisions taken alone, **to review**:
  - The authority (EC P-256, 10 years, CN `dba-<deployment id>`) is made
    by the first deploy of a set with TLS on the first database node by
    (set, group, index), when every candidate answers; a later deploy finds
    it on whichever node holds `/etc/mariadb-dba/ca/ca-key.pem` (0700/0600
    root). If none holds it and a candidate does not answer, deploy stops
    instead of making a second one.
  - A node's certificate: key made on the node (`/etc/mariadb-dba/tls/
    server-key.pem`, 0640 root:mysql), CSR read back, signed on the
    authority's node with the CSR on stdin (`openssl x509 -req`), so only
    public data travels through the engine. SAN: node name, private and
    public address, and `localhost`/`127.0.0.1` on containers (published
    port); EKU serverAuth+clientAuth (one certificate serves both sides of
    replication, Galera, the SST and the seed). One year; deploy renews
    within 30 days of expiry, and when the key, the names or the issuing
    authority changed. The plan reports `issue`/`renew` (what
    `certificate`).
  - Trusted bundle `/etc/mariadb-dba/tls/ca.pem`: the authority plus any
    unexpired old authority that still issued some member's certificate
    (lost authority node: a new authority, bundle written and reloaded on
    every member first, then the certificates re-issued; the old one drops
    out on the next deploy).
  - Reload without restart: async `FLUSH SSL`; Galera `FLUSH SSL` plus
    `wsrep_provider_socket_ssl_reload=1` (11.8 plugin variable), falling
    back to the provider option, else the rolling-restart mark.
  - Containers: `/etc/mariadb-dba` is each node's TLS volume
    `<node>-tls` (`layout.tls_volume`, `TLS_MOUNT`), beside the data
    volume and kept, listed and deleted like it (`delete_data`). The
    `-mariadb` container takes it with the node container's volumes, so no
    copy step; the authority's folder is visible there too, root-only
    (0700) while the server runs as `mysql` - the same exposure as on a VM
    (decided 2026-12-24, moved off the node container's filesystem on
    `dba/tls-keys-volume`). A node container made again (new ports) keeps
    its key, certificate and the authority: `Change.keeps_volumes` (True
    for a container replace) keeps such nodes out of the TLS plan's
    `issue`. Not in the data directory, so state transfers and backups never
    copy the keys. The node image keeps `/etc/mariadb-dba/tls` (the empty
    volume is filled from it on first mount).
  - `required`: `require_secure_transport=ON` and the replication account
    `REQUIRE SSL` (re-ensured when `ssl_type` differs); replicas use
    `MASTER_SSL_CA/CERT/KEY` with `MASTER_SSL_VERIFY_SERVER_CERT`, and a
    replica not on TLS counts as `elsewhere` (re-pointed). Galera: the
    `socket.ssl_*` options and the `[sst]` section with `encrypt=3`.
  - The record keeps only `ca_certificates` (the public bundle); the status
    writes it to `<records dir>/certificates/<id>-ca.pem` and lists
    `{"component": "mariadb", "purpose": "ca_certificate", "path": ...}`
    in `endpoints`; delete removes the file.
  - The async seed runs over socat `OPENSSL-LISTEN`/`OPENSSL` with
    `cert,key,cafile,verify=1` both ends (the donor also checks the
    receiver's address against its SAN). Without TLS a seed is refused
    unless both ends are containers (it was not refused before: added,
    tested before any stage runs).
  Live 2026-12-24: `--containers` (all 9 container tests, incl. an async
  set with `tls: required` - client verified against the endpoint's CA
  file, `ssl-mode=DISABLED` refused, replication over TLS, a third member
  seeded over TLS - and a 3-node Galera set with `tls: on`, SST encrypted)
  and `--proxmox` (the single-node async LXC test, TLS on by default).
  Open: off→required on a running Galera set should go through `on`
  (rolling restart with `socket.dynamic` false); a status read on a
  machine without the record has no CA endpoint; the authority's own
  expiry (10 years) is not handled; turning TLS off leaves the replicas'
  `MASTER_SSL_*` and the files in place; a failed `FLUSH SSL` fails an
  async deploy; existing container deployments built from an image
  without `/etc/mariadb-dba/tls` get it only once their image is rebuilt;
  a container deployment made before the TLS volume gets it at its next
  deploy (the node containers are made again with the new mount), and
  takes the lost-authority path that once.

## Files that matter

- `lib/topology/document.py`, `catalogue.py`, `validation.py`, `edits.py`,
  `options.py`, `needs.py`, `status.py`; `lib/cluster/commands.py`; `lib/policy.py`, `lib/store.py`, `lib/deployments.py`;
  `lib/server_packages.py`;
  `lib/general.py` (`quoted`, `is_int`, `as_dict`, `NotOffered`);
  `lib/provider.py`; `lib/access/base.py`, `fake.py`, `ssh.py`,
  `node_lock.py`; `lib/lock_file.py`; `lib/vm_install.py`; `lib/cluster/`
  (`node_sql.py`, `operator/PORTMAP.json`, `operator/UPSTREAM`).
- `tests/unit/test_topology.py` (file and validation),
  `tests/unit/test_status.py` (set and deployment states, the builder),
  `tests/unit/test_topology_tools.py` (edits, options, store, policy, the
  five functions; the `files` fixture is a store in the test's own folder),
  `tests/unit/test_provider.py`, `tests/unit/test_deployments.py` (the tools
  on the provider; the `cloud` fixture patches `operations.open_vendor` /
  `shared_vendor` to the fake). `tests/fake_cloud.py`: `fake_vendor(...)`, a
  real `Vendor` keeping objects in memory, supporting what each test asks;
  `FakeTask`, `shop()`, `ssh_key()`. `tests/fixtures.py` `task_ended`.
  `tests/unit/test_access.py` (the base's checks, `FakeAccess`, streaming).
  `tests/fake_ssh.py` (`FakeShell`: the shell's SSH session over a test
  folder standing in for the node, with its error codes) and
  `tests/unit/test_ssh_access.py` (SshAccess, the node lock incl. a
  two-thread race, `vm_install` on `FakeAccess`).
  `tests/unit/test_ssh_live.py`: `run_tests.py --ssh` builds a Debian 13
  image with systemd and sshd and runs a node and a jump host container on
  the local docker (labelled `dba_test_ssh=<run>`, removed with the image
  and network; a throwaway key per run); checks access as bootstrapped
  `dba`, the node lock raced by two shell processes, the jump host, and the
  install step with a real 11.8 package, its unit starting the server.
  `--proxmox` runs the same checks on one LXC the `proxmox` vendor creates
  with the stored `default` key (`run_tests.py` passes
  `DBA_TEST_PROXMOX_API_KEY` / `_ENDPOINT` from the user's store), deleted
  after; skipped without `vendor_proxmox`.
  `tests/unit/test_node_sql.py` (`FakeAccess` answering with the captured
  client output of each series under `tests/unit/node_sql/`).
  `tests/unit/test_server_packages.py` (index, install, resolve, the Linux
  functions; stub index and download, no network). The real download is
  `mcp_plugin`'s e2e `test_a_sandbox_really_runs_a_downloaded_server`
  (`run_tests.py --e2e`). `tests/unit/test_cluster_*.py`: the upstream Go
  tests as tables, plus `test_cluster_port_map.py` and
  `test_cluster_differential.py` (`--go`, marker `go`).
- `../docs/topology-manager-analysis.md`, `../docs/topology-manager-contract.md`.

## Integration branch and live tests

- `dba/topology-integration` (local, not pushed) merges the night's
  branches on main: `dba/contract-decisions`, `dba/status-review-fixes`,
  `dba/provider-gaps`, `dba/engine-port-a`, `dba/node-sql`,
  `dba/container-backend` (each rebased on main with the Proxmox VE vendor,
  each kept for its own PR). New streams (the engine on containers, Galera,
  node commands, `SshAccess`) branch from it. Its own commits: the
  `node_sql.py` entry in `operator/PORTMAP.json` (markers one function per
  line, standing alone), contract 10.1 recorded as verified;
  `dba/ssh-access` merged on 2026-12-24 (decisions a-d: servers unpacked
  to `<version>-<sha12>`, the CA key under `/etc/mariadb-dba/ca/`,
  `activating`/`deactivating` stay `unknown`, host keys stored in the
  record by the engine), then `ContainerAccess` streaming (`start`,
  `put_local_file`). On 2026-12-24 the engine branches, merged `--no-ff`:
  `dba/engine-async` (4deced35), `dba/engine-galera` (ec13dc94),
  `dba/node-commands` (7e8f518d). Resolutions (to review): the needs table
  wins - async's `options.KIND_ACTIONS`/`AVAILABLE_ACTIONS`, the
  catalogue's `"engine"` flag and `cat.engine_runs`, `engine.writers`,
  `async_set.writers`, the `leave` changes of `engine.plan` and the writer
  blocking in `_plan` are gone; `switchover`/`failover` are `NEEDS` rows
  with `ENGINE_ACTION` (scope set) routed to `_engine_action` (refusals,
  lock, policy, history scope); async's `rebuild` action became the node
  command through `rebuild_member` (now needs `confirm` = the node);
  `engine.act` lost its `node` argument. One `CONTAINER_BIND_ADDRESS`
  (`access.base`), used by Galera; Galera's `check_node_command` has the
  real signature `(action, set_name, node, nodes)`. `FakeServer.users` is
  one dict `(user, host) -> hash` for both kinds. Then the VM unit got
  `Restart=on-abnormal` (was `Restart=no`) and the engine's layout (see
  VM install step).
- Live test vendor for engine work: the user's Proxmox VE cluster first
  (free; tokens under vendor `proxmox`, projects `default` (limited, pool
  `dba`, fixed address range), `status` (read-only), `admin` (setup only);
  see the index's gotchas). Use LXC guests first: unprivileged, with
  `nesting=1`; node access logs in as root and creates the user `dba`
  first. Local containers (colima) stay the quick loop for the engine's
  own tests (`run_tests.py --containers`).

- Start script (branch `dba/galera-recover-on-start`, 2026-12-25, user
  request): the server's service command is `server.SERVICE_COMMAND`,
  `/bin/sh -c server.START_SCRIPT mariadbd /opt/mariadb/bin/mariadbd`, on
  VMs (the unit's ExecStart) and containers (the component container's
  Cmd; a container made with the old Cmd is made again at the next deploy,
  volumes kept). One line, as a unit takes it: where
  `/var/lib/mysql/grastate.dat` holds `seqno: -1` (a server that did not
  stop cleanly), it runs `"$@" --wsrep-recover --disable-log-error`, takes
  the last `Recovered position: <uuid>:<seqno>` (seqno 0 or more; a
  `,<gtid>` tail ignored) and `exec`s the server with
  `--wsrep-start-position=<uuid>:<seqno>`; otherwise, or where nothing is
  found, it `exec`s the server as it is - MariaDB's own `galera_recovery`
  approach, not a grastate edit, and not an ExecStartPre, so the same
  command serves Docker's `unless-stopped` restart. It runs as `mysql`
  (the unit's user, the container's). The engine's own starts are
  unchanged (`_prepare_join` writes the recovered seqno into grastate
  first, so the script finds no -1). The recovery's output goes into the
  script, not the server's log. Tests: `test_cluster_start_script.py`
  runs it in a local `sh` with a stand-in `mariadbd`; the container
  Galera live test kills a member's `mariadbd` with SIGSEGV from inside,
  Docker restarts it, and its log after the crash shows `Running IST` and
  no datadir clean (11.8 logs no `wsrep_start_position` line); the
  Proxmox Galera test checks the crashed VM member's journal for no
  datadir clean after `got signal 11` (passed 2026-12-25, 3m37s - so
  systemd unquotes the script as written).
  Same branch, second commit (user request): a running component whose
  definition changed is no longer force-removed at once - a Galera set's
  define stage did that for every member in one loop, stopping a running
  container set whole. `ContainerAccess._define_service` now keeps a
  running component (in the current node container's namespace) and
  writes the wanted body into its own file system,
  `container.PENDING_DEFINITION` (`/.dba-pending-definition.json`, empty
  = nothing waits, gone with the container); `service` start/restart
  makes it then (`_make_pending`: config files of `layout.CONFIG_FILES`
  carried over, stop, remove, create, start), as a VM reads its new unit
  at its next start. Defined back as it runs clears it. Made at once as
  before: a stopped/failed component, and a running one joined to a
  replaced node container (it lost its network - the TLS-volume live test
  caught this). Docker's own crash restart reuses the old container until
  the engine's next start. Nothing restarts a member for a new command by
  itself (as on VMs). Tests: `test_container_access.py` (restart, stop then
  start, defined back, replaced node running); container Galera live test
  redefines a running member, checks it runs on, restarts it and sees it
  made again, synced, with its rows.
  `test_container_access.py::test_a_cancelled_copy_leaves_nothing`
  is timing-dependent under load (the copy can finish before the cancel).

## Next steps

-1. The night run's own decisions (2026-12-23/24) were reviewed with the
   user on 2026-12-24 and stand as described in this file, except five
   changes, each its own branch off `dba/topology-integration`:
   (a) done on `dba/vm-restart` (see the VM install step; to review: the
   5 s RestartSec; a crashed Galera member's recovery before its restart
   is done on `dba/galera-recover-on-start`, see "Start script"; a `kill`
   arriving in the 5 s while systemd waits to restart a crashed server
   finds it not running and does nothing, so the server starts again).
   (b) done on `dba/semi-sync-online` (see
   "Options at run time"; to review: the option list, Galera's start-only
   options; decided 2026-12-25: a running server that does not answer SQL
   fails the member's deploy, naming the node - no restart on its own; the
   node command `restart` is the way out).
   (c) Contract 10.3: done on dba/tls-authority (see "TLS" below);
   decided 2026-12-25: `on` stays the default of a set naming no `tls`.
   (d) done on `dba/host-keys` (see SshAccess, made host keys). Open: the
   private host key is in the cloud-init user data. Checked 2026-12-25:
   neither vendor's API returns user data (hcloud-go's Server has no
   UserData; UpCloud's server details none), but the metadata service
   inside the VM does, without credentials (Hetzner
   169.254.169.254/hetzner/v1/userdata; UpCloud /metadata/v1/, on since we
   create with metadata yes), so any process on the node can read it for
   the VM's life. Options written up for the user (doc "SSH host keys for
   VMs the topology manager creates"): A accept, B block metadata for
   non-root, C TOFU, D replace the key over the first checked session
   (reusing ssh._HOST_KEY) - recommended D; the user chose D, built on
   `dba/host-key-replace`: `SshAccess.replace_exposed_host_key` (check
   script `ssh._EXPOSED_HOST_KEY`: the served ed25519 public key's base64
   in `/var/lib/cloud/instance/user-data.txt` -> `exposed`; then
   `_HOST_KEY` with a new pair, private key on stdin; `on_host_key_made`
   only after, then `host_key` = the new fingerprint), run by
   `NodeProvider.prepare` as the stage "Replace the host key <node> got in
   its user data" after the wait for node access (database members only,
   as the install step); `provider.access` now hands `login.made` to every
   node, not only bootstrap vendors (outside a deploy `made` is None, so
   status calls never replace). Failure between install and keep leaves a
   node serving a key nobody holds: `forget_host_keys` recovers it (same
   window as the bootstrap's). Live 2026-12-25: the Proxmox VM tests
   pass (the stage answers `own`); `test_vm_live.py::test_a_hetzner_node_replaces_the_host_key_its_user_data_holds`
   (marked `deploy`, a cx23 in fsn1 for minutes; `run_tests.py --deploy`
   exports `DBA_TEST_HETZNER_API_KEY` from the stored key; pass
   `DBA_TEST_SSH_SOURCE=<ip>/32` where a firewall app blocks the test's own
   lookup) passed: the stage succeeds, `nobody` on the node reads the user
   data from 169.254.169.254 without credentials (confirming the exposure),
   the node serves the file's key and not the user data's, a second deploy
   leaves it. UpCloud not run live. Little Snitch on the user's Mac holds
   a first connection to a new VM's address until allowed - a deploy that
   seems to hang at the wait for node access may be waiting on that. A Proxmox node first reached while planning (a deploy that
   failed between create and prepare) gets its admin user then, keeps its
   own key by TOFU and never a made one. 2026-12-25: the user wants more
   information before deciding (accept and document, TOFU on those
   vendors, or a fresh key put in place over the first checked session). Restarting sshd assumes systemd
   units `ssh` or `sshd`. UpCloud's user data size limit is not declared
   (ours stays under 4 KiB). (e) done on
   `dba/deployment-uuid` (see `deploy` under the five tools). To review:
   a file from before the ids gets its id at its next edit, or its deploy
   writes one first thing; a stale record of another id at the same path
   is ignored; `label_conflicts` costs two vendor listings per plan;
   `wsrep_cluster_name` length (28 at most) not checked against a Galera
   limit.
0. Done (branch `dba/engine-vm`): host keys in the record and the node
   lock in `_run_locked` (see SshAccess and the node lock above).
1. The engine on containers (phases 3 and 4): single node, async
   replication (`dba/engine-async`), Galera (`dba/engine-galera`) and the
   node commands (`dba/node-commands`) are built. Open: concurrent
   deployments racing for the same host ports between plan and start; a
   node container replaced for new ports loses the namespace its components
   joined; the seed's listener is unauthenticated only where TLS is
   `off` (containers only); a legacy data directory without the marker and
   with user tables in `ibdata1` would be wiped as an unfinished init; the
   TLS stdin path and Windows named pipes; the preflight memory figures.
2. `--proxmox` ran green on 2026-12-24 (one LXC on pve3, bootstrap of
   `dba`, node lock raced by two processes, install step with the 11.8
   package and its unit; deleted after). This Mac reaches the cluster only
   through a VPN (`utun9`) that routes the Proxmox hosts but not new guest
   addresses: run it with `DBA_TEST_PROXMOX_JUMP=root@192.168.10.201` (pve1
   as jump host, `~/.ssh/id_rsa`); the engine's live tests take it as the
   target's `jump_host`. Never touch
   CTs 9101-9103 or templates 210/1212.
3. The live checks of the provider above (UpCloud, Hetzner).
3. (b) Node commands next: `start`/`stop`/`restart` of a set and the
   deployment (rolling, with switchover), which flip their `scopes` in
   `needs.NEEDS`. Open: a host policy that asks on `change` asks twice per
   deploy (change first, then the plan's class).
4. The engine on VMs: built on `dba/engine-vm` (2026-12-24, to review),
   (a)-(e) done: `node_access` where the design has SSH keys (every engine
   row of `NEEDS` now on VM vendors too), `SshAccess.define_service`
   through `vm_install`, `ensure_server` in `NodeProvider.prepare`, the
   target setting `jump_host` (`[user@]host[:port]`, `FORMAT_SSH_HOST`,
   cloud and `proxmox`, may change while deployed; the jump user defaults
   to the node login user, same key), host keys kept, the node lock. Live
   on Proxmox through pve1 (`--proxmox`, `test_vm_live.py`): a single
   async LXC (deploy ok, stop/start, redeploy skips the install, delete)
   in ~2 min, and a Galera set across pve1-3 (ok, kill db-2 -> degraded and
   still degraded 15 s later, deploy rejoins -> ok, db-3 crashed with
   SIGSEGV over SSH -> systemd starts it again -> ok, delete) in ~5 min
   (2026-12-24, `dba/vm-restart`). Open: a delete taking the
   lock on a node it deletes while a first deploy elsewhere would use the
   store; a set given as a series can install a newer release on a new
   member than the others run (resolve once per set); a by-id call on a
   machine without the record trusts on first use every time (with the
   record, made keys are checked through its copy); HostKeyChanged
   during a status read shows as unknown, not as a finding; management and
   proxy nodes get no install or wait step yet; forgetting a key is not
   named in the confirmation's subject.
   Move the REST Daemon's download next to it in phase 6.
   From a manual Galera install in Proxmox containers (13.2.1 CI package):
   the package's `mariadbd` sends no systemd notification, so our unit needs
   `Type=exec`, not `notify`; the recovery before a start is the start
   script's (see "Start script"); Debian's container template has no
   `sudo` (the SSH bootstrap installs it).
5. Done for async sets: `node_sql.read_member` / `set_reading` fill
   `status.build`'s `readings`, the failover candidate count comes from
   `cluster/async_failover.py`. Server ids (decided 2026-12-23: the
   engine numbers a set's members; MariaDB has no UUID server id, only the
   read-only `server_uid` hash): `replication_config.server_ids(members,
   existing)` keeps every id a member holds and gives new members the
   lowest free one; the engine passes the ids read from the nodes plus
   those remembered for nodes that did not answer, so it must remember
   them (record or labels).
6. Engine defaults decided 2026-12-23: a node binds to its private address
   (refined: on containers `0.0.0.0` of the node's own namespace), not
   upstream's `bind_address=*`; async sets default to semi-sync with `AFTER_SYNC` and
   `semi_sync_boot_as_replica=True` (the port keeps upstream's False as the
   function default, so the engine passes True); no automatic failover,
   switchover and failover are actions only. To be discussed with the user:
   the licence questions (the operator's MIT notice in the shell's
   third-party notices).
7. Verified in phase 4 (live, 11.8 containers): a `mariabackup` state
   transfer without `wsrep_sst_auth` (the donor makes its own temporary
   user). Still to verify: `wsrep_slave_threads` still the name on 11.8/12.3/13.x;
   node certificates with both serverAuth and clientAuth (one certificate
   serves both sides of the state transfer); `SST_PRIVILEGES` in a full
   state transfer under that account (only checked with `mariadb-backup
   --galera-info`); the SST account is `'user'@'localhost'` and
   `wsrep_sst_auth` reads back as `********`.
8. Open points: contract section 12. The three decisions of section 10
   (engine SQL through the node's client with `--xml`, the node lock, TLS
   with a deployment-internal authority whose key stays on the nodes) were
   agreed on 2026-12-23; build against them.
9. Planned: an optional performance run (sysbench OLTP) offered after a
   successful deployment, results kept in the operation history
   (analysis section 11, phase 5).
10. Proxmox VE private layout (analysis 7.1), with the management node
   (phase 6c): an SDN VXLAN VNet set up once with the admin token, the
   Workbench LXC template, the management node as NAT gateway and jump
   host; first a live check that an unprivileged container can forward and
   masquerade (risk 36). Open for review: an opt-in letting that node hold
   the limited token (risk 38).
11. Run engine work live on the Proxmox VE cluster first (see the index's
   gotchas): it costs nothing, unlike Hetzner and UpCloud.
11. Galera, open (decided provisionally on 2026-12-24, for review):
   right after members are killed the survivor may stay primary for
   `evs.inactive_timeout` (15 s): a deploy then tries joins that fail, and
   the next deploy repairs; one unreachable node blocks every repair (the
   survey raises); redefining a member's service (new image) force-removes
   every running member at once - should move into the rolling restart;
   async sets still bind the private address on containers too (Galera
   binds 0.0.0.0); the `recover` action with a forced `from`; garbd;
   VMs (`run_offline` is containers-only, so recovery there needs
   `SshAccess`'s equivalent); `rebuild_member` not yet run live. (The
   other members' cluster address is now rewritten at once without a
   restart, `dba/semi-sync-online`.)
