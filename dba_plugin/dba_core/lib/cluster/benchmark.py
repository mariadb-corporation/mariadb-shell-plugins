# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""The benchmark action (analysis 11, phase 5): sysbench's OLTP workloads
run against a database set, so a topology comes with numbers for its own
hardware, vendor and sizes.

User decisions (2026-12-27):

* The client runs apart from the set's servers, in a temporary client the
  provisioner makes (:class:`~dba_plugin.dba_core.lib.provider.
  BenchmarkClient`): a one-off container on containers. Where a provisioner
  has none, the action is not offered yet.
* Writes go to the writer; ``read_only`` is spread over every member that
  serves reads (sysbench takes a list of hosts) - the kind's
  ``benchmark_targets`` hook names them.
* A set that holds data is refused unless the ``allow_data`` option is
  given, and then the user is asked, naming the schemas.

Where the deployment has a certificate authority (``tls`` not off), the
client connects over TLS with a one-day client certificate of it
(:func:`tls.client_certificate`): sysbench 1.0 reads its key, certificate
and CA from fixed file names in its working directory, and it ends with 0
where it could not connect, so its output is read for ``FATAL``.

A run, each step a stage:

1. the schema :data:`SCHEMA` and the account :data:`USER` made on the
   writer - dropped first where a run that failed left them - with a random
   password the client reads on its standard input;
2. sysbench's tables loaded there, sized from the writer: tables that fill
   about half its buffer pool, and client threads twice its cores
   (:func:`sizing`);
3. each reader waited for until it holds them;
4. each workload run for ``seconds``;
5. the schema and the account dropped again, also where a step failed;
   after a run that did not fail, each reader waited for until it dropped
   them too, so that the set is in step again when the task ends.

The results - transactions and queries per second, the 95th percentile of
the latency and the errors sysbench ignored, per workload, with the sizes
used - are the task's ``benchmark`` and kept in the operation history.
"""

# cSpell:ignore MariaDB sysbench sbtest

import re
import secrets
from dataclasses import asdict, dataclass
from typing import Optional

from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.cluster import commands, node_sql, server, tls
from dba_plugin.dba_core.lib.general import DbaError, as_dict, is_int, quoted

SCHEMA = "dba_benchmark"
USER = "dba_benchmark"
# The workloads, by the name the action's option uses: sysbench's script.
WORKLOADS = {"read_only": "oltp_read_only", "read_write": "oltp_read_write", "write_only": "oltp_write_only"}
SECONDS = 60
MIN_SECONDS, MAX_SECONDS = 10, 3600
MAX_THREADS = 1024
TABLES = 8
MIN_ROWS, MAX_ROWS = 10_000, 10_000_000
# About what a row of sysbench's table takes in InnoDB, its secondary index
# included: a million rows are about 240 MB.
ROW_BYTES = 250
# What a wait for a reader to catch up may take, at the least; more where
# the tables are larger (:func:`_load_seconds`).
CATCH_UP_SECONDS = 600
# The rows a load, or a reader applying it, is counted on per second at the
# least, for how long it may take.
_LOAD_ROWS_PER_SECOND = 10_000
# The client certificate's name, where the deployment has an authority.
CLIENT_NAME = "dba-benchmark"
# The files sysbench 1.0 reads from its working directory for --mysql-ssl=on.
TLS_FILES = {"key": "client-key.pem", "cert": "client-cert.pem", "ca": "cacert.pem"}
# Connections a run's default threads leave free on the writer, for the
# engine, the agent and the replicas.
_SPARE_CONNECTIONS = 10
# Seconds a client run may take beyond the workload's.
_SLACK_SECONDS = 300
SYSTEM_SCHEMAS = ("mysql", "information_schema", "performance_schema", "sys")
_OPTIONS = ("workloads", "seconds", "threads", "allow_data")


@dataclass
class Sizing:
    """What a run is sized to: read from the writer, ``threads`` where the
    action names none."""

    tables: int
    table_size: int
    threads: int
    cores: int
    buffer_pool_bytes: int


@dataclass
class Targets:
    """Where a set's workloads go: the ``writer`` and the members that
    serve reads, the writer among them."""

    writer: str
    readers: list


def check_options(options: dict) -> dict:
    """The action's options, checked, with their defaults.

    Raises:
        DbaError: An option is unknown or of the wrong kind.
    """
    options = as_dict(options)
    unknown = sorted(set(options) - set(_OPTIONS) - {"break_lock"})
    if unknown:
        raise DbaError(f"The benchmark takes no option {quoted(unknown)}. It takes: {quoted(_OPTIONS)}.")
    workloads = options.get("workloads", list(WORKLOADS))
    if (not isinstance(workloads, list) or not workloads
            or any(not isinstance(w, str) or w not in WORKLOADS for w in workloads)):
        raise DbaError(f"`workloads` is a list of {quoted(WORKLOADS)}.")
    seconds = options.get("seconds", SECONDS)
    if not is_int(seconds) or not MIN_SECONDS <= seconds <= MAX_SECONDS:
        raise DbaError(f"`seconds` is a whole number of seconds from {MIN_SECONDS} to {MAX_SECONDS}.")
    threads = options.get("threads")
    if threads is not None and (not is_int(threads) or not 1 <= threads <= MAX_THREADS):
        raise DbaError(f"`threads` is a whole number from 1 to {MAX_THREADS}.")
    allow_data = options.get("allow_data", False)
    if not isinstance(allow_data, bool):
        raise DbaError("`allow_data` is true or false.")
    return {"workloads": list(dict.fromkeys(workloads)), "seconds": seconds, "threads": threads,
            "allow_data": allow_data}


def schemas_with_data(access) -> list:
    """The schemas holding tables on a member, but the system's and a
    benchmark's left behind."""
    excluded = ", ".join(node_sql.literal(s) for s in (*SYSTEM_SCHEMAS, SCHEMA))
    rows = node_sql.query(access, "SELECT DISTINCT table_schema AS name FROM information_schema.tables "
                                  f"WHERE table_schema NOT IN ({excluded}) ORDER BY table_schema")
    return [row["name"] for row in rows]


