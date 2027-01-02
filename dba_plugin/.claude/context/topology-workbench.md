# Topology manager: the Workbench

Part of [../PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). `lib/cluster/workbench.py`; the design is in
`docs/topology-manager-analysis.md`, 16.4. The server package, the template made from it and the scripts in both
are `deploy/Debian` and `deploy/Proxmox` of mariadb-shell-workbench. Below, "the template's" scripts and units are
the package's too.

- Two ways it gets on a node, both in the catalogue: `component_packages` (Hetzner, UpCloud) names the product
  a deploy installs on the plain image, `component_images` (Proxmox) the template. `has_workbench` is either.
- From the package: `vm_install.install_workbench` unpacks it to a staging folder, runs the package's own
  `install.sh` and removes both copies. The version is the repository's newest or, without one and with
  downloads on, the newest published (`server_packages.available_version`). Without any, the component is
  `not_applied` and a later deploy installs it. A deploy never changes an installed one's version.
  A publisher that does not answer is also only `not_applied`, and is asked only where a node is to have it.
- The `upgrade` action (`workbench.assess`, `workbench.upgrade`; scope deployment or component `<node>/workbench`)
  installs the package on every vendor, as `install.sh` replaces the whole tree, also a template's. The newest
  version is `server_packages.available_version(newest=True)`, which asks the publisher even where the repository
  has an older one; an install takes the repository's. Where the publisher does not answer, the repository's
  newer one will do (`_newer`). The installed one is read from the tree's `package.json`.
  - Order: package on the node, dump of Keycloak's database (its migration is one-way, and runs at the first start
    after `configure-workbench`), the record marked `unfinished: upgrade`, `install.sh`, `configure-workbench`,
    start, the record as it was. A record so marked keeps the dump it has, as the database may be migrated by then.
  - A deploy completes an upgrade whose version is installed, and keeps the mark where that fails: the way out of a
    version that cannot be configured is an upgrade to a newer one.
  - `configure-workbench` runs without `CERTIFICATE` then, which keeps the kind of certificate the node has.
  - The task upgrades only the Workbenches the user was asked about, as it ends what runs there.
  - It applies nothing of the file but the version: host, users and managers come from the node's record.
  - `management.restart` afterwards, as the managers' service keeps running the shell it started with; its `_LOOK`
    tells (`stale`) by the running program's path, so a deploy restarts it too. Managers
    whose old shell could not manage get the service with the next deploy, whose plan shows it.
- The package brings Debian's `mariadb-server` (for Keycloak), which shares folder, socket and port with a set's
  server: validation refuses `mariadb` and `workbench` in one group where the vendor installs the package.
- Installed means `set-users.sh` and the link `/usr/local/sbin/configure-workbench`, which the install makes last.
- On Proxmox: installed, not configured, in an LXC template. `VENDORS["proxmox"]["component_images"]` names it by its
  start; the provisioner makes a node hosting `workbench` from it, on a host whose template storage has it
  (`_hosts_with`). Where none has it and the node is new or made again by another `size`, the plan has a host
  download it first (a `create` of an `image`, as on containers: `Vendor.image_downloads`/`download_image`, from the
  newest release of mariadb-shell-workbench that holds one, `publishers.image`), and is refused where that cannot be:
  a node deleted first could not be made again. It takes downloads on in the package settings and two
  privileges the token does not have by default. The template is no product of the package repository.
