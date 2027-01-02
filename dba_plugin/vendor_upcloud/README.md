# MariaDB DBA UpCloud Vendor Plugin

Adds [UpCloud](https://upcloud.com) to the MariaDB Shell `dba` plugin, as
`dba.vendor.upcloud` and as the vendor `upcloud` of every `dba` function.
It talks to the UpCloud API 1.3 (`https://api.upcloud.com/1.3`) through the
dba plugin's own REST client, not the UpCloud SDK.

Feature set: **CoreCompute**. UpCloud Managed Databases offer MySQL,
PostgreSQL, OpenSearch and Valkey, but not MariaDB, so there is no
`managed_mariadb_services`.

## API key

Either form is accepted:

* an API token (`ucat_...`), sent as a Bearer token - recommended;
* an API sub-account's `username:password`, sent with HTTP basic auth
  (UpCloud plans to retire basic auth).

```python
dba.set.apiKey('upcloud', 'ucat_...')
dba.set.apiKey('upcloud', 'dba-api-user:password')
```

UpCloud has no projects: one key serves every project, and what is created
for a project is labeled `dba_project=<project>`.

## Object types

Every type supports `info`, `list`, `status`, `create`, `update` and `delete`,
except `placement_groups`, which has no `info`.
`labels` and `vendor_settings` are accepted for every type.

| Type | UpCloud object | Settings |
| --- | --- | --- |
| `vms` | server | `name`, `size` (plan), `location` (zone), `image` (template name or uuid), `ssh_keys` (required: public keys in OpenSSH format), `user_data`, `networks` (private network names or uuids), `volumes` (storages to attach), `placement_group` (a server group's name or uuid), `firewall_rules` (see below) |
| `volumes` | storage | `name`, `size_gb`, `location` and/or `vm` (attaches it) |
| `networking` | SDN private network | `name`, `ip_range`, `location` |
| `load_balancers` | Managed Load Balancer | `name`, `size` (plan), `location`, `network` (private network), `targets` (VMs on that network), `services` (`[{protocol: tcp\|http, listen_port, destination_port}]`) |
| `object_storage` | Managed Object Storage | `name`, `location` (region) |
| `placement_groups` | server group, anti-affinity `yes` | `name` |

Notes:

* `ssh_keys` are the public keys themselves - UpCloud has no SSH key store.
  They are installed for the user `upclouduser`, and no password is created.
* A VM gets a public and a utility IPv4 address, plus one address per
  private network named, and a boot disk of its plan's size and tier.
* `vendor_settings` are merged into the object of the request body - the
  `server`, `storage` or `network` object, or the load balancer and object
  storage request itself - e.g. `{"tier": "standard"}` for a volume or
  `{"login_user": {...}}` for a VM.
* Deleting a VM stops it first, waiting up to 120 seconds, and deletes its
  boot disk with it. Volumes attached to it are detached and kept. Backups
  are kept.
* A volume attached to a server is not deleted; detach it or delete the
  server.
* Firewalls are not supported: UpCloud firewall rules belong to one server
  each, with no rule set to name, list or apply to several. A VM takes its
  own instead, in `firewall_rules`, given as a firewall's `rules` are
  (`{direction, protocol, port, source_ips | destination_ips,
  description}`; protocols `tcp`, `udp` and `icmp`). With them the server's
  firewall is on, each address range becomes one UpCloud rule, and each
  direction named ends with a rule dropping the rest of it. The rules are
  set once, after the server is created.
* A placement group is a server group with anti-affinity `yes`: UpCloud
  runs its servers on different hosts where the zone has them. A VM joins
  one when it is created.

## The Workbench

A management node whose group hosts `workbench` besides `monitoring` gets the MariaDB Shell
Workbench from its server package, which a deploy takes from the package repository: the action
`fetch_packages` downloads it from the Workbench's releases, `add_packages` adds a file. Without
one the deploy leaves the Workbench out and says so, and a later one installs it. The node needs
4 GB of memory and 16 GB of disk or more, and may not host a database server.

A deploy keeps the version of the Workbench a node has, and the plan names a newer one. The action
`upgrade` installs it: of the component `<node>/workbench`, or of the whole
deployment, its sets first. It ends what users run there and takes the Workbench down for some
minutes; the databases are not touched.

The target's `workbench_host` is the name users open it by, `<node>.internal` without it. That
name and `webview.` in front of it must lead to the node's public address; HTTPS is open to the
target's `ssh_sources`. `dba.get_deployment()` says the address, where the authority's certificate
is that users have to trust once, and where the first passwords are on the node.

## Updates

A server's, storage's and network's `name` and `labels` can change, and a load balancer's
and object storage's `labels`. New labels replace the object's. A storage's `size_gb`
only grows, and UpCloud grows a storage attached to a server only while that server is
stopped; grow the partition and filesystem yourself afterwards.

## Tests

```sh
cd ../dba_core
mariadb-shell --py -f run_tests.py --vendors=upcloud
DBA_TEST_UPCLOUD_API_KEY=ucat_... mariadb-shell --py -f run_tests.py --vendors=upcloud --live
```

The live test only reads: it lists servers and the VM catalog.
