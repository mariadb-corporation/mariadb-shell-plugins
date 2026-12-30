# dba_plugin: vendors and the vendor tools

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). Paths are relative to `dba_core/` unless they name a vendor folder.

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
- **What the provisioner needs from a vendor** (all standardized, so the
  provider never names a vendor):
  - the object type `placement_groups` (Hetzner spread placement groups,
    UpCloud anti-affinity server groups);
  - the VM settings `placement_group`, `volumes` (existing ones, attached at
    create) and `firewall_rules` (rules on the VM itself, for a vendor
    without firewall objects: UpCloud). A vendor offers one by listing it in
    `create_settings[vms]["supported"]`;
  - `Vendor.addresses(type, obj)` -> `{public, private}` through the
    vendor's `_addresses_<type>`;
  - `vendor.firewall_rule(rule, protocols)` checks one standardized rule for
    every vendor (Hetzner takes CIDR only, so it turns addresses into /32 or
    /128); Hetzner updates a firewall's rules in place (`set_rules`).
  - a `_delete_<type>` reads again what the object is attached to before
    detaching it (`delete_found` gets objects listed before other deletes:
    Hetzner refuses to detach a firewall or volume from a deleted server);
  - UpCloud sets a new server's rules only once it has left `maintenance`
    (`_poll_server`, `SETUP_TIMEOUT`), and deletes the server if that fails.
- **Reading operations share an open vendor** per vendor, project, key
  context and API key (`operations.shared_vendor`), so its connections stay
  open between calls; a new key gets a new vendor. Tasks open their own.
  `open_vendor`/`shared_vendor` take `endpoint` (`{"url"}`, the
  `Vendor(endpoint=)` of `endpoints`): for a vendor that `needs_endpoint`
  the one stored with its key is used and a given one ignored; for others
  the caller's, such as a container target's engine, which is part of the
  shared key (one vendor per engine).
- **A vendor without API key or VMs** (`vendor_container`): `api_key_required
  = False` (no key read, `list_vendors` reports it, `check_api_key_options`
  refuses storing one, the MCP instructions ask for a key only where it is
  required); its engine is not `needs_endpoint` (no key to store it with):
  the target's `endpoint` setting names it, else it is discovered as the
  Docker CLI does; `node_provider` names the
  provisioner class of a topology target where it is not `NodeProvider`.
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
  `shared_vendor` path). `Vendor(api_key, project,
  organization)`; `shared_vendor` keys on the organization too.
  `api_keys.is_dba_secret(name)` is the test fixtures' filter for both kinds.
  `list_vendors` adds `supports_organization` and, for such a vendor,
  `api_key_organizations` ({project: org}); `list_api_keys` entries carry
  `organization`. The VS Code extension's key dialog follows separately.
