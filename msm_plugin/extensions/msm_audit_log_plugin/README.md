# msm_audit_log_plugin

An [MSM extension](../../docs/extensions.md): for an MSM schema project it
writes triggers that log every change of the schema's tables into an
`audit_log` table.

```python
msm.runExtension("msmAuditLog.generateTriggers")
msm.runExtension("msmAuditLog.generateTriggers", objects={"tables": ["orders", "customer"]},
                 options={"row_id_type": "BIGINT"})
```

```sh
mariadb-shell -- msm run-extension msmAuditLog.generateTriggers --schemaProjectPath=shop.msm.project
```

What it does:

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

It comes with msm_plugin, which loads it from here. `audit_log.py` builds the
SQL from a schema snapshot and imports nothing of the shell.
