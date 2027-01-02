# Topology manager in dba_plugin: phase 1 analysis

Status: reviewed; phase 2 is built, see the contract's section 11. This
report covers what can be reused, what has to be built, the proposed
interfaces, and the risks.

Sources read: `dba_plugin` (this repo), `mariadb-operator` at commit `42cd9893`
(2026-11-25, tag `mariadb-cluster-26.10.2`, MIT), `mariadb-shell` (sandbox
plugin, release workflows, bundled Python, libssh code, task manager),
`rest-daemon`, and `vscode-extension` (Deployments view, modeler canvas).

## 1. Summary

The goal is a set of MCP tools through which DBAs, working in the GUI, and
agents fully drive the setup, monitoring and management of whole MariaDB
topologies. The GUI and agents use the same tools, and nothing can be done
only by one of them (4.5).

Behind the tools is one engine that deploys and manages MariaDB async
replication and Galera topologies on containers and on cloud VMs, optionally
with REST Daemons behind nginx.

### Purpose and scope

This work is for developers and DBAs who need to see how an application
behaves on a clustered MariaDB setup: what a switchover does to open
connections, how the application copes with replica lag or a lost Galera
node, how a rolling upgrade looks from the client side. The topologies are
therefore modeled on real-world layouts, on a laptop in containers or on
cloud VMs when the test needs real networks and real machines.

It is a test and development tool, and the design choices follow from that:
failover is triggered by a person, there is no routing layer for SQL
clients, and one OS image is supported. Systems that carry production data
belong on MariaDB Cloud, which operates, monitors and supports them. The
same project file can name a MariaDB Cloud target (4), so a design that was
tested here has a direct path there.

Clusters deployed with these tools are not a supported production platform.
Anyone who runs them beyond testing does so at their own risk, with
community support.

This work is open source and ships in the VS Code extension and the MariaDB
Shell Workbench. It is built so that the same plugin and the same MCP tools
can also run on a central, dedicated host that serves several users under
stricter rules (17). This plan does not build such a host; it makes sure
nothing here stands in its way.

The main findings:

- **The operator's cluster logic is tied to Kubernetes, not to SSH.** About
  2,900 lines of it are pure logic or SQL and port almost line by line, with
  their tests. About 2,600 lines are control flow whose algorithm we keep
  while Kubernetes objects (pods, StatefulSets, Jobs, status fields) are
  replaced by our node access layer. The rest is not needed.
- **The operator's sidecar agent and init container are not needed.** They
  exist because an operator cannot reach into a pod. Node access (run a
  command, copy a file) does the same work directly.
- **Our Linux sandbox server packages can run both topologies.** Since
  `mariadb-shell` PR #252 (merged 2026-12-22) they carry Galera, the Galera
  library, `mariadb-backup` and the `mariadb` client (6.5). They reach users
  with the first release built after that PR.
- **The existing vendor contract is a good provisioner base**, with three
  gaps: no vendor without an API key (needed for containers), no creation of
  Hetzner placement groups, and no UpCloud firewall or server-group support.
- **A topology is a project file in git.** Deploying compares the file with
  what exists and completes the difference. That gives resume after a partial
  failure, a "proposed changes" view, and team use, without a stored step log.

Decisions already taken with the project owner:

| Topic | Decision |
|---|---|
| Scope | Test and development clusters for developers and DBAs; production runs on MariaDB Cloud |
| Operator logic | Port the algorithms from Go to Python |
| Server packages | The regular Linux sandbox packages, which carry the cluster tools since `mariadb-shell` PR #252; no separate flavor |
| Failover | Operator- or GUI-triggered only; checks exposed so a monitor can follow later |
| SSH | Extend the shell's C++ libssh with remote commands and file copy |
| Container images | Built locally through the Docker API from our tarballs |
| Topology definition | A project file checked into git, opened by the Topology editor |
| REST Daemon routing | The daemon gets basic primary routing back, so a switchover needs no config rewrite |
| Commercial components | Customers who register their commercial download key get MariaDB Enterprise Server packages in place of the sandbox packages, and can also deploy MaxScale and the new Raft-based Galera cluster |
| Monitoring | An agent of open-source collectors on every node; collector, Prometheus and Grafana on a management node; the Workbench is the management UI (16) |
| Existing deployments | Importing running servers is planned for later and is not part of this plan; the design keeps the way open (17.5) |
| Hosting | Built for the extension and the Workbench, where a developer's agents may create everything; the same tools must also run on a central host with stricter rules for agents (17) |
| Management node rights | It runs every action on its deployment except creating or deleting VMs, with its own SSH key; no vendor API key leaves the user's machine (16.4) |
| nginx | A dedicated node group balancing across REST Daemons, which sit on the database nodes or on dedicated nodes |

## 2. What dba_plugin has today

- A vendor contract (`dba_core/lib/vendor.py`): per object type a vendor
  implements `_list_`, `_info_`, `_create_`, `_update_`, `_delete_`,
  `_status_`. Objects are uniform dicts with `state`, labels and addresses.
- Create, update and delete run as background tasks (`lib/operations.py`),
  one task per object, with polling and cancel.
- Settings are declared as fields with validation and dialog metadata
  (`lib/settings_fields.py`).
- Label filtering by tags and by project (`dba_project`).
- Hetzner: VMs, volumes, networks, firewalls, load balancers, SSH keys, DNS.
  VMs take `user_data`, `networks`, `firewalls` and a `placement_group`.
- UpCloud: VMs, volumes, networks, load balancers, object storage.
- MariaDB Cloud: managed services, with the "free object" gate for agents.

Gaps that matter for clusters:

| Gap | Where | Needed for |
|---|---|---|
| A vendor always needs an API key | `lib/api_keys.py`, `operations._shared_vendor` | The container vendor has none |
| Hetzner placement groups can be named but not created | `vendor_hetzner/vendor.py` | Spreading nodes across hosts |
| UpCloud has no firewall support (rules belong to a server there) | `vendor_upcloud/vendor.py` | Keeping cluster ports private |
| UpCloud server groups (anti-affinity) are not implemented | `vendor_upcloud/vendor.py` | Spreading nodes across hosts |
| One task per object; nothing groups objects | `lib/operations.py` | A cluster deploy spans many objects |
| The package downloaders live in `mcp_plugin` (`sandbox_servers.py`, `restd_install.py`) | `mcp_plugin/lib/` | `dba_plugin` cannot import from `mcp_plugin`; they must move to a shared place. Done for the server packages (`dba_core/lib/server_packages.py`); the REST Daemon's follows with phase 6 |

## 3. The operator: what to reuse

### 3.1 How the operator works, in our terms

- **Replication.** Every node gets the same config (binlog on, GTID,
  `server_id` from its index, replica-side semi-sync on everywhere), so any
  node can become primary. A switchover is eight ordered phases
  (`pkg/controller/replication/switchover.go`): lock the primary with a read
  lock, set it read-only, wait until the replicas reach its GTID position,
  configure the new primary, connect the other replicas to it, turn the old
  primary into a replica, reconcile semi-sync, lift read-only on the new
  primary.
- **Failover candidate.** `failover.go` picks the replica with the highest
  GTID position among those that are ready, have both replication threads
  running, and have no unapplied events in the relay log. This is the check
  our safety rule asks for.
- **Galera recovery.** `pkg/controller/galera/recovery.go` and
  `recovery_status.go`: read `grastate.dat` on every node; if a node is marked
  safe to bootstrap with a valid sequence number, use it. Otherwise stop all
  nodes, run `mariadbd --wsrep-recover` on each, and bootstrap from the node
  with the highest sequence number. Nodes with a zero UUID and sequence -1
  are skipped (they need a full state transfer). Then restart the others one
  by one, waiting for each to be synced.
- **Rolling update.** `internal/controller/mariadb_controller_update.go`:
  replicas first, one at a time, each waited for; then a switchover; then the
  old primary.

### 3.2 Port map

Group A ports almost literally, with the upstream unit tests translated into
table-driven Python tests. Group B keeps the algorithm and replaces Kubernetes
calls with node access and our own status object.

| Upstream (Go) | Lines | Group | Becomes |
|---|---|---|---|
| `pkg/replication/gtid.go` | 269 | A | `cluster/gtid.py` (parse, compare, merge by domain) |
| `pkg/galera/recovery/recovery.go` | 256 | A | `cluster/galera_state.py` (`grastate.dat`, `--wsrep-recover` output) |
| `pkg/galera/config/*.go` | 516 | A | `cluster/galera_config.py` (the `[mariadb]`/`[sst]` file, provider options) |
| `pkg/controller/replication/config.go` | 174 | A | `cluster/replication_config.py` |
| `pkg/sql/sql.go` (replication and Galera parts) | ~900 of 1,305 | A | `cluster/node_sql.py` (the statements; the transport is ours) |
| `pkg/controller/replication/failover.go`, `relay_log.go` | 227 | A | `cluster/async_failover.py` |
| `pkg/controller/galera/recovery_status.go` | 281 | A | `cluster/galera_recovery_state.py` (bootstrap source rules) |
| `pkg/controller/replication/switchover.go` | 480 | B | `cluster/async_switchover.py` |
| `pkg/controller/replication/topology.go`, `controller.go`, `primary.go`, `semi_sync.go`, `gtid_strict_mode.go` | ~1,230 | B | `cluster/async_topology.py` |
| `pkg/controller/galera/recovery.go`, `controller.go`, `init.go` | ~1,190 | B | `cluster/galera_recovery.py`, `cluster/galera_bootstrap.py` |
| `cmd/init/galera.go`, `cmd/init/replication.go` | 367 | B | Folded into the above (ordered first start, cleanup of a failed state transfer) |
| `internal/controller/mariadb_controller_update.go` | 415 | B | `cluster/rolling.py` (restart and upgrade order) |
| `pkg/agent/handler/replication/probe.go`, `galera/probe.go` | 360 | B | `cluster/health.py` |
| `internal/controller/mariadb_controller_replica_recovery.go` | 493 | B | `cluster/async_provision.py` (rebuild a broken or new replica) |

