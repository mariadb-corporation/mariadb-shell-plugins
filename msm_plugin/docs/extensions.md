# MSM extensions

An MSM extension is a function of a MariaDB Shell plugin that works on an
MSM schema project: it reads the project's schema objects and writes SQL into
the project, as msm's own functions do. The audit log extension that comes
with msm ([`extensions/msm_audit_log_plugin`](../extensions/msm_audit_log_plugin))
writes, for each table of the schema, triggers that log every change.

An extension is an ordinary shell plugin, kept and installed like any other
(see "Publishing" below). It is offered in three places:

* the shell: `msm.listExtensions()`, `msm.runExtension("<id>", ...)`, and
  `mariadb-shell -- msm run-extension <id> ...`;
* the MCP server: `msm.list_extensions` and `msm.run_extension`;
* the VS Code extension: the puzzle-piece button on an item of the MSM
  Projects view opens the MSM Extension wizard with the extensions offered
  for that item.

It needs a MariaDB Shell whose `@plugin_function` takes `msm=`.

## Declaring one

```python
from mysqlsh.plugin_manager import plugin, plugin_function


@plugin
class orderTools:
    """Tools for the order schemas."""


@plugin_function(
    "orderTools.addHistory",
    shell=True,
    cli=True,
    msm={
        "caption": "Add history tables",
        "icon": "history",
        "targets": ["project", "schema", "table"],
        "objects": {"kinds": ["tables"], "default": "none"},
        "parameters": {"suffix": {"caption": "Table suffix", "choices": ["_history", "_log"]}},
    },
)
def add_history(schema_project_path, objects=None, suffix="_history"):
    """Adds a history table for each table selected.

    Each history table gets the columns of its table and a valid_from column.

    Args:
        schema_project_path (str): The path to the schema project.
        objects (dict): The tables, {"tables": [names]}.
        suffix (str): What the history tables' names end with.

    Returns:
        A message and the warnings.
    """
    from msm_plugin.lib import extension_api

    snapshot = extension_api.get_schema_snapshot(schema_project_path)
    ...
    return {"message": "2 history tables added.", "warnings": []}
```

The function's id is its fully qualified name, `orderTools.addHistory`.

### The function

* The first parameter is `schema_project_path`: msm passes the project.
* `objects` (with `msm={"objects": ...}`): the selection, `{kind: [names]}`,
  e.g. `{"tables": ["orders", "customer"]}`, in the order the user chose.
  None when the caller gave none: the extension decides what "all" means.
* `object` (with `msm={"object": ...}`): the one object it works on,
  `{"kind": "view", "name": "v_open"}` (`table` too, for a trigger).
* Every other parameter, and each documented key of `**options`, is a value
  the wizard asks for and an MCP caller passes in `options`. Its type, text
  and default come from the docstring's `Args:` entry and the signature, as
  for every shell function: `str`, `int`, `bool`, `float`, `dict` or `list`.
* It returns a dictionary: `message` (one line for the user), `warnings`
  (a list of texts), and anything else, which callers get as `result`. A
  plain value is taken as the message.
* It raises `ValueError` (or `mysqlsh.Error`) to refuse, with a message the
  user can act on. msm records nothing for a refused run.

### `msm={...}`

