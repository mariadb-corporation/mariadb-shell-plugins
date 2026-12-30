# dba_plugin: topology manager live tests

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). Paths are relative to
`dba_core/` unless they say otherwise.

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
- `test_vm_live.py::test_a_hetzner_nodes_server_starts_with_its_node`
  (same marker, key and cost) reboots a node; the server has to listen on
  its private address again. For both, `DBA_TEST_HETZNER_LOCATION` names
  another location than fsn1, for when it has no cx23 left.
- Reboots: `test_vm_live.py::test_an_async_sets_servers_start_with_their_nodes`
  and `::test_a_galera_sets_servers_start_with_their_nodes` (`--proxmox`;
  run at the same time, start one once the other's guests exist: a free
  address is claimed per process, `vendor.py` `_CLAIM_LOCK`) reboot guests from inside: a replica and
  a Galera member rejoin by themselves, a stopped node stays down, a
  disabled unit is enabled by a deploy with the same PID, a rebooted writer
  is read-only until `start` of the set, and three Galera members rebooted
  together end `failed` until `start` of the set.
- A Proxmox Debian LXC template runs its own mail server on port 25 of the
  loopback addresses, IPv6 too: a check of open ports has to allow for it.
- Tests in a git worktree: the shell loads the plugins of
  `MARIADB_SHELL_PLUGINS_PATH` first, so where that names the main checkout
  set it to the worktree for the run, else its code is tested. `--proxmox`
  reads the stored key only where the shell runs the runner
  (`mariadb-shell --py -f run_tests.py ...`); under `python3` its tests are
  skipped.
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
- The container tests on another machine's engine: forward its socket
  (`ssh -N -L <local>.sock:/var/run/docker.sock <host>`) and run with
  `DOCKER_HOST=unix://<local>.sock`; the clients are then built for that
  engine's architecture.
- `DBA_TEST_SHELL_VERSION=<version>` makes the backup tests' clients run
  that shell, copied from the user's package repository (default folder)
  to the tests' own (`mariadb-packages-tests`), such as a build of our own
  added with `add_packages` as `26.12.2-dev.20261230`; the actions
  never pick a `-dev.` version themselves. Needed for the Galera backup
  until a release carries mariadb-shell#258.
