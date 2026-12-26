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
  run-time ones are set before the write), initialize; then `_form_primary`: nothing
  to do if a member is primary; `_survivors` refuses if a member's state is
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
  over every member): see topology-operations.md. `ACTIONS = {"recover"}`
  (`engine.act`, `needs` row `ENGINE_ACTION`, set scope, operate):
  refused while a primary component runs; option files read before anything
  stops; `method` `auto` = `_form_primary`, `quorum` = `_reform` on a running
  member only (refused with no survivor or a stopped member further on),
  `full` = `_bootstrap` after stopping the survivors. `from` (checked with
  `engine.member`) needs `confirm` naming it; it skips the comparison
  (`_reform`/`_recover` on it, its own `_last_position`) and `_overwrite`
  then stops every other member outside the primary component and removes
  its `grastate.dat`, so it joins by a full SST: one further on - a later
  write, or only a later view change, which Galera 4 numbers too, so the
  member stopped last of a cleanly stopped set - is otherwise aborted as
  "states diverged" (seen live; the start script recovers a position only
  from a `seqno: -1` grastate). `_bring_in` ends start and recover:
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
- **The arbitrator** (`lib/cluster/galera_arbiter.py`): `garbd` at
  `galera_arbiter.GARBD` (`/opt/mariadb/bin/garbd`, inside the server
  package, which does not ship it) as the node's `garbd` service, `--address` the members' and arbitrators'
  addresses (also in every member's `wsrep_cluster_address`), `--group` the
  cluster name, `--options` from `galera_config.arbiter_options`
  (`gmcast.listen_addr`, the set's `socket.ssl*`). Deploy, after `_complete`
  and before the rolling restart (its vote counts in `_votes`): `test -x`
  (missing -> a `not_applied` entry, which deploy reports as a task
  warning; votes still count it as designed), define (marks a running one
  whose command changed), start, and a marked running one restarted only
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
  `test_a_galera_set_with_an_arbitrator_node` (the not-applied path until
  garbd ships).
- **garbd gets a package of its own** (decided): not in the server or
  sandbox packages. An arbitrator's node should stay small (often the
  management node, beside the Workbench), garbd is versioned with Galera
  rather than the server, and sandboxes never run it. The build belongs in
  mariadb-shell's Linux builder (Boost program_options linked statically,
  risk 29; check that garbd needs no `libgalera_smm.so` at run time). On
  our side, once it exists:
  - the catalogue resolves a `garbd` package (version, SHA-256) beside the
    server packages, once per set;
  - VMs: `NodeProvider.prepare` installs the server only on
    `nodes.members(set_name)` (mariadb), so a garbd-only VM gets nothing
    and is always left out today; install the garbd package on each node
    hosting `garbd`, like `vm_install.ensure_server` (own folder under
    `/opt/mariadb-dba`, a `current` link);
  - containers: the package (or a garbd image) instead of the node image;
  - `GARBD` points at the package's path, which `shipped()` tests.
- **Open: placing garbd.** garbd is a member component, so its node's
  group names the Galera set, and a group names one set: the management
  node can be the arbitrator of one Galera set only. A per-set setting
  naming the host node (e.g. `sets.<name>.arbitrator`) would lift that; it
  changes the topology schema.
