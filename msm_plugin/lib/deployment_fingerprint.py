# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is designed to work with certain software (including
# but not limited to OpenSSL) that is licensed under separate terms, as
# designated in a particular file or component or in included license
# documentation.  The authors of MySQL hereby grant you an additional
# permission to link the program and your derivative works with the
# separately licensed software that they have either included with
# the program or referenced in the documentation.
#
# This program is distributed in the hope that it will be useful,  but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""The deployment fingerprint: a row of the msm_metadata VIEW (format
msm-deployment/1) that deploy_schema adds once a deployment verified clean,
so a later drift check (lib/drift_check.py) can tell an unchanged schema
and release file by their hashes, without mariadb-lsp and its comparison.

The document: {version: the release deployed, server: the server's
VERSION(), release: the source_hash of the release's version file as
live_compare reads it, objects: {kind: {name: hash}}}, each object's hash
that of the CREATE statement the server gives for it, cleaned as for an
import (live_schema.cleaned_statements). msm's own objects are left out,
the VIEW among them, so writing the row does not change what it records.

The next deployment's script makes the VIEW again from its Section 160,
without the row: a fingerprint only ever describes the deployment that is
on the server, and one that did not verify clean leaves none. A schema
deployed with the VIEW's old name gets none either, until a deployment
renames it.
"""

import json
from typing import Optional

from msm_plugin.lib import core, diagrams
from msm_plugin.lib.statements import quote_identifier

FORMAT = "msm-deployment/1"
ROW_NAME = "deployment"


def server_version(session) -> str:
    """The server's VERSION()."""
    return core.MsmDbExec("SELECT VERSION() AS version").exec(session).first["version"]


def objects(session, schema: str) -> Optional[dict]:
    """{kind: {name: hash}} of the schema's objects but msm's own; None
    where the server gave no CREATE statement for one of them, which
    leaves the fingerprint incomplete."""
    # Imported here: live_schema imports management, which imports drift_check
    from msm_plugin.lib import live_schema

    warnings = []
    statements = live_schema.cleaned_statements(
        session, schema, live_schema.listing(session, schema), warnings
    )
    if warnings:
        return None
    result = {}
    for kind, name, sql in statements:
        result.setdefault(kind, {})[name] = diagrams.source_hash(sql)
    return result


def take(session, schema: str, version: str, release_hash: str) -> Optional[dict]:
    """The fingerprint of the schema as it is now, deployed from release
    `version` (whose release_hash is given); None where it would be
    incomplete."""
    found = objects(session, schema)
    if found is None:
        return None
    return {
        "version": version, "server": server_version(session), "release": release_hash,
        "objects": found,
    }


def _view(schema: str) -> str:
    return f"{quote_identifier(schema)}.{quote_identifier(diagrams.METADATA_VIEW)}"


def _text(value) -> str:
    return value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value)


def write(session, schema: str, document: dict) -> None:
    """Makes the schema's msm_metadata VIEW again with its rows as they
    are, the document's texts unchanged, and the fingerprint as the last
    row (in place of one it had).

    Raises:
        Exception: The server's, where the VIEW cannot be read or made
            (no such VIEW, no privilege).
    """
    rows = [
        {"name": _text(row["name"]), "format": _text(row["format"]),
         "document": _text(row["document"])}
        for row in core.MsmDbExec(
            f"SELECT `name`, `format`, `document` FROM {_view(schema)}"
        ).exec(session).items
        if _text(row["format"]) != FORMAT
    ]
    rows.append({"name": ROW_NAME, "format": FORMAT, "document": document})
    core.MsmDbExec(diagrams.render_view_sql(rows, schema)).exec(session)


def read(session, schema: str) -> Optional[dict]:
    """The schema's fingerprint; None where it has none, or it cannot be
    read: the drift check then compares, which tells why where it matters."""
    try:
        row = core.MsmDbExec(
            f"SELECT `document` FROM {_view(schema)} WHERE `format` = ?"
        ).exec(session, [FORMAT]).first
    except Exception:  # noqa: BLE001 - no VIEW, no privilege: no fingerprint to use
        return None
    if not row:
        return None
    try:
        document = json.loads(_text(row["document"]))
    except ValueError:
        return None
    return document if isinstance(document, dict) else None
