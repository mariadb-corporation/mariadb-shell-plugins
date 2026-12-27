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

"""What the actions running the shell's dump utilities against an S3 bucket
share - the backup (:mod:`.backup`) and the restore (:mod:`.restore`): their
S3 options, the client's files and command, reading the shell's output, and
a temporary account on the writer for the run.

The client is the provisioner's of the shell
(:class:`~dba_plugin.dba_core.lib.provider.ToolClient`). The S3 target's
credentials reach it as files of the run only (the shell's
``s3CredentialsFile`` and ``s3ConfigFile``); the account's password on its
standard input (``--passwords-from-stdin``), so that it is on no command
line.
"""

# cSpell:ignore MariaDB mysqlsh

import json
import re
import secrets
from typing import Optional

from mysqlsh import task_manager

from dba_plugin.dba_core.lib.cluster import client_run, node_sql, server, tls
from dba_plugin.dba_core.lib.general import DbaError, is_int

MAX_THREADS = 64
# The files the client gets, in its working directory, named relative to it.
FILES = {"credentials": "s3-credentials", "config": "s3-config", "ca": "ca.pem"}
_PREFIX = re.compile(r"^[A-Za-z0-9!_.*'()-][A-Za-z0-9!_.*'()/-]{0,511}$")


def check_target_name(target) -> Optional[str]:
    """An S3 target's name as an option names it, stripped; None where none
    is given.

    Raises:
        DbaError: It is no name.
    """
    if target is None:
        return None
    if not isinstance(target, str) or not target.strip():
        raise DbaError("`s3_target` is the name of a stored S3 target.")
    return target.strip()


def check_prefix(prefix) -> Optional[str]:
    """A dump's folder in the bucket, without the slashes around it; None
    where none is given.

    Raises:
        DbaError: It is no such folder.
    """
    if prefix is None:
        return None
    prefix = prefix.strip("/") if isinstance(prefix, str) else None
    if prefix is None or not _PREFIX.match(prefix) or ".." in prefix.split("/") or "//" in prefix:
        raise DbaError("`prefix` is the folder of the dump in the bucket, such as `shop/2026-12-27`: letters, "
                       "digits and !_.*'()- in parts separated by '/', up to 512.")
    return prefix


def check_threads(threads) -> int:
    """The client's threads.

    Raises:
        DbaError: They are no whole number from 1 to :data:`MAX_THREADS`.
    """
    if not is_int(threads) or not 1 <= threads <= MAX_THREADS:
        raise DbaError(f"`threads` is a whole number from 1 to {MAX_THREADS}.")
    return threads


def url(target: dict, prefix: str) -> str:
    """Where a dump is: ``s3://<bucket>/<prefix>``."""
    return f"s3://{target['bucket']}/{prefix}"


def target_fields(target: dict, prefix: str) -> dict:
    """How a result names the dump: ``s3_target``, ``bucket``,
    ``endpoint`` (where not AWS), ``prefix`` and ``url``."""
    return {"s3_target": target["name"], "bucket": target["bucket"],
            **({"endpoint": target["endpoint"]} if target.get("endpoint") else {}), "prefix": prefix,
            "url": url(target, prefix)}


def prepare(stages, client, spec: dict, nodes, what: str) -> Optional[bytes]:
    """The stages before a run: the client made ready, and the deployment's
    authority read where the set's servers have TLS (another set's would
    turn it on against servers without); that authority, or None."""
    stages.run(f"Prepare the {what} client", lambda: client.prepare(stages.task))
    return stages.run("Read the deployment's certificate authority",
                      lambda: (tls.enabled(spec) and tls.trusted_ca(nodes)) or None)


def files(target: dict, ca: Optional[bytes]) -> dict:
    """The client's files: the S3 target's credentials and region in the
    files the shell reads (the AWS formats), and the CA certificate where
    the server's is checked."""
    found = {FILES["credentials"]: (f"[default]\naws_access_key_id = {target['access_key_id']}\n"
                                    f"aws_secret_access_key = {target['secret_access_key']}\n").encode("utf-8"),
             FILES["config"]: f"[default]\nregion = {target['region']}\n".encode("utf-8")}
    if ca:
        found[FILES["ca"]] = ca
    return found


