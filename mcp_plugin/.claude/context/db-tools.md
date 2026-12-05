# The db tools

`db.execute_sql` and `db.execute_sql_script`, the per-statement script
results the VS Code extension reads, the three introspection tools and the
SQL behind them.

Part of [PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). Connecting and session
handling are in [connections.md](connections.md).

## Architecture / key decisions

- **Every result set of a statement is read, into `result_sets`** - a
  list, ALWAYS present on a statement that ran (empty for one that returns
  no rows), each `{columns, rows, column_metadata?, has_more_pages?}`.
  `_serialize_result` loops `result.next_result()`, `_read_result_set`
  reads one; a CALL returns one set per SELECT the procedure runs, then a
  status with none. `getattr` guards `next_result` for results that have
  none. Statement-level fields (`affected_items_count`, `warnings*`,
  `statement_index`, `execution_time`, `session_restarted`) stay at the
  top. **Decided in review of PR #30 (Rene):** this replaced top-level
  `columns`/`rows` + `additional_result_sets` ("just return an array").
  Released shells still send the old top-level `columns`/`rows`; the
  extension normalizes both in `normalizeStatementResult`.
- **Column metadata** (`column_metadata=True` on both tools, default
  False so LLM callers stay lean; the extension always sets it). One dict
  per column, in the order of `columns`, with just `type` and `flags`
  (`_column_metadata`). **Trimmed in Rene's approving review:** it used to
  carry every Column getter (`column_label`, `length`, `schema_name`, ...)
  via a `_COLUMN_METADATA_GETTERS` table; nothing read them. `type` is
  `get_type().data` - the `mysql.Type` name,
  `INT`/`BIGINT`/`STRING`/`BYTES`/`JSON`/`GEOMETRY`/... (NOT the
  `<Type.INTEGER>` its `str()` prints: that differs, and parsing it is
  what the review objected to). `flags` is `get_flags()` split into a
  list. **Decided in review:**
  the MCP layer interprets nothing - no invented `BLOB` type. Measured on
  12.3: BINARY, VARBINARY, every BLOB AND VECTOR are `BYTES`; the `BLOB`
  flag marks the blobs but also TEXT (`STRING`), JSON and GEOMETRY, and
  nothing tells a VECTOR from a VARBINARY. Values are unchanged: binary
  still comes as hex.