- **Endpoints** (`lib/endpoints.py`), for a vendor with `needs_endpoint`
  (its API runs on the user's machines: Proxmox VE): the key is stored with
  an endpoint `{url, ca_certificate | certificate + fingerprint,
  addresses}` (`make_endpoint`, `check_endpoint`, `describe`). Trust is a CA
  certificate (host name checked) or one server certificate pinned by its
  SHA-256 fingerprint (read from the server at store time, names not
  checked); `ssl_context` is the only TLS context the REST client gets, so
  the trust is checked before the token is sent. `addresses` is an optional
  range of fixed IPv4 addresses (`parse_address_range`: `a.b.c.230-239`, a
  full range or one address, at most 4096) the vendor may give servers,
  stored per project with the key. Set with `dba.set.apiKey` (endpoint,
  tls_ca_certificate, tls_fingerprint, address_range), the MCP tool
  `dba.set_api_key`, `mcp setup --dbaEndpoint --dbaTlsCaFile
  --dbaTlsFingerprint --dbaAddressRange` (each refused before the key is
  read: `operations.check_api_key_options` holds every rule that needs
  no request, for `set_api_key` and `mcp setup` alike) or the setup menu.
  `api_key_fields` lets a key be asked for in parts (Proxmox: user, realm,
  token name, secret), and `endpoint_help` words the menu's CA and
  fingerprint hints; a vendor that checks a key on store reports what its
  API said (`token`, `version`, `privileges`), and nothing is stored on a
  rejection. `store_api_key` removes the old organization and endpoint
  before it writes, and keeps no key whose endpoint or organization could
  not be stored.
- **Proxmox VE** (`vendor_proxmox/vendor.py`; README has the grants, the
  settings and the container-versus-VM tests):
  - Key `<user>@<realm>!<token>=<secret>` with an endpoint; a cluster has no
    projects, so the `dba_project` label applies.
  - `vms` are unprivileged LXC system containers (`kind` lxc; qemu VMs
    later) from Proxmox's Debian template, with `nesting=1` (Debian 13's
    systemd needs it), no swap, size presets `<c>c-<m>g`, `disk_gb`, in a
    resource pool (required), SSH keys for root (`ssh_keys` is a required
    create setting; `kind` is checked by its strict field choices). Location = the cluster
    node, else the online node with most free memory that fits.
  - Guests are the plugin's by pool membership plus a `dba-labels: {json}`
    line in their notes - NOT tags: a token whose rights come from its pool
    gets 403 setting tags at create (checked on `/vms/<id>` before the guest
    is in the pool).
  - `/cluster/resources` lags a few seconds (a new guest has no name and an
    old status), so listing reads each guest's `status/current`. After a
    delete the guest has left the pool and the token gets 403 on it: that
    403 means gone (`_gone`): `current_status` and `delete_found` raise
    `ObjectNotFound` (the provisioner takes that as deleted), and a guest
    gone between the listing and its `/config` read is left out of
    `_pooled`. A new guest is missing from the listing for more than 5 s
    (and its config answers 403 for ~2 s, until it joins the pool), so the
    listing alone lets a second create of the same name through: a create
    claims its name in-process, like an address (`_claims`, ended when the
    create fails, the guest is deleted - a replaced node takes its name
    again - or after `TASK_TIMEOUT`). Two processes creating one name at the
    same moment still can.
  - A create reads the cluster once (`_resources_and_pools`, then
    `_pooled` over that listing) for the name check, the placement and the
    addresses taken, and makes no request under `_CLAIM_LOCK`; a status poll
    stops asking for a create task once it saw it end well
    (`_tasks_done`).
  - Status: `creating` while the create task runs (`create_failed: ...`),
    then Proxmox's; a running container is `starting` until it has an IPv4
    address (from the API, no guest agent); its one LAN address is both
    public and private.
  - `_update_vms` changes labels only, in place of the JSON in the notes'
    line; the provisioner's relabel after any design change needs it.
  - Two creates at the same moment on different nodes can get one id from
    `/cluster/nextid`: the loser answers `....conf' failed: File exists`,
    not `already exists` (`_ID_TAKEN` retries both).
  - Private network: settings `private_network` (VNet) and `gateway` (name
    or address). Alone: `net0` on the bridge (eth0), `net1` on the VNet
    (eth1); with a gateway: `net0` on the VNet with `gw=`. The create adds
    the labels `dba_private_network` / `dba_gateway` (`vendor.py`
    constants), from which `_status_vms` tells which address is which. The
    next free address comes from `/cluster/sdn/vnets/<v>/subnets` (the
    limited token reads it; not the zone, so the MTU is the class's
    `private_network_mtu`), claimed per VNet. A gateway made again takes the
    `gw=` its deployment's guests name (`_expected_gateway`); a delete
    releases the guest's addresses with its name.
  - `private_network.py`: `dba.vendor.proxmox.createPrivateNetwork(name,
    options)`, with the key of project `admin`: zone, VNet, subnet, `PUT
    /cluster/sdn`, ACL for the token of project `default`. Refuses where
    others' SDN changes are pending (applying applies all). A shell
    function only, no MCP tool: it changes the cluster's network.
  - `address`: dhcp, a given IPv4, or the next free one of the endpoint's
    range, with prefix and gateway from `/nodes/<n>/network/<bridge>`;
    taken = any pooled guest's `net0 ip=` plus in-process claims under
    `_CLAIM_LOCK` (parallel creates).
  - Free (`_free_to_create_vms`/`_free_vms` True): the user's own machines,
    so agents may create and delete without `--allowDbaBilledObjects`.
  - `login_user = "root"`, `locations_are_hosts = True` for the provisioner.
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
    = gone, else listing); up to 6 failed polls in a row are warnings.
    Hetzner accepts a server before it has a place for it and removes it
    again; only the create action tells why, so its `_status_vms` answers
    `create_failed: <reason>` for that 404 (as Proxmox VE's does). A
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
    Hetzner/UpCloud have none (billed). `operations.create_object` /
    `delete_object` ask the policy (`policy.check_call`, see
    topology-manager.md) before any task starts, with `billed` as a function
    the policy calls only for an agent; delete's finds the object, and the
    task deletes that one. The MCP plugin passes an agent caller and
    `DefaultPolicy(allow_billed=mcp setup --allowDbaBilledObjects)`.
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

## Current state

- Core and four vendors built, with mock-API unit tests per vendor and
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
  - The topology deploy and delete on Hetzner and UpCloud (one async node
    each, no volume): Debian 13 from both catalogue images, the private
    network, cloud-init user `dba` with sudo, Hetzner placement groups and
    firewalls, UpCloud server groups (`anti_affinity`) and VM firewall rules;
    a 10 GB data volume each, kept by a delete and attached again (same
    data) by the next deploy, which reuses the deployment id; then a delete
    with `delete_data` leaving nothing.
    UpCloud's server firewall is stateful: with inbound rules ending in a
    drop, the node's outbound traffic and its replies pass.
  - Proxmox VE, with the limited token only: create (also with a fixed
    address from the range, reachable by SSH), list, resize, restart, stop
    and delete of containers; the provisioner's plan, apply and destroy of a
    three-node group spread over three hosts, a second plan empty; a second
    create of a name just created is refused, and deleting a guest already
    deleted is not found. Galera
    in unprivileged containers (SST, IST, crash rejoin) installed by hand.
  - MariaDB Cloud: every read; a serverless service (`serverless-standalone`)
    created from its topology alone and deleted, by the deploy suite (ready
    in about 1 s, gone in about 2-3 min). The API takes the default
    `0.0.0.0/0` allow list, and a session opens on `connection_address` with
    `connection_credentials` (`SELECT 1`, no explicit SSL mode needed). Dedicated services need a payment
    method on the account (HTTP 402 without one); with the create defaults the
    requests get 402, no longer 400 for blank fields. The foundation tier is
    offered no Galera nodes, storage sizes or sizes.
