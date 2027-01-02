# Topology manager in dba_plugin: phase 2 contract

Status: draft; the decisions of section 10 are agreed. Section 11 says what
of it is built.

This document fixes what phase 2 of
[topology-manager-analysis.md](topology-manager-analysis.md) builds against:
the project file, the four MCP tools, the status answer, the actions, and
the Python interfaces between the layers. The extension, the Workbench and
agents build on the tools; the engine of phases 3 to 6 builds on the
interfaces. Section numbers of the analysis are cited as "A 4.5".

Three decisions the analysis left open are settled in section 10 (agreed
2026-12-23): how the engine runs SQL, the deployment lock, and TLS.

## 1. Conventions

- **Names.** MCP tools are `dba.<verb>_<noun>`. Each has a shell function
  of the same meaning, `dba.<verb>.<noun>` with camelCase options, as the
  vendor functions have today (`dba.get.vendor.objectStatus`).
- **Where the code lives.** Everything is in `dba_plugin/dba_core`. The MCP
  wrappers in `mcp_plugin/lib/dba_functions.py` only translate arguments,
  pass the caller on and turn `DbaError` into a tool error, as they do for
  the vendor tools. `dba_plugin` imports nothing from `mcp_plugin`.
- **Errors** are messages a person can act on. A message names what was
  refused, why, and what to do. Validation findings also carry a stable
  `code` (section 3.6), because the editor attaches them to figures.
- **Names in the file** (topology, target, set, group) match
  `[a-z]([a-z0-9-]*[a-z0-9])?`. A topology name has at most 20 characters, the others
  at most 12, so a node name fits a host name and a label value (63
  characters at the vendors).
- **Hashes** are opaque strings. A caller passes back what it was given and
  never computes one.
- **Times** are ISO 8601 in UTC. **Sizes** are GB. **Durations** are
  seconds.
- **Secrets** never appear in a file, an argument, an answer, a task
  message or a history record (A 4.2, A 10).

## 2. Terms and ids

| Term | Meaning | Id |
|---|---|---|
| Topology | The design in one project file | The file's `name` |
| Target | Where a topology is deployed: a vendor and its settings | Its name in the file |
| Deployment | One topology deployed to one target | `deployment_id`: a random UUID, for example `3f2b8c1e-9d4a-4b6e-8f0a-1c2d3e4f5a6b`, made with the target and held in the file (section 3.5); on a local vendor one this machine's record holds. Its short form `dp-` and the UUID's first 12 hex digits, for example `dp-3f2b8c1e9d4a`, is what labels and names carry (section 8). Shown to people as `<topology>/<target>`, for example `shop/test` |
| Database set | MariaDB nodes that replicate with each other in one kind | Its name in the file |
| Node group | Nodes of one shape: a count and the components they host | Its name in the file |
| Node | One VM, or on containers one group of containers with one address | `<topology>-<target>-<group>-<index>`, for example `shop-test-db-2` |
| Component instance | One component on one node | `<node>/<component>`, for example `shop-test-db-2/mariadb`. A third part, an instance name, is reserved (A 17.5) |

Node indexes start at 1. A removed node's index is free again, and a new
node takes the lowest free index. A database node's `server_id` is its
index.

## 3. The project file

One JSON file per topology, `<name>.topology.json`, written with sorted
keys and two-space indentation so that diffs stay small. Maps keyed by name
are used in place of lists wherever order has no meaning. Only the tools
write it.

### 3.1 Example

```json
{
  "deployments": {
    "test": {
      "deployment_id": "3f2b8c1e-9d4a-4b6e-8f0a-1c2d3e4f5a6b",
      "design_revision": "9b2e41c07a55",
      "host_keys": {
        "shop-test-db-1": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl",
        "shop-test-db-2": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBkCgtJ2gpQbwnjSL8Ke6QbXAfUj1b5MgmuMVaKXNPsS"
      },
      "project": "shop-test",
      "vendor": "hetzner"
    }
  },
  "design": {
    "components": {
      "agent": {"collectors": ["node", "mariadb"], "interval": 60},
      "nginx": {"certificate": "self_signed"}
    },
    "groups": {
      "db": {"components": ["mariadb", "rest_daemon", "agent"], "count": 2, "set": "main"},
      "mgmt": {"components": ["monitoring", "garbd"], "count": 1, "set": "main"},
      "proxy": {"components": ["nginx", "agent"], "count": 1}
    },
    "links": [],
    "sets": {
      "main": {"kind": "galera", "options": {}, "packages": "community", "tls": "on", "version": "11.8"}
    },
    "ssh_keys": {
      "anna": "ssh-ed25519 AAAAC3... anna@example.com"
    }
  },
  "format": "mariadb-topology/1",
  "layouts": {
    "logical": {"figures": {"set:main": {"left": 120, "top": 80}}},
    "physical": {"test": {"figures": {"node:db-1": {"left": 40, "top": 60}}}}
  },
  "name": "shop",
  "targets": {
    "local": {"vendor": "container"},
    "test": {
      "groups": {"db": {"size": "cx32", "volume": 40}, "mgmt": {"size": "cx22"}, "proxy": {"size": "cx22"}},
      "location": "fsn1",
      "network": "10.20.0.0/24",
      "project": "shop-test",
      "ssh_sources": ["203.0.113.4/32"],
      "vendor": "hetzner"
    }
  }
}
```

### 3.2 `design`

| Key | Value |
|---|---|
| `sets.<set>.kind` | `async` or `galera`. `raft` is reserved (A 9.3) |
| `sets.<set>.version` | A server series, `11.8`, or an exact version, `11.8.10`. A series means its newest patch at the first deploy. Later patches are applied only by the `upgrade` action |
| `sets.<set>.packages` | `community` (default) or `enterprise` (A 9.4) |
| `sets.<set>.tls` | `off`, `on` or `required` (section 10.3) |
| `sets.<set>.options` | Server options the engine does not own, as a map. Options the engine sets itself (A 3.1: `server_id`, binlog, GTID, `wsrep_*`, `read_only`) are refused here |
| `links` | Reserved. Must be `[]` in format version 1 |
| `groups.<group>.count` | 1 or more |
| `groups.<group>.components` | A list from section 3.3 |
| `groups.<group>.set` | Required when the group hosts `mariadb` or `garbd` |
| `components.<component>` | Settings that hold for every instance of a component; the keys per component are in section 3.3 |
| `ssh_keys.<name>` | A public key installed for the admin user on every node |

### 3.3 Components