def _cores(access) -> int:
    result = access.run(["nproc"], timeout=30)
    text = (result.stdout or b"").decode("ascii", "replace").strip()
    return int(text) if result.ok and text.isdigit() and int(text) > 0 else 1


def sizing(access, threads: Optional[int] = None) -> Sizing:
    """A run's sizes, read from the writer: :data:`TABLES` tables that fill
    about half its buffer pool, and twice its cores as client threads, so
    that it is loaded fully - but no more than its ``max_connections``
    takes, :data:`_SPARE_CONNECTIONS` kept for the engine and replication."""
    cores = _cores(access)
    pool = int(node_sql.system_variable(access, "innodb_buffer_pool_size") or 0)
    rows = pool // 2 // ROW_BYTES // TABLES
    if threads is None:
        threads = 2 * cores
        limit = str(node_sql.system_variable(access, "max_connections") or "")
        if limit.isdigit() and int(limit) > 0:
            threads = max(1, min(threads, int(limit) - _SPARE_CONNECTIONS))
    return Sizing(TABLES, max(MIN_ROWS, min(MAX_ROWS, rows)), threads, cores, pool)


_RESULT = {
    "transactions_per_second": re.compile(rb"transactions:\s+\d+\s+\((\d+(?:\.\d+)?) per sec\.\)"),
    "queries_per_second": re.compile(rb"queries:\s+\d+\s+\((\d+(?:\.\d+)?) per sec\.\)"),
    "latency_p95_ms": re.compile(rb"95th percentile:\s+(\d+(?:\.\d+)?)"),
    "ignored_errors": re.compile(rb"ignored errors:\s+(\d+)"),
}


def parse(output: bytes) -> dict:
    """The figures of a sysbench run's report.

    Raises:
        DbaError: The report holds no transactions figure.
    """
    found = {}
    for name, pattern in _RESULT.items():
        match = pattern.search(output or b"")
        if match is not None:
            value = match.group(1).decode("ascii")
            found[name] = int(value) if name == "ignored_errors" else float(value)
    if "transactions_per_second" not in found:
        raise DbaError("sysbench gave no report: " + server.tail(output))
    return found


def _argv(script: str, command: str, hosts: list, sizes: Sizing, *, seconds: Optional[int] = None,
          tls_on: bool = False) -> list:
    """The client's command: sysbench reading the password from its
    standard input, so that it is on no command line the engine keeps;
    over TLS with ``tls_on`` (sysbench 1.0 then reads :data:`TLS_FILES` from
    its working directory)."""
    sysbench = ["sysbench", script, "--db-driver=mysql", f"--mysql-host={','.join(hosts)}",
                f"--mysql-port={server.PORT}", f"--mysql-user={USER}", '--mysql-password="$password"',
                f"--mysql-db={SCHEMA}", f"--mysql-ssl={'on' if tls_on else 'off'}", f"--tables={sizes.tables}",
                f"--table-size={sizes.table_size}"]
    if command == "prepare":
        sysbench.append(f"--threads={min(sizes.tables, sizes.threads)}")
    else:
        sysbench += [f"--threads={sizes.threads}", f"--time={seconds}", "--report-interval=0", "--percentile=95"]
    return ["sh", "-c", "IFS= read -r password && exec " + " ".join([*sysbench, command])]


