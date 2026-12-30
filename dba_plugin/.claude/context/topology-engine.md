# dba_plugin: the topology manager's engine

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md); the rest of the topology
manager is in [topology-manager.md](topology-manager.md). Paths are relative
to `dba_core/` unless they say otherwise.

## Architecture / key decisions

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
    ports/volumes = replace (data and TLS volumes kept); a node image of
    another release or build is left to the upgrade action (its plan
    entries are `upgrade.plan`'s; a series resolves to the newest release
    the `mariadb` containers run, `_release`); volumes left by a scale-down
    are kept.
  - Port lock (user decision 2026-12-26): `NodeProvider.shared_lock()`
    names a lock in the store (containers: `container-engine-<sha256 of
    the endpoint URL>`); `deployments._shared_lock` holds it, waiting up to
    30 min, around the second plan check and `provider.apply` where the
    plan creates or replaces something, so two deployments never pick the
    same free host port.
  - The vendor lists, finds and deletes only `dba_managed` objects; it
    refuses `vendor_settings` setting HostConfig/Labels/NetworkingConfig,
    mounts only volumes it made, refuses a volume name the engine has.
  - `publish`: decided 2026-12-23: sequential host ports per hosting node,
    MariaDB from 3310 by default (`cat.DEFAULT_PUBLISH`; `{}` publishes
    nothing), bound to 127.0.0.1. `mariadb`, `nginx` and `monitoring` (Grafana,
    from 3300) have ports.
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
  hands `engine.read`'s readings to `status.build` (a node answering with
  another host key is a finding there, see topology-nodes.md). A kind's module
  (`engine.handler(kind)`) has `plan`, `deploy`, `read`; Galera adds its
  own. A set's nodes are those hosting a `cat.SET_MEMBERS` component
  (`Nodes.set_nodes`, `engine.is_set_node`, `engine.member_component`):
  nothing in the engine names `mariadb`/`garbd` for that. `engine.member`
  checks an action option that names a member, for every kind. A failed
  command is worded with `server.tail`. On a node: `/opt/mariadb` (package), `/var/lib/mysql`, one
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

- **Monitoring** (phase 6c, containers only, `lib/cluster/monitoring.py`,
  `dashboards.py`; analysis 16.3; user decision 2026-12-30: the agent is
  built from the projects' official images, no package of our own):
  - A component is several services, its main one named as it is
    (`cat.SERVICES`): `agent` (OpenTelemetry Collector), `agent_node`,
    `agent_mariadb` (exporters on 127.0.0.1); `monitoring` (Prometheus),
    `monitoring_collector`, `monitoring_grafana`. `NodeAccess.define_service`
    takes an `image=`; status, logs and the start/stop actions go over all
    services of a component.
  - Data path: exporters -> the agent's collector -> OTLP/HTTP 4318 on the
    management node -> Prometheus (127.0.0.1:9090) -> Grafana 3000.
    `translation_strategy` keeps the exporters' metric names (without it
    Prometheus adds `_total` to typed counters only, e.g. `queries`).
  - The management node's settings and data are in its volume
    `<node>-monitoring`; settings files are JSON, which YAML readers read.
    Grafana's folders are `cfg:` arguments: the image's `GF_PATHS_*`
    variables win over `grafana.ini`, and provisioning was silently ignored.
  - Deploy compares each service with the node and makes again only what
    differs; it runs after the sets and restarts no server. The agents are
    set up side by side in one stage; a node that does not answer is passed
    over (`not_applied`). `deployments._monitored` decides from the target's
    vendor (`cat.runs_on`) whether the engine gets the design at all. The nodes a
    deploy looks at get the components of the design (`designed`): labels
    cannot change on a running container.
  - Account `mariadb_dba_monitor`@`127.0.0.1` with `PROCESS, SLAVE MONITOR`,
    one per set, made on the writer; its password is only in the exporters'
    settings. Removing the agent leaves the account.
    A restore never loads it (`restore.OWN_ACCOUNTS`).
  - The agents' interval also sets Grafana's `timeInterval` and Prometheus'
    lookback: a rate over less than two samples is empty. A collector with
    nothing to scrape gets the `nop` receiver, without which it exits. The
    exporters end with 143 on a stop, which reads `stopped`.
  - The memory check adds rough figures: 384 MiB for `monitoring`, 64 per
    agent (`preflight.py`).
  - Limits: host figures are those of the container engine's host; the
    dashboards are our own (PMM's are AGPL: take ideas, no code).
  - Tests: `test_monitoring.py`; live: `run_tests.py --containers -k
    monitors_a_set`, which asks Grafana every query of the dashboards.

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
  - Options at run time (user decision 2026-12-24 (b)): `server.option_values` reads an option file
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
    again, anything else refused - also a table in mysql/ or sys/ kept in
    `ibdata1` (a bare `.frm` that is no view, `grep -L ^TYPE=VIEW`;
    install-db's own InnoDB tables count as leftovers; checked against a
    real 13.1 data directory: its bare `.frm` are all views). Every read
    inside the data directory runs as root: it is `mysql`'s, mode 0700,
    and a VM's login user is not `mysql` (containers run as root, so only
    the Proxmox live test caught a marker check without it: every deploy
    re-marked running members, and a stopped one was refused for the
    `mariabackup.backup.log` its state transfer as donor left).
  - Restart marks (`server.RESTART_MARKS`, user decision 2026-12-26: a
    persistent mark for every kind): `/etc/my.cnf.restart` for the server,
    `/etc/mariadb-dba/garbd.restart` (node container, TLS volume) for
    garbd. Written before what makes a running component stale: by
    `server.define` (a changed service of a running one) and by the kind
    before a write needing a restart; each start or restart takes it off
    (`server.after_start`). Async `_set_up` restarts a marked server it did
    not start; its plan says "runs an older configuration or service".
  - Actions (`async_set.ACTIONS`, run by `engine.act`, offered through
    `needs.NEEDS` rows with `ENGINE_ACTION` where the provisioner offers
    `node_access`): `switchover` (undone on failure before the new primary
    takes the writes), `failover` (no automatic failover; refused while a
    writer answers or the old primary answers again, unless confirmed;
    relay logs applied first; run again it finishes a half-done promotion).
    `rebuild` is the node command (`rebuild_member`: never the writer;
    donor an online replica, else the writer; `confirm` = the node).
    The set's `start`/`restart` are its `start_set`/`restart_set` hooks
    (see topology-operations.md, "Set and deployment commands").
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
- **Galera** (`galera_set.py`: deploy, recovery, the `recover` action, the
  rolling restart, node and set hooks; the arbitrator, `galera_arbiter.py`):
  see [topology-galera.md](topology-galera.md).

- **TLS** (contract 10.3, `lib/cluster/tls.py`, 2026-12-24). Decisions taken alone, **to review**:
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
    `tls.ensure` reloads a node whose member component
    (`engine.member_component`) runs; one call covers all of a set's nodes,
    so every node trusts a new authority before any certificate changes.
  - Containers: `/etc/mariadb-dba` (`server.DBA_DIR`) is the TLS volume
    of each node hosting a member component (mariadb or garbd: garbd's own
    container sees the files only through it), `<node>-tls`
    (`layout.tls_volume`, `TLS_MOUNT`), beside the data
    volume and kept, listed and deleted like it (`delete_data`). The
    `-mariadb` container takes it with the node container's volumes, so no
    copy step; the authority's folder is visible there too, root-only
    (0700) while the server runs as `mysql` - the same exposure as on a VM
    (decided 2026-12-24, moved off the node container's filesystem). A node container made again (new ports) keeps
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