| Component | Hosted by | Settings in `design.components` | Needs |
|---|---|---|---|
| `mariadb` | A group with a `set` | None; a server is described by its set | — |
| `garbd` | A group with a Galera `set` | — | The `garbd` package in the package repository (A 16.2) |
| `maxscale` | Any group | `listeners` | The download key |
| `rest_daemon` | Any group | `metadata_schema` | A `mariadb` or `maxscale` to connect to |
| `nginx` | Any group | `certificate`: `self_signed`, `acme` or `provided` | A `rest_daemon` in the topology |
| `agent` | Any group | `collectors` (list of `node` and `mariadb`, both by default), `interval` (seconds, default 15) | A `monitoring` in the topology |
| `monitoring` | One group of count 1 | `retention_days` (default 15) | — |
| `workbench` | The group hosting `monitoring`; on VMs only | `users` (names of those who may sign in, of 3 characters or more and none the node's system has; needed), `managers` (those of the `users` who may manage the deployment from it, by its `deployment_id`: every action but `deploy`, `delete` and `upgrade`, and the details `status`, `history` and `logs`; nobody without it) | On `proxmox` its template on a host, on cloud targets its server package in the package repository (A 16.4) |

A group's `components` list is what its nodes host. The same component may
be in several groups.

### 3.4 `targets`

A target holds only what differs per place.

| Key | Value | Vendors |
|---|---|---|
| `vendor` | A vendor name from `dba.get_vendor_info`: `container`, `hetzner`, `upcloud`, `proxmox`, `mariadb_cloud` | all |
| `project` | The vendor project whose API key is used | cloud, `proxmox`, `mariadb_cloud` |
| `location` | The vendor's location | cloud |
| `network` | The private range, as a CIDR | cloud |
| `ssh_sources` | Addresses or ranges allowed to reach SSH and 443 | cloud |
| `locations` | The cluster's hosts the set's nodes and the management node are spread over: each new node goes to the one with the fewest, the first listed on a tie; every online host without it (A 7.1) | `proxmox` |
| `groups.<group>.size` | The vendor's VM size; on `proxmox` cores and memory, such as `2c-4g` | cloud, `proxmox` |
| `groups.<group>.volume` | Data volume size; without it the data lives on the VM's disk | cloud |
| `groups.<group>.disk_gb` | Each node's disk in GB, its data included | `proxmox` |
| `groups.<group>.count` | Overrides the design's count for this target, for example fewer nodes on a laptop | container, cloud, `proxmox` |
| `publish.<component>` | A host port to publish, for example `{"nginx": 8443, "mariadb": 13306}`. Without `publish`: `mariadb` from 3310 and `monitoring` (Grafana) from 3300 | container |
| `endpoint` | The container engine's endpoint; found automatically without it (A 6.1) | container |
| `service` | The name of an existing managed service | `mariadb_cloud` |
| `private_nodes` | Reserved for the strict variant of A 7; must be absent or `false` | cloud |
| `jump_host` | An SSH host to reach the nodes through, `[user@]host[:port]`, where this machine does not reach their addresses itself; logged in with the design's keys. It may change while deployed. With a `private_network`: where this machine reaches the gateway, when not at its own address | cloud, `proxmox` |
| `private_network` | The cluster's virtual network (VNet) the nodes are on (A 7.1); only the gateway's node is on the hosts' network too, and the others are reached over SSH through it. Cannot change while deployed | `proxmox` |
| `gateway` | The group whose one node is the private network's gateway, not one hosting `mariadb`; the only group hosting `monitoring` without it. Cannot change while deployed | `proxmox` |
| `internet` | Whether the nodes of the `private_network` reach the outside through the gateway. Without it a new network is closed, and one deployed before stays as it is; the nodes get every package from the gateway | `proxmox` |
| `debian_mirror` | Where the nodes' Debian packages come from in place of Debian's archive, `http://<host>[:<port>]`, with the folders `/debian` and `/debian-security`; on a `private_network` only the gateway reaches it | `proxmox` |
| `os_updates` | Whether each node installs Debian's security updates daily; it does without the setting, and `false` leaves only what the image does itself. MariaDB is not restarted and the node not rebooted by it (section 6.1) | cloud, `proxmox` |
| `restart_window` | When the management node runs `update_os` every week by itself, as `Sun 03:00` in its own time; never without the setting. Needs a `workbench` with `managers` | cloud, `proxmox` |
| `workbench_host` | The name users reach the `workbench` by, of two parts or more; the node's name below `.internal` without it | cloud, `proxmox` |

### 3.5 `layouts` and `deployments`

- **`layouts.logical.figures`** holds one entry per figure of the logical
  view, and **`layouts.physical.<target>.figures`** one per figure of a
  target's physical view (A 15.3). A figure id is `set:<set>`,
  `group:<group>`, `node:<group>-<index>`,
  `component:<group>-<index>/<component>`, `clients` or `frame`. An entry
  has `left` and `top`, and optionally `width`, `height` and `collapsed`.
  A figure without an entry is placed by the editor. Zoom and scroll are
  not stored here.
- **`deployments.<target>`** holds the target's `deployment_id`, a random
  UUID that `dba.edit_topology` writes when it makes the target (or first
  writes a file from before the ids, whose next deploy otherwise writes
  it), so that every clone of the file in git names the same deployment.
  A new, renamed or copied target gets a new one; a file holding one id
  for two targets is refused (`deployment_id_twice`, blocking both). Once
  a deploy of the target succeeded, `deploy` adds `vendor`, `project` and
  `design_revision`, and updates them after each one: an entry with them
  is a deployment, which lets a colleague's shell find it. It is no
  status. Each node the tool created has its public SSH host key in
  `host_keys`, by node name (section 9.1), written as the node is made.
  A `delete` takes them all out again and keeps the id,
  under which the next deploy finds the volumes a delete kept. A container
  target has no entry here; its id is random, made at its first deploy,
  and its record is in the store (section 9.4).
- **A deploy is refused** (the plan's `blocked`, `what: "deployment_id"`)
  where objects at the vendor carry the label of the target's id under
  another topology or target name - a file or a target copied with its
  entry - or carry the target's names under another id.

### 3.6 Validation

Validation never needs a vendor request or a node. Each finding is
`{"code", "path", "message", "severity"}`; `path` is a JSON pointer into the
document, and `severity` is `error` or `warning`. A file with errors is
written all the same, so a design can be saved half done, but it cannot be
planned or deployed.

| Code | Rule | Severity |
|---|---|---|
| `format` | `format` is `mariadb-topology/1`; no unknown keys | error |
| `name` | Names match section 1 | error |
| `one_set` | Exactly one database set; `links` is empty | error |
| `set_needs_nodes` | Each set has at least one group hosting `mariadb` | error |
| `group_needs_set` | A group hosting `mariadb` or `garbd` names an existing set | error |
| `one_kind_per_node` | A group hosts at most one of `mariadb` and `garbd` | error |
| `galera_votes` | In a Galera set, database nodes plus `garbd` number at least three | error |
| `galera_even_votes` | That number is odd | warning |
| `garbd_kind` | `garbd` only in a Galera set, and only once per set | error |
| `async_nodes` | An async set with one node cannot fail over | warning |
| `component_needs` | The "Needs" column of section 3.3 | error |
| `monitoring_once` | At most one `monitoring`, in a group of count 1; `workbench` in the same group | error |
| `key_required` | `maxscale` or `enterprise` packages without a registered download key | error |
| `engine_option` | `options` names an option the engine owns | error |
| `target_setting` | A target setting its vendor does not know, or a group it does not have | error |
| `target_incomplete` | A target without a setting its vendor requires: on a cloud vendor `location`, `network`, `ssh_sources` and a size for every group; on `mariadb_cloud` the `service` | error, on that target only |
| `ssh_key` | A value that is no public key; no key at all with a cloud target | error |
| `ssh_open` | `ssh_sources` contains `0.0.0.0/0` or `::/0` | warning |
| `workbench_size` | A node with the `workbench` of less than 4 GB of memory or 16 GB of disk | warning |
| `not_available` | A component or kind this version cannot deploy yet (section 11), or not on that target | warning |
| `not_published` | A set's `version` names a series with no server package published for Linux on both architectures in the plugin's index; an exact version whose series is published at a later release only | error; warning for the exact version |

`target_incomplete` and `target_setting` block only their own target; the
other targets stay deployable. Findings that hold for some targets only
carry `targets`, the list of those targets.

The settings of components and targets are described as fields in the
catalog (`topology/catalogue.py`), in the shape the vendor objects' settings
use, and checked by that description. A file is stricter than a dialog:
`"3"` is no number and a single value is no list.

### 3.7 Revisions

- **`hash`** covers the whole document. It is the `base_hash` of an edit.
- **`design_revision`** of a target covers `design` and that target's entry,
  and nothing else. Moving a figure or adding another target does not
  change it. It is the value of the `dba_design` label (section 8) and the
  basis of the plan.

## 4. `dba.get_topology`

The details `packages` and `package_updates` read the package repository: see
[package-repository.md](package-repository.md), section 8.

Read-only.

| Argument | Meaning |
|---|---|
| `topology_path` | The project file. Without it, only `detail: "options"` is answered |
| `detail` | `document` (default) or `options` |

`detail: "document"` answers:

```json
{
  "path": "/work/shop/shop.topology.json",
  "hash": "c81e728d9d4c",
  "document": { "...": "the file, as in 3.1" },
  "validation": [
    {"code": "galera_even_votes", "path": "/design/groups/db/count",
     "message": "The Galera set `main` has 4 votes. Use an odd number: with 4, losing 2 nodes stops the set, as with 3.",
     "severity": "warning"}
  ],
  "targets": {
    "local": {"deployable": true, "design_revision": "1f0e3dad9990", "deployed": false},
    "test": {"deployable": true, "design_revision": "9b2e41c07a55", "deployed": true,
             "deployment_id": "3f2b8c1e-9d4a-4b6e-8f0a-1c2d3e4f5a6b", "in_sync": false}
  }
}
```

`in_sync` compares the target's `design_revision` with the one recorded at
the last deploy. It needs no vendor request; the live difference is the plan
(section 6).

`detail: "options"` answers what a form or an agent may choose from, so that
neither hard-codes it: the kinds with the actions each supports, the
components with their settings fields and what they need, the package
sources with their versions, whether a download key is registered (as
`true` or `false`, never the key), and the vendors that can be a target.
Settings fields have the shape `dba.get_vendor_info`'s `settings`
reports, so the editor's existing form code renders them.

## 5. `dba.edit_topology`

| Argument | Meaning |
|---|---|
| `action` | `create`, `edit` or `set` |
| `topology_path` | The project file |
| `name`, `kind`, `nodes`, `version` | `create`: the topology's name, the set's kind, its node count (3 by default) and server series (the newest by default) |
| `edits` | `edit`: a list of edits, applied in order, all or nothing |
| `document` | `set`: a whole document, replacing the file |
| `base_hash` | `edit` and `set`: the `hash` the change was made against. Required when the file exists |
| `dry_run` | Answer what would be written, and write nothing |

- **`create`** writes a new file with one set `main`, one group `db` and a
  target `local` on containers. It refuses a path that exists.
- **`edit` and `set`** refuse a stale `base_hash` with "The topology `<name>`
  changed since the version the change was made against. Read it again with
  dba.get_topology." Nothing is written then.
- **The answer** is that of `dba.get_topology` for the new file, plus
  `changed_targets`: the targets whose `design_revision` the change moved.
- **Deployment records are not editable.** `set` keeps the stored
  `deployments` whatever the document says; every action gives a target
  without an id its own (section 3.5).

### 5.1 Edits

Each edit is an object with `op` and its members. `null` as a value removes
a key.

| `op` | Members | Refused when |
|---|---|---|
| `set_set` | `set`, and any of `kind`, `version`, `packages`, `tls`, `options` | `kind` or `packages` changes while a deployment exists; `version` moves to an older series |
| `add_group` | `group`, `count`, `components`, `set` | The group exists |
| `set_group` | `group`, and any of `count`, `components`, `set` | `set` changes while a deployment exists |
| `rename_group` | `group`, `new_name` | A deployment exists |
| `remove_group` | `group` | — |
| `set_component` | `component`, `settings` | — |
| `add_target` | `target`, `vendor`, `settings` | The target exists |
| `set_target` | `target`, `settings` | `vendor`, `project`, `location` or `network` changes while its deployment exists |
| `rename_target` | `target`, `new_name` | Its deployment exists |
| `remove_target` | `target` | Its deployment exists; delete the deployment first |
| `set_ssh_key` | `name`, `public_key` (`null` removes) | — |
| `set_layout` | `view`, `target` (physical only), `figures` (`null` for a figure removes its entry) | — |
| `add_set`, `remove_set`, `add_link`, `remove_link` | Reserved | Always, in format version 1 |

"A deployment exists" is read from the deployment records and the store,
with no vendor request. Names are fixed while deployed because the labels
and node names carry them.

A change that a deployed target cannot follow in place is still accepted
when it is not in this list: it shows in the plan as a replacement
(section 6.2).

## 6. `dba.get_deployment`

Read-only.

| Argument | Meaning |
|---|---|
| `topology_path`, `target` | The deployment of a file's target |
| `deployment_id` | Or the deployment by id, or by its label (`dp-` and 12 hex digits), where the file is not at hand; then `vendor` and `project` say where to look |
| `detail` | `status` (default), `plan`, `resources`, `history` or `logs` |
| `component` | `logs`: a component instance id |
| `lines` | `logs`: how many lines, 200 by default |
| `limit`, `before` | `history`: how many records, and older than which record id |

Without `topology_path` and `deployment_id` it lists deployments: those in
the store of this machine, and with `vendor` and `project` those found there
by label. Each entry has `deployment_id`, `name`, `vendor`, `project`,
`topology_path` where known, and `state` where it can be had without
reaching the nodes.

`plan` needs the file. `status`, `resources`, `history` and `logs` work by
id as well, because everything they report is read from labels, the nodes
and the store.

### 6.1 `detail: "status"`

```json
{
  "deployment_id": "3f2b8c1e-9d4a-4b6e-8f0a-1c2d3e4f5a6b",
  "name": "shop/test",
  "vendor": "hetzner",
  "state": "degraded",
  "design_revision": {"deployed": "9b2e41c07a55", "file": "9b2e41c07a55"},
  "read_at": "2027-01-12T09:14:03Z",
  "operation": null,
  "sets": {
    "main": {
      "kind": "galera",
      "version": "11.8.10",
      "state": "no_tolerance",
      "tolerates": 0,
      "summary": "2 of 3 members are online. Losing one more stops the set.",
      "writer": "shop-test-db-1",
      "actions": ["switchover", "recover", "restart", "upgrade", "backup"],
      "members": [
        {"id": "shop-test-db-1/mariadb", "node": "shop-test-db-1", "role": "writer",
         "state": "online", "detail": "Synced", "position": "…:1042", "view": "primary"},
        {"id": "shop-test-db-2/mariadb", "node": "shop-test-db-2", "role": "reader",
         "state": "unreachable", "detail": null, "position": null, "view": null},
        {"id": "shop-test-mgmt-1/garbd", "node": "shop-test-mgmt-1", "role": "arbiter",
         "state": "online", "detail": null, "position": null, "view": "primary"}
      ]
    }
  },
  "links": [],
  "nodes": [
    {"name": "shop-test-db-1", "group": "db", "state": "ready",
     "private_address": "10.20.0.2", "public_address": "198.51.100.7",
     "components": [
       {"id": "shop-test-db-1/mariadb", "component": "mariadb", "state": "running"},
       {"id": "shop-test-db-1/agent", "component": "agent", "state": "running"}
     ],
     "os_updates": {"result": "ok", "updated_at": 1798765432, "pending": 0, "restart": ["mariadb"],
                    "reboot": false, "overdue": false}}
  ],
  "endpoints": [
    {"component": "nginx", "url": "https://198.51.100.9/", "purpose": "rest"},
    {"component": "monitoring", "url": "http://127.0.0.1:3300/grafana/", "purpose": "dashboards",
     "tunnel": "ssh -N -L 3300:127.0.0.1:845 dba@198.51.100.12"},
    {"component": "workbench", "url": "https://shop.example.lan/", "purpose": "workbench",
     "node": "shop-test-mgmt-1", "address": "198.51.100.12",
     "names": ["shop.example.lan", "webview.shop.example.lan"],
     "ca_certificate": "/etc/mariadb-shell-workbench/own-ca/ca.crt",
     "initial_passwords": "/etc/mariadb-shell-workbench/initial-passwords"}
  ],
  "findings": [
    {"severity": "error", "node": "shop-test-db-2", "message": "The node does not answer over SSH."}
  ]
}
```

An endpoint with a `tunnel` listens on its node's loopback address only: its
`url` answers on this machine while that command runs. Where the Workbench runs
next to `monitoring`, that endpoint has no `tunnel`: its `url` is Grafana below
the Workbench's name, behind the same login, with the Workbench's `node`,
`address` and `ca_certificate`, and in `names` the one name it needs.

A node's `os_updates` says how its daily security updates stand, null where it
has none (a container, `os_updates: false`) or does not answer. `result` is the
last run's: `ok`, `failed`, `held` (the set's first node did not answer, so
nothing was installed) or `waiting` for the first one. `updated_at` is when one
last succeeded, in seconds since 1970, and `pending` counts the security updates
left. `restart` names the components and services that still run with files an
update replaced, and `reboot` is whether the system asks for one. Only
`overdue`, no run that succeeded for three days, is a finding.

The Workbench's `names` have to lead to its `address` on each user's machine,
through DNS or the hosts file, and its authority has to be trusted there once.
`ca_certificate` and `initial_passwords` are files on the `node`, for an
administrator to read over SSH; the passwords are never read or shown by a tool.

States:

| Of | States |
|---|---|
| Deployment | `ok` (every set `ok`, every component `running`), `degraded` (works, with something missing), `down` (a set is `no_quorum` or `unavailable`), `changing` (an operation is running), `not_deployed`, `unknown` |
| Set | `ok`: all members online, and it tolerates a failure. `partial`: members missing, and it still tolerates a failure. `no_tolerance`: it works, and the next failure stops writes. `no_quorum`: members are up and none accepts writes. `unavailable`: no member is up. `unknown` |
| Member | `online`, `joining` (state transfer, or a replica catching up), `donor`, `error` (a replication thread stopped with an error, or the node left the cluster), `offline` (node reachable, server stopped), `unreachable`, `unknown` |
| Component | `running`, `stopped`, `failed`, `missing` (the design has it, the node does not), `unknown` |
| Node | The vendor contract's states (`ready`, `pending`, `stopped`, `failed`, `deleting`, `unknown`), and `missing` |

Rules:

- **`role`** is `writer`, `reader` or `arbiter`. In an async set the writer
  is the primary and readers are replicas; the views label them so.
- **Several writers in an async set**: where more than one online member
  takes writes, the set is `no_tolerance` (its data parts ways, and no
  failover can tell which is the primary), the set's `writer` is null,
  and its summary names the members and how to settle it.
- **`tolerates`** is the number of further member failures after which the
  set still accepts writes. Galera: `floor((votes - 1) / 2)`, where every
  member in the primary view votes (a donor or joiner too). Async:
  the number of replicas that pass the failover candidate check (A 3.1),
  since each stands for one failover a person can trigger.
- **A set of one member** is `ok` while its member is online: it was
  designed without a replica, so `tolerates` is 0 without the set being
  `no_tolerance`.
- **`view`** is what a Galera member itself reports about the cluster
  (`primary`, `non_primary`, `disconnected`). Members can disagree in a
  partition, so it is per member.
- **`actions`** per set lists the `dba.run_action` actions its kind
  and this target support (A 4). A missing action is refused with a message
  naming those that are offered.
- **`operation`** is the running operation, if any:
  `{"action", "task_id", "started", "caller"}`. It is read from the lock
  (section 10.2), so a colleague's operation shows too.
- **Unreachable nodes do not fail the call.** They are reported with what
  the vendor knows, and the rest is read from the nodes that answer.
- **Secrets and credentials are never part of it.**

### 6.2 `detail: "plan"`

The difference between the file and what exists, which `deploy` would
complete.

```json
{
  "deployment_id": "3f2b8c1e-9d4a-4b6e-8f0a-1c2d3e4f5a6b",
  "name": "shop/test",
  "design_revision": {"deployed": "9b2e41c07a55", "file": "5d1a77e0b3c2"},
  "in_sync": false,
  "action_class": "provision",
  "changes": [
    {"op": "create", "what": "vm", "name": "shop-test-db-3", "group": "db",
     "billed": true, "price_hint": "cx32", "reason": "The group `db` has 2 nodes and the file asks for 3."},
    {"op": "create", "what": "volume", "name": "shop-test-db-3-data", "group": "db", "billed": true},
    {"op": "join", "what": "member", "name": "shop-test-db-3/mariadb", "set": "main"},
    {"op": "configure", "what": "component", "name": "shop-test-proxy-1/nginx",
     "reason": "A REST Daemon is added behind it."}
  ],
  "not_applied": [
    {"what": "version", "name": "main", "set": "main", "message": "11.8.11 is available. Apply it with the upgrade action."}
  ],
  "blocked": []
}
```

- **`op`** is `create`, `delete`, `replace` (delete and create, with a
  warning in `reason`), `resize`, `configure`, `join`, `leave`, `install` or
  `remove`.
- **`action_class`** is `provision` when a change creates or deletes a
  billed object, and `change` otherwise (section 9.3).
- **`not_applied`** lists differences `deploy` leaves alone on purpose.
- **`blocked`** lists what stops the deploy: validation errors, a missing
  API key, a vendor capability the design needs (A 7), a lock held by
  someone else.
- **Removing nodes** shows as `leave` and `delete` of the highest indexes,
  never of the writer. `deploy` takes the nodes to remove by name
  (section 7.1).
- For a target that is not deployed, the plan is everything that would be
  created.

### 6.3 `detail: "resources"`

Everything that carries the deployment's label, as the vendor contract's
uniform objects (`object_type`, `id`, `name`, `state`, `labels`,
`properties`), grouped by object type, with `node` set on those that belong
to one. This feeds the physical view and is what the `delete` action
will delete.

### 6.4 `detail: "history"`

Records of finished and running operations, newest first (section 9.4):

```json
{"records": [
  {"id": "op-000041", "action": "switchover", "scope": {"set": "main"},
   "caller": {"user": "anna", "kind": "person"},
   "started": "2027-01-12T08:59:10Z", "finished": "2027-01-12T08:59:31Z",
   "status": "succeeded", "summary": "The writer moved from shop-test-db-1 to shop-test-db-2.",
   "stages": [{"name": "Lock the primary", "status": "succeeded", "seconds": 0.4}],
   "task_id": "…"}
], "more": false}
```

`status` is `running`, `succeeded`, `failed` or `cancelled`. A record keeps
the last messages of the operation, scrubbed as task messages are.

`stages` lists, in order, every stage the engine ran in the operation:
`name`, `status` (`succeeded` where it changed something, `skipped` where it
found nothing to do, `failed`) and `seconds`. A deploy run again over a
deployment in step shows only `skipped` stages. The task's result carries
the same list.

A `benchmark` record also carries the run's `benchmark` (section 7.1), so
runs on other targets or sizes can be compared; a `backup` record carries
the dump's `backup` (where it went, the schemas it held and its figures);
a `restore` record the load's `restore`.

## 7. `dba.run_action`

The actions `fetch_packages`, `add_packages`, `copy_packages`,
`verify_packages` and `remove_packages` work on the package repository, not on a
deployment, and none of the rules below applies to them: see
[package-repository.md](package-repository.md), section 8.

Starts a task and answers `{"task_id", "status"}`. The task is followed
with `task.get` and stopped with `task.cancel`, like every other task. Its
result is the status of section 6.1 as it is after the operation, plus
`summary`.

| Argument | Meaning |
|---|---|
| `action` | One of section 7.1 |
| `topology_path`, `target` | The deployment. `deploy` and `upgrade` need the file; the other actions also take `deployment_id` |
| `set`, `node`, `component` | The scope. `set` may be left out while there is one set |
| `options` | The action's options, section 7.1 |
| `confirm` | For a forced choice, and for `rebuild`: the name of the node chosen; for `delete` the deployment's name |

### 7.1 Actions

| Action | Scope | Class | Kinds | Options | Does |
|---|---|---|---|---|---|
| `deploy` | deployment | change or provision | all | `remove_nodes`: node names to remove when a count went down | Completes the plan |
| `switchover` | set | operate | async, galera | `to`: the node to move to; the best candidate without it | Moves the writer: of an async set with all members up, of a Galera set to any synced member |
| `failover` | set | operate | async, galera | `to` | Names a new writer when the writer is gone: promotes a replica of an async set, gives a synced member of a Galera set the writes. Refuses when no candidate passes; a forced `to` needs `confirm` |
| `recover` | set | operate | galera | `from`: the member to recover from, named again in `confirm`; `method`: `auto`, `quorum` or `full` | Restores a set without quorum or after a full stop (A 3.1). Refused while a primary component runs. A confirmed `from` is not compared with the others, which take its data by a full state transfer |
| `start` | deployment, set, node, component | operate | all | — | Starts in the right order; a stopped Galera set is bootstrapped from the right node |
| `stop` | deployment, set, node, component | operate | all | — | Stops in the right order. Stopping the writer alone is refused; switch over first |
| `restart` | deployment, set, node, component | operate | all | — | Rolling: readers first, then a switchover, then the old writer |
| `kill` | node, component | operate | all | — | Ends it without a clean shutdown, to simulate a failure |
| `rebuild` | node | destroy | all | `donor` | Wipes a database node's data and seeds it again; needs `confirm` with the node's name |
| `upgrade` | deployment, set, component | change | all | `version` | Rolling upgrade to the release the file asks for, within the series the members run; of the component `<node>/workbench`, and after the sets of the deployment, the Workbench to its newest version |
| `benchmark` | set | change | all; VMs later | `workloads`, `seconds`, `threads`, `allow_data` | sysbench's OLTP workloads from a client apart from the servers, results kept in the history |
| `backup` | set | operate | all; VMs later | `s3_target`, `prefix`, `threads` | The shell's `util.dumpInstance` from a reader to an S3 bucket, from a client apart from the servers |
| `restore` | set | change; destroy with `replace` | all; VMs later | `s3_target`, `prefix`, `threads`, `replace`, `users` | The shell's `util.loadDump` of a dump in an S3 bucket into the set's writer, from a client apart from the servers |
| `set_collection` | deployment, set, node | operate | all | `interval`, `duration`; `collectors` | Has the agents collect more often for a time (A 16.3) |
| `update_os` | deployment, set | operate | all, on VMs | — | Restarts the servers and reboots the nodes whose installed security updates need it, one at a time |
| `delete` | deployment | destroy | all | `confirm_project`, `delete_data`, `confirm_delete_data` | Deletes the deployment, section 8 |

- **One operation per deployment at a time.** A second is refused with who
  runs the first, read from the lock.
- **Actions outside a set's `actions` are refused** with a message naming
  those offered. So are actions a target cannot do; `mariadb_cloud`
  supports none of these and says what its service offers.
- **`deploy` checks the plan first** and refuses a plan with `blocked`
  entries. It applies the plan it computed, not one passed in, and names in
  its first task message what it will create and delete.
- **A server starts with its node** - after a reboot of the node or of its
  host - unless somebody stopped it: `deploy`, `start` and `restart` have it
  start at boot, `stop` and `kill` have it stay down until the next of
  those. The same holds for a Galera set's arbitrator, on VMs and on
  containers alike. No boot moves or makes a writer:
  - an async replica replicates again by itself. The writer of a set of
    several comes back read-only, so the set takes no writes until a
    `start` of the set, or a deploy, gives them back; after a `failover` it
    missed, a deploy makes it a replica. A set's only server comes back
    with its writes;
  - a Galera member joins the members that run. Where none does - all were
    rebooted - it gives up after one try and is `failed`: `start` or
    `recover` of the set, or a deploy, brings the set back from the right
    member;
  - a server set up before servers started with their nodes does so from
    the next deploy on, without a restart; the plan names it as a
    `configure` change.
- **`remove_nodes`** must name exactly as many nodes of the group as the
  count went down by, and never the writer.
- **`upgrade` takes its release from the file** and never writes the file:
  an exact `version` is the release, a series its newest published release,
  and the `version` option may pick an older release of that series. Another
  series or another pinned release is an edit of the file first. In this
  version the members stay in the series they run, and no server is
  downgraded. The new release is made ready beside the running server, then
  the members go one at a time, as a rolling restart takes them: each
  stopped, switched, started and given `mariadb-upgrade`. On containers the
  member's `mariadb` container is made again from the new release's node
  image; the node container, and with it the node's address, stays. A
  member that runs the release is passed over, so a failed upgrade is
  completed by running it again. A deploy never changes the release a
  member runs; a node added later gets the newest release of the series
  its set runs, and the plan names a newer release as a `not_applied`
  entry of `what: "version"`.
- **`upgrade` of the Workbench** goes to the newest version the package
  repository or, with downloads on, the publisher has; `version` is for sets
  only. It brings MariaDB Shell, Keycloak and the login's proxy along. What
  users run there ends, and the Workbench is down for some minutes; it runs
  afterwards, also where it was stopped. The databases are not touched.
  Users, managers and host name stay as the last deploy set them. Keycloak's
  database is kept as it was in
  `/etc/mariadb-shell-workbench/keycloak-before-upgrade.sql` on the node,
  for root alone. Running a failed upgrade again completes it. With the whole deployment, a Workbench that cannot be upgraded
  keeps no set from it; the task's messages say why.
- **`benchmark` runs sysbench's OLTP workloads** (`read_only`,
  `read_write`, `write_only`; all three by default, `seconds` each, 60 by
  default) from a client apart from the set's servers: on containers a
  one-off container of a sysbench image on the deployment's network; VM
  targets get it with the management node. Writes go to the writer;
  `read_only` is spread over every member that serves reads (an async
  set's writer and the replicas replicating from it, a Galera set's
  synced members). It runs in the
  schema `dba_benchmark` through the account `dba_benchmark`, made with a
  random password and dropped afterwards, also after a failure. Sizes come
  from the writer: 8 tables filling about half its buffer pool, client
  threads twice its cores (`threads` overrides). A set whose writer holds
  tables outside the system schemas is refused without `allow_data`; with
  it the user is asked, naming the schemas. The task's result and the
  history record carry `benchmark`: `set`, `seconds`, `sizing` (`tables`,
  `table_size`, `threads`, `cores`, `buffer_pool_bytes`) and, per
  workload, `transactions_per_second`, `queries_per_second`,
  `latency_p95_ms`, `ignored_errors` and `targets`; `note` where the
  schema could not be dropped afterwards, or a reader had not applied the
  run's writes in time.