| Key | Meaning |
| --- | --- |
| `caption` | The name shown in a list. The docstring's first line by default. |
| `icon` | A [codicon](https://microsoft.github.io/vscode-codicons/dist/codicon.html) name, e.g. `history`. |
| `targets` | Where it is offered: `project`, `schema`, or an object kind (`table`, `view`, `procedure`, `function`, `trigger`, `event`, `sequence`). `project` by default; the kinds of `object` where that is given. |
| `objects` | `{"kinds": [...], "default": "all" \| "none"}`: it works on a selection of objects of these kinds (`tables`, `views`, `procedures`, `functions`, `triggers`, `events`, `sequences`); `default` is what the wizard selects at first. Needs the parameter `objects`. |
| `object` | `{"kinds": [...]}`: it works on one object of these kinds (singular). Needs the parameter `object`. An extension takes `objects` or `object`, not both. |
| `parameters` | `{name: {"caption": ..., "choices": [...]}}`: a label, and the values to choose from, for the parameters the wizard asks for. |

The shell stores the dictionary as given; msm checks it when it lists the
extensions. A definition with a mistake is not offered, and
`msm.listExtensions()` names it under `problems` with the reason.

## Reading and changing the project

Import `msm_plugin.lib.extension_api` inside the function (msm may load after
your plugin). Within a run, every file it writes is reported to the caller.

| Function | What it does |
| --- | --- |
| `get_project_settings(path)` | msm.project.json, as msm reads it. |
| `get_schema_snapshot(path)` | The schema objects of the development script as it is now: `tables` (with `columns`, `indexes`, `foreign_keys`, `options.comment`), `views`, `routines` (`kind` procedure or function), `triggers`, `events`, `sequences`, in the order the script creates them, as [mariadb-lsp's outline](https://github.com/mariadb-corporation/lsp-server/blob/main/docs/outline-format.md) describes them. Made again in memory where the stored snapshot is stale. |
| `get_state(path)` / `set_state(path, state)` | The extension's own JSON in msm.project.json. |
| `apply_statements(path, statements, ...)` | CREATE and DROP statements of schema objects and REST items, as `msm.set.schemaStatements` takes them. msm decides where each goes and, once the project has a release, writes the migration into the pending update script. |
| `write_generated_part(path, section_id, file_name, sql, title=)` | A part of a section the extension generates as a whole (below). |
| `warn(message)` | A warning for the run's answer. |

Use `apply_statements` for objects a user may go on editing (a table the
extension creates once), `write_generated_part` for what the extension writes
again on every run (triggers it derives from the tables).

### Generated parts

`write_generated_part(path, "150", "150-50_audit_log_triggers.sql", sql)`
writes the SQL into `development/sections/<file_name>`, which the extension
then owns:

* A new file gets msm's header (the project's notices and `-- MSM Section
  <id>: <title>`), and the section a `SOURCE` line at its end that leaves
  the header out.
* A file the section includes already keeps the lines its `SOURCE` line
  leaves out; the rest is replaced. So an extension takes over a part that
  was written by hand before.
* msm places no new object into an extension's file: it would be lost on
  the next run.
* Once the project has a release, a view, routine, trigger or event the file
  no longer creates gets a `DROP ... IF EXISTS` in the pending update
  script, so upgraded servers lose it too.
* The section is read by mariadb-lsp's outline: the binary is needed.

The SQL is a whole part: its own `DELIMITER` lines where it needs them,
`DROP ... IF EXISTS` before each `CREATE` in Section 150, which runs on every
deployment.

## What msm keeps in msm.project.json

```json
"extensions": {
  "orderTools.addHistory": {
    "lastRun": {
      "objects": {"tables": ["orders"]},
      "options": {"suffix": "_history"},
      "source_hash": "sha256:..."
    },
    "state": {},
    "files": ["sections/150-50_history.sql"]
  }
}
```

`lastRun` is written by msm after every successful run: the wizard offers its
values again. `msm.listExtensions` says an extension is `stale` when the
development script changed since that run, so the user knows to run it
again. `state` is the extension's own, `files` the generated parts it owns.

## Agents

The MCP server started with `--gui` (the VS Code extension's) lists and runs
every installed extension. Any other server only those the user allows, as
for the MCP tools of other plugins:

```sh
mariadb-shell -- mcp setup --msmExtensions=msmAuditLog.generateTriggers
```

`mcp setup --show` lists the installed extensions and the allowed ones.

## Publishing

An extension is a shell plugin: a folder with `init.py`, kept in a GitHub
repository with a `mariadb-shell-plugins-manifest.json`. Users install it
with the shell's plugin manager:

```python
plugins.repositories.add("github/<user>/<repo>")
plugins.install("<plugin name>")
```

Declare the first shell with `msm=` in `@plugin(shell_version_min=...)`. Keep
the code that builds SQL free of shell imports, so it can be tested with
plain pytest against a snapshot file, and test a run with
`msm_plugin.lib.extensions.running(<id>, <project>)` around the function.