Upstream tests to translate: `gtid_test.go` (319), `recovery_test.go` (615),
`galera/config/config_test.go` (842), `replication/config_test.go` (622),
`recovery_status_test.go` (1,720), `primary_test.go` (228).

MaxScale is ported in its own phase; see 9. The operator configures it
through MaxScale's REST API, so `pkg/maxscale/` (1,265 lines: the API client
and the config) is group A and `internal/controller/maxscale_controller.go`
(1,761 lines) is group B.

Not ported: Kubernetes object builders, CRDs and webhooks, the agent HTTP
server, point-in-time recovery, certificates through cert-manager,
multi-cluster replication, metrics exporters, SQL resources as code. The
automatic failover trigger (`pod_replication_controller.go`) is not ported
now; its delay-then-pick-candidate logic is the model for a later monitor.

### 3.3 Staying in step with upstream

This is a translation, not a fork, so a sync is a reviewed diff and not a
merge (the difference to `mariadb-shell-agent`).

- `cluster/operator/UPSTREAM`: the upstream commit and tag the port matches.
- `cluster/operator/PORTMAP.json`: each Python module with the Go files and
  functions it was ported from.
- Every ported function carries a marker comment naming its source, for
  example `# operator: pkg/replication/gtid.go ParseGtid`.
- `tools/operator_port/check.py`: fetches upstream and prints, per Python
  module, the diff of its mapped Go files since the pinned commit. It also
  lists new and removed files in the watched folders, so new upstream logic
  is not missed.
- A sync is one pull request: port the reported changes, translate changed
  tests, move the pin.
- License: the operator is MIT, which is compatible with this repo's GPLv2.
  Ported files keep the upstream copyright notice, and the third-party
  notices list the operator.

## 4. Proposed architecture

```
Interface      dba functions, MCP tools, Topology editor   (project file + target)
Engine         cluster/*   written only against Node and NodeAccess
Node access    SshAccess (libssh) | ContainerAccess (engine API) | FakeAccess (tests)
Provisioner    NodeProvider over the vendor contract: Hetzner, UpCloud, container vendor
```

MariaDB Cloud is attached at the interface only, as the target for
production: it needs no node access and no engine, because the service
operates the cluster itself. Each target reports
capability flags (for example `switchover`, `failover`, `add_node`,
`rolling_restart`, `upgrade`, `backup`, `rest_daemon`); a command a target
does not support is refused with a message naming what it does support.

### 4.1 Provisioner

A `NodeProvider` turns "this design on this target" into resources and a
uniform node list. It is one generic class over the vendor contract, not one
per vendor, so Hetzner and UpCloud keep their code unchanged.

```python
class NodeProvider:
    def plan(self, design, target) -> list[Change]      # what is missing or extra
    def apply(self, changes, task) -> None              # create or delete, labeled
    def nodes(self, deployment_id) -> list[Node]        # found by label
    def destroy(self, deployment_id, keep_volumes=True) -> None

Node = {id, name, group, components, private_address, public_address, state, labels}
```

Containers become a vendor plugin, `vendor_container`, implementing the same
contract with the object types `containers`, `volumes` and `networking` in a
new feature set. The core learns that a vendor can work without an API key.

Every resource carries labels, so state can be found again and cleaned up:
`dba_project` (existing), `dba_deployment` (deployment id), `dba_set`
(database set, see 5), `dba_group`, `dba_node` (stable node name),
`dba_components`, `dba_design` (revision of the design last applied).

### 4.2 Node access

```python
class NodeAccess:
    capabilities: frozenset
    def run(self, argv, *, stdin=None, env=None, timeout=None) -> Result
    def run_offline(self, component, argv, *, timeout=None) -> Result
    def put_file(self, path, data, *, mode=0o600, owner=None) -> None
    def get_file(self, path) -> bytes
    def service(self, component, action) -> None        # start, stop, restart, status
    def logs(self, component, *, lines=200) -> str
```

- `run_offline` runs a command against a component's data while it is
  stopped. Galera recovery needs it for `mariadbd --wsrep-recover`. Over SSH
  it is a plain command. On containers it is a one-off container on the same
  volume, which is what the operator's recovery Job does.
- `service` is systemd on VMs and container start/stop on containers.
- Secrets are passed on stdin or as files with mode 0600, never in `argv`,
  and `Result` output is scrubbed before it reaches a task message.
- **Engine SQL goes through node access too**: the local client on the node,
  as the local root account authenticated by the Unix socket. The engine then
  needs no stored database password, and SQL reaches private-only nodes the
  same way commands do. Decided in the contract, section 10.1; see risk 4 in
  section 13.

### 4.3 Engine

- Written only against `Node` and `NodeAccess`. Unit tests use `FakeAccess`
  with scripted answers, so the switchover, failover and recovery logic is
  tested without any node.
