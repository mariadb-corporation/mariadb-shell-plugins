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
    `doc_lib.is_deployed`). Deployment ids (decision (e)): `edit_topology` (every action) runs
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
  nothing. **Made host keys** (decision (d)): `access/host_keys.py` (`new_pair()` ed25519 via `cryptography`,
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
  delete strips the entry to the id. On Hetzner and UpCloud the made key
  travels in cloud-init user data, which the VM's metadata service serves
  to any local process without credentials (Hetzner
  `169.254.169.254/hetzner/v1/userdata`, UpCloud `/metadata/v1/`, on as we
  create with metadata) - the vendors' APIs do not return it. So the
  first checked session replaces it: `NodeProvider.prepare`'s stage
  "Replace the host key <node> got in its user data" (after the wait for
  node access, database members only) calls
  `SshAccess.replace_exposed_host_key`: `_EXPOSED_HOST_KEY` answers
  `exposed` where the served ed25519 public key is in
  `/var/lib/cloud/instance/user-data.txt`, then `_HOST_KEY` installs a new
  pair (private key on stdin), `on_host_key_made` keeps it, `host_key`
  becomes its fingerprint. Proxmox nodes answer `own`. `provider.access`
  hands `login.made` to every node; outside a deploy it is None, so status
  calls never replace. A failure between install and keep leaves a node
  serving a key nobody holds: `forget_host_keys` recovers it (the
  bootstrap's window too). Restarting sshd assumes the systemd unit `ssh`
  or `sshd`. The private key is never stored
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
  user decision 2026-12-24 (a): a crashed server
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
    asked; `access` answers `SshAccess` (see above).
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
- **The engine** (`lib/cluster/`: the mariadb-operator port, the container
  backend, node SQL, the engine for single, async and Galera sets, TLS):
  see [topology-engine.md](topology-engine.md).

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

## Live tests

- `SshAccess` needs the shell's `mysqlsh.open_ssh_session` (mariadb-shell
  PR #256); without it VM deploys fail, the unit tests use a fake session.
- `test_vm_live.py::test_a_hetzner_node_replaces_the_host_key_its_user_data_holds`
  (marker `deploy`, billed: one cx23 in fsn1 for minutes; `run_tests.py
  --deploy` exports `DBA_TEST_HETZNER_API_KEY` from the stored key of
  project `default`): checks that a process without root reads the user
  data from the metadata service, that the node then serves only the
  file's key, and that a second deploy leaves it. It looks up this
  machine's public address for `ssh_sources`; pass
  `DBA_TEST_SSH_SOURCE=<ip>/32` where a firewall app blocks the lookup.
  A first connection to a new VM's address that a firewall app holds for
  approval looks like a hang at the wait for node access.
- Live test vendor for engine work: the user's Proxmox VE cluster first
  (free; tokens under vendor `proxmox`, projects `default` (limited, pool
  `dba`, fixed address range), `status` (read-only), `admin` (setup only);
  see the index's gotchas). Use LXC guests first: unprivileged, with
  `nesting=1`; node access logs in as root and creates the user `dba`
  first. Local containers (colima) stay the quick loop for the engine's
  own tests (`run_tests.py --containers`).

- Start script: the server's service command is `server.SERVICE_COMMAND`,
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
  datadir clean after `got signal 11` (so systemd unquotes the script as
  written).
  A running component whose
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

-1. Open review points of the engine's decisions (the decisions stand as
   described in this file and in [topology-engine.md](topology-engine.md)):
   the VM unit's 5 s `RestartSec` (a `kill` arriving while systemd waits
   finds the server not running and does nothing, so it starts again);
   the list of options set at run time, and Galera's start-only options;
   a running server that does not answer SQL fails its member's deploy,
   naming the node (no restart on its own; the node command `restart` is
   the way out); `on` is the TLS default of a set naming none. Deployment
   ids: a file from before the ids gets its id at its next edit, or its
   deploy writes one first thing; a stale record of another id at the same
   path is ignored; `label_conflicts` costs two vendor listings per plan;
   `wsrep_cluster_name` length (28 at most) not checked against a Galera
   limit. Host keys: a Proxmox node first reached while planning (a deploy
   that failed between create and prepare) gets its admin user then and
   keeps its own key by TOFU, never a made one; UpCloud's user data size
   limit is not declared (ours stays under 4 KiB); the replacement of an
   exposed key not yet run live on UpCloud.
1. The engine on containers (phases 3 and 4): single node, async
   replication, Galera and the node commands are built. Open: concurrent
   deployments racing for the same host ports between plan and start; a
   node container replaced for new ports loses the namespace its components
   joined; the seed's listener is unauthenticated only where TLS is
   `off` (containers only); a legacy data directory without the marker and
   with user tables in `ibdata1` would be wiped as an unfinished init; the
   TLS stdin path and Windows named pipes; the preflight memory figures.
2. `--proxmox` live tests: where this machine reaches the Proxmox hosts
   but not new guest addresses, run them with
   `DBA_TEST_PROXMOX_JUMP=root@<a Proxmox host>` (the engine's live tests
   take it as the target's `jump_host`). The cluster also holds the user's own
   guests and templates: tests touch only guests of their own topology.
3. The live checks of the provider above on UpCloud.
3b. Node commands next: `start`/`stop`/`restart` of a set and the
   deployment (rolling, with switchover), which flip their `scopes` in
   `needs.NEEDS`. Open: a host policy that asks on `change` asks twice per
   deploy (change first, then the plan's class).
4. The engine on VMs: `node_access` where the design has SSH keys (every engine
   row of `NEEDS` now on VM vendors too), `SshAccess.define_service`
   through `vm_install`, `ensure_server` in `NodeProvider.prepare`, the
   target setting `jump_host` (`[user@]host[:port]`, `FORMAT_SSH_HOST`,
   cloud and `proxmox`, may change while deployed; the jump user defaults
   to the node login user, same key), host keys kept, the node lock. Live
   on Proxmox through pve1 (`--proxmox`, `test_vm_live.py`): a single
   async LXC (deploy ok, stop/start, redeploy skips the install, delete)
   in ~2 min, and a Galera set across pve1-3 (ok, kill db-2 -> degraded and
   still degraded 15 s later, deploy rejoins -> ok, db-3 crashed with
   SIGSEGV over SSH -> systemd starts it again -> ok, delete) in ~5 min.
   Open: a delete taking the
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
6. Engine defaults: a node binds to its private address
   (refined: on containers `0.0.0.0` of the node's own namespace), not
   upstream's `bind_address=*`; async sets default to semi-sync with `AFTER_SYNC` and
   `semi_sync_boot_as_replica=True` (the port keeps upstream's False as the
   function default, so the engine passes True); no automatic failover,
   switchover and failover are actions only. Licence: the operator's MIT notice is in the shell's LICENSE and every
   copy of it (#243, #244), and the ported files keep their upstream
   notice. The bugs the differential test found in the operator are not
   reported upstream.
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
12. Galera, open (decided provisionally on 2026-12-24, for review):
   right after members are killed the survivor may stay primary for
   `evs.inactive_timeout` (15 s): a deploy then tries joins that fail, and
   the next deploy repairs; one unreachable node blocks every repair (the
   survey raises); a running member whose service changed is made again only
   at its next start (no rolling restart for it yet);
   async sets still bind the private address on containers too (Galera
   binds 0.0.0.0); the `recover` action with a forced `from`; garbd;
   VMs (`run_offline` is containers-only, so recovery there needs
   `SshAccess`'s equivalent); `rebuild_member` not yet run live. (The
   other members' cluster address is now rewritten at once without a
   restart.)
