# MariaDB DBA Plugin

This folder contains the core of the **MariaDB DBA Plugin** for MariaDB Shell. It registers the global
`dba` object, which deploys and manages MariaDB Server and MariaDB Galera Cluster
deployments on cloud vendors: managed MariaDB services where a vendor offers them, and
the VMs, volumes, networks and the rest of the infrastructure to run MariaDB on.

The plugin is the `dba_plugin` [plugin group](https://dev.mysql.com/doc/mysql-shell/en/mysql-shell-plugins-groups.html):
a folder without an `init.py` whose subfolders the shell loads as plugins. `dba_core`, this
one, creates `dba` and `dba.vendor`. Each cloud vendor is a plugin of its own next to it,
`vendor_<name>`, that adds `dba.vendor.<name>` and implements the vendor interface in
[`lib/vendor.py`](lib/vendor.py). The `dba` functions take the vendor's name and work the
same for every vendor:

| Vendor plugin | Vendor name | Feature set |
| --- | --- | --- |
| [`vendor_hetzner`](../vendor_hetzner/README.md) | `hetzner` | CoreCompute |
| [`vendor_upcloud`](../vendor_upcloud/README.md) | `upcloud` | CoreCompute |
| [`vendor_proxmox`](../vendor_proxmox/README.md) | `proxmox` | CoreCompute (a cluster of your own; no object types yet) |
| [`vendor_mariadb_cloud`](../vendor_mariadb_cloud/README.md) | `mariadb_cloud` | ManagedService |
| [`vendor_container`](../vendor_container/README.md) | `container` | Containers |

The functions are also offered as MCP tools by the [MCP plugin](../../mcp_plugin/README.md)'s
`dba` group. Clients limit how many tools may be active, so one tool there carries several
functions, chosen with its `detail` or `action`.

## Feature sets and object types

A vendor reports the **feature sets** it implements:

- `ManagedService` - managed MariaDB services the vendor deploys and operates.
- `CoreCompute` - infrastructure to run MariaDB Server or a Galera Cluster on.
- `Containers` - containers on the user's own container engine, with their volumes and
  networks: a topology's nodes on one machine.

Objects are named with **standardized object types**, whatever the vendor calls them:
`managed_mariadb_services`, `vms`, `volumes`, `networking`, `firewalls`,
`load_balancers`, `dns`, `object_storage`, `ssh_keys`, `placement_groups` (groups
whose VMs the vendor runs on different hosts) and `containers`.
`dba.list.vendor.objectSupport()` lists them with the settings to create them with, and
`dba.list.vendor.objectSupport(vendor)` what one vendor supports.

## Shell functions

| Function | MCP tool | Description |
| --- | --- | --- |
| `dba.list.vendors([featureSet])` | `dba.get_vendor_info` (`vendors`) | The vendors, all or those implementing a feature set, with the projects an API key is stored for. |
| `dba.set.apiKey(vendorName, key[, project, organization])` | `dba.set_api_key` (`--gui`) | Stores a vendor's REST API key in the shell's secret store. |
| `dba.list.vendor.objectSupport([vendorName])` | `dba.get_vendor_info` (`object_types`) | The standardized object types, or what a vendor supports. |
| `dba.get.vendor.objectInfo(vendorName, objectType[, project])` | `dba.get_vendor_info` (`offers`) | What of a type can be created: sizes (architecture, cores, RAM, disk, included traffic, prices), locations, images, versions. |
| `dba.get.vendor.objectSettingsInfo(vendorName, objectType[, project])` | `dba.get_vendor_info` (`settings`) | The settings to create objects of a type with, described for a dialog, with the values the vendor offers to choose from. |
| `dba.validate.vendor.objectSettings(vendorName, objectType, settings[, project, objectName])` | `dba.change_vendor_object` (`dry_run`) | Checks the settings to create an object with - or, with `objectName`, to change it with - against what the vendor offers too, without changing anything. |
| `dba.list.vendor.objects(vendorName, objectType[, tags, project])` | `dba.get_vendor_info` (`objects`) | The deployed objects of a type, filtered by tags and project. |
| `dba.get.vendor.objectStatus(vendorName, objectType, objectName[, project])` | `dba.get_vendor_info` (`status`) | The current status of one object. |
| `dba.create.vendor.object(vendorName, objectType, settings[, project])` | `dba.change_vendor_object` (`create`) | Starts a task creating an object with the given settings. |
| `dba.update.vendor.object(vendorName, objectType, objectName, settings[, project])` | `dba.change_vendor_object` (`update`, `--gui`) | Starts a task changing an object, by name or id, with only the settings that change. |
| `dba.delete.vendor.object(vendorName, objectType, objectName[, project])` | `dba.change_vendor_object` (`delete`) | Starts a task deleting an object, by name or id. |

Every vendor object has the same functions without the vendor name:
`dba.vendor.<name>.featureSet()`, `objectSupport()`, `objectInfo()`,
`objectSettingsInfo()`, `validateObjectSettings()`, `listObjects()`, `objectStatus()`,
`createObject()`, `updateObject()` and `deleteObject()`.

An MCP server started without `--gui` - one an agent talks to - offers only the tools that
read.

### Creating, updating and deleting are background tasks

Creating takes minutes, a managed service far longer, so `dba.create.vendor.object`,
`dba.update.vendor.object` and `dba.delete.vendor.object` do not wait for it. They check
what they can at once - the vendor, its API key, that it can create, update or delete the
type, the settings - then start a task of the shell's task manager (task type `dba`) and return its
`task_id`. The task:

- **creates** the object and then waits until the vendor reports it ready to use
  (`running`, `started`, `available`, `online`, `active`, `ready`), up to an hour, with
  the object as its result; a status naming a failure or an error fails it;
- **updates** the object and then waits until it is ready again (or stopped, where it
  was), up to an hour, with the object as its result;
- **deletes** the object and then waits until the vendor no longer lists it, up to half
  an hour, with the object as it was and what the vendor reported as its result.

Each status the vendor reports on the way is a message of the task. Follow it with
`task.get(taskId[, since][, waitMs])` in the shell, or the `task.get` MCP tool; list the
tasks with `task.list("dba")`. `task.cancel(taskId)` stops the waiting, not the vendor:
what it already started goes on there. One object is worked on by one task at a time.

Tasks live in the process that started them, so the process must not end under them:

- **On the command line** the call waits for its task:
  `mariadb-shell -- dba create vendor object hetzner vms --name=db1 ...` writes the
  vendor's statuses to stderr as they come and prints the object once it is ready, or
  fails with the task's error and exit code 1. Ctrl+C cancels the task.
- **A script** (`-f`, `-e`) that ends with tasks still running waits for them before the
  shell exits; Ctrl+C stops the waiting.
- **An interactive session** that ends with tasks still running says which stop with it.

```python
dba.set.api_key("hetzner", "<token>", "prod")
dba.list.vendors("CoreCompute")
dba.get.vendor.object_info("hetzner", "vms", "prod")["sizes"]
started = dba.create.vendor.object("hetzner", "vms", {
    "name": "galera-1", "size": "cx32", "location": "fsn1", "image": "debian-13",
    "ssh_keys": ["admin"], "labels": {"cluster": "galera"},
}, "prod")
task.get(started["task_id"], 0, 30000)    # waits up to 30 s for news
dba.list.vendor.objects("hetzner", "vms", "cluster=galera", "prod")
dba.get.vendor.object_status("hetzner", "vms", "galera-1", "prod")
dba.delete.vendor.object("hetzner", "vms", "galera-1", "prod")
```

### Objects

Every object is reported in one shape: `object_type`, `id`, `name`, `status` (in the
vendor's words, or `active` for an object the vendor gives no state), `state` (the same
words for every vendor: `ready`, `pending`, `stopped`, `deleting`, `failed` or
`unknown`), `location`, `labels`, `created`, `vendor_type` (what the vendor calls it) and
a compact `properties` dict of what else matters about it, such as addresses.

Listing by tags or project asks the vendor to filter where its API does - Hetzner for
every type, UpCloud for servers, storages and networks - and filters what comes back all
the same.

### Settings

`dba.create.vendor.object` takes standardized settings - `name` always, plus per type,
for example `size`, `location`, `image` and `ssh_keys` for `vms` - and `labels` and
`vendor_settings`, a dict merged into the vendor's own request as is, for whatever the
standardized ones do not cover. A setting the vendor does not support is refused rather
than ignored, and every rule that needs no request to the vendor - a required setting,
the format of a value - is checked before a create task starts. VMs are only
created with SSH keys, so that no root password is created and handed back.

A vendor may take **settings of its own** next to the standardized ones - Hetzner's
`enable_ipv4`, `volumes` and `placement_group` for a VM, UpCloud's storage `tier`,
MariaDB Cloud's `ssl_enabled`. They are given like any other setting and go into the
vendor's request where the vendor takes them (`enable_ipv4` as `public_net.enable_ipv4`).

### Settings for a dialog

`dba.get.vendor.objectSettingsInfo(vendor, type[, project])` describes every setting a
vendor takes for a type, so that a client - the VS Code extension - can render a dialog to
create an object without knowing the vendor. It answers:

- `vendor`, `display_name`, `object_type`;
- `groups` - the dialog's sections, in order: `key`, `caption`, `description` (help text
  for the section) and `position`;
