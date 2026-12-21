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

"""deploy_schema's drift check (lib/drift_check.py): a project released
as 1.0.0 and 1.1.0, 1.0.0 deployed on the sandbox, then upgraded."""

import os

import mysqlsh
import pytest

from msm_plugin.lib import (
    deployment_fingerprint, diagrams, drift_check, live_compare, lsp, management, modeling,
)
from msm_plugin.lib.management import create_schema_project_folder
from msm_plugin.tests.unit import helpers

LSP = helpers.find_test_lsp(lambda binary: "column_types" in lsp.outline_features(binary))
needs_lsp = pytest.mark.skipif(LSP is None, reason="no mariadb-lsp binary (MSM_TEST_LSP names one)")

SCHEMA = "msm_drift_test"

TABLES_SQL = """
CREATE TABLE IF NOT EXISTS `t` (
    id INT PRIMARY KEY,
    a INT
);
"""

UPDATE_SQL = "ALTER TABLE `t` ADD COLUMN `b` INT;"


@pytest.fixture
def deployed(sandbox_session, tmp_path):
    """The project, released as 1.0.0 and 1.1.0 (`t` gains `b`), with 1.0.0
    deployed on the sandbox: (session, project path)."""
    from msm_plugin.management import generate_deployment_script, prepare_release

    path = create_schema_project_folder(
        schema_name=SCHEMA, target_path=str(tmp_path), copyright_holder="Example Ltd.",
        license="MIT",
    )
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("140", TABLES_SQL, dev_file)
    prepare_release(schema_project_path=path, version="1.0.0", next_version="1.1.0")
    management.set_section_sql_content(
        "140", TABLES_SQL.replace("a INT", "a INT,\n    b INT"), dev_file
    )
    modeling.update_schema_definition(path, LSP)
    prepare_release(schema_project_path=path, version="1.1.0", next_version="1.2.0")
    management.set_section_sql_content("240", UPDATE_SQL, update_file(path))
    for version in ("1.0.0", "1.1.0"):
        generate_deployment_script(schema_project_path=path, version=version)

    sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{SCHEMA}`")
    deploy(sandbox_session, path, "1.0.0")
    yield sandbox_session, path
    sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{SCHEMA}`")


def update_file(path: str) -> str:
    return os.path.join(path, "releases", "updates", f"{SCHEMA}_1.0.0_to_1.1.0.sql")


def version_file(path: str, version: str) -> str:
    return os.path.join(path, "releases", "versions", f"{SCHEMA}_{version}.sql")


def deploy(session, path, version="1.1.0", lsp_path=LSP, verify=False, **kwargs):
    return management.deploy_schema(
        session, path, version, verify=verify, lsp_path=lsp_path, with_verification=True,
        **kwargs
    )


def server_version(session) -> str:
    return management.get_schema_version(session=session, schema_name=SCHEMA)


@needs_lsp
def test_an_upgrade_of_a_schema_as_deployed_runs(deployed):
    session, path = deployed
    answer = deploy(session, path, check_drift=True)
    assert answer["driftCheck"] == {
        "status": "clean", "version": "1.0.0", "against": "deployed", "method": "comparison",
    }
    assert "Drift check: the schema on the server is what release 1.0.0 deployed." in (
        answer["result"]
    )
    assert server_version(session) == "1.1.0"


@needs_lsp
def test_a_schema_changed_on_the_server_is_not_upgraded(deployed):
    session, path = deployed
    session.run_sql(f"ALTER TABLE `{SCHEMA}`.`t` ADD COLUMN `x` INT")
    with pytest.raises(drift_check.DriftError) as raised:
        deploy(session, path, check_drift=True)
    message = str(raised.value)
    assert "release file" not in message
    assert f"`{SCHEMA}` was changed on the server since release 1.0.0 was deployed, in " \
           "1 object(s): table `t`." in message
    assert "`expected` deployed and `actual` live" in message
    assert server_version(session) == "1.0.0"

    # Deployed without the check all the same
    assert "driftCheck" not in deploy(session, path, check_drift=False)
    assert server_version(session) == "1.1.0"


@needs_lsp
def test_a_release_file_changed_after_its_deployment_is_told(deployed):
    session, path = deployed
    management.set_section_sql_content(
        "140", TABLES_SQL.replace("a INT", "a BIGINT"), version_file(path, "1.0.0")
    )
    with pytest.raises(drift_check.DriftError) as raised:
        deploy(session, path, check_drift=True)
    message = str(raised.value)
    assert "The release file of 1.0.0 was changed after it was deployed, in 1 object(s): " \
           "table `t`." in message
    assert "changed on the server" not in message
    assert server_version(session) == "1.0.0"


