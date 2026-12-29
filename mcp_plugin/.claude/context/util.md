# The `util` function group: dumps and loads as background tasks

Every task runs the utility in a MariaDB Shell process of its own,
`mariadb-shell --json=raw --passwords-from-stdin --uri=<uri> -- util ...`, and
is followed with the `task.*` tools. Running it in the server's process on a
session of its own, through the `session` and `progressCallback` options of
mariadb-shell PR #73 (closed for this), let a crash of a utility take the
whole server down.

## Pieces

- `lib/tasks.py`: a thin layer over the shell's `mysqlsh.task_manager`, which
  holds the registry described below and is shared with the dba plugin's
  tasks; this module makes a task its client's and turns refusals into tool
  errors. The `task.get` / `task.list(task_type)` / `task.cancel` tools are in
  `lib/task_functions.py`, served with the util or dba group (see
  [dba.md](dba.md)).
  - A `Task` holds its status, stages, current progress, a deque of messages
    with sequence numbers and a `version` bumped on every change, and a
    `Condition` that waiting callers sleep on.
  - `start(work)` runs `work(task)` on a thread. That thread follows the shell
    process and feeds `on_event()`.
  - `cancel()` sets the flag and calls the canceller the work set with
    `set_canceller()`. A cancel that came before the canceller was set reaches
    it when it is set.
  - Tasks are bound to the client identity exactly as connections are
    (another client's id answers "no task").
  - At most `MAX_RUNNING_TASKS_PER_CLIENT` = 4 run per client. Finished tasks
    are kept 1 h, 100 at most, pruned on every lookup.
- `lib/util_process.py`: the shell process.
  - `shell_executable()`: `mysqlsh.executable`, which the shell sets to its
    own binary (`get_binary_path()`, in `python_context.cc`) when it starts
    its Python; since 2023, so every supported shell has it. Without it (a
    plain Python), `mariadb-shell` on PATH. `sys.executable` is the shell's
    bundled Python, not the shell.
  - `build_command()` follows `shell_cli_mapper.cc`; see "Command line" below.
  - `OutputParser` turns the JSON lines into the events `on_event()` takes;
    see "Output" below.
  - `ShellProcess` starts `<bundled python> -I util_watchdog.py <shell argv>`
    in a session of its own (`start_new_session`, or
    `CREATE_NEW_PROCESS_GROUP`). The environment has
    `MARIADB_SHELL_TERM_COLOR_MODE=nocolor`, so a copy's SRC:/TGT: prefixes
    carry no colour codes.
  - `run()` runs it, and on a crash starts it again where that resumes the
    work; see "Crashes" below.
- `lib/util_watchdog.py`: a script, not imported.
  - It starts the shell and writes the passwords to the shell's stdin.
  - It reads commands from its own stdin: `cancel` sends SIGINT (CTRL_BREAK
    on Windows).
  - An end of its stdin means the server is gone: SIGINT, then a kill 30 s
    later. `kill` ends the shell at once: killing the watchdog itself would
    leave the shell running.
  - Once the shell has ended it writes `{"mcpShellExit": {"returncode": n}}`,
    where n is negative for a signal.
  - Without it, a load would go on after a window reload beside the one the
    extension resumes. Where the shell has no Python, the shell runs
    directly, and `atexit` kills it.
- `lib/util_zip.py`: dumps in a single `.mariadb.dump.zip` file; see the
  section below.
- `lib/util_functions.py`: the 13 tools.
  - The nine start tools are async: `require_allowed_path` elicits. They:
    1. refuse `session`/`progressCallback`/`showProgress` in `options`;
    2. check the local paths (`_local_paths`): every URL with no scheme or a
       `file` one (any case, stripped as the shell's `strip_scheme` does),
       unless a bucket option makes the URLs prefixes, plus `progressFile`
       and the object storage config/credential files in every case. It
       skipped every `://` once, which let `file:///...` past the allow-list
       (found by `/security-review`, 2026-10-12);
    3. read the source's URI and password
       (`db_functions.connection_credentials`), and for a copy the target's
       connection data (`connection_data`), and build the command line once,
       via `anyio.to_thread`, so that a wrong connection or a value the
       command line cannot take fails the call itself;
    4. start the task.
  - `task.get` / `task.list` / `task.cancel` are sync, so `wait_ms` (at most
    30 s) blocks a worker thread, not the loop.
  - The group registers only alongside `db`.
  - Tool descriptions steer the agent (2026-10-21): `import_table` names
    the file formats it takes (CSV, TSV, JSON lines, every LOAD DATA
    format, local or object storage), its dialects and the mapping
    options, and says to use it instead of `LOAD DATA` through
    `db.execute_sql`, `mariadb-import` or generated INSERTs; `load_dump`
    says it takes only `util.dump` dumps; `export_table` says to use it
    instead of `SELECT ... INTO OUTFILE`. The server rule in
    `server.server_instructions` repeats that (an agent was loading CSV
    files through mariadb-dump and clients before). The nine start tools
    no longer say that `session`, `progressCallback` and `showProgress`
    are refused: the refusal's error says it, and the sentence cost nine
    times its tokens (the token trim of 2026-10-21, see server.md).
- **`util.dump` and `util.copy` take a required `scope`** (instance, schemas, tables; 2026-12-29),
  in place of six tools and without aliases. The task kinds (`dump_schemas`, ...), titles and
  results are those of before: the extension's `TaskKind` lists them. No destructive hint: both
  add, unless an option such as `dropExistingObjects` says otherwise.
- `db_functions.connection_credentials()` makes the check every session open
  makes (the URI is still configured). It refuses login (grant) connections:
  a process of its own would outlive the grant and skip the default role.
  They exist only in multi-tenant mode, which never serves `util`.
- `general.FUNCTION_GROUP_UTIL`: supported and in the defaults, never in
  `MULTI_TENANT_FUNCTION_GROUPS` (the user's decision, 2026-10-10).

## Command line (shell facts, checked on 2026-10-12)

- A list parameter takes every unnamed argument after it. So what follows a
  list is named: `--outputUrl`, or a copy's target as its connection
  attributes (`--user`, `--host`, `--port`, ...).
- `schema` is both a copy option and a connection attribute. The mapper
  wants `--options-schema` and `--connection-data-schema`; `util copy-* --help`
  lists the ambiguous ones. The prefixed forms exist only for ambiguous names
  (`--options-threads` is an invalid option), so they can't fence anything off.
- **Every connection attribute is a named option of a copy's target, and the
  last one given wins** (`define_named_args` 'C', `set_named_option` is a plain
  overwrite). So a copy refuses every client option the shell takes as a
  connection attribute (`_option_argument`); otherwise `{"host": ...}` would
  send the copy, and the target's stored password from stdin, to a server the
  client chose (found by `/security-review`, 2026-10-12). The shell decides:
  `shell.unparse_uri({"host": ..., name: "1"})` fails with "Invalid values in
  connection options" only for a name that is no attribute; any other answer
  refuses the option. Names go through the mapper's `from_camel_case_to_dashes`
  first (`sslMode`, `ssl_mode`, `Host`), ported as `_cli_name`.
- Option names must match `^[A-Za-z][A-Za-z0-9_-]*$`: the mapper splits a named
  argument at its first `:` or `=`, so `{"host=evil": 1}` became
  `--host=evil:str=1`, which sets `host`.
- An unnamed value is parsed as JSON. It stays a string only if that gives a
  string, or a number written differently ("1.50"). So "2024", "true" or
  "[1]" are refused as unnamed values, and so is anything starting with "-".
- Typed named values: `:str=` for strings. `:json=` works only where the
  option has no scalar type (lists, dicts). `:int=` fails on a `uint` option,
  so numbers and booleans go untyped.
- Strings expected as strings are unescaped (`\,` `\"` `\'` `\=`), so a value
  containing one is refused.
- Lists go as one unnamed JSON list (`'["a","b,c"]'`).
- Without a TTY `showProgress` is off, so the tool passes `--showProgress=true`.
- The child loads the user's plugins at startup (about 0.2 s).

## Output

One JSON object per line on stdout:

- `{"<level>": "text\n"}` is a message (info, status, note, warning, error).
- `{"info": "Stage"}` / `{"info": "Stage - done"}` with no `\n` is a stage
  without a count.
- `numericProgressUpdate` has the stage name (`description`).
- `throughputProgressUpdate` / `throughputProgressConfig` belong to the data
  stage. It has no name, so it is named from `dumpProgress` / `loadProgress`
  and the kind ("Dumping data", "Loading data", "Exporting data",
  "Importing data").
- A copy prefixes the text with "SRC: " / "TGT: ", and its loader prints its
  stages as status messages ("X..." / "X - done").
- Errors: the line with `exceptionInfo` is skipped. The last error line
  becomes the task's error; earlier ones are messages. Prompts are ignored.
- The data stage ends with the run (`finish_all()`).

## Crashes

- A crash is a death by a signal, or a non-zero exit with no error line. A
  missing watchdog marker counts as one too.
- Only `load_dump` is restarted: up to `MAX_RESTARTS` = 3 times, unless
  `progressFile` is "" or the URL is http(s) with no `progressFile` (the
  user's decision, 2026-10-12).
- A restart drops `resetProgress`, but only after some run reached the
  "Scanning metadata" stage. `Dump_loader::execute_tasks` resets the
  progress file before that stage. A crash before it would otherwise resume
  from another load's progress file and load nothing.
- The crashed run's running stages become failed, and its stderr tail (the
  "Warning: Charset id" lines left out) becomes error messages.

## Dumps in a single `.mariadb.dump.zip` file (`lib/util_zip.py`)

Route A of two (the user's decision): the zip is made and read in the MCP
layer; route B, a ZIP storage backend in mariadb-shell
(`Storage_options::config_for`, a `storage::Config` like copy's
`Virtual_config`), is a possible later shell feature. The archive format is
fixed so that route B could read the same zips: the dump's files at the top
of the zip, stored (not compressed again), Zip64.

- **The switch is the name**: `output_url` / `url` ending in
  `.mariadb.dump.zip` (`util_zip.is_zip_url`). Local files only; the path
  checked against the allowed paths is the zip's folder, since the work
  folders are next to the zip.
- **Dump**: into `<stem>.tmp` next to the zip, then `pack()` writes
  `<zip>.part` in the order `@.json`, metadata, data, `@.done.json`, deleting
  each file once it is in, and renames it. The folder is always removed (a
  dump never resumes). `check_dump_target` refuses an existing zip and a
  left-over non-empty `.tmp` / `.part`.
- **Load**: `plan_load` at call time (refusals are tool errors), then
  `load_from_zip` in the task: an `Extractor` extracts into `<stem>.extracted`
  while `util_process.run` loads it with `waitDumpTimeout` (the loader's
  load-while-dumping mode). `util_process.Abort` lets a failing extractor
  stop the load with its own reason. Only one load of a zip at a time
  (in-process registry).
- **Extraction order and budget**: all metadata before the load starts; then
  data chunks in turns across tables, each table's in index order, `.idx`
  before its chunk; `@.done.json` last. The budget (default
  `max(1 GiB, 2 * threads * largest chunk)`, `extraction_budget_mb`) caps
  bytes extracted and not yet loaded.
- **Emptying**: a chunk is truncated to 0 bytes (data and `.idx`) when the
  progress file has its `TABLE-DATA` line with `done: true`. Not deleted.
- **The folder's log** `.mcp-zip-load.log` (JSON lines: zip identity,
  extracted, emptied, placeholder, progressFile, poisoned) lets a load of
  the same zip resume. Wiped when the zip changed (path, size, mtime), on
  `resetProgress: true`, and after a poisoned run. Records are flushed in
  batches: a lost one only makes the next load extract a file again.
- **The progress file is always given** (`plan_load`): the client's, the
  one the folder's log recorded, or `load-progress.json` in the folder. The
  extractor reads that path; it never guesses the shell's default name.
  Loading a partly loaded folder into another server therefore fails with
  the shell's own mismatch error, even before any chunk was emptied;
  `resetProgress: true` starts over. A different client `progressFile` for
  a folder with emptied chunks is refused.
- **The zip layout**: the dump's files at the top, or all in one folder at
  the top (Finder, Explorer, `zip -r`), which is stripped
  (`DumpArchive.prefix`, `member()`); directory entries, `__MACOSX/` and
  `.DS_Store` are ignored. Refusals of what is no dump start with
  "Not a dump: ", I/O errors with "Cannot read ".
- **The tools' wiring**: `start()` takes a `packaging` object
  (`_ZipDump`, `_ZipLoad` in `util_functions.py`) that names the paths to
  check, gives the arguments and options the shell runs with, and wraps
  the run; plain tools pass none.
- **Filters**: `TableFilter` ports the shell's filters (exact names,
  exclude wins, a schema filter covers its tables, `loadData: false`, and
  identifier parsing as `span_quotable_sql_identifier`). The data of a
  left-out table becomes empty placeholder files and is never extracted.
  If the loader starts a placeholder anyway (a wrong port), only lines
  timestamped after this load started count; the load then fails loudly
  ("poisoned"), and the next load extracts every table.
- **Stall backstop**: if the budget is used up, the loader has no chunk in
  progress (a `TABLE-DATA` start line of this load with no end line yet) and
  the progress file has not changed for `STALL_SECONDS` (120), the extractor
  stops keeping to the budget for the rest of the load and warns. A loader
  busy with slow chunks is no stall. The in-progress set is cleared when the
  loader rewrites the progress file (a restart after a crash). It never
  empties a chunk that was not loaded.

- **`util.inspect_dump`** (sync, no task, no shell process):
  `util_zip.inspect_dump` reads only metadata, through `DumpArchive`, which
  reads a folder (`open_folder`) or a zip (`open`, `require_complete=False`)
  with the same parsing. `kind` is `@.json`'s `origin` (the dump class's
  `name()`: `dumpInstance`, `dumpSchemas`, `dumpTables`). Exact rows and data
  bytes come from `@.done.json` (`tableRows`, `tableDataBytes`, `dataBytes`),
  estimates from `@.json` otherwise. It skips the per-table metadata
  (`read_tables=False`): data sizes then count every file that is no
  `.json`/`.sql`. Names are capped at
  `INSPECT_NAMES_LIMIT` per schema, with counts beside them. A dump still
  being written can lack schema metadata files, which are then skipped.

Open points:

- Untested: whether a multi-GB Zip64 archive opens by double-click in macOS
  Archive Utility and Windows Explorer, which the docs must not promise
  before then. Nothing has run on Windows; emptying a file the loader still
  has open is retried there.
- `dryRun` on a zip loads nothing, so it only gets past the budget through
  the stall backstop (120 s).
- `load_from_zip` reports no progress of its own: the task's progress is
  the loader's, and the shell knows the dump's total only once
  `@.done.json` arrives, which is last.

Shell facts this rests on (mariadb-shell source):

- The loader finds a chunk only by its exact name in the folder listing
  (`Dump_reader::Table_data_info::rescan_data`), so a file being extracted
  (`*.extracting`) is invisible until it is renamed. It takes a table's
  chunks strictly in order (`has_data_available`).
- `@.done.json` makes the dump complete (`is_dump_complete`). Chunks missing
  then are not reported, which is why it has to be last.
- Without `@.done.json`, a chunk's size comes from its `.idx`
  (`data_size_in_file`); a missing or empty `.idx` gives 0, with no error.
- On resume, a chunk the progress file marks done is skipped without being
  opened (`schedule_table_chunk`), but it must still be listed, so an
  emptied file keeps its name.
- Checksum verification only queries the server
  (`Checksum_data::validate`), so emptied chunks don't matter to it.
- Names: chunk `<basename>@<N>.<ext>`, last chunk `<basename>@@<N>.<ext>`,
  unchunked `<basename>.<ext>`. The basenames come from `@.json` (schemas),
  `<schema>.json` (tables) and `<table>.json` (`basenames` of partitions).
  They can be truncated, so they are never rebuilt from names. `extension`
  includes the compression (`tsv.zst`).
- The progress file `load-progress.<server identity>.json` (MariaDB:
  `hostname-port-server_id`) is in the dump folder by default. It has one
  JSON object per line; `TABLE-DATA` has `schema` (the TARGET name under
  the `schema` option), `table`, `partition` (only when partitioned) and
  `chunk` (-1 unchunked). It is rewritten once when the loader starts.
- A progress file given back as `progressFile` is refused for another
  server (`SHERR_LOAD_PROGRESS_FILE_UUID_MISMATCH`, raised in
  `on_dump_begin`, before any data). This is why a zip load always passes
  its progress file explicitly.
- Filters see the DUMP's schema name: `override_schema` maps the `schema`
  option's target back.

## Tests

`tests/unit/test_util_zip.py`: the filter
port, the archive checks and the chunk finding (partitions, digits-only
table names, unchunked tables), packing, planning, and the streaming load
against a `FakeLoader` (budget kept, placeholders, resume without loading a
chunk twice, a wrong filter caught, stall, a CRC error stopping the load, two
loads at once). `test_util.py::test_stdio_dump_and_load_a_zip` runs end to
end: a dump to a zip in 128k chunks, a load with a table left out and a 1 MB
budget, and a load whose shell is SIGKILLed after a chunk was emptied and
resumed.

`tests/unit/test_util.py`:

- the registry on its own: events, since/dropped messages, failure, cancel
  through the canceller (also one asked before it was set), client binding,
  the per-client cap, pruning, waking a waiter, percent;
- `build_command` for every utility, typed values, a copy's target, refusals,
  among them every spelling of a connection attribute in a copy's options and
  option names holding `=` or `:`;
- `OutputParser` on lines recorded from a real shell: dump, copy (SRC/TGT),
  errors, non-JSON output;
- `run()` against a fake shell script: passwords on stdin, a crash resumed,
  one that keeps crashing, no resume for a dump, a PAR load or
  `progressFile: ""`, `resetProgress` kept when the crash came early, a
  failure that is no crash, a shell deaf to ^C killed after a cancel (the
  shell, not only the watchdog);
- `_options` and `_local_paths`, `file://` URLs and the file options included;
- the db-group gate;
- an end-to-end run over stdio on the shared sandbox: dump, load into another
  schema, a load whose shell process is SIGKILLed and resumed, export,
  import, a cancelled `maxRate` dump, a copy to the same server failing as a
  task, `task.list`, refusals.

## The extension's side

`code_ext` (PRs #43 / #44) follows a task with `util.get_task`, which this
server no longer offers - the extension has to move to `task.get` - at most once a
second (the tool answers as soon as a task changes, which while data moves
is many times a second), puts each task in the Actions tab with only its
totals and warnings under it, and writes a log file per task. It still strips
terminal colour codes from a copy's SRC:/TGT: prefixes; the shell process
prints none now.

Zip dumps in the extension (its `.claude/context/dump-and-load.md`, "Zip
dumps and what a load takes"): a Dump to Self-Contained ZIP File option
appends `.mariadb.dump.zip` to the path, and the suffix alone tells the tools
it is a zip. Load Dump and Load Table Dump pick a zip or a folder, call
`util.inspect_dump` on it, and show its objects as boxes; the unticked boxes
become the load's `exclude*` filters. The dialog refuses an incomplete dump,
and a table dump loaded from a connection rather than a schema. It passes
`extraction_budget_mb` as the tool's own argument.