- A deploy runs the template's own scripts: `configure-workbench.sh <host>` with `CERTIFICATE=own`, then
  `set-users.sh`, which alone does for a change of the users: who may sign in, and who manages (Keycloak's
  group `workbench-managers`, exactly the design's `managers`). Who is taken out is out
  at once: the spawner reads `disabled-users` at each request, as oauth2-proxy asks Keycloak only hourly. The
  managers' service (below) asks Keycloak itself for the same reason.
- What was configured is kept in `/etc/mariadb-shell-workbench/deployment.json` on the node (`RECORD`: `host`,
  `users`, `managers`; only its `users` are ever disabled, not those added in Keycloak by hand): written before
  with `unfinished` and everyone who may have got in by then, and last without it. While it is `unfinished`
  the next deploy configures again (the scripts are safe to repeat).
- The host name differs per place, so it is a target setting (`workbench_host`); `deployments._engine_design`
  hands it to the engine as the component's `host`.
- Its units are the template's: nginx, the spawner, and two that podman's generator makes (Keycloak,
  oauth2-proxy). A generated unit cannot be disabled: a stop masks it (once stopped: a masked unit has
  lost its `ExecStop`), a start unmasks it and reloads systemd first. `NodeAccess.service` knows `dba-*` units only, so state, logs and actions
  of this component go through `workbench.py` (`engine.component_handler`). `_look` reads all of it in one
  round trip.
- The state is the worst of the units', so whether there is anything to stop is `Found.down`: one unit down
  hides three that run. A stop clears systemd's `failed`, which a killed unit keeps.
- A kill masks them first, or systemd's restart runs into the stop: the next start fails, or the stop hangs. It
  then removes podman's containers, one of which podman may still take for running.
- Before a stopped one is configured again nginx has to run (`_PREPARE`): the template's scripts reload it.
  Users are added only once Keycloak is ready; `systemctl start` returns before that.
- Another host name configures it again. The login leads back to the new name because
  `setup-keycloak-realm.sh` sets the client's addresses at each run; a template whose script sets them only
  when it makes the realm refuses the sign-in (400) after a change.
- Keycloak takes no user name under 3 characters, and the spawner none that is an account or group of the
  node: `WORKBENCH_RESERVED_USERS`.
- Dropping the component stops it and takes `host` out of the record, which makes it `missing`; its data
  and accounts stay on the node.
- Grafana is at `/grafana/` of the Workbench's name, behind its login. On every VM it serves below that path
  and listens on `VM_GRAFANA_PORT`, below 1024 (`AmbientCapabilities` in its unit): the page has the IDE's
  origin, and a user of the node could otherwise listen in its place. The template's vhost names port and
  path, so both repositories change together. The status gives the tunnel only where no Workbench runs.
- An existing management node is not converted, nor one of an earlier template: `_LOOK` takes it for installed
  only with the newest script a deploy needs (`set-users.sh`). A changed `size` makes it again, from the
  template.
- Never read or show `initial-passwords`; the status's endpoint names the file only.

## Managers drive the deployment

`lib/cluster/management.py` (the deploy's side), `lib/manager_service.py` (the service on the node, unit
`dba-manager`), `lib/manager_client.py` (what the tools of a user on the node do instead of the work).

- Root's alone, in `manager_service.HOME`: an SSH key made on the node, the project file cut down to this
  target, the nodes, the record. The public half is in every node's `authorized_keys`, found by its comment
  `dba-manager`. A deploy does all this last, when the host keys are known; `nodes.json` is written last of
  the files and compared by the next plan, so an interrupted one is repeated.
- `_is_the_nodes` sends a call to the service: one by an id the user has no record of, on a node with the
  socket, not as root. A call with a project file stays the user's own.
- The account comes from `SO_PEERCRED`, never from the request, and `is-manager.py` (in the template) asks
  Keycloak at every call. No answer is a refusal. Only the arguments in `_ARGS` are taken: a path would make
  root read a user's file.
- A shell logs in to a server that `/etc/mysql` names before it runs anything, and the node has one (Keycloak's),
  where only root has an account: the unit passes `--no-defaults`, and the template's `setup-base.sh` takes the
  `socket` line out, or no user's MCP server would start.
- A key of the design's `ssh_keys` is never taken for a management node's, whatever its comment.
- Proxmox VE tells no address of a guest that does not run: the service keeps the one it was given before
  (`Found.addressed`), or a deploy with a node down would lose it.
- `NodeContext` in place of a vendor's context: the listed nodes, the node's own key, private addresses.
  `NodePolicy` refuses deploy, delete and upgrade.
- The client's task repeats the service's, and is made before the service is asked, so that a refusal for too many
  tasks comes before the action starts. A client that goes away leaves the action running.
- Connections are limited per account, or one user could keep the managers out.
- `manager_service` is imported everywhere, also on Windows: `pwd` and `grp` only inside its functions.
- Where the management node does not answer, plan and deploy leave the keys on the other nodes alone: its key
  is not known then.
- The node's shell needs `mysqlsh.open_ssh_session` (not in 26.12.2) and this plugin's `manager_service.py`;
  `_LOOK` checks the latter and `is-manager.py`, and an older node is told in `not_applied`.

## Tests

`test_workbench.py`, `test_management.py` (the service over a real socket); live: `run_tests.py --proxmox -k
workbench`, which needs the template on a host, and `--deploy -k hetzner_management_node` with
`DBA_TEST_WORKBENCH_REPOSITORY` (a folder in the repository's layout with the server package). On Proxmox, for the one on a gateway the private network, and for the
managers' `DBA_TEST_SHELL_PACKAGE`.