- **`set_collection`** takes an `interval` shorter than the one the agents
  collect at, a `duration` in seconds (10 to 86400, 600 by default) and, to
  collect only some figures more often, `collectors`. The design's interval
  applies again by itself at the end, also when the client that started it
  is gone; a reboot of the node, stopping its agent or a deploy that changes
  the agent ends it early, and a `duration` of 0 ends it now. A second call
  replaces the first. The result and the history carry `collection`:
  `nodes`, `interval` and `until`.
- **`update_os` puts installed security updates to use.** What is due is
  what the status says (`os_updates`: `restart`, `reboot`); with nothing due
  it is refused, and a node that does not answer is named in the summary.
  A set's members go one at a time as in a `restart`: readers, a switchover,
  the old writer, each server stopped cleanly before its node reboots and
  back in the set before the next. An arbitrator follows only while its set
  keeps its majority without it, then the other nodes, and last the one
  hosting `monitoring`. It stops at a node that does not come back within 10
  minutes; run again, it goes on. A set of one member is down meanwhile. A set
  with a server someone stopped, or that failed, is left as it is, and a node
  installing its daily updates is waited for before it reboots.
  Where the management node runs it itself (A 16.4), the task ends before
  that node's own reboot: the history record stays `running` and the lock
  held until its service, started again, has checked the node.
