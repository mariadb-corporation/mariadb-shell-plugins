# MariaDB MCP Server Plugin

This folder contains the code for the **MariaDB MCP Server Plugin**. It hosts the
Model Context Protocol (MCP) server functionality for the MariaDB AI Plugins,
exposing their capabilities to MCP-compatible clients such as AI assistants and
agent frameworks.

The plugin registers the global `mcp` object in the MariaDB Shell and runs an
[MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) server in the
foreground. It supports two transports, selected with the `transport` option:

- **`streamable-http`** (default): served over HTTP on the configured `host`/`port`.
- **`stdio`**: communicates over stdin/stdout (`host`/`port` are ignored). Its
  lifetime is driven by the client; it exits when stdin is closed.

The server is meant to be launched from the command line. Serving blocks for the
lifetime of the server; the shell's interactive mode is disabled while it runs so
the wrapped functions return their results instead of prompting for input.

## Shell functions

| Function | Description |
| --- | --- |
| `mcp.info()` | Returns basic information about the plugin. |
| `mcp.version()` | Returns the version number of the plugin. |
| `mcp.setup()` | Interactively configures the allowed connections and paths, and installs the migration tooling. |
| `mcp.start_server(options)` | Starts the MCP server; blocks until terminated (`host`, `port` options). |

## Configuration (`mcp.setup()`)

Before starting the server, run `mcp.setup()` from an interactive shell to configure
what the MCP server is allowed to access, or run the following command on the terminal:

```bash
mariadb-shell -- mcp setup
```

