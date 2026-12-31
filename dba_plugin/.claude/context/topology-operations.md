# dba_plugin: the topology manager's operations

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md); the rest of the topology
manager is in [topology-manager.md](topology-manager.md), the kinds' hooks in
[topology-engine.md](topology-engine.md) and [topology-galera.md](topology-galera.md).
Paths are relative to `dba_core/` unless they say otherwise.

## Architecture / key decisions

- **Node commands** (`lib/cluster/commands.py`, `deployments._node_action`,
  contract 7.1): `start`, `stop`, `restart`, `kill` of a node or one
  component (`node` / `component` arguments), each a task
  `<action>_deployment` under the lock with history (`scope`: set, node,
  component) and stages; the result is the status after it plus `summary`.
  They act on the components' services (`NodeAccess.service`), never on the
  VM or node container: server first up, last down, `wait_ready` after a
  server's start/restart; a service already where the command leaves it is
  `skipped`; `kill` = SIGKILL (containers: engine kill, which the restart
  policy leaves alone). After every component of a start/restart that
  started a set member's server, the kind's `node_started(stages,
  set_name, spec, node, nodes)` runs (`commands.run` takes the sets); async:
  `_after_start` (shared with the set's start, non-strict here): a started
  writer is armed again (it booted read-only) and its replicas get the
  STOP/START nudge; a started replica waits until it replicates; a writer
  that cannot be told is left to deploy, the start succeeds (the status
  shows such a set as `no_tolerance`, see the status builder). A node
  container made again for new ports gets its component containers made
  again in its namespace by `define_service` (checked live by
  `test_a_node_container_made_again_keeps_its_tls_files`). Before anyone is asked (shared vendor): the node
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
- **Set and deployment commands** (`deployments._set_action`,
  `commands.check_sets` / `run_sets`, `commands.SET_COMMANDS`): `start`,
  `stop`, `restart` with `set` named (or the one set) or nothing named (the
  deployment); dispatched on action and scope. Node and set commands share
  `deployments._locked_command` (lock refused while held, policy, the task's
  own vendor, `body(stages, handles)` -> `summary(state)`, status after);
  `_engine_action` keeps its own order. Policy labels: `dba_set` for a set,
  none for the deployment. `stop` is generic: members one at a time,
  `commands.writer_last` (`may_be_writer`) last. `start`/`restart` are kind
  hooks `start_set` / `restart_set(stages, set_name, spec, nodes)` ->
  optional summary sentence (a moved writer), plus optional
  `check_set_command(action, set_name, spec, nodes)` run before anyone is
  asked and again under the lock; the hooks do not check again. A kind
  without the hook: `NotOffered`. The deployment's command also runs every
  node's non-`mariadb` components (`_service_step`): stopped before the
  sets (sets in reverse design order), started/restarted after them.
  Re-running a failed restart restarts every member again (safe, not
  minimal). Async (`async_set`): start = start all, wait ready, then
  `_after_start` (strict): `writer_of`
  (the member the replicas replicate from; all boot read-only), arm it
  (`_arm_writer`, shared with deploy), then `_wait_replicating` - a replica
  whose I/O thread is not `Yes` gets STOP/START REPLICA, since a replica up
  before its primary waits `MASTER_CONNECT_RETRY` (60 s); a member that
  replicates from no one is left to deploy (named in the summary). Restart
  = replicas one at a time (restart, ready, replicating), `_switch` (the
  switchover's body, answers old/new writer), old writer last; refused
  without an answering writer or with an answering replica not replicating
  from it (`_not_replicating`, password-free account; `stopped` tolerated).
  Galera (`galera_set`): start = `_form_primary` with the nodes' own option
  files and no fresh members, then `_bring_in` (`_complete`,
  `keep_writer`, stopped arbitrators started); restart =
  `_complete` first, then `_roll` over every member (the loop deploy's
  rolling restart uses too: quorum checked before each, writes moved
  before the old writer); refused without a primary component. Every start or
  restart - deploy's, a set's, a node command's (`commands._service_step`)
  - takes the component's restart mark off (`server.after_start`). Tests:
  `test_node_commands.py`, `test_container_async.py`,
  `test_cluster_galera_set.py` (`set_command`); `FakeServer.retry_later`
  models the connect retry. Live: `run_tests.py --containers -k
  set_commands` (async and Galera, publish nothing).
- **Clients apart from the servers** (benchmark, backup and restore):
  `NodeProvider.client(tool)` with `provider.TOOL_SYSBENCH` or
  `TOOL_SHELL` (`provider.ToolClient`: `prepare(task)`, `run(near, argv,
  stdin=, timeout=, files=)`), capability `client`. Containers
  (`ContainerToolClient`): a one-off container of
  `images.ensure_client(engine, tool)` - `mariadb-dba-client:sysbench-<digest>`
  (Debian 13's sysbench 1.0.20) or `mariadb-dba-client:shell-<release>-<digest>`
  (the shell's own Linux package, see the backup) - on the network of the
  member it runs near, labelled `layout.LABEL_CLIENT`, which `nodes()` and
  the plan pass over. VMs lack it and say "not available yet"
  (`needs.COMING`) until the management node exists. `cluster/client_run.py`
  holds what both share: `targets_of` (the kind's `client_targets` hook ->
  `Targets(writer, readers)`; async: the writer and the replicas
  replicating from it; Galera: synced members), `schemas_with_tables`,
  `wait` (a stage on `server.wait_ready(until=)`), `wait_all` (each reader
  under one deadline, so readers behind do not add up their waits; the
  failures as text) and `try_clean_up` (a clean-up stage that runs also in
  a cancelled task). `cluster/shell_client.py` holds what the shell's two
  actions (backup, restore) share: the S3 option checks, `prepare` (client
  and CA stages), the client's `files` and `argv`, `lines`/`figures` of its
  `--json=raw` output, `run`, and `with_account` (a random-password account
  on the writer for `work(password)`, dropped also on failure or cancel; a
  cancel once the work is done keeps its result with a note).
- **Benchmark action** (`lib/cluster/benchmark.py`, `deployments._benchmark`,
  needs row `HOOK_CLIENT_TARGETS` plus capability `client`, `change`
  class, set scope; contract 7.1). User decisions:
  - sysbench runs in the client (above).
  - Writes on the writer; `read_only` over the readers.
  - A writer holding tables outside the system schemas needs
    `allow_data`, and then the person is asked (`ask`), naming them; no
    `ask` = refused.
  - Run: schema and account `dba_benchmark` (random password, on stdin
    to the client, never on a command line), sized from the writer (8
    tables at half its buffer pool, threads 2x `nproc` capped by
    `max_connections` minus spares), readers waited for via
    `server.wait_ready(until=)`, workloads, drop - also on failure or
    cancel (`client_run.try_clean_up`), then readers waited for until they dropped it
    too (a replica behind is no failover candidate: the set read
    `degraded` right after a write run); a reader still behind is a
    `note`, not a failure.
  - Facts found live: sysbench 1.0 exits 0 where it could not connect
    (`FATAL:` in its output is the failure); `--mysql-ssl=on` reads
    `client-key.pem`, `client-cert.pem`, `cacert.pem` from the working
    directory and fails without them, and libmariadb (Connector/C 3.4)
    does not turn TLS on by itself. So where the set has TLS, the client
    gets a one-day certificate of the deployment's authority
    (`tls.client_certificate`: key made in the plugin, request signed by
    `tls._sign` on the authority's node).
  - Results: the body returns `(summary, details)` to
    `_locked_command`; details go into the task result and the history
    record (`_KEPT`), here `benchmark`.
  - Tests: `test_benchmark.py` (the fake replicates schema, tables and
    accounts through `FakeServer.replicated` / `sync`, and its sysbench
    exits 0 with FATAL like the real one); live `--containers -k
    a_benchmark_of` (async with `tls: required`, Galera).
- **Backup action** (`lib/cluster/backup.py`, `deployments._backup`, needs
  row `HOOK_CLIENT_TARGETS` plus capability `client`, `operate` class, set
  scope; contract 7.1). User decisions:
  - The shell's `util.dumpInstance` runs in the client of `TOOL_SHELL`:
    the Linux package of the release the server package index names
    (`server_packages.shell_package`: release and platform part taken
    from the index's server package URLs; `fetch_shell_package` checks it
    against that release's `SHA256SUMS`, read over HTTPS - the index can't
    pin it, as the index ships inside that same shell package; a newer or
    equal one in the package repository is used instead), unpacked to
    `/opt/mariadb-shell`.
    A dump run from this machine could not count on reaching a container
    node's port (ports are published only for components that ask).
  - Credentials: S3 targets in the secret store (`lib/s3_targets.py`, one
    JSON value under `<context>:DBA_S3_TARGET:<name>`: bucket, region,
    endpoint, access key id, secret access key). `mcp setup
    --setDbaS3Target=<name> --dbaS3Bucket --dbaS3AccessKeyId
    [--dbaS3Region] [--dbaEndpoint]` with the secret from
    `--dbaApiKeyStdin`/`--dbaApiKeyEnv`/a prompt stores MCP ones;
    `dba.set.s3Target`, `dba.list.s3Targets`, `dba.delete.s3Target` the GUI
    ones. The action's `s3_target` names one (default `default`); the
    client gets `s3-credentials` and `s3-config` (AWS formats) as files of
    the run, passed as `s3CredentialsFile`/`s3ConfigFile`. An endpoint on
    localhost or a loopback address is refused when stored: the dump runs in
    a container on the deployment's network, where loopback is the client.
  - Source: the first reader that is not the writer, else the writer
    (`from_writer`, said in the summary). The result's `schema_names` (the
    source's schemas holding tables, read before the dump) let a restore
    name what clashes before anyone is asked.
  - Run: account `dba_backup` made on the writer (SELECT, RELOAD,
    PROCESS, SHOW VIEW, EVENT, TRIGGER, LOCK TABLES, BINLOG MONITOR, SHOW
    DATABASES - enough for 11.8, checked live), waited for on the reader,
    the shell given the password on stdin (`--passwords-from-stdin`), over
    TLS with `--ssl-mode=VERIFY_CA` and the deployment's CA
    (`tls.client_certificate`'s `ca`) where the set has TLS; dropped also
    on failure or cancel. A cancel once the dump is done still drops the
    account and keeps the result (`note`), so the history says where the
    dump went; the task manager calls such a task cancelled all the same.
    Default prefix `<deployment>/<set>/<UTC time>`.
  - Facts found live: the shell's `--json=raw` output is one JSON object
    per line, `{"error": ...}` on a failure with exit code 1, the figures
    as `status` lines (`Schemas dumped`, `Tables dumped`, `Rows written`,
    `Bytes written`, `Dump duration`); Docker Hub's and quay.io's MinIO
    images now need a login, so the live tests use `versity/versitygw`
    (an S3 gateway onto a folder, buckets are folders).
  - Galera: on a node with wsrep on, FLUSH TABLES WITH READ LOCK and
    BACKUP STAGE BLOCK_DDL held by two sessions wait for each other, in
    either order and past `lock_wait_timeout` (11.8.10). The shell's
    dumper took both, so a Galera backup hung for up to `DUMP_SECONDS`
    holding the global read lock on the source; mariadb-shell#258 skips
    BACKUP STAGE on such a node. A Galera backup needs a shell release with
    that fix (the client uses the published release).
  - Tests: `test_backup.py` (the fake shell checks the account, the files
    and TLS and records `servers.dumps`; a fake replica's `sync` copies
    its primary's accounts, drops included); live `--containers -k
    a_backup_of` (async with `tls: required`, Galera; a gateway container
    on the deployment's network, removed before the deployment is
    deleted, as its network can't go while the gateway is on it). A live
    action past its wait is cancelled, so the delete gets the lock, and its
    messages are in the failure.
- **Restore action** (`lib/cluster/restore.py`, `deployments._restore`,
  needs row `HOOK_CLIENT_TARGETS` plus capability `client`, `change`
  class, set scope; contract 7.1). User decisions:
  - The dump: without `prefix`, the newest succeeded `backup` record of the
    set in this machine's history (of `s3_target` where named); `prefix`
    names any dump, another deployment's too (target: the matching
    record's, else `s3_target`, else `default`).
  - Clashes: schemas of the dump (`schema_names`) the writer holds tables
    in are refused before the task without `replace`; without recorded
    names the shell's own pre-existing-object check refuses before it loads
    anything. `replace` = `dropExistingObjects`; where something may be
    dropped (clashes found or unknown, or `users` set) the user is asked,
    naming the schemas where known, and the run is `destroy`
    (`_locked_command(policy_class=)`, `policy.AskOnce` so an agent is not
    asked twice). Under the lock, a replace not asked about that would now
    drop something is refused.
  - Accounts: only with `users` (`loadUsers`), never `restore.OWN_ACCOUNTS`
    (`root`, `mysql`, `mariadb.sys`, `PUBLIC`, `dba_replication`,
    `dba_backup`, `dba_benchmark`, `dba_restore`) via `excludeUsers:json`.
  - Run: load into the writer as `dba_restore` (ALL PRIVILEGES WITH GRANT
    OPTION, `shell_client.with_account`); the readers waited for until they
    have the account first, then until they dropped it again (they applied
    the whole load); a reader behind is a `note`. The progress file stays in
    the client (`--progressFile:str=load-progress.json`; the shell's default
    writes it into the bucket).
  - Facts found live (11.8, published shell): `rows`/`duration` are the
    shell's text with units (`1.20K rows`, `1 sec`); a dump without rows
    says `No data loaded.`; MariaDB's default `local_infile=ON` is what the
    load needs.
  - Tests: `test_restore.py` (the fake shell's `load-dump` refuses clashes
    unless `dropExistingObjects`, `FakeServer.loaded` replicates); live
    `--containers -k a_backup_of` runs the restores after each backup
    (refusal, `users`, `replace`); the Galera one needs a shell release with
    mariadb-shell#258 for its backup.
- **Upgrade action** (`lib/cluster/upgrade.py`, `deployments._upgrade`,
  needs row `HOOK_UPGRADE_SET`, `change` class, set or deployment scope;
  contract 7.1). User decisions:
  - The file decides: an exact `version` is the release; a series is its
    newest published release, and the `version` option may pick an older
    patch of it. The action never writes the file: another series or
    another pin is an edit first.
  - Patches only: a member of another series or on a newer release is
    refused (never a downgrade). Crossing series waits for a live check of
    `mariadb-upgrade` in a Galera set running mixed versions.
  - Containers remake only `<node>-mariadb` from the new node image; the
    node container (namespace, IP) stays.
  - Flow: `assess` (pure) before anyone is asked and again under the lock;
    `stage` makes the release ready on members that are behind while they
    run; the kind's `upgrade_set` hook takes each pending member through
    `Upgrade.member`: stop, `ServerInstall.switch`, the kind's start/wait,
    `mariadb-upgrade --silent` (writes no binary log). Async: `restart_set`
    with `step`/`pending` (replicas, switchover, old writer). Galera:
    `_complete`, then `_roll` with the upgrade's `take_out`. Checked as the
    `restart` it is (`check_sets("restart")`).
  - Pending = another release, an older build of it
    (`ServerInstall.outdated`: a node image rebuilt for the release, new
    Dockerfile digest), or its server stopped (a switched member whose
    start failed). So a rerun finishes a halfway upgrade; within a series
    `mariadb-upgrade` has nothing to do ("they're both 11.8"), so a missed
    step 4 needs nothing. `mariadb-install-db` writes
    `mariadb_upgrade_info` already; `--check-if-upgrade-is-needed` exits 1
    both when nothing is needed and when the server is down.
  - The plan (`upgrade.plan`) reads every member of every set in one
    parallel pass and gives `not_applied` `{"what": "version"}` entries
    naming the members behind; nothing for a set up to date or an
    unreadable index.
  - `ServerInstall` (`lib/provider.py`): `installed`, `outdated`, `stage`,
    `switch`. `VmServerInstall` (`vm_install.installed_release`,
    `stage_release`, `switch_release`: folder per release, `current`
    switched; no `outdated` yet). `ContainerServerInstall`: image tag
    parsed by `images.release_of`; `ContainerAccess.use_image` writes the
    pending definition, applied at the next start (`_make_pending`);
    `_define_service` keeps the component's existing image.
  - Tests: `test_upgrade.py` (assess tables; container upgrades, halfway
    reruns, a rebuilt image, refusals, Galera, one member),
    `test_ssh_access.py` (VM stage/switch). Live: `--containers -k
    rolling_upgrade`, async and Galera; the index has one patch per series,
    so its `older_release` fixture serves the 11.8 package as a stand-in
    `11.8.9` from a `file://` URL (the old published 11.8.9 packages are
    server-only, no client, no Galera).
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
  every member online; no member or several with `read_only` off leave the
  state as it is and are named in the summary. Async: writer
  online; tolerates = `failover_candidates`, `unknown` without it. Several
  online writers (read_only off on more than one): `no_tolerance`, 0, a
  summary naming them and the fix, and the set's `writer` None (`_split`
  holds the rule for both; `_writer` otherwise names the online writer
  first). The fix text is `cat.SETTLE_SEVERAL_WRITERS`, which deploy's
  refusal (`async_set.writer_of`) uses too.
  `deployment_state`: changing > down > degraded (findings, a node not
  ready, a set partial/no_tolerance, a component stopped/failed/missing) >
  unknown (anything unknown, or nothing read) > ok. Per set `actions` is
  `options.offered_actions(kind, vendor)`, the same `run_action`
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
  quietly; the lock goes with the node), whose VM `destroy(last=)`
  deletes after the other VMs. The history names `lock_node`; a
  node lock that cannot be released is a warning (runs out in 15 min);
  `update_lock(task_id)` runs inside the task before the renewals.