def _client(client, near, argv: list, password: str, timeout: float, files: dict) -> bytes:
    """Runs the client's command near a member; its output.

    Raises:
        DbaError: It failed - sysbench 1.0 also ends with 0 where it could
            not connect, saying FATAL.
    """
    code, out, err = client.run(near, argv, stdin=password.encode("utf-8") + b"\n", timeout=timeout, files=files)
    output = (err or b"") + (out or b"")
    if code != 0 or b"FATAL:" in output:
        fatal = [line for line in output.splitlines() if line.startswith(b"FATAL:")]
        raise DbaError(f"sysbench failed (exit code {code}): " + server.tail(b"\n".join(fatal[:3]) or output))
    return out or b""


def _drop(access) -> bool:
    node_sql.execute(access, [f"DROP DATABASE IF EXISTS {node_sql.identifier(SCHEMA)}",
                              f"DROP USER IF EXISTS {node_sql.account(USER)}"])
    return True


def _create(access, password: str) -> bool:
    _drop(access)
    node_sql.execute(access, [f"CREATE DATABASE {node_sql.identifier(SCHEMA)}",
                              node_sql.create_user_statement(USER, password=password),
                              node_sql.grant_statement("ALL PRIVILEGES", USER, database=SCHEMA)],
                     secrets=[password])
    return True


def _holds_tables(access, sizes: Sizing) -> bool:
    """Whether a member holds every table filled: the last row of each, by
    its primary key (sysbench numbers the rows from 1)."""
    found = " + ".join(f"(SELECT COUNT(*) FROM {node_sql.identifier(SCHEMA)}.{node_sql.identifier(f'sbtest{i}')} "
                       f"WHERE id = {sizes.table_size})" for i in range(1, sizes.tables + 1))
    try:
        rows = node_sql.query(access, f"SELECT {found} AS n")
    except node_sql.SqlError:
        return False
    return bool(rows) and int(rows[0]["n"]) == sizes.tables


def _schema_gone(access) -> bool:
    rows = node_sql.query(access, "SELECT COUNT(*) AS n FROM information_schema.schemata WHERE schema_name = "
                                  + node_sql.literal(SCHEMA))
    return bool(rows) and int(rows[0]["n"]) == 0