- **`backup` dumps a set to S3** with the shell's `util.dumpInstance`,
  run from a client apart from the servers like the benchmark's (on
  containers a one-off container of the shell's own Linux package of the
  release the server package index names). The bucket and its
  credentials are an S3 target of the secret store, named by `s3_target`
  (default `default`): the user stores one with `mcp setup
  --setDbaS3Target=<name> --dbaS3Bucket --dbaS3AccessKeyId [--dbaS3Region]
  [--dbaEndpoint]`, the secret access key on stdin, from the environment or
  typed (`dba.set.s3Target` in the extension's context); an agent names
  the target, never its credentials, which reach the client as files of
  the run only. The dump reads from a reader - an async set's replica that
  replicates, a Galera set's synced member that takes no writes - and from
  the writer only where there is none (`from_writer`). It logs in as
  `dba_backup`, made on the writer with the privileges a dump needs and a
  random password, waited for on the reader and dropped afterwards, also
  after a failure; over TLS where the set has it, the server's certificate
  checked against the deployment's authority. The dump goes to
  `prefix` in the bucket, by default `<deployment>/<set>/<UTC time>`. The
  task's result and the history record carry `backup`: `set`, `source`,
  `from_writer`, `s3_target`, `bucket`, `endpoint` (where not AWS),
  `prefix`, `url`, `tls` and the shell's `schemas`, `tables`, `rows`,
  `bytes_written` and `duration`, and `schema_names`: the schemas holding
  tables on the source as the dump began; `note` where the account could
  not be dropped afterwards.
- **`restore` loads a dump into a set** with the shell's `util.loadDump`,
  run from the same client as the backup's. Without `prefix` it loads the
  newest backup of the set that the deployment's history on this machine
  holds (of `s3_target` where that is named); `s3_target` (default
  `default`) and `prefix` name any dump, another deployment's too. The
  load goes to the writer: an async set's replicas get it by replication,
  a Galera set's members by the cluster. It logs in as `dba_restore`, made
  on the writer with every privilege and a random password and dropped
  afterwards, also after a failure; over TLS where the set has it. Objects
  the set holds already are refused: before the task, naming the schemas,
  where the backup recorded `schema_names`, and otherwise by the shell
  before it loads anything. `replace` drops those objects first and loads
  them again; where the set may hold some - always with `users`, whose
  accounts the set has are dropped too - the user is asked, naming the
  schemas where they are known, and the run is of the `destroy` class. The
  dump's accounts are loaded only with `users`, and never the server's or
  the deployment's own (`root`, `mysql`, `mariadb.sys`, `PUBLIC` and the
  `dba_*` accounts). After the load the readers are waited for until they
  dropped the account too, so that they applied the whole load. The
  task's result and the history record carry `restore`: `set`, `writer`,
  `s3_target`, `bucket`, `endpoint` (where not AWS), `prefix`, `url`,
  `tls`, `replace`, `users` and the shell's `schemas`, `tables`, `rows`,
  `bytes_loaded`, `accounts` (with `users`), `duration` and `warnings`;
  `note` where the account could not be dropped afterwards, or a reader
  had not applied the load in time.
