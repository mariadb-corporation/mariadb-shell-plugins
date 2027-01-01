# dba_plugin — Project Context

## Project

`dba_plugin` registers the shell global `dba`: deploy and manage MariaDB Server
and Galera Cluster deployments on cloud vendors. It is a shell **plugin group**
(a folder without `init.py`; the shell loads its subfolders as plugins):
`dba_core/` creates `dba` / `dba.vendor` and holds the library, and each vendor
is its own member plugin `vendor_<name>/` (`hetzner`, `upcloud`, `proxmox`,
`mariadb_cloud`, and `container`: the user's own container engine, needing
no API key), adding `dba.vendor.<name>` and implementing the interface in
`dba_core/lib/vendor.py`. Paths below are relative to `dba_core/` unless they
name a vendor folder. The MCP plugin serves the functions as the `dba` group
(see [`mcp_plugin/.claude/context/dba.md`](../../mcp_plugin/.claude/context/dba.md)).

The plugin is growing a **topology manager**: deploy and manage whole MariaDB
topologies on containers and cloud VMs, driven entirely through MCP tools by
both the GUI and agents (see the context file below).

## Context files

| File | Covers |
|---|---|
| [context/vendors.md](context/vendors.md) | The vendor contract, settings, API keys, organizations and endpoints, the plugin group, the vendor tasks, Proxmox VE and MariaDB Cloud specifics; what is built and verified live, and how the tests run |
| [context/topology-manager.md](context/topology-manager.md) | The topology manager outside the engine: design documents, the project file, validation, edits, the four tools, policy and store; what comes next |
| [context/topology-live-tests.md](context/topology-live-tests.md) | The topology manager's live tests: the shell they need, Proxmox VE first and local containers, the billed Hetzner tests (host key, reboot), the start script's crash recovery, reboots and pending container definitions they check, testing from a worktree |
| [context/topology-operations.md](context/topology-operations.md) | The topology manager's operations: node commands, set and deployment commands (`start`/`stop`/`restart` of a set or the deployment), the rolling `upgrade`, the `benchmark`, `backup` and `restore` actions and their clients, the status builder, the deployment lock |
| [context/topology-nodes.md](context/topology-nodes.md) | The topology manager's nodes: node access over SSH (host keys made, kept and replaced, the node lock, the `jump_host` setting), the provisioner, the VM install step and which servers start at boot, the package repository and the server packages (also the sandbox's) |
| [context/topology-engine.md](context/topology-engine.md) | The topology manager's engine (`lib/cluster/`): the part ported from mariadb-operator, the container backend, SQL on a node (`node_sql.py`), the engine for single and async sets (deploy, status, switchover, failover, rebuild, scaling, the start script), TLS with a deployment-internal authority |
| [context/topology-monitoring.md](context/topology-monitoring.md) | Monitoring: the agent and the management node (Prometheus, Grafana), the dashboards, collecting more often for a time (`set_collection`) |
| [context/topology-workbench.md](context/topology-workbench.md) | The Workbench on the management node: template, configuration, units, users, Grafana behind its login, the service managers drive the deployment with |
| [context/topology-galera.md](context/topology-galera.md) | The Galera engine: deploy, the primary component's re-forming and recovery, the `recover` action, moving the writer (`switchover`, `failover`), the shared rolling restart, the node and set hooks, the arbitrator (`garbd`) |

## Files that matter

- `lib/vendor.py`: the vendor contract (module docstring), `Vendor`,
  `make_object`, `check_settings`, `settings_problems`, `applying_choices`,
  `SETTINGS`, `READY_STATUSES`,
  `ObjectNotFound`, `current_status`, `delete_found`, `require`.
- `lib/settings_fields.py`: the fields of the standardized settings, their
  groups, and the request-free value checks (`field_errors`).
- `lib/operations.py`: shared by shell and MCP; the task machinery.
- `lib/objects.py`: shell object registration, `shell_call`, `task_answer`.
- `lib/server_packages.py`: the published MariaDB server packages, for the
  sandbox (this machine) and the topology's Linux nodes; the index
  `lib/sandbox_server_versions.json` beside it.
- `lib/packages/`: the package repository (a folder or an S3 bucket) they
  are taken from and kept in.