- `settings` - each setting by its key. **Order them by `position`**: the shell hands a
  dict over with its keys sorted.

Each setting has:

| Attribute | Meaning |
| --- | --- |
| `key`, `position` | Its key in the settings, and its place in the dialog (from 1). |
| `group` | The section it is shown in, a key of `groups`. |
| `caption`, `description` | Its label and its help text. |
| `type` | `string`, `text` (several lines), `integer`, `boolean`, `list`, `dict` (key/value pairs) or `object_list` (a list of dicts, each described by `item_fields`). |
| `required`, `default` | Whether it must be given; the value the vendor uses when it is not. |
| `minimum`, `maximum` | The range of an integer. |
| `min_length`, `max_length`, `max_bytes`, `pattern`, `format` | What text must be: `pattern` is a regular expression the whole value matches, `format` one of `cidr`, `ip_or_cidr`, `port`. For a `list`, they apply to each item. |
| `key_pattern`, `value_pattern`, `value_max_length` | What the keys and values of a `dict`, such as labels, must be. |
| `item_type`, `item_fields` | The type of a list's items; the fields of an `object_list`'s dicts (a firewall's rules, a load balancer's services) or of the dicts a list's items may be. |
| `choices` | The values to choose from: `value`, `caption`, `description` and `details` - all else the vendor says about it, such as a size's `cores`, `memory_gb`, `disk_gb`, `architecture`, `category`, `prices` per location and the `locations` it is offered in, or a deployed object's `id`, `location` and `state`. |
| `choices_from` | Where the choices come from: `{"info": key}` - what the vendor offers (`objectInfo`) - or `{"objects": type}` - what is deployed, which a dialog can offer to create with that type's own settings info. |
| `strict` | Whether the value must be one of the choices; otherwise they are suggestions (an image may be given by its id). |
| `filter` | Which choices apply with the other settings chosen: a list of `{setting, detail, selected_detail}`. A choice applies when its `details[detail]` is, lists or is listed by the value of `setting` - or, with `selected_detail`, by that detail of the choice selected for `setting`. A choice without the detail always applies. For example a Hetzner size is offered in the locations its `locations` list, and a private network fits when its `location` is the `network_zone` of the location chosen. |
| `prices` | What the setting itself costs, per location, such as a public IPv4 address. |
| `display` | How to show the choices: `style` (`select`, `cards`, `table`, `checkboxes`), `columns` of a table (`key`, `caption`, `unit`; `prices.hourly` and `prices.monthly` are the price at the location chosen), `group_by` (details to group the choices by, such as Hetzner's `cpu_type` and `category`, or an image's `os_flavor`) and `item_caption` (the detail to label a choice with, such as an image's `os_version`). |
| `is_updatable` | Whether `dba.update.vendor.object` can change it once the object is deployed - for a dialog that changes an object. False for every setting where the vendor does not update the type. |
| `grows_only` | For an updatable number, such as a volume's size: a change must be more than the object has. |
| `advanced` | Whether a dialog may tuck it away. |
| `vendor_specific`, `vendor_key` | Whether it is the vendor's own setting, and where it goes in the vendor's request. |

`dba.validate.vendor.objectSettings(vendor, type, settings[, project])` checks settings
before a dialog lets them be applied. It runs every check creating an object runs before its
task starts and, when they pass, checks the values against the vendor: a size, location
or version it does not offer, or not with the other settings given, and an object named
that is not deployed, are errors; a value of a setting whose choices are suggestions is a
warning. It answers `valid`, `errors` and `warnings`; each problem has a `message` and
`settings`, the keys it is about, for the dialog to mark. Nothing is created.

```python
info = dba.get.vendor.object_settings_info("hetzner", "vms", "prod")
for setting in sorted(info["settings"].values(), key=lambda s: s["position"]):
    print(setting["position"], setting["group"], setting["caption"], setting["type"])
dba.validate.vendor.object_settings("hetzner", "vms", {
    "name": "galera-1", "size": "cx32", "location": "fsn1", "image": "debian-13",
    "ssh_keys": ["admin"], "enable_ipv4": False, "networks": ["galera-net"],
}, "prod")
```

### Changing an object

`dba.update.vendor.object(vendor, type, objectName, settings[, project])` takes only the
settings that change, each one the settings info marks `is_updatable`; any other is
refused before the task starts. New `labels` replace the object's labels (`None` or `{}`
removes them), and a vendor without projects of its own keeps the `dba_project` label.
What can change depends on the vendor - see its README: a name and labels for most
objects, a volume's size (it only grows), a DNS zone's TTL, a managed service's size,
nodes, storage and allowed addresses.
`dba.validate.vendor.objectSettings(vendor, type, settings, project, objectName)`
checks the settings to change that object with - a `grows_only` setting against what the
object has, and the choices that depend on other settings (a size on the location) by
what the object has for those - as a dialog's apply button needs it.

