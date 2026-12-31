# Package repository: design

Status: the decisions of section 10 are agreed (2026-12-29). Steps 1 and 2 of
section 9 are built.

## 1. Purpose

The topology manager installs MariaDB Server, our shell products and
third-party components on nodes. Today it downloads them when they are
needed. Many companies do not let their machines reach the internet, so a
DBA needs to:

1. download the packages of chosen versions on a machine that may,
2. move them to a shared folder inside the company network,
3. have the topology manager take every package from there.

Requirements:

- Several versions of every product side by side, and room for products we
  add later.
- What is available follows from the files alone. There is no manifest to
  keep in step with them.
- It is managed through `dba_plugin`, by agents and by a GUI in the VS Code
  extension, with the same tools.

## 2. What a deployment downloads today

A repository holding only the server packages would not make a deployment
work offline. The last three rows are easy to miss.

| What | From | Used by |
|---|---|---|
| Server package | GitHub release of `mariadb-shell` | Nodes, node image, sandbox |
| Shell package | Same release | Backup and restore client |
| `socat`, `iproute2`, `rsync`, `openssl`, `procps` | Debian, `apt-get` on the node or in the image build | State transfer |
| `sudo`, `sysbench`, `ca-certificates` | Debian, `apt-get` | SSH bootstrap, benchmark, S3 client |
| Debian 13 base image | Docker Hub | All container images |

A Galera arbitrator's node takes `garbd`, which is not published yet and is
added with `add_packages`. Phase 6 adds the REST Daemon, nginx, MaxScale, the
monitoring components and the Workbench.

## 3. Layout

```
<root>/<product>/<version>/<platform>/<files>
```

```
mariadb-packages/
├── .mariadb-packages                      marks the folder as a repository
├── mariadb-server/
│   ├── 11.8.10/
│   │   ├── linux-arm64/
│   │   │   ├── mariadb-11.8.10-linux-glibc2.34-arm-64bit-sandbox.tar.gz
│   │   │   └── mariadb-11.8.10-linux-glibc2.34-arm-64bit-sandbox.tar.gz.sha256
│   │   └── linux-x64/
│   │       └── ...
│   └── 12.3.4/
│       └── ...
├── mariadb-enterprise-server/
│   └── <version>/
│       ├── debian13-x64/                  a set of .deb files
│       └── rhel9-x64/                     a set of .rpm files
├── mariadb-shell/26.12.2/linux-x64/...
├── mariadb-restd/26.12.2/linux-x64/...
├── maxscale/<version>/debian13-x64/...
├── garbd/<version>/linux-x64/...
├── prometheus/3.17.0/linux-x64/prometheus-3.17.0.linux-amd64.tar.gz
├── grafana/13.4.1/debian13-x64/grafana_13.4.1_50820429376_linux_amd64.deb
├── node-exporter/1.13.1/linux-x64/...
├── mysqld-exporter/0.21.0/linux-x64/...
├── otel-collector/0.167.0/linux-x64/...
├── node-tools/<version>/debian13-x64/     the Debian packages of section 2
└── container-base/<version>/linux-x64/    the base image, as an archive
```

Rules:

- **The path is the record.** Product, version and platform are read from
  the folder names and from nowhere else. Files keep the names their
  publisher gave them, so they can be compared with the publisher's
  checksums and signatures.
- **A platform folder is one installable unit.** It holds one tarball, or
  all packages of a set that are installed together.
- **Product** is a lowercase id. Editions are separate products: community
  and Enterprise Server have different versions, files and licenses.
- **Version** is the publisher's full version without a leading `v`. There
  is no folder per series (`11.8/`): the series follows from the version, and
  a second place to state it could disagree with the first.
- **Our own builds** get a version of their own, such as
  `26.12.2-dev.20261229`, because a build between releases carries the number
  of the last release with different content. A version with a `-dev.` part is
  never taken as the newest one; it is used only where a topology or a call
  names it in full.
