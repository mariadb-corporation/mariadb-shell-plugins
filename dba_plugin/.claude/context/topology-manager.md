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
  the four tools, status, actions, interfaces, open decisions). Section 11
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
    `AVAILABLE_COMPONENTS` gate what the engine can deploy yet.
    `installs_packages(vendor)`: the target's nodes are VMs that programs are
    installed on from packages.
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
  `dba.run_action`; `action_options(name)` adds
  `COMMON_OPTIONS` (`break_lock`), not for `delete` (`breaks_lock: False`).
  `options()` is `dba.get_topology`'s `detail: "options"`; fields have the
  `dba.get_vendor_info` `settings` shape (key, position, defaults);
  each action has `class`, `available` (offered for a set of some kind
  somewhere) and `available_scopes`.
- **What each action and detail needs** (`lib/topology/needs.py`): one
  table `NEEDS`, keyed `(ACTION|DETAIL, name)`, rows `Need(target, engine, policy, scopes, file,
  confirm, deployed)`: `target` = `PROVISION` (not a managed service) plus
  provisioner capabilities (`node_access`, ...), `engine` = None,
  `ENGINE_KIND` (a module for the set's kind), `ENGINE_ACTION` (the action
  is in the kind module's `ACTIONS`: `switchover`, `failover`, and for
  Galera `recover`, run by
  `deployments._engine_action` -> `engine.act`) or a hook name, `policy` the
  class, `scopes` those this version carries out (none = not built),
  `confirm` = `CONFIRM_NODE` or `CONFIRM_DEPLOYMENT` (`delete`). `needs.refusal(name, what, vendor=, kind=,
  capabilities=, scope=)` judges only what is given, in this order:
  vendor (managed -> "not supported by this target"), not built, missing
  capability (`COMING` = node_access -> "not available yet", else not
  supported), scope, engine for the kind (not yet). `options.offered_actions
  (kind, vendor, capabilities, file)`, the status's per-set `actions`
  (`status.build(capabilities=)`), `deployments._refuse` (both tools) read it; messages: "`<action>` is not offered for `<name>`: it is
  not available in this version yet: ... Offered: ...".
