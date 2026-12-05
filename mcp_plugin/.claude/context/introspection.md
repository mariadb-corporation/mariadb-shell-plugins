# The introspection tools

`db.list_schemas`, `db.list_objects`, `db.get_object_details` and
`db.get_schema_columns`, and the INFORMATION_SCHEMA SQL behind them.

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). Running SQL is in
[db-tools.md](db-tools.md).

## Architecture / key decisions

- **Introspection tools** (committed in 3482634a; all sync, all built on the user's own
  SQL — the queries came from the user verbatim, only parameterized; do NOT "improve" them
  without asking):
  - `db.list_schemas(connection_id)` -> `_LIST_SCHEMAS_SQL` over I_S.SCHEMATA. Returns a
    bare LIST of `{schema_name, schema_type, schema_comment}` (lowercase aliases — the
    USER renamed them from upper case), not the full `_serialize_result` envelope, since
    a fixed SELECT has no useful affected-rows/warnings. `schema_type` is computed in SQL
    (System Schema / System Information Schema / User Schema) and is ALSO the first
    ORDER BY key, so rows sort by LABEL TEXT -> user schemas come LAST. Intended.
    MRS metadata schemas (several per server, any prefix/postfix) are System Schema by
    the shell's own rule: name holds `mariadb_rest_service` once, prefix starts with a
    letter or `_`, postfix with `_`, and the schema has the `msm_schema_version` view;
    look-alike user schemas stay User Schema. `performance_schema`/`sys` are still
    labelled User Schema (Next steps 7).
  - **Paging** (asked for by the extension's Connections view, 2026-12-01): both list tools
    take `limit` (None = all, else >= 1) and `offset` (>= 0, needs a limit), list_schemas
    also `include_system_schemas` (False keeps `User Schema` rows). `_paged_listing` keeps
    the user's query verbatim and wraps it (`SELECT * FROM (<query>) AS listing [WHERE]
    ORDER BY <the query's sort columns>, CAST(<name> AS BINARY) LIMIT ? OFFSET ?`): the
    filter runs before the LIMIT, a derived table's ORDER BY is dropped so the wrapper sorts
    again, and the binary tiebreak keeps names equal under the collation (case only) from
    overlapping or skipping between pages. Without limit and filter the query goes out
    unchanged. Every listing query ends its ORDER BY with `CAST(<name> AS BINARY)` (user's
    decision 2026-12-01, the one change to the verbatim queries), so unpaged and paged
    lists agree for case-only twins; the LIKE in `_LIST_SCHEMAS_SQL` keeps its `\_` (checked:
    MariaDB keeps `\` as LIKE's escape under NO_BACKSLASH_ESCAPES, test_db_sql guards it).
    The sort keys are data next to the queries (`_LIST_SCHEMAS_SORT`,
    `_LIST_OBJECTS_SORT`; keep them in step with the queries' ORDER BY). limit/offset go
    through `_check_paging` like db.execute_sql's (same messages; an offset of 0 counts as
    none), plus limit >= 1. Still a bare list: a page shorter than limit is the last. OFFSET, not a
    keyset cursor: I_S is materialized per query either way, and list_schemas sorts by a
    computed label first, so a cursor would be a pair.
    `name_prefix` (both tools; None/"" = no filter): plain text, the server escapes it
    (`_like_prefix`: `!`, `%`, `_` with `!`) and matches `LOWER(name) LIKE LOWER(?) ESCAPE
    '!'`, so case is ignored whatever the collation and lower_case_table_names (accents too,
    as the I_S general_ci collation compares them: user's decision 2026-12-01), before the
    page and AND-ed with the system filter. The escape is `!`, not `\`: under
    NO_BACKSLASH_ESCAPES the literal `'\\'` is two characters and the query fails.
  - `db.list_objects(connection_id, schema_name, object_type="table", limit, offset,
    name_prefix, object_names)` -> ONE query for one type, "all" or a list of types (the
    latter two for mariadb-lsp's catalog): `_list_objects_sql(types, schema)`
    returns (sql, params), a UNION ALL with one SELECT per `_ObjectSource` (NamedTuple:
    I_S table, name/schema/kind/comment columns). `_OBJECT_TYPES` maps each type to its
    source + kind values, so table+view+sequence share one TABLES read (CASE
    TABLE_TYPE) and function+procedure one ROUTINES read. Sequence data types come from
    a second query, `_sequence_types()`: I_S.SEQUENCES by `SEQUENCE_NAME IN (...)` for
    the sequences of the page only (opens just those; by schema alone it opens every
    table of the schema), skipped on error 1109 (servers before 11.5 have no
    I_S.SEQUENCES: a SEQUENCES branch in the UNION failed the whole "all" listing
    there). `_object_row(row, typed, sequence_types)` keeps `name`, `type` (only for
    "all"/a list), `comment` (table/view), `datatype` (sequence, where reported). Sorted by name, name bytes, then type (`tie_break` of `_paged_listing`);
    limit/offset/name_prefix/object_names apply to the whole list. `object_names` (at
    most `_LIST_OBJECTS_NAMES_MAX`, [] -> [] without a query) is `LOWER(name) IN
    (LOWER(?), ...)` in the wrapper. Every source's schema column is an I_S lookup
    column (EXPLAIN "Scanned 1 database"): TRIGGERS by `EVENT_OBJECT_SCHEMA`, as
    `TRIGGER_SCHEMA` scans every schema's .TRG files (all trigger queries of the plugin
    code here and in msm live_schema were switched; some msm test queries still use
    it). Argument types are checked by the SDK's pydantic
    model, not by hand. An older plugin refuses "all" with the tool error "'all' is not
    a supported object type. Supported types are: table, view, ...".
    **mariadb-lsp builds against this interface** (it detects "all" by that refusal or by
    rows without `type`, and pages with limit/offset/name_prefix): keep the argument
    values, the row members, `type`'s spelling and the order (name, name bytes, type)
    stable; `datatype` is optional for it.
  - `db.get_object_details(connection_id, schema_name, object_name, object_type="table")`
    -> `{"basic": {schema, name, type, comment}}` for every type, plus per type:
    table -> `columns`+`constraints`+`references`; view -> `columns` only;
    function/procedure -> `parameters` (name, mode, datatype, parameter_default) +
    `returns`; sequence/trigger/event -> a single-row `details` dict.
  - `db.get_schema_columns(connection_id, schema_name, object_names=None, limit=None,
    offset=0)` -> `{schema, objects: [{name, type (table|view), comment, columns,
    keys, foreign_keys}], has_more_pages (with limit only)}`. For the language server's
    catalog: one call per schema instead of one get_object_details per table. Three
    `_SCHEMA_*_SQL` queries, each over ONE information_schema table filtered by equality
    only: a join between information_schema tables, a NOT IN or a collation-changing
    COLLATE makes the server open every table on the server. Key types come from the
    name (`PRIMARY` is the primary key), not from TABLE_CONSTRAINTS. Paging and
    `object_names` pick the objects in Python; for a subset of at most
    `_TABLE_LOOKUPS_MAX` objects `_schema_lookup()` adds `AND TABLE_NAME = ?` per table
    (one UNION ALL through `_union_rows`), so only those tables are opened; otherwise the whole schema is read
    (TABLE_NAME IN (...) would not narrow it). Matched up in `_schema_columns()`.
    Columns share `_COLUMN_FIELDS` with get_object_details; key columns share `_KEY_COLUMNS`, `_name_key` and `_group_rows` with its relations; `_TABLE_TYPES` is the one list of a table's TABLE_TYPEs. Incoming foreign keys from
    other schemas are deliberately left out (would need a lookup per schema);
    `include_incoming` is the agreed later extension.
  - Shared plumbing: `_query_rows` (run + return rows), `_normalize_object_type`
    (case-insensitive validation against the `_OBJECT_TYPES` keys, used by BOTH
    list_objects and get_object_details), `_union_rows` (equality-filtered lookups as
    one UNION ALL round trip), `_name_key` (casefolded I_S name equality).
  - A table's `constraints`/`references` come from `_table_relations`: single-table
    I_S lookups (no joins: a join, NOT IN or a collation-changing COLLATE makes the
    server open every table) assembled in Python by `_assemble_constraints` and
    `_assemble_references`, with output identical to the old joined SQL.

- **INFORMATION_SCHEMA cost rules** (production servers hold thousands of schemas):
  every query names the schema by equality on a column the server looks it up by; check
  with EXPLAIN, whose Extra must say "Scanned 1 database", never "Scanned all databases",
  and measure with `FLUSH TABLES; FLUSH STATUS;` then `Opened_table_definitions`/
  `Opened_tables`. TRIGGERS' lookup column is `EVENT_OBJECT_SCHEMA`, not
  `TRIGGER_SCHEMA`. SEQUENCES has no schema lookup and opens every table of the schema
  unless filtered by `SEQUENCE_NAME` (= or IN). ROUTINES and EVENTS read
  `mysql.proc`/`mysql.event` (cheap). `db.list_schemas`' `msm_schema_version` EXISTS is
  a lookup by schema + table name, evaluated only for MRS-style names: cheap.

- **Introspection SQL gotchas that are baked in on purpose**:
  - `table` listing uses `TABLE_TYPE IN ('BASE TABLE', 'SYSTEM VERSIONED')` — system
    versioned tables have their OWN TABLE_TYPE and would otherwise vanish. Sequences and
    views have their own types, so they drop out by themselves.
  - `INFORMATION_SCHEMA.SEQUENCES` is **MariaDB 11.5+**. db.list_objects lists sequences
    from I_S.TABLES and adds their data type only where SEQUENCES exists;
    db.get_object_details of a sequence has no fallback for older servers (would need
    I_S.COLUMNS on `next_not_cached_value`).
  - A routine's RETURNS clause is the `ORDINAL_POSITION = 0` row of I_S.PARAMETERS (no
    name, no mode) -> split into `returns`, excluded from `parameters`. Procedures have
    no such row, so `returns` is None. Return type comes from PARAMETERS, NOT from
    `ROUTINES.DTD_IDENTIFIER` — one source, one documented rule.
  - Triggers have NO comment column anywhere in the information_schema, hence
    `SELECT NULL as comment` in `_OBJECT_BASIC_SQL["trigger"]`.
  - Existence check is "no `_OBJECT_BASIC_SQL` row" (works for all 7 types and catches a
    type mismatch, e.g. asking for a table as a sequence), NOT "no columns".

- **Deliberate changes to the user's supplied SQL** (each flagged to and left standing by the
  user):
  - (The two bullets below and T9 describe the old joined constraints/references SQL;
    `_assemble_constraints`/`_assemble_references` keep the same rules.)
  - constraints query needed `AND tc.TABLE_NAME = kcu.TABLE_NAME` — constraint names are
    unique per TABLE, not per schema, so joining on schema alone makes every table's
    `PRIMARY` match every other table's PK columns. Test pins this (two PK tables in the
    schema, `items` must report exactly one constraint row).
  - dropped the columns query's dead `LEFT OUTER JOIN` on KEY_COLUMN_USAGE: nothing was
    selected from it and it can duplicate a column that sits in two FKs. Restore with
    DISTINCT if fields from it are ever needed.
  - also added `ORDER BY tc.CONSTRAINT_NAME, kcu.ORDINAL_POSITION` for determinism.
  - **T9: a reference's columns (formerly the four aggregates in `_OBJECT_REFERENCES_SQL`) are ordered by
    `k.ORDINAL_POSITION`** — the column's place in the FOREIGN KEY. The user asked for
    `c.ORDINAL_POSITION` (its place in the TABLE); that was flagged as the wrong ordinal, with
    the measurement below, and the user said commit. Do not switch it back.

## Gotchas / things not to repeat

- **`db.get_object_details` does NOT return a `constraint_name` on a reference row.** The
  constraint is `reference_mapping["constraint"]`, and it is `<schema>.<name>`, not the
  bare name. The row's own keys are `position`, `name`, `ref_column_names`,
  `reference_mapping`, `table_schema`, `table_name`. Cost one failing assertion in the e2e
  test, on a `KeyError`.