- Every operation is a task with stages (the shell's task manager), and each
  stage is safe to repeat.
- **Role discovery from the cluster itself.** The engine keeps the writer as
  the only node with `read_only=OFF`: the primary in async replication, the
  single writer in Galera. The current writer is then a fact any client can
  read from the nodes, which is also what the REST Daemon's routing needs.
  This convention has to be agreed with the REST Daemon work.

### 4.4 Interface

One command set, with the project file and a target name as parameters.

Terms: a **topology** is the design in the project file. A **deployment** is
one topology deployed to one target. The commands and tools use
"deployment", not "cluster", because an async replication setup is not a
cluster and is managed the same way. "Cluster" in this report stands for
either kind.
The table lists what can be done, not one function each: 4.5 groups these
commands into a few MCP tools.

| Command | Does |
|---|---|
| create / edit / validate topology | Writes and checks the project file |
| plan deployment | Shows the difference between the file and what is deployed |
| deploy | Completes that difference (create, add or remove nodes, change settings) |
| get deployment status, list deployments | Live state from labels and nodes |
| switchover, failover | Async: move the primary. Galera: move the writer |
| recover | Galera quorum loss and full-shutdown recovery |
| restart, upgrade | Rolling, replicas first |
| backup | Shell dump to an S3 endpoint |
| delete deployment | With confirmation; see 10 |

Scaling up or down is an edit of the file followed by deploy.

### 4.5 MCP tools

Requirement: every function of this work is reachable through MCP tools. The
tools drive everything: the Topology editor and the Deployments view call
them, and so do agents. Nothing is available to the extension only through a
private path. The one exception is metric series for charts, which a client
reads from the Prometheus query interface (17.4); a tool call per chart
refresh would be the wrong transport.

The number of tools has to stay small, because the server already publishes
many and some harnesses limit how many they accept. The means are the ones
`msm` uses (`mcp_plugin/lib/msm_functions.py`):

- **One tool with an `action` argument** in place of one tool per verb, as
  `msm.edit_schema_diagram` does (create, layout, set, edit, rename, remove).
- **A list of edits applied in order, all or nothing, against a `base_hash`**,
  as `msm.edit_schema` does. One tool then covers every change to the project
  file, and two writers cannot overwrite each other unnoticed.
- **`gui_only` tools** for what only the extension's views need. A server
  started without `--gui` does not publish them, so agents see fewer.
- **The existing task tools** (`task.get`, `task.list`, `task.cancel`) for
  following an operation. No cluster-specific task tools.

Proposed set, for review. Four tools cover the table in 4.4, the node-level
commands and the views of 15:

| Tool | Kind | Covers |
|---|---|---|
| `dba.get_topology` | read-only | The project file: design, targets, layouts, validation findings, its hash; components locked for lack of a download key |
| `dba.edit_topology` | write | `action` create, edit or set. Edit takes a list of edits (add, change or remove a group, target, option or team key; move figures) and the `base_hash` |
| `dba.get_deployment` | read-only | Without a deployment: the list. With one, by `detail`: status (overall state, nodes, components, writer), plan (difference to the file), resources (15.3), history (15.2, item 3), logs of a component |
| `dba.run_action` | destructive, starts a task | `action` deploy, switchover, failover, recover, restart, upgrade, backup; and for one node: stop, start, restart, kill, rebuild; and delete, with the confirmations of 10. The destructive hint applies to every action (changed 2026-12-29: delete was a tool of its own, merged to lower the tool count) |

The download key (9.1) is stored like a vendor API key, through the existing
`dba.set_api_key` and `mcp setup`, with no tool of its own.

The tools are generic over what is deployed. Nothing in their names or
arguments says Galera or async replication:

- **Scope.** `dba.run_action` takes an optional `set` and an optional
  `node`. An action applies to the whole deployment, to one database set or
  to one node. With one set, which is all version 1 allows, `set` is left
  out.
- **Status by set.** `dba.get_deployment` reports each database set with its
  kind, state, writer and nodes, then the links between sets (none in
  version 1), then the other components.
- **Actions by capability.** Each set reports which actions it supports
  (4), so `recover` is offered for a Galera set and refused for an async
  one with a message. A later action that moves the primary role between
  linked sets is one more `action` value, not a new tool.

The dba shell functions mirror these tools one to one. The exact arguments
and answers are fixed in phase 2, before any engine code, and are the
contract the extension and agents build on.

## 5. The topology project file

One JSON file per topology, for example `shop.topology.json`, with a format
version, stable ids and sorted keys so diffs stay small. It is edited through
dba tools, as MSM projects are, so the shell validates every change and the
editor and agents get the same rules.

What is in the file:

- **Design.** Database sets, links, server version, node groups and
  options. A **database set** is a set of MariaDB nodes that replicate with
  each other in one kind: async replication or Galera. The kind belongs to
  the set, not to the topology. A node group has a count and the components
  its nodes host: `mariadb`, `rest_daemon`, `nginx`, `agent` (the
  monitoring agent), and on the management node `monitoring`, `workbench`
  and `garbd` (16); a group that
  hosts `mariadb` or `garbd` names its set. The design names no primary, so a failover never
  changes the file.
- **Links** between database sets are reserved for a later version: async
  replication from one set to another, as MySQL InnoDB ClusterSet connects
  clusters. Version 1 of the format accepts exactly one set and no links,
  and validation says so. The file, the labels and the tools already carry
  the set, so several linked sets need a new format version and new engine
  modules, not a new interface.
- **Targets.** Named targets, each holding only target-specific settings
  (vendor, location, sizes per group, network range, allowed SSH sources).
  One design deploys to `local` on containers and to `test` on Hetzner, and
  can name a MariaDB Cloud service as its production target.
- **Layout.** Positions of the figures in the editor. Zoom and scroll stay in
  the workspace, as in the schema modeler.
- **Deployment record per shared target.** Deployment id, vendor project and the
  design revision last applied. It lets a colleague's shell find the
  deployment; it is not a status.
- **Team SSH public keys** for the nodes.

What is never in the file:

- Live state (current writer, addresses, health). It is read from labels and
  from the nodes.
- Secrets. Passwords and API keys stay in each person's secret store.
- Local container deployments. They exist per machine, so their record goes
  into a git-ignored sidecar file next to the project file.

The two REST layouts the design must express:

```
A: daemons on the database nodes        B: dedicated daemon nodes
  group db    x3  [mariadb, rest_daemon]   group db    x3  [mariadb]
  group proxy x1  [nginx]                  group rest  x4  [rest_daemon]
                                           group proxy x1  [nginx]
```

Consequences:

- **Deploy is "compare and complete".** It resumes after a partial failure
  because it always starts from what exists.
- **Review is the plan.** The difference between the file's revision and the
  `dba_design` label is the "proposed changes" view.
- **Concurrent deploys need a lock on the deployment**, not in git. Decided
  (contract 10.2): a lock file created atomically on the cluster's first node;
  for the very first deploy the uniquely named network is the gate.

## 6. Container backend

### 6.1 Talking to the engine

- Direct HTTP to the Docker Engine API with the bundled `httpx2`. Unix
  sockets work today. **Windows named pipes do not**: `httpcore2` refuses
  them, so a small custom network backend on `pywin32` (already bundled on
  Windows) is needed. This is unproven and is the first thing to build in
  phase 3.
- Endpoint discovery, in order: explicit setting; `DOCKER_HOST`; the active
  Docker context (`~/.docker/config.json`, then the context's `meta.json`);
  known defaults:

| Platform | Defaults tried |
|---|---|
| Linux | `/var/run/docker.sock`, `$XDG_RUNTIME_DIR/docker.sock`, `$XDG_RUNTIME_DIR/podman/podman.sock` |
| macOS | `~/.docker/run/docker.sock`, `~/.colima/default/docker.sock`, `~/.rd/docker.sock`, the Podman machine socket, `/var/run/docker.sock` |
| Windows | `npipe:////./pipe/docker_engine`, `npipe:////./pipe/podman-machine-default` |

- `tcp://` endpoints with TLS are supported. `ssh://` endpoints are out of
  scope for now.
- The runtime interface stays small (ping, info, images, containers, exec,
  volumes, networks) and capability-flagged, so Apple `container` could be
  added later.

### 6.2 Preflight

From `/_ping` and `/info`: engine reachable, Linux container mode (Docker
Desktop on Windows can be in Windows mode), architecture, memory against what
the design needs, and conflicts on the ports to be published. Each failure
names the cause and the fix.

### 6.3 Resources

- One network per cluster, named volumes for data directories, stable node
  names, all labeled as in 4.1.
- **A node is a group of containers sharing one network namespace**, one
  container per component. Layout A is then a `mariadb` and a `rest_daemon`
  container on one address, as in a Kubernetes pod. No process supervisor is
  needed inside an image.
- The server is the main process of its container, so engine logs and restart
  behavior work as users expect.
- Only nginx publishes a port to the host by default; database ports are
  published on request.

### 6.4 Images

- Built on the user's engine through `POST /build`: a slim base image plus
  the checksum-verified Linux sandbox server tarball (6.5) and, for REST
  nodes, the REST Daemon tarball. Tagged by versions and a content hash, for
  the engine's architecture. Both tarballs exist for amd64 and arm64.
- Base image: `debian:13-slim`, the base of the shell's MCP server image. The
  tarballs need glibc 2.34 or later.
- nginx uses the official image.
- The image installs the tools the Galera state transfer calls and the
  tarball does not ship: `socat`, `iproute2`, `rsync` and `openssl` (6.5).
- To verify in phase 3: that the local root account works over the socket in
  the image. Library dependencies are settled: the tarball needs only glibc
  and the GCC runtime libraries (6.5).

### 6.5 Server packages

`mariadb-shell` PR #252 (merged 2026-12-22) added the cluster tools to the
regular Linux sandbox server packages, amd64 and arm64. The package name and
the server index are unchanged, so the downloader needs no change. macOS and
Windows packages are unchanged; clusters are Linux only.

What the Linux package now carries:

| Part | Use here |
|---|---|
| `mariadbd` built with `WITH_WSREP=ON` | Galera nodes; `--wsrep-recover` for recovery (3.1). With `wsrep_on` off, the default, a sandbox behaves as before |
| `lib/libgalera_smm.so`, Galera 26.4.27 from MariaDB's fork, pinned | `wsrep_provider=<package>/lib/libgalera_smm.so`. Built against the bundled OpenSSL; needs only glibc and the GCC runtime |
| `wsrep_sst_mariabackup`, `wsrep_sst_rsync`, `wsrep_sst_backup`, `wsrep_sst_common` | Galera state transfer |
| `wsrep_info` plugin | `WSREP_MEMBERSHIP` and `WSREP_STATUS` tables, a node's view of its cluster, for status (`cluster/health.py`) |
| `mariadb-backup`, `mbstream` | Seeding async replicas (11); the `mariabackup` state transfer |
| `mariadb` client | Engine SQL through node access (4.2) |
| `mariadb-upgrade`, `mariadb-check` | Rolling upgrade (11) |

Tested in the PR: a three-node Galera cluster in containers and across
hosts, with joins through `mariabackup` and `rsync` state transfers,
incremental transfer after a stopped node, `--wsrep-recover` reporting the
recovered position, a killed node with the other two keeping quorum, and a
`mariadb-backup` stream restored on a second server.

Consequences for this work:

- **Availability.** The published 26.12.2 Linux packages carry it: checked
  on 2026-12-23 on arm64 for 11.8.10, 12.3.4 and 13.2.1 (`libgalera_smm.so`
  26.4.27, `wsrep_info`, the `wsrep_sst_*` scripts, `mariadb-backup`), with
  a three-node Galera set in containers.
- **State transfer method: `mariabackup`.** An `rsync` transfer to a node
  running as root fails on 11.8.10, 12.3.3 and 13.1.1 (server bug
  MDEV-40688, fixed on the branches, not yet released). The engine sets
  `wsrep_sst_method=mariabackup`, which works as root and as a non-root
  user. `wsrep_sst_mysqldump` is not shipped, because the package has no
  `mariadb-dump`.
- **Tools on the node.** The transfer scripts call `socat`, `ss` (`iproute2`),
  `rsync` and, for encrypted transfers, `openssl`. The container image and
  the VM install step provide them (6.4, 7).
- **Accounts.** The bundled client and `mariadb-backup` have no `ed25519`,
  `parsec` or `caching_sha2_password` client plugins. The engine's local
  account and the state transfer account use `unix_socket` or
  `mysql_native_password`, which fits 4.2.
- **No arbitrator in them.** `garbd` is a package of its own, built in
  `mariadb-shell-topology-components` (12, 16.2). Without that package in the
  package repository, an arbitrator in the design is left out with a warning.
- **Not yet tested:** an encrypted state transfer, and the x86 package on a
  real host (its CI build and dependency check pass).
- **Galera updates.** The release process checks for a newer Galera release
  and asks whether to move the pin; moving it rebuilds every series.

## 7. VM backend

- **Reuse.** Nodes, volumes, networks and firewalls are created through the
  existing vendor functions and tasks. No vendor code is duplicated.
- **Private cluster traffic.** Replication (3306) and Galera (4567 TCP and
  UDP, 4568, 4444) listen on the private address only, and firewall rules
  allow them only from the cluster's range. This needs UpCloud firewall
  rules, which are per server there.
- **Host spreading.** Hetzner spread placement groups and UpCloud
  anti-affinity server groups, both to be added. A vendor without it reports
  the capability as missing and the deploy says so.
- **Node reachability, a decision for review.** The simple first version
  gives every node a public address whose firewall allows only SSH from the
  target's listed sources (and 443 on nginx). Nodes can then fetch OS
  packages, and no jump host is needed. A stricter variant, closer to how
  such a system is laid out for real, has private-only database nodes behind
  a jump host and a NAT route; the libssh work can cover the jump because the existing tunnel code
  already forwards connections. Recommendation: build the simple version
  first and design the file so the strict one is a target setting.
- **Install.** A small cloud-init creates the admin user and SSH keys.
  Everything else is done through node access in repeatable steps: copy the
  tarballs from the user's machine (downloaded and verified once, cached),
  unpack, install `socat`, `iproute2`, `rsync` and `openssl` from the OS
  packages (6.5), write the config and our own systemd units. The tarballs
  ship no units. Monitoring and the other management services run on the
  management node (16).
- **Partial failures.** Covered by "compare and complete": a rerun creates
  what is missing, and delete finds everything by label.
- **OS image.** One supported image to start with. Proposal: Debian 13 on
  both vendors, matching the container base; availability at UpCloud is to
  be verified.

### 7.1 Proxmox VE

A Proxmox VE cluster is the user's own hardware, reached through its API
with a token whose rights are limited to one resource pool (the vendor's
README lists the grants). Its nodes are unprivileged LXC system containers
from Proxmox's Debian 13 template: whole Debian systems with systemd,
reached over SSH, so the install of 7 applies unchanged. VMs follow as a
second kind of the same object type. Why containers first, and the tests
behind it (Galera in unprivileged containers, a benchmark against a VM), are
in the vendor's README. A cluster offers two layouts, a setting of the
target, like the strict variant above.

**LAN layout (built first).** Every node is on the bridge of the user's
network (`vmbr0`) and has an address there: by DHCP, or a fixed one from
the range stored with the API key (`--dbaAddressRange`), with the bridge's
prefix and gateway. The user's machine reaches every node directly. Nodes
fetch OS packages through the LAN's router. Cluster traffic crosses the LAN;
nothing but the LAN's own firewall restricts it. This suits a homelab, and
it is what the provisioner supports first.

**Private layout (with the management node, 16).** Built, but for the
Workbench template and the API key below. Closer to how a
cluster is run for real: only the management node is on the user's
network, and everything it drives sits on a network inside the cluster.

- **The network.** A Proxmox SDN zone of type VXLAN spanning the cluster's
  nodes, with one VNet and one IPv4 subnet, such as `10.240.0.0/24`. A
  zone of type Simple is not enough: it connects guests on the same node
  only, and a Galera cluster spreads its nodes over hosts. A VXLAN zone has
  no DHCP and no route out, so the plugin gives every node a fixed address
  from the subnet (the same code as the LAN range), and the guests' MTU is
  set to the zone's (VXLAN adds 50 bytes: 1450 on a 1500 network). One
  VNet serves every deployment on the cluster; a VNet per deployment, for
  isolation between them, is a later option.
- **Created once, by an administrator.** Creating a zone, a VNet and a
  subnet and applying them (`PUT /cluster/sdn`) needs `SDN.Allocate` and
  `Sys.Modify`, beyond the limited token. As with the pool and the
  templates, a setup step with the administrator's token creates them, and
  the limited token gets `SDN.Use` on `/sdn/zones/<zone>/<vnet>`
  (`dba.vendor.proxmox.createPrivateNetwork`).
- **The management node is the gateway.** Its container has two network
  devices: one on the LAN bridge, with an address from the LAN range, and
  one on the VNet, whose address there is the other nodes' gateway: any
  free one, since several deployments share the subnet, and the same again
  when the node is made again. Nothing on the LAN can route in, and the
  database nodes reach nothing outside: they get their packages, Debian's
  too, from the repository it serves ([package-repository.md](package-repository.md),
  section 6). With the target's `internet` on it forwards and masquerades
  their traffic out (nftables). It is the jump
  host for SSH (the tunnel code already forwards connections), and SQL
  clients on the user's machine reach the servers through a tunnel over
  it. Forwarding and nftables work in an unprivileged container (checked
  live, on a host whose NAT modules were not loaded before).
- **The packet size.** Proxmox sets a VNet's MTU on the host's side of a
  container's device only, so each node sets its own before anything is
  installed on it; the gateway limits the TCP segment size of what it
  forwards, so that a node's first downloads work before that.
- **The Workbench template.** The management node starts from an LXC
  template: Debian 13 with the Workbench installed, configured by one
  command in the container. The script that builds it is
  `mariadb-shell-workbench/deploy/Proxmox/build-template.sh`; publishing it
  is open. The services of 16.3 are not in it, as a deploy installs them.
  An administrator puts it in the template storage of at least one host; the
  deploy makes the management node there, and refuses where no host has it.
  Once it is published, the API can download it (`download-url`, which needs
  `Datastore.AllocateTemplate`). Giving the node the project file and its own
  SSH key (16.4) is open.
- **Who holds the API key (open, for review).** 16.4 keeps every vendor
  API key on the user's machine, so the Workbench cannot create or delete
  nodes. On Proxmox the API is inside the user's network and the token is
  limited to one pool, so the target may allow the management node to hold
  the limited token as well, and the Workbench then runs everything,
  including scaling. Proposal: an opt-in target setting, off by default,
  so the rule of 16.4 stays the default everywhere.
- **Fault domains.** The management node runs on one host. Losing it
  loses the gateway and the jump host, not the database: replication and
  Galera traffic stay on the VNet. With three hosts and three database
  nodes, `garbd` has no host of its own and is not placed (16.2).

## 8. REST Daemon and nginx

Facts from the daemon's code:

- Setup is `mariadb-restd --setup` against one server. The metadata schema
  must already be deployed by the shell. Setup registers the instance in the
  metadata, creates a database account, and writes the config, keyring,
  certificate and start scripts.
- Several daemons can share one metadata schema. Each is a row with its own
  id. **The JWT secret must be the same for all of them**, so the engine
  generates it once per cluster and passes it to every setup.
- Only tarballs are published; there is no runtime image and no deb or rpm.
- The daemon enables authentication only when it serves HTTPS itself, and it
  reads no forwarding headers.
- Its server list is a static round-robin. The planned routing replaces
  that; with it, setup lists all database nodes once.

Design:

- **nginx is its own node group** and the only public entry point.
- **nginx to daemon uses TLS by default**, with certificates from a
  cluster-internal authority the engine creates and distributes. Plain HTTP
  on that hop becomes an opt-in once the daemon has a trusted-proxy setting.
- **Login stickiness is likely needed.** SCRAM login keeps its state (the
  nonce) in the memory of the daemon that started it, so both steps must
  reach the same daemon. Tokens issued afterwards validate anywhere.
  Proposal: nginx routes by client address; to be confirmed with the daemon
  team.
- **Scaling and upgrades.** Adding a daemon is setup plus an nginx reload;
  for a restart the daemon is taken out of nginx first.
- **Health.** Open-source nginx only reacts to failed requests. The daemon's
  status endpoint needs a config section that setup does not write today.
- **High availability of nginx** is optional in the design: two nginx nodes
  behind the vendor's load balancer or a floating address.
- **Public certificate:** user-provided, issued through ACME, or self-signed
  for container tests.

Requests to the REST Daemon project: primary routing (planned), agreement on
the `read_only` convention in 4.3, a trusted-proxy setting, and a published
way to enable the status endpoint at setup.

## 9. Commercial components

Customers who register their commercial download key get three things the
community packages do not cover: MariaDB Enterprise Server packages in place
of the sandbox packages (9.4), MaxScale, and the new Raft-based Galera
cluster. Everything in this section is refused without a registered key, with
a message saying what the key unlocks. The scope in section 1 is unchanged:
these are test and development clusters too.

### 9.1 The download key

- Nothing in the shell, the plugins or the extension handles such a key
  today, so this is new.
- It is a secret like a vendor API key: stored in the shell's secret store,
  set by the user through a dba function or `mcp setup`, never asked for by
  an agent, never printed, and never written to the project file.
- The project file only names components. Validation reports a component
  that needs a key the user has not registered, and the Topology editor shows
  such components as locked.
- Packages are downloaded on the user's machine and copied to the nodes, as
  in 7, so the key never reaches a node, an image layer or a container
  environment.

### 9.2 MaxScale

- **In the design** it is one more component, `maxscale`, that any node
  group can host. It can sit on the database nodes next to `mariadb`, or in
  a dedicated group of one or more nodes. The "nodes host components" model
  in 5 needs no change.
- **What it adds:** a routing layer for SQL clients (read/write split) and a
  monitor that performs automatic failover and rejoin. For topologies that
  include it, this closes risk 1 in section 13 and provides the automatic
  failover this project otherwise leaves out.
- **Who moves the primary.** With MaxScale's monitor active, our engine must
  not run its own switchover underneath it. As in the operator, a switchover
  is then a request to MaxScale, and the engine's own phases are used only
  for topologies without MaxScale. The replication config already suits
  both: every node can be primary or replica.
- **Galera.** MaxScale's Galera monitor picks the writer, which replaces the
  `read_only` convention in 4.3 for those topologies.
- **REST Daemons** can point at the MaxScale listener instead of using their
  own routing.
- **Configuration** goes through MaxScale's REST API, reached through node
  access, ported from the operator.
- **Install:** the vendor's packages on VMs; on containers an image built
  locally from the same packages.

### 9.3 Raft-based Galera cluster

This is a third topology kind next to async replication and Galera. It is not
analyzed yet: the operator has no support for it, and this report was written
without access to its documentation or packages. What is already clear:

- It needs the Enterprise Server packages (9.4).
- Bootstrap, quorum loss and recovery will differ from classic Galera, so the
  ported recovery logic in 3 cannot be assumed to apply. The engine gets
  separate modules for it, behind the same commands.
- A short follow-up analysis is needed before its phase is planned.

### 9.4 Enterprise Server packages

With a registered key, a deployment runs MariaDB Enterprise Server in place
of the community sandbox packages of 6.5.

- **Package source per database set.** The design names it with the server
  version: `community` (the sandbox tarballs, the default) or `enterprise`.
  Validation refuses `enterprise` without a registered key, and offers the
  versions each source has; the version lists differ.
- **What they bring.** Enterprise Server, its Galera library, `garbd`,
  `mariadb-backup` and the client come as packages of their own. `garbd`
  needs no build of ours there (16.2).
- **The key stays on the user's machine.** The packages are downloaded there,
  verified, cached and copied to the nodes (9.1). Nodes get no repository
  configured with the key; the engine installs the copied files with the
  OS package manager.
- **Containers:** an image built locally from the same packages (6.4), like
  MaxScale's. A registry login with the key is not used.
- **Install layout.** System packages install under `/usr`, bring their own
  systemd unit and their own Galera library path, where the sandbox tarball
  is unpacked into a directory of ours with our units (7). The engine reads
  binary paths, the provider path and the unit name from a small per-source
  description, so the rest of the engine does not tell the sources apart.
- **Upgrades** stay within a source. Moving a deployment from community to
  Enterprise packages is not supported in the first version.
- **To verify before phase 6b:** which Enterprise Server versions have
  packages for Debian 13 on amd64 and arm64, and the package names to fetch
  for a server, Galera and `garbd` node.

## 10. Safety

- **Secrets** are never printed or logged; see 4.2.
- **Destroy needs confirmation.** Deleting a cluster requires its name.
  For a cloud target it also requires the vendor project, and the prompt
  lists what will be deleted. Data volumes are kept unless a second,
  separate confirmation asks for them.
- **Agents.** Cloud cluster nodes are billed objects, so the existing gate
  already refuses agents unless the user allowed billed objects.
- **No blind promotion.** Async failover uses the operator's candidate
  rules (3.1) and refuses when no candidate passes. Galera bootstrap uses the
  highest recovered sequence number. A forced choice exists, as upstream, but
  only with an explicit confirmation naming the node.

## 11. Other operations

- **Replica provisioning.** A new or broken replica is seeded with
  `mariadb-backup` (shipped, 6.5) from a donor and started at the backup's GTID position.
  The transfer path (node to node on the private network, or relayed) is
  settled in phase 3. Galera does this itself through its state transfer.
- **Rolling upgrade.** Replicas first, then switchover, then the old
  primary, as upstream. On VMs an upgrade unpacks the new version next to
  the old one and switches the unit; on containers it replaces the
  container on the same volume.
- **Backups.** `util.dumpInstance` with the S3 options
  (`s3BucketName`, `s3EndpointOverride`, and so on), run from a replica.
  S3 support is documented in the shell but listed there as unverified, so
  it needs a test against an S3-compatible endpoint.
- **Performance runs (planned).** After a successful deployment, the user
  may start an optional benchmark of a database set, so a new topology
  comes with numbers for its own hardware, vendor and sizes. A run uses
  `sysbench` (Debian's package; the server packages do not ship it) with its
  OLTP workloads (read-only, read-write, write-only), sized from the set's
  nodes: tables that fit the buffer pool, and client threads about twice
  the node's cores so a node is fully loaded. It runs in its own schema
  through a temporary account, both dropped afterwards, and is refused on a
  set that holds data unless the user confirms. The results (transactions
  per second and 95th-percentile latency per workload, with the sizes and
  settings used) are kept in the topology's operation history, so runs on
  different targets or sizes can be compared. It is offered as an action
  of the deployment, not run by the deploy itself.

## 12. Prerequisites in other repositories

| Repository | Work | Needed by |
|---|---|---|
| `mariadb-shell` | Remote command and SFTP file copy on the existing libssh code, exposed to Python | Phase 2 (VM node access) |
| `mariadb-shell` | ~~Cluster tools in the Linux sandbox tarballs (amd64, arm64): Galera, the Galera library, `mariadb-backup`, the client~~ Done in PR #252 (6.5); published with 26.12.2 | Phase 3 |
| `mariadb-shell-topology-components` | `garbd` as a package of its own (16.2). Built and tested for x64 and arm64, and installed by the engine from the package repository; not published yet | Phase 4 |
| `mariadb-shell-workbench` | Done: a setup without public DNS, a server package and a Proxmox template made from it. Open: publishing both; charts from the Prometheus query interface inside the Workbench (16.4) | Phase 6c |
| Monitoring agent | The agent package: open-source exporters and a local OpenTelemetry Collector, configured with the collector address directly, collectors switched on and off and the collection interval changed at runtime (16.3) | Phase 6c |
| `mariadb-server` | Release of the MDEV-40688 fix (`rsync` state transfer as root); not blocking, the engine uses `mariabackup` | — |
| `rest-daemon` | Primary routing; trusted-proxy setting; status endpoint at setup | Phase 6 |
| `vscode-extension` | A `dba` API wrapper and following of `dba` tasks (neither exists today) | Phase 7 |

## 13. Risks and open points

| # | Risk or open point | Proposed handling |
|---|---|---|
| 1 | SQL clients have no routing layer; after a failover they must be told the new primary | Accepted for a test tool; status reports the writer; topologies with MaxScale (9.2) have routing |
| 2 | Windows named pipes with the bundled HTTP client are unproven | First task of phase 3; fallback is a `tcp://` endpoint |
| 3 | ~~The packages need a Galera library build~~ Resolved by `mariadb-shell` PR #252 (6.5). Remaining: encrypted state transfer and the x86 package on a real host are untested | Test both in phase 4. `garbd` has a package of its own (12, 16.2) |
| 4 | Engine SQL through the node's local client (4.2) means parsing client output | Decided: the node's client with `--xml` (contract 10.1); the shell session through an SSH tunnel was rejected |
| 5 | Team access: a colleague has the file but not generated passwords | SSH access is the root of trust; with 4.2 the engine needs no database password |
| 6 | Deployment lock design (5) | Decided: contract 10.2 |
| 7 | Public addresses on nodes in the first VM version (7) | Review; strict variant as a later target setting |
| 8 | Podman and Rancher Desktop differ from Docker in API details | Test matrix in CI for Docker and Podman on Linux; others manually |
| 9 | Translation drift from upstream | The port map, markers and check script (3.3) |
| 10 | Shell tasks stop with the shell; a deploy interrupted that way is half done | Rerun completes it; the lock must expire. Operations keep no state in the process, so a host that runs without an open client can resume them (17.3) |
| 11 | SCRAM stickiness and plain HTTP behind nginx depend on REST Daemon answers | Confirm with the daemon team before phase 6 |
| 12 | The Raft-based Galera cluster is not analyzed; its effort is unknown | Follow-up analysis once documentation and packages are available (9.3) |
| 13 | Two parties moving the primary: our engine and MaxScale's monitor | With MaxScale in the topology the engine only asks MaxScale (9.2) |
| 14 | The download key leaking into images, nodes or logs | Download on the user's machine only (9.1) |
| 15 | A test cluster on cloud VMs is used to carry production data | The scope is stated where users meet the feature: the documentation, the command help, the plan shown before a cloud deploy, and the Topology editor, each pointing to MariaDB Cloud for production |
| 16 | SQL routing exists only with MaxScale and the commercial key (15.2, item 1) | Accepted for the key; allow `maxscale` as a component of any node group in phase 6b |
| 17 | Running servers cannot be imported into a deployment (15.2, item 2) | Planned for later, not in this plan. A provider for existing hosts fits the vendor contract, and nothing in the engine assumes it created a node (17.5) |
| 18 | No history of finished operations for an event log (15.2, item 3) | Engine writes a history to the git-ignored sidecar file; format settled in phase 2 |
| 19 | Status has no named cluster states, and quorum loss is handled only by full recovery (15.2, item 4) | States defined in phase 2; re-forming quorum on surviving nodes checked in phase 4 |
| 20 | No commands for a single node, and a specific node cannot be removed (15.2, item 5) | Node-level commands in phase 2 |
| 21 | No TLS setting for SQL clients or for replication and Galera traffic (15.2, item 6) | Decided: a `tls` setting per database set with the cluster-internal authority of 8 (contract 10.3) |
| 22 | Multi-writer Galera is not supported (15.2, item 7) | Accepted; a later design option |
| 23 | A topology is one database set in one location; sets linked by async replication, as in MySQL InnoDB ClusterSet, are not supported (15.2, item 8) | Out of scope for now. The file format, labels and tools carry the database set and reserve links (4.5, 5), so it can be added without a new interface |
| 24 | Clients are not modeled (15.2, item 9) | A visual figure in the editor only, phase 7 |
| 25 | The project file holds one layout; a logical and a physical view need one each (15.3) | One logical layout per design and one physical layout per target, in the file format of phase 2 |
| 26 | The provisioner lists nodes only; the physical view also shows volumes, networks, firewalls and placement groups (15.3) | A resource listing by label on `NodeProvider`, phase 2 |
| 27 | Status has one state per node and no id for a component on a node (15.3) | Status per component and the id "node name plus component" in the status contract, phase 2 |
| 28 | Each new function adds to an already large number of MCP tools, and some harnesses limit the count | Four tools with `action` arguments and edit lists (4.5) |
| 29 | ~~`garbd` needs a compiled Boost library (program options), which the Galera library build avoided~~ | Resolved: linked statically in its package (16.2) |
| 30 | A management node on the same host as the database nodes adds no fault tolerance, as on containers | Accepted on containers; on VMs it goes into the same spread placement group as the database nodes (16.2) |
| 31 | The monitoring programs come from other projects, in the versions a plugin release pins | A plugin release moves the versions of image and package together; the live tests ask every dashboard query (16.3) |
| 32 | The Workbench on the management node holds a shell with access to the nodes; its login is the deployment's front door | Login required, reachable only from the target's allowed sources (16.4) |
| 33 | Enterprise Server packages may not exist for Debian 13 or for every version and architecture | Verify before phase 6b; the per-source description allows another OS image for `enterprise` sets if needed (9.4) |
| 34 | Rules about who may do what get written into the tools, and a central host with stricter rules then needs a fork | One policy check on every tool call, with a permissive default here (17.2) |
| 35 | Deployment records and history are tied to files next to the project file, which a central host for several users cannot share | A small storage interface, file-backed here (17.3) |
| 36 | In the Proxmox private layout the database nodes reach OS packages only through the management node, with nftables in an unprivileged container (7.1) | Settled: checked live and built; the live tests cover a restart of the gateway and one made again |
| 37 | The Proxmox management node is a single gateway and jump host (7.1) | Accepted: losing it stops administration and package access, not the database; it is rebuilt from its template |
| 38 | Letting the Proxmox management node hold the limited API token (7.1) breaks the rule that no vendor key leaves the user's machine (16.4) | An opt-in target setting, off by default; the token is limited to one pool |

## 14. Phases

0. Prerequisites in `mariadb-shell` (12), alongside phases 1 and 2. The
   server packages are done (6.5); the libssh work remains.
1. This analysis. **Stop for review.**
2. Node access and provisioner interfaces, the fake access, the project file
   format with validation and its tools; Hetzner and UpCloud adapted without
   behavior changes. The MCP tools of 4.5 with their arguments and
   answers. From 15.2: the named cluster states in the status
   contract, the node-level commands (stop, start, restart, kill, rebuild,
   remove by name), the operation history format, and the decision on TLS
   for SQL and cluster traffic. From 15.3: a layout per view, the resource
   listing, and status and ids per component. Database sets in the file
   format, labels, status and tool arguments, with one set accepted. From
   17: the policy check on every tool call, the action classes, and the
   storage interface for deployment records and history.
3. Container vendor: single node, then async replication, with the first
   ported modules and the container test suite.
4. Galera on containers, including the check whether quorum can be re-formed
   on the surviving nodes without a full recovery.
   With `garbd` published (12), the management node with `garbd` only, and
   two-node Galera sets.
5. Both topologies on VMs through the same engine, and on Proxmox VE in the
   LAN layout (7.1); rolling upgrade; S3 backup; the optional performance
   run after a deployment (11).
6. REST Daemon and nginx on both targets.
6c. Management node (16) on both targets: the monitoring agent on every
   node, the collector, Prometheus and Grafana on the management node, then
   the Workbench as its management UI. On Proxmox VE, the private layout
   (7.1) with it: the SDN setup step, the Workbench template and the
   management node as gateway. Can run alongside phase 6.
6b. Commercial components: the download key, Enterprise Server packages
   (9.4) and MaxScale on both targets,
   then the Raft-based Galera cluster after its own analysis. MaxScale is
   allowed as a component of any node group, so it can sit on the database
   nodes. Can run alongside phase 6.
7. Topology editor in the extension: a new figure set on the generic canvas,
   opening the project file, with deploy, review and monitoring. From
   section 15: the event log panel, the state diagram view, the
   menu on each node, the Clients figure and one frame per target. Two
   views of one topology: logical and physical (15.3). The editor works
   only through the MCP tools of 4.5.

Container tests that must exist by the end of phase 4: deploy, node kill and
rejoin, primary failover (async), full stop and recovery (Galera), scale up
and down, and destroy with no leftover resources.

## 15. Topology editor: views and what they need

What the Topology editor shows and offers, and what that asks of the engine,
the status contract and the project file. The engine sections above were
written from the operator's side; this section adds what the editor needs on
top.

### 15.1 What the editor shows

| In the editor | Comes from |
|---|---|
| Node figures with name, address, state and role (writer, reader, primary, replica) | The `Node` list (4.1) and the `read_only=OFF` writer convention (4.3) |
| A status line per database set, for example "Status OK. Tolerant to 1 failure." | The health checks (`cluster/health.py`) and the expected node count from labels |
| Logical, row and all-components layouts; canvas tools | The figure set on the generic canvas (phase 7); layout in the project file (5) |
| Create, add a node, remove a node | Deploy; an edit of the count followed by deploy (4.4) |
| Rejoin of a node | Galera does it itself through its state transfer; async replicas are rebuilt (11) |
| Recovery from a complete outage | `recover` (3.1) |
| A routing layer with read/write and read-only connections | MaxScale (9.2) |
| Object properties: type, name, version, status, writer | The design in the file; live values from the nodes |
| The list of deployments | `dba.get_deployment` and the Deployments view |

### 15.2 Requirements

| # | The editor needs | State in this report | Handling |
|---|---|---|---|
| 1 | A routing layer on the database hosts | SQL routing needs MaxScale and so the commercial key (risk 1) | Accepted for the key. `maxscale` is a component any group can host (9.2) |
| 2 | Building a deployment from running servers | Only nodes the provisioner created are managed | Planned for later, not in this plan. A provider for existing hosts, reached over SSH, fits the vendor contract (17.5) |
| 3 | An event log with one entry per operation and its output | No stored step log (1); shell tasks end with the shell (risk 10) | A history of finished operations, written by the engine through the storage interface (17.3); live output through task following (12) |
| 4 | A state diagram with named states, and re-forming quorum | Status has no named states; quorum loss is handled only by stopping and recovering all nodes | Define the states in the status contract in phase 2 (for example OK, NO_TOLERANCE, PARTIAL, NO_QUORUM, UNAVAILABLE). Check in phase 4 whether re-forming quorum on the surviving nodes (`pc.bootstrap`) is safe to offer next to full recovery |
| 5 | A menu on each node | The file holds a count per group, so a specific node cannot be removed; no command stops, starts, restarts or kills one node | Node-level commands in phase 2: stop, start, restart, kill (to simulate a failure), rebuild, and remove by node name |
| 6 | A TLS setting on the database set | No TLS setting for SQL clients or for replication and Galera traffic | A `tls` setting per database set with the cluster-internal authority of 8; decided in the contract, 10.3 |
| 7 | A choice between one writer and several | The engine keeps one writer (4.3) | Single writer only for now; multi-writer Galera as a later design option |
| 8 | A frame per location around all components | A target has one location; multi-cluster replication is not ported (3.2) | One frame per target. More than one location and linked database sets are out of scope for now; the interface is prepared for them (4.5, 5) |
| 9 | A Clients figure | Clients are not modeled | A visual figure in the editor only, with no entry in the design |

Items 3, 4 and 5 extend the status and command contract and belong in phase 2.
Item 2 is the only one that touches the architecture.

### 15.3 Logical and physical view

Both views can be drawn from the same data, because every node carries its
group and the components it hosts (4.1).

| | Logical view | Physical view |
|---|---|---|
| Figures | Component instances: MariaDB servers with their role, REST Daemons, nginx, MaxScale | VMs, or on containers a node with one container per component (6.3); volumes, network, firewall, placement group |
| Connections | Replication or Galera membership, nginx to daemons, daemons or MaxScale to the writer | Which node uses which network and volume |
| Depends on the target | No; one per design | Yes; one per target (vendor, sizes, location) |
| Before a deploy | From the design | From the plan |
| MariaDB Cloud target | Available | Not available; there are no nodes to show |

What is missing:

- **A layout per view.** The file stores one set of figure positions (5). It
  needs one logical layout per design and one physical layout per target.
- **A listing of all resources.** `NodeProvider.nodes()` returns nodes only.
  Volumes, networks, firewalls and placement groups are already labeled
  (4.1), so one more method lists them.
- **Status per component.** `Node` has one `state`. The logical view needs
  the state of each component, for example a running VM whose REST Daemon is
  stopped. `NodeAccess.service(component, "status")` provides it; the status
  contract has to report it.
- **Stable ids for component instances.** A figure in the logical view is a
  node name plus a component. That pair is the id, so layouts and selection
  survive a redeploy.

## 16. Management node

A deployment can have one **management node**: a node that holds no data and
hosts the services that watch and manage the database nodes. It is one more
node group with its own components, so the model of 5 needs no change. It is
optional, and each component on it is chosen in the design.

Data collection follows the layout MariaDB Enterprise Manager documents: an
agent on every monitored host, and a collector, Prometheus and Grafana on a
dedicated host. The management UI is the MariaDB Shell Workbench.

| Component | Does | Where |
|---|---|---|
| `agent` | Collects host and server metrics and pushes them to the management node | Every database node, MaxScale node and REST node (16.3) |
| `monitoring` | OpenTelemetry Collector, Prometheus and Grafana | The management node (16.3) |
| `workbench` | The Workbench as the management UI | The management node (16.4) |
| `garbd` | Galera arbitrator: a vote in the quorum, no data | The management node (16.2) |

Layout in the design:

```
group db    x2  [mariadb, agent]                   set main (Galera)
group mgmt  x1  [monitoring, workbench, garbd]     set main
group proxy x1  [nginx, agent]
```

The management node sits on the cluster's private network and in its
firewall range. On VMs its public address allows only SSH and 443 from the
target's listed sources, as nginx does (7). It runs Debian 13 like the other
nodes. On containers it is a node like the others (6.3): one container per
component, sharing one network namespace.

### 16.1 Why one node

- **Fault domains.** `garbd` must not share a host with a database node, or
  it adds no tolerance. The monitoring server must keep running when a
  database node fails, so that the failure shows in its graphs. Both want a
  host of their own, and neither needs much.
- **It is how such systems are laid out.** MariaDB Enterprise Manager's
  documentation puts the server on a dedicated host on an internal network,
  with an agent on every monitored host. The management node keeps that
  shape.
- **Cost.** A test deployment pays for one extra VM, not three.

### 16.2 Galera arbitrator

- `garbd` joins the Galera set as a member without data. It takes part in
  quorum votes and relays replication traffic, and needs no state transfer.
- **Allows two-node Galera sets.** Validation counts votes, not nodes: the
  database nodes plus `garbd` must be at least three, and an odd number.
  Two database nodes plus `garbd` is the smallest set that survives the loss
  of one node.
- **Config** is the set's group name and node addresses, as for a database
  node (`cluster/galera_config.py`). The engine runs it under a systemd unit
  of its own on VMs and as the main process of its container.
- **Status and recovery.** `garbd` appears in `wsrep_cluster_size` and in
  the `wsrep_info` membership table. Full-shutdown recovery (3.1) ignores
  it, since it has no position; it is started after the bootstrap node.
- **Placement.** On VMs the management node goes into the same spread
  placement group as the database nodes (7). On containers all nodes share
  one host, so `garbd` there shows the behavior without adding tolerance.
- **Its package.** `garbd` is not in the server packages: an arbitrator's
  node should stay small, and `garbd` is versioned with Galera, not with the
  server. It is built in a repository of its own,
  `mariadb-shell-topology-components`, for the packages the topology manager
  installs and nobody else publishes in a form it can use. The package
  brings its OpenSSL and links Boost statically, so it needs only glibc 2.34
  or newer and `libstdc++`. Its version is Galera's and a number of our own,
  such as `26.4.27.1`. It is built from the same Galera release as the
  library in the server packages; a weekly check compares the two.
- **Its install.** A deploy takes the newest `garbd` from the package
  repository. A VM gets it in a folder of its own; a container runs from an
  image with `garbd` and no server. Until the package is published it is added
  by hand with `add_packages`. A node keeps the `garbd` it has: upgrading it
  is not built yet.

### 16.3 Data collection

The data path follows MariaDB Enterprise Manager's published architecture
overview:

- **Agent, on every monitored host:** Node Exporter (host metrics), Mysqld
  Exporter (server metrics) and a local OpenTelemetry Collector that reads
  both and pushes to the server. The agent listens on no port.
- **Server side:** an OpenTelemetry Collector receiving on port 4318,
  Prometheus storing the time series, Grafana with dashboards and alerts.

Here:

- **Built so far:** both components on containers and VMs, and the
  collection rate at runtime. Open: further collectors, alerts, and the
  access through nginx.
- **One version for both.** Each program is published as an image and as a
  package. A plugin version pins one version of each; a deploy brings the
  nodes to it.
- **`agent`** is made of these open-source parts, installed by the
  engine on every node that hosts `mariadb`, MaxScale or a REST
  Daemon. On containers each part is a container of its official image in the
  node's network namespace (6.3). On VMs each is its publisher's package,
  taken from the package repository or downloaded into it on the user's
  machine, verified, and copied to the node like the server tarball (7); it
  runs as a unit of its own, as the system user `mariadb-dba-monitor`. The agent reads the server
  through a local account the engine creates with the rights it needs and
  no more. Mysqld Exporter reports the `wsrep_*` and replication status, so
  Galera and async sets are covered.
- **No registration step.** The engine writes the agent's collector address
  and settings directly.
- **Collectors on and off.** Each collector (Node Exporter, Mysqld Exporter,
  and further open-source Prometheus exporters added to the agent, for
  example for nginx, processes or endpoint probes, and query collectors
  that read the slow log and the Performance Schema) can be switched on or
  off per node group. Switching a query collector on also sets the server
  options it reads from (`slow_query_log`, `performance_schema`), the
  second of which needs a restart. The design holds the set of collectors and the default
  collection interval; deploy applies them.
- **Collection rate at runtime.** The figures can be collected more often
  for a time, for example while a test runs, after which the design's value
  applies again. This is not a design change, so it is a `dba.run_action`
  action with a duration, on the deployment, a set or a node
  (`set_collection`).
- **How the rate falls back.** The agent is not touched: a second collector
  with the shorter interval runs beside it and is ended by the node itself,
  so a client that goes away cannot leave the rate raised. On containers it
  runs in the process namespace of a container that sleeps for the duration;
  both are removed when that ends. On VMs it is a transient unit
  with a maximal run time.
- **Control path.** The agent keeps listening on no port. The engine changes
  its settings through node access (4.2).
- **`monitoring`** on the management node: the OpenTelemetry Collector on
  port 4318 of the private address, Prometheus and Grafana. On containers
  the official images; on VMs the upstream release binaries, downloaded and
  verified on the user's machine. The engine provisions the Grafana
  dashboards for hosts, servers, replication and Galera.
- **Firewall.** Agents push to the management node; the nodes open no
  monitoring port. Port 4318 is allowed only from the cluster's range.
- **Access on containers.** Grafana is published on 127.0.0.1 of the user's
  machine, port 3300 by default: anyone who reaches it may look, no one may
  change or sign in. Prometheus is not published.
- **Access on VMs.** Grafana needs no login, so it listens on the
  management node's loopback address and is reached through an SSH tunnel,
  whose command the status names. A public port would show the figures to
  everyone the firewall lets in for SSH, and some vendors have no firewall.
  Next to the Workbench it is at `https://<host>/grafana/`, behind the same
  login (16.4), and needs no tunnel. Its port is below 1024: a user of the
  Workbench has a shell on the node, and could otherwise serve pages in
  Grafana's place while it is stopped.
- **Later, on VMs:** the Prometheus query interface too is reached
  through nginx on the management node, over HTTPS, from the target's
  allowed sources only. Charts inside the Workbench read the query
  interface (17.4); Grafana stays available next to them.
- **Status stays live.** The engine's status (4.3) still reads the nodes.
  Monitoring adds history, graphs and alerts; nothing in the engine depends
  on it.
- **Limits on containers:** Node Exporter reads the host of the container
  engine, so every node shows the same CPU, memory and load.

### 16.4 Workbench

The MariaDB Shell Workbench is a browser IDE (Eclipse Theia) that hosts the
MariaDB extension on a MariaDB Shell. It is the management UI of a
deployment: the Topology editor, the Deployments view, the event log,
charts, and the shell, all next to the deployment, in the browser.

- **What exists:** `mariadb-shell-workbench/deploy/Debian` installs it on
  Debian 13 or Ubuntu 24.04 with nginx, Keycloak with an authenticator app,
  oauth2-proxy and one IDE per user. About 1.3 GB of RAM per working user;
  4 GB hold about two. Its certificate comes from Let's Encrypt, from a
  certificate authority the server makes for itself, limited to its own
  name, or is one it is given, such as from the deployment's own authority
  (8). Each release has it as a server package, which holds all that does not
  come from Debian, and as a container template for Proxmox VE made from that.
- **What each user's machine needs without public DNS:** the two names
  `<host>` and `webview.<host>` leading to the management node, and that
  authority trusted once in the browser.
- **On the management node.** With the component `workbench`, a deploy on
  Proxmox VE makes the management node from the template, on a host that has
  it. On Hetzner and UpCloud it installs the server package from the package
  repository on the plain Debian 13 node. It then configures it: the target's `workbench_host` as its name (the
  node's name below `.internal` without one), a certificate of its own
  authority, and the users the design names. Their first passwords stay on
  the node. A user taken out of the file is kept out at once: disabled in
  Keycloak, refused at the next request, and what ran for them on the node
  stopped; their files stay, and naming them again lets them back in. The
  design's `managers`, some of the users, are a group in Keycloak
  (`workbench-managers`): only they may drive the deployment (below). A
  Proxmox management node made before without the template is not converted: it
  is left out until its `size` changes, which makes it again. A cloud target
  without a server package in reach is deployed without the Workbench, which a
  later deploy installs. A deploy keeps the version a node has; the plan
  names a newer one, and the `upgrade` action installs it from the server
  package, on Proxmox too.
- **Open:** other certificates than its
  own authority's, charts inside the Workbench,
  and the views of 15 fed by the MCP tools of 4.5.
- **It reaches every node over the private network.** That makes it a
  natural jump host for the strict variant of 7, where database nodes have
  no public address.
- **The same tools as everywhere.** The Workbench's extension calls the MCP
  tools of 4.5 like the VS Code extension and agents. Nothing in it is
  specific to the management node.
- **Driving its own deployment.** As the management UI, the
  Workbench manages the deployment (switchover, restart, the agent's
  collectors and rate; upgrades are open, below). The management node gets its own SSH key,
  added to the nodes by the engine, and the project file. It runs every
  action except deploys, deletes and upgrades, which stay with the user's
  machine (on Proxmox VE a target may opt out of this, 7.1); `dba.run_action` refuses them there with a message saying
  so. No vendor API key and no download key leaves the user's machine. The
  rule is a policy of that node (17.2), not code in the tools.
- **Who may drive it.** Only the users the design names as
  `managers`. Every user has a shell on the node, so the SSH key and the
  project file are out of reach of all of them, managers too: a service of
  the node (root's) holds both and does the work. The tools of a user on the
  node ask it over a Unix socket; the kernel tells it which account asks,
  and it asks Keycloak at every call whether that is a manager now. A
  manager names the deployment by its id, which `dba.get_deployment` lists.
- **What the node knows** is what the last deploy gave it: the project file
  with this target only, the nodes, and their host keys. A deploy brings it
  up to date as its last step, and takes the service and the key on every
  node away once no `managers` are named. What managers do is in the node's
  own history, not in that of the user's machine. Plan and resources need the
  vendor and stay with that machine.
- **Open: upgrades from the management node.** An upgrade needs the new
  server packages, and the management node has neither the download key nor
  the user's package cache. Proposal: the user's machine copies the packages
  of a planned upgrade to the management node first, and the Workbench then
  runs the rolling upgrade. Community packages need no key and can be
  downloaded there directly.
- **Size.** The management node needs 4 GB or more with the Workbench. The
  target's size per group (5) carries this.

### 16.5 In the interface and the views

- **No new MCP tools.** The management node is a node group in
  `dba.edit_topology`. `dba.get_deployment` reports its components with
  their state and the addresses of Grafana and the Workbench.
  `dba.run_action` restarts, stops and starts them like any other
  component, and changes the collection rate (16.3).
- **Logical view:** `garbd` is drawn as a member of its Galera set, marked as
  arbitrator; monitoring and the Workbench are figures connected to the
  nodes they watch or reach.
- **Physical view:** one more node, with its containers or its VM, and the
  agent on every node.

## 17. Running on a central host

The plugin is built for two ways of running, and this plan delivers the
first:

| | In the extension and the Workbench | On a central, dedicated host |
|---|---|---|
| Who | One developer or DBA, on their machine or their own Workbench | Several users, signed in |
| MCP server | Started by the shell on the user's machine | Runs as a service, also with no client open |
| Agents | May do everything the user may, within the existing gate for billed objects | Restricted: fewer actions, narrower scope |
| State | Files next to the project file | A shared store |

The rules below keep the second possible without a fork of the plugin. Each
costs little now and is expensive to add later.

### 17.1 What must not be assumed

- **Not the user's machine.** The engine takes secrets from the secret store
  interface, packages from a cache directory it is given, and the project
  file from a path it is given. It reads no home directory and no
  environment of a person.
- **Not one user.** Every tool call carries who calls and whether the caller
  is a person or an agent, as the MCP server already knows for the
  billed-objects gate.
- **Not an open client.** No operation keeps state in the process that
  started it (17.3).

### 17.2 A policy check on every tool call

- **Action classes.** Each tool and each `action` value belongs to one
  class: read (status, plan, history, logs), operate (switchover, failover,
  restart, node stop and start, collection rate), change (deploy without
  new or removed billed objects, upgrade, edit of the project file),
  provision (anything that creates or deletes VMs, volumes or networks),
  destroy (delete a deployment or its data).
- **One check.** Before a tool runs, a policy is asked: caller, caller kind,
  action class, and the labels of what the call touches (`dba_project`,
  `dba_deployment`, `dba_set`, `dba_group`). It answers allow, refuse with a
  message, or ask the user. The tools hold no rules of their own.
- **Labels are the scope.** Because every resource is labeled (4.1), a
  policy can say "this role may operate deployments of project X" without
  the engine knowing about roles.
- **The default policy here is permissive.** In the extension and the
  Workbench a developer's agents may create everything. The existing rule
  that agents create only free or smallest billed objects unless the user
  allowed more (10) becomes the default policy's one restriction, and the
  management node's rule (16.4) becomes that node's policy.
- **A host supplies its own.** A stricter policy, for example agents
  limited to the read class, is configuration of the host and needs no
  change to the tools.

### 17.3 State behind an interface

- **Deployment records and history** (5, and 15.2, item 3) are written
  through a small storage interface: put, get and list records by
  deployment id. Here it is backed by the project file and the git-ignored
  sidecar file. A host can back it with a database.
- **The project file stays the design.** A host may keep it in git as here,
  or store it; the tools take and return the same document either way, with
  the same `base_hash` protection (4.5).
- **Operations are resumable from outside.** "Compare and complete" (5)
  already means a deploy can be continued by any process that has the file
  and node access. The other operations record their stage in the history,
  so a service that restarts can report or continue them.
- **Checks are plain functions.** The health checks behind status (4.3) and
  the failover candidate check (3.1) take node access and return a result,
  with no side effects. The engine here calls them on request. A scheduler
  on a host can call the same functions on a timer and raise events from
  the results; that scheduler is not part of this plan.

### 17.4 Charts

- Metric series for charts are read from the Prometheus query interface on
  the management node, through its nginx. MCP tools return the address,
  summaries and findings, not series.
- A client may reach the query interface directly or through a proxy that a
  host puts in front of it to apply its access rules. The Workbench and the
  extension are written against the query interface, so both work.
- Grafana stays part of `monitoring`. Views inside the clients do not
  depend on it.

### 17.5 Planned for later, kept possible

| Later | What keeps it possible now |
|---|---|
| Import of existing deployments | The engine works on `Node` and `NodeAccess` only (4.3) and never assumes it created a node. A provider for existing hosts returns the same node list. Role discovery reads the nodes (4.3), not a record of what was deployed |
| Several MariaDB servers on one host | A component instance id is node name plus component (15.3); the format reserves an optional instance name as a third part |
| More than one management node | It is a node group with a count; version 1 accepts one |
| Sets linked by async replication | Database sets and reserved links (5) |
| More topology kinds to deploy and to monitor | The kind belongs to the set; actions are offered by capability (4.5) |
