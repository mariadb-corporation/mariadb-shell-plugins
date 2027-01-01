# dba_plugin: the topology manager's nodes

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md); the rest of the topology
manager is in [topology-manager.md](topology-manager.md), its engine in
[topology-engine.md](topology-engine.md). Paths are relative to `dba_core/`
unless they say otherwise.

## Architecture / key decisions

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
  session or process). A machine without the deployment's record (one
  reaching a colleague's deployment through its project file) keeps them
  in the store's `host-keys.json` (`Store.get_host_keys` /
  `keep_host_key` / `forget_host_keys`, by deployment id), tied to the
  design revision of the file's entry (`_Deployment.file_revision`): a
  delete keeps the id in the file, so after a redeploy elsewhere those
  keys stop counting and the next contact trusts on first use again
  (decided 2026-12-26; any redeploy elsewhere does this, not only a
  recreate). `_remember` copies them into the record it makes;
  `put_record` of a new record and `delete_record` drop the entry.
  Forgotten: nodes a deploy creates, replaces or deletes, after
  `provider.apply`; the deploy option `forget_host_keys` (node names, jump
  hosts `host[:port]`), inside the task, so a refused deploy forgets
  nothing; the policy's question names them (`_deploy_subject`). A status
  read meeting another key than the kept one (`engine.read`) makes the
  node's components `unknown` and adds an error finding naming the node,
  whose message says how to forget the key; no further read goes to it. **Made host keys** (decision (d)): `access/host_keys.py` (`new_pair()` ed25519 via `cryptography`,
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
  node access, on every node: management and proxy nodes too, before the
  server install of the database members) calls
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
- **Start at boot** (user decisions): as with Docker's `unless-stopped`, a
  unit is enabled while its server is meant to run, garbd's too.
  - The unit waits for no address: Hetzner's images bring the private one up
    seconds after `mariadbd` started (`hc-net-ifup@` is not ordered before
    `network-online.target`), and the server binds to it all the same, as
    it sets `IP_FREEBIND`.
  - `NodeAccess.service`: start and restart enable (`ssh._START`;
    `at_boot=False` leaves it to the caller), `ssh._KILL` disables after the
    stop, `ssh._STOP` before it. `_STOP` also runs `reset-failed`: a member
    that failed at boot stays `failed` after a plain stop, which
    `server.stop` refuses.
  - `starts_at_boot`, `start_at_boot`, `stay_down_at_boot` (nothing to do on
    containers): a command that finds its work done still sets the next boot
    (`commands._service_step`, `server.stop`), since a server that ended by
    itself is still enabled.
  - Existing nodes: the deploy stage "Have the server of X start with its
    node", without a restart, since the unit's text is unchanged; the plan's
    reason is `engine.NOT_AT_BOOT`.
  - No boot reads `wsrep_new_cluster`: `galera_set._start_once` disables
    first and enables once the plain option file is back; `_own_config`
    takes out what a cut-off bootstrap left.
  - A Galera member that finds no cluster at boot exits and is not retried
    (`Restart=on-abnormal`): a retrying unit reads `activating` = `unknown`,
    which stops a recovery. Nothing on a node turns writes on.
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
  origin there is left alone. `ensure_server(access, release, task=)` is
  the engine's install step (`NodeProvider.prepare`, per database member,
  once every member passed "Wait until X lets node access in" - up to
  300 s for a node the deploy made (`new`, from the plan's creates and
  replaces); another node gets one connect, and one that does not answer
  is passed over with a `not_applied` entry and no install, so that the
  engine can go on without it): the set's one release from `set_release` (an exact version as
  it is; for a series the release a member runs where it is of the series,
  else the newest on the first answering member's platform; members read
  in parallel; a set with no members is skipped), platform from `uname -m`, package from
  `fetch_package`, stages 1-4 where no server is selected; a node with
  another server keeps it and the plan's `not_applied` says to upgrade.
  For the upgrade action: `stage_release` (unpacks beside `current`, skips
  an unpacked folder via the `.dba-package-sha256` marker),
  `switch_release` (`select_server`; refuses a release not unpacked),
  `installed_release` (from `current`'s folder name, `release_of`).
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
    asked, and deletes the VM of `last` (the node holding the deployment's
    lock; None when the store holds it) after the other VMs, so the lock
    outlasts them; `access` answers `SshAccess` (see above).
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
- **Private network** (`lib/gateway.py`, `provider.py`; `proxmox` targets
  with `private_network`, analysis 7.1):
  - The gateway is the node of `document.gateway_group` (the target's
    `gateway`, else the only group hosting `monitoring`); the vendor's
    labels tell it later (`_is_gateway`: on the network, naming no
    gateway). `apply` creates it and waits for it before the nodes behind
    it (`_BEHIND_GATEWAY`); `destroy` deletes it after the lock's holder.
  - `access`: a node behind it is reached at its private address, with the
    gateway as jump host, logged in as `dba` - so `prepare` takes the
    gateway first, which bootstraps that user. `jump_host` is then where
    the gateway is reached (the shell's SSH has one hop only). The
    gateway's host key is that of the node, never a `jump_host_keys` entry.
  - A gateway that is gone makes the nodes behind it unreachable at the
    first call, not when their access is built, so that a status reads and
    a deploy brings it back. A plan whose gateway is another than the
    nodes' labels name is refused (their routes stay); naming the default
    one as `gateway` is allowed while deployed.
  - `node_lock` passes over nodes behind a gateway to avoid: the lock's
    session would end when the gateway is made again.
  - `prepare` sets each node's MTU (`set_mtu`: now, and `mtu` in
    `/etc/network/interfaces`, which Proxmox keeps when it rewrites the
    file at a start) and the gateway's nftables and `ip_forward`
    (`ensure_gateway`). The gateway limits TCP's segment size, since the
    bootstrap's `apt-get install sudo` comes before a node's own MTU.
  - Closed by default (`internet`): without the setting `_GATEWAY` keeps
    the NAT it finds in `/etc/nftables.conf`, so the node itself tells an
    older, open deployment from a new one.
- **Package server** (`lib/package_server.py`): the gateway serves
  `layout.SHARED_FOLDER` and Debian's archive on its private address.
  - `NodeAccess.repository` is set for the gateway and the nodes behind
    it, one `PackageServer` for all; `vm_install.upload_package` delivers
    through it and falls back to a copy over SSH.
  - `NodeAccess.debian` is the archive `apt` is pointed at (`lib/debian.py`),
    also before the bootstrap installs `sudo`. Proxmox's Debian template
    names the security archive without a folder
    (`http://security.debian.org`), and `apt-get update` only warns of an
    index it does not get (`APT::Update::Error-Mode=any` fails).
  - Its nginx is a unit of its own (`dba-packages`):
    `nginx.service` is the Workbench's and is disabled with it.
  - Not below `/var/lib/mariadb-dba`, which is 0700 of the admin user.
  - `LayeredStorage` puts it behind each user's own repository there.
  - nginx answers 502, not its kept copies, while the gateway resolves no
    names: an update then has to wait.
  - Live: `test_a_set_on_a_private_network_behind_the_management_node`
    (`--proxmox`, ~3.5 min; `DBA_TEST_PROXMOX_NETWORK`, default `dbanet`),
    with a port of its own as `jump_host` where `DBA_TEST_PROXMOX_JUMP` is
    set.
- **Security updates** (`lib/os_updates.py`, the target's `os_updates`, on
  without it): `prepare` ends with `NodeProvider._keep_updated`, whose
  failure is a `not_applied` entry, never the deploy's.
  - Debian's `unattended-upgrades`, run by a timer of ours; Debian's own
    timers stay, with `APT::Periodic` set to 0 in our settings file. That is
    written before the package, which would switch them on.
  - `first_of`: a set's last database member runs at about 01:00, the others
    from 05:00 and only while its server answers a login, refused or not: a bare TCP connection counts against
    `max_connect_errors` (100) and would get the node blocked. Nodes outside a set's
    database members wait for nobody.
  - The timer is not `Persistent`: after an outage a whole set would update
    at once at boot, and a changed time could start a run during a deploy.
  - Only `overdue` is a finding. The state is written before the package is
    installed, so a node whose setup fails becomes overdue as well.
  - Hetzner's Debian image names `mirror.hetzner.com` beside Debian's servers,
    which `lib/debian.py` leaves alone, and brings `unattended-upgrades`:
    `os_updates: false` leaves that on, with Debian's own times.
  - An update of `libc6` re-executes systemd, which ends a waiting
    `systemctl start` early: poll the unit's `ActiveState` in tests.
  - `restart` and `reboot` are read, not stored (`_STALE`): replaced files
    below `/usr` in the `/proc/<pid>/maps` of our running `dba-*` units, and
    `/run/reboot-required`. A run restarts those units itself, but for
    `_LEFT_RUNNING`.
- **`update_os`** (`lib/cluster/update_os.py`): `Members` stands in for an
  `upgrade.Upgrade` in the kinds' `upgrade_set` hook, so the order, the
  switchover and the majority checks are the rolling upgrade's.
  - A container has its host's `boot_id`: `boot()` adds the start time of
    process 1.
  - After a reboot only what ran before it is waited for; a component stopped
    on purpose stays so.
  - `_TAKEN_OUT` marks a node whose server a run has stopped. A server down without the mark is someone's, and
    its set is left alone: the kinds' rolling order would start it.
  - Rebooting during a daily run would cut `dpkg` off: `_let_finish` waits for it.
  - The lock is a file on the management node and survives its reboot; only
    the session to it is lost, so `_run_locked` tries its release twice.
  - Run by `manager_service`, whose own node reboots last:
    `_HANDOVER` leaves the history record and the lock to
    `deployments.finish_update_os`, which the service calls at its next start
    from `restart.json`. A node that hosts a database server too is refused.
  - `restart_window` (`manager_service.Window`): one run per window, kept on
    disk, or a node still asking for a reboot would reboot again and again.
  - `engine.read` reads it with a node's component states.
- **Package repository** (`lib/packages/`, design and decisions in
  [package-repository.md](../../docs/package-repository.md)). Built: layout
  and listing (`layout.py`; what is there follows from the paths, no
  manifest), folder and S3 storage (`storage.py`, `s3.py`: own SigV4 over
  `httpx2`, as the shell has no boto3), `add` and `verify` (`service.py`),
  the machine's settings (`settings.py`, `packages.json` beside the
  deployment records; damaged settings are an error, never the defaults).
  Shell functions `dba.set.packageRepository`, `dba.get.packages`,
  `dba.change.packages`. No MCP tools of its own (user decision, to keep
  the tool count low): `dba.get_topology` details `packages` and
  `package_updates`, `dba.run_action` actions `*_packages`
  (`service.ACTIONS`, apart from `options.ACTIONS`: no target, no lock).
  `publishers.py` lists what can be fetched (GitHub's listing with its
  digests, Grafana's own); servers the index names are offered as the index
  has them, so that a deploy does not replace a fetched one. An agent's
  fetch above 2 GB is asked (`PolicyRequest.large`). Settings:
  `mcp setup --setDbaPackageRepository`, `--dbaPackageDownloads`,
  `--dbaPackageRequireChecksums`.
  - With downloads on, a package whose checksum differs from the index's is
    fetched again (a rebuilt release); with downloads off the repository
    decides, and nothing contacts the internet.
  - `-dev.<date>` versions are listed, never the newest, and cannot be
    deployed yet (`parse_version` takes three numbers).
  - The fixture `own_packages` keeps the tests off the user's repository
    and settings; the live ones share `mariadb-packages-tests` beside it. `test_a_node_is_installed_from_a_package_repository`
    (`--proxmox`) deploys with downloads off; the node still uses its Debian
    mirror. S3 was checked live against versitygw.
  - `Repository._cached` keeps single-package units only: a product of
    several files in S3 needs it extended (step 3).
  - Next: Debian's packages as files and `container-base` for sites
    without a mirror; then the GUI.
- **Server packages** (`lib/server_packages.py`, contract section 11 item
  8). The published Linux packages (26.12.2: 11.8.10, 12.3.4, 13.2.1)
  already carry Galera, `wsrep_info`, the state transfer scripts and
  `mariadb-backup` (checked live 2026-12-23; analysis 6.5). The downloader and its index (`lib/sandbox_server_versions.json`,
  written by `tools/update_version`) live here; `mcp_plugin`'s sandbox tools
  reach them through the thin `mcp_plugin/lib/sandbox_servers.py` (ToolError,
  `log_event`, refusal without the dba plugin). Functions take platform keys
  (`LINUX_PLATFORMS` for nodes: a release counts only with packages for both
  architectures): `published_versions`, `newest_series` (never a series the
  index marks with a `"maturity"`, Preview or RC), `package_info`,
  `fetch_package`, `shell_package`, all reading the package repository (next
  point) and downloading into it. The PATH and installed copies are the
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
  - A repository that cannot be read is an error finding
    (`package_repository`), so it stops a deploy before nodes exist;
    `package_without_checksum` and `package_missing` (downloads off, one
    architecture only) are warnings in the plan
    (`deployments._package_findings`).
  - The REST Daemon installer stays in `mcp_plugin` until phase 6: it runs
    the daemon's install script on the user's machine, not what a node needs.