- **Node commands** act on the node's component services, never on the
  VM or node container: `start` and `restart` wait until a server answers,
  `kill` ends a service with SIGKILL and it stays down until `start` (on
  VMs the unit is stopped right after the kill, canceling the restart
  systemd schedules for a crashed server).
  `rebuild` deletes a member's data, so it is `destroy` (analysis 17.2):
  an agent's is put to the user. What a target, the engine and this
  version can do is one table (`topology/needs.py`); a refusal says
  whether it is "not available in this version yet" or "not supported by
  this target", and what can be refused is refused before the user is
  asked.
- **Every stage is safe to repeat.** A canceled or failed operation leaves
  the deployment in a state the same action, run again, completes.
- **Async sets** (built on containers): nothing moves the writer by itself.
  `switchover` stops the writes on the primary (`read_only`), waits for the
  replicas, configures the new primary, points the others (the old primary
  too) at it, arms semi-sync there and gives it the writes; one that fails
  or is canceled before the last step is undone, the old primary taking
  the writes back. `failover` is refused while a writer answers, and while
  the primary the replicas replicate from answers again read-only (deploy
  makes it the writer again) unless `to` names another member and
  `confirm` repeats it; it lets every replica apply its relay log, then
  promotes `to` or the furthest advanced candidate; run again, it finishes
  with a member a failed run had begun to promote. `rebuild` refuses the
  writer, takes `donor` or an online replica (else the writer), streams a
  `mariadb-backup` copy to the node, starts its binary log at the copy's
  GTID position and points it at the writer.
- **Galera sets**: nothing moves the writer by itself either. The writer is
  the one member with `read_only` off; every member starts with it on, so a
  set whose writer is gone takes no writes, which its `summary` says, until
  a `failover`, a `start` of the set or a deploy names one. Any synced
  member can: it has every transaction the writer committed.
  `switchover` makes the writer read-only, waits up to 30 seconds until the
  new one applied everything, and gives it the writes; one that fails or is
  canceled is undone. A member that is down does not prevent it.
  `failover` is refused while a writer answers, and where no member is
  synced in a primary component (`recover` is for that). Members that are
  gone still count for some seconds: it waits, up to 30, until the others
  drop them. A writer cut off from the others whose server answers is made
  read-only first. Where the primary component still counts a member the
  engine cannot read, that may be the writer, taking writes unseen: `to`
  must name the new one and `confirm` repeat it. `start` and deploy do not
  ask: they go on without members that do not answer, and name a
  writer among those that do. A writer that was cut off comes back with
  `read_only` off, beside the new one, which the `summary` says too; a
  deploy keeps one.

## 8. The `delete` action

An action of `dba.run_action`, not a tool of its own: clients limit how many
tools may be active at once. The tool therefore carries the destructive hint
for all its actions.

| Argument | Meaning |
|---|---|
| `topology_path`, `target` or `deployment_id` | The deployment |
| `confirm` | The deployment's name, `<topology>/<target>` |
| `options.confirm_project` | Cloud targets: the vendor project |
| `options.delete_data` | Also delete the data volumes. `false` by default |
| `options.confirm_delete_data` | Required with `delete_data`, refused without it: the name again |

- It takes no `set`, `node` or `component`, and no `break_lock`: a lock held
  by another operation is never taken over by a delete.

- A wrong or missing confirmation is refused with what will be deleted: the
  list of `detail: "resources"`.
- Everything carrying the deployment's label is deleted, in an order the
  vendor accepts. Kept volumes keep their labels, so a later deploy of the
  same target finds and reuses them, and a later delete with `delete_data`
  removes them.
- The deployment record and the lock are removed last. History is kept.
- An agent's call is always put to the user (section 9.3).

## 9. Interfaces

Proposed modules, all under `dba_plugin/dba_core/lib`:

| Module | Holds |
|---|---|
| `topology/document.py`, `edits.py`, `validation.py`, `options.py` | The file format, edits, validation, the options catalog |
| `access/base.py`, `ssh.py`, `container.py`, `fake.py` | `NodeAccess` and its three implementations |
| `provider.py` | `NodeProvider` over the vendor contract |
| `policy.py` | The policy check, the action classes and the default policy |
| `store.py` | The storage interface and its file-backed implementation |
| `deployments.py` | What the four tools call: status, plan, resources, history, the task per action |
| `cluster/` | The engine (A 3.2), from phase 3 on |

### 9.1 Node access

```python
@dataclass(frozen=True)
class Result:
    exit_code: int
    stdout: bytes
    stderr: bytes
    seconds: float

class NodeAccess:
    node: Node
    capabilities: frozenset[str]     # "run_offline", "put_file", "service", ...

    def run(self, argv: list[str], *, stdin: bytes | None = None,
            env: dict | None = None, timeout: float | None = None,
            component: str | None = None, as_root: bool = False) -> Result: ...
    def run_offline(self, component: str, argv: list[str], *,
                    stdin: bytes | None = None, env: dict | None = None,
                    timeout: float | None = None, as_root: bool = False) -> Result: ...
    def put_file(self, path: str, data: bytes, *, mode: int = 0o600,
                 owner: str | None = None, component: str | None = None,
                 exclusive: bool = False) -> None: ...   # exclusive: FileExists if it is there
    def get_file(self, path: str, *, component: str | None = None) -> bytes: ...
    def service(self, component: str, action: str) -> str: ...   # start, stop, restart, kill, status
    def define_service(self, component: str, argv: list[str], *,
                       user: str | None = None) -> bool: ...   # True where it was (re)made
    def logs(self, component: str, *, lines: int = 200) -> str: ...
    def start(self, argv: list[str], *, stdin: bytes | None = None,
              env: dict | None = None, component: str | None = None,
              as_root: bool = False, on_output=None) -> RunningCommand: ...
    def put_local_file(self, local_path: str, path: str, *, mode: int = 0o600,
                       owner: str | None = None, component: str | None = None,
                       exclusive: bool = False, on_progress=None) -> Transfer: ...
    def listen_address(self) -> str | None: ...   # where the node's servers listen
    is_container: bool                            # a container on the user's own engine
    def close(self) -> None: ...

class RunningCommand:   # write, close_stdin, read_new, poll, wait(timeout), cancel
class Transfer:         # poll, wait(timeout), cancel
```

- `argv` is a list and is never passed through a shell. Secrets go in
  `stdin` or a file.
- `component` says whose file system and process space is meant. On a VM it
  changes nothing; on containers it selects the container.
- A non-zero exit code is a `Result`, not an exception. `NodeUnreachable`
  and `NodeTimeout` (both `DbaError`) are raised when the command could not
  be run at all, so the engine can tell "the node is gone" from "the
  command failed".
- `service(component, "status")` answers a component state of section 6.1.
- `define_service(component, argv, user=...)` makes a component's service
  run a command, without starting it: on a VM a service unit, on containers
  the component's container (`<node>-<component>` from the node image,
  joining the node container's network namespace and volumes). A service
  defined so already is left alone; one defined otherwise is made again,
  so its own files are written after it.
- `listen_address()` is the same for every kind of set: a VM's private
  address; on containers (`is_container`) every address of the node's own
  namespace (`0.0.0.0`), reached only by the deployment's network and the
  ports published on 127.0.0.1.