- **Text grid output** (2026-10-19, PR #59, follow-ups in #62 and #63):
  `output_format: Literal["json", "table"] = "json"` on `db.execute_sql`
  and `db.execute_sql_script`, so an agent can show a result to the user
  as the mariadb client prints it. `table` replaces each result set's
  `columns`/`rows` with `table` (the grid) and `row_count`;
  `has_more_pages` stays, and `column_metadata` stays only if asked for.
  The grid is drawn AFTER `_page_result`, so the extra paging row is never
  in it, by `_text_grid`. Its cells are made in `_read_result_set(grid=True)`
  from the RAW values (rows become lists of cell texts, `columns` the labels
  as sent - `id | id`, not the JSON `id_2` - plus `align_right`), because
  only there is a binary value still bytes. Verified cell for cell against
  `mariadb --table --binary-as-hex` on 12.3 (2026-10-19, a 21-column query
  and 34 doubles): alignment by the `NUM` flag (INT, DECIMAL, DOUBLE, FLOAT,
  YEAR, NULL, TRUE; not BIT); bytes -> `0x` + upper-case hex; BIT -> `0x`
  hex padded to the column's bytes (`get_length()`, BIT(16) 5 = `0x0005`);
  a bool 1/0; FLOAT/DOUBLE through `_double_text`, a port of the server's
  `my_gcvt` at its field width (shortest digits, f format while the decimal
  point is within 15 places: `1e15`, `0.00001`, `0.000000000000001`,
  `1e-16`; Python's repr gives `1e+15`, `1e-05`); DATETIME/TIME with the
  column's `get_fractional_digits()` (`00:00:00.000`). Deliberately NOT as
  the client: a NULL binary/BIT value is `NULL` (the client prints a bare
  `0x`), a tab is escaped (the client prints it raw). Escaped in labels and
  values: `\\` `\n` `\r` `\t` `\0`, every other C0/DEL/C1 control as `\xNN`,
  U+2028/2029 and the bidi embeddings/overrides/isolates (U+202A-202E,
  U+2066-2069) as `\uNNNN`. A ZEROFILL column is padded whatever its
  numeric type (INT, DECIMAL, FLOAT, DOUBLE). A wide (East Asian W/F) character counts two
  cells, categories Mn/Me/Cf none. A set without rows still shows its
  header (the client would print "Empty set"). Both tools go through
  `_shape_result` (serialize, cut the page, draw), so the order lives in one
  place. An unknown value is refused by the SDK's argument model, from the
  Literal; a direct call (the stub tests) gets json. The result stubs the
  tests share are `helpers.MultiSetResult` (a column is a `MetadataColumn`
  or a plain label) / `MetadataColumn`, and `helpers.TableSession` (one
  column, honours the paging LIMIT/OFFSET); the db
  tools over a stub session are `helpers.stub_db_tools(monkeypatch,
  make_session)` (yields `sql`, `script`, `opened`), the tool recorder
  `helpers.ToolRecorder`.
  Tests: `test_db_format.py`, plus two real-server grids in `_db_flow`.
  **TIME outside 00:00-23:59** (negative, or up to 838:59:59): released
  shells cannot fetch it (`fetch_all()` raises `Invalid date value` /
  `Valid hour range is 0-23`, json mode too). Fixed on mariadb-shell
  `wip/time-out-of-day-range` (`5f5883393`, pushed, no PR yet): such a
  value comes to Python as a `datetime.timedelta`, a time of day stays a
  `datetime.time`. `_time_text` writes a timedelta as the server does
  (`-838:59:59.00`, `-00:30:00`, the column's fractional digits) in the grid
  AND in json (where `str()` would say `-1 day, 11:59:59.750000`); the grid
  was identical to `mariadb --table` on a sandbox. Since the commit "json writes every DATETIME, ..." (user's
  call, 2026-10-19) json writes EVERY DATETIME/TIMESTAMP/TIME value that
  way (`2026-01-01 00:00:00.000` for DATETIME(3), `10:20:30.50` for TIME(2)),
  not with `str()` (`...:30.500000`), so a column has one form. DATE stays
  `str()`, which is already the server's form.
- **A transaction a failed script opened is rolled back** (2026-11-23, issue
  #125, branch `fix/issue-125-script-rollback`). A statement that fails
  inside a transaction does not end it, and the session is kept for the next
  call, so `START TRANSACTION; INSERT ...; <failing INSERT>` used to leave
  the first insert pending and its locks held until the idle timeout - and a
  later DDL on the connection would commit it implicitly. Reproduced on
  13.1.1. Now `db.execute_sql_script(rollback_on_error=True)`:
  - **The state comes from `session.in_transaction()`**, a shell API added
    for this (mariadb-shell PR #157, `ClassicSession.inTransaction()`).
    After a statement that SUCCEEDED it reads the `SERVER_STATUS_IN_TRANS`
    flag of the reply, no query; after an ERROR reply (no status in it) it
    sends `DO 0` and reads the flag of ITS reply (not `SELECT
    @@in_transaction`, which MySQL servers do not have; `DO 0` touches no
    table, so it opens nothing itself), since a failed first statement under
    autocommit=0 opens a transaction the flags cannot show (measured by the
    shell session), and a deadlock has ended one. A lost connection raises
    (-> None here). **User's call, after review:** the first version of this
    fix sent `SELECT @@in_transaction` before EVERY script, which cost a
    round trip and replaced the session's diagnostics, so a script opening
    with `SHOW WARNINGS`/`FOUND_ROWS()`/`ROW_COUNT()` about the previous call
    saw the probe's. Left: after a failed call the next read does query, so
    a failed statement's warnings/errors are gone for a later `SHOW
    WARNINGS` - rollback_on_error=False avoids even that.
  - Read once before the first statement (`open_before`; a just-reopened
    session has none) and after each failure. Only a failure INSIDE a
    transaction leads to settling (**user's call**: with
    `stop_on_error=False`, `DROP TABLE missing; START TRANSACTION; ...`
    leaves the script's later transaction open on purpose). Likewise once a
    later statement SUCCEEDS with no transaction open (the script ended the
    failed one itself), the failure is forgotten, so `START TRANSACTION;
    <fail>; ROLLBACK; START TRANSACTION; ...` keeps its second one open
    (read from that statement's reply, no query).
  - `_settle_transaction` after the loop: open now and not before:
    `ROLLBACK`, `transaction_rolled_back: true` on the LAST entry. Open
    before too: the CALLER's (opened in an earlier call, e.g. the extension's
    editor), left alone, `transaction_open: true` - **user's call**, rolling
    back any open one would throw away deliberate work. Not open: nothing.
    ROLLBACK refused (XA ACTIVE): `rollback_error`. A state that cannot be
    read (None: closed or lost session - `mysqlsh.DBError`/`mysqlsh.Error`,
    and "Not connected.", which the shell raises as a RuntimeError) rolls
    back nothing and is logged. Any OTHER exception is raised: a shell or
    stub without `in_transaction()` must not quietly switch the fix off
    (`helpers.TableSession` answers False).
  - Known edge, left: a script that COMMITs the caller's transaction and
    opens its own, then fails, has it reported as the caller's
    (`transaction_open`), since only the state before the script is known.
    `in_transaction()` is right after `run_sql()` even with the rows
    unfetched (the shell reads the whole reply first).
  - Under `autocommit=0` even a SELECT on InnoDB opens a transaction
    (measured), so the script's statements count as opening it.
  - Settled BEFORE `report_sql_mode`'s read.
  - `rollback_on_error=False` (**user's request**, for the extension, which
    may track the state itself): no rollback, no keys - the behaviour before
    #125. A plugin before this drops the unknown argument.
  - `db.execute_sql` is unchanged (a single statement under autocommit=0
    can leave one open too; out of the issue's scope).
  - Tests: the transaction block of `test_db_script.py` (the recording stub
    keeps `transaction` and answers `in_transaction()`) and
    `_transaction_flow` in `test_db_sql.py` against the real server,
    including `ROW_COUNT()` of the previous call surviving into a script and
    a failed FIRST statement under autocommit=0. Needs a shell with #157.
- **MSM SOURCE directives are expanded** by `db.execute_sql_script` (and the
  `sql` tools): see [source-includes.md](source-includes.md).

- **Splitting under ANSI_QUOTES, and reporting the sql_mode** (2026-10-12,
  for the VS Code extension, branch `wip/vscode_syntax_highlighter`).
  `db.execute_sql_script(ansi_quotes=False, report_sql_mode=False)`.
  `ansi_quotes` goes to `mysqlsh.mysql.split_script(sql_script,
  {"ansiQuotes": ...})`, so `"..."` is split as the identifier the server
  reads under ANSI_QUOTES: no backslash escapes, only `""`. Without it,
  `SELECT "a\"; SELECT 1;` is ONE unfinished string statement to the
  shell's splitter and two to the server. `report_sql_mode` puts
  `ansi_quotes` (how it was split) and `sql_mode` (`SELECT @@sql_mode`
  after the last statement, same session) on the LAST entry; `sql_mode` is
  left out, and logged, if the read fails, and a script of only comments
  has no entry to carry either. Both are opt-in, so other callers neither
  pay the query nor see new keys, and the existing stubs that assert the
  exact statements a script sent are untouched. The extension always
  sets `report_sql_mode` and reads the missing `ansi_quotes` echo as an
  older plugin, which ignores an unknown argument without complaint (the
  MCP SDK's pydantic argument model drops extra fields). Tests at the end
  of `tests/unit/test_db_script.py`; the recording stub answers
  `SELECT @@sql_mode` and fails what is in `fail_on`.

- **Paging** (2026-09-25, for the VS Code extension's result pages):
  `db.execute_sql_script(limit=)` and `db.execute_sql(limit=, offset=)`.
  `_limit_statement` appends `\nLIMIT n [OFFSET m]` (own line, so a
  trailing `--` comment cannot swallow it) to a statement whose first word
  is SELECT or WITH, judged on `_top_level_words` - a small scanner that
  steps over strings, backtick identifiers and all comments and reports
  each word with its paren depth. Left AS WRITTEN: anything else; a WITH
  with a top-level INSERT/UPDATE/DELETE/REPLACE (or no SELECT); and any
  top-level LIMIT, FETCH, OFFSET (limits itself already), INTO, PROCEDURE,
  LOCK, FOR UPDATE / FOR SHARE (LIMIT must come BEFORE those, so appending
  is a syntax error). `FOR SYSTEM_TIME` is not a locking FOR and is limited.
  - `_run_limited` sends `limit + 1` rows' worth; `_page_result` drops the
    extra row and sets `has_more_pages` (true/false) on `result_sets[0]` -
    a limited statement is a SELECT, which has exactly one set. The key is
    present ONLY when the limit was applied - that is how a client knows
    it can page. snake_case like every other key on this wire.
  - A limited statement refused with **1064** is re-run as written: a
    syntax error means nothing ran, so it cannot take effect twice. Any
    other error is NOT retried.
  - `_check_paging`: non-negative ints only (a JSON `true` is refused), and
    an offset needs a limit - refused before the session is touched.
  - Tests: `test_db_paging.py` (the scanner and the rules, table-driven;
    the tools over a stub session that honours LIMIT/OFFSET), plus a block
    in `_db_flow` against the real server proving every limited form is
    accepted WITH the LIMIT and the skipped ones still run.

- **SQL exec**: `db.execute_sql` = single statement (+ optional `?` params, one result
  dict). `db.execute_sql_script` = multi-statement via `mysqlsh.mysql.split_script()`,
  returns a LIST; accepts `sql_script` XOR `file_path` (file must be an allowed path).
  `sandbox.deploy` port REQUIRED int on all 7; `ssl=False` default.

- **Warnings come back with their texts, and the count is read at the right moment**
  (2026-09-22, for `code_ext`, which shows one row per warning under the statement that
  raised it):
  - `_serialize_result` reads `result.warnings_count` **after** `fetch_all()`, not
    before. It is `mysql_warning_count`, which for a statement returning a result set is
    not final until that set has been consumed — read first, it answered **0 for every
    SELECT**, however many warnings the statement went on to report. A statement with no
    result set was always right, which is why this survived so long. Verified against a
    real server in `test_db_sql.py`'s `_db_flow`: `SELECT CAST('not-a-number' AS
    UNSIGNED)` reports 1, code 1292.
  - `_serialize_warnings(result)` adds `warnings`: one dict per warning with `level`,
    `code` and `message`, exactly as `SHOW WARNINGS` reports them. Present only when
    there are any, so a client can skip the key.
  - Fields are read **by ATTRIBUTE** (`warning.level`). A warning comes back as a shell
    `Row`, the same type a query result row is, and subscripting one takes the sequence
    path — `warning["level"]` raises `sequence index must be integer, not 'str'`. That
    is the opposite of the surrounding code, which reads result rows by POSITION for its
    own reason (a label cannot reach the second of two columns sharing one).
  - `get_warnings` is looked up with `getattr` and missing means no texts, so a shell
    that predates it still reports the count. That also keeps this safe to ship without
    the extension, and the extension safe to ship without this.

- **Script results carry their position, their time, and their own failure**
  (2026-09-20, for the VS Code extension in `code_ext`, which cannot work any of it out
  from the outside — the whole script is ONE call):
  - `_serialize_result(result, session_restarted=, statement_index=, execution_time=)`.
    Both new args are optional and omitted from the output when not passed, so
    `db.execute_sql` (one statement, nothing to count) is unchanged. `execution_time` is
    seconds, `round(..., 6)` — the digits a float carries past that are clock noise.
  - **A failing statement no longer RAISES.** Its entry carries `error` (the message) and
    `statement` (the text, `_abbreviate`d to 2000 chars) INSTEAD of a result set, and the
    entries for everything that already ran are returned with it. That is the point: a
    script is NOT a transaction, and the old behaviour threw away the record of what had
    already taken effect. Callers must check every entry for an `error` key — the docstring
    says so in capitals, because an LLM client sees `isError: false` on the tool result.
  - `stop_on_error: bool = True`. True ends the script at the first failure (fewer entries
    than statements means it stopped early); False attempts every statement, one entry per
    statement, error or not. Default True: a script whose later statements build on its
    earlier ones must not plough on.
  - The failure is `general.log_event`'d with the statement index and the client
    (`describe_client`, never the connection id) before being returned, so the server log
    still shows it.
  - `statement_index` is `enumerate()` over the non-empty pieces the splitter returned —
    NOT `len(results)`, which is what it used to be. The two only agree while every piece
    produces an entry, and a comment-only piece does not (next bullet).
  - **A whole-line `--`/`#` comment is NOT run** (2026-09-20). The shell's splitter returns
    one as a statement of its own — see the `split_script` gotcha — and the server ACCEPTS a
    comment-only query (OK packet, 0 columns) rather than rejecting it, so `-- a note`
    before a query used to run and report a result of its own. `_is_comment_only()` filters
    them in the loop. It still **takes up a `statement_index`**, deliberately: a caller
    pairs results with the statements it split for itself by that number, and renumbering
    would move every result after a comment onto the wrong statement. Keeping the numbering
    is also what makes this safe to ship WITHOUT the extension: an unpatched `code_ext`
    keeps pairing correctly and simply stops seeing the phantom row.
  - `_is_comment_only()` tests only for a leading `#`, or `--` before whitespace/end. That
    is enough BECAUSE the splitter only splits out a comment that OPENS a statement, and
    the range it returns ends at that line — so a piece that starts with one is a piece
    that is nothing else. Verified against the real splitter: `SELECT 1\n-- mid\nFROM
    dual;` stays ONE piece, `/*!40101 ... */` and `/*+ ... */` (both of which DO carry SQL)
    are never split out, and `SELECT 1--2` is arithmetic.
  - Tested in `test_db_sql.py`'s `_db_flow`: `statement_index`/`execution_time` on every
    entry of the happy script; a duplicate-key script under the default (2 entries, the
    second carrying `error`, `statement_index` 1, no `rows`) plus a follow-up SELECT
    PROVING the first insert really survived; then the same script with
    `stop_on_error: False` (3 entries, the third succeeding after two failures); and a
    leading-comment script against the real server (ONE entry, `statement_index` 1).
    `test_db_script.py` covers the splitting on a recording stub session — what reached the
    server, not what the server made of it.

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
    latter two for mariadb-lsp's catalog, 2026-12-05): `_list_objects_sql(types, schema)`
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

- **REST SQL** (commit 0e97c9e9): `db.execute_sql` can run MRS REST SQL (e.g.
  `CONFIGURE REST METADATA`) because `rest_plugin` registers a shell SQL handler
  (`@sql_handler("MRS", prefixes=...)`, prefixes incl. "CONFIGURE REST ") that intercepts
  `session.run_sql`. Requires rest_plugin loaded in the server subprocess (symlinked by
  run_tests). antlr4 (MRS parser dep) is bundled in mariadb-shell.

## Current state

- Shell fns: `mcp.info`, `mcp.version`, `mcp.setup`, `mcp.startServer` (options: `host`,
  `port`, `transport`, `function_groups`, **`allowed_hosts`**).

- Tools: **31 total**, in 4 groups. migrator.* (**4**: `set_config`, `plan`, `run`,
  `resume`) — registered ONLY where the tooling is installed, see the migration bullet
  under Architecture. db.* (**8**: `list_connections`, `connect`, `list_schemas`, `list_objects`,
  `get_object_details`, `execute_sql` (+ `limit`/`offset`), `execute_sql_script` — now
  with `stop_on_error`, `limit` and per-statement `statement_index`/`execution_time`/
  `error`, `result_sets` (each with `has_more_pages` when limited) and
  opt-in `column_metadata` — `close`),
  msm.* (path-guarded, async; those that need a connection are gated on the db group,
  see server.md "Cross-group dependency mechanism"),
  sandbox.* (7, `sandbox_dir`-guarded, async, port required).

- The three introspection tools (`db.list_schemas`, `db.list_objects`,
  `db.get_object_details`) are COMMITTED (3482634a, pushed).

## Files that matter

- tests/unit/test_db_sql.py -> single `_db_flow` coroutine over ONE stdio session:
  connect -> execute_sql (incl. a DECIMAL/DATETIME serialization check and T8's two
  columns sharing one label) -> execute_sql_script (inline + file + denied + the
  statement_index/execution_time metadata + a failing script under both stop_on_error
  modes) ->
  list_schemas -> creates one object of EVERY type in a throwaway schema (incl. a
  system-versioned table, a sequence, a trigger, an event, an `orders` table with an FK
  to `items`, and T9's `pairs`/`pair_refs` whose composite FK is declared out of table
  order) -> list_objects (all 7 types + default + case-insensitivity + bad type +
  unknown schema + "all"/type lists with pages, prefix and object_names) -> get_object_details (table both FK directions incl. the composite
  key's column order from both sides, view, function, procedure, sequence, trigger,
  event, plus not-found errors) -> DROP SCHEMA -> close. **The object script's statement
  count and the table-listing order are asserted, so adding a table to the flow means
  updating both.**

- lib/msm_functions.py, lib/sandbox_functions.py -> async tools w/ `ctx: Context`;
  msm_functions also holds the db-group-gated `msm.deploy_schema`, `msm.online_alter_table`
  and the live schema import (`msm.list_live_schema_objects`, `msm.import_live_schema` as a
  task; see msm_plugin's PROJECT_CONTEXT "Live schema import") and comparison
  (`msm.compare_schema`, sync, read-only; its project-only comparisons need no connection, but it is
  registered with the db group as its default sides do; "Live schema comparison" there).

## Gotchas / things not to repeat

- **A column's type name is `get_type().data`, never `str(get_type())`.** The
  `str()` form prints `<Type.INTEGER>`, while `.data` (and `dir(mysql.Type)`) says
  `INT` - parsing the string reported names the shell does not use, and was
  flagged in the PR #30 review. To probe metadata by hand: `mysql` is the global
  in `--py` (not `mysqlsh.Type`), and the local Homebrew server opens with a
  dict, `shell.open_session({"scheme": "mariadb", "user": "mzinner", "socket":
  "/tmp/mysql.sock", "password": ""})` - a socket URI was refused.

- **`db.execute_sql_script` returning a failure instead of raising is a CONTRACT CHANGE,
  and a quiet one.** The tool result's `isError` is now `false` for a script that failed:
  the failure lives in an entry's `error` key. An LLM client that only looks at `isError`
  will read a failed script as a success — which is why the docstring says, in capitals,
  to check every entry. If this ever needs revisiting, the alternatives both cost more
  than they give: raising again throws away the record of what already ran (a script is
  not a transaction, so that record is the useful part), and returning a top-level
  `{ok: false, results: [...]}` envelope would break every existing caller of a tool whose
  contract is "a LIST, one entry per statement".

- **`db.get_object_details` does NOT return a `constraint_name` on a reference row.** The
  constraint is `reference_mapping["constraint"]`, and it is `<schema>.<name>`, not the
  bare name. The row's own keys are `position`, `name`, `ref_column_names`,
  `reference_mapping`, `table_schema`, `table_name`. Cost one failing assertion in the e2e
  test, on a `KeyError`.

- **The shell already returns DECIMAL and DATETIME as STRINGS.** Verified: a
  `CAST(2 AS DECIMAL(10,2))` arrives as `'2.00'`, and I_S.SEQUENCES `START_VALUE` /
  `INCREMENT` as `'1'`. So `_serialize_result` needs NO numeric conversion — a
  `numbers.Number -> int/float` branch was written, proven unreachable, and REMOVED. Do
  not re-add it. What is left is bytes -> hex plus a `str()` guard for anything exotic
  (that guard is the single uncovered line in db_functions.py; it is insurance against a
  serialization crash killing a tool call, not a code path the tests exercise). Making
  decimals into JSON numbers would need CASTs in the individual queries (and
  `CAST(... AS SIGNED)` would mangle an UNSIGNED sequence past 2^63) or numeric-string
  sniffing, which would silently reinterpret genuine VARCHAR data. Don't.

- **run_sql rejects multi-statement** (1064) — split via `mysqlsh.mysql.split_script`, and
  don't leave a trailing `;` on single-statement SQL constants.

- **`split_script` returns a whole-line comment as a STATEMENT.** `-- a note\n\nSELECT 1;`
  comes back as `["-- a note", "SELECT 1"]`. That is the C++ `Sql_splitter::next_range()`
  (`mysqlshdk/libs/utils/utils_mysql_parsing.cc`, the `case '#'` and `case '-'` branches:
  *"if the whole line is a comment return it"*), which is right for the interactive shell —
  its line editor has to echo comment lines. The splitter DOES mark them, with an empty
  delimiter, but `split_sql()` keeps only `std::get<0>(p)` and throws the delimiter away,
  so nothing survives the `mysqlsh.mysql.split_script` boundary. Every consumer in the
  shell has this (`mysqlshdk::mysql::execute_sql_script`, `dump_loader`) — the real fix is
  a `skipComments` option on `splitScript`, which would cost a shell release and a
  `MINIMUM_SHELL_VERSION` bump, so `db.execute_sql_script` filters on this side instead.

- **REST SQL / MRS session duplication**: MRS runs metadata DDL on a SECOND session so
  `USE x` etc. don't disturb the caller. `rest_plugin/lib/general.py` originally did
  `if "shell.Object" in str(type(session))` -> no-arg `shell.open_session()` = duplicate the
  GLOBAL session (carries password). The MCP db layer uses `shell.open_session(connection_data)`
  and sets NO global session -> that path raised "An open session is required when
  duplicating sessions". A native shell session has NO `.connection_options` attr (GUI-only)
  — only `get_uri()` (no password), so `open_session(session.connection_options)` fails with
  "unknown attribute: connection_options" and URI-reopen can't carry credentials. Landed as
  ca47b8c8 (reuse caller's session) then 82e18c4c (original code restored + a different
  workaround until `session.clone()` exists). Alternative never taken:
  `shell.set_session(session)` in db.connect.

## Next steps

6. (Optional, open questions raised with the user and NOT yet answered)
   - `object_type` is a plain `str` + `_normalize_object_type`, not `Literal[...]`; a
     Literal would publish the 7 values as a JSON-schema enum to clients but would reject
     `"Table"`.
   - the flag columns of `get_object_details` (`not_null`, `is_primary`, ...) and
     `to_many` inside `reference_mapping` stay 1/0 as the user's SQL produces them, not
     JSON booleans.
   - `interval_value`/`interval_field` of an event are raw, not composed into a readable
     schedule.
7. **`performance_schema` and `sys` are listed as user schemas.** `_LIST_SCHEMAS_SQL`
   names only `mysql` (and the MRS metadata schemas) as system schemas and
   `information_schema` as the information schema, so the two other schemas every server
   has come out as "User Schema" (as on `main`). Fix: add them to the `System Schema`
   branch of the `CASE`, with a case in `test_db_sql.py`.