- `lib/endpoints.py`: a self-hosted API's URL, TLS trust and fixed
  address range, stored with its key.
- `lib/api_keys.py`, `lib/vendors.py` (discovery of the group's `vendor_*`),
  `lib/rest_client.py`, `functions.py`, `init.py`.
- `run_tests.py`, `tests/fixtures.py` (`MockApi`, `mock_api`, `--live`,
  `--deploy-free`, `--deploy`, `--ssh` (node access against sshd
  containers on the local docker), `--proxmox` (on an LXC of the stored
  proxmox key), `env_api_key` for `DBA_TEST_<VENDOR>_API_KEY`,
  `env_credentials(vendor, kind)` for a kind's key + org),
  `tests/unit/test_core.py`.
- `../vendor_<name>/vendor.py`, `plugin.json` + `tests/unit/test_<name>.py`.
- `lib/container/` (engine client, preflight, node image, layout, the
  container target's provisioner) and `lib/access/container.py`, used by
  `../vendor_container/`; see the topology manager context.
- `lib/cluster/engine.py` (stages, nodes, the kind modules), `server.py`,
  `async_set.py` with `async_topology.py`, `async_switchover.py`,
  `async_provision.py`: the engine, driven from `lib/deployments.py`.
- `lib/access/` (`NodeAccess`, `SshAccess`, the node lock) and
  `lib/vm_install.py`: the engine's node access and install step on VMs.
- `../__init__.py`: the group package. `tools/update_version/update_version.py`
  (repo root) lists the group's `general.py` and `package.json` paths.

## Next steps

1. Topology manager: see [context/topology-manager.md](context/topology-manager.md), "Next steps".
2. The vscode-extension: move from `util.*` to the `task.*` tools (see the MCP
   plugin's `context/dba.md`), then a dba UI on top of them.
3. Run the plugins against a shell with `plugin.json` support: the vendors
   load after `dba_core`, and without `dba_core` each is reported by name.
4. Label filters on UpCloud load balancers and object storage and on MariaDB
   Cloud services, once their syntax is verified against objects that carry
   labels (their APIs accept `label` / `tags` parameters without an error).
5. Unverified: UpCloud monthly price = hourly x 672; Hetzner load balancer
   create live; the MariaDB Cloud create defaults end to end (a `--deploy` run
   on an account with a payment method); how Galera is sized on a tier that
   offers it.
6. A Proxmox VE `--live` / `--deploy-free` suite in `run_tests.py` that
   reads the stored MCP keys, as MariaDB Cloud's does (see the gotcha
   below); until then live runs are scripts.
7. A per-vendor hook in `validate_settings`, so rules that need the vendor's
   offer (MariaDB Cloud's `vendor_settings.service_type` against the topology)
   are reported before a create task starts.

## Gotchas / things not to repeat

- **Stacked PRs cut from one merged branch: test every part on its own.**
  A resolution made while merging (a port map entry, a watch folder) can
  land in a later part than the code that needs it, so a part that passes
  inside the whole fails CI alone.
- **Live runs go to the user's Proxmox VE cluster first** (user decision):
  it is the user's own hardware, so runs cost nothing, unlike Hetzner and
  UpCloud. Use it whenever a change needs a live check (vendor, provisioner,
  later the engine). Its tokens are stored with `mcp setup` under vendor
  `proxmox`: project `default` (the limited token, pool `dba`, with the
  fixed address range), `status` (read-only) and `admin` (setup tasks only:
  pools, roles, grants, templates, SDN). On a machine where
  `api_keys.list_api_keys(api_keys.CONTEXT_MCP)` lists no `proxmox` keys,
  ask the user to store them there (`mariadb-shell -- mcp setup`, "Add a
  deployment vendor", or `--setDbaApiKey=proxmox --dbaProject=<project>
  --dbaEndpoint=<url> --dbaTlsFingerprint=<sha256> [--dbaAddressRange=<range>]
  --dbaApiKeyStdin`); never ask for the secret itself. The tests' shell has
  its own secret store, so a live run is a script run with
  `mariadb-shell --py -f` that opens the vendor from
  `api_keys.read_credentials("proxmox", <project>, api_keys.CONTEXT_MCP,
  with_endpoint=True)` and goes through `operations` or `NodeProvider`.
  Create guests only in the pool, delete them afterwards, and ask before
  changing the cluster itself (roles, grants, storage, SDN, templates).

- Live and deploy runs against MariaDB Cloud: ASK THE USER FIRST, so they can
  set the organizations. The user stores key + org with `mcp setup
  --setDbaApiKey=mariadb_cloud --dbaProject=dba-test-serverless|dba-test-dedicated
  --dbaOrganization=<id>`; `run_tests.py` (`MARIADB_CLOUD_TEST_PROJECTS`,
  `_stored_test_keys`, only with --live/--deploy*) reads them from the user's
  store before the isolated one and sets `DBA_TEST_MARIADB_CLOUD_{SERVERLESS,
  DEDICATED}_{API_KEY,ORGANIZATION}` (set variables win; never the plain
  `DBA_TEST_MARIADB_CLOUD_API_KEY`, so a dedicated test cannot fall back on the
  serverless key/org). `fixtures.env_credentials(vendor, kind)` resolves them:
  a kind's key without its org = default org; without the kind's key, the
  plain `DBA_TEST_MARIADB_CLOUD_API_KEY` with the kind's org, else the plain
  `_ORGANIZATION`. The `deploy_free` test is SERVERLESS, `deploy` ones
  DEDICATED, the `--live` read test SERVERLESS. The deploy suite's `cloud` fixture is per test
  (`_Clouds.use(key, org)`); cleanup sweeps every key/org the run used.
- Live test tokens never go into the conversation, a file in the repository or
  a command line: keep them outside the repository, readable only by the
  user, and pass them as `DBA_TEST_<VENDOR>_API_KEY="$(cat <file>)"`. Ask
  before any live create that costs money; use a throwaway vendor project.
  A key stored with `mcp setup` (`MCP:DBA_API_KEY:<vendor>:default`) can feed
  the variable straight from the secret store with `mariadb-shell --py -e`
  writing `shell.read_secret(...)` to stdout inside `$(...)`; the tests' shell
  uses its own isolated secret store, so it never sees stored keys (only
  `run_tests.py` itself reads MariaDB Cloud's test projects, see above).
- With `MARIADB_SHELL_PLUGINS_PATH` set the shell loads plugins only from
  there, not from the runner's config home: a test run of another checkout (a
  worktree) must point that variable at it, or it tests the other copy. Keep
  the shell's own `python/plugins` folder in the list too (`<worktree>:<shell
  source>/python/plugins`) where builtin plugins are disabled: without it the
  `task` and `sandbox` plugins are missing, and the dba and mcp suites fail
  with `AttributeError: task` / `cannot import name 'sandbox'`.
- MariaDB Cloud's `created` time is not reliable (a new serverless service
  reported one days back): judge a test run's age by its `dba_test_started`
  label, never by `created`.
- A first `_system_disk` that trusted `boot_disk` alone orphaned an UpCloud
  system disk: after any live UpCloud VM test, list the private storages and
  delete strays.
- Live provisioner runs: some networks do not reach UpCloud's addresses at
  all (no ping, no SSH, whatever the firewall says) while Hetzner's work;
  check from a node at another vendor before suspecting the firewall. UpCloud
  templates refuse root logins: log in as the cloud-init user `dba`. An
  UpCloud firewall rule change takes 10-30 s to apply.
- Live SSH tests: never commit keys (the tests make a throwaway key per
  run); clean up docker objects only by the run's `dba_test_ssh=<run>`
  label. A sshd container needs `--cgroupns=host -v
  /sys/fs/cgroup:/sys/fs/cgroup:rw --tmpfs /run --tmpfs /run/lock` for
  systemd on colima, and has no D-Bus: `systemctl show` only as root.
- Docstrings are parsed: a line ending in `:` is a section header (also inside
  Args), and every parameter must be documented.
- Through the shell global a `mysqlsh.Error` arrives as itself (older shells: as
  `RuntimeError`).
- Create settings on the CLI: `--name=db1 --size=...` map into the `settings`
  dict; an error reads `ERROR: Error: ...` (older shells: `Error: Shell Error: ...`).