- **Policy** (`lib/policy.py`): action classes read/operate/change/
  provision/destroy live here. `check_call(policy, caller, tool, class,
  action, labels=, billed=, subject=, ask=)` (a person and `DefaultPolicy`
  without them) -> `enforce(policy, PolicyRequest, ask)`;
  `Decision(outcome, message, billed)`. `PolicyRequest.billed` may be a
  function, read only through the cached `is_billed` (it may ask the
  vendor); `subject` names the call in messages. A deploy checks twice
  (`change` before planning, then the plan's class, with other labels):
  `run_action` wraps `ask` in `AskOnce`, whose `confirm` asks about
  an action class once per call (keyed by the class alone, so a question
  worded otherwise is not put again). `DefaultPolicy(allow_billed)`:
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
- **The four tools** (`lib/deployments.py`, shell functions in
  `functions.py`: `dba.get.topology`, `dba.edit.topology`,
  `dba.get.deployment`, `dba.run.action`, MCP wrappers in
  `mcp_plugin/lib/dba_functions.py` `_register_topology_tools`): every
  function takes `caller`, `policy` and `store` (defaults: a person, the
  default policy, the machine's file store), and `ask` where the policy can
  ask. `get_topology` / `edit_topology` are complete (`create`, `edit`
  against `base_hash`, `set` keeping the file's deployment records and
  refusing what the edits refuse while deployed, `dry_run`,
  `changed_targets`). A target's record is this machine's, else the one in
  the file's `deployments`. `get_deployment` and `run_action` also take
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
    the target; the `delete` action removes it.
  - `delete` (`_delete`, an action of `run_action`; its confirmations but
    `confirm` are options): confirmations, policy (an agent is asked), then a
    task: `destroy` (returns the kept volumes), and `finish` strips the
    file entry to `{deployment_id}` (only if it names this id; a non-UUID
    id's entry goes) - the next deploy finds kept volumes by it - and
    removes the record after the history.
  - `_run_locked`: lock, history record (`running` -> `succeeded`/`failed`/
    `cancelled`, `lock_taken_over` when it broke one), a renewal thread
    (`_renewing`, once a minute), lock released in `finally`; the task kind
    is `<action>_deployment`, claimed on `("deployments", id)`.
- **Operations** (node commands, set and deployment commands, the status
  builder, the lock): see [topology-operations.md](topology-operations.md).
- **Nodes** (node access, `SshAccess` and host keys, the VM install step,
  the provisioner, the server packages): see
  [topology-nodes.md](topology-nodes.md).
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
  four functions; the `files` fixture is a store in the test's own folder),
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

See [topology-live-tests.md](topology-live-tests.md).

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
   limit. Host keys: a machine without the record trusts on first use
   again after any redeploy elsewhere (keys tied to the file's revision); a Proxmox node first reached while planning (a deploy
   that failed between create and prepare) gets its admin user then and
   keeps its own key by TOFU, never a made one; UpCloud's user data size
   limit is not declared (ours stays under 4 KiB); the replacement of an
   exposed key not yet run live on UpCloud.
1. The engine on containers (phases 3 and 4): single node, async
   replication, Galera and the node commands are built. Open: the seed's listener is unauthenticated only where TLS is
   `off` (containers only); the TLS stdin path and Windows named pipes;
   the preflight memory figures; an arbitrator node container made before
   it got a TLS volume gets it only when replaced.
2. `--proxmox` live tests: where this machine reaches the Proxmox hosts
   but not new guest addresses, run them with
   `DBA_TEST_PROXMOX_JUMP=root@<a Proxmox host>` (the engine's live tests
   take it as the target's `jump_host`). The cluster also holds the user's own
   guests and templates: tests touch only guests of their own topology.
3. The live checks of the provider above on UpCloud.
3b. `_engine_action` could share
   `_locked_command` once its order (own vendor first) is aligned. On an authority
   change, a running garbd trusts the new authority only after its
   restart, which comes after the members' new certificates: its vote can
   drop out until the arbitrator step of the same deploy restarts it.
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
   store; a set of mixed architectures gets the release chosen on one
   member's, which the other may not have published; the release is
   chosen in `prepare`, so the plan does not show it; management and
   proxy nodes get the wait and the host key replacement but no install
   of their components yet.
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
8b. Upgrade action, open: across series (after a live check of
   `mariadb-upgrade` in a Galera set running mixed versions, and whether
   its system-table changes replicate by Galera); the VM live test (with
   the shell's SSH session support); `VmServerInstall.outdated` for a
   package republished under the same version; staging members in
   parallel; one release rule for both provisioners (VM `set_release`,
   containers `_release`).
9. Benchmark, backup and restore actions, open: the client on VMs (with
   the management node of phase 6); comparing benchmark runs across targets
   in a UI (the history holds the figures); a restore's `replace` question
   names schemas holding tables only, not the views and routines of dump
   schemas without tables; a failed load leaves what it loaded so far,
   unsaid in the error; a menu entry for S3 targets
   in `mcp setup`'s interactive menu; scheduled backups. The live Galera
   backup and restore test passes (x64) with a shell built from main
   (`DBA_TEST_SHELL_VERSION`); users need a shell release with
   mariadb-shell#258.
10. Proxmox VE private layout (analysis 7.1; how it works:
   `topology-nodes.md`, "Private network"): built, with the management
   node as gateway, jump host and package server, closed to the internet by default. The `workbench` component makes it from the Workbench's
   LXC template ([topology-workbench.md](topology-workbench.md)) and has it drive the deployment for the
   design's `managers`. Left: trying a template's download once a release holds one, the Workbench on Hetzner and
   UpCloud (installed on their plain Debian 13: Hetzner takes no new apps, and a snapshot stays in its project),
   upgrades from that node (it holds the deployment's packages, but not the project file's right to deploy),
   the node's history beside that of the user's machine, reading the project file from the node, and
   an opt-in letting that node hold the limited token (risk 38, open for
   review).
11. Run engine work live on the Proxmox VE cluster first (see the index's
   gotchas): it costs nothing, unlike Hetzner and UpCloud.
12. Galera, open: garbd is installed from the package repository, but its
   package is not published yet (built in `mariadb-shell-topology-components`,
   analysis 16.2): once it is, `publishers` can fetch it. Also its upgrade
   and its placement for several sets (see "garbd has a package of its own"
   in [topology-galera.md](topology-galera.md)). A recovery on VMs (`SshAccess.run_offline` runs
   `--wsrep-recover` once the unit is stopped) is not yet run live on
   Proxmox, nor are the waits for a stale view and the repairs without a
   member that does not answer.
13. Start at boot, not checked live: sets of several members on Hetzner, whose
   private address comes late (`topology-nodes.md`, "Start at boot"). A
   replica whose first connection fails waits for its `MASTER_CONNECT_RETRY`
   (60 s); a Galera member should find its cluster within its default wait of
   about 30 s.
14. A node command `start` on a stopped Galera member whose option file a
   cut-off bootstrap left with `wsrep_new_cluster` still bootstraps once;
   the file is put back after it (`galera_set.node_started`).
15. Monitoring, open (what is built: `topology-monitoring.md`):
   HTTPS and a login for Grafana on VMs without the Workbench, alerts, more collectors. On VMs also:
   passing the programs' packages on from the management node where there is
   no private network (each VM then gets its own copy from the user's
   machine, which is slow over a VPN), removing a program's old version folder after a deploy moved to a
   new one, and fewer SSH calls per status and plan (one `systemctl show`
   for all units).
16. Operating system updates on VMs, agreed: first a daily install of Debian's security updates without
   restarts - one node first, the others if it stays healthy - and a status that names nodes that are behind or
   need a restart; then the action `update_os`, which restarts or reboots one node at a time (replicas, a
   switchover, the old primary; Galera one member at a time; stopping at one that does not come back), and an
   optional weekly window the management node runs it in. Installing never restarts MariaDB, which is not a
   Debian package here; a `glibc` fix needs its restart, a kernel fix a reboot (not in LXC), and OpenSSL comes
   with the server's own package. Cloud images may name a mirror of the vendor, which `lib/debian.py` leaves alone.