- `put_file(..., exclusive=True)` creates a file only where there is none
  (SFTP's create-exclusive), so two callers cannot both take a lock; it
  raises `FileExists` otherwise.
- The checks of what a call is given live in `NodeAccess` itself, so every
  implementation gets them; what an implementation does not list in
  `capabilities` raises `NotOffered`.
- `FakeAccess` is scripted: a test lists the calls it expects with their
  answers, and a call that was not expected fails the test. Standing
  answers (`stub`) serve what the engine polls; a test probing several
  nodes gives each its own `FakeAccess`.
- Long work shows its progress and can be canceled: `start` answers a
  running command whose output reaches `on_output` (or `read_new`) as it
  comes, and whose `poll` tells whether it runs, how it ended and the
  seconds since its last output (`last_output_at`); `put_local_file`
  copies a local file - a server package - with `on_progress(done,
  total)`, whole or not at all. Both are cancelled with `cancel`, which a
  task's canceller calls.
- `SshAccess` (VMs) logs in as the admin user `dba` with the private key of
  one of the design's keys, or the SSH agent's, and runs `as_root` commands
  through `sudo -n`. A node's host key is required: the one the tool made
  for it, as the project file holds it, else the one the deployment record
  kept; only a node with neither - one the tool did not create, or made
  before it made host keys - is trusted on first contact, its key handed
  back to be kept. Where a vendor's VMs take no cloud-init user data
  (Proxmox VE), a login refused to `dba` logs in as the vendor's login user
  and creates `dba` with the design's keys and sudo; during a deploy that
  bootstrap also installs a host key pair made for the node (its session,
  to a node just created, is the one that takes the node's own key
  unchecked). A file the admin user may not write is
  staged in its work folder and moved into place by root with its mode and
  owner. Components are systemd units `dba-<component>.service`;
  `define_service` writes the unit (`Type=exec`, `Restart=on-abnormal`,
  `RestartSec=5s`: a crashed server starts again) and reloads systemd, and
  a service that runs keeps running until its next start. Whether it
  starts at boot is whether the unit is enabled (`starts_at_boot`,
  `start_at_boot`, `stay_down_at_boot`): the engine enables it once it
  started, `stop` and `kill` disable it, also where it is down already. On
  containers the restart policy `unless-stopped` does the same. A Galera
  member the engine bootstraps is enabled only once its option file no
  longer holds `wsrep_new_cluster`, so that a boot does not form a second
  cluster. The server's
  command - a unit's or a container's - starts `mariadbd` through a short
  shell script: a Galera member that did not stop cleanly (`seqno: -1` in
  `grastate.dat`) first has `mariadbd --wsrep-recover` find its last
  position, and starts at it (`--wsrep-start-position`), so that a
  restart after a crash rejoins by an incremental state transfer. A
  service whose definition changes while it runs goes on running as it
  was defined until its next start or restart: a VM reads its new unit
  then, a container is made again then, with its option files.
  Host keys (built): a deploy, under its lock, makes an ed25519 host key
  pair on this machine for each node it creates - in its cloud-init user
  data (`ssh_keys`, Hetzner and UpCloud), or in the bootstrap above - and
  keeps its public key in the file's `deployments.<target>.host_keys` by
  node (and a copy in the record, `made_host_keys`, for calls by id) -
  before the VM is created with it, or once the bootstrap installed it -
  while the private key is kept nowhere: not in a
  file, record, answer, task message or log. The record keeps
  `host_keys` (keys met first) by node and `jump_host_keys` by
  `host:port` once first met, and a different key met for a host refuses
  (`HostKeyChanged`), never replaces it; a deploy forgets those of the
  nodes it replaces or deletes once the provisioner did - but for the keys
  it made for them - and its option `forget_host_keys` those of hosts
  replaced outside it, from the file too, once the deploy is allowed and
  holds the lock. Cloud-init user data is not returned by the vendors'
  APIs, but the VM's metadata service serves it to every process on the
  node for the life of the VM, so a key made there only checks the first
  session: the deploy's prepare step then gives each such node a second
  pair made here, over that checked session (the private key on stdin),
  and keeps its public key in place of the first once the node serves it.
  A node is found to need it on the node itself - its ed25519 public key
  in cloud-init's copy of the user data
  (`/var/lib/cloud/instance/user-data.txt`) - so any machine finishes a
  replacement another left, and a bootstrap's key is never replaced. The
  first key stays valid from the VM's boot until that step. The record also
  keeps the design's public keys and the `jump_host`, so a deployment
  named by its id alone is reached.

### 9.2 Provisioner

```python
Node = TypedDict("Node", {
    "name": str, "id": str, "group": str, "index": int, "set": str | None,
    "components": list[str], "private_address": str | None,
    "public_address": str | None, "state": str, "labels": dict,
})

@dataclass(frozen=True)
class Change:
    op: str            # create, delete, replace, resize, update, relabel
    object_type: str   # the vendor contract's type
    name: str
    settings: dict
    reason: str
    group: str | None = None
    node: str | None = None
    object_id: str | None = None   # what a delete, replace, resize, update or relabel works on
    billed: bool       # property: a VM or volume created, deleted or grown

@dataclass(frozen=True)
class Plan:
    changes: list[Change]
    not_applied: list[dict]   # {what, name, message}: left alone on purpose
    billed: bool              # property: any change is billed

class NodeProvider:
    def __init__(self, vendor, deployment_id: str): ...
    def capabilities(self) -> frozenset[str]: ...   # "firewalls", "host_spreading", "volumes", "ssh_key_store", "node_access"
    def plan(self, document: dict, target: str, remove_nodes=None) -> Plan: ...
    def apply(self, changes: list[Change], task) -> None: ...
    def nodes(self) -> list[Node]: ...
    def resources(self) -> dict[str, list[dict]]: ...
    def destroy(self, task, *, keep_volumes: bool = True) -> None: ...
    def login_user(self) -> str: ...                # "dba", or the vendor's login_user without cloud-init
    def access(self, node: Node) -> NodeAccess: ...
```

- `node_access` says that `access()` reaches the nodes, so the engine runs
  on them: containers, and VMs once the provisioner is given the design's
  public keys (built). Without it the plan says that the components come
  with the engine. On VMs `prepare` waits until each database node lets
  node access in and installs its set's server (`vm_install.ensure_server`)
  before the engine's stages.
- It is one class over the vendor contract. It creates, lists and deletes
  only through `Vendor` methods, so Hetzner and UpCloud keep their code.
  It never names a vendor: what a vendor can do is read from the object
  types it creates and the settings of its VMs. Spreading needs the type
  `placement_groups` and a VM setting `placement_group`; filtering needs
  firewall objects and a VM setting `firewalls`, or a VM setting
  `firewall_rules` taking a firewall's rules; volumes that outlive a VM
  need a VM setting `volumes`. `placement_group`, `firewall_rules` and
  `volumes` are standardized VM settings (`settings_fields`); a vendor
  offers one by listing it in `create_settings`. A vendor whose locations
  are hosts (`Vendor.locations_are_hosts`, as on Proxmox VE) spreads
  without placement groups: each new node of those groups gets the location
  among the target's `locations` (or the vendor's) holding the fewest of
  them, and a node keeps the one it has. A private network needs the type `networking` and
  a VM setting `networks`; cloud-init needs a VM setting `user_data`, and
  without it the design's keys are installed for the vendor's
  `login_user`, as whom node access creates the admin user
  (`NodeProvider.login_user`). A group setting of the catalog that is
  also a VM setting of the vendor, such as Proxmox's `disk_gb`, is passed
  to each VM. What a vendor lacks is reported in the plan's
  `not_applied`.
- A deployment on a cloud vendor is a private network `<topology>-<target>`
  over the target's `network`; a firewall of that name letting TCP 22 and
  443 in from `ssh_sources` and everything from the private range; a
  placement group of that name for the nodes of groups hosting a set member
  or `monitoring` - where the vendor's VM setting `placement_group` has a
  `max_members` (Hetzner: 10), more groups `<topology>-<target>-spread-<n>`
  as the nodes need, a node staying in its group, a new node taking the
  first group with room, a group left empty deleted (all but the first),
  and the plan saying that nodes of different groups may share a host; the design's SSH keys, stored as `<topology>-<target>-<key>`
  where the vendor stores keys (a key the project holds already is named as
  it is, never stored twice, and never deleted with the deployment); per
  node a VM, created from the vendor's `image` of the catalog (Debian 13),
  with cloud-init creating the admin user `dba` with the design's keys and
  installing the node's host key pair made at its creation; and
  per node of a group with a `volume`, a volume `<node>-data`.
- `plan` covers vendor objects only. The engine adds the member and
  component changes of section 6.2. A new VM size is a `replace`: the VM is
  deleted and created again, its data volume kept and attached to the new
  one. A volume only grows. New firewall rules are an `update`, which is
  not billed: of the firewall, or, where each VM holds its own rules, of
  every VM kept, whose rules are read from its status. A count that went down deletes the highest
  indexes, or the nodes `remove_nodes` names; their volumes are kept. A new
  design revision or component list is a `relabel`, which is not billed.
- `apply` is safe to repeat: it creates what is missing and skips what
  exists, found by label. It deletes a VM before what the VM names, makes
  the changes of one step (one type, one kind of change) side by side, and
  waits until the VMs it created are ready.
- A VM's addresses come from `Vendor.addresses`, through the vendor's
  `_addresses_vms`: its public IPv4 address and its first private one.

Labels on every resource:

| Label | Value |
|---|---|
| `dba_project` | The vendor project (existing) |
| `dba_deployment` | The deployment id's short form, `dp-` and 12 hex digits |
| `dba_topology` | The topology's name |
| `dba_target` | The target's name |
| `dba_set` | The node's database set, where it has one |
| `dba_group` | The node group |
| `dba_node` | The node name, on a node and on what belongs to it |
| `dba_components` | The components, joined with `.`, for example `mariadb.agent` |
| `dba_design` | The design revision last applied to this resource |

Label values keep to what both vendors and the container engine accept:
letters, digits, `-`, `_` and `.`, at most 63 characters.

### 9.3 Policy