```python
dba.validate.vendor.object_settings("hetzner", "volumes", {"size_gb": 100}, "prod", "data1")
dba.update.vendor.object("hetzner", "volumes", "data1", {"size_gb": 100}, "prod")
```

## API keys and projects

Keys are kept in the shell's secret store, one per vendor and project:

- `GUI:DBA_API_KEY:<vendor>:<project>` - stored by `dba.set.apiKey` or the `--gui` MCP
  server, and used by the shell functions and the VS Code extension.
- `MCP:DBA_API_KEY:<vendor>:<project>` - stored by
  `mariadb-shell -- mcp setup --setDbaApiKey=<vendor> [--dbaProject=<project>]`, and used
  by an MCP server an agent talks to. Such an agent creates and deletes only pay-per-use
  objects at their smallest, with no fixed charge (`Vendor.is_free_to_create` /
  `Vendor.is_free`, e.g. a MariaDB Cloud serverless service with the smallest storage size),
  unless the user allows objects with fixed or larger costs with
  `mariadb-shell -- mcp setup --allowDbaBilledObjects=true`.

A vendor whose key can reach several organizations (`supports_organization`: MariaDB
Cloud) can have the organization stored with the key, as
`<context>:DBA_ORGANIZATION:<vendor>:<project>` (`dba.set.apiKey`'s `organization`,
`mcp setup --dbaOrganization`). It is stored and deleted with the key of the same project,
and a project using the `default` key uses the `default` key's organization.

