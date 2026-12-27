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
import json
import re
import secrets
from typing import Optional

from mysqlsh import task_manager

from dba_plugin.dba_core.lib.cluster import client_run, node_sql, server, tls
from dba_plugin.dba_core.lib.general import DbaError, as_dict, is_int, quoted
from dba_plugin.dba_core.lib.topology.options import COMMON_OPTIONS

USER = "dba_backup"
# What util.dumpInstance needs on MariaDB: the data, the definitions and the
# accounts (SELECT on everything), the backup lock (RELOAD), the binary log
# position (BINLOG MONITOR), and the rest of what its checks ask for.
PRIVILEGES = ["SELECT", "RELOAD", "PROCESS", "SHOW VIEW", "EVENT", "TRIGGER", "LOCK TABLES", "BINLOG MONITOR",
              "SHOW DATABASES"]
THREADS = 4
MAX_THREADS = 64
# Seconds a dump may take; the shell's own limits end it sooner where it fails.
DUMP_SECONDS = 6 * 3600
# The files the client gets, in its working directory, named relative to it.
FILES = {"credentials": "s3-credentials", "config": "s3-config", "ca": "ca.pem"}
_OPTIONS = ("s3_target", "prefix", "threads")
_PREFIX = re.compile(r"^[A-Za-z0-9!_.*'()-][A-Za-z0-9!_.*'()/-]{0,511}$")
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
    target = options.get("s3_target")
    if target is not None and (not isinstance(target, str) or not target.strip()):
        raise DbaError("`s3_target` is the name of a stored S3 target.")
    prefix = options.get("prefix")
    if prefix is not None:
        prefix = prefix.strip("/") if isinstance(prefix, str) else None
        if prefix is None or not _PREFIX.match(prefix) or ".." in prefix.split("/") or "//" in prefix:
            raise DbaError("`prefix` is the folder of the dump in the bucket, such as `shop/2026-12-27`: letters, "
                           "digits and !_.*'()- in parts separated by '/', up to 512.")
    threads = options.get("threads", THREADS)
    if not is_int(threads) or not 1 <= threads <= MAX_THREADS:
        raise DbaError(f"`threads` is a whole number from 1 to {MAX_THREADS}.")
    return {"s3_target": target.strip() if target else None, "prefix": prefix, "threads": threads}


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


def _create(access, password: str) -> bool:
    """The account, made again where a run that failed left it."""
    node_sql.execute(access, [f"DROP USER IF EXISTS {node_sql.account(USER)}",
                              node_sql.create_user_statement(USER, password=password),
                              node_sql.grant_statement(PRIVILEGES, USER)], secrets=[password])
    return True


def _drop(access) -> bool:
    node_sql.drop_user(access, USER)
    return True


def _has_account(access) -> bool:
    return node_sql.user_exists(access, USER)


def _files(target: dict, ca: Optional[bytes]) -> dict:
    """The client's files: the S3 target's credentials and region in the
    files the shell reads (the AWS formats), and the CA certificate where
    the server's is checked."""
    files = {FILES["credentials"]: (f"[default]\naws_access_key_id = {target['access_key_id']}\n"
                                    f"aws_secret_access_key = {target['secret_access_key']}\n").encode("utf-8"),
             FILES["config"]: f"[default]\nregion = {target['region']}\n".encode("utf-8")}
    if ca:
        files[FILES["ca"]] = ca
    return files


def _argv(address: str, prefix: str, target: dict, threads: int, tls_on: bool) -> list:
    """The client's command: the shell reading the password from its
    standard input (``--passwords-from-stdin``), so that it is on no
    command line; its output one JSON object per line. Every value is
    typed, so that the command line mapper does not guess."""
    argv = ["mariadb-shell", "--json=raw", "--passwords-from-stdin", f"--uri={USER}@{address}:{server.PORT}"]
    if tls_on:
        argv += ["--ssl-mode=VERIFY_CA", f"--ssl-ca={FILES['ca']}"]
    argv += ["--", "util", "dump-instance", prefix, f"--s3BucketName:str={target['bucket']}",
             f"--s3Region:str={target['region']}", f"--s3CredentialsFile:str={FILES['credentials']}",
             f"--s3ConfigFile:str={FILES['config']}", f"--threads={threads}"]
    if target.get("endpoint"):
        argv.append(f"--s3EndpointOverride:str={target['endpoint']}")
    return argv


