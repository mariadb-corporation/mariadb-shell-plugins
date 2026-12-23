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
  policy class, kinds, options) is the action table of
  `dba.change_deployment`; `COMMON_OPTIONS` adds `break_lock`.
  `AVAILABLE_ACTIONS` is empty, so every action is refused through
  `offered_actions` with the message a target that cannot do it will give.
  `options()` is `dba.get_topology`'s `detail: "options"`; fields have the
  `dba.get_vendor_object_settings_info` shape (key, position, defaults).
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
    `ENGINE_SET_SUMMARY`), `history`. Reads use `operations.shared_vendor`.
    Logs, the list at a vendor and every other target stay `NotOffered`.
  - `deploy` (the only action offered: `options.PROVISIONER_ACTIONS`): plan,
    refuse `blocked`, policy again with `billed`, `_remember` the record,
    then `_run_locked` -> a task that plans again under the lock (refuses if
    the changes differ), applies, writes `design_revision` to the record and
    the file's `deployments` entry (only after success: the entry needs a
    revision). A first deploy takes its id from `provider.labelled_deployment`
    (objects carrying the target's labels, e.g. kept volumes), else a new
    `dp-<hex>`.
  - `delete_deployment`: confirmations, policy (an agent is asked), then a
    task: `destroy` (returns the kept volumes), and `finish` removes the
    file entry (only if it names this id) and the record after the history.
  - `_run_locked`: lock, history record (`running` -> `succeeded`/`failed`/
    `cancelled`, `lock_taken_over` when it broke one), a renewal thread
    (`_renewing`, once a minute), lock released in `finally`; the task kind
    is `<action>_deployment`, claimed on `("deployments", id)`.
- **Status builder** (`lib/topology/status.py`, contract 6.1): pure, no
  vendor or node; the provisioner's caller and the engine both hand it what
  they read. `build(..., nodes, group_counts, sets, readings)`: readings are
  `{"sets": {name: {version, members, failover_candidates}}, "components":
  {instance id: state}, "endpoints", "findings"}`; a set or component without
  a reading is `unknown`. It trusts its readers (they map what they read to
  the contract's words; `NodeAccess` already checks component states).
  `set_state(kind, members, failover_candidates)`: Galera votes are the
  members in the primary view whatever their state (a donor or joiner is in
  the primary component), arbiters included; writes need an `online`
  database member in it; `ok` needs every member online. Async: writer
  online; tolerates = `failover_candidates`, `unknown` without it.
  `deployment_state`: changing > down > degraded (findings, a node not
  ready, a set partial/no_tolerance, a component stopped/failed/missing) >
  unknown (anything unknown, or nothing read) > ok. Per set `actions` is
  `options.offered_actions(kind, vendor)`, the same `change_deployment`
  refuses with. `not_deployed` shares the answer skeleton `_answer`.
- **Lock** (`Store.get/take/update/release_lock`, contract 10.2): the file
  store keeps `locks/<id>.lock` next to its records, `token`-owned, 15
  minutes, `break_lock` takes it over. It locks this machine only, also
  between shell processes: `_create_exclusively` writes the lock aside and
  hard-links it into place (never seen half written), and an expired or
  broken lock is `os.rename`d aside and replaced only if the moved file is
  the one that was read. `FileStore` writes are serialised in-process
  (`_guard`). The node lock (10.2: `put_file(exclusive=True)`, takeover by
  renaming aside with `mv -T`) comes with `SshAccess`.
- **Node access** (`lib/access/`, contract 9.1): `base.NodeAccess`'s public
  methods check their arguments for every implementation (argv a list of
  strings, absolute paths, owner `user[:group]` by name or number, bytes,
  positive timeouts, a status in `COMPONENT_STATES`) and call `_run`,
  `_put_file`, ...; what is not in `capabilities` raises `NotOffered`.
  `Result` (a failed command is a result), `NodeUnreachable`, `NodeTimeout`,
  `FileExists`. `fake.FakeAccess`: `expect(...)` scripts calls in order
  (only the named arguments compared, values or predicates; answers as
  `Result`, exit code, stdout, or a callable), `stub(...)` standing answers
  for polling, `assert_done()` also reports unexpected calls the code under
  test swallowed; one `FakeAccess` per node. `NodeProvider.access` refuses
  until `SshAccess`.
- **Provisioner** (`lib/provider.py`, contract 9.2): one `NodeProvider`
  over the vendor contract; capabilities (`firewalls`, `host_spreading`,
  `volumes`, `ssh_key_store`) are read from the types a vendor creates and
  its VM settings, and what a vendor lacks goes into `Plan.not_applied`.
  - Objects are found again only by the `dba_deployment` label; names are
    `<topology>-<target>[-<group>-<i>[-data]]`. Names must end in a letter
    or digit (validation's `_NAME`), since they become label values.
  - `plan` diffs wanted against labelled objects: new size = `replace`
    (data volume kept), volume grows only, firewall rules `update`, new
    design revision = `relabel` (not billed), lowest free indexes for new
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
    asked; `access` raises `NotOffered` until node access exists.
  - Known gaps: a VM's own `firewall_rules` (UpCloud) are set at create and
    never compared or updated, so new `ssh_sources` do not reach UpCloud
    nodes (a server that cannot get its rules at create is deleted again, so
    none runs without them); Hetzner allows at most 10 servers
    in a spread placement group and the provider puts all spread nodes into
    one.
  - A data volume reaches the node raw (unformatted) and its device name
    is not stable: on Hetzner a volume taken again came back as `/dev/sda`,
    the boot disk as `/dev/sdb`. The engine finds it by id (Hetzner
    `/dev/disk/by-id/scsi-0HC_Volume_<volume id>`, UpCloud the storage's
    serial under `/dev/disk/by-id/`), never by name.
  - Lock gaps: two first deploys of one target racing before either has a
    record get different ids and different locks; a renewal
    (`update_lock`) reads, checks its token and writes, so a takeover
    between the two is overwritten.
- **Server packages** (`lib/server_packages.py`, contract section 11 item
  8): the downloader and its index (`lib/sandbox_server_versions.json`,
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

## Files that matter

- `lib/topology/document.py`, `catalogue.py`, `validation.py`, `edits.py`,
  `options.py`, `status.py`; `lib/policy.py`, `lib/store.py`, `lib/deployments.py`;
  `lib/server_packages.py`;
  `lib/general.py` (`quoted`, `is_int`, `as_dict`, `NotOffered`);
  `lib/provider.py`; `lib/access/base.py`, `fake.py`;
  `lib/cluster/node_sql.py`.
- `tests/unit/test_topology.py` (file and validation),
  `tests/unit/test_status.py` (set and deployment states, the builder),
  `tests/unit/test_topology_tools.py` (edits, options, store, policy, the
  five functions; the `files` fixture is a store in the test's own folder),
  `tests/unit/test_provider.py`, `tests/unit/test_deployments.py` (the tools
  on the provider; the `cloud` fixture patches `operations.open_vendor` /
  `shared_vendor` to the fake). `tests/fake_cloud.py`: `fake_vendor(...)`, a
  real `Vendor` keeping objects in memory, supporting what each test asks;
  `FakeTask`, `shop()`, `ssh_key()`. `tests/fixtures.py` `task_ended`.
  `tests/unit/test_access.py` (the base's checks, `FakeAccess`).
  `tests/unit/test_node_sql.py` (`FakeAccess` answering with the captured
  client output of each series under `tests/unit/node_sql/`).
  `tests/unit/test_server_packages.py` (index, install, resolve, the Linux
  functions; stub index and download, no network). The real download is
  `mcp_plugin`'s e2e `test_a_sandbox_really_runs_a_downloaded_server`
  (`run_tests.py --e2e`).
- `../docs/topology-manager-analysis.md`, `../docs/topology-manager-contract.md`.

## Next steps

1. `SshAccess` once libssh remote commands and SFTP (with create-exclusive)
   are in `mariadb-shell`; then the node lock of contract 10.2. A helper
   mapping node names to `FakeAccess` comes with the first engine test.
2. The provider's and the lock's known gaps above. When the engine lands,
   one table of what each action and detail needs (provisioner or engine)
   in place of `AVAILABLE_ACTIONS`, `PROVISIONER_ACTIONS` and
   `_require_provisioned`.
3. With the engine: install a set's server from `fetch_package` (the
   node's architecture follows from its size), and move the REST Daemon's
   download next to it in phase 6.
   From a manual Galera install in Proxmox containers (13.2.1 CI package):
   the package's `mariadbd` sends no systemd notification, so our unit needs
   `Type=exec`, not `notify`; the unit must run `--wsrep-recover` before a
   start, or a node restarted after a crash takes a full state transfer
   instead of an incremental one; Debian's container template has no `sudo`
   (use `runuser`).
4. With the engine: `node_sql.read_member` / `set_reading` fill
   `status.build`'s `readings`, the failover candidate count comes from
   `cluster/async_failover.py` (branch `dba/engine-port-a`, using
   `ReplicaStatus.gtid_io_pos`, `gtid_current_pos` and
   `gtid_positions()["domain_id"]`), and `ENGINE_SET_SUMMARY` goes.
5. Merging with `dba/engine-port-a`: both add the same
   `lib/cluster/__init__.py`; `node_sql.py` needs its entry in that
   branch's `operator/PORTMAP.json` (written with `json.dumps(indent=2,
   sort_keys=True)`; `test_cluster_port_map.py` checks the markers):
   `pkg/sql/sql.go`, `pkg/sql/error.go` and `reconcileReplUserSql` of
   `pkg/controller/replication/user_sql.go`; left out on purpose: the
   DSN/TLS/connect code, database create/drop, the MaxScale config, FLUSH
   TABLES WITH READ LOCK (released when the one-shot client exits),
   `IsReplicationPrimaryReplica` (multi-cluster). `as_bool` (the operator's
   `parseBool`) now comes from `settings_fields`.
6. To verify in phase 4: `SST_PRIVILEGES` in a full state transfer under
   that account (only checked with `mariadb-backup --galera-info`); the
   SST account is `'user'@'localhost'` and `wsrep_sst_auth` reads back as
   `********`.
7. Open points: contract section 12. The three proposals of section 10
   (engine SQL through the node's client with `--xml`, the lock, TLS) were
   agreed on 2026-12-23 (branch `dba/contract-decisions` records it).
8. Planned: an optional performance run (sysbench OLTP) offered after a
   successful deployment, results kept in the operation history
   (analysis section 11, phase 5).
9. Proxmox VE private layout (analysis 7.1), with the management node
   (phase 6c): an SDN VXLAN VNet set up once with the admin token, the
   Workbench LXC template, the management node as NAT gateway and jump
   host; first a live check that an unprivileged container can forward and
   masquerade (risk 36). Open for review: an opt-in letting that node hold
   the limited token (risk 38).
10. Run engine work live on the Proxmox VE cluster first (see the index's
   gotchas): it costs nothing, unlike Hetzner and UpCloud.
