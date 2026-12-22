# dba_plugin — Project Context

## Project

`dba_plugin` registers the shell global `dba`: deploy and manage MariaDB Server
and Galera Cluster deployments on cloud vendors. It is a shell **plugin group**
(a folder without `init.py`; the shell loads its subfolders as plugins):
`dba_core/` creates `dba` / `dba.vendor` and holds the library, and each vendor
is its own member plugin `vendor_<name>/` (`hetzner`, `upcloud`,
`mariadb_cloud`), adding `dba.vendor.<name>` and implementing the interface in
`dba_core/lib/vendor.py`. Paths below are relative to `dba_core/` unless they
name a vendor folder. The MCP plugin serves the functions as the `dba` group
(see [`mcp_plugin/.claude/context/dba.md`](../../mcp_plugin/.claude/context/dba.md)).

The plugin is growing a **topology manager**: deploy and manage whole MariaDB
topologies (async replication and Galera sets, MaxScale, REST Daemons, a
management node) on containers and cloud VMs, driven entirely through MCP
tools by both the GUI and agents. Design: `docs/topology-manager-analysis.md`
(phase 1 analysis: risks, phases, decisions) and
`docs/topology-manager-contract.md` (phase 2 contract: file format, five MCP
tools, status, actions, interfaces). The project file format and its
validation are built (`lib/topology/`); the engine, the tools and the views
are not.

## Architecture / key decisions

