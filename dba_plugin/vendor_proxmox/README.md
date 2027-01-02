# Proxmox VE vendor plugin

The `proxmox` vendor of the [dba plugin](../dba_core/README.md): a Proxmox VE cluster on
your own machines, through the Proxmox VE API (`https://<node>:8006/api2/json`).

This version stores and checks an API token and creates guests as the `vms` object type:
unprivileged LXC system containers now, VMs later (see [Guests](#guests-the-vms-object-type)).

## Guests: the `vms` object type

A guest is what the `kind` setting picks: `lxc`, an unprivileged system container - a whole
Debian system with systemd, reached over SSH like a VM - or, in a later version, `qemu`, a
VM. Listing shows both kinds.

| Setting | At Proxmox VE |
| --- | --- |
| `name` | The hostname. |
| `size` | A preset of cores and memory, `<cores>c-<memory>g`: `1c-1g` to `16c-64g` (`object_info` lists them with the nodes they fit on). |
| `location` | The node. Without one, the online node with the most free memory that fits the size. |
| `image` | A container template: its name or the start of it, such as `debian-13-standard` (the newest matching one on the node), or its volume id. |
| `ssh_keys` | Required: the public keys installed for root. |
| `kind` | `lxc` (the default). |
| `disk_gb` | The disk, 16 GB by default. |
| `storage` | Without one, the node's storage for containers with the most free space. |
| `bridge` | Without one, the node's only bridge, or `vmbr0`. |
| `address` | `dhcp`, or a fixed IPv4 address on the bridge's subnet. Without one, the next free address of the range stored with the key (see below), or DHCP when none is stored. |
| `private_network` | A virtual network (VNet) of the cluster (see "A private network" below). Alone, the guest is a gateway: one device on the bridge, one on this network. |
| `gateway` | With a `private_network`: the guest is on that network only, and reaches the outside through this gateway - the name of a guest that is one, or its address there. |
| `pool` | Without one, the only pool the token sees. |

Every container is created unprivileged, with `nesting=1` (Debian 13's systemd needs it),
no swap, started, and started again with its node. Other Proxmox parameters pass through
`vendor_settings`, such as `nameserver`.

How the plugin finds its guests again: each goes in a pool, with its labels as a line of
JSON in its notes (`dba-labels: {...}`). Listing reads the notes of the guests in a pool;
a guest whose notes hold no such line is not the plugin's. A tag cannot mark them: a token
whose rights come from its pool may not set tags on a guest it creates, because Proxmox
checks tags before the guest is in the pool (`Permission check failed (/vms/<id>,
VM.Config.Options)`). Creating needs a pool for the same reason; without one named, the
token's only visible pool is used.

A guest's status follows Proxmox's tasks: `creating` until its creation task ended
(`create_failed: <reason>` if it failed), then Proxmox's own (`running`, `stopped`, or
`<lock>_locked` while a backup or migration holds it). A running container is `starting`
until it has an IPv4 address; its address comes from the API, without a guest agent, and
is both its `public` and `private` address, since a guest is on the LAN; on a private
network a gateway has one of each, and a guest behind it only a `private` one. Deleting stops
a running guest first, then deletes it with its disks. Its labels can be changed. Nothing is
billed.

### Fixed addresses

Database servers usually keep their address: replication, Galera, MaxScale and clients
point at it. A key can be stored with a range of addresses the plugin may give its guests,
such as `192.0.2.230-239`, which must lie outside the LAN's DHCP range. A guest then gets
the first address of the range that no guest in a pool has (its `net0 ... ip=`), with the
prefix and gateway of the bridge as Proxmox has them configured on the node
(`GET /nodes/<node>/network/<bridge>`), and keeps it until it is deleted. An address given
in `address` is checked the same way. Without a range, guests get theirs by DHCP; a DHCP
reservation on the router keeps one fixed too.

The range belongs to the key, not to the cluster: keys of different projects on the same
cluster should get ranges that do not overlap. Each server needs one address while it
exists - a three-node Galera cluster with a management node needs four, five while a node
is replaced.

### A private network

Guests can be on a network inside the cluster instead of the LAN, with one guest as their
gateway. The network is a VXLAN zone of Proxmox's software-defined network, which spans the
cluster's nodes over the network they share, with one VNet and one subnet. An administrator
creates it once per cluster, with an API token of their own stored as the key of the project
`admin` (it needs `SDN.Allocate` on `/sdn`, `Permissions.Modify` and `Sys.Audit`):

```js
dba.vendor.proxmox.createPrivateNetwork("dbanet", {subnet: "10.240.0.0/24"})
```

It creates the zone (`dbavx`) between the addresses the cluster knows its nodes by (`peers`
names others), the VNet and its subnet, applies them, and gives the token of the project
`default` (option `project`) the role `PVESDNUser` on that VNet. **Applying reloads the
network configuration of every node**, and applies every network change that waits on the
cluster: where someone else's do, nothing is done. Repeated, it changes nothing.

A VXLAN packet carries 50 bytes less than the hosts' network: 1450 on the usual 1500. Proxmox
sets that on the host's side of a container's device only, whatever its `mtu` says, and the
container keeps sending packets of 1500, which are lost: `apt-get` hangs. The topology manager
sets it in each node (`/etc/network/interfaces`); a guest created by hand needs the same.

### In a topology

A topology's target on `proxmox` (the topology manager's analysis, section 7.1) takes
`project`, an optional list of `locations` (the cluster's hosts) and, per group,
`size`, `count` and `disk_gb`:

```json
"lab": {"vendor": "proxmox", "project": "default", "locations": ["pve1", "pve2", "pve3"],
        "groups": {"db": {"size": "2c-4g", "disk_gb": 40}}}
```

The provisioner creates one container per node from `debian-13-standard`, with the design's
SSH keys for root (a container takes no cloud-init; node access creates the admin user).
The nodes of a database set and the management node are spread over the hosts: each new one
goes to the host with the fewest, and a node keeps its host. Without more, every node is on
the LAN, as is its traffic, and there is no firewall: the plan says so in `not_applied`.

With a `private_network` only one node is on the LAN, and the others are behind it:

```json
"lab": {"vendor": "proxmox", "project": "default", "private_network": "dbanet",
        "groups": {"db": {"size": "2c-4g", "disk_gb": 40}, "mgmt": {"size": "1c-1g"}}}
```

- **The gateway** is the node of the group hosting `monitoring`, or of the group `gateway`
  names: one node, and no database node. It is created first, and lets nothing in but over SSH
  through it (nftables). An unprivileged container can do that.
- **Packages** come from the gateway: it serves the MariaDB and monitoring packages, and hands
  on Debian's archive. `debian_mirror`, such as `http://debian.example.lan`, names a mirror of
  the site to use instead, also without a private network.
- **Security updates**: each node installs Debian's daily, from the same place. MariaDB is not
  restarted; the status says where a restart is due. The action `update_os` does
  those one node at a time, and `"restart_window": "Sun 03:00"` has the management node run it every week
  (with a Workbench and `managers`). `"os_updates": false` turns these
  off, not ones an image brings itself. A
  container runs on its host's kernel, which you update on the host.
- **Internet access** is off: the other nodes reach nothing outside. `"internet": true` has the
  gateway forward what they send out, under its own address. A network deployed before this
  setting existed stays open until the file says `"internet": false`. A gateway that is made
  again is a new one: without the setting, its network is then closed.
- **SSH** to the other nodes goes through the gateway. Where this machine does not reach the
  gateway at its LAN address, `jump_host` says where it does, such as a forwarded port.
- **Made again**, the gateway takes the private address it had, since the other nodes'
  default route names it. While it is gone they cannot be administered or fetch packages;
  replication and Galera go on, as their traffic does not cross it.
- Every deployment on one VNet shares its subnet, and can reach the others' nodes there.
- `private_network` and `gateway` cannot change while the target is deployed.

### The Workbench

A management node whose group hosts `workbench` besides `monitoring` is made from the container
template of the MariaDB Shell Workbench, not from Debian's: `deploy/Proxmox/build-template.sh` of
mariadb-shell-workbench builds it and puts it in the template storage of one host. The node goes
to a host that has it. Give the group at least `2c-4g` and a disk of 16 GB.

```json
"components": {"workbench": {"users": ["alice", "bob"], "managers": ["alice"]}}
```

`managers`, some of the `users`, may manage the deployment from the Workbench: `dba.get_deployment()`
lists it for them, and by its `deployment_id` they read its status, history and logs and run its
actions, such as a switchover. Deploys, deletes and upgrades stay with whoever has the project file.
A service on the node does the work with an SSH key of its own, which no user of the node can read. It
needs a MariaDB Shell on the node that opens SSH sessions (after 26.12.2); a deploy says where that is
too old. A user taken out
of `users` is signed out at the next deploy, and what runs for them on the node is stopped, their
sandboxes included; their files stay. Named again, they sign in as before.

A deploy keeps the version of the Workbench a node has, and the plan names a newer one. The action
`upgrade` installs it from the server package, which `add_packages` or a download
brings: of the component `<node>/workbench`, or of the whole
deployment, its sets first. It ends what users run there and takes the Workbench down for some
minutes; the databases are not touched.

Grafana is at `https://<name>/grafana/`, behind the same login.

The target's `workbench_host` is the name users open it by, `<node>.internal` without it. That
name and `webview.<name>` have to lead to the node's address on each user's machine, and each
browser has to trust the node's own certificate authority once. The deployment's status names
the address, both names, and the files on the node with the authority's certificate and the
users' first passwords.

## The API token

Create a token in the web interface (Datacenter > Permissions > API Tokens) for a user of
the cluster. Proxmox shows it once, as `<user>@<realm>!<token id>` and a secret; the dba
plugin takes both as one key:

```
<user>@<realm>!<token id>=<secret>
```

It is sent as `Authorization: PVEAPIToken=<user>@<realm>!<token id>=<secret>`.

### Where the API is, and how it is trusted

A cluster has no fixed URL and signs its nodes' certificates with its own CA, so the key is
stored with an endpoint: the URL of a node's API and the certificate it is trusted by.

- **The cluster's CA (recommended):** a copy of `/etc/pve/pve-root-ca.pem` from any node. It
  trusts every node of the cluster and survives the renewal of their certificates, and the
  host name in the URL is checked against the node's certificate. A node's certificate
  names the addresses it had when it was made: after a node's address changes, run
  `pvecm updatecerts --force` on it and restart `pveproxy`.
- **One node's certificate:** its SHA-256 fingerprint (the node's System > Certificates, or
  the browser's certificate viewer). Exactly that certificate is trusted, whatever names it
  carries; store the key again when Proxmox renews it.

Either way, the trust is checked in the TLS handshake, before the token is sent.

The interactive setup (`mariadb-shell -- mcp setup`, then "Add a deployment vendor")
asks for each value on its own: the project the key is for (`default` unless named; keys
under different projects are kept side by side), the API's URL, the CA certificate file
(or, left empty, shows the node's certificate fingerprint to confirm), the range of fixed
addresses (left empty: DHCP), then the token as
the web interface shows it - the user, its realm (`pam` by default), the token's name and,
hidden, its secret. Every dba call uses the `default` key unless it names a project.

On the command line the token is one value, read from stdin, an environment variable or a
hidden prompt that asks for its parts:

```bash
# For an MCP server an agent talks to
scp root@pve1:/etc/pve/pve-root-ca.pem .
vault read -field=token pve/dba | mariadb-shell -- mcp setup --setDbaApiKey=proxmox \
    --dbaEndpoint=https://192.0.2.10:8006 --dbaTlsCaFile=pve-root-ca.pem \
    --dbaAddressRange=192.0.2.230-239 --dbaApiKeyStdin
```

```python
# For the shell functions and the VS Code extension
dba.set.apiKey('proxmox', 'dba@pve!automation=<secret>', None, None,
               'https://192.0.2.10:8006', open('pve-root-ca.pem').read(), None,
               '192.0.2.230-239')
```

When the key is stored, the plugin reads the cluster's version and the token's privileges
(`GET /version`, `GET /access/permissions`); a token the cluster rejects, or a server whose
certificate is not the trusted one, is refused and nothing is stored. `mcp setup` prints the
privileges, by path.

A cluster has no projects: one key serves every project, and what is created for a project
is labeled `dba_project=<project>`. Store keys under different projects
(`--dbaProject`) to keep tokens with different privileges apart.

## Privileges

Grant a token only what the features it is used for need. Use a token with privilege
separation (its own ACLs, at most those of its user), and give it a role on the paths
below. The privileges are Proxmox VE's own names.

| Feature | Paths | Privileges |
| --- | --- | --- |
| Storing and checking the key | - | None: `GET /version` and a token's own `GET /access/permissions` need no privilege. |

The object types add their rows here as they come.

### The token for MariaDB servers

The dba plugin creates MariaDB servers as unprivileged LXC containers, from Proxmox's
Debian 13 container template, with the `nesting` feature on (Debian 13's systemd needs it).
VMs (KVM, cloned from a cloud-init template) follow; the grants below already cover them.
The token works inside one resource pool, `dba`: everything it creates goes there, and the
cluster's other guests are out of its reach. The token gets exactly these grants:

| Path | Role | Privileges | What for |
| --- | --- | --- | --- |
| `/pool/dba` | `DBAProvisioner` (custom, below) | `VM.Allocate`, `VM.Audit`, `VM.Clone`, `VM.PowerMgmt`, `VM.Config.CPU`, `VM.Config.Memory`, `VM.Config.Disk`, `VM.Config.Network`, `VM.Config.Options`, `VM.Config.Cloudinit`, `VM.Config.HWType`, `VM.GuestAgent.Audit`, `Pool.Audit` | Create containers (and VMs) in the pool, size and configure them (`VM.Config.Options` includes the `nesting` feature), start, stop, restart and delete them. `VM.Clone`, `VM.Config.Cloudinit`, `VM.Config.HWType` and `VM.GuestAgent.Audit` are for VMs only: cloning the template, and reading a VM's address from its guest agent (a container's addresses come from the API without one) |
| `/storage/<storage>` | `PVEDatastoreUser` (built in) | `Datastore.AllocateSpace`, `Datastore.Audit` | Create the guests' disks on that storage, and read the container template there |
| `/sdn/zones/localnetwork/<bridge>` | `PVESDNUser` (built in) | `SDN.Use`, `SDN.Audit` | Attach the guests to the bridge (Proxmox VE 8 and later require `SDN.Use` on a bridge, with or without SDN) |
| `/sdn/zones/<zone>/<vnet>` | `PVESDNUser` (built in) | `SDN.Use`, `SDN.Audit` | Only for a private network: attach the guests to it and read its subnet. `createPrivateNetwork` grants it |
| `/nodes` | `PVEAuditor` (built in) | `Sys.Audit`, and the auditor's other read privileges | Read the nodes' load and free space, to place a guest |

Tried on Proxmox VE 9.3 with exactly these grants: creating unprivileged containers in the
pool, turning `nesting` on, resizing CPU and memory, restarting, stopping and deleting
containers and VMs, reading a container's addresses, and reading a bridge's subnet and
gateway to give a container a fixed address.

All grants propagate (the default). Replace `<storage>` and `<bridge>` with the cluster's
own, such as `local-btrfs` (or `local-lvm`) and `vmbr0`; grant one row each when VMs may use
more than one.

Run once, as `root` on any node (the names `dba` and `DBAProvisioner` are only suggestions):

```bash
TOKEN='dba@pve!automation'
pveum pool add dba --comment "MariaDB servers created by the MariaDB Shell dba plugin"
pveum role add DBAProvisioner --privs "VM.Allocate,VM.Audit,VM.Clone,VM.PowerMgmt,\
VM.Config.CPU,VM.Config.Memory,VM.Config.Disk,VM.Config.Network,VM.Config.Options,\
VM.Config.Cloudinit,VM.Config.HWType,VM.GuestAgent.Audit,Pool.Audit"
pveum acl modify /pool/dba --tokens "$TOKEN" --roles DBAProvisioner
pveum acl modify /storage/local-btrfs --tokens "$TOKEN" --roles PVEDatastoreUser
pveum acl modify /sdn/zones/localnetwork/vmbr0 --tokens "$TOKEN" --roles PVESDNUser
pveum acl modify /nodes --tokens "$TOKEN" --roles PVEAuditor
```

`mcp setup` then prints these paths with their privileges when the token is stored.

**Optional: the Workbench's template.** A management node with the Workbench is made from a
container template of its own (about 1 GB). With two more privileges, a deploy has a node of
the cluster download it from the releases of `mariadb-shell-workbench`, and Proxmox checks it
against the release's checksum. Without them an administrator puts it there by hand.

| Path | Privilege | What for |
| --- | --- | --- |
| `/storage/<storage>` | `Datastore.AllocateTemplate` | Add a template to that storage. It also allows removing the templates and ISO images there, which the plugin never does |
| `/nodes/<node>` | `Sys.AccessNetwork` | Have that node download from a URL: it can reach what the node's network can |

```bash
pveum role add DBATemplates --privs "Datastore.AllocateTemplate"
pveum role add DBADownloads --privs "Sys.AccessNetwork"
pveum acl modify /storage/local-btrfs --tokens "$TOKEN" --roles PVEDatastoreUser,DBATemplates
pveum acl modify /nodes/pve1 --tokens "$TOKEN" --roles PVEAuditor,DBADownloads
```

`PVEAuditor` is named again because roles on `/nodes/pve1` replace those inherited from `/nodes`.

The container template must be on every node's storage, since a node's storage is usually
its own. Run as `root` on each node (`pveam available --section system` lists the current
version):

```bash
pveam update
pveam download local-btrfs debian-13-standard_13.6-1_amd64.tar.zst
```

Left out on purpose:

- **Console and guest-agent commands** (`VM.Console`, `VM.GuestAgent.Unrestricted` and the
  file privileges): the plugin reaches a server over SSH, with the key it is created with.
- **Snapshots, backups, replication and migration** (`VM.Snapshot`, `VM.Backup`,
  `VM.Replicate`, `VM.Migrate`): no feature uses them yet; each will add its row when one does.
- **Debian's template and images** (`Sys.Modify`): downloading the container template (and, for
  VMs, a cloud image turned into a template in the `dba` pool) is done once by an administrator.
- **Anything outside the pool**: the token cannot see, change or delete the cluster's other
  guests, users, storage or network.

### A read-only token, for status only

A token that only reads the status of the MariaDB servers - their VMs, the nodes they run
on and the storage they use - and never creates, changes, starts, stops or deletes anything
gets the built-in `PVEAuditor` role, and nothing else:

| Path | Role | Privileges | What for |
| --- | --- | --- | --- |
| `/pool/dba` | `PVEAuditor` (built in) | `VM.Audit`, `VM.GuestAgent.Audit`, `Pool.Audit`, and the auditor's other read privileges | List the pool's VMs, read their configuration and state, read their addresses from the guest agent |
| `/nodes` | `PVEAuditor` (built in) | `Sys.Audit`, and the auditor's other read privileges | Read the nodes' state, load and free memory |
| `/storage/<storage>` | `PVEAuditor` (built in) | `Datastore.Audit`, and the auditor's other read privileges | Read the storage's free space and the VMs' disks |

`PVEAuditor` holds only read privileges: `Datastore.Audit`, `Mapping.Audit`, `Pool.Audit`,
`SDN.Audit`, `Sys.Audit`, `VM.Audit` and `VM.GuestAgent.Audit`. `VM.GuestAgent.Audit` lets
the token run the guest agent's read-only commands (such as its network interfaces), not
commands that change the guest. Without `/pool/dba` the token sees none of the servers;
without `/nodes` or the storage, the status lacks the node's or the storage's part.

```bash
TOKEN='dba@pve!status'
pveum acl modify /pool/dba --tokens "$TOKEN" --roles PVEAuditor
pveum acl modify /nodes --tokens "$TOKEN" --roles PVEAuditor
pveum acl modify /storage/local-btrfs --tokens "$TOKEN" --roles PVEAuditor
```

Every call that changes a server is refused by Proxmox with this token (HTTP 403), whatever
the dba plugin asks for.

## System containers or VMs: tests

Why the vendor creates unprivileged LXC system containers first, and VMs later: what was
tried on a Proxmox VE cluster before the object types were built. Run on 2026-12-23.

### Setup

- **Cluster:** Proxmox VE 9.3.1, three nodes (AMD Ryzen 7 7840HS, 8 cores / 16 threads,
  31-62 GB RAM each), each node with its own `btrfs` storage (not shared), guests on the
  LAN through the bridge `vmbr0`, addresses from the LAN's DHCP.
- **Server:** the MariaDB 13.2.1 Linux sandbox package (x86-64, a CI build with Galera:
  `libgalera_smm.so`, `mariadb-backup`, the `wsrep_sst_*` scripts), unpacked to
  `/opt/mariadb` with a plain systemd unit of our own (`Type=exec`, no sandboxing options).
- **Containers:** unprivileged, from `debian-13-standard_13.6-1`, created, resized,
  restarted and deleted through the API with the token of the previous section.
- **VM:** Debian 13 `genericcloud` image, `cpu=host`, VirtIO SCSI with an I/O thread, raw
  disk on the same `btrfs` storage, ballooning off.

### Galera in unprivileged containers

Three containers, one per node, 2 cores and 2 GB each, `wsrep_sst_method=mariabackup`:

| Test | Result |
| --- | --- |
| Bootstrap and join (full state transfer with `mariabackup`) | Works: three nodes, `Synced` |
| Writes on any node, read on the others | Works |
| A node killed (`kill -9`), writes meanwhile, node back | Works: it rejoins with the missed writes (a full transfer, since the test unit ran no `--wsrep-recover` before the start) |
| A clean stop, writes meanwhile, start | Works: incremental transfer of the missed writes only |
| `mariadbd --wsrep-recover` on a stopped node | Works: reports the recovered position |
| InnoDB I/O | Linux native AIO |
| Without the `nesting` feature | Galera works, but systemd reports `degraded`: the `/tmp`, `/run/lock` and `/dev/mqueue` mounts fail |
| With `nesting=1` (set with the token's grants) | No failed units; a restarted container rejoins the cluster |

### Performance: container against VM

One standalone server (Galera off) at a time on the same node, the same storage, the same
package and settings; `sysbench` 1.0 OLTP inside the guest against the local socket. Each
workload ran once. tps = transactions per second, p95 = 95th-percentile latency.

**2 cores, 2 GB** (4 tables of 250,000 rows, 1 GB buffer pool, 4 threads, 60 s per workload):

| Workload | Container tps | VM tps | Container vs VM | p95 container / VM |
| --- | --- | --- | --- | --- |
| read-only | 3,488 | 3,225 | +8% | 1.25 / 1.42 ms |
| read-write | 1,786 | 1,418 | +26% | 3.36 / 3.96 ms |
| write-only | 2,053 | 1,966 | +4% | 2.86 / 2.97 ms |

**16 cores, 16 GB** (8 tables of 1,000,000 rows, 8 GB buffer pool, 1 GB redo log, 32
threads, 90 s per workload):

| Workload | Container tps | VM tps | Container vs VM | p95 container / VM |
| --- | --- | --- | --- | --- |
| read-only | 12,663 | 12,721 | -0.5% | 4.03 / 3.13 ms |
| read-write | 7,106 | 6,060 | +17% | 6.91 / 7.70 ms |
| write-only | 11,506 | 11,206 | +3% | 4.57 / 4.57 ms |

Reads are as fast in both at full size; read-write work was clearly faster in the
container. Limits: one run per workload (a few percent is within noise), data that fits the
buffer pool (CPU and the commit path, not disk reads), and different kernels (the
container runs on the host's, the VM on Debian's cloud kernel).

### Conclusion

Containers are created through the API without a template to build, report their
addresses without a guest agent, ran Galera without trouble and were at least as fast. VMs
remain the choice for stronger isolation (a kernel of their own, their own kernel settings,
live migration) and come next.
