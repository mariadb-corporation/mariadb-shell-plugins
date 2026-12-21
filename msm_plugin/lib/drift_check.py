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

"""The drift check before an upgrade (deploy_schema's check_drift): the
schema on the server must still be what the release it is on deployed,
or the upgrade's update steps run on objects they were not written for.

Two comparisons, both against the version the server is on, both made by
live_compare.compare_schema:

- the server's catalog row (`deployed`, what the deployment wrote into the
  msm_metadata VIEW) with the schema on the server (`live`): the schema was
  changed by hand since it was deployed;
- that catalog row with the release's version file (`x.y.z`): the release
  was changed after it was deployed, as Flyway's validate finds.

A deployment that verified clean leaves a fingerprint
(lib/deployment_fingerprint.py): where the schema's objects and the version
file hash as they did then, on the same server version, that side is clean
without a comparison, and the check needs no mariadb-lsp where both are.

A schema deployed by an msm from before it wrote a catalog row has none,
so it is compared with the version file directly, which cannot tell the
two apart. Drift refuses the deployment, and so does a check that cannot
run (no mariadb-lsp, the version file missing): it was asked for. Texts the
server keeps in its own form that stay uncertain are told, not refused.
"""

from typing import Optional

from msm_plugin.lib import core, deployment_fingerprint

# msm.project.json's setting: whether deploy_schema checks by default
SETTING = "checkDrift"


class DriftError(ValueError):
    """The schema drifted: the deployment is refused, the message names
    what drifted."""


def setting(project_settings: dict) -> bool:
    """The project's `checkDrift` (core.boolean_setting)."""
    return core.boolean_setting(project_settings, SETTING)


def check_drift(
    session, schema_project_path: str, schema_name: str, version: str,
    substitutions: Optional[dict], lsp_path: Optional[str],
) -> tuple:
    """Checks that the schema on the server is what release `version`, the
    one the server is on, deployed.

    Returns:
        (a sentence for deploy_schema's message, {status: "clean", version,
        against: "deployed" or "release", method: "fingerprint" where the
        deployment fingerprint settled both sides, else "comparison",
        uncertain: how many texts stayed uncertain, only where some did}).

    Raises:
        DriftError: Naming what drifted.
        ValueError: Where the check could not run.
    """
    # Imported here: live_compare imports management, which imports this module
    from msm_plugin.lib import live_compare

    try:
        same = _unchanged(live_compare, session, schema_project_path, schema_name, version)
        results, against = _comparisons(
            live_compare, session, schema_project_path, schema_name, version, substitutions,
            lsp_path, same,
        )
    except Exception as e:  # noqa: BLE001 - whatever stops it, the check did not run
        raise ValueError(
            f"The drift check of `{schema_name}` could not run: {e} Deploy without "
            "check_drift to skip it."
        ) from e

    drifted = [
        (_DRIFT[side, against].format(schema=schema_name, version=version)
         + ", in " + live_compare.named_objects(live_compare.differing_objects(result))
         + ". " + live_compare.compare_hint(result["expected"], result["actual"]))
        for side, result in results.items() if not result["equal"]
    ]
    if drifted:
        raise DriftError(
            "Drift: " + " ".join(drifted) + " The upgrade was not started. Deploy without "
            "check_drift to deploy all the same."
        )

    uncertain = sum(len(result["uncertain"]) for result in results.values())
    sentence = (
        f"Drift check: the schema on the server is what release {version} deployed"
        if against == "deployed"
        else f"Drift check: the schema on the server matches release {version} (it has no "
        "catalog of its deployment, so a change of the release file is not told apart)"
    )
    method = "comparison" if results else "fingerprint"
    if method == "fingerprint":
        sentence += " (its deployment fingerprint matches)"
    check = {"status": "clean", "version": version, "against": against, "method": method}
    if uncertain:
        check["uncertain"] = uncertain
        sentence += "; " + live_compare.uncertain_clause(uncertain)
    return sentence + ".", check


# What a drifted side is said to be, by (side, what the server was compared with)
_DRIFT = {
    ("server", "deployed"): "`{schema}` was changed on the server since release {version} "
                            "was deployed",
    ("server", "release"): "`{schema}` differs from release {version}",
    ("release", "deployed"): "The release file of {version} was changed after it was deployed",
}


def _unchanged(
    live_compare, session, schema_project_path: str, schema_name: str, version: str,
) -> set:
    """The sides ("server", "release") the schema's deployment fingerprint
    shows unchanged: the objects on the same server version, the version
    file; none without a fingerprint of this version."""
    stored = deployment_fingerprint.read(session, schema_name)
    if not stored or stored.get("version") != version:
        return set()
    same = set()
    if stored.get("release") == live_compare.release_hash(schema_project_path, version):
        same.add("release")
    if (stored.get("server") == deployment_fingerprint.server_version(session)
            and stored.get("objects") == deployment_fingerprint.objects(session, schema_name)):
        same.add("server")
    return same


def _comparisons(
    live_compare, session, schema_project_path: str, schema_name: str, version: str,
    substitutions: Optional[dict], lsp_path: Optional[str], same: set,
) -> tuple:
    """(compare_schema's results by side, what the server was compared
    with): {server, release} but for the sides in `same` against the
    deployment's catalog ("deployed"), or {server} against the release file
    ("release") where the schema has no catalog."""

    def compare(expected: str, actual: str) -> dict:
        # Substitutions only where a release file is a side: compare_schema
        # refuses them for the deployed catalog against the server, which
        # both have the values already
        of_project = live_compare.needs(expected, actual)[1]
        return live_compare.compare_schema(
            session, schema_name, expected=expected, actual=actual,
            schema_project_path=schema_project_path, lsp_path=lsp_path,
            substitutions=substitutions if of_project else None,
        )

    sides = {"server": ("deployed", "live"), "release": ("deployed", version)}
    try:
        return {side: compare(*sides[side]) for side in sides if side not in same}, "deployed"
    except live_compare.NoCatalogError:
        # A fingerprint is written after the catalog row, so none is used here
        return {"server": compare(version, "live")}, "release"