@needs_lsp
def test_a_metadata_view_that_cannot_be_read_does_not_weaken_the_check(deployed):
    session, path = deployed
    session.run_sql("CREATE USER IF NOT EXISTS 'msm_drift_reader'@'%' IDENTIFIED BY 'Secret_123'")
    try:
        session.run_sql(f"GRANT ALL ON `{SCHEMA}`.`t` TO 'msm_drift_reader'@'%'")
        data = helpers.get_connection_data()
        reader = mysqlsh.globals.shell.open_session(
            f"msm_drift_reader:Secret_123@{data['host']}:{data['port']}"
        )
        try:
            with pytest.raises(ValueError) as raised:
                live_compare._deployed_rows(reader, SCHEMA)
            assert not isinstance(raised.value, live_compare.NoCatalogError)
        finally:
            reader.close()
    finally:
        session.run_sql("DROP USER IF EXISTS 'msm_drift_reader'@'%'")


@needs_lsp
def test_a_schema_without_a_catalog_is_compared_with_its_release(deployed):
    session, path = deployed
    session.run_sql(f"DROP VIEW `{SCHEMA}`.`msm_metadata`")
    answer = deploy(session, path, check_drift=True)
    assert answer["driftCheck"]["against"] == "release"
    assert "a change of the release file is not told apart" in answer["result"]


@needs_lsp
def test_the_project_setting_turns_the_check_on(deployed):
    session, path = deployed
    management.set_project_settings(path, {"checkDrift": True}, LSP)
    session.run_sql(f"ALTER TABLE `{SCHEMA}`.`t` ADD COLUMN `x` INT")
    with pytest.raises(drift_check.DriftError):
        deploy(session, path)
    with pytest.raises(ValueError, match="`checkDrift` must be true or false"):
        management.set_project_settings(path, {"checkDrift": "yes"}, LSP)


@needs_lsp
def test_a_first_deployment_is_not_checked(deployed):
    session, path = deployed
    session.run_sql(f"DROP SCHEMA `{SCHEMA}`")
    answer = deploy(session, path, check_drift=True)
    assert "driftCheck" not in answer and server_version(session) == "1.1.0"


@needs_lsp
def test_a_check_that_cannot_run_refuses_the_upgrade(deployed, tmp_path):
    session, path = deployed
    with pytest.raises(ValueError, match="The drift check of `msm_drift_test` could not run"):
        deploy(session, path, check_drift=True, lsp_path=str(tmp_path / "no-lsp-here"))
    assert server_version(session) == "1.0.0"


@needs_lsp
def test_a_deployment_with_substitutions_is_checked(deployed):
    session, path = deployed
    management.set_project_settings(path, {"substitutions": {"owner": {"default": "app"}}}, LSP)
    answer = deploy(session, path, check_drift=True, substitutions={"owner": "shop"})
    assert answer["driftCheck"]["against"] == "deployed" and server_version(session) == "1.1.0"


def fingerprinted(session, path):
    """1.0.0 deployed again, verified, so it leaves a deployment fingerprint."""
    session.run_sql(f"DROP SCHEMA `{SCHEMA}`")
    answer = deploy(session, path, "1.0.0", verify=True)
    assert answer["verification"]["status"] == "verified", answer
    assert "No deployment fingerprint" not in answer["result"]


def metadata_formats(session) -> list:
    return [row[0] for row in session.run_sql(
        f"SELECT `format` FROM `{SCHEMA}`.`msm_metadata`"
    ).fetch_all()]


@needs_lsp
def test_a_verified_deployment_leaves_a_fingerprint(deployed):
    session, path = deployed
    assert deployment_fingerprint.read(session, SCHEMA) is None
    fingerprinted(session, path)

    stored = deployment_fingerprint.read(session, SCHEMA)
    assert stored["version"] == "1.0.0"
    assert stored["release"] == live_compare.release_hash(path, "1.0.0")
    assert stored["server"] == deployment_fingerprint.server_version(session)
    # msm's own objects are left out, so writing the row changes nothing it records
    assert stored["objects"] == deployment_fingerprint.objects(session, SCHEMA)
    assert list(stored["objects"]) == ["tables"] and list(stored["objects"]["tables"]) == ["t"]
    # The rows the deployment wrote stay, the fingerprint last
    assert metadata_formats(session)[-1] == deployment_fingerprint.FORMAT
    assert "msm-catalog/1" in metadata_formats(session)
    live_compare._deployed_catalog(session, SCHEMA)

    # Written again, it replaces itself
    deployment_fingerprint.write(session, SCHEMA, stored)
    assert metadata_formats(session).count(deployment_fingerprint.FORMAT) == 1


