# MariaDB Cloud vendor plugin for the MariaDB Shell dba plugin

Adds MariaDB Cloud to the `dba` global object of MariaDB Shell as
`dba.vendor.mariadbCloud` (Python: `dba.vendor.mariadb_cloud`) and to the
shared `dba` functions and MCP tools under the vendor name `mariadb_cloud`.
It is a member of the `dba_plugin` plugin group and needs `dba_core` next to it.

## What it supports

Feature set: `ManagedService`.

| Object type                | Operations                                 |
| -------------------------- | ------------------------------------------ |
| `managed_mariadb_services` | info, list, status, create, update, delete |

- **info** reports the server sizes (CPU, memory, and the providers,
  topologies and architectures each is offered for), versions, topologies,
  cloud providers (with their storage limits) and regions. MariaDB Cloud
  prices by billing offering rather than by size, so no prices are listed.
- **list** and **status** report each service's topology, version, size,
  nodes, provider, region, storage, endpoints (FQDN, ports, allowed IPs) and
  whether SSL is on. Never credentials.
- **create** requests a service and returns it right away, usually as
  `pending_create`; call `objectStatus` until it is `ready`.
- **delete** deletes the service and all its data.

## Create settings

| Setting        | MariaDB Cloud field | Notes                                            |
| -------------- | ------------------- | ------------------------------------------------ |
| `name`         | `name`              | Required.                                        |
| `provider`     | `provider`          | Required: `aws`, `gcp` or `azure`.               |
| `location`     | `region`            | Required, e.g. `us-east-1` (see `locations`).    |
| `topology`     | `topology`          | Required, e.g. `es-single`, `es-replica`, `galera`. |
| `version`      | `version`           | The version's `name` from `objectInfo`.          |
| `size`         | `size`              | e.g. `sky-2x8`.                                  |
| `nodes`        | `nodes`             |                                                  |
| `storage_gb`   | `storage`           |                                                  |
| `allowed_ips`  | `allow_list`        | IP addresses or CIDR ranges; a bare IP becomes a /32. Without it `0.0.0.0/0` (anyone, the password guarding the service); `[]` lets nobody connect. |
| `labels`       | `tags`              |                                                  |

The service type is the topology's, as `objectInfo` lists it with each
topology: `serverless-standalone` makes a `transactional_serverless` service,
which takes no size. A `service_type` in `vendor_settings` that contradicts
the topology's is refused; for a topology MariaDB Cloud does not list it is
taken as given, and without it the service is `transactional`.

A dedicated (non-serverless) service needs nodes, storage and a size. Those
not given are filled in from what MariaDB Cloud offers the organization's
tier for the topology: its default number of nodes, its smallest storage size
(e.g. 100 GB) and the size with the least memory on the provider (for the
architecture `vendor_settings` names, if any). Where it offers nothing - Galera
is not offered to every tier - the field stays out and MariaDB Cloud's answer
names it. Storage and nodes take only the values MariaDB Cloud lists for the
topology: `objectInfo` reports them as `storage_sizes` and `node_counts`, each
naming the topologies that take it (a node count also those it is the default
of), and validation refuses any other value for the topology given - or, for a
change, the service's own.

SSL is on unless `vendor_settings` says otherwise;
`vendor_settings` is merged into the request body as is, for example
`{"architecture": "arm64"}`, `{"maxscale_nodes": 2, "maxscale_size": "sky-2x8"}`
or `{"project_id": "<MariaDB Cloud project id>"}`.

```python
dba.vendor.mariadb_cloud.create_object("managed_mariadb_services", {
    "name": "orders", "provider": "aws", "location": "us-east-1",
    "topology": "es-single", "size": "sky-2x8", "storage_gb": 100,
    "allowed_ips": ["203.0.113.7"]})
```

## Updates

A running service's `size`, `nodes`, `storage_gb` and `allowed_ips` can change. Only one
of size, nodes and storage changes at a time: the service scales (`pending_scale`) and
the task ends once it is `ready` again. New `allowed_ips` replace the allow list.

## Projects

A MariaDB Cloud API key belongs to a user and reaches every project of the
user's organization, so one key serves every dba project: a service created
for a dba project carries the tag `dba_project=<project>`, and listing a
project shows only the services with that tag. Services deployed outside the
dba plugin appear only when no project is named.

## API key

Generate a key at https://app.skysql.com/user-profile/api-keys and store it in
the shell's secret store:

```python
dba.set.api_key("mariadb_cloud", "<key>")
```

(`dba.set.apiKey('mariadb_cloud', key)` in JavaScript mode.) For an MCP server
run `mariadb-shell -- mcp setup --setDbaApiKey=mariadb_cloud --dbaApiKeyStdin`.

### Organizations

A user in several MariaDB Cloud organizations reaches each with the same key. Without an
organization stored, the API works in the user's default (primary) organization. To work
in another, store its id with the key; it is sent in the `X-MDB-Org` header of every
request:

```python
dba.set.api_key("mariadb_cloud", "<key>", None, "<organization id>")
```

For an MCP server add `--dbaOrganization=<organization id>` to `--setDbaApiKey`. The
organization belongs to the key of the same dba project: storing the key again without one
deletes it, and a project using the `default` key also uses the `default` key's
organization. To work in two organizations, store the key for two dba projects, each with
its organization.

An agent talking to that MCP server may create and delete serverless services (a
topology of the service type `transactional_serverless`) at their smallest: the smallest
storage size the topology lists, or none given, and no `size`, `nodes` or `storage` in
`vendor_settings`. They are pay-per-use, not free: MariaDB Cloud's billing API lists
compute by the MCU-hour beyond a monthly free allowance (then with a monthly commit), and
storage by the GB-hour from the first GB. Dedicated services, and larger serverless ones,
need the user's consent: `mariadb-shell -- mcp setup --allowDbaBilledObjects=true`.

## Database credentials

No plugin function returns the default database credentials of a service,
so that they cannot end up in an agent's transcript. The MCP server's
`dba.create_vendor_object` reads them
(`GET /provisioning/v1/services/{service_id}/security/credentials`) once the
service is ready, only to store a connection to it: the password goes
straight into the shell's secret store, and the task's result names only the
connection's URI, which `db.connect` opens. Deleting the service through the
MCP server drops that connection again. Otherwise get the credentials from
the MariaDB Cloud portal (the service's Connect dialog), and replace them
with an account of your own.

## Tests

```sh
cd ../dba_core
mariadb-shell --py -f run_tests.py --vendors=mariadb_cloud
```

`--live` also runs a read-only test against the real API with the key in
`DBA_TEST_MARIADB_CLOUD_API_KEY`; it never creates anything.