A vendor whose API runs on the user's own machines (`needs_endpoint`: Proxmox VE) has its key
stored with an endpoint, `<context>:DBA_ENDPOINT:<vendor>:<project>` (JSON, see
[`lib/endpoints.py`](lib/endpoints.py)): the API's URL and the certificate it is trusted by -
a CA's certificate (`--dbaTlsCaFile`, `dba.set.apiKey`'s `tls_ca_certificate`), or the
server's own, pinned by its SHA-256 fingerprint (`--dbaTlsFingerprint`, `tls_fingerprint`),
or else the system's CAs. The trust is part of the TLS handshake, so the key never reaches a
server that fails it. The endpoint is stored, deleted and read with the key, like an
organization. A vendor that implements `Vendor.check_api_key` (Proxmox VE) has a key checked
against its API before it is stored, and a key it rejects is not stored.

The project is `default` when none is named. A vendor whose API has projects of its own
(a Hetzner Cloud token belongs to one project) needs a key per project. For the others the
project is a label: what is created for a project gets the label `dba_project=<project>`,
listing a project filters on it, and the `default` key serves every project that has none
of its own.

## Writing a vendor plugin

A vendor plugin is a folder `vendor_<name>` in the `dba_plugin` group, next to
`dba_core`, with:

- `vendor.py` - a `dba_plugin.dba_core.lib.vendor.Vendor` subclass, registered with
  `@dba_plugin.dba_core.lib.vendors.register`. It names the vendor and its feature sets, creates
  its API client (`dba_plugin.dba_core.lib.rest_client.RestClient`, the one HTTP client every
  vendor uses), and implements `_list_<type>` for each object type it supports, plus
  `_info_<type>`, `_create_<type>`, `_update_<type>`, `_delete_<type>` and `_status_<type>` as far as it
  supports them. The module docstring of `lib/vendor.py` is the contract. The settings
  each type requires and supports go in `create_settings`, rules that span settings and need no request in
  `_check_<type>(settings)` (raising `SettingError` with the keys concerned; a single
  value's range, form or choices belong in its field, and whole numbers and booleans
  arrive typed), and what
  differs from the standardized fields of `lib/settings_fields.py` - a range, the
  source of the choices, `is_updatable`, settings of its own - in `settings_fields`, with
  `settings_order` and `settings_groups` where its own console orders and words them
  differently.