- **Platform** is `<os>-<arch>` with the keys the server index uses today
  (`linux-x64`, `linux-arm64`, `darwin-arm64`, `win32-x64`, ...). `linux` means
  any distribution with a new enough glibc. A package for one distribution
  names it (`debian13-x64`, `rhel9-arm64`). `any` is for files that suit
  every platform. A Debian 13 node looks in `debian13-x64`, then
  `linux-x64`, then `any`.
- **No `latest` link.** The newest version is computed. A link would be a
  manifest in disguise, and many network shares do not support links.
- **Names starting with a dot are ignored** by the listing (section 5).
- `.mariadb-packages` holds only the layout version and never changes when
  packages do. It tells an empty repository from a share that is not
  mounted, which would otherwise read as "no packages available".

A part of a repository is itself a repository. Moving packages into the
closed network is therefore a plain copy: download into a folder on a USB
disk, then copy that folder over the shared one. No import step is needed.

## 4. Knowing what is available

The listing reads folder names, three levels deep, and file sizes. It opens
no package, so it stays fast on a network share.

What a product *is* does not belong in the repository. It is code in the
plugin, beside the topology manager's component catalog: its title,
the files a unit must contain, the platforms it comes for, where new
versions are published and whether they need a download key. A new product
is a new entry there.

The listing reports what it does not understand instead of hiding it:

| Finding | Meaning |
|---|---|
| `unknown_product` | A folder the plugin has no entry for, perhaps from a newer plugin |
| `bad_name` | A folder or file name that does not follow section 3 |
| `incomplete` | A file the unit needs is missing |
| `no_checksum` | A package without a `.sha256` file |

## 5. Integrity

**Checksums.** Each package has a `<file>.sha256` beside it, in the format
`sha256sum -c` reads. This is not a manifest: it belongs to one file, is
written once with it, and is copied and deleted with it. A fetch checks the
download against the publisher's checksum before it writes this file.

**When it is checked.** On every use, before a package is copied to a node
or built into an image, as today. An explicit `verify` checks the whole
repository.

**What it protects against.** Damaged and half-copied files. It does not
protect against someone who can write to the share, since they can replace
both files. Write access for the DBAs only does. Verifying the publishers'
signatures is a later step.

**The index's checksums.** With downloads on, a server package is compared
with the checksum in the plugin's index as well. If it differs, because the
release was rebuilt, it is fetched again and replaced. With downloads off the
repository decides: a closed network goes on with the build it has.

**Files placed by hand** without a checksum are listed with `no_checksum`.
They can be deployed, with a warning in the plan, so that copying a file into
place is enough. A setting (section 6) refuses them for stricter sites.

**Adding is atomic.** A fetch writes to `<root>/.incoming/<random>/` and
renames the finished platform folder into place, on the same file system. A
reader never sees half a package, and two people fetching the same version do
not collide: the second finds it there.

In S3, which has no rename, the checksum files are uploaded first. A checksum
file without its package marks the version as `incomplete`, so it cannot be
used until its last package is there.

**A published version does not change.** Adding different content under an
existing version and platform is refused. Replacing it takes an explicit
option, because deployed nodes may run what is there.

## 6. Settings

The repository's path belongs to the machine, not to the topology file: the
same share is mounted under different paths, and the file is shared. The user
sets it, never an agent:

```
mariadb-shell -- mcp setup --setDbaPackageRepository=/mnt/mariadb-packages
                           --dbaPackageDownloads=false
                           --dbaPackageRequireChecksums=true
```

Downloads are on and checksums are not required by default.

**S3.** The repository can also be a bucket, or a prefix in one:
`s3://<target>/<prefix>`. `<target>` is the name of a stored S3 target, as the
backups use, so the credentials stay in the secret store and are not in the
setting. The layout is the same. A package is copied once into the folder
repository in the user's data directory and its checksum is checked on every
use. One upload takes at most 5 GB.

