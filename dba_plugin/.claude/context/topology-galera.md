# dba_plugin: the topology manager's Galera engine

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md); the rest of the engine is in
[topology-engine.md](topology-engine.md), the commands that call these hooks in
[topology-operations.md](topology-operations.md). Paths are relative to `dba_core/`
unless they say otherwise.

## Architecture / key decisions

- **The Galera engine** (phase 4, `lib/cluster/galera_set.py`, kind
  `galera` in `engine._kinds()` and `AVAILABLE_KINDS`): every member's option file from `galera_config`
  (package provider, members' private addresses as `gcomm://`, cluster
  name `<set>-<deployment label>` (at most 12 + 16 characters), `wsrep_sst_method=mariabackup` reading the
  donor as `mysql` over the socket - no `wsrep_sst_auth`; 11.8's donor makes
  its own temporary SST user), `read_only=ON` at boot and one writer kept by
  deploy (the first member with `read_only` off, else the first member),
  on containers `bind_address=0.0.0.0` and
  `gcache.size=32M` (`NodeAccess.is_container`), on VMs the private
  address. Deploy, each stage safe to repeat, no monitor (user decision):
  define (`server.define` marks a running member whose service changed,
  since it keeps the old service until restarted), write configs (a running member whose file
  changes in more than run-time and start-only options is marked first;
  run-time ones are set before the write), initialize. Members that do not
  answer (`_answering`: the define step is deploy's probe, `_survey(...,
  unreachable=True)` for start and recover) are left out, as `not_applied`
  entries or a note, where `_check_left_out` allows it (user decision
  2026-12-26): a member that answers is in a primary component, or those
  that answer hold a majority of the designed votes (a running garbd does
  not count: it may sit in a primary component with one left out) and
  none of them left cleanly (a stopped grastate with a seqno and
  `safe_to_bootstrap: 0`) - a clean stop shrinks the primary component, so
  a member left out may have gone on alone. Before any join, `_await_view`
  (in `_answering`, and in `restart_set`) waits up to `STALE_VIEW_SECONDS`
  (30: `evs.inactive_timeout`'s 15 s and a margin) while a member is
  stopped and a running member's primary component counts more votes than
  run (members plus running arbitrators): right after a kill the survivor
  stays primary that long, and joins started then fail when it loses the
  component under them. After that time it goes on: what the view still
  counts is in it (a member only the engine cannot reach). Then
  `_form_primary`: nothing to do if a member is primary; `_survivors` refuses if a member's state is
  unknown or a running server does not answer, stops failed members
  (restart policy) and those running with Galera off; survivors outside a
  primary component -> `_most_advanced` (highest `wsrep_last_committed`,
  only if all survivors share the cluster uuid and no stopped member -
  grastate, else `--wsrep-recover` - is further on or of another uuid) and
  `_reform` (`pc.bootstrap`) on it, else `_bootstrap` (stop them, recover); nobody runs ->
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
  one outside the component restarted; then the arbitrators
  (`galera_arbiter`), then the rolling restart of marked members through
  `_roll` - shared with the set's `restart`: readers one at a time, each
  checked by `_leave_refusal` with fresh `_votes` right before it, then the
  writes moved (`read_only` on the old writer, off on another member), then
  the old writer; a refused restart leaves the writes and the mark where
  they are. Refusals that will not choose between members (other cluster
  states) end with `CHOOSE_HINT`, pointing at `recover`. 11.8 loads Galera as the `wsrep_provider` plugin and
  refuses `wsrep_provider_options` changes: `pc.bootstrap` is
  `SET GLOBAL wsrep_provider_pc_bootstrap=ON` (fallback to the options on
  servers without the plugin). The node image has `procps` (the joiner's
  SST script checks its parent with `ps`). Node-command hooks: `check_node_command` (stop/restart refused without
  a majority of designed votes or the last online member), `remove_member`
  (clean stop, >= 3 votes left), `rebuild_member` (stop, empty the data dir,
  initialize, start once with `wsrep_sst_donor`). Set-command hooks `start_set`
  (forms the primary component as deploy does) and `restart_set` (`_roll`
  over every member, its step `_restarting`); `upgrade_set` (`_roll` with
  the upgrade's step over the pending members, after `_complete`, which
  starts stopped members - so `upgrade.stopped` is cleared then): see
  topology-operations.md. `ACTIONS` are `recover`, `switchover` and `failover`
  (`engine.act`, `needs` row `ENGINE_ACTION`, set scope, operate).
  `recover`: refused while a primary component runs; option files read before anything
  stops; `method` `auto` = `_form_primary`, `quorum` = `_reform` on a running
  member only (refused with no survivor or a stopped member further on),
  `full` = `_bootstrap` after stopping the survivors. `from` (checked with
  `engine.member`) needs `confirm` naming it, and is refused when it does
  not answer; it skips the comparison (`_reform`/`_recover` on it, at the
  position `_position` read before anything changed) and `_overwrite` then
  stops, and removes the `grastate.dat` of, every other member outside the
  primary component that is further on, of another cluster uuid, of no
  known position or without a server, so it joins by a full SST: one
  further on - a later write, or only a later view change, which Galera 4
  numbers too, so the member stopped last of a cleanly stopped set - is
  otherwise aborted as "states diverged" (seen live; the start script
  recovers a position only from a `seqno: -1` grastate). A member at or
  behind the chosen position keeps its state and joins by IST where the
  donor's gcache holds the gap (Galera falls back to SST); a crashed one
  gets its recovered position written into its grastate
  (`_keep_position`), so its join does not run `--wsrep-recover` again.
  All members rebooted: each boots once (`topology-nodes.md`, start at
  boot), finds no primary component and ends `failed`, enabled; `start`,
  `recover` or deploy recovers the set as after a full stop. While they
  still try (about 30 s, `pc.wait_prim_timeout`'s default) those refuse
  with "runs but does not answer yet".
  Known limit: after a split brain under one cluster uuid (manual
  bootstraps on both sides), a member behind with diverged writes up to its
  seqno takes the rest by IST and stays diverged silently. `_bring_in` ends start and recover:
  `_complete`, marks cleared, `keep_writer` (preferring the chosen member),
  stopped arbitrators started (unreachable ones skipped). The data
  directory marker (`server.INIT_MARKER`, from the async stream) is
  written again by `wait_synced` where a full state transfer emptied the
  directory, so a later deploy does not take the member's data for
  foreign. Tests:
  `test_cluster_galera_set.py` (a simulated cluster behind `FakeAccess`),
  `FakeServer` with wsrep status and a refusing `on_set`; live:
  `run_tests.py --containers -k test_the_engine_deploys_and_repairs_a_galera_set`
  (deploy, kill one -> degraded -> rejoin, stop all -> recover with rows
  kept, kill two -> no_quorum -> re-form, delete; about 2 minutes) and
  `-k test_recover_and_rebuild_on_a_galera_set` (recover after two kills,
  rebuild with a donor, stop and recover `full` from a confirmed member).
- **Moving the writer** (`galera_set.switchover`, `failover`):
  `_move_writes`, one stage shared with `_roll`: `read_only` on at the old
  writer and its position in one call (`node_sql.stop_writes`; waits for its
  running commits), `_applied` until the new one's
  `wsrep_last_committed` reaches the old one's, `read_only` off there; any
  failure or a cancel makes the old one writable again (the new one
  read-only first, once it was offered the writes). Unlike an async set's,
  a switchover needs only the writer and the target synced. `failover`
  takes any synced member, so there is no candidate check and `confirm`
  never forces one that is not synced; `confirm` is for a member the engine
  cannot read that the primary component still counts (`_counts_unread`:
  `cluster_size` above the members read in it plus the arbitrators its
  membership table names; one that only runs may be cut off, its vote then
  the unread member's): maybe the writer, running unseen. `_await_view`
  first, since a killed or cut off member is counted for some seconds.
  `stop_writes` sets the session's `lock_wait_timeout` below the call's
  timeout: a `SET GLOBAL read_only` left waiting would take effect later,
  unseen. A
  writer whose network was cut keeps `read_only` off and rejoins without a
  restart, so two members take writes until a deploy (`keep_writer`, the
  first in member order stays); Galera's certification keeps the data in
  step meanwhile. `set_state` keeps `ok` or `partial` for a set without a writer
  or with several, and says so in the summary. `start` and deploy name a
  writer without the check for an unread member (`keep_writer`). Live:
  `--containers -k test_the_writer_of_a_galera_set_moves_and_fails_over`,
  `--proxmox -k test_a_galera_sets_writer_moves_and_fails_over` (sshd
  stopped: needs `confirm`; network cut: comes back as a second writer).
- **The arbitrator** (`lib/cluster/galera_arbiter.py`): `garbd` at
  `galera_arbiter.GARBD` (`/opt/garbd/bin/garbd`, from its own package,
  below) as the node's `garbd` service, `--address` the members' and arbitrators'
  addresses (also in every member's `wsrep_cluster_address`), `--group` the
  cluster name, `--options` from `galera_config.arbiter_options`
  (`gmcast.listen_addr`, the set's `socket.ssl*`). Deploy, after `_complete`
  and before the rolling restart (its vote counts in `_votes`): `test -x`
  (missing -> a `not_applied` entry, which deploy reports as a task
  warning; votes still count it as designed), define (marks a running one
  whose command changed), start - then `_arbiter_joined` waits up to
  `ARBITER_SECONDS` until the primary component counts more votes than its
  database members' (else a `not_applied` entry with the end of garbd's
  log) -, and a marked running one restarted only
  where `_arbiter_restart_refusal` allows (its vote not in the primary
  component, or a majority left without it; else a `not_applied` entry and
  the mark kept), then `_arbiter_rejoined` waits until the primary
  component counts its vote again before the rolling restart. TLS: one
  `tls.ensure` pass over members and arbitrators; the reload callback
  picks `galera_arbiter.reload` (marks a running garbd: it reads its files
  at its start only) or `_reload` by `engine.member_component`, which is also what
  `tls._server` reads to decide whether to reload. `engine.plan` passes the
  new nodes hosting any `cat.SET_MEMBERS` component (`engine.is_set_node`;
  TLS plan over `Nodes.set_nodes`); `galera_set.plan` splits the garbd ones
  off to `galera_arbiter.plan`. Live:
  `--containers -k test_a_galera_set_with_an_arbitrator_node` and
  `--proxmox -k test_two_galera_members_and_an_arbitrator` (two members and
  garbd: size 3, one member killed, the other stays writable; on Proxmox also
  a reboot of the arbitrator's node). Both need
  `DBA_TEST_GARBD_PACKAGES=<folder with the packages>`, such as `out` of
  mariadb-shell-topology-components, once (kept in the tests' repository);
  skipped without.
- **The status sees an arbitrator** only in `WSREP_MEMBERSHIP`, so
  `member_config` loads `wsrep_info` (`plugin_load_add`) in a set with one,
  and only there. The option restarts a running member, so one that lacks it
  gets it only once the arbitrator has its program
  (`galera_arbiter.takes_part`): without that vote a set of two members
  refuses the restart. Adding or removing the
  arbitrator of a running set is therefore a rolling restart.
- **garbd has a package of its own**: not in the server or
  sandbox packages. An arbitrator's node should stay small (often the
  management node, beside the Workbench), garbd is versioned with Galera
  rather than the server, and sandboxes never run it. It is built in the
  repository `mariadb-shell-topology-components` (never in mariadb-shell),
  as `garbd-<version>-linux-<x64|arm64>.tar.gz` with `bin/garbd` and its
  OpenSSL in `lib/`; version `26.4.27.1` is Galera's plus our own number.
  - Where from: `server_packages.component_package` takes the newest one
    without `-dev.` from the package repository. It is published nowhere yet,
    so it is added with `add_packages`; `fetch_packages` with a topology
    leaves it out and says so (`not_fetched`), and the topology has a
    `package_missing` finding without one.
  - VMs: `NodeProvider.prepare` runs `vm_install.ensure_garbd` on each node
    hosting `garbd`: `openssl`, the `mysql` user, the package in
    `/opt/mariadb-dba/garbd/<version>-<sha12>`, `/opt/garbd` linked to it.
    A VM whose group becomes a `mariadb` one is kept, so `prepare` stops its
    garbd first (`vm_install.retire_garbd`): both listen on port 4567. Open:
    the other way round, `mariadbd` keeps running and holds that port.
  - Containers: the node runs from an image of its own
    (`images.arbiter_image`, `mariadb-dba-garbd:<version>-<digest>`), without a
    server. With no package the node image stands in, and the node container
    is replaced once there is one.
  - Without a package the arbitrator stays a `not_applied` entry
    (`galera_arbiter._missing`), and the set runs on its members' votes.
  - Open: a node keeps the garbd it has; nothing upgrades it. An upgrade
    needs the same majority check as a restart (`_arbiter_restart_refusal`).
- **Open: placing garbd.** garbd is a member component, so its node's
  group names the Galera set, and a group names one set: the management
  node can be the arbitrator of one Galera set only. A per-set setting
  naming the host node (e.g. `sets.<name>.arbitrator`) would lift that; it
  changes the topology schema.