- `init.py` - `dba_plugin.dba_core.lib.objects.register_vendor_plugin(<the class>)`, which
  adds `dba.vendor.<name>` and its functions.
- `plugin.json` - `{"requires": ["dba.vendor"]}`, so the shell loads the vendor plugin
  only after `dba_core` created `dba.vendor`, and reports it by name when `dba_core` is
  missing.
- `__init__.py` - importing nothing. The shell refuses to register a function twice, so
  `init.py` must run once only.

The vendors' own Python SDKs are deliberately not used: they need packages the shell does
not bundle (`requests`, `python-dateutil`), and MariaDB Cloud has none. All the APIs are
JSON over HTTPS, so the shared client on the bundled `httpx2` serves them alike, with the
same retries (a 429 always; a 502, 503, 504 or a failed connection for idempotent
requests, honouring `Retry-After`) and the same error messages.

## Tests

```bash
cd dba_plugin/dba_core
mariadb-shell --py -f run_tests.py                       # the core and every vendor plugin
mariadb-shell --py -f run_tests.py --vendors=hetzner     # the core and one vendor
DBA_TEST_HETZNER_API_KEY=... mariadb-shell --py -f run_tests.py --live   # + read-only live tests
```

The tests run against a mock of each vendor's API (the `mock_api` fixture in
[`tests/fixtures.py`](tests/fixtures.py)) and keep their secrets in a temporary shell
config home with the plaintext credential helper. The live tests only read - they list
objects and offerings - and run for each vendor whose `DBA_TEST_<VENDOR>_API_KEY` is set.
