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

"""The backup action (analysis 11, phase 5): the shell's ``util.dumpInstance``
of a database set, written to an S3 bucket.

User decisions (2026-12-27):

* The dump runs apart from the set's servers, in the provisioner's client
  (:class:`~dba_plugin.dba_core.lib.provider.ToolClient`) of the shell: a
  one-off container of the shell's own Linux package on containers. Where a
  provisioner has none, the action is not offered yet.
* The bucket and its credentials are an S3 target of the secret store
  (:mod:`..s3_targets`), which the user stores with ``mcp setup``; the
  action names the target, never the credentials. They reach the client as
  files of the run only - the shell's ``s3CredentialsFile`` and
  ``s3ConfigFile`` - which go with its container.
* The dump reads from a reader: an async set's replica that replicates, a
  Galera set's synced member that takes no writes; the writer only where
  there is none, and the result says so. The dump's backup lock (``BACKUP
  STAGE BLOCK_DDL``) then blocks DDL on that member only.

A run, each step a stage:

1. the account :data:`USER` made on the writer, with the privileges a dump
   needs and a random password the client reads on its standard input -
   dropped first where a run that failed left it;
2. the reader waited for until it has the account;
3. the dump, from the reader to ``s3://<bucket>/<prefix>``; over TLS where
   the set has it, the server's certificate checked against the
   deployment's authority;
4. the account dropped again, also where a step failed or the task was
   cancelled.

The result - where the dump went, from which member, and the shell's
figures - is the task's ``backup`` and kept in the operation history.
"""

# cSpell:ignore MariaDB mysqlsh

import datetime
import re
from typing import Optional

from dba_plugin.dba_core.lib.cluster import client_run, node_sql, server, shell_client
from dba_plugin.dba_core.lib.general import DbaError, as_dict, quoted
from dba_plugin.dba_core.lib.topology.options import COMMON_OPTIONS

USER = "dba_backup"
# What util.dumpInstance needs on MariaDB: the data, the definitions and the
# accounts (SELECT on everything), the backup lock (RELOAD), the binary log
# position (BINLOG MONITOR), and the rest of what its checks ask for.
PRIVILEGES = ["SELECT", "RELOAD", "PROCESS", "SHOW VIEW", "EVENT", "TRIGGER", "LOCK TABLES", "BINLOG MONITOR",
              "SHOW DATABASES"]
THREADS = 4
# Seconds a dump may take; the shell's own limits end it sooner where it fails.
DUMP_SECONDS = 6 * 3600
_OPTIONS = ("s3_target", "prefix", "threads")
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
# The figures the shell reports at the end of a dump, by the result's names.
_FIGURES = {
    "schemas": re.compile(r"^Schemas dumped: (\d+)"),
    "tables": re.compile(r"^Tables dumped: (\d+)"),
    "rows": re.compile(r"^Rows written: (\d+)"),
    "bytes_written": re.compile(r"^Bytes written: (.+)"),
    "duration": re.compile(r"^Dump duration: (\S+)"),
}


def check_options(options: dict) -> dict:
    """The action's options, checked, with their defaults: ``s3_target``
    (the stored target's name), ``prefix`` (None: one made per run) and
    ``threads``.

    Raises:
        DbaError: An option is unknown or of the wrong kind.
    """
    options = as_dict(options)
    unknown = sorted(set(options) - set(_OPTIONS) - set(COMMON_OPTIONS))
    if unknown:
        raise DbaError(f"The backup takes no option {quoted(unknown)}. It takes: {quoted(_OPTIONS)}.")
    return {"s3_target": shell_client.check_target_name(options.get("s3_target")),
            "prefix": shell_client.check_prefix(options.get("prefix")),
            "threads": shell_client.check_threads(options.get("threads", THREADS))}


