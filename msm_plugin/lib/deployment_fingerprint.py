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

from typing import Optional

from msm_plugin.lib import core, diagrams

FORMAT = "msm-deployment/1"
ROW_NAME = "deployment"


def server_version(session) -> str:
    """The server's VERSION()."""
    return core.MsmDbExec("SELECT VERSION() AS version").exec(session).first["version"]


def hashes(statements: list) -> dict:
    """{kind: {name: hash}} of live_schema.cleaned_statements' list."""
    result = {}
    for kind, name, sql in statements:
        result.setdefault(kind, {})[name] = diagrams.source_hash(sql)
    return result


def objects(session, schema: str) -> Optional[dict]:
    """The hashes of the schema's objects but msm's own, read now; None
    where the server gave no CREATE statement for one of them, which
    leaves them incomplete."""
    # Imported here: live_schema imports management, which imports drift_check
    from msm_plugin.lib import live_schema

    warnings = []
    statements = live_schema.cleaned_statements(
        session, schema, live_schema.listing(session, schema), warnings
    )
    return None if warnings else hashes(statements)


def take(session, version: str, release_hash: str, collected: dict) -> Optional[dict]:
    """The fingerprint of a schema deployed from release `version` (whose
    release_hash is given), of the cleaned statements read of it
    (live_schema.live_catalog's collect); None where they are not complete."""
    if not collected.get("complete"):
        return None
    return {
        "version": version, "server": server_version(session), "release": release_hash,
        "objects": hashes(collected["statements"]),
    }


def write(session, schema: str, document: dict) -> None:
    """Puts the fingerprint into the schema's msm_metadata VIEW as its last
    row, in place of one it had (diagrams.replace_view_row).

    Raises:
        Exception: Where the VIEW cannot be read or made (no such VIEW, no
            privilege).
    """
    diagrams.replace_view_row(
        session, schema, {"name": ROW_NAME, "format": FORMAT, "document": document}
    )


def read(session, schema: str) -> Optional[dict]:
    """The schema's fingerprint; None where it has none, or it cannot be
    read: the drift check then compares, which tells why where it matters."""
    try:
        _, rows = diagrams.metadata_rows(
            session, schema, (FORMAT,), names=(diagrams.METADATA_VIEW,)
        )
        return diagrams.view_document(rows[0]["document"]) if rows else None
    except ValueError:  # no VIEW, no privilege, a damaged row: no fingerprint to use
        return None