| Setup | Repository | Downloads |
|---|---|---|
| Default | A folder in the user's data directory | On: a missing package is fetched into it |
| Machine with internet that fills the share | The share or a disk | On |
| Closed network | The share | Off: a missing package is an error that names it |

The default replaces today's cache
(`~/.local/share/mariadb-sandbox-server/packages/<platform>/`). Online and
offline use then share one code path: a package always comes from the
repository, and the only difference is whether a missing one may be fetched.

With downloads off, nothing contacts the internet. The versions a topology
can choose are those in the repository, not those in the plugin's index. One
architecture is enough for a version to be offered, and validation warns about
the one that is missing. A repository that cannot be read, such as a share
that is not mounted, is a validation error, so it is found before any node is
created.

The management node gets a repository of its own, holding the packages its
deployment needs. This answers the open question in section 16.4 of
[topology-manager-analysis.md](topology-manager-analysis.md): the user's
machine copies the packages of an upgrade there first, and no download key
leaves it.

## 7. Operating system packages and the base image

Nodes install Debian packages with `apt-get`. In a closed network there are
two cases, and both are supported:

1. **The company has a Debian mirror.** The nodes' own apt sources point to
   it. `apt-get` keeps working, and nothing is needed in the repository. For
   containers, the base image can come from the company's registry.
2. **There is no mirror.** The `node-tools` product holds the needed `.deb`
   files with their dependencies, and the engine installs them from the
   copied files. `container-base` holds the Debian image as an archive that
   the container engine loads.

The engine uses `node-tools` where the repository has it and `apt-get`
otherwise.

Some customers have no mirror, so the second case is part of the first
version. We build and publish `node-tools` and `container-base` with every
shell release, because resolving Debian dependencies on the DBA's own machine
would need a Debian system there. This commits us to two things:

- **Security updates.** A fix in one of these Debian packages needs a new
  `node-tools` or `container-base` without waiting for a shell release. Their
  version is therefore Debian's release and the build date, such as
  `13.20261229`, not the shell's.
- **Licenses.** The packages are redistributed unchanged, with their license
  files and the source offer their licenses ask for. To be checked before the
  first publication.

## 8. Tools

No MCP tools of their own, to keep the number of tools low: two topology
tools carry the packages. Changes are tasks, followed with the `task.*` tools.

**`dba.get_topology`**, "what a topology is built from", answers two more
values of `detail`:

| `detail` | Answer |
|---|---|
| `packages` | The repository's settings, the packages it holds with size and findings, and the products it can hold. With `topology_path` also `needs`: what its deployment takes and which platforms are missing |
| `package_updates` | Newer releases published than the repository holds. Needs downloads on |

**`dba.run_action`** takes these actions. They have no target, need no
deployment lock, and take their arguments in `options`; `detail: "options"`
lists them under `package_actions`.

| `action` | Does | An agent's is asked |
|---|---|---|
| `fetch_packages` | Downloads a product for the named `platforms` (Linux on both architectures without them). `11.8` means its newest release | Above 2 GB |
| `add_packages` | Adds files from a local folder: our own builds, or files received another way | With `replace` |
| `copy_packages` | Copies a selection to another folder or a stored S3 target, for the way into the closed network | With `replace` |
| `verify_packages` | Checks every checksum. Writes missing ones only with `write_checksums` | No |
| `remove_packages` | Deletes a version or some of its platforms. Names the known deployments whose topology asks for it | Always |

`fetch_packages` and `copy_packages` accept a topology file in place of a
product. They then take exactly the packages its deployment needs, which is
the usual question: "what do I have to bring in to deploy this?" Both take
`dry_run`, which answers the files and sizes and changes nothing.

An agent reads and writes files only in the folders the user allowed. It cannot
set the repository or turn downloads on (section 6).