def default_prefix(deployment: str, set_name: str, now: Optional[datetime.datetime] = None) -> str:
    """The folder a run's dump goes to where the action names none:
    ``<deployment>/<set>/<UTC time>``, so that runs never meet."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    parts = [_SAFE.sub("-", part).strip("-.") or "x" for part in (deployment, set_name)]
    return "/".join([*parts, now.strftime("%Y%m%dT%H%M%SZ")])


def source_of(targets: client_run.Targets) -> tuple:
    """The member a dump reads from - the first reader that is not the
    writer, else the writer - and whether it is the writer."""
    others = targets.others
    return (others[0], False) if others else (targets.writer, True)


def _has_account(access) -> bool:
    return node_sql.user_exists(access, USER)


def parse(output: bytes) -> dict:
    """The figures of a dump, from the shell's JSON lines.

    Raises:
        DbaError: The shell reported an error, or no dump.
    """
    errors, texts = shell_client.lines(output)
    if errors:
        raise DbaError("The dump failed: " + " ".join(errors[:3]))
    found = shell_client.figures(texts, _FIGURES)
    if "tables" not in found:
        raise DbaError("The shell reported no dump: " + server.tail(output))
    return found


def run(stages, set_name: str, spec: dict, nodes, client, target: dict, options: dict, prefix: str) -> dict:
    """Dumps a set to an S3 target; where it went and its figures.

    Args:
        stages (Stages): The task's stages.
        set_name (str): The set.
        spec (dict): The set: its ``kind`` and ``tls``.
        nodes (Nodes): The nodes.
        client (ToolClient): The provisioner's, of the shell.
        target (dict): The S3 target, its credentials included.
        options (dict): From :func:`check_options`.
        prefix (str): The dump's folder in the bucket.

    Returns:
        dict: ``set``, ``source``, ``from_writer``, ``s3_target``,
        ``bucket``, ``endpoint`` (where not AWS), ``prefix``, ``url``,
        ``tls``, ``schema_names`` (the schemas holding tables on the source
        as the dump began) and the dump's figures; ``note`` where the account
        could not be dropped afterwards.

    Raises:
        DbaError: A step failed; the account is dropped all the same.
    """
    targets = client_run.targets_of(set_name, spec, nodes)
    source, from_writer = source_of(targets)
    reader = nodes.access(source)
    ca = shell_client.prepare(stages, client, spec, nodes, "backup")
    named = shell_client.target_fields(target, prefix)
    command = shell_client.argv(USER, nodes.node(source)["private_address"], bool(ca), "dump-instance", prefix,
                                target, options["threads"])

    def dump(password: str) -> tuple:
        if not from_writer:
            client_run.wait(stages, reader, f"Wait until {source} has the account `{USER}`", _has_account,
                            "get the backup's account")
        # read first: what a restore names before anyone is asked, where the dump holds schemas the set has
        schema_names = client_run.schemas_with_tables(reader)
        return schema_names, stages.run(f"Dump {set_name} from {source} to {named['url']}",
                                        lambda: _dump(client, reader, command, password,
                                                      shell_client.files(target, ca)))

    (schema_names, found), note = shell_client.with_account(stages, nodes.access(targets.writer), USER, PRIVILEGES,
                                                            dump, "dump")
    result = {"set": set_name, "source": source, "from_writer": from_writer, **named, "tls": bool(ca),
              "schema_names": schema_names, **found}
    return {**result, "note": note} if note else result


def _dump(client, near, command: list, password: str, files: dict) -> dict:
    return shell_client.run(client, near, command, password, files, DUMP_SECONDS, parse, "dump")


def summary(result: dict) -> str:
    """The backup in a sentence."""
    text = (f"`{result['set']}` dumped from {result['source']}"
            + (" (the writer, as no other member serves reads)" if result["from_writer"] else "")
            + f" to {result['url']}: {result.get('schemas', 0)} schemas, {result.get('tables', 0)} tables, "
            f"{result.get('rows', 0)} rows, {result.get('bytes_written', '0 bytes')}.")
    return f"{text} {result['note']}" if result.get("note") else text
