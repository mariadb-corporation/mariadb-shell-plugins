# MSM extensions

An MSM extension is a function of a MariaDB Shell plugin that works on an
MSM schema project: it reads the project's schema objects and writes SQL into
the project, as msm's own functions do. msm ships a collection of them in
[`extensions/msm_core_extensions_plugin`](../extensions/msm_core_extensions_plugin)
(`msmCoreExt`): audit log triggers for the schema's tables, a Markdown or
HTML overview of the schema, and colouring the figures selected on a
diagram.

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
* `diagram` (with `msm={"diagram": {}}`): the diagram the user started it
  from, `{"name": "main", "figures": [ids], "objects": {kind: [names]}}`:
  the ids of the figures selected there and the objects they show (a
  table, view or sequence figure of the project's own schema gives that
  object, a routine or event group the routines and events it lists; a
  note, an image, a REST object or another schema's figure gives none). An
  id the diagram no longer has is left out with a warning. None when the
  extension was not started from a diagram, so the parameter needs the
  default None. It combines with `objects`: started from a diagram, the
  wizard selects the last run's objects plus those of the figures selected.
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
| `targets` | Where it is offered: `project`, `schema`, an object kind (`table`, `view`, `procedure`, `function`, `trigger`, `event`, `sequence`), or `diagram` (needs `diagram`). `project` by default; the kinds of `object` where that is given, else `diagram` where that is. |
| `objects` | `{"kinds": [...], "default": "all" \| "none"}`: it works on a selection of objects of these kinds (`tables`, `views`, `procedures`, `functions`, `triggers`, `events`, `sequences`); `default` is what the wizard selects at first. Needs the parameter `objects`. |
| `object` | `{"kinds": [...]}`: it works on one object of these kinds (singular). Needs the parameter `object`. An extension takes `objects` or `object`, not both. |
| `diagram` | `{}`: it works on the diagram it is started from and the figures selected there. Needs the parameter `diagram` (default None). |
| `parameters` | `{name: {"caption": ..., "choices": [...], "input": "directory"}}`: a label, the values to choose from, and how to ask, for the parameters the wizard asks for. `input: "directory"` is a folder: the wizard shows a folder picker, and msm passes the function the absolute folder (`~` expanded, a relative one the project folder's) while `lastRun` keeps it as given. |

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
| `select_objects(snapshot, objects, kinds)` | The snapshot's objects a run's `objects` names, `{kind: [objects]}`, in the order named, else every object of the kinds; refuses a name the schema lacks. |
| `get_object_sql(path, kind, name, snapshot=)` | An object's statement as the script writes it: `{sql, comment, file, line}`, `comment` being the comment lines right above it (msm's section banners, breakout headers and its banner naming the object left out). Pass the snapshot when reading many. |
| `directory_path(path, directory)` | A folder as msm resolves a directory parameter, for a function also called directly. |
| `get_state(path)` / `set_state(path, state)` | The extension's own JSON in msm.project.json. |
| `apply_statements(path, statements, ...)` | CREATE and DROP statements of schema objects and REST items, as `msm.set.schemaStatements` takes them. msm decides where each goes and, once the project has a release, writes the migration into the pending update script. |
| `write_generated_part(path, section_id, file_name, sql, title=)` | A part of a section the extension generates as a whole (below). |
| `list_diagrams(path)` / `get_diagram(path, name)` | The diagrams, `[{name, hash}]`; one diagram's `document` (msm-diagram/1), `hash` and the stored `schema` snapshot. |
| `create_diagram(path, name, tables=, views=, ...)` / `layout_diagram(path, name, tables=, ..., keep_placed=)` / `edit_diagram(path, name, edits, base_hash=)` | Diagrams through msm's own code, as `msm.edit_schema_diagram`'s create, layout and edit: msm places, checks and connects the figures, and `edit_diagram` takes the same edit ops and refuses a stale `base_hash`. Never write a diagram document yourself. The run's answer names the diagrams changed (`diagrams`). |
| `wrote(paths)` | Files the extension writes itself (an export outside the project, say), named in the run's answer `files` as msm's own writes are. |
| `warn(message)` | A warning for the run's answer. |

`msmCoreExt.colorFigures`
([`figure_colors.py`](../extensions/msm_core_extensions_plugin/figure_colors.py))
is an extension started from a diagram: it gives the figures selected there a
colour through `edit_diagram`.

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
values again. For an extension that works on a diagram it keeps only the
diagram's name (`"diagram": {"name": "main"}`): a selection of figures is the
moment's. A run's diagram changes are not undone with the viewer's undo, as
its SQL changes are not. `msm.listExtensions` says an extension is `stale` when the
development script changed since that run, so the user knows to run it
again. `state` is the extension's own, `files` the generated parts it owns.

## Agents

The MCP server started with `--gui` (the VS Code extension's) lists and runs
every installed extension. Any other server only those the user allows, as
for the MCP tools of other plugins:

```sh
mariadb-shell -- mcp setup --msmExtensions=msmCoreExt.generateAuditLogTriggers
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