Everything below can also be given as command-line options instead, for use where there
is no terminal — see [Non-interactive setup](#non-interactive-setup).

- **Connections**: enter a MariaDB connection URI (e.g.
  `mariadb://user@host:3306`). A URI with no scheme is read as `mariadb://`,
  which requires TLS and verifies the server certificate like the mariadb
  client; give `mysql://` for a MySQL server, whose self-signed certificate a
  `mariadb://` connection cannot verify, and `mariadb+ssh://` to reach the
  server through an SSH tunnel. The
  password is prompted for and the connection is verified with `shell.open_session()`
  before the password is stored in the shell secret store under the key
  `MCP:CONN:<uri>`, with the URI normalized first (see below), so that one
  connection is configured under one spelling. The `db.*` tools only allow the
  connections configured here.
- **Allowed paths**: choose the local directories the server may access (the current
  directory is suggested as the default, shown as a full path). These are stored in a
  `settings.json` file in the plugin data directory.
- **Connection details** (VS Code extension only): the folder a connection is filed
  in, its caption and its color are kept in a `connections.json` file next to
  `settings.json`, never in the secret store. They are reported only by a server
  started with `--gui`; everywhere else `db.list_connections` stays the plain list
  of URIs.
- **Migration tooling** (menu only, Linux and macOS only): downloads the
  [MySQL-to-MariaDB migration tooling](https://github.com/mariadb-corporation/Mysql-to-MariaDB-Migration)
  and extracts it into `~/.local/share/mariadb-migrator/<version>`.
  See [Migration tooling](#migration-tooling) below.

> Note: The MariaDB connections configured during the setup procedure are stored
> separately from the regular MariaDB Shell connections. Otherwise, the LLM would
> have full access to all of the user's stored connections, which would pose a
> security risk. To retrieve the password stored for an MCP connection, call the
> `shell.list_secrets()` function to list all secrets. Then, look for the
> `MCP:CONN:` prefix and call `shell.read_secret()` for the given entry. (Older
> versions used `MCP:Connection:`; those entries are moved to the new prefix the
> first time this version reads the secret store.)

On the first run, `mcp.setup` walks through adding connections and then paths. On
subsequent runs it presents a menu to add or delete connections and paths and to manage
the migration tooling. The tooling is not part of the first-run walkthrough - it is a
download nothing else here depends on, so it is only ever installed by asking for it
from the menu.

That menu entry offers whichever of the two steps applies: **Download** when the
configured release is not installed, and **Remove** when it is. There is no update step:
after a plugin update moves the configured release on, Download installs it beside the old
one and carries the old one's configuration over (see below). Removal is the one step the
setup does not suggest going ahead with, and it takes every installed release and any
leftovers of an interrupted download with it.

On **Windows** the entry is not shown at all, and the menu numbers its remaining choices
accordingly - the tooling is a POSIX shell entry point driving a directory of shell
scripts, so there would be nothing to run what a download installed.

**No system Python is required.** The MariaDB Shell bundles a complete CPython, and the
download uses it to build the tooling's virtual environment - so the tooling runs on a
machine that has no `python3` of its own at all.

### Non-interactive setup

Every menu item is also a command-line option, so a provisioning script or a CI job can
configure the server without a terminal. With **no** options `mcp setup` is the
walkthrough above; with **any** option it does exactly what the options say and asks
nothing else. Run `mariadb-shell -- mcp setup --help` for the generated list.

| Option | What it does |
| ------ | ------------ |
| `--addConnection=<uri>` | Verify and store one connection. |
| `--password=<str>` | Its password. **Discouraged** — a command line is visible in `ps` and lands in shell history. |
| `--passwordEnv=<VARNAME>` | Read it from the *named* environment variable, so the password itself is never in the command line. |
| `--passwordStdin` | Read it from the first line of stdin, for piping from a secret manager. |
| `--noVerify` | Store without opening a session first, for a server that is not up yet. |
| `--deleteConnections=<list>` | Delete connections, by URI in any spelling that names them. |
| `--addPaths=<list>` | Allow directories (each must already exist). |
| `--deletePaths=<list>` | Stop allowing directories. |
| `--installMigrator` | Download, provision and wrap the migration tooling. |
| `--removeMigrator` | Remove every installed release, and the wrapper. |
| `--setDbaApiKey=<vendor>` | Store a cloud vendor's REST API key for the `dba` tools (needs the dba plugin). The key is read from `--dbaApiKeyStdin` or `--dbaApiKeyEnv`, or prompted for; there is no option taking the key itself. A vendor that checks keys (Proxmox VE) refuses a key its API rejects, stores nothing then, and prints the key's privileges. |
| `--deleteDbaApiKey=<vendor>` | Delete a cloud vendor's API key. |
| `--dbaProject=<name>` | The project the key of `--setDbaApiKey` or `--deleteDbaApiKey` is for (default `default`). |
| `--dbaOrganization=<id>` | The id of the vendor's organization the key of `--setDbaApiKey` works in, for a key that reaches several (MariaDB Cloud, sent as `X-MDB-Org`). Omitted, the key works in its default organization and an organization stored before is deleted. |
| `--dbaEndpoint=<url>` | The URL of the API of a vendor on your own machines, such as `https://192.0.2.10:8006` for Proxmox VE, stored with the key of `--setDbaApiKey`. Required for such a vendor, refused for the others. |
| `--dbaTlsCaFile=<file>` | With `--dbaEndpoint`: a PEM file with the certificate of the CA the API's certificate is signed by, such as a copy of a Proxmox cluster's `/etc/pve/pve-root-ca.pem`. It trusts every node that CA signed, across certificate renewals, and the host name is checked. |
| `--dbaTlsFingerprint=<sha256>` | With `--dbaEndpoint`, instead: the SHA-256 fingerprint of the API's own certificate (as the browser shows it), read from the server and pinned if it matches. Exactly that certificate is trusted; store the key again when the server's certificate changes. Without this or `--dbaTlsCaFile`, the system's CAs are trusted. |
| `--dbaAddressRange=<range>` | With `--dbaEndpoint`: the fixed IPv4 addresses the vendor may give the servers it creates, such as `192.0.2.230-239`, outside the network's DHCP range. Without it, servers get their addresses by DHCP. Proxmox VE uses it. |
| `--setDbaS3Target=<name>` | Store an S3 target the `backup` action of the `dba` tools dumps to (default name `default`), with `--dbaS3Bucket`, `--dbaS3AccessKeyId` and, for a service other than AWS, `--dbaEndpoint`. The secret access key is read from `--dbaApiKeyStdin` or `--dbaApiKeyEnv`, or prompted for. An agent names the target, never its credentials. |
| `--deleteDbaS3Target=<name>` | Delete an S3 target. |
| `--dbaS3Bucket=<bucket>` | The bucket of `--setDbaS3Target`, which must exist. |
| `--dbaS3Region=<region>` | Its region (default `us-east-1`). |
| `--dbaS3AccessKeyId=<id>` | The access key id of `--setDbaS3Target`. |
| `--dbaApiKeyEnv=<VARNAME>` | Read the API key, or the S3 target's secret access key, from the *named* environment variable. |
| `--dbaApiKeyStdin` | Read the API key, or the S3 target's secret access key, from the first line of stdin. |
| `--allowDbaBilledObjects=true\|false` | Whether agents may create and delete cloud objects with fixed or larger costs, such as a dedicated MariaDB Cloud service, with `dba.change_vendor_object`. Off by default: an agent creates and deletes only pay-per-use ones at their smallest, such as a MariaDB Cloud serverless service with the smallest storage size, which costs what it uses beyond the vendor's free allowance. A running server follows from its next call. |
| `--extensionGroups=<list>` | The [extension groups](#tools-of-other-shell-plugins-extension-groups) a server serves when started without `--functionGroups`. Empty serves none. |
| `--msmExtensions=<list>` | The [MSM extensions](#msm-extensions) agents may list and run (`msm.list_extensions`, `msm.run_extension`) on a server started without `--gui`. Empty allows none. |
| `--nonInteractive` | Never prompt; a missing password is an error, not a question. |
| `--show` | Print the configuration and do nothing else. |
| `--json` | Print what `--show` reports as JSON. Only applies to `--show`. |

Lists are comma-separated. Repeating an option is **not** a supported way to build one.
`--addConnection` is the exception to the list rule: it takes one connection, because
each needs its own password.

```bash
# CI: from a secret the runner injected
mariadb-shell -- mcp setup --addConnection=mig@source-db:3306 --passwordEnv=SRC_PW --nonInteractive

# From a secret manager
vault read -field=pw db/src | mariadb-shell -- mcp setup --addConnection=mig@source-db:3306 --passwordStdin

# Paths and the tooling in one call
mariadb-shell -- mcp setup --addPaths=/srv/projects,/tmp/work --installMigrator

# Reinstall the tooling: removal runs first, so this is the idiom rather than a conflict
mariadb-shell -- mcp setup --removeMigrator --installMigrator

# Machine-readable state
mariadb-shell -- mcp setup --show --json
```

At most **one** password source may be given — which one was meant is not guessed at —
and a URI carrying a password (`user:pw@host`) is refused rather than used, since
normalization strips it and the connection would end up stored with no password at all.

Deletions are carried out **before** additions, and the migration tooling last, so
deleting and re-adding the same connection in one call ends up with it added. Anything
that fails stops the run, leaving what already succeeded in place and reported, so a
script can tell how far it got. Storing a connection that is already configured updates
its password, so a provisioning script is safe to run twice.

### Migration tooling

The release configured as `MIGRATOR_VERSION` in `lib/general.py` is downloaded from
GitHub as a source archive and extracted into

```
~/.local/share/mariadb-migrator/<version>/
```

with the archive's own top-level directory stripped, so the tooling's entry point sits
at `~/.local/share/mariadb-migrator/<version>/mariadb-migrator`. The recorded file
modes are restored, so the entry point and the `scripts/*.sh` remain executable.

The base directory is `$XDG_DATA_HOME` when that is set to an absolute path, and
`~/.local/share` otherwise. This is deliberately **not** the plugin data directory: the
tooling is a standalone program that outlives any one plugin install, so it is installed
where such a program belongs rather than somewhere only this plugin would look for it.

**The release is part of the path**, which makes the directory name the one authoritative
record of what a copy is - there is no version file inside an install that could disagree
with it - and means installing a different release never extracts over the top of an
existing one. When a plugin update moves `MIGRATOR_VERSION` on, the setup offers the
new release for download and installs it beside the old one. The new release starts with
the old one's `config/migration.yaml`, copied from the newest release that has one, so the
migration does not have to be configured again. Runs started with the old release stay in
its `artifacts` directory, and the setup names it; the tools only drive the configured
release, so those runs cannot be resumed from the new one. Removing the tooling takes
every installed release.

Downloading is atomic in effect: the new copy is extracted into a dot-prefixed working
directory beside the release directories and only moved into place once it is complete,
so a download that fails part-way through leaves an installed copy exactly as it was.

### What a download installs

Downloading does three things, each reported separately so a partial install says which
step stopped:

1. **Extracts** the release into `~/.local/share/mariadb-migrator/<version>/`.
2. **Builds the virtual environment** at `<version>/.venv` and installs
   `orchestrator/requirements.txt` into it. The environment is created with the
   interpreter the shell bundles, so no system `python3` is involved; the result is an
   ordinary venv whose `bin/python3` is a real interpreter, exactly as
   `python3 -m venv` would produce. `pip` runs with `--require-virtualenv`, so a wrong
   path can never install into the shell's own site-packages. `.venv` is the name the
   tooling's own launcher looks for.
3. **Installs a wrapper** at `~/.local/bin/mariadb-migrator`, so the tooling is runnable
   by name:

   ```bash
   mariadb-migrator --help
   ```

   The wrapper `cd`s into the install directory and activates the virtual environment
   before handing over. Both are necessary: the tooling resolves `scripts/`,
   `orchestrator/` and the default `config/` paths relative to the working directory,
   and its own dependency check runs *before* it would activate `.venv` itself. Because
   it runs from the install directory, **relative arguments are relative to there** -
   `--out artifacts/plan` writes inside `<version>/artifacts/plan`.

   If `~/.local/bin` is not on your PATH the setup says so and prints the `export` line
   to add. A wrapper from an earlier release is overwritten; a file of that name that
   mcp.setup did **not** create is never touched - the setup reports it and leaves it
   alone.

**Removal takes every installed release**, not just the configured one, clearing
`~/.local/share/mariadb-migrator` outright, and takes the wrapper with it (a wrapper
pointing at a tree that is gone is worse than none). Releases accumulate there as the pin moves
on, and a release the pin has moved past would otherwise have no way of being removed
again short of deleting it by hand. The menu therefore offers **Remove** whenever
anything is installed - including a release older than the configured one - and
**Download** only when the directory is empty or absent.

The tooling runs on **Linux and macOS** only. `mcp.setup` therefore leaves the step out
of the menu on Windows rather than installing something that cannot be run there; the
plugin's own features do not depend on it. The code lives in `lib/setup_migrator.py`,
separate from the rest of the interactive setup in `lib/setup.py` (both share the prompt
primitives in `lib/setup_prompts.py`).

## Exposed MCP tools

The tools are grouped into function groups that can be loaded independently via the
`function_groups` option of `mcp.start_server` (`db`, `msm`, `rest`, `sandbox`, `migrator`,
`util`, `restd`, `sql`, `dba`; defaults to all), and the
[extension groups](#tools-of-other-shell-plugins-extension-groups) of other shell plugins:

```bash
# expose only the database tools
mariadb-shell -- mcp start-server --function-groups=db
```

Tools are named `<group>.<tool>`, such as `db.list_connections`, as the MCP
specification allows. Some gateways and model APIs accept only letters, digits,
`-` and `_` in a tool name, Arcade and OpenAI's function names among them. For
those, publish the names with another separator:

```bash
mariadb-shell -- mcp setup --toolNameSeparator=_   # db_list_connections, msm_create_project, ...
mariadb-shell -- mcp setup --toolNameSeparator=.   # back to the default
```

The tools' descriptions and error messages name the other tools by the same
names. A running server keeps its names until it is restarted, and
`mcp setup --show` reports the saved setting, which a server started with
`--toolNameSeparator` or `--gui` (see below) does not follow.

One server can use its own separator, overriding the saved one for that server
process only, for a machine that runs servers for clients that want different names:

```bash
mariadb-shell -- mcp start-server --transport=stdio --toolNameSeparator=_
```

A `--gui` server, which serves the MariaDB VS Code extension, publishes the
dotted names whatever `mcp setup` saved, unless it is given `--toolNameSeparator`.

The server also answers `initialize` with **instructions**, which clients such
as Claude Code put in the system prompt of every session. They tell the agent
to run SQL through `db.connect`, `db.execute_sql` and `db.execute_sql_script`,
not through `mariadb`, `mysql`, `mariadb-shell` or `mysqlsh` run from a shell,
and to do the same for anything else a tool covers: a client run from a shell
needs the password on its command line or in its environment, where it lands
in the process list, in logs and in the transcript the model provider sees.
What no tool covers is left to the clients. They also tell the agent never to
ask for a password, and to deploy sandboxes without passing a password so that
a deploy sets a random one of its own. For a
missing server, a server that does not authenticate has the agent ask the user
to add it with `mariadb-shell -- mcp setup`; a multi-tenant or OAuth server,
whose connections come from a sign-in or from its administrator, has the agent
ask the user to sign in with that server's account or have the administrator
add it. Only the groups being served are mentioned, under the published tool
names, and a server whose groups register no tools sends no instructions.

### Database connection tools (`db`)

Tools for working with the connections configured via `mcp.setup`. Sessions opened
with `db.connect` are cached in-process and identified by the returned UUID:

| MCP tool | Description |
| --- | --- |
| `db.list_connections` | Lists the configured connection URIs. |
| `db.connect` | Opens a configured connection (`shell.open_session()`) and returns a connection UUID. The URI need not be spelled exactly as listed (see [Which URI names which connection](#which-uri-names-which-connection)). |
| `db.list_schemas` | Lists the schemas available on a connection UUID, with their type (system or user) and comment. Optional `limit`/`offset` pages, `name_prefix` keeps names starting with a text (case ignored), and `include_system_schemas=false` lists only user schemas. |
| `db.list_objects` | Lists the objects of one type (`table`, `view`, `function`, `procedure`, `sequence`, `trigger`, `event`; defaults to `table`) in a schema, or with `object_type` `all` or a list of types those of several types in one query, each row then carrying its `type`. Optional `limit`/`offset` pages, `name_prefix` keeps names starting with a text and `object_names` only the names given (case ignored). |
| `db.get_object_details` | Describes one object in detail: columns, constraints, foreign keys in both directions, parameters, or type-specific properties. |
| `db.get_schema_columns` | Describes the tables and views of a schema in one call: their columns, primary and unique keys, and outgoing foreign keys. Pages with `limit`/`offset`, or narrows to `object_names`. |
| `db.execute_sql` | Runs a single SQL statement (with optional parameters) on a connection UUID. |
| `db.execute_sql_script` | Runs a multi-statement SQL script on a connection UUID, inline (`sql_script`) or from a file (`file_path`). Expands MSM `SOURCE '<path>'[<start>:<end>];` directives first, as schema management does, so a project's development script runs with its section files: relative paths are taken from the file's folder, or from `source_dir` for an inline script, and every included file must be within the allowed paths. A directive that cannot be expanded fails the call before any statement runs. |
| `db.close` | Closes the connection for a UUID (`session.close()`). |

### Schema management tools (`msm`)

The following tools wrap the corresponding functions of the MariaDB Schema
Management (`msm`) plugin. A server started without `--gui` serves only the
tools an agent needs to develop, release and deploy a schema with SQL and to
keep its diagrams (the others are registered `gui_only`): `create_project`,
`list_projects`, `get_project_information`, `set_development_version`,
`get_section_sql_content`, `set_section_sql_content`,
`set_schema_statements`, `edit_schema`, the diagram tools `get_schema_diagrams` and
`edit_schema_diagram`, `run_release_action`, `import_schema`, and, with the `db` group,
`deploy_schema` and `compare_schema`. The
others serve the MariaDB VS Code extension's views (project list, diagram
pictures, settings, templates, online ALTER TABLE) and are
served with `--gui` only: every tool counts against an MCP client's limit
(GitHub Copilot in VS Code takes at most 128).

`msm.set_schema_statements` takes plain SQL, one statement per item: CREATE and
DROP of tables, sequences, views, routines, triggers and events, and CREATE and
DROP of REST services, schemas, views, procedures and functions. mariadb-lsp's
`describe` (lsp-server #59) says what each statement is, and msm makes them all
as one change. It changes a table the project has to the CREATE TABLE given
(mariadb-lsp's `replace_table`, lsp-server #55), with the ALTER TABLE for the
next update script once the project has a release. A dropped column that looks
renamed refuses the call until `renames` names the rename or `dropped_columns`
confirms the drop. Without `base_hash` it works on the project as it is, making
the schema snapshot again first where the script was edited by hand.

| MCP tool | Wraps (`msm_plugin/management.py`) |
| --- | --- |
| `msm.create_project` | `create_new_project_folder` |
| `msm.get_project` | by `detail`: `get_project_information` (`project`), `list_projects` (`projects`), `get_sql_content_from_section` (`section`) |
| `msm.run_release_action` | by `action`: `set_development_version` (`set_version`), `prepare_release` (`prepare`), `generate_deployment_script` (`generate_script`); answers the `version` and the `files` written |
| `msm.import_schema` | by `source`: `lib/modeling.create_project_from_live_schema` (`live`, as a task), `lib/reference_editing.import_schema_reference` (`reference`: another schema's tables, sequences and views stored in a project's `development/references/<schema>.sql`), `import_workbench_model` (`workbench`, `msm_plugin/modeling.py`). With `dry_run`, `live` and `reference` list the schema's objects instead (`lib/live_schema.list_schema_objects`). `live` and `reference` need the db group |
| `msm.set_section_sql_content` | `set_section_sql_content` |
| `msm.split_sections` | `split_sections` |
| `msm.deploy_schema` | `deploy_schema` |
| `msm.online_alter_table` | `online_alter_table` (as a task; with the db group) |
| `msm.get_object_templates` | `get_object_templates` (`msm_plugin/modeling.py`) |
| `msm.get_object_script` | `get_object_script` (`msm_plugin/modeling.py`, `lib/object_scripts.py`): the script a new object on a server is started from, with the cursor's place |
| `msm.get_object_script_templates` | `get_object_script_templates` (`msm_plugin/modeling.py`) |
| `msm.set_schema_statements` | `set_schema_statements` (`msm_plugin/modeling.py`) |
| `msm.dump_rest_sdk` | `dump_rest_sdk` (`msm_plugin/modeling.py`) |
| `msm.compare_schema` | `lib/live_compare.compare_schema`: two versions of a schema compared (a server's, its deployed catalog, a project's development snapshot or a release), all objects or some (with the db group) |
| `msm.get_online_alter_defaults` | `get_online_alter_defaults` |
| `msm.get_online_alter_settings` | `get_online_alter_settings` |
| `msm.set_project_settings` | `set_project_settings` |
| `msm.rename_schema` | `lib/renaming.rename_schema` (dry_run; refusal reasons) |
| `msm.list_extensions` | `list_extensions` (`msm_plugin/extension_functions.py`): the MSM extensions of installed shell plugins, with their parameters and last run in the project |
| `msm.run_extension` | `run_extension` (`msm_plugin/extension_functions.py`): runs one on a project, with its `objects`, `object` or `diagram` (the diagram and the figures selected); the answer names the diagrams it changed |
| `msm.add_project` | `add_project` |
| `msm.update_project` | `update_project` |
| `msm.remove_project` | `remove_project` |
| `msm.get_schema_diagrams` | `list_schema_diagrams`, or `get_schema_diagrams` with `diagram` / `all_rows` (`msm_plugin/modeling.py`) |
| `msm.get_schema_diagram_image` | `get_schema_diagram_image` (`msm_plugin/modeling.py`) |
| `msm.update_schema_definition` | `update_schema_definition` (`msm_plugin/modeling.py`) |
| `msm.edit_schema` | `edit_schema` (`msm_plugin/modeling.py`) |
| `msm.edit_schema_diagram` | `edit_schema_diagram` (`msm_plugin/modeling.py`), by `action`: `lib.modeling`'s `create_diagram`, `layout_diagram`, `set_diagram`, `edit_diagram`, `rename_diagram`, `remove_diagram` |

The diagram tools work on a project's schema snapshot in format `msm-schema/1`,
made from the script's CREATE statements by the MariaDB SQL language server's
binary `mariadb-lsp` (the one the `sql` tools use) and kept in
`development/schema_definition.json`, and on MSM Section 160 of the development
script, the `msm_metadata` VIEW: one `msm-diagram/1` row per EER diagram,
after the snapshot's catalog (`msm-catalog/1`, the objects without their
positions, files and notes), which is what a deployed server holds. The tools
answer with the snapshot's row first, as before. `msm.update_schema_definition`
and the action `prepare` of `msm.run_release_action` run the binary; a release fails without it, or when a
statement of the script cannot be read. Every
file a SOURCE directive of the script includes must be within the allowed paths.
`msm.edit_schema_diagram`'s `create` and `layout` actions lay tables out in layers,
a table a foreign key refers to above the tables referring to it; views (a figure
each) and routines (listed on one routine group figure) go below the tables, without
connections. Tables, views and sequences of the schemas the project references
(`schemaDependencies`) are shown when named in `referenced` (`{schema: [names]}`),
and foreign keys into and between them get connections. Notes and images stay where
they are. Both make the snapshot again
first when the script changed since it was made. Its `edit` action moves, sizes and
removes figures, adds notes, manages layers and sets connections by a list of edits,
all or nothing, in page coordinates. Every diagram has a `hash` (in
`msm.get_schema_diagrams` and in each answer), which `set` and `edit` take back as
`base_hash`: a change made against another version is refused, so an agent's server
and the VS Code extension's can edit one project. Every change to a project holds the
project's write lock, and files are replaced whole.
`msm.split_sections` moves the statements of Sections 140, 150 and 170 into
breakout files under `development/sections/` by object kind (tables, table additions,
inserts; procedures and functions, views, triggers, events; roles), which the
sections then include; it finds the statements with the same binary.
`msm.import_schema` with the source `workbench` creates a project from a MySQL Workbench model (`.mwb`):
the CREATE statements of a schema of the model (sections 140, 150 and 170, in breakout
files under `development/sections/` where a section is large), its snapshot and its EER
diagrams with their table, view, routine group, note and image figures (a picture is
embedded as a data URL, up to 512 KB each and 4 MB per diagram). Scripts attached to
the model are listed, not imported. `msm.get_schema_diagrams` leaves the pictures out
(`image_size` says their length; `msm.get_schema_diagram_image` returns one by its
figure's id), and the `set` action keeps the stored one for a figure sent
without it. `msm.edit_schema` changes tables, columns, indexes and foreign keys in the
SQL (the CREATE statements stay the source of truth) through `mariadb-lsp edit`:
diagrams follow renamed objects, the snapshot is made again, and once the project has
a release the statements that take a deployed schema along are kept in
`development/<schema>_update_next.sql` for the next release's update script.
`msm.set_schema_statements` does the same for tables, sequences, views, routines,
triggers and events, and changes the REST definition, MSM Section 180: SQL in (CREATE and
DROP statements, schema and REST mixed in one call), msm decides the place and the form,
and a client never edits a section's text itself (`msm.edit_schema` stays for structured
edits such as renames and column changes).
`msm.dump_rest_sdk` writes the REST client SDK of a service Section 180 defines, the files
`rest.dump_sdk_service_files` writes for one on a server, with no server: msm builds the SDK
data from mariadb-lsp's outline and the project's schema.

Because the server is only started from a non-interactive shell, the wrapped `msm`
functions run in non-interactive mode and return their results directly instead of
prompting for input.

`msm.deploy_schema` deploys onto a connection opened with `db.connect`, so it is only
registered when the `db` function group is served as well. All other `msm` tools work
on a schema project on disk and are always available. After a deployment it compares
the schema on the server with the release it deployed (`verify`, default true; a report
only, the deployment stands) and answers `{result, verification}`: `result` is the
message, `verification` is `{status: verified | differs | failed, version, objects,
uncertain, reason}`, left out when nothing was deployed or `verify` is false.
`msm.compare_schema` with the release's version as `expected` lists the differences.
Before an upgrade, `check_drift` (default: the project's `checkDrift`, else false)
checks that the schema on the server is still what the release it is on deployed and
that this release's file was not changed since. A deployment that verified clean left a
fingerprint in the `msm_metadata` VIEW (a hash per object and of the release file): a side
that still hashes the same needs no comparison. Drift, or a check that cannot run (it
needs `mariadb-lsp` where a comparison is needed), refuses the upgrade before anything
runs; otherwise the answer carries `driftCheck: {status: clean, version, against: deployed
| release, method: fingerprint | comparison, uncertain}`.

The last four manage the **project list**: the schema projects the user works with,
kept in `projects.json` in the msm plugin's data directory so that a client such as
the MariaDB VS Code extension can show them without searching the disk. A project
is listed by its folder's absolute path, filed in a folder of the list (`/Shop`,
`/Shop/Production`; `/` is the top level) and shown with an optional caption and one
of the six colors a stored connection can have (red, orange, yellow, green, blue,
purple). `msm.create_project` adds the project it creates, filed and shown as its
`folder`, `caption` and `color` arguments say; `msm.add_project` adds an
existing one (and updates the details of one already listed); `msm.update_project`
moves, captions or colors it, each argument left out keeping what is there and `""`
clearing it (both take the same `folder`, `caption` and `color`, and every project
tool names the project `schema_project_path`); `msm.remove_project` takes it off the list and leaves the folder alone.
A project whose folder was moved or deleted stays listed with `exists` false, so it
can be shown as missing and removed; the listing also gives each project's
`development_version`. Adding a project goes through the allowed paths
like every other path.

Each listed project also says whether LLMs may work on it (`mcp_access`). A server
started without `--gui` - the one agents talk to - leaves the projects that say no
out of `msm.get_project`'s list and refuses every path in or below them, in every tool
group and whatever the allowed paths say; links are resolved first, and case is
folded where the file system ignores it, so neither a link into such a project nor
`SHOP.msm.project` for a listed `shop.msm.project` gets around it. Only the `--gui` server of the VS Code
extension offers the `mcp_access` argument of `msm.create_project`,
`msm.import_schema`, `msm.add_project` and `msm.update_project`, so an agent can
never grant itself access. A project added through the extension starts without
access, one an agent adds or creates with it, and an entry written before the
setting existed has it. In [multi-tenant mode](#multi-tenant-mode) every user has a
list of their own (`projects/<mcp_user_id>.json`), deleted with the user.

### REST service tools (`rest`)

The MariaDB REST Service itself is managed with REST SQL (`CREATE REST SERVICE ...`,
`SHOW REST SERVICES`, `SHOW CREATE REST SERVICE ... FORMAT=JSON`), which the shell's
built-in `mrs` module handles: send it through `db.execute_sql` like any other
statement. The `rest` tools wrap the functions of the `rest` plugin that work with the
client's files, which REST SQL cannot:

| MCP tool | Wraps (`rest_plugin`) |
| --- | --- |
| `rest.dump_service` | By its `kind`: `script` (the default) writes one service's REST SQL script (`rest.dump.service`), `project` an MRS project of services and database schemas, a folder or a zip file (`rest.dump.serviceProject`) |
| `rest.load_service` | The same two, loaded: `rest.load.service`, `rest.load.serviceProject` |
| `rest.load_content_set` | `rest.load.contentSet` |
| `rest.dump_sdk_service_files` | `rest.dump.sdkServiceFiles` |

An argument that the `kind` does not take is refused by name. Dump and load answer a
`message` and the `path`.

Only a `--gui` server serves these, for the views and commands of the VS Code extension:

| MCP tool | Wraps (`rest_plugin`) |
| --- | --- |
| `rest.version` | `rest.version` |
| `rest.get_sdk_base_classes` | `rest.get.sdkBaseClasses` |
| `rest.get_sdk_options` | `rest.get.sdkOptions` |
| `rest.get_folder_mrs_script_language` | `rest.get.folderMrsScriptLanguage` |
| `rest.get_folder_mrs_script_definitions` | `rest.get.folderMrsScriptDefinitions` |
| `rest.get_file_mrs_script_definitions` | `rest.get.fileMrsScriptDefinitions` |
| `rest.get_sdk_service_classes` | `rest.get.sdkServiceClasses` |
| `rest.get_runtime_management_code` | `rest.get.runtimeManagementCode` |
| `rest.dump_audit_log` | `rest.dump.auditLog` |

The four agent tools and the last three of these work on a REST service through a
connection opened with `db.connect`, so they are only registered when the `db` group
is served as well. Every file and directory they take is checked against the allowed
paths. A multi-tenant server does not serve the `rest` group.

`rest.load_content_set` with `open_api_ui` uploads the REST service's OpenAPI UI
instead of a directory: Swagger UI, which `rest_plugin` downloads from github.com
(pinned, checked by SHA-256) and patches to show the service's
`/open-api-catalog/` and to sign in with the REST Daemon. It takes no directory, nor
`ignore_list` or `load_scripts`, and the content set's path defaults to `/openApiUi`.
The downloads are kept in the plugin's data folder, so they are made once, and before
the connection is locked.

`requires_auth` sets whether the content set and each of its files require
authentication: a file has an `AUTHENTICATION` setting of its own, which the set's does
not change, and the REST Daemon asks for a sign-in where either says so. Left out, the
server's default applies, which requires it - except for the OpenAPI UI, which is
public by default, since signing in is its own Authorize button.

### Sandbox tools (`sandbox`)

Tools for deploying and managing local MariaDB/MySQL sandbox instances, wrapping the
shell's `sandbox` global object. Sandbox instances are only meant for local testing.

> Note: A `mariadbd` server binary needs to be in the PATH, **or** the deploy has to
> name a `server_version` the plugin can download (see
> [Deploying a specific server version](#deploying-a-specific-server-version)).

| MCP tool | Does |
| --- | --- |
| `sandbox.get_info` | Reads one `detail`: `instances` (the default: port, version and status of each, or of the one on `port`), `instance` (the one on `port`, with its vendor too) or `available_versions` (`lib/sandbox_servers.py`, over the dba plugin's `server_packages`). The answer is an object holding it under the detail's name. |
| `sandbox.run_action` | Runs an `action` on the instance on `port`: `deploy`, `start`, `stop`, `kill` or `delete`, each the shell's `sandbox` function of that name. It answers a `message` and a `restd` list. |

An argument that the detail or action does not take is refused by name. Both take a
`sandbox_dir`, which has to lie within the allowed paths, as have the executables named.

A deploy registers the instance as a connection, `mariadb://root@127.0.0.1:<port>`,
that `db.connect` opens, with the root password in the secret store. Its description tells an agent to
leave `password` out: the deploy then generates a random root password (24 letters
and digits), stores it with the connection and never returns it, so it appears in no tool
call, reply or log. A password is passed only when the user asks for a particular one. An
empty string is accepted and gives root no password - which, with the default
`allow_root_from` of `%`, opens root to any host that can reach the port - so the
description tells the agent to pass one only when the user asks for it. `stop` uses the stored password where the
shutdown needs it (on Windows), so it does not have to be passed again.

A sandbox can have a MariaDB REST Daemon (see [REST Daemon tools](#rest-daemon-tools-rest)).
It follows the sandbox: `start` starts it after the server, `stop` and
`kill` stop it first, and `delete` stops it before the sandbox's folder,
which holds it, is deleted. Every action answers with a `message` and a `restd` list,
one entry per daemon with its `directory`, `port`, `url`, `log_path` and an `error` where
it failed; a daemon that fails does not fail the sandbox's call.

#### Deploying a specific server version

A deploy normally runs whatever `mariadbd` is on the PATH, which is one version
per machine. Its `server_version` option asks for a particular one instead, as precisely
or as loosely as you like:

| `server_version` | Means |
| --- | --- |
| `11.8.9` | that exact release |
| `11.8` | the latest patch release of the 11.8 series |
| `11` | the latest release of MariaDB 11, whichever series that is |

Each level left off is satisfied by the newest release below it. A leading `v` is
accepted, so a version copied off a release page works as it stands.

The series on offer are MariaDB's supported ones from 11.4 on: every Long Term Support
series not past its end of life, and the current GA rolling release. Beside them comes
the Preview or RC of MariaDB's next release. It is taken when asked for as its series
(`13.2`) or its exact release (`13.2.1`), but a bare major (`13`) passes over it while
that major has anything else, and a new topology never defaults to it.

`sandbox.get_info` with the detail `available_versions` says which versions are on offer - one per series by
default, or everything below a `series` argument, which takes the same `major.minor` or
bare `major` shapes. Its answer also gives, under `maturity`, MariaDB's word for those of
them that are not GA: `{"13.2.1": "RC"}`.

Three places are searched, in this order:

1. **The PATH.** A machine whose server satisfies the request deploys with it and
   downloads nothing. The PATH is the one place not held to "newest": a machine with
   11.8.9 installed does not fetch 11.8.10 because a client asked for `11`.
2. **`~/.local/share/mariadb-sandbox-server/<version>/`** (on Windows,
   `%LOCALAPPDATA%\Programs\mariadb-sandbox-server\<version>\`) - a version an earlier
   deploy downloaded. One directory per version, named after it, so versions sit side by
   side and nothing has to be uninstalled to try another.
3. **The published packages.** The version is downloaded and installed into 2., which
   takes a few hundred megabytes and a while; the deploy then continues on it.

Which of the three it was is reported in the message the deploy answers with, because
"deployed" after two seconds and after two minutes deserve different explanations.

What can be downloaded is a static index shipped with the dba plugin
(`dba_plugin/dba_core/lib/sandbox_server_versions.json`, read by its
`lib/server_packages.py`, which also does the download and the install, and which the
topology manager reads for the Linux packages of its nodes), not something fetched at
run time: what a given
plugin version can install is then reproducible and reviewable in a diff, and looking a
version up costs no network at all. The index is regenerated by the version bump
(`tools/update_version`), before the shell release the plugins go out with is published:
it takes the series from MariaDB's release API (mariadb.org), marks the Preview or RC one
with its maturity (`"maturity": "RC"`), hashes the Sandbox Server builds and points each package at
the release that carries it. A package whose checksum has not changed since the last release keeps pointing at the
release that already has it, so unchanged packages are not published again; only new or
changed packages go into the new release. **Every package's SHA-256 is pinned in that index
and checked before anything is installed** - this ends in running a downloaded
executable as a database server - and a download that does not match is discarded
without installing anything. The install is atomic in effect, staged beside the target
and moved into place only once complete, so a failed download leaves an already
installed version exactly as it was. On macOS the extended attributes of the finished
installation are cleared with `xattr -cr`, without which Gatekeeper refuses to run a
binary that arrived over the network.

`server_version` and `mariadbd_path` cannot be combined: both say which server to run.
Without the dba plugin installed, `server_version` is refused with that reason, and a
deploy without it runs the server on the PATH as before.

One thing to know about the lifecycle of an instance deployed on a downloaded server,
which the deploy's message spells out:

- **The action `start` takes no `server_version`.** Pass that server's `mariadbd_path`,
  which the deploy's message names, to start the instance again.

Verified on Windows 11 ARM64 against shell 26.9.1.

### Dump, load and copy tools (`util`)

Tools wrapping the shell's dump, load, copy, export and import utilities. Each of them
runs for minutes or hours, so the tools start it as a background **task** and return
its `task_id` at once; the client follows the task with the [task tools](#background-tasks-task).

| MCP tool | Wraps |
| --- | --- |
| `util.dump` | `util.dump_instance`, `util.dump_schemas` or `util.dump_tables`, by its `scope`: `instance`, `schemas` or `tables` |
| `util.copy` | `util.copy_instance`, `util.copy_schemas` or `util.copy_tables`, the same way |
| `util.export_table` | `util.export_table` |
| `util.load_dump` | `util.load_dump` |
| `util.import_table` | `util.import_table` |
| `util.inspect_dump` | reads the dump's metadata (no shell utility) |

- **The `scope` is required** and has no default, so that leaving it out never means the
  whole server. `schemas` needs the argument `schemas`, `tables` needs `schema` and
  `tables`; an argument the scope does not take is refused by name.
- **A task runs in a MariaDB Shell process of its own**, `mariadb-shell --json=raw
  --uri=<uri> -- util <command> ...`, connected with the URI and password of the
  connection a client got from `db.connect` (for a copy, the target is a second
  `db.connect` connection). The passwords go to the process's stdin, never on its
  command line. So the task never holds the connection, and a utility that crashes
  takes only its own process down: the task reports it, and **a load is resumed**
  where it stopped, up to 3 times, from the dump's progress file. Any other
  utility that crashes fails, because starting it again would not continue its
  work. A crash is a process ended by a signal (on Windows, by an exception); a
  shell that ends itself with an error code fails the task with that error, even
  one it printed only on stderr, and is not started again. The process ends with
  the server, however the server ends.
- **Data files are loaded with `util.import_table`**: CSV, TSV, JSON lines and any
  other format `LOAD DATA` reads (`dialect` and the `fields*`/`lines*` options), from
  local files or object storage, into an existing table over parallel connections.
  The tool description tells the agent to use it instead of `LOAD DATA` through
  `db.execute_sql`, `mariadb-import` or generated `INSERT`s, and `util.export_table`
  instead of `SELECT ... INTO OUTFILE`; the server instructions repeat the rule.
  `util.load_dump` takes only dumps `util.dump` made.
- **Options** are the utility's own, with their camelCase names, in `options`, such as
  `{"threads": 8, "users": false}`. `session`, `progressCallback` and `showProgress`
  are refused. A value the shell's command line cannot pass on unchanged is refused
  too: a string with `\,`, `\"`, `\'` or `\=` in it, or a name or path such as
  `2024`, `true` or `-x` where the command line takes it without a name. An
  option name must be letters, digits, `_` and `-`. `outputUrl`, in any spelling, is
  refused for `util.dump`, which takes it as `output_url`.
  A copy takes no option that is a connection attribute (`host`, `port`, `user`,
  `password`, `socket`, `ssl-*`,
  `ssh-*` and the others, in any spelling): the target is the connection named by
  `target_connection_id`, and the options cannot change it.
- **A dump as a single file:** an `output_url` ending in `.mariadb.dump.zip` makes
  `util.dump` write the dump to a folder next to it (`<name>.mariadb.dump.tmp`),
  then pack it into the zip, stored without compressing it again (the data files
  are zstd already), and remove the folder. `util.load_dump` takes such a zip as
  its `url`:
  - The zip is extracted to `<name>.mariadb.dump.extracted` next to it **while
    it loads**: first the metadata, then the data in turns across the tables,
    and `@.done.json` last.
  - **At most `extraction_budget_mb` of data that is not loaded yet is on disk
    at once.** The default is 1024, or twice the load's threads times the
    largest chunk if that is more. A data file is emptied as soon as the load's
    progress file says it was loaded, so a load needs the zip plus that budget
    on disk, not twice the dump.
  - **The data of tables the load's filters leave out is never extracted**
    (`includeSchemas`, `excludeSchemas`, `includeTables`, `excludeTables`,
    `loadData: false`).
  - **A failed load keeps the folder**, and loading the zip again resumes there.
    `resetProgress: true` starts over.
  - The zip must be a local file, as a ZIP made by `util.dump` or one with
    the dump's files at its top. `progressFile: ""` and `waitDumpTimeout` are
    refused for a zip.
- **`util.inspect_dump`** tells what a dump holds without loading it, the same for a
  dump's folder and its `.mariadb.dump.zip`, also while it is still being written:
  - its kind (`dumpInstance`, `dumpSchemas` or `dumpTables`, from `origin` in `@.json`);
  - whether it is complete, its source server, begin and end, and its options;
  - whether it includes users;
  - its schemas, with their tables and views (the first 100 names of each, and
    their counts) and the counts of routines and events.

  Rows and data sizes are exact for a complete dump (`@.done.json`) and estimates
  otherwise. It runs at once, not as a task.
- **`task.cancel`** interrupts the utility as Ctrl+C would, and ends its process
  if it has not stopped 30 seconds later. A load that is stopped can be resumed by
  loading the same dump again.
- **Limits:** a client may run 4 util tasks at once.
- Local paths are checked against the allowed paths: a path with no scheme, a
  `file://` URL (as the shell reads it, scheme in any case), and the local files
  named by `progressFile`, `ociConfigFile`, `s3ConfigFile`, `s3CredentialsFile` and
  `azureConfigFile`. A remote URL (`https://` and the like), or a prefix in object
  storage (`s3BucketName`, `osBucketName`, `azureContainerName`, with a non-empty
  name), is left to the utility.
- The tools are registered only when the `db` group is served as well, and never in
  multi-tenant mode.

### REST Daemon tools (`restd`)

Tools for the MariaDB REST Daemon, `mariadb-restd`, which serves the REST services
defined in a server's REST metadata. `restd.run_action` sets one up for a server and
starts it; it keeps running when the MCP server ends.

| MCP tool | Does |
| --- | --- |
| `restd.get_status` | Reads one `detail`: `deployments` (the default), those running and stopped, or `certificate`, whether the system trusts the daemons' HTTPS certificate. The answer is an object holding it under the detail's name. |
| `restd.run_action` | Runs an `action`: see below. It answers a `message`, the `deployment` and the `certificate`, null where the action is not about one. |

| Action | Does |
| --- | --- |
| `configure` | Sets up and starts a daemon for a connection opened with `db.connect` |
| `start`, `stop` | Starts or stops a deployment's daemon |
| `delete` | Stops a daemon, drops the server account it was given and deletes its deployment |
| `trust_certificate` | Has the system trust the daemons' certificate, once for every daemon |

Every REST Daemon on the machine serves one HTTPS certificate for `localhost`
(`127.0.0.1` and `::1` too), signed by a local certificate authority. The first
setup makes both, in `~/.mariadb-restd/web-certs`
(`%APPDATA%\MariaDB\mariadb-restd\web-certs` on Windows), and every setup after it
uses them. The action `trust_certificate` adds the authority to the user's own store: the
login keychain on macOS and the user's Root store on Windows, where the system asks
the user to confirm, and the NSS database Chromium-based browsers read on Linux. An
agent is asked first, through MCP elicitation.

On a server several users share, the daemons can run behind a TLS proxy instead, such
as nginx with a certificate of the server's: its key stays out of the users' reach, and
browsers anywhere trust it. `MARIADB_RESTD_PROXY_HOST` turns this on, set in the
environment or, for every user of the server, in `/etc/mariadb-restd/proxy.conf` (a
`NAME=value` line each, written by the server's administrator). The file is read when
the environment names no host; an MCP server is not always started with the user's
environment (the MCP SDK's stdio client passes on only `HOME`, `LOGNAME`, `PATH`, `SHELL`,
`TERM` and `USER`).

| Variable | Means |
| --- | --- |
| `MARIADB_RESTD_PROXY_HOST` | The host name the proxy serves the daemons under |
| `MARIADB_RESTD_PROXY_PORTS` | The public ports it serves, `<first>-<last>` or one port; `8443-8462` when not set |
| `MARIADB_RESTD_PROXY_PORT_OFFSET` | How far above its public port a daemon listens; `10000` when not set |

A new daemon then listens on `127.0.0.1` only, without TLS, on the first of the public
ports whose daemon port is free, plus the offset: public port 8443 is daemon port 18443.
The proxy passes each public port on to its daemon port. The `port` of `configure`
is a public port, a deployment's `url` is `https://<proxy host>:<public port>`, and its
`public_port` says which; no certificate is made, and `restd.get_status` reports it
trusted. A daemon set up before keeps serving HTTPS itself, at its own address. MRS's
links are relative, so a response says the same behind the proxy.

**Serve the daemons under a host of their own, outside the cookie domain of anything
else on the server** - a sibling name such as `rest-ide.example.com` beside
`ide.example.com`, or a separate domain; never the site's own name or a name below it.
Nothing ties a daemon port to a user: any user of the server can listen on a port whose
daemon is stopped, and the proxy then serves that user's content under the host's name
and certificate. Under the site's own name, browsers would send that content the site's
cookies, a login session included, and it could pose as the site's login page.

The action `configure`, in this order:

1. Connects with the password given, or the connection's stored one.
2. Picks the REST metadata schema: the one named, else the one the server has. A server
   with several needs one named; a server with none gets `mariadb_rest_service`, created
   with `CONFIGURE REST METADATA`.
3. Finds `mariadb-restd` on the PATH or among the releases its install
   script unpacked into `~/.local/share/mariadb-restd/<version>`
   (`%LOCALAPPDATA%\Programs\mariadb-restd\<version>` on Windows), passing over one
   older than the lowest version wanted: `restd_version` (the VS Code extension always
   passes the version it needs), else `MARIADB_RESTD_VERSION`, else 26.12.1 (raised to the
   newest rest-daemon release with each plugin release; the MariaDB AI plugins set
   `MARIADB_RESTD_VERSION` for agents, beside `MARIADB_SHELL_VERSION`). When there
   is none new enough, it runs the install script from the rest-daemon repository -
   without asking in GUI mode, after asking through MCP elicitation otherwise. The
   MariaDB Shell is installed the same two ways:
   - with `restd_version`, exactly that release (`MARIADB_RESTD_TAG=v<version>`), with the
     install script at that release's tag, as the extension installs the shell;
   - without it, as the shell's launchers do: with the install script on `main`, the
     newest stable release, and a
     prerelease only when there is no stable one. `MARIADB_RESTD_PRERELEASE=1` goes
     straight for a prerelease, and `MARIADB_RESTD_PRERELEASE=0` never takes one.
     `MARIADB_RESTD_TAG` in the environment pins it instead, as the Hermes plugins' launchers
     pin the shell: that release, with the install script at its tag, checked against
     `MARIADB_RESTD_SHA256SUMS` when that names a copy of its checksums.

     Installs take turns as the launchers' do: on macOS and Linux a lock folder in the
     install folder, `.mcp-plugin.lock`, and the install script's own `.install.lock`
     are waited for, up to `MARIADB_RESTD_LOCK_WAIT` seconds (180), and a mariadb-restd
     another install put in place meanwhile is used without installing again. Afterwards
     the version decides, not the install's outcome: one new enough is used, even when
     the install failed (another one finished); failing that, an older one is used, and
     the result's `install_warning` says why. Only when there is none at all does the
     setup fail.
   The result's `install_output` is the log of the search and the install, as the VS Code
   extension logs the shell's: what was looked at and why it was passed over, then the
   script's URL, the command it ran with, every line it printed but curl's progress
   bars, and its exit code and duration. A failed install's error starts with the
   reason the script gave, and then carries the same log.
4. Checks that the account can do the setup: `CREATE USER` with the `GRANT OPTION`,
   `SELECT`, `INSERT` and `UPDATE` on the metadata schema, and its roles
   `WITH ADMIN OPTION`.
5. Runs `mariadb-restd --setup`, which registers the daemon, creates a server account of
   its own and writes the deployment. The admin password goes to the setup's stdin.
6. Starts the daemon and waits for it to listen.

A sandbox's deployment is in `<sandbox>/mariadb-restd`. Any other server's deployment
is in `~/.mariadb-restd/<host>_<port>` (`%APPDATA%\MariaDB\mariadb-restd` on Windows).
A server reached through a socket gets the folder of `localhost` and the port it listens
on, the one a TCP connection to it gets too; a server that listens on no port gets
`socket_<file name>_<hash of its path>`.
A daemon serves one metadata schema: for any other than `mariadb_rest_service`, the
folder name ends in `_<schema>`, so each of a server's metadata schemas can have a
daemon of its own.
Either daemon listens on the first free port from 8443 up, a stopped deployment's port
counting as taken (behind a TLS proxy, see above). The daemon logs to `log/mariadb-restd.log` in its deployment.

The action `configure` is refused where the `db` group is not served as well. The
group is never served in multi-tenant mode.

### Migrator tools (`migrator`)

| MCP tool | Purpose |
| -------- | ------- |
| `migrator.set_config` | Writes the tooling's `config/migration.yaml`. |
| `migrator.plan` | Generates a migration plan; executes nothing. |
| `migrator.run` | Executes the migration steps. |
| `migrator.resume` | Resumes a failed run from its `state.json`. |

These are registered **only where the migration tooling is installed** (see
[Migration tooling](#migration-tooling)). On a server that never ran the download step
the group registers nothing rather than advertising tools whose every call would fail,
so installing the tooling takes effect on the next server start.

Three things are deliberately not in the client's hands:

- **Which servers can be reached at all.** A configuration may only name accounts that
  are among the connections `mcp.setup` configured. `migrator.set_config` composes the
  connection URI from the configuration's own fields - `SRC_ADMIN_USER` at
  `SRC_HOST`:`SRC_PORT`, `TGT_ADMIN_USER` at `TGT_HOST`:`TGT_PORT`, `REPL_USER` on the
  source - and **refuses to write the file at all** if any of them is not a configured
  connection. A client therefore cannot point a migration at a server it was never
  given, not even to have the attempt fail later. A side that names a host must also
  name the account to reach it by, since otherwise there would be nothing to check
  against. The check is applied to the *merged* result, so two individually harmless
  `merge` calls cannot add up to a forbidden connection; and it runs **again before
  every migration**, so removing a connection with `mcp.setup` stops the runs already
  configured against it.
- **Passwords.** `migrator.set_config` refuses `SRC_PASS`, `SRC_ADMIN_PASS`, `TGT_PASS`,
  `TGT_ADMIN_PASS` and `REPL_PASS`, so no password is ever written to disk by this
  plugin. Each is read from the shell's secret store when a migration runs, under the
  matching configured connection. The result reports which connection answered, never
  the secret.
- **The working directory.** Every run happens in the install directory, so `out` must be
  relative to it; an absolute path is refused.

Each run returns its exit code, the tail of the orchestrator's output, the artifacts
directory and that run's `report.json` when it wrote one. Every invocation is given a
closed stdin: the orchestrator prompts for anything missing from the configuration - and
`plan` has no `--non-interactive` flag at all - so without that an incomplete
configuration would hang a tool call instead of reporting what was absent.

A migration can outlast any client's patience. `timeout` defaults to an hour, and
because the artifacts directory comes back either way, a run that outlives its timeout
can still be followed from its own files and picked up with `migrator.resume`.

### SQL tools (`sql`)

| MCP tool | Purpose |
| -------- | ------- |
| `sql.check` | Checks the syntax of SQL with MariaDB's grammar: whether it is valid, and each error with its line, column, message and what the grammar expected there. |
| `sql.outline` | Lists the schema objects SQL defines (schemas, tables with their columns, indexes, keys and checks, views, routines, triggers, events, sequences, REST Service objects), folding its CREATE, ALTER, DROP, RENAME and USE statements in order. |
| `sql.format` | Lays SQL out readably: clauses on lines of their own, keywords in one case, lines kept within a width. |

They work on SQL text alone - nothing is executed and no connection is needed - by running
`mariadb-lsp`, the binary of the MariaDB SQL language server
([mariadb-corporation/lsp-server](https://github.com/mariadb-corporation/lsp-server)), on
SQL passed inline (`sql`) or named by `file_path`. Positions are counted from 1, in
characters, as an editor shows them.

They are registered **only where `mariadb-lsp` is found**: the one
`mariadb-shell -- mcp setup --lspPath=PATH` names (the binary or its folder; `--lspPath=""`
clears it), else the one next to the running `mariadb-shell`, which MariaDB Shell's packages
install, else the first on the `PATH`, else `~/.local/bin/mariadb-lsp` - where the VS Code
extension looks. A binary of that name has to answer `--version` with
`mariadb-lsp <version>`. Installing one takes effect on the next server start.

MSM `SOURCE '<path>'[<start>:<end>];` directives are followed, as schema management
expands them: a relative path is taken from the file's folder, or from `source_dir` for
inline SQL. They are expanded by the MCP server, with the same code and the same checks
as `db.execute_sql_script` - every included file must be within the caller's allowed
paths - and the binary is given the expanded text and reads no file itself
(`--no-source`). A position in an included part names that file, with its line and
column in it, so `sql.check` reports an error in a section where it is.

### Background tasks (`task`)

The tools that start a background task - the `util` tools, `dba.run_action`,
`dba.change_vendor_object`, `msm.online_alter_table`,
`msm.import_schema` (its source `live`), and the task tools of
[extension groups](#tools-of-other-shell-plugins-extension-groups) - return its
`task_id` at once. Three tools follow the tasks, whichever group started them. They are
served whenever one of those tools is, not as a group of their own: so not to an agent
that only has the `dba` tools that read.

| MCP tool | Description |
| --- | --- |
| `task.get(task_id, since, wait_ms)` | The state of one task. |
| `task.list(task_type)` | The client's tasks, oldest first, without their messages; `task_type` narrows them to `util`, `dba` or `msm`. |
| `task.cancel(task_id)` | Stops a running task. |

- **`task.get`** returns:
  - the status: `pending`, `running`, `completed`, `failed` or `cancelled`;
  - the `task_type` (`util`, `dba`), `kind` (such as `dump_schemas` or `create_object`)
    and `title`, plus what the type adds: a util task's `connection_id`, a dba task's
    `vendor`, `project` and `object_type`, an msm task's `connection_id`, `schema` and
    `table`;
  - the stages with their state, and the current stage's `progress`: `current`,
    `total`, `percent`, and `throughput`, `eta_seconds` and `items` where the stage
    measures them;
  - the messages after `since`, with `next_since` for the next call;
  - once it ended, the `result` or the `error`.

  With `wait_ms` (up to 30000) it waits for a change before answering, so a client
  can follow a task without polling quickly.
- **The tasks are the shell's** (`mysqlsh.task_manager`, shipped with the shell), shared
  with every plugin that starts one; `lib/tasks.py` makes them the client's. A task
  belongs to the client that started it, as a connection does: another client is told
  it does not exist. Finished tasks are kept for an hour, 100 at most, and a server
  restart forgets every task.

### Cloud deployment tools (`dba`)

| MCP tool | Purpose |
| -------- | ------- |
| `dba.get_topology`, `dba.edit_topology`, `dba.get_deployment` | Read and change a topology project file, and read a deployment of it: its status, plan, resources, history and logs. |
| `dba.run_action` | Starts a task with an action on a deployment (`deploy`, `delete`, `restart`, `upgrade`, `backup` and others) or on the package repository. |
| `dba.get_vendor_info` | Reads one `detail`: `vendors` (the default; with the projects an API key is stored for), `object_types`, `offers` (sizes with prices, locations, images, versions), `settings` (what to create objects of a type with), `objects` (those deployed, filtered by tags and project) or `status` (of one object). |
| `dba.change_vendor_object` | Starts a task with an `action`: `create`, `update` (`--gui` only) or `delete`; it ends once the object is ready to use, or gone. With `dry_run`, `create` and `update` only check the settings against what the vendor offers. |
| `dba.set_api_key` | `--gui` only. Stores a vendor's API key. |

They wrap the [dba plugin](../dba_plugin/dba_core/README.md) and are registered **only where it is
installed**; the vendors are its vendor plugins (Hetzner, UpCloud, MariaDB Cloud, Proxmox VE).

An agent - a server started without `--gui` - can neither store a key nor update an
object, only check the settings to update one with. It creates and deletes only pay-per-use
objects at their smallest, unless the user ran
`mcp setup --allowDbaBilledObjects=true`, and its delete of a deployment is always put to
the user. It works
with the API keys stored by `mcp setup` (`MCP:DBA_API_KEY:<vendor>:<project>` secrets),
which the server instructions tell it to ask the user to store rather than ask for:

```bash
# A Hetzner Cloud token for the project "prod", from a secret manager
vault read -field=token cloud/hetzner | mariadb-shell -- mcp setup --setDbaApiKey=hetzner --dbaProject=prod --dbaApiKeyStdin
# A MariaDB Cloud key, working in another of the user's organizations than the default one
vault read -field=key cloud/mariadb | mariadb-shell -- mcp setup --setDbaApiKey=mariadb_cloud --dbaOrganization=<organization id> --dbaApiKeyStdin
# A Proxmox VE API token (<user>@<realm>!<token id>=<secret>), at a node of the cluster, trusted by the cluster's CA
vault read -field=token pve/dba | mariadb-shell -- mcp setup --setDbaApiKey=proxmox --dbaEndpoint=https://192.0.2.10:8006 --dbaTlsCaFile=pve-root-ca.pem --dbaApiKeyStdin
# The S3 target the backup action dumps to (MCP:DBA_S3_TARGET:<name>), here an S3 service other than AWS
vault read -field=secret s3/backups | mariadb-shell -- mcp setup --setDbaS3Target=default --dbaS3Bucket=shop-backups --dbaS3AccessKeyId=<key id> --dbaEndpoint=https://s3.example.com:9000 --dbaApiKeyStdin
```

The VS Code extension (`--gui`) gets every tool and works with its own keys
(`GUI:DBA_API_KEY:<vendor>:<project>`), which `dba.set_api_key` stores. A multi-tenant
server does not serve the group: the keys are the server's, so every user would reach the
same vendor accounts.

### Tools of other shell plugins (extension groups)

Any shell plugin can offer its own functions as tools, in a group of its own, by
passing `mcp` to `@plugin_function`. The plugin imports neither this plugin nor the MCP
SDK; the server finds the functions in the shell's plugin registry when it starts.

```python
@plugin_function("orders.listOpen", mcp={"group": "orders", "readOnly": True})
def list_open(customer, limit=20, session=None):
    """Lists a customer's open orders.

    Args:
        customer (str): The customer number.
        limit (int): The most orders returned.
        session (object): The session to use, the shell's own by default.
    """
```

This is served as the tool `orders.list_open(connection_id, customer, limit=20)`. What
it is published with comes from the signature and the docstring; `**options` becomes
one `options` object. Two parameters are filled in by the server rather than published:

- **`session`**: the tool takes the `connection_id` of a connection opened with
  `db.connect`, and the function gets that connection's session, with every safeguard a
  `db` tool has (the client binding, the lock, the idle reopen, the lifetime). Such a
  tool is served only when the `db` group is.
- **`task`**: with `"task": True` the function runs as a background task, the tool
  returns its `task_id` at once, and `task.get` follows it. The function gets the task
  (`task.progress()`, `task.check_cancelled()`) and a session of its own, closed when
  it ends; its return value is the task's result.

The other keys of `mcp`: `name` (default: the function name in snake_case), `readOnly`
and `destructive` (the tool's annotations), `paths` (parameters holding file paths,
checked against the allowed paths like the `msm` tools' paths) and `gui` (served with
`--gui` only). The server checks them when it starts: a tool whose definition has a
mistake is not served, and the log says why. A plugin's `mysqlsh.Error`
reaches the agent with its message, and a `run_sql()` result as its rows.

**Installing a plugin gives agents no new tools.** An extension group is served only
when it is asked for:

```bash
# for one run
mariadb-shell -- mcp start-server --function-groups=db,orders

# for every server started without --function-groups
mariadb-shell -- mcp setup --extensionGroups=orders
mariadb-shell -- mcp setup --show     # lists the groups the loaded plugins offer
```

The setup menu has an entry to switch a group on or off as well. A group a loaded
plugin no longer offers is skipped with a line in the log. A tool that cannot be served
- its group is a built-in one, its name is taken, its parameters cannot be published,
or it needs the `db` group - is left out with a line in the log saying why, and every
tool served is logged too (`[mcp] server: serving extension tool ...`). A multi-tenant
server serves no extension group.

## Installation

The MCP server plugin ships with the MariaDB Shell 26.8.1 and later. No manual
installation is required.

## Usage

The server is started from the command line and runs until terminated:

```bash
# streamable-HTTP transport (default)
mariadb-shell -- mcp start-server --port=8080

# stdio transport
mariadb-shell -- mcp start-server --transport=stdio
```

The `mcp.info()` and `mcp.version()` functions can be called from an interactive
shell:

```bash
mariadb-shell --py
> mcp.info()
> mcp.version()
```

Show the built-in help for the plugin with:

```text
\? mcp
```

## Multi-tenant mode

In multi-tenant mode one server serves several users. Each user authenticates
with an API key of their own, sent as a bearer token
(`Authorization: Bearer mdbmcp_...`), and has connections and allowed paths of
their own: a user lists and opens only their own connections, and a connection
one user opened cannot be used by anyone else, on any address or MCP session.
A connection is bound to the user and the authorization it was opened under
rather than to an MCP session (see
[Connection handling over HTTP](#connection-handling-over-http)), so a gateway
that opens a new session for every tool call keeps using it.

```bash
# Turn the mode on, add a user (the API key is printed once - and can be shown again)
mariadb-shell -- mcp setup --multiTenant=true
mariadb-shell -- mcp setup --addUser=ada@example.com --name="Ada Lovelace"

# Give the user a connection and a directory, naming them by any identity
mariadb-shell -- mcp setup --user=ada@example.com \
    --addConnection=ada@db.example.com:3306 --passwordEnv=ADA_DB_PASSWORD
mariadb-shell -- mcp setup --user=ada@example.com --addPaths=/srv/projects/ada

# Keys, users, and the administrator's view across all of them
mariadb-shell -- mcp setup --showApiKey=ada@example.com
mariadb-shell -- mcp setup --rotateApiKey=ada@example.com
mariadb-shell -- mcp setup --disableUser=ada@example.com
mariadb-shell -- mcp setup --show --allUsers --json

# Serve it, over HTTPS
mariadb-shell -- mcp start-server --host=0.0.0.0 --port=8443 \
    --ssl-certfile=server.pem --ssl-keyfile=server-key.pem
```

- **Users** are kept in `users.json`, next to `settings.json`, keyed by a UUID
  the plugin generates - the user's `mcp_user_id`. A user is known by any number
  of identities, each unique across users: an email address, a user id of your
  choosing (`userId:<id>`), an OAuth identity (`oauth:<issuer>|<subject>`) or a
  MariaDB account (`mariadb:<server>|<account>`). Any of them, or the UUID, names
  the user to `mcp setup` (`--user`, `--removeUser`, `--addIdentity`, ...).
- **Secrets** - a user's API key and their connection passwords - are kept in a
  shell secret **group** named by their `mcp_user_id`. Groups keep users apart;
  they do **not** protect them from each other: any process running as the
  server's OS user can read every group, the API keys included (they are stored
  as they are, so that `--showApiKey` can show them again). **Run the server
  under an OS account of its own**, and on Linux note that the default
  `login-path` helper only obfuscates `~/.mylogin.cnf`.
- **Only the `db` and `msm` groups** are served. The `sandbox`, `migrator` and `util`
  tools run local servers and long jobs on the machine, and the `sql` tools work on
  SQL files, which belong on the developer's own machine, not on a remote server;
  none of them are offered to tenants. Neither is `--gui`, and neither is stdio,
  which has no request to carry a key. A user's token has to grant the scope of a
  tool's group (`mcp:db`, `mcp:msm`; set with `--setScopes`).
- **Paths** are a user's own: `db.execute_sql_script` only reads a script file,
  and the files its SOURCE directives include, from the user's allowed paths, and
  the `msm` tools work on schema projects there only. A path that is not allowed is
  refused, never offered to the client to trust. Each user has a
  [project list](#schema-management-tools-msm) of their own.
- **Changes apply at once.** A user removed or disabled, or given a new key, is
  refused from their next request on, and their open connections are closed.
  Requests with refused keys are counted per address and user, and answered
  with `429 Too Many Requests` for a minute once there are too many.
- **TLS**: every request carries a key. A server listening beyond loopback over
  plain HTTP warns about it; serve HTTPS with `--ssl-certfile`/`--ssl-keyfile`,
  or behind a TLS-terminating reverse proxy (add its name with
  `--allowed-hosts`, and its address with `--trusted-proxies`, see
  [Behind a reverse proxy](#behind-a-reverse-proxy)).
- One user may hold at most 32 connections; `--max-connections` raises the
  server-wide limit of 64 for many users.

Switching the mode moves nothing: single-tenant connections stay where they are
and come back when the mode is turned off again.

### MSM extensions

Shell plugins can also extend the schema management tools: a function declared
with `@plugin_function(..., msm={...})` works on an MSM schema project, e.g. the
audit log extension that comes with msm writes the triggers that log every change
of a schema's tables (msm_plugin `docs/extensions.md`). `msm.list_extensions` lists
them with their parameters and last run in a project; `msm.run_extension` runs one.

A server started with `--gui` (the VS Code extension's) lists and runs every one
installed. Any other server only those the user allows, and offers the two tools
only when there is one:

```sh
mariadb-shell -- mcp setup --msmExtensions=msmCoreExt.generateAuditLogTriggers
```

### OAuth2

Besides API keys, a multi-tenant server can take OAuth2 access tokens, configured
with their own command, `mcp setup-oauth` - an interactive menu without options,
declarative with them (`mariadb-shell -- mcp setup-oauth --help`). API keys
keep working either way. The server follows the MCP authorization
specification: it serves OAuth Protected Resource Metadata (RFC 9728), so a
client finds the authorization server by itself, and it only accepts tokens
issued for its own **public URL**, which has to be configured:

```bash
mariadb-shell -- mcp setup-oauth --publicUrl=https://mcp.example.com/mcp
```

The scopes are `mcp:db` and `mcp:msm`, one per tool group served; a client is only
shown, and may only call, the tools its token grants. There are deliberately no
read or write scopes: what a user can do in the database is what MariaDB's own
grants let their account and its role do. A user's sessions run under the role
an administrator sets (`--user=… --setDefaultRole=analyst`), or else under the
account's own `DEFAULT ROLE`. Revoke every token of a user with
`mcp setup-oauth --revokeTokens=<user>`.

#### Keycloak

Keycloak signs users in and issues the tokens; this server checks them - their
signature against the realm's keys, the issuer, the expiry, and that they were
issued for this server - and maps each to a user: by the `(issuer, subject)`
identity, else by the token's **verified** email to a user an administrator
created, else by creating the user when the token carries the realm role
`mcp-user`. The database is reached with the connections an administrator
stored for the user: the token itself is never passed on.

```bash
# Prepare the realm once, as a Keycloak administrator - asks for whatever is not given,
# the password with a password prompt, and points this server at the realm
mariadb-shell -- mcp setup-keycloak-realm --server=https://kc.example.com --realm=mariadb \
    --adminUser=admin --mcpUrl=https://mcp.example.com/mcp --grantRealmRoleTo=ada
```

`setup-keycloak-realm` creates the client scopes `mcp:db` and `mcp:msm` with an Audience
mapper putting the public URL into the token's `aud`, the realm role `mcp-user`,
and a public PKCE client for MCP clients. Keycloak refuses anonymous dynamic
client registration by default ("Trusted Hosts" policy); allow your clients'
hosts there if they register themselves. `--verification=introspection`
asks Keycloak about every token (cached for 30s) instead of only checking its
signature, so a session ended in Keycloak is refused at once.

To give the realm's sign-in pages the look of this server's own sign-in page,
install the Keycloak login theme in [`keycloak-theme/`](keycloak-theme/README.md)
on the Keycloak server, and add `--loginTheme=mariadb-mcp` to
`setup-keycloak-realm` to select it for the realm.

#### The built-in authorization server

With `--mode=builtin` the server is its own authorization server, and **the
MariaDB account is the identity**, as with Snowflake's MCP server: users sign in
on the server's own page with their MariaDB user name and password, the account
is checked by connecting with it, and the session the tools open runs as that
account under its default role.

```bash
mariadb-shell -- mcp setup-oauth --mode=builtin \
    --addLoginServer=mariadb://db.example.com:3306 --requiredRole=mcp_access
```

- A sign-in creates a **grant** - one user's authorization of one client - that
  lasts 90 days by default (`--grantMaxLifetime`; an idle timeout is off
  unless `--grantIdleTimeout` sets one). Refresh tokens rotate on every
  use; one presented again after its 30-second grace period ends the grant.
- The account and password become a connection of the grant, kept in the user's
  secret group (or, with `--loginConnectionStore=memory`, only in memory)
  for exactly as long as the grant lives.
- `--requiredRole` is the role an account needs to sign in at all. Users
  are created at their first sign-in unless `--autoProvision=false`;
  several accounts can belong to one user (`--addIdentity=mariadb:<server>|<account>`).
- Clients are registered by an administrator (below), dynamically
  (`--dynamicClientRegistration`, on by default), or by Client ID Metadata
  Document (`--cimd`, on by default).
- The sign-in page is rate limited per address and per account, and connects to
  a non-loopback database over TLS only.
- Starting a sign-in (`/authorize`) is limited to 30 per address per minute.
  Behind a reverse proxy every browser shares the proxy's address, so many
  people signing in within the same minute can reach that limit; they are told
  to retry after a minute. Name the proxy with `--trusted-proxies` (see
  [Behind a reverse proxy](#behind-a-reverse-proxy)) and each browser is
  counted on its own address again.

#### Arcade (and other gateways)

The setup Arcade documents for Snowflake works the same way here:

| Snowflake | MariaDB MCP server |
| --- | --- |
| `CREATE SECURITY INTEGRATION … OAUTH_CLIENT_TYPE='CONFIDENTIAL'` | `mcp setup-oauth --addClient=arcade --confidential` (prints the client ID and secret) |
| `SYSTEM$SHOW_OAUTH_CLIENT_SECRETS(...)` | `mcp setup-oauth --showClientSecret=arcade` |
| Authorization and token URL left empty in Arcade | the same - Arcade discovers them from the public URL |
| `ALTER SECURITY INTEGRATION … SET OAUTH_REDIRECT_URI` | `mcp setup-oauth --setClientRedirectUris=arcade --redirectUris=<Arcade's redirect URI>` |
| `ALLOWED_ROLES_LIST` | `mcp setup-oauth --setClientAllowedRoles=arcade --roles=mcp_access` |
| `GRANT USAGE ON MCP SERVER … TO ROLE` | `--requiredRole=mcp_access` and `GRANT mcp_access TO …` |
| `DEFAULT_ROLE` | `SET DEFAULT ROLE mcp_access FOR …` |
| Network policy | `--allowedClientNetworks=<Arcade's egress networks>` |

Arcade refuses a tool name that contains a dot, so a server for Arcade needs
`mcp setup --toolNameSeparator=_` (see [Exposed MCP tools](#exposed-mcp-tools)).
Without it, adding the server fails with *tool name must only contain ASCII
letters, numbers, and the dash and underscore characters*.

Arcade calls the server from its own addresses for all of its users: raise
`--max-connections` for many users. It also opens a new MCP session for every
tool call, which is why a multi-tenant server binds a connection to the user
and their grant instead of the session. Arcade discovers the tools once, with
the administrator's sign-in, so grant that sign-in both scopes. Each Arcade
user then signs in on their own the first time they call a tool; with Arcade's
default user verification, that sign-in completes only for the Arcade account
the `user_id` names. A client may authenticate to the token endpoint with Basic
or with the form, as OAuth 2.1 allows.

## Database connection behavior

To understand the MCP server database connection behavior, please read the
sections below.

### The MCP server has no authentication, unless it is multi-tenant

This MCP server implementation is designed for agent-based development on a
local developer's machine. What follows describes the default, single-tenant
server; a server in [multi-tenant mode](#multi-tenant-mode) authenticates every
request.

**Anyone who can reach the MCP server's port can use the stored database
credentials.** There is no authentication of any kind: no token, no password,
no client certificate. A client that can connect may call `db.list_connections`
to see which connections are configured and `db.connect` to open one, and the
server then opens it with the password kept in the shell's secret store. Whoever
reaches the port has, in effect, the access of every connection configured with
`mcp.setup`.

The only thing standing in for access control is **where the server listens**. It
binds to `127.0.0.1` by default, so only clients on this machine can reach it.
Starting it with a non-loopback `--host` prints a warning to stderr and is a
decision to hand that database access to the network; if the server has to be
reachable remotely, put it behind a tunnel or an authenticating reverse proxy
rather than exposing it directly.

Note also that the sandbox tools can start database servers and the `msm` tools
can read and write files within the allowed paths, so the same reachability
applies to those.

### Clients without MCP sessions need multi-tenant mode over HTTP

MCP protocol revision 2026-07-28 has no sessions, and clients that speak it -
Claude Code among them - never send an MCP session id. A server that does not
authenticate binds each database connection to the client's address AND its
session id (see below), so over HTTP it refuses such a client a connection:
bound to the address alone, it would be usable by every process on the same
machine that learned its id. Use these clients over stdio, or run the server in
[multi-tenant mode](#multi-tenant-mode), where every client signs in and the
user and their authorization take the place of the address and session id.

### Requests from a browser are refused

Because there is no authentication, a page open in a browser that can reach the
port would otherwise be able to drive the database tools. Normally the browser's
cross-origin rules stop it from reading the answers, but a DNS-rebinding attack
removes even that: the attacker resolves their own name to the address the server
listens on, which makes their page same-origin with it.

The server therefore validates the `Host` header of every request against the
names it actually answers to, and refuses anything else with `421`. A page loaded
from `evil.example.com` sends that name, which is not one of them. An `Origin`
the server does not serve is refused with `403`, while requests carrying no
`Origin` at all (which is every non-browser client) are unaffected.

The accepted names are derived from `--host`:

| `--host` | Accepted `Host` values |
| --- | --- |
| loopback (the default) | `127.0.0.1`, `localhost`, `[::1]`, each also with the port |
| a single address or name | that host, with and without the port |
| `0.0.0.0` / `::` | loopback, plus this machine's hostname, FQDN and resolved addresses |

If the server is reached under a name none of those cover - through a reverse
proxy, a port forward or a DNS alias - name it with `--allowed-hosts`, otherwise
those requests are refused:

```sh
mariadb-shell -- mcp start-server --host=0.0.0.0 --allowed-hosts=mcp.example.com
```

This is configured explicitly rather than left to the MCP SDK, which turns the
protection on only when the host is written exactly `127.0.0.1`, `localhost` or
`::1` - so `LOCALHOST`, `127.0.0.2` or any non-loopback bind would otherwise be
served with no `Host` or `Origin` validation at all.

### Behind a reverse proxy

Behind a reverse proxy - one terminating TLS, say - every request arrives from
the proxy's address, so every client looks like the same one: they share the
sign-in rate limit and the throttle on refused tokens, and
`--allowedClientNetworks` can only name the proxy. Name the proxy with
`--trusted-proxies` (comma-separated IP addresses or CIDR networks, IPv4 or
IPv6) and the server takes the client's address from the `X-Forwarded-For`
header of the requests that come from it:

```sh
mariadb-shell -- mcp start-server --host=0.0.0.0 --allowed-hosts=mcp.example.com \
    --trusted-proxies=192.0.2.0/24
```

- Only requests whose TCP peer is a trusted proxy have the header read at all.
  From anyone else it is ignored, as it is when the option is not given, since
  any client can send it.
- The header is read from the right, skipping every trusted proxy: the first
  address that is not one is the client. An entry that is not an IP address
  (`unknown`, an obfuscated name, an address with a port) stops the search,
  and the request is seen as coming from the proxy. If every entry is a trusted
  proxy, the leftmost is the client.
- `Forwarded`, `X-Real-IP` and `X-Forwarded-Proto` are not read.
- `0.0.0.0/0` and `::/0` are refused: trusting every address would let every
  client choose the address it is seen as.
- The proxy has to add the address it received the request from to the header.
  What a client wrote into the header itself then ends up to the left of that
  address, and is never reached.

The server logs the trusted proxies to stderr when it starts.

### Connection handling over HTTP

Served over stdio, the server talks to a single client - the process that started
it - for its entire lifetime. Served over HTTP it is reachable by any client that
can reach the port, which is what the following two safeguards are there for.
They stop one client from taking over another's connection; they are not a
substitute for the authentication described above.

- **A connection belongs to the client that opened it.** It is bound to two
  things: the MCP session `db.connect` was called on, and the IP address it was
  called from. A request that does not match both is answered exactly as one
  naming a connection UUID that was never handed out, so a connection cannot be
  taken over by guessing its UUID.
  - The **MCP session id** (`Mcp-Session-Id`) is the part that does the real work.
    The server generates it when a client initializes, so it is a secret only that
    client has been told, and it keeps clients apart even when their addresses are
    identical - as they are behind one NAT or reverse proxy, and as they are for
    every process on the machine when the server is bound to loopback. The
    server never prints it: the SDK's messages that name it are silenced, and
    the HTTP access log shows each request's path without its query string, so
    no OAuth `client_id`, `state` or token passed in a URL reaches the console.
  - The **IP address** comes from the peer address of the connection the request
    arrived on, never from a header (which a client can forge) - unless the peer
    is a proxy named with `--trusted-proxies` (see
    [Behind a reverse proxy](#behind-a-reverse-proxy)). To keep that
    trustworthy the server is run with uvicorn's proxy-header handling disabled -
    left at its default, uvicorn would replace the peer address with the
    `X-Forwarded-For` header of any request from a trusted address, and loopback
    is trusted by default. Consequently, running behind a reverse proxy that is
    not named collapses every client onto the proxy's address, which is exactly
    why the binding does not rest on the address alone. Addresses are compared in a normalized form, so
    a client reaching the server over IPv4 on one call and IPv6 on the next is
    still the same client.

  Over stdio a request has neither a peer address nor a session id, so the
  connection is bound to "no client" and the single client keeps matching it; the
  comparison itself is always made, and never conditional on the transport.

  In [multi-tenant mode](#multi-tenant-mode) every request is authenticated, and
  a connection is bound to the user and the authorization it was opened under
  instead: the OAuth grant of the built-in authorization server (one user's
  authorization of one client), or, for a Keycloak token or an API key, the
  client the token was issued to. Neither the session nor the address is part of
  it, because a gateway such as Arcade opens a new MCP session for every tool
  call, from whichever of its addresses. Another user, or another client of the
  same user, is answered as if the UUID had never been handed out.
- **An unused connection is closed after 30 minutes.** A background reaper closes
  the database session of every connection that has been unused for that long,
  releasing the connection on the server. The connection UUID stays valid: the
  next tool call using it opens a new session transparently, while `db.close`
  simply drops it without opening anything. As it is a new session, nothing that
  only lived in the previous one - temporary tables, session variables, the
  current schema, an open transaction - survives an idle period. The call that
  opens the new session says so: its result carries **`session_restarted: true`**
  (on the first entry, for `db.execute_sql_script`). That matters most for the
  case a client cannot otherwise detect - a `COMMIT` on a session that never saw
  the `START TRANSACTION` succeeds and commits nothing. The flag describes that
  one call, and is absent from every other result.
- **No connection lives longer than 12 hours.** This is a different limit from the
  one above and applies to the connection rather than to its session: twelve hours
  after `db.connect` returned it, the UUID stops working however much it has been
  used in between, and the client has to call `db.connect` again. Expiring is
  reported exactly like a UUID that was never handed out, and it is applied both
  when a connection is used - so it holds over stdio as well - and by the reaper,
  so a connection whose client simply went away does not sit in the server for
  the rest of its life.
- **At most 16 connections per client, and 64 in total.** Opening one costs the
  client a single tool call and the server a real database session, so a loop of
  `db.connect` calls would otherwise be able to use up the database's
  `max_connections` and grow this process's memory unchecked. A call over either
  limit is refused with an error naming `db.close`, before the database is asked
  for anything - the refusal costs no connection. Both limits are well above what
  a client needs in practice; over stdio, where every request looks like the same
  client, the per-client limit is the one that applies.

### Which URI names which connection

`db.list_connections` hands out the configured URIs as `scheme://user@host:port`,
but a client that composes a URI itself tends to leave the scheme off or leave
out the default port. `db.connect` therefore resolves the URI it is given to the
one the connection is configured under, rather than comparing the two as strings:
a left-out scheme (which means `mariadb://`), a missing port, the case of the
host and a password written into the URI make no difference.

What the URI says beyond that does, and has to match: a URI naming a default
schema, a connection option or a different scheme than the configured connection
is refused rather than answered with the configured connection, which would
quietly not do what it asked for - `?ssl-mode=REQUIRED` on a session opened
without TLS, or a `+ssh` tunnel that was never established, being the cases that
matter.

What is opened, logged and re-checked against the configuration is always the
configured URI.

#### Connections configured before MariaDB Shell 26.9.3

Until 26.9.3 the shell's own parser rejected `mariadb://`, so connections were
stored with the scheme stripped off. Nothing migrates them, and nothing has to:
they keep their key, they resolve from either spelling, and the only visible
difference is that `db.list_connections` now reports them with `mariadb://`
filled in. Configuring such a connection again - `mcp.setup --addConnection`, or
`db.add_connection` - moves it onto the new key and removes the old one, so a
connection is never configured twice over.

The scheme is kept from 26.9.3 on because it is the only way to ask for an SSH
tunnel: `mariadb+ssh://user@db.internal?ssh-host=bastion.example.com`. The
authority of such a URI is the DATABASE; the tunnel is described by the `ssh-*`
options, of which a URI may carry `ssh-host`, `ssh-user`, `ssh-port`,
`ssh-identity-file` and `ssh-config-file`. The two SSH passwords are deliberately
not among them - a URI is what names a connection and what gets logged, so the
shell keeps secrets out of it.

### Removing a connection revokes it

Deleting a connection with `mcp.setup` - or deleting the sandbox that registered
one, with the sandbox action `delete` - also invalidates the UUIDs that are open on it. The
URI is checked against the configured connections **every time a session is
opened**, not only by `db.connect`: since the stored password is read again on
each open, a session reopened after an idle period would otherwise come back on a
connection that had been taken away, and a UUID that never expired would go on
working for as long as the server ran.

The two limits are what bound the rest of it: a connection whose session is still
open is not re-checked on every statement (that would mean a secret-store lookup
per SQL statement), so a connection in continuous use can outlive its removal by
up to its 12-hour lifetime. Restart the server if a removal has to take effect at
once.

### A connection whose session dies recovers by itself

A database session can be taken away without anyone closing it: the server is
restarted, an administrator `KILL`s the connection, or a firewall or load
balancer between the two drops it for being idle sooner than the 30 minutes
above. The shell cannot tell such a connection from a live one - it only knows
whether it still holds a handle locally - so the failure surfaces as the statement
that hits it: `(2013) Lost connection to server during query`.

That statement fails and the error is reported as it is; it is not retried, since
it may have run in part and anything it had open (a transaction above all) went
with the connection. But the dead session is thrown away, so the **next** call on
that connection UUID opens a new session and works. The connection does not have
to be closed and reopened, and a client that simply retries its statement will
succeed.

### What the server logs

Because a refused request is answered exactly like one naming a connection that
does not exist, nothing about an attempted takeover reaches the client - so the
server writes what happens to its connections to **stderr**, one line per event,
whichever transport is in use:

```text
2026-08-07T14:03:11+0200 [mcp] db.connect: opened a connection on 'root@127.0.0.1:3306' (mcp) for address=192.0.2.10
2026-08-07T14:07:44+0200 [mcp] db: REFUSED use of a connection on 'root@127.0.0.1:3306' (mcp) bound to address=192.0.2.10 by a request from address=192.0.2.20
2026-08-07T14:37:44+0200 [mcp] db: closed the idle session of a connection on 'root@127.0.0.1:3306' (mcp) for address=192.0.2.10 after 1800s unused; the connection stays valid and opens a new session when it is used again
```

Recorded are: a connection opened (with the client it is bound to and the URI it
was opened on), a use refused, a `db.connect` refused because the client could
not be fully identified, a session closed for being idle, a session that failed
to close, and a failing pass of the idle reaper. Redirect stderr to a file to
keep the trail:

```sh
mariadb-shell -- mcp start-server --port=8080 2>> ~/mcp-server.log
```

**No id is ever logged, not even in part**: no connection UUID, MCP session
id, user id, API key, token, grant or client id. A connection is named by the
connection URI it was opened on, a client by its address and - on a multi-tenant
server - a user by the name their record has (`user='Ada Lovelace'`), or not at
all if it has none. Nothing else about a request is logged; the SQL statements
a client runs are not.

## Running the tests

The tests are run with pytest inside the shell. From the `mcp_plugin` directory:

```bash
mariadb-shell --log-level=debug3 --verbose=4 --py -f run_tests.py
```

`run_tests.py` symlinks `mcp_plugin` (and the sibling `msm_plugin`) into a shell user
config home, then runs the suite via `mariadb-shell --pym pytest`. Set `MARIADB_SHELL` to
select the shell binary and `MARIADB_SHELL_USER_CONFIG_HOME` to reuse a config home
(the pre-rename `MARIADB_SHELL_USER_CONFIG_HOME` is still honoured). The tests
launch the MCP server as a stdio subprocess and drive it with the MCP client SDK; the
stored connections, allowed paths and any created project folders are removed
afterwards.

### End-to-end tests

Tests marked `e2e` are **not part of a standard run** and are reported as skipped.
Each one deploys its own servers, reaches the network and installs software outside
the plugin - a few hundred megabytes of it, in one case - which is more than a routine
test run should do. Add `--e2e` to run them as well:

```bash
mariadb-shell --py -f run_tests.py --e2e
```

There are three at present.

`test_a_sandbox_really_runs_a_downloaded_server` in
`tests/unit/test_sandbox_servers.py` downloads a published server package for real,
checks it against its pinned SHA-256, and deploys a sandbox on it - proving what the
stubbed tests in that file cannot: that the packages are still downloadable, still match
their checksums, and still extract to a server that runs. It asks for the *oldest*
published version on purpose, so it cannot quietly resolve to the one on the PATH and
download nothing.

`tests/unit/test_migration_e2e.py`: it deploys a MySQL
source and a MariaDB target with `sandbox.run_action`, registers both through the
`mcp setup` command line, creates a schema on the source with the `db.*` tools,
installs the migration tooling with `mcp setup --installMigrator`, migrates with
`migrator.set_config` / `migrator.run`, and then checks every migrated object and
row on the target. It skips itself when the machine cannot run a migration - no
MySQL server to deploy the source from being the usual reason; see the module
docstring for the rest.

`test_a_sandbox_really_gets_a_rest_daemon` in `tests/unit/test_restd.py` deploys a sandbox,
sets a REST Daemon up for it with the real `mariadb-restd`, checks that it serves HTTPS,
and that it stops, starts and goes with the sandbox. It skips itself when there is no
`mariadb-restd` where `restd.run_action` looks for one.

## License

This plugin is released under the terms of the GNU General Public License,
version 2.0. See the [LICENSE](LICENSE) file for the full license text.

Copyright &copy; 2026, MariaDB plc.