def parse(output: bytes) -> dict:
    """The figures of a dump, from the shell's JSON lines.

    Raises:
        DbaError: The shell reported an error, or no dump.
    """
    errors, found = [], {}
    for line in (output or b"").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("error"):
            errors.append(str(entry["error"]).strip())
        for text in (entry.get("status"), entry.get("info")):
            for name, pattern in _FIGURES.items():
                match = pattern.match(str(text or "").strip())
                if match is not None:
                    value = match.group(1).strip()
                    found[name] = int(value) if value.isdigit() else value
    if errors:
        raise DbaError("The dump failed: " + " ".join(errors[:3]))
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
        ``tls`` and the dump's figures; ``note`` where the account could not
        be dropped afterwards.

    Raises:
        DbaError: A step failed; the account is dropped all the same.
    """
    targets = client_run.targets_of(set_name, spec, nodes)
    source, from_writer = source_of(targets)
    writer, reader = nodes.access(targets.writer), nodes.access(source)
    password = secrets.token_urlsafe(24)
    stages.run("Prepare the backup client", lambda: client.prepare(stages.task))
    # only where the set's servers have TLS: another set's authority would turn it on against servers without
    ca = stages.run("Read the deployment's certificate authority",
                    lambda: (tls.enabled(spec) and tls.trusted_ca(nodes)) or None)
    files = _files(target, ca)
    url = f"s3://{target['bucket']}/{prefix}"
    try:
        stages.run(f"Create the account `{USER}` on {targets.writer}", lambda: _create(writer, password))
        if not from_writer:
            client_run.wait(stages, reader, f"Wait until {source} has the account `{USER}`", _has_account,
                            "get the backup's account")
        figures = stages.run(
            f"Dump {set_name} from {source} to {url}",
            lambda: _dump(client, reader, _argv(nodes.node(source)["private_address"], prefix, target,
                                                options["threads"], bool(ca)), password, files))
    except BaseException:
        _try_drop(stages, writer)   # what failed first is what the user is told
        raise
    result = {"set": set_name, "source": source, "from_writer": from_writer, "s3_target": target["name"],
              "bucket": target["bucket"], **({"endpoint": target["endpoint"]} if target.get("endpoint") else {}),
              "prefix": prefix, "url": url, "tls": bool(ca), **figures}
    try:
        failure = _try_drop(stages, writer)
    except task_manager.TaskCancelled:
        # cancelled once the dump was done: the account is dropped all the same, and where the dump went is kept
        failure = None
        result["note"] = "The task was cancelled after the dump had finished."
    if failure is not None:
        # the dump stands: the account is dropped by the next run
        result["note"] = f"The account `{USER}` is still on {targets.writer}: {failure}"
    return result


def _dump(client, near, argv: list, password: str, files: dict) -> dict:
    """Runs the dump in the client; its figures.

    Raises:
        DbaError: The shell failed: what it said, with its exit code.
    """
    code, out, err = client.run(near, argv, stdin=password.encode("utf-8") + b"\n", timeout=DUMP_SECONDS,
                                files=files)
    if code == 0:
        return parse(out)
    try:
        parse(out)
    except DbaError as e:
        raise DbaError(f"{e} (exit code {code})") from None
    raise DbaError(f"The dump failed (exit code {code}): " + server.tail((err or b"") + (out or b"")))


def _try_drop(stages, writer) -> Optional[str]:
    return client_run.try_clean_up(stages, f"Drop the account `{USER}` on {writer.node['name']}",
                                   lambda: _drop(writer))


def summary(result: dict) -> str:
    """The backup in a sentence."""
    text = (f"`{result['set']}` dumped from {result['source']}"
            + (" (the writer, as no other member serves reads)" if result["from_writer"] else "")
            + f" to {result['url']}: {result.get('schemas', 0)} schemas, {result.get('tables', 0)} tables, "
            f"{result.get('rows', 0)} rows, {result.get('bytes_written', '0 bytes')}.")
    return f"{text} {result['note']}" if result.get("note") else text
