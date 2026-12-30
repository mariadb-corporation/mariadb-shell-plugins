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

"""The restore action (phase 5): the shell's ``util.loadDump`` of a dump in
an S3 bucket - one the backup action (:mod:`.backup`) wrote - into a
database set.

User decisions (2026-12-27):

* The dump: without ``prefix``, the newest backup of the set that the
  deployment's history holds (its S3 target and folder); ``s3_target`` and
  ``prefix`` name any dump, another deployment's too, which copies that one
  into the set.
* Objects of the dump the set has already: refused, naming the schemas
  where the backup recorded them. ``replace`` drops them first
  (``dropExistingObjects``); that run is of the ``destroy`` class, and the
  user is asked, naming the schemas where they are known.
* Accounts: the data and definitions only, unless ``users``; then the
  dump's accounts too, but never the server's or the deployment's own
  (:data:`OWN_ACCOUNTS`), so that the engine, replication and the state
  transfer keep working.

The load runs in the provisioner's client of the shell, like the backup's
dump, and goes to the writer: an async set's replicas get it by
replication, a Galera set's members by its own. A run, each step a stage:

1. the account :data:`USER` made on the writer, with every privilege (a
   load makes schemas, objects of any definer, and with ``users``
   accounts and their grants) and a random password the client reads on its
   standard input - dropped first where a run that failed left it - and
   the readers waited for until they have it too (one that does not in
   time is a ``note``: its drop afterwards proves nothing);
2. the load, from ``s3://<bucket>/<prefix>`` to the writer; over TLS where
   the set has it, the server's certificate checked against the
   deployment's authority;
3. the account dropped again, also where a step failed or the task was
   canceled;
4. the readers waited for until they dropped it too: then they applied the
   whole load. A reader still behind is a ``note``, not a failure.

The result - what was loaded from where, and the shell's figures - is the
task's ``restore`` and kept in the operation history.
"""

# cSpell:ignore MariaDB mysqlsh

import re
from typing import Optional

from dba_plugin.dba_core.lib.cluster import async_topology, backup, benchmark, client_run, monitoring, node_sql, server
from dba_plugin.dba_core.lib.cluster import shell_client
from dba_plugin.dba_core.lib.general import DbaError, as_dict, quoted
from dba_plugin.dba_core.lib.topology.options import COMMON_OPTIONS

USER = "dba_restore"
THREADS = 4
# Seconds a load may take; the shell's own limits end it sooner where it fails.
LOAD_SECONDS = 6 * 3600
# Where the shell keeps what it loaded, in the client's working directory -
# not in the bucket, its default, where it would sit beside the dump.
PROGRESS_FILE = "load-progress.json"
# The accounts a load never brings: the server's own and the deployment's,
# which the engine made and relies on.
OWN_ACCOUNTS = ("root", server.SERVER_USER, "mariadb.sys", "PUBLIC", async_topology.REPLICATION_USER, backup.USER,
                benchmark.USER, monitoring.USER, USER)
_OPTIONS = ("s3_target", "prefix", "threads", "replace", "users")
# The figures the shell reports at the end of a load, by the result's names.
_FIGURES = {
    "tables": re.compile(r"^\d+ chunks \([^)]*\) for (\d+) tables in"),
    "schemas": re.compile(r"^\d+ chunks \([^)]*\) for \d+ tables in (\d+) schemas"),
    "rows": re.compile(r"^\d+ chunks \(([^,]+),"),
    "bytes_loaded": re.compile(r"^\d+ chunks \([^,]+, ([^)]+)\)"),
    "accounts": re.compile(r"^(\d+) accounts were loaded"),
    "duration": re.compile(r"^Total duration: (.+)$"),
    "warnings": re.compile(r"^(\d+) warnings were reported during the load"),
}


def check_options(options: dict) -> dict:
    """The action's options, checked, with their defaults: ``s3_target``
    and ``prefix`` (None: the newest backup of the set's), ``threads``,
    ``replace`` and ``users`` (False).

    Raises:
        DbaError: An option is unknown or of the wrong kind.
    """
    options = as_dict(options)
    unknown = sorted(set(options) - set(_OPTIONS) - set(COMMON_OPTIONS))
    if unknown:
        raise DbaError(f"The restore takes no option {quoted(unknown)}. It takes: {quoted(_OPTIONS)}.")
    for name in ("replace", "users"):
        if not isinstance(options.get(name, False), bool):
            raise DbaError(f"`{name}` is true or false.")
    return {"s3_target": shell_client.check_target_name(options.get("s3_target")),
            "prefix": shell_client.check_prefix(options.get("prefix")),
            "threads": shell_client.check_threads(options.get("threads", THREADS)),
            "replace": options.get("replace", False), "users": options.get("users", False)}


def find_dump(records: list, set_name: str, s3_target: Optional[str], prefix: Optional[str]) -> dict:
    """The dump a run loads: the one ``prefix`` names, in ``s3_target``
    (``default`` without it); without ``prefix`` the newest backup of the
    set the history holds - of ``s3_target`` where it is named.

    Args:
        records (list): The deployment's history, newest first.
        set_name (str): The set.
        s3_target (str): The option's S3 target, or None.
        prefix (str): The option's folder, or None.

    Returns:
        dict: ``s3_target``, ``prefix``, and ``schema_names`` where the
        backup recorded them (None otherwise); ``backup_finished`` where the
        history named it.

    Raises:
        DbaError: Without ``prefix``, the history holds no such backup.
    """
    record = next((r for r in records if _backup_of(r, set_name, s3_target, prefix)), None)
    if prefix is not None:
        found = (record or {}).get("backup", {})
        return {"s3_target": s3_target or found.get("s3_target") or "default", "prefix": prefix,
                "schema_names": found.get("schema_names")}
    if record is None:
        where = f" to the S3 target `{s3_target}`" if s3_target else ""
        raise DbaError(f"The history holds no backup of `{set_name}`{where} on this machine. Name the dump with "
                       "`prefix` (and `s3_target`), or back the set up first.")
    found = record["backup"]
    return {"s3_target": found["s3_target"], "prefix": found["prefix"], "schema_names": found.get("schema_names"),
            "backup_finished": record.get("finished")}