```python
class ActionClass(str, Enum):
    READ = "read"; OPERATE = "operate"; CHANGE = "change"
    PROVISION = "provision"; DESTROY = "destroy"

@dataclass(frozen=True)
class Caller:
    user: str | None       # the authenticated user, where the server has one
    kind: str              # "person" or "agent"
    scopes: frozenset[str]

@dataclass(frozen=True)
class PolicyRequest:
    caller: Caller
    tool: str
    action: str | None
    action_class: ActionClass
    labels: dict           # dba_project, dba_deployment, dba_set, dba_group of what is touched
    billed: bool | Callable[[], bool]   # creates or deletes billed objects; a
                                        # function where answering asks the vendor
    subject: str | None    # how a message names what the call does

@dataclass(frozen=True)
class Decision:
    outcome: str           # "allow", "refuse" or "ask"
    message: str | None
    billed: bool = False   # a refusal about billed objects, which the user can allow

class Policy:
    def check(self, request: PolicyRequest) -> Decision: ...
```

- **Two places call it.** `deployments.py` checks before any work starts,
  and `deploy` checks again once the plan says whether it provisions; the
  vendor tools' create, update and delete (`operations.py`) check before
  their task starts: create and delete are `provision`, billed unless the
  vendor says the object is pay-per-use at its smallest, update is `change`.
  Whether an object is billed is asked only by a policy that needs it. A policy reads it as `is_billed`, asked at most once.
  Known gap: an update is `change`, so an agent's resize of a free object
  to a billed size is not refused (no vendor says yet whether an object is
  free after an update).
- **`kind`** comes from the server: a call through a server started with
  `--gui` is a person's, any other MCP call is an agent's, and a call of
  the shell function is a person's. In multi-tenant mode `user` and `scopes`
  come from the authenticated principal the server already has
  (`tool_registrar._check_caller`); the scope check there stays as it is
  and runs first.
- **`ask`** is put to the user through MCP elicitation, as the path check
  does today. A client that cannot ask gets a refusal that says so. A client
  speaking MCP 2026-07-28 gets the question in the call's result and calls
  the tool again with the answer, so every question is asked before the
  action's task starts and before anything is changed.
- **The policy is chosen by the host** through one setting. This plan ships
  the default.

The default policy:

| Class | Person | Agent |
|---|---|---|
| read | allow | allow |
| operate | allow | allow |
| change | allow | allow |
| provision | allow | allow when nothing billed is created or deleted (containers), or when the user allowed billed objects; otherwise refuse with the existing hint |
| destroy | allow, with the confirmations of section 8 | ask, and with the confirmations |

The existing rule for billed objects is this policy's, and the vendor tools
call it too; the MCP server still adds `BILLED_HINT` to a billed refusal.

### 9.4 Store

```python
class Store:
    def get_record(self, deployment_id: str) -> dict | None: ...
    def put_record(self, deployment_id: str, record: dict) -> None: ...
    def delete_record(self, deployment_id: str) -> None: ...
    def list_records(self) -> list[dict]: ...
    def append_history(self, deployment_id: str, record: dict) -> str: ...   # returns the record id
    def update_history(self, deployment_id: str, record_id: str, changes: dict) -> None: ...
    def list_history(self, deployment_id: str, *, limit: int = 50,
                     before: str | None = None) -> list[dict]: ...
    def get_lock(self, deployment_id: str) -> dict | None: ...
    def take_lock(self, deployment_id: str, lock: dict, *,
                  break_lock: bool = False) -> dict | None: ...   # the lock it replaced; LockHeld
    def update_lock(self, deployment_id: str, token: str, changes: dict) -> None: ...
    def release_lock(self, deployment_id: str, token: str) -> None: ...
```

- **File-backed here.** The records of every deployment on the machine
  live in one file in the shell's plugin data folder, so a deployment is
  found by its id and listed without its project file. Each deployment's
  history lives next to its project file, in
  `<name>.topology.history.jsonl`; `dba.edit_topology` `create` adds that
  pattern to the folder's `.gitignore`, or says that it could not.
- **The four tools take the store as an argument**, as they take the
  policy, so a host can supply its own; without one they use this file
  store.
- **A deployment record** holds `deployment_id`, `topology`, `target`,
  `vendor`, `project`, `topology_path`, `design_revision`, `created` and
  the versions resolved at the first deploy. For a shared target the first
  four are also in the project file (section 3.5), so a colleague's store
  can be filled from it.
- **History is per machine here.** A colleague sees the running operation
  through the lock, and their own history. A host with a shared store shows
  everyone's (A 17.3).
- History is capped at 500 records per deployment; the oldest are dropped.

## 10. Decisions on the open points

### 10.1 Engine SQL (A 13, risk 4)

Decided: the engine runs SQL through the `mariadb` client on the node, as
the analysis suggests, with XML output.

- **How.** `NodeAccess.run(["mariadb", "--batch", "--xml", ...],
  stdin=<statements>, as_root=True, component="mariadb")`. The local `root`
  account is authenticated by the Unix socket, so there is no password to
  store or pass.
- **Why XML.** The client's `--xml` output marks NULL, escapes every value
  and works for `SHOW` statements as well as `SELECT`. One standard-library
  parser reads every answer; no column splitting and no guessing at
  escapes.
- **One module.** `cluster/node_sql.py` is the only place that builds the
  command and parses the answer. The engine calls typed functions
  (`replica_status(access)`, `global_status(access, names)`), so the
  transport can be replaced without touching the engine.
- **Errors.** The client's exit code and its `ERROR <code> (<state>)` line
  on stderr become a `SqlError` with `code` and `message`.
- **Rejected:** a shell session through an SSH tunnel with a stored account.
  It needs a database password per deployment in every colleague's secret
  store (A 13, risk 5), and a tunnel per node.
- **Verified** (2026-12-23, 11.8.10, 12.3.4 and 13.2.1 in containers):
  the `--xml` output of `SHOW REPLICA STATUS`, `SHOW GLOBAL STATUS` and
  `VARIABLES`, the `wsrep%` status and the `wsrep_info` tables is complete.
  Each result set is its own XML document; the client needs
  `--skip-print-query-on-error` (it would echo a failing statement, with any
  password in it) and `--binary-as-hex` (binary values are otherwise not
  valid XML).

### 10.2 Deployment lock (A 13, risk 6)

Decided: a lock file on one node of the deployment, with an expiry.

- **Where.** `/var/lib/mariadb-dba/lock` on the lowest-index node that
  answers, in this order of groups: the group hosting `monitoring`, then
  the groups of the first set. On containers it is a file in the store,
  since a container deployment belongs to one machine.
