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

A schema deployed by an msm from before it wrote a catalog row has none,
so it is compared with the version file directly, which cannot tell the
two apart. Drift refuses the deployment, and so does a check that cannot
run (no mariadb-lsp, the version file missing): it was asked for. Texts the
server keeps in its own form that stay uncertain are told, not refused.
"""

from typing import Optional

# msm.project.json's setting: whether deploy_schema checks by default
SETTING = "checkDrift"

# Where a refusal sends the reader for the details
_COMPARE_HINT = (
    "msm.compare_schema with `expected` {expected} and `actual` {actual} lists the "
    "differences."
)


class DriftError(ValueError):
    """The schema drifted: the deployment is refused.

    Attributes:
        drift: {version, objects: {"server": [{kind, name}], "release":
            [{kind, name}]}, the members only where that side drifted}.
    """

    def __init__(self, message: str, drift: dict):
        super().__init__(message)
        self.drift = drift


def setting(project_settings: dict) -> bool:
    """The project's `checkDrift`: False where it has none.

    Raises:
        ValueError: For a value but true, false or null.
    """
    value = project_settings.get(SETTING)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"`{SETTING}` must be true or false, or null to remove it.")
    return value is True


def check_drift(
    session, schema_project_path: str, schema_name: str, version: str,
    substitutions: Optional[dict], lsp_path: Optional[str],
) -> tuple:
    """Checks that the schema on the server is what release `version`, the
    one the server is on, deployed.

    Returns:
        (a sentence for deploy_schema's message, {status: "clean", version,
        against: "deployed" or "release", uncertain: how many texts stayed
        uncertain, only where some did}).

    Raises:
        DriftError: Naming what drifted.
        ValueError: Where the check could not run.
    """

    # Imported here: live_compare imports management, which imports this module
    from msm_plugin.lib import live_compare

    def compare(expected: str, actual: str) -> dict:
        return live_compare.compare_schema(
            session, schema_name, expected=expected, actual=actual,
            schema_project_path=schema_project_path, lsp_path=lsp_path,
            substitutions=substitutions,
        )

    try:
        try:
            comparisons = {"server": ("deployed", "live"), "release": ("deployed", version)}
            results = {side: compare(*sides) for side, sides in comparisons.items()}
            against = "deployed"
        except live_compare.NoCatalogError:
            comparisons = {"server": (version, "live")}
            results = {"server": compare(*comparisons["server"])}
            against = "release"
    except Exception as e:  # noqa: BLE001 - whatever stops it, the check did not run
        raise ValueError(
            f"The drift check of `{schema_name}` could not run: {e} Deploy without "
            "check_drift to skip it."
        ) from e

    drifted = {
        side: live_compare.differing_objects(result)
        for side, result in results.items() if not result["equal"]
    }
    if drifted:
        raise DriftError(
            _refusal(schema_name, version, drifted, comparisons, against),
            {"version": version, "objects": drifted},
        )

    uncertain = sum(len(result["uncertain"]) for result in results.values())
    sentence = (
        f"Drift check: the schema on the server is what release {version} deployed"
        if against == "deployed"
        else f"Drift check: the schema on the server matches release {version} (it has no "
        "catalog of its deployment, so a change of the release file is not told apart)"
    )
    check = {"status": "clean", "version": version, "against": against}
    if uncertain:
        check["uncertain"] = uncertain
        sentence += (
            f"; {uncertain} text(s) the server keeps in its own form (view SELECTs, "
            "expressions) could not be told rewritten from changed"
        )
    return sentence + ".", check


def _refusal(
    schema_name: str, version: str, drifted: dict, comparisons: dict, against: str
) -> str:
    """The message of a DriftError."""
    from msm_plugin.lib import live_compare

    parts = []
    if "server" in drifted:
        what = (
            f"was changed on the server since release {version} was deployed"
            if against == "deployed"
            else f"differs from release {version}"
        )
        parts.append(f"`{schema_name}` {what}, in " + live_compare.named_objects(drifted["server"]))
    if "release" in drifted:
        parts.append(
            f"the release file of {version} was changed after it was deployed, in "
            + live_compare.named_objects(drifted["release"])
        )
    hints = " ".join(
        _COMPARE_HINT.format(expected=comparisons[side][0], actual=comparisons[side][1])
        for side in drifted
    )
    return (
        f"Drift: {'; '.join(parts)}. The upgrade was not started. {hints} Deploy without "
        "check_drift to deploy all the same."
    )
