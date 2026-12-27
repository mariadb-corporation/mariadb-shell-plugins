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

"""The S3 targets the backup action dumps to, kept in the shell's secret store.

A target is a bucket and the credentials that write to it - an access key id
and its secret access key - with the region and, for a service other than
AWS, the endpoint. It is stored as one JSON value under
``<context>:DBA_S3_TARGET:<name>``, the contexts those of the vendors' API
keys (:mod:`.api_keys`): ``mcp setup --setDbaS3Target`` stores the ``MCP``
ones an agent's backups use, and the agent names a target, never its
credentials. Only :func:`read_target` returns the secret, for the client
that writes the dump.
"""

# cSpell:ignore mysqlsh MariaDB

import ipaddress
import json
import re
import urllib.parse

from dba_plugin.dba_core.lib import api_keys
from dba_plugin.dba_core.lib.general import DbaError

DEFAULT_TARGET = "default"
DEFAULT_REGION = "us-east-1"

# S3's rules for a bucket name (general purpose buckets).
_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_REGION = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_KEY_ID = re.compile(r"^[\x21-\x7e]{1,256}$")


def _secret_name(name: str, context) -> str:
    return f"{api_keys.check_context(context)}:{api_keys.S3_TARGET_NAME}:{name}"


def check_name(name) -> str:
    """A target's name, refusing one the store cannot keep."""
    text = str(name).strip() if name is not None else ""
    text = text or DEFAULT_TARGET
    if not _NAME.match(text):
        raise DbaError(f"An S3 target's name is letters, digits, '_', '.' and '-', up to 64: '{name}' is not.")
    return text


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_target(name, bucket, region=None, endpoint=None) -> dict:
    """A target's name and what is stored with it, checked: refused before a
    secret is asked for.

    Returns:
        dict: ``name``, ``bucket``, ``region`` and ``endpoint`` (None for
        AWS).

    Raises:
        DbaError: One of them is not what S3 takes.
    """
    bucket = str(bucket or "").strip()
    if not _BUCKET.match(bucket) or ".." in bucket:
        raise DbaError(f"'{bucket}' is no S3 bucket name: 3 to 63 lowercase letters, digits, '.' and '-'.")
    region = str(region or "").strip() or DEFAULT_REGION
    if not _REGION.match(region):
        raise DbaError(f"'{region}' is no S3 region, such as eu-central-1.")
    endpoint = str(endpoint or "").strip().rstrip("/") or None
    if endpoint is not None:
        parsed = urllib.parse.urlsplit(endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment \
                or parsed.username or parsed.password:
            raise DbaError(f"'{endpoint}' is no S3 endpoint: give its URL, such as https://s3.example.com:9000.")
        if _is_loopback(parsed.hostname):
            # the dump runs in a client apart from this machine, where the loopback address is the client's own
            raise DbaError(f"'{endpoint}' names this machine's loopback address, which the backup's client "
                           "cannot reach: give an address of the machine the S3 service runs on.")
    return {"name": check_name(name), "bucket": bucket, "region": region, "endpoint": endpoint}


def store_target(name, bucket, access_key_id: str, secret_access_key: str, region=None, endpoint=None,
                 context=api_keys.CONTEXT_GUI) -> dict:
    """Stores an S3 target, replacing one of the same name.

    Returns:
        dict: What :func:`describe` gives: never the secret.

    Raises:
        DbaError: The target is refused (:func:`check_target`), or the key id
            or the secret is empty.
    """
    target = check_target(name, bucket, region, endpoint)
    name = target.pop("name")
    access_key_id = str(access_key_id or "").strip()
    if not _KEY_ID.match(access_key_id):
        raise DbaError("The access key id is empty or holds spaces.")
    secret_access_key = str(secret_access_key or "").strip()
    if not secret_access_key:
        raise DbaError("The secret access key is empty.")
    value = {**target, "access_key_id": access_key_id, "secret_access_key": secret_access_key}
    api_keys._shell().store_secret(_secret_name(name, context), json.dumps(value))
    return describe({**value, "name": name})


def describe(target: dict) -> dict:
    """A target as it is listed: ``name``, ``bucket``, ``region``,
    ``endpoint`` where one is stored and ``access_key_id``; never the
    secret."""
    return {"name": target["name"], "bucket": target["bucket"], "region": target["region"],
            **({"endpoint": target["endpoint"]} if target.get("endpoint") else {}),
            "access_key_id": target["access_key_id"]}


def _how_to_store(name: str, context) -> str:
    if api_keys.check_context(context) == api_keys.CONTEXT_MCP:
        return ("The user stores one with `mariadb-shell -- mcp setup --setDbaS3Target="
                f"{name} --dbaS3Bucket=<bucket> --dbaS3AccessKeyId=<key id> [--dbaS3Region=<region>] "
                "[--dbaEndpoint=<url>] --dbaApiKeyStdin`, the secret access key on stdin.")
    return f"Store one with dba.set.s3Target('{name}', ...)."


def read_target(name=None, context=api_keys.CONTEXT_GUI) -> dict:
    """A stored S3 target with its credentials, for the client that writes
    a dump.

    Raises:
        DbaError: None of that name is stored, or what is stored is damaged.
    """
    name = check_name(name)
    text = api_keys._read_secret(_secret_name(name, context))
    if text is None:
        raise DbaError(f"No S3 target `{name}` is stored. {_how_to_store(name, context)}")
    return _parsed(name, text, context)


def _parsed(name: str, text: str, context) -> dict:
    """A stored target's value, checked.

    Raises:
        DbaError: It is damaged.
    """
    try:
        value = json.loads(text)
        return {**check_target(name, value["bucket"], value.get("region"), value.get("endpoint")),
                "access_key_id": value["access_key_id"], "secret_access_key": value["secret_access_key"]}
    except (ValueError, KeyError, TypeError, DbaError) as e:
        raise DbaError(f"The S3 target `{name}` is damaged: store it again. {_how_to_store(name, context)}") from e


def delete_target(name=None, context=api_keys.CONTEXT_GUI) -> bool:
    """Deletes a stored S3 target; whether one was stored."""
    return api_keys._delete_secret(_secret_name(check_name(name), context))


def list_targets(context=api_keys.CONTEXT_GUI) -> list:
    """The stored S3 targets, as :func:`describe` gives them, by name; a
    damaged one with its name only."""
    prefix = _secret_name("", context)
    found = []
    for secret in api_keys._shell().list_secrets():
        if secret.startswith(prefix):
            name = secret[len(prefix):]
            try:
                found.append(describe(_parsed(name, api_keys._read_secret(secret) or "", context)))
            except DbaError:
                found.append({"name": name, "damaged": True})
    return sorted(found, key=lambda target: target["name"])