def argv(user: str, address: str, tls_on: bool, function: str, prefix: str, target: dict, threads: int) -> list:
    """A client's command running one of the shell's dump utilities on
    ``s3://<bucket>/<prefix>``, its output one JSON object per line. Every
    value is typed, so that the command line mapper does not guess."""
    command = ["mariadb-shell", "--json=raw", "--passwords-from-stdin", f"--uri={user}@{address}:{server.PORT}"]
    if tls_on:
        command += ["--ssl-mode=VERIFY_CA", f"--ssl-ca={FILES['ca']}"]
    command += ["--", "util", function, prefix, f"--s3BucketName:str={target['bucket']}",
                f"--s3Region:str={target['region']}", f"--s3CredentialsFile:str={FILES['credentials']}",
                f"--s3ConfigFile:str={FILES['config']}", f"--threads={threads}"]
    if target.get("endpoint"):
        command.append(f"--s3EndpointOverride:str={target['endpoint']}")
    return command


def lines(output: bytes) -> tuple:
    """The shell's JSON lines (``--json=raw``): the errors it reported, and
    the text of its other lines, stripped, in order."""
    errors, texts = [], []
    for line in (output or b"").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("error"):
            errors.append(str(entry["error"]).strip())
        texts += [str(text).strip() for key, text in entry.items() if key != "error" and isinstance(text, str)]
    return errors, texts


def figures(texts: list, patterns: dict) -> dict:
    """What ``patterns`` - by name, each with one group - find in the
    shell's lines; a whole number as such."""
    found = {}
    for text in texts:
        for name, pattern in patterns.items():
            match = pattern.match(text)
            if match is not None:
                value = match.group(1).strip()
                found[name] = int(value) if value.isdigit() else value
    return found


def run(client, near, command: list, password: str, client_files: dict, timeout: float, read, what: str) -> dict:
    """Runs the shell in the client, the password on its standard input;
    what ``read`` makes of its output.

    Raises:
        DbaError: The shell failed: what it said, with its exit code.
    """
    code, out, err = client.run(near, command, stdin=password.encode("utf-8") + b"\n", timeout=timeout,
                                files=client_files)
    if code == 0:
        return read(out)
    try:
        read(out)
    except DbaError as e:
        raise DbaError(f"{e} (exit code {code})") from None
    raise DbaError(f"The {what} failed (exit code {code}): " + server.tail((err or b"") + (out or b"")))


def create_account(access, user: str, password: str, privileges, grant_option: bool = False) -> bool:
    """A run's account, made again where a run that failed left it."""
    node_sql.execute(access, [f"DROP USER IF EXISTS {node_sql.account(user)}",
                              node_sql.create_user_statement(user, password=password),
                              node_sql.grant_statement(privileges, user, grant_option=grant_option)],
                     secrets=[password])
    return True


def with_account(stages, access, user: str, privileges, work, what: str, *, grant_option: bool = False) -> tuple:
    """``work(password)`` with the account ``user`` made on ``access`` for
    it, with a random password, and dropped again - also where ``work``
    failed or the task was cancelled.

    Returns:
        tuple: What ``work`` returned, and a note where the account could
        not be dropped afterwards or the task was cancelled once ``work``
        was done (None otherwise): ``work``'s result stands then.

    Raises:
        DbaError: ``work`` or the account's creation failed; what failed
        first is what is raised.
    """
    name = access.node["name"]
    password = secrets.token_urlsafe(24)

    def drop():
        return client_run.try_clean_up(stages, f"Drop the account `{user}` on {name}",
                                       lambda: node_sql.drop_user(access, user) or True)

    try:
        stages.run(f"Create the account `{user}` on {name}",
                   lambda: create_account(access, user, password, privileges, grant_option))
        value = work(password)
    except BaseException:
        drop()
        raise
    try:
        failure = drop()
    except task_manager.TaskCancelled:
        # cancelled once the work was done: the account is dropped all the same, and the result is kept
        return value, f"The task was cancelled after the {what} had finished."
    # the result stands: the account is dropped by the next run
    return value, None if failure is None else f"The account `{user}` is still on {name}: {failure}"