`fetch_packages` covers MariaDB Server, Shell and REST Daemon, Prometheus and
its two exporters, the OpenTelemetry Collector (its `contrib` distribution,
which can read a MariaDB server) and Grafana. Their publishers list a SHA-256
for each file; a file without one is not offered. For a topology with
`agent` or `monitoring` on VMs, the monitoring programs are among the packages
needed, in the versions this plugin sets up. GitHub answers 60 listings
an hour without a login, and a listing is reused for ten minutes.

For scripts, the shell functions `dba.get.packages` and `dba.change.packages`
run the same code.

Typical prompts: "Get the newest 11.8 for our Linux servers", "Which updates
are we missing?", "Put everything `shop.topology.json` needs on this disk".

**GUI.** A Packages view in the extension: a table of products and versions,
a mark per platform, findings as warnings, and actions for fetch, add, copy,
verify and remove. It uses the same two tools.

**Download keys** stay in the secret store, are used only by `fetch_packages`,
and are never written to the repository, a log or an answer. Some download
URLs contain the key, so URLs of such products are not recorded either.

## 9. Changes in the code

| Where | Change |
|---|---|
| `lib/packages/` (new) | Layout, listing, products, fetch, add, copy, verify, remove |
| `lib/server_packages.py` | `published_versions`, `package_info`, `fetch_package` and `shell_package` read the repository; the sandbox keeps its installed servers where they are, and installs from the repository when downloads are off |
| `lib/vm_install.py`, `lib/access/ssh.py` | Install `node-tools` where present |
| `lib/container/images.py` | Load `container-base` and install `node-tools` in the image build |
| `lib/deployments.py` | Findings for a repository that cannot be read, a package without a checksum, and a version or platform it lacks when downloads are off |
| `lib/deployments.py` | `get_topology` and `run_action` pass the package details and actions on |
| `mcp_plugin` | Path checks for them, and the settings in `mcp setup` |
| `mariadb-shell` | Publish `node-tools` and `container-base` with a release |
| `mariadb-shell-topology-components` | Build and publish `garbd`, in releases of its own |

Proposed order, each step usable on its own:

1. Layout, listing, `add`, `verify`, folder and S3 storage, and the engine
   reading from the repository. An offline VM deployment works, given a Debian mirror.
2. Fetching, copying, removing and updates, through the topology tools, and
   the `mcp setup` options.
3. `node-tools` and `container-base`: offline without a mirror. Steps 1 to 3
   are the first version.
4. The GUI, and the phase 6 products as each becomes deployable.

A test proves it: a deployment on Proxmox VE and one on containers, with
downloads off and the network blocked.

## 10. Decisions

Agreed 2026-12-29.

| # | Question | Decision |
|---|---|---|
| 1 | A folder per series (`11.8/11.8.10/`)? | No, one folder per version (section 3) |
| 2 | May a package without a checksum be deployed? | Yes, with a warning; a setting refuses it (section 5) |
| 3 | Who provides the Debian packages without a mirror? | We publish `node-tools` and `container-base`, in the first version (section 7) |
| 4 | Is a mounted folder enough, or is HTTP or S3 needed as well? | A folder or an S3 bucket, both in the first version. A plain web server has no reliable folder listing, so it would need a manifest |
| 5 | Do approved versions need a mark of their own? | No. A site that approves versions keeps two repositories and copies from one to the other |
| 6 | May an agent change the repository without asking? | It may fetch, add and copy; a fetch above 2 GB, a replacement and every removal are asked. Only a person sets the path and allows downloads (sections 6 and 8) |
| 7 | How are our own builds named? | With a `-dev.<date>` version, never taken as the newest (section 3) |

## 11. Open points

- Deploying a `-dev.<date>` server by its full version. It is listed, but a
  topology's `version` takes three numbers only.
- Which part of the tool chain adds the `-dev.<date>` version: the build, or
  `add` with a `version` argument.
- The license check for `node-tools` and `container-base` (section 7).
- How the packages of Enterprise Server and MaxScale are listed and fetched
  with a download key, to be checked against the download service.