def _backup_of(record: dict, set_name: str, s3_target: Optional[str], prefix: Optional[str]) -> bool:
    found = record.get("backup")
    return (record.get("action") == "backup" and record.get("status") == "succeeded" and isinstance(found, dict)
            and found.get("set") == set_name and (s3_target is None or found.get("s3_target") == s3_target)
            and (prefix is None or found.get("prefix") == prefix))


def conflicts(dump: dict, existing: list) -> Optional[list]:
    """The schemas of a dump the set holds tables in already; None where
    the backup recorded no schemas, so that it is not known."""
    if dump.get("schema_names") is None:
        return None
    return sorted(set(dump["schema_names"]) & set(existing))


def _account_gone(access) -> bool:
    return not node_sql.user_exists(access, USER)


def argv(address: str, prefix: str, target: dict, options: dict, tls_on: bool) -> list:
    """The client's command: :func:`shell_client.argv` of ``load-dump``,
    keeping its progress in the client, with the accounts where the
    options ask for them - never :data:`OWN_ACCOUNTS` - and dropping the
    objects the set has already where they ask for that."""
    command = shell_client.argv(USER, address, tls_on, "load-dump", prefix, target, options["threads"])
    command += [f"--progressFile:str={PROGRESS_FILE}", f"--loadUsers:bool={str(options['users']).lower()}"]
    if options["users"]:
        command.append("--excludeUsers:json=[" + ",".join(f'"{name}"' for name in OWN_ACCOUNTS) + "]")
    if options["replace"]:
        command.append("--dropExistingObjects:bool=true")
    return command


def parse(output: bytes) -> dict:
    """The figures of a load, from the shell's JSON lines; a load of a dump
    without rows reports none.

    Raises:
        DbaError: The shell reported an error.
    """
    errors, texts = shell_client.lines(output)
    if errors:
        raise DbaError("The load failed: " + " ".join(errors[:3]))
    found = shell_client.figures(texts, _FIGURES)
    if "duration" not in found:
        raise DbaError("The shell reported no load: " + server.tail(output))
    return {"schemas": 0, "tables": 0, "rows": "0 rows", **found}


def run(stages, set_name: str, spec: dict, nodes, client, target: dict, options: dict, dump: dict) -> dict:
    """Loads a dump into a set; what was loaded from where, and the figures.

    Args:
        stages (Stages): The task's stages.
        set_name (str): The set.
        spec (dict): The set: its ``kind`` and ``tls``.
        nodes (Nodes): The nodes.
        client (ToolClient): The provisioner's, of the shell.
        target (dict): The S3 target, its credentials included.
        options (dict): From :func:`check_options`.
        dump (dict): From :func:`find_dump`.

    Returns:
        dict: ``set``, ``writer``, ``s3_target``, ``bucket``, ``endpoint``
        (where not AWS), ``prefix``, ``url``, ``tls``, ``replace``,
        ``users`` and the load's figures; ``note`` where the account could
        not be dropped afterwards, or a reader had not applied the load in
        time.

    Raises:
        DbaError: A step failed; the account is dropped all the same.
    """
    targets = client_run.targets_of(set_name, spec, nodes)
    ca = shell_client.prepare(stages, client, spec, nodes, "restore")
    named = shell_client.target_fields(target, dump["prefix"])
    command = argv(nodes.node(targets.writer)["private_address"], dump["prefix"], target, options, bool(ca))
    writer = nodes.access(targets.writer)
    readers = [nodes.access(name) for name in targets.others]

    def load(password: str) -> tuple:
        # a reader without the account afterwards applied its drop only where it had it: one that never got it is
        # behind, not done
        missing = client_run.wait_all(stages, readers, f"Wait until {{}} has the account `{USER}`",
                                      lambda access: not _account_gone(access), "get the restore's account")
        return missing, stages.run(
            f"Load {named['url']} into {set_name} on {targets.writer}",
            lambda: shell_client.run(client, writer, command, password, shell_client.files(target, ca),
                                     LOAD_SECONDS, parse, "load"))

    (missing, found), note = shell_client.with_account(stages, writer, USER, "ALL PRIVILEGES", load, "load",
                                                       grant_option=True)
    result = {"set": set_name, "writer": targets.writer, **named, "tls": bool(ca), "replace": options["replace"],
              "users": options["users"], **found}
    if note:
        return {**result, "note": note}
    # the drop is the run's last event: a reader without the account applied the whole load
    behind = missing + client_run.wait_all(stages, readers, "Wait until {} applied the load", _account_gone,
                                           "apply the load")
    if behind:
        result["note"] = "Not every reader applied the load yet: " + " ".join(behind)
    return result


def summary(result: dict) -> str:
    """The restore in a sentence."""
    accounts = f", {result.get('accounts', 0)} accounts" if result["users"] else ""
    text = (f"{result['url']} loaded into `{result['set']}` on {result['writer']}"
            + (", replacing the objects it had already" if result["replace"] else "")
            + f": {result['schemas']} schemas, {result['tables']} tables, {result['rows']}{accounts}.")
    return f"{text} {result['note']}" if result.get("note") else text