- **How** (`lib/lock_file.py`, the store's lock follows the same code).
  Over SFTP, as the admin user, in its folder `/var/lib/mariadb-dba`. The
  holder writes the lock whole under a name of its own,
  `lock.<token>`, and hard links it to `lock`, which fails where a lock is
  there, so two callers cannot both succeed. An expired lock is not
  removed to be taken over, since a second caller's removal would remove
  the first one's new lock: it is renamed aside to a name of the caller's
  own, which only one caller can do, and the caller checks that what it
  moved is the expired lock it read, links it back where it is not, and
  removes the former holder's name. A renewal writes in place under the
  holder's own name (no truncation, padded to the old length): after a
  takeover that is the file moved aside, so it never writes over the new
  lock. A release marks the lock released in place and leaves it; the next
  lock replaces it. It holds
  `{"token", "holder", "kind", "action", "task_id", "started", "expires"}`;
  `holder` is the user and machine name.
- **Expiry.** 15 minutes, renewed by the task at every stage. An expired
  lock is taken over and the takeover is written to the history. This is
  what recovers from a shell that was closed mid-operation (A 13, risk 10).
- **Breaking it.** `options: {"break_lock": true}` on any action takes an
  unexpired lock; the policy class is that of the action, and the history
  records whose lock was broken.
- **The first deploy** has no node yet. Its deployment id is the one the
  file holds (section 3.5), so two first deploys of one target, from
  clones of the file, get the same id and meet on its lock in the store;
  the loser is told who holds it. A local target (containers) takes the id
  of objects carrying its names - volumes a delete kept - else a random one. Between machines that do
  not share a store, the creation of the deployment's network is the gate
  where the vendor keeps network names unique.
- **Built** (VM targets): the operation holds the lock on the first node
  of that order that is ready and lets node access in - not one a deploy
  creates, replaces or deletes; where none does (a first deploy, no node
  answering), while the store holds an unexpired lock (a first deploy that
  made the nodes since), and on containers, in the store. The history
  names the node (`lock_node`). A delete holds it on a node it deletes,
  and the lock goes with the node.
- **Until node access exists** the lock is kept by the store
  (`Store.take_lock`, `update_lock`, `release_lock`, `get_lock`): the file
  store creates `locks/<deployment_id>.lock` next to its records
  exclusively, so it locks out this machine's operations, and a host with a
  shared store locks everyone's. A timer of the task renews it once a
  minute while the operation runs. Renewal and release rewrite the lock in
  place; a released lock is marked so and left, and the next lock replaces
  it.
- **Inside one shell** the existing claim of `operations._claim` already
  refuses a second task on the same object; the deployment id is claimed
  the same way.
- **Known limit.** If the lock node is unreachable for one caller and not
  for another, both can pick different nodes. Accepted for a test tool; a
  host with a shared store can lock there.

### 10.3 TLS (A 15.2, item 6)

Decided: a setting per database set, `tls`, with a deployment-internal
certificate authority.

| Value | Server | Replication, Galera and state transfer | SQL clients |
|---|---|---|---|
| `off` | No certificate | Plain | Plain |
| `on` (default) | Certificate from the internal authority | Encrypted | May use TLS |
| `required` | As `on` | Encrypted | Must use TLS (`require_secure_transport`) |

- **The authority** is the one of A 8, created at the first deploy. Its key
  is kept on the nodes, readable by root only, on the first database node
  (by set, group and index) that answers at the first deploy, under `/etc/mariadb-dba/ca/` (a folder of mode 0700 owned by
  root), never under `/var/lib/mariadb-dba`, which the admin user `dba`
  owns for the lock, staging and packages. A colleague who can reach the nodes over SSH can therefore
  add a node, which matches "SSH access is the root of trust" (A 13,
  risk 5). It is not stored in the project file or on the user's machine.
  On a container node, `/etc/mariadb-dba` is the node's TLS volume
  (`<node>-tls`), kept like its data volume, so a node container made
  again keeps the authority, its key and its certificate; it is never in
  the data directory, which state transfers and backups copy.
- **Certificates** are issued per node, with the node name and its private
  address as names (its public address too, and `localhost` on a
  container), for both server and client use, valid for one year. The
  node makes its key and a signing request; the authority's node signs it,
  so no key leaves its node. `deploy` renews one that expires
  within 30 days and reports it in the plan.
- **Clients** get the authority's certificate through
  `dba.get_deployment`'s `endpoints`, as a file path, never the key.
- **Dependency.** An encrypted state transfer is not tested yet (A 6.5).
  If the phase 4 test fails, the default falls back to `off` until it is
  fixed, and `on` carries a `not_available` warning.

## 11. What phase 2 delivers

Built and tested in phase 2, with no node and no vendor request needed for
the tests:

1. The file format, edits and validation (sections 3 to 5), with
   `dba.get_topology` and `dba.edit_topology` complete.
2. `NodeAccess` with `FakeAccess`; `SshAccess` once the libssh work in
   `mariadb-shell` is there (A 12).
3. `NodeProvider` over Hetzner and UpCloud: `plan`, `apply`, `nodes`,
   `resources`, `destroy`, tested against the vendors' fake clients.
   Hetzner placement groups, UpCloud firewall rules and server groups
   (A 2). The vendors work without behavior changes for existing callers.
4. The policy check with the default policy, and the vendor tools moved
   onto it.
5. The store, file-backed.
6. `dba.get_deployment` with `plan`, `resources`, `history` and the list;
   `status` for nodes and components. Set status arrives with the engine.
7. `dba.run_action`, the delete included, with its
   arguments, confirmations, policy check, lock and history. `deploy`
   creates and deletes vendor objects. Every other action answers "not
   available yet" through the same capability refusal that later says "not
   supported by this target".
8. The package downloaders moved out of `mcp_plugin` to where `dba_plugin`
   can use them (A 2).

Built so far: items 1, 2, 3, 4, 5 and 8; and items 6 and 7 on a target
whose nodes the provisioner creates (Hetzner and UpCloud):

- `NodeProvider` with the vendor additions it needs (Hetzner placement
  groups and firewall rule updates, UpCloud server groups, a VM's own
  firewall rules and storages attached at its creation), tested against an
  in-memory vendor and the vendors' mocked APIs.
- `dba.get_deployment` answers the list of this machine's deployments, the
  plan (with `blocked` and a `not_applied` entry saying that the components
  come with the engine), the resources, the history, and the status of the
  nodes; sets and components are `unknown`, and the deployment's state is
  `changing`, `degraded` (a node not ready or missing) or `unknown`.
- `deploy` runs as a task: it plans, refuses a blocked plan, checks the
  policy again with `billed`, takes the lock, applies the plan, and writes
  the record, the file's `deployments` entry (once a deploy succeeded) and
  the history. `delete` destroys as a task under the lock,
  then strips the file's entry to the id and removes the record. A first
  deploy runs under the id the file holds, so kept volumes are reused (a
  container target's under the id its objects carry).
- The lock is the store's (section 9.4), so it locks out this machine's
  operations. The lock on a node of section 10.2 is built (`NodeLock`,
  the same protocol over SFTP, tested with two shell processes racing on
  a real node); the engine will choose it in place of the store's.
- `NodeAccess` (`access/base.py`) checks what every implementation is given
  (a command is a list of strings, paths are absolute, a status is a
  component state) and refuses what an implementation does not list in its
  `capabilities` with `NotOffered`. `FakeAccess` (`access/fake.py`) answers
  the calls a test scripted, in order; a call not scripted fails the test,
  also where the code under test caught the error. Long work streams:
  `start` and `put_local_file` report progress and can be canceled.
  `NodeProvider.access` answers `SshAccess` (section 9.1), tested against
  sshd containers and a jump host (`run_tests.py --ssh`).
- The VM install step's stages (`lib/vm_install.py`): the server package
  copied to a node with progress and checked, unpacked to a versioned
  folder, the state transfer tools installed from Debian, the service user
  and the `mariadbd` systemd unit; each stage skips what is done. The
  engine calls them; tested with a real package whose unit starts the
  server.
- The server downloader and its index moved from `mcp_plugin` to
  `dba_core/lib/server_packages.py`; the sandbox tools call it there. It
  answers for any platform key, not only this machine's: `create` writes the
  newest series published for Linux on both architectures when it is given
  no `version`, validation reports a series with no Linux package as
  `not_published` (an error) and an exact version the index has moved past
  as a warning, so a deployment pinned to it stays deployable, the options list the published releases under
  `package_sources.community.versions`, and `fetch_package` downloads,
  checks and keeps a node's package on the user's machine for the engine to
  copy. The REST Daemon installer stays in `mcp_plugin` until phase 6: it
  installs on the user's machine with the daemon's install script, which is
  not what a node needs.

Container targets are provisioned too (phase 3 start): the container
vendor, a `ContainerProvider`, `ContainerAccess`, the node image and the
preflight; their deployments stay on the machine that made them.

The engine runs on targets that offer node access (containers so far):
`deploy` sets up each set's members after the provisioner's `apply`
(configuration, data directory with its marker, the server as the
component's service).

For an async set (phase 3, analysis 4.3) that includes its replication:
the replication account, a new member replicating from an empty start
where the primary's binary logs reach back that far or else seeded with
`mariadb-backup`, semi-sync `AFTER_SYNC` on sets of several members, the
replicas read-only. `switchover` and `failover` are offered on async and
Galera sets (section 7.1).

For a Galera set of three or more members (phase 4): the bootstrap of a new
cluster, the start of stopped members one at a time until synced, the
re-forming of a lost quorum on the most advanced running member where that
is safe, and the recovery of a set none of whose members runs from its most
advanced member (what section 7's `recover` does with `method` `auto`, here
as part of `deploy` and with no monitor). The `recover` action does the
same on request, or only a re-formed quorum (`quorum`), or a bootstrap after
every member stopped (`full`); a member named in `from` and `confirm` wins
without the engine comparing positions or cluster states. A rolling restart
for a new configuration or a changed service keeps the majority and moves
the writes first, as the set's `restart` does. A group hosting `garbd` gets
an arbitrator, in the members' cluster address and started once the set has a
primary component. `garbd` comes as a package of its own (A 16.2), the
newest in the package repository; a node that has one keeps it. Where the
repository has none, deploy leaves the arbitrator out, as a warning, and a
later deploy installs it. Until the package is published it is added with
`add_packages`: `fetch_packages` with a topology file downloads the rest and
names it in `not_fetched`.

Node commands: `start`, `stop`, `restart` and `kill` of a node or a
component, and `start`, `stop` and `restart` of a set or the deployment, as
tasks under the lock with history and stages, the status after each;
`rebuild` of a member and removing a member by name, on async and Galera
sets, through the hooks of the kind's engine module. Stopping or
restarting an async writer alone is refused (switch over first); on a
Galera set, whatever would cost the primary component its majority. A set
stops its writer last. An async set's start gives the writes back to its
primary; its restart is rolling: the replicas, a switchover, then the old
writer. A Galera set's start forms the primary component as deploy does
(bootstrapped from its most advanced member); its restart is rolling too,
the writes moved to a reader before the old writer restarts. The
deployment's command also acts on the nodes' other components: started
after the sets, stopped before them. The logs of a
component are read where node access exists. One table of what each action
and detail needs replaces the "not available yet" placeholders of item 7.

The status reads the sets from the nodes (section 6.1: each member's role,
state and view, `tolerates` and the failover candidates included), so set
states are built on these targets; the history keeps each operation's
`stages`. A count that went down takes the members out (`leave`), never the
writer. TLS (section 10.3) is built: the authority, the node certificates
and their renewal, the server, replication, Galera and state transfer
settings, and the async seed over TLS.

The `upgrade` action is built for async and Galera sets, within a series
(arbitrators keep their `garbd`). The `benchmark`, `backup` and `restore`
actions are built for both kinds on containers.

`agent` and `monitoring` are built (A 16.3): a deploy sets
them up after the sets, without restarting a server, and the status names
Grafana's address in `endpoints` (`purpose` `dashboards`).

Not yet: the `metrics` endpoint of the monitoring; upgrades across series; the benchmark, the backup and the restore on VMs; the engine on VMs (`SshAccess`);
finding or listing deployments at a vendor by label. No
commercial download key can be registered yet, so `download_key` is
`false`.

Not in phase 2: the container vendor (phase 3), anything that configures a
server (phases 3 to 5), REST Daemon and nginx (6), the commercial
components (6b), the management node's services (6c), the editor (7).

Until a phase delivers a component or kind, validation reports it with
`not_available`, and the options catalog marks it, so the editor can show
it as coming and an agent does not plan with it.

## 12. Open points

| # | Point | Proposal |
|---|---|---|
| 1 | `dba.get_deployment` with `detail` serves five different answers from one tool | Kept, to hold the tool count down (A 4.5). The answers share the top-level keys `deployment_id` and `name` |
| 2 | Whether the per-target `count` override (section 3.4) is wanted | Kept; a laptop target with fewer nodes is the common case |
| 3 | The lock's known limit (section 10.2) | Accepted here |
| 4 | Where the authority's key lives (section 10.3) | On the nodes (decided with 10.3) |
| 5 | Whether an agent's `destroy` should be asked for containers too, which cost nothing | Ask always; a deleted local deployment still loses data |
| 6 | History per machine in this plan (section 9.4) | Accepted here; shared on a host |