def _load_seconds(sizes: Sizing) -> int:
    """What loading the tables, or a reader applying the load, may take:
    :data:`CATCH_UP_SECONDS`, more for tables larger than that covers."""
    return max(CATCH_UP_SECONDS, sizes.tables * sizes.table_size // _LOAD_ROWS_PER_SECOND)


def _wait(stages, access, name: str, until, what: str, seconds: float = CATCH_UP_SECONDS) -> None:
    """A stage waiting until ``until(access)`` says so, up to ``seconds``;
    it fails at once where the server stops."""
    stages.run(name, lambda: not server.wait_ready(access, stages.task, seconds, until=until, what=what))


def _try_drop(stages, writer) -> Optional[str]:
    """Drops the schema and the account; why it could not, where it could not.
    Also in a cancelled task, whose stages refuse to start: the drop is the
    run's clean-up, so it is done all the same before the cancel goes on."""
    started = []

    def drop() -> bool:
        started.append(True)
        return _drop(writer)

    try:
        stages.run(f"Drop the schema `{SCHEMA}` and its account on {writer.node['name']}", drop)
    except (DbaError, NodeUnreachable, NodeTimeout) as e:
        return str(e)
    except BaseException:
        if not started:   # cancelled before the step ran
            try:
                _drop(writer)
            except (DbaError, NodeUnreachable, NodeTimeout):
                pass   # the cancel is what the user is told; the next run drops the leftovers
        raise
    return None


def run(stages, set_name: str, spec: dict, nodes, client, options: dict) -> dict:
    """Runs the benchmark on a set; its results.

    Args:
        stages (Stages): The task's stages.
        set_name (str): The set.
        spec (dict): The set: its ``kind``.
        nodes (Nodes): The nodes.
        client (BenchmarkClient): The provisioner's.
        options (dict): From :func:`check_options`.

    Returns:
        dict: ``set``, ``seconds``, ``tls``, ``sizing`` and, by workload,
        its figures and ``targets``; ``note`` where the schema and the
        account could not be dropped afterwards.

    Raises:
        DbaError: A step failed; the schema and the account are dropped
            all the same.
    """
    targets = targets_of(set_name, spec, nodes)
    writer = nodes.access(targets.writer)
    others = [nodes.access(name) for name in targets.readers if name != targets.writer]
    sizes = sizing(writer, options["threads"])
    password = secrets.token_urlsafe(24)
    results = {}
    stages.run("Prepare the benchmark client", lambda: client.prepare(stages.task))
    # only where the set's servers have TLS: another set's authority would turn it on against servers without
    certificate = stages.run("Issue the benchmark's client certificate",
                             lambda: (tls.enabled(spec) and tls.client_certificate(nodes, CLIENT_NAME)) or {})
    files = {TLS_FILES[part]: data for part, data in certificate.items()}

    def sysbench(script: str, command: str, hosts: list, seconds: Optional[int], timeout: float) -> bytes:
        addresses = [nodes.node(name)["private_address"] for name in hosts]
        return _client(client, writer, _argv(script, command, addresses, sizes, seconds=seconds, tls_on=bool(files)),
                       password, timeout, files)

    try:
        stages.run(f"Create the schema `{SCHEMA}` and its account on {targets.writer}",
                   lambda: _create(writer, password))
        stages.run(f"Load {sizes.tables} tables of {sizes.table_size} rows on {targets.writer}",
                   lambda: sysbench(WORKLOADS["read_write"], "prepare", [targets.writer], None,
                                    _load_seconds(sizes) + _SLACK_SECONDS))
        for access in others:
            _wait(stages, access, f"Wait until {access.node['name']} holds the benchmark's tables",
                  lambda a: _holds_tables(a, sizes), "get the benchmark's tables", _load_seconds(sizes))
        for workload in options["workloads"]:
            hosts = targets.readers if workload == "read_only" else [targets.writer]
            output = stages.run(
                f"Run {workload} for {options['seconds']} s with {sizes.threads} threads against {', '.join(hosts)}",
                lambda workload=workload, hosts=hosts: sysbench(WORKLOADS[workload], "run", hosts, options["seconds"],
                                                                options["seconds"] + _SLACK_SECONDS))
            results[workload] = {**parse(output), "targets": hosts}
    except BaseException:
        _try_drop(stages, writer)   # what failed first is what the user is told
        raise
    result = {"set": set_name, "seconds": options["seconds"], "tls": bool(files), "sizing": asdict(sizes),
              "workloads": results}
    failure = _try_drop(stages, writer)
    if failure is not None:
        # the figures stand: the leftovers are dropped by the next run
        result["note"] = f"The schema `{SCHEMA}` and its account are still on {targets.writer}: {failure}"
        return result
    # the drop is the run's last event: a reader without the schema applied every write of it - a replica
    # behind is no failover candidate, which would leave the set without tolerance
    behind = []
    for access in others:
        try:
            _wait(stages, access, f"Wait until {access.node['name']} applied the benchmark's writes", _schema_gone,
                  "apply the benchmark's writes")
        except (DbaError, NodeUnreachable, NodeTimeout) as e:
            behind.append(str(e))   # the figures stand: a reader still catching up is told, not a failure
    if behind:
        result["note"] = "Not every reader applied the benchmark's writes yet: " + " ".join(behind)
    return result


def targets_of(set_name: str, spec: dict, nodes) -> Targets:
    """The set's :class:`Targets`, from its kind's ``benchmark_targets``.

    Raises:
        DbaError: The set has no writer to run against.
    """
    writer, readers = commands.hook(as_dict(spec).get("kind"), commands.HOOK_BENCHMARK_TARGETS)(set_name, spec, nodes)
    return Targets(writer, readers)


def summary(result: dict) -> str:
    """The results in a sentence."""
    parts = [f"{name} {figures['transactions_per_second']:.0f} transactions/s (95th percentile "
             f"{figures.get('latency_p95_ms', 0):.1f} ms)" for name, figures in result["workloads"].items()]
    sizes = result["sizing"]
    text = (f"`{result['set']}`: " + "; ".join(parts) + f", with {sizes['threads']} threads over "
            f"{sizes['tables']} tables of {sizes['table_size']} rows.")
    return f"{text} {result['note']}" if result.get("note") else text