@needs_lsp
def test_an_unchanged_fingerprint_needs_no_comparison(deployed, tmp_path):
    session, path = deployed
    fingerprinted(session, path)
    # No mariadb-lsp: only the fingerprint can settle it
    answer = deploy(session, path, check_drift=True, lsp_path=str(tmp_path / "no-lsp-here"))
    assert answer["driftCheck"] == {
        "status": "clean", "version": "1.0.0", "against": "deployed", "method": "fingerprint",
    }
    assert "(its deployment fingerprint matches)." in answer["result"]
    assert server_version(session) == "1.1.0"
    # The upgrade's script made the VIEW again: the 1.0.0 fingerprint is gone
    assert deployment_fingerprint.FORMAT not in metadata_formats(session)


@needs_lsp
def test_a_schema_changed_after_its_fingerprint_is_compared(deployed):
    session, path = deployed
    fingerprinted(session, path)
    session.run_sql(f"ALTER TABLE `{SCHEMA}`.`t` ADD COLUMN `x` INT")
    with pytest.raises(drift_check.DriftError) as raised:
        deploy(session, path, check_drift=True)
    message = str(raised.value)
    assert "was changed on the server since release 1.0.0 was deployed" in message
    assert "release file" not in message
    assert server_version(session) == "1.0.0"


@needs_lsp
def test_a_release_file_changed_after_its_fingerprint_is_compared(deployed, tmp_path):
    session, path = deployed
    fingerprinted(session, path)
    management.set_section_sql_content(
        "140", TABLES_SQL.replace("a INT", "a BIGINT"), version_file(path, "1.0.0")
    )
    # The release file's hash differs, so it needs the comparison and its binary
    with pytest.raises(ValueError, match="could not run"):
        deploy(session, path, check_drift=True, lsp_path=str(tmp_path / "no-lsp-here"))
    with pytest.raises(drift_check.DriftError, match="The release file of 1.0.0 was changed"):
        deploy(session, path, check_drift=True)
    assert server_version(session) == "1.0.0"


@needs_lsp
def test_a_session_without_backslash_escapes_keeps_the_rows(deployed):
    session, path = deployed
    fingerprinted(session, path)
    catalog = live_compare._deployed_catalog(session, SCHEMA)
    tricky = {"text": "a 'quote', a \\backslash\\ and a \"double\" one"}
    diagrams.replace_view_row(
        session, SCHEMA, {"name": "x", "format": "msm-test/1", "document": tricky}
    )
    mode = session.run_sql("SELECT @@SESSION.sql_mode").fetch_one()[0]
    session.run_sql("SET SESSION sql_mode = CONCAT(@@SESSION.sql_mode, ',NO_BACKSLASH_ESCAPES')")
    try:
        deployment_fingerprint.write(session, SCHEMA, deployment_fingerprint.read(session, SCHEMA))
        assert "NO_BACKSLASH_ESCAPES" in session.run_sql("SELECT @@SESSION.sql_mode").fetch_one()[0]
    finally:
        session.run_sql("SET SESSION sql_mode = ?", [mode])
    assert live_compare._deployed_catalog(session, SCHEMA) == catalog
    _, rows = diagrams.metadata_rows(session, SCHEMA, ("msm-test/1",))
    assert diagrams.view_document(rows[0]["document"]) == tricky


@needs_lsp
def test_a_release_with_the_old_view_name_gets_no_fingerprint_unwarned(deployed):
    session, path = deployed
    session.run_sql(f"DROP SCHEMA `{SCHEMA}`")
    # As a release made before the rename: Section 160 names the old VIEW
    deployment = os.path.join(path, "releases", "deployment", f"{SCHEMA}_deployment_1.0.0.sql")
    with open(deployment, encoding="utf-8") as f:
        text = f.read()
    marker = "DROP VIEW IF EXISTS `msm_schema_diagrams`;"
    head, tail = text.split(marker)
    with open(deployment, "w", encoding="utf-8") as f:
        f.write(head + marker + tail.replace("`msm_metadata`", "`msm_schema_diagrams`"))
    answer = deploy(session, path, "1.0.0", verify=True)
    assert answer["verification"]["status"] == "verified", answer
    assert "No deployment fingerprint" not in answer["result"]
    assert deployment_fingerprint.read(session, SCHEMA) is None
