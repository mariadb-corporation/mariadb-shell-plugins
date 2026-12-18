# msm_core_extensions_plugin

The [MSM extensions](../../docs/extensions.md) that ship with msm: a MariaDB
Shell plugin of shell functions that each work on an MSM schema project. msm
loads it from here; it also works on its own, copied into the shell's plugins
folder.

| Extension | Works on | What it does |
| --- | --- | --- |
| `msmCoreExt.generateAuditLogTriggers` | project, schema, a table; a selection of tables | Writes triggers that log every change of the tables into an `audit_log` table |
| `msmCoreExt.exportSchemaOverview` | project, schema; a selection of objects | Writes a readable overview of the schema, Markdown or HTML, into a folder |
| `msmCoreExt.colorFigures` | the figures selected on a diagram | Gives them a colour |

Each extension is a module of its own that declares its
`@plugin_function(..., msm={...})`; `init.py` declares the plugin object
`msmCoreExt` and imports the modules. To add one, add its module and its
import line in `init.py`, then its tests in
`msm_plugin/tests/unit/test_extensions.py`.

## generateAuditLogTriggers

```python
msm.runExtension("msmCoreExt.generateAuditLogTriggers")
msm.runExtension("msmCoreExt.generateAuditLogTriggers", objects={"tables": ["orders", "customer"]},
                 options={"row_id_type": "BIGINT"})
```

```sh
mariadb-shell -- msm run-extension msmCoreExt.generateAuditLogTriggers --schemaProjectPath=shop.msm.project
```

* Creates the `audit_log` table (Section 140) where the schema has none,
  its row id columns of the type `row_id_type` gives: `UUID` (default),
  `BIGINT` or `VARCHAR(255)`. An existing table keeps its own.
* Writes an AFTER INSERT, AFTER UPDATE and AFTER DELETE trigger for each
  audited table into `development/sections/150-50_audit_log_triggers.sql`
  (`file_name` names another), which it writes again on every run. Run it
  again after the tables changed: `msm.listExtensions()` says when.
* Audits the tables selected, in their order, else every table. A table
  whose comment contains `no_audit_log` is never audited.
* Each row logs the table, `INSERT`/`UPDATE`/`DELETE`, the old and the new
  row as JSON objects of the columns (BLOB and TEXT columns left out,
  `BIT(1)` as 1/0, BINARY as hex), the first primary key column as row id,
  `SESSION_USER()` and the time.

It is the port of the MySQL Workbench plugin `Audit_Log_Triggers_grt.py` of
the MariaDB REST Service metadata schema, and writes that schema's
`150-40_audit_log_triggers.sql` byte for byte (`test_extensions.py`).

It is the port of the MySQL Workbench plugin `Audit_Log_Triggers_grt.py` of
the MariaDB REST Service metadata schema, and writes that schema's
`150-40_audit_log_triggers.sql` byte for byte (`test_extensions.py`).
`audit_log.py` builds the SQL from a schema snapshot and imports nothing of
the shell; `audit_log_triggers.py` is the run.

## exportSchemaOverview

```python
msm.runExtension("msmCoreExt.exportSchemaOverview", options={"directory": "docs", "format": "html"})
```

* `directory` (required) is the folder the file goes into; a relative one is
  the project folder's (msm resolves it, as for every parameter with
  `input: "directory"`). The VS Code wizard asks for it with a folder picker
  and fills in the last run's, as it was typed.
* `format`: `markdown` (default) or `html`; `file_name` defaults to
  `<schema>_overview.md` or `.html`.
* Lists the schema's objects by kind, with a table of contents. Each object
  comes with its `COMMENT`, the comment lines written right above its
  statement (msm's banner naming the object is left out), what it is made
  of (a table's columns, indexes and foreign keys, a routine's parameters, a
  trigger's table and event, an event's schedule) and its statement as the
  script writes it, with its file and line.
* The HTML page is one file that needs nothing else: each kind's icon is
  inline in its CSS (`icons/`, those of the VS Code extension's MSM Projects
  view), it follows the system's light or dark theme, filters the objects by
  name, and shows each statement folded, with buttons to expand or collapse
  them all.
* Nothing of the project changes. The file written is in the run's answer
  (`files`, and `result.file`). The statements come from
  `extension_api.get_object_sql`.

The objects come from `extension_api.select_objects`, as for the audit log
triggers.

## colorFigures

Started from a diagram: gives the figures selected there the colour `color`
(`#RRGGBB`, default `#FF0000`), through `extension_api.edit_diagram`.