- **Text files are opened with `encoding="utf-8"`** (`open`, `Path.read_text`/`write_text`, `subprocess` with `text=True`): Windows would use its ANSI code page otherwise. CI checks the `open`/`Path` calls with `ruff check` (repo-root `ruff.toml`, PLW1514); `subprocess` calls need a reviewer.
- **Direct REST, no vendor SDKs** (the user's choice): the SDKs need `requests`
  and `python-dateutil`, which the shell does not bundle; MariaDB Cloud has
  none. One client, `lib/rest_client.py` on the bundled `httpx2`: retries (429
  always; 502/503/504 and connection errors for idempotent methods,
  `Retry-After` up to 30 s), the vendor's own error message, never a header in
  a message. It keeps no request state, so threads share it;
  `get_with_headers` returns MariaDB Cloud's next-page token header.
- **Shared machinery in `lib/vendor.py`:** `paginate(fetch)` for every vendor's
  paging (page number, offset, header token); `parallel(*calls)` runs an
  offering's independent info requests side by side; `state_of(status)` gives
  every object a `state` (ready, pending, stopped, deleting, failed, unknown)
  next to the vendor's `status`, and the task waits use it.
- **Settings** are declared per vendor and type (`create_settings`: required,
  supported) with static rules spanning settings in `_check_<type>(settings)` (a
  single value is checked by its field, and arrives typed);
  `check_create_settings` runs both before a create task starts and in
  `_create_<type>`. Rules needing a request (a size offered) fail the task.
- **Update** takes only the settings that change, each `is_updatable`
  (`fields()` forces it False where the vendor has no `_update_<type>`):
  `check_update_settings` / `update_problems` (+ optional
  `_check_update_<type>`), then `_update_<type>(obj, settings)` returns the
  object as the vendor answers (no extra GET: the task polls); `update_found`
  checks `grows_only` fields against the object (`growth_problems`) and keeps
  `dba_project` in new labels. Validation with an object name checks an
  update, filtering choices by what the object has for the settings their
  `filter` rules name (`current_value`: key, else property).
- **Settings for a dialog:** every standardized setting is a field in
  `lib/settings_fields.py` (caption, group, type, range, `choices_from`,
  `filter`, `display`); `SETTINGS` descriptions derive from it. A vendor's
  `settings_fields` changes attributes of standardized keys and adds its own
  settings (`vendor_specific`, moved into `vendor_settings` at `vendor_key`
  by `settings_problems`); `settings_order`/`settings_groups` follow its
  console. `Vendor.settings_info` fills choices from `_info_<type>` and the
  deployed objects (side by side); `Vendor.validate_settings` collects
  every request-free problem (`settings_problems`, keys from `SettingError`),
  then checks values against the choices, honouring `filter`. The shell sorts
  dict keys, so clients order settings by `position`. Hetzner's VM dialog
  mirrors its console (sizes table grouped by cpu_type/category, per-location
  prices and availability, images by os_flavor/os_version, IPv4/IPv6,
  networks by network zone, volumes, placement group, label rules,
  32 KiB cloud-init).
- **Label filters on the vendor's side** where verified: a `_list_<type>`
  taking `labels=` gets the tag and project filter (Hetzner `label_selector`
  everywhere; UpCloud `label` on servers, storages, networks). The core
  filters the answer anyway. Not for UpCloud load balancers and object
  storage or MariaDB Cloud: their syntax is unverified, and a filter read
  differently would drop objects the core cannot bring back.
- **Reading operations share an open vendor** per vendor, project, key
  context and API key (`operations._shared_vendor`), so its connections stay
  open between calls; a new key gets a new vendor. Tasks open their own.
- **Functions** (shell names; MCP: `dba.<verb>_<rest>`): `dba.list.vendors
  ([featureSet])`, `dba.set.apiKey`, `dba.list.vendor.objectSupport`,
  `dba.get.vendor.objectInfo`, `dba.list.vendor.objects([tags, project])`,
  `dba.get.vendor.objectStatus`, `dba.create.vendor.object`,
  `dba.update.vendor.object`, `dba.delete.vendor.object`. Feature sets `ManagedService`, `CoreCompute`;
  standardized object types in `lib/object_types.py`.
- **API keys** in the shell secret store: `GUI:DBA_API_KEY:<vendor>:<project>`
  (shell functions, `--gui` MCP) and `MCP:DBA_API_KEY:...` (`mcp setup`). A
  project is native for Hetzner (one token per project); for the others it is
  the label `dba_project=<project>`, and the `default` key serves every project.
- **Organizations** (user decisions 2026-12-14): a vendor with
  `supports_organization` (MariaDB Cloud: one key reaches each of the user's
  organizations, picked by the `X-MDB-Org` header, else the primary one) can
  have the organization id stored next to the key as its own secret,
  `<context>:DBA_ORGANIZATION:<vendor>:<project>`. It FOLLOWS THE KEY:
  `api_keys.read_credentials` returns `(key, organization)` from the slot
  whose key is used (a project on the `default` key gets the `default` org,
  a project with its own key never the default org). Set only with the key
  (`dba.set.apiKey(vendor, key, project, organization)`, `mcp setup
  --dbaOrganization`); a key stored without one deletes the old one, and
  `delete_api_key` deletes both. No validation request on store. Refused
  for a vendor without organizations; `api_keys.normalize_organization` is
  the one rule (string, stripped, empty = none). Only a supporting vendor's
  reads fetch the org (`read_credentials(..., with_organization=False)`
  otherwise: each secret read is a credential-helper call on the hot
  `_shared_vendor` path). `Vendor(api_key, project,
  organization)`; `_shared_vendor` keys on the organization too.
  `api_keys.is_dba_secret(name)` is the test fixtures' filter for both kinds.
  `list_vendors` adds `supports_organization` and, for such a vendor,
  `api_key_organizations` ({project: org}); `list_api_keys` entries carry
  `organization`. The VS Code extension's key dialog follows separately.
- **Plugin group and load order** (Rennox's review of #74; shell design
  "Plugin Dependencies", mariadb-shell #118):
  - Each vendor folder has `plugin.json` `{"requires": ["dba.vendor"]}`; a
    shell with manifest support loads it only after `dba_core` made
    `dba.vendor`, and names it in an error when `dba_core` is missing.
    `register_vendor_plugin` no longer creates the parents. A shell without
    manifest support loads in directory order: alphabetical on APFS/NTFS
    (`dba_core` first by luck), unsorted on ext4/XFS (a vendor can fail).
  - Module paths: `dba_plugin.dba_core.lib.*`, `dba_plugin.vendor_<name>.vendor`.
    For a group member the shell puts the folder ABOVE the group on
    `sys.path`, only while that `init.py` runs; `dba_plugin/__init__.py`
    makes the group a regular package so later imports still resolve.
  - The shell refuses registering a function twice, so `__init__.py` files
    import nothing; a vendor's `init.py` calls
    `objects.register_vendor_plugin`.
  - `vendors.discover()` imports `vendor_<name>.vendor` from the group's
    `__path__` (`VENDOR_PLUGIN_PATTERN`), for processes and tests that ask
    before every vendor plugin's `init.py` ran.
- **Create, update and delete are background tasks** of the shell's
  `mysqlsh.task_manager` (shipped with the shell, as is the `task` global),
  type `dba` (`lib/operations.py`). The shell and the plugins are released
  together, so the plugin needs no fallback for a shell without it.
  - Checked at once: vendor, key, type support (`vendor.require`), the
    generic settings (`check_settings`: name, known keys). Vendor-specific
    rules (e.g. Hetzner's ssh_keys) fail the task instead.
  - A create (or update) task ends when the status is ready (`READY_STATUSES`) or stopped
    (`off`/`stopped`); up to 1 h. A delete ends when the object is gone (404
    or not listed) or `deleted`; up to 30 min. A failed/error status fails it.
  - Polls every 10 s by id (`vendor.current_status`: `_status_<type>`, a 404
    = gone, else listing); up to 6 failed polls in a row are warnings. A
    deleted UpCloud object storage is reported `deleting`: it stays listed
    for a while and answers a second DELETE with 500.
  - One task per object: claims by name AND id, project None = `default`,
    type normalized; released when the task ends or fails to start.
  - Cancelling stops the waiting, not the vendor.
- **Command line:** `dba create|update|delete vendor object`
  are `cli=True` and return through `task_manager.answer(task, fqn)`
  (`objects.task_answer`): as THE command-line call they follow the task
  (statuses on stderr, result printed, error = exit 1, Ctrl+C cancels, 130);
  anywhere else they return `{task_id, status}`. Scripts wait for running
  tasks at exit; an interactive `\quit` only warns.
- Vendor objects get the same functions without the vendor name
  (`dba.vendor.<camel>.createObject` etc., `cli=False`).
- **Architectures** normalized to `x86_64` / `arm64` (`vendor.architecture`).
  Objects without vendor state report `STATUS_ACTIVE` ("active").
- **Deleting a VM keeps its volumes** (contract in `lib/vendor.py`). UpCloud
  deletes with `storages=1`, so it detaches every disk but the system one first
  (`_system_disk`: `boot_disk` "1", else `part_of_plan` "yes", else the first
  on the bus - UpCloud reports `boot_disk` "0" on the system disk).
- **MariaDB Cloud service type and create defaults** (`vendor_mariadb_cloud/vendor.py`):
  - Topologies are listed unfiltered (`_topologies`) and kept for
    `SERVICE_TYPES` (`transactional`, `transactional_serverless`), each with
    its `service_type`: the API refuses a `service_type` filter with an
    underscore (HTTP 400), on `/topologies` and `/sizes` alike.
  - A new service gets its topology's service type (`_service_type`, one
    `/topologies` GET per create, matched ignoring case); a contradicting
    `vendor_settings.service_type` fails the create. `validate_settings` cannot
    see that rule (no per-vendor validation hook in the core).
  - A dedicated service needs `nodes`, `storage` and `size`, which the dba
    settings do not require (es-single: nodes + storage; es-replica: storage;
    galera: size + storage, else HTTP 400). `_defaults` fills what is missing
    from the tier's offer for the topology, side by side, best effort:
    `/topologies/{t}/nodes` `default_nodes`, the smallest of
    `/topologies/{t}/storage-sizes` (100 GB; storage takes only listed sizes,
    not the provider's 8 GB minimum), the least-memory `_offered` size from
    `/sizes?type=server&topology&provider[&architecture]`. Serverless gets none.
  - `objectInfo` lists `node_counts` and `storage_sizes` from every offered
    topology's `/nodes` and `/storage-sizes` (`_topology_choices`), each value
    naming its `topologies` (a node count also `default_for`). `nodes` and
    `storage_gb` take them as strict choices filtered by topology, so the
    dialog offers and validation checks only listed values (a change: the
    service's own topology; one no longer offered rules no value out, since
    `validate_settings` fills the choices of what the object has too). A failed options lookup offers nothing, so
    validation then refuses any value for that topology.
  - "Free" objects (user decision 2026-12-11) are pay-per-use at their smallest,
    with no fixed charge - not free of cost: `Vendor.is_free_to_create(type,
    checked settings)` / `is_free(type, obj)` via `_free_to_create_<type>` /
    `_free_<type>`, billed (False) without one. MariaDB Cloud: free when the
    topology's service type as MariaDB Cloud lists it (`_service_type(topology,
    {})`, one `/topologies` GET; a `vendor_settings.service_type` counts for
    nothing, so an unlisted topology is billed), or the service's
    `service_type`, is `transactional_serverless`; a `vendor_settings.topology`
    other than the checked one is billed (it reaches the request over it), and
    so is a create given `storage_gb` other than the topology's smallest listed
    size (`_default_storage`) or `size`, `nodes` or `storage` in
    `vendor_settings`. The billing API (`/billing/v1/offerings/{id}/prices`,
    needs `provider` and `region`) shows why: serverless bills compute in
    MCU-hours past a monthly free allowance ($25 commit beyond it) and storage
    per GB-hour from the first GB; size and nodes are no serverless meters.
    Hetzner/UpCloud have none (billed). `operations.create_object(free_only=)` /
    `delete_object(free_only=)` raise `BilledObjectError` (a `DbaError`, via
    `_refuse_billed`) for a billed object before any task starts; delete's
    check finds the object, and the task deletes that one. The
    MCP plugin passes it for agents unless `mcp setup
    --allowDbaBilledObjects=true`.
  - `allowed_ips` defaults to `0.0.0.0/0` (`DEFAULT_ALLOWED_IPS`) for every
    topology: without it a service is created with an allow list of anyone,
    `[]` sends an empty one (nobody). User decision 2026-12-11.
  - `connection_address` / `connection_credentials` (`lib/vendor.py`,
    `_address_<type>` / `_credentials_<type>`): where to connect to a MariaDB
    server an object is (MariaDB Cloud: the endpoint's fqdn and `readwrite`
    port) and its account (`/security/credentials` `username`, `password`).
    Credentials are only for in-process callers storing the password in the
    secret store - never returned by a function, task result or message.
    `operations.create_object(on_ready=)` and `delete_object(on_deleted=)`
    run a caller's hook in the task once the object is ready / gone (a
    failure is a task warning); the MCP plugin uses them to store and drop the
    connection (`mcp_plugin/.claude/context/dba.md`).
  - The API description (`apidocs.skysql.com/openapi.json`) is not reliable on
    required fields: it says `nodes` does not apply to es-single.

- **Topology project file** (`lib/topology/`, contract sections 3.x):
  - `<name>.topology.json`, format `mariadb-topology/1`, written with sorted
    keys and 2-space indentation; `document.save` is atomic (temp file in the
    same folder + `os.replace`), keeps the old file's mode (0644 for a new
    one) and returns the hash.
  - `document_hash` (whole document, the `base_hash` of an edit) and
    `design_revision(document, target)` (design + that target's entry): sha256
    of compact sorted JSON, first 16 hex chars.
  - Design = database sets (kind `async`/`galera`; `raft` reserved; one set
    and no links in version 1), node groups (count, components, set), ssh
    keys; targets per vendor (`container`, `hetzner`, `upcloud`,
    `mariadb_cloud`) may override a group's count.
  - `catalogue.py` is data, not code: `COMPONENTS` (member, set_kinds, key,
    needs, single, with, settings), `VENDORS` (settings, group_settings,
    ssh_key), `PACKAGE_SOURCES`, engine-owned server options. Settings are
    `settings_fields.field()` dicts; validation adds a strict JSON type check
    first, since a file is stricter than a dialog. `AVAILABLE_KINDS` /
    `AVAILABLE_COMPONENTS` gate what the engine can deploy yet (empty).
  - `validation.validate(document, download_key=, available_kinds=,
    available_components=)` never raises: findings `{code, path (JSON
    pointer), message, severity, targets?}`; an error without `targets`
    blocks every target, with `targets` only those (`deployable(findings,
    target)`). Galera votes (database nodes + garbd) must be >= 3; even is a
    warning. Values of the wrong JSON type are checked before any dict/set
    lookup (unhashable values would crash it).
  - `is_engine_option` strips `loose-` and one of `enable-`/`disable-`/
    `skip-`/`maximum-` before checking, so `skip-log-bin` is refused.

## Current state

- Core and three vendors built, with mock-API unit tests per vendor and
  read-only live tests (`--live`). Run: `cd dba_plugin/dba_core &&
  mariadb-shell --py -f run_tests.py [--vendors=a,b] [--live] [-k ...]` with a
  shell build that has `mysqlsh.task_manager` first on PATH. The runner builds
  `plugins/dba_plugin/` in its config home as a real folder (a copy of the
  group's `__init__.py`, links to `dba_core` and the chosen vendors), so
  `--vendors` keeps the others out of the shell.
- Deployment tests: `--deploy-free` runs the tests marked `deploy_free`
  (pay-per-use objects at their smallest), `--deploy` those and the `deploy` ones
  (billed); without either they are skipped. MariaDB Cloud's suite
  (`vendor_mariadb_cloud/tests/unit/test_mariadb_cloud_deploy.py`) creates one
  service at a time through the operations' tasks: serverless (`deploy_free`;
  created and deleted with the MCP tools' hooks when `mcp_plugin` is on the
  plugins path: a session opens on the stored MCP connection, which the delete
  drops - the run's own config home keeps it out of the user's connections);
  es-single with all defaults, allow list replaced, storage grown to the next
  listed size; es-replica; galera, skipped where the tier is offered no Galera
  size. The dedicated ones run on a SHARED account: named `devx-dbt-<run>-<kind>`
  (`DEDICATED_NAME_PREFIX`, user request 2026-12-14; MariaDB Cloud refuses
  capitals in a name with HTTP 400 "name: must be in a valid format") and as
  small as offered - es-single 1 node, replica/galera the fewest listed nodes
  above one (`_smallest_cluster`; es-replica lists 1 too), least-memory size,
  smallest storage. Cleanup: labels `dba_test_run` / `dba_test_started` + project
  `dba-test-<run>`; the `deployment` fixture deletes each test's service,
  retrying while it is still being created; module teardown and an `atexit`
  hook (one by one: thread pools are gone at exit) delete the rest of the run;
  a run first deletes other runs' services started over 2 h ago.
- Verified live:
  - Hetzner: every read; create and delete of SSH key, network, firewall, VM,
    volume (the detach and firewall-removal paths), also as tasks.
  - UpCloud: every read; network, VM, volume, load balancer, object storage;
    the VM delete that keeps its volumes.
  - MariaDB Cloud: every read; a serverless service (`serverless-standalone`)
    created from its topology alone and deleted, by the deploy suite (ready
    in about 1 s, gone in about 2-3 min). The API takes the default
    `0.0.0.0/0` allow list, and a session opens on `connection_address` with
    `connection_credentials` (`SELECT 1`, no explicit SSL mode needed). Dedicated services need a payment
    method on the account (HTTP 402 without one); with the create defaults the
    requests get 402, no longer 400 for blank fields. The foundation tier is
    offered no Galera nodes, storage sizes or sizes.

## Files that matter

- `lib/vendor.py`: the vendor contract (module docstring), `Vendor`,
  `make_object`, `check_settings`, `settings_problems`, `applying_choices`,
  `SETTINGS`, `READY_STATUSES`,
  `ObjectNotFound`, `current_status`, `delete_found`, `require`.
- `lib/settings_fields.py`: the fields of the standardized settings, their
  groups, and the request-free value checks (`field_errors`).
- `lib/operations.py`: shared by shell and MCP; the task machinery.
- `lib/objects.py`: shell object registration, `shell_call`, `task_answer`.
- `lib/api_keys.py`, `lib/vendors.py` (discovery of the group's `vendor_*`),
  `lib/rest_client.py`, `functions.py`, `init.py`.
- `run_tests.py`, `tests/fixtures.py` (`MockApi`, `mock_api`, `--live`,
  `--deploy-free`, `--deploy`, `env_api_key` for `DBA_TEST_<VENDOR>_API_KEY`,
  `env_credentials(vendor, kind)` for a kind's key + org),
  `tests/unit/test_core.py`.
- `lib/topology/document.py` (load, save, hashes, `new_document`),
  `lib/topology/catalogue.py` (components, vendors, options),
  `lib/topology/validation.py` (`validate`, `deployable`),
  `tests/unit/test_topology.py`.
- `../docs/topology-manager-analysis.md`, `../docs/topology-manager-contract.md`.
- `../vendor_<name>/vendor.py`, `plugin.json` + `tests/unit/test_<name>.py`.
- `../__init__.py`: the group package. `tools/update_version/update_version.py`
  (repo root) lists the group's `general.py` and `package.json` paths.

## Next steps

1. Topology manager, rest of phase 2 (contract section 11): the five MCP tools
   (`dba.get_topology`, `dba.edit_topology` with an edit list against
   `base_hash`, `dba.get_deployment`, `dba.change_deployment`,
   `dba.delete_deployment`), the policy check and the store interface,
   `NodeAccess` / `NodeProvider` with a `FakeAccess`, moving the package
   downloaders out of `mcp_plugin`, and the ported pure-logic modules (GTID,
   `grastate.dat`). Open points are in contract section 12.
2. The vscode-extension: move from `util.*` to the `task.*` tools (see the MCP
   plugin's `context/dba.md`), then a dba UI on top of them.
3. The mariadb-shell release workflows (`shell-release.yml`, `rocky-linux.yml`)
   must bundle the `dba_plugin` group folder, and `scripts/verify_package.sh`
   must find the group's members (`vendor_<name>` -> `dba.vendor.<camel>`)
   one level down.
4. Run the plugins against a shell with `plugin.json` support: the vendors
   load after `dba_core`, and without `dba_core` each is reported by name.
5. Label filters on UpCloud load balancers and object storage and on MariaDB
   Cloud services, once their syntax is verified against objects that carry
   labels (their APIs accept `label` / `tags` parameters without an error).
6. Unverified: UpCloud monthly price = hourly x 672; Hetzner load balancer
   create live; the MariaDB Cloud create defaults end to end (a `--deploy` run
   on an account with a payment method); how Galera is sized on a tier that
   offers it.
7. A per-vendor hook in `validate_settings`, so rules that need the vendor's
   offer (MariaDB Cloud's `vendor_settings.service_type` against the topology)
   are reported before a create task starts.

## Gotchas / things not to repeat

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
- Docstrings are parsed: a line ending in `:` is a section header (also inside
  Args), and every parameter must be documented.
- Through the shell global a `mysqlsh.Error` arrives as itself (older shells: as
  `RuntimeError`).
- Create settings on the CLI: `--name=db1 --size=...` map into the `settings`
  dict; an error reads `ERROR: Error: ...` (older shells: `Error: Shell Error: ...`).
