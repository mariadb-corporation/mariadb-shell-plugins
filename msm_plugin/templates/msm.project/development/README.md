# Database Schema Development

This folder contains the database schema CREATE script currently under development.

## File Name Format

The database schema development file consists of 3 components.

- The name of the database schema, with spaces replaced by underscores and characters not commonly used in filenames removed.
- The `_next` suffix, which indicates that the next version of the database schema is being developed.
- The .sql file extension

```txt
<schema_name>_next.sql
```

Note that the current development version is not part of the filename. The version information is only added when a release is prepared.

## Schema Snapshot

`schema_definition.json` is msm's snapshot of the schema objects the development script defines, with where each one is written. msm makes it from the CREATE statements and checks schema edits against it; do not edit it by hand. Keep it under version control with the script. If it is deleted, `msm.updateSchemaDefinition` makes it again.

Copyright (c) 2025, Oracle and/or its affiliates.
Copyright (c) 2026, MariaDB plc.
