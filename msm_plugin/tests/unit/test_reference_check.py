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

"""deploy_schema's check of referenced schemas (lib/reference_check.py):
what a release's catalog references, and deployments onto the sandbox
with and without what it needs."""

import os
import re

import pytest

from msm_plugin.lib import core, lsp, management, modeling, reference_check, rest_removal
from msm_plugin.lib import script_format
from msm_plugin.lib.management import create_schema_project_folder
from msm_plugin.tests.unit import helpers

LSP = helpers.find_test_lsp(lambda binary: "column_types" in lsp.outline_features(binary))
needs_lsp = pytest.mark.skipif(LSP is None, reason="no mariadb-lsp binary (MSM_TEST_LSP names one)")

SCHEMA = "msm_refcheck_shop"
OTHER = "msm_refcheck_other"

TABLES_SQL = f"""
CREATE TABLE IF NOT EXISTS `orders` (
    id INT PRIMARY KEY,
    film_id INT,
    CONSTRAINT `fk_orders_film` FOREIGN KEY (`film_id`) REFERENCES `{OTHER}`.`film` (`film_id`)
);
"""

VIEW_SQL = f"""
CREATE OR REPLACE VIEW `titles` AS SELECT title FROM `{OTHER}`.`film_text`;
"""


def test_a_catalog_references_key_targets_and_view_reads_of_other_schemas():
    catalog = {"schema": "shop", "tables": [
        {"name": "orders", "foreign_keys": [
            {"name": "fk_film", "references": {"schema": "sakila", "table": "film",
                                               "columns": ["film_id"]}},
            {"name": "fk_own", "references": {"schema": "SHOP", "table": "x", "columns": ["id"]}},
            {"name": "fk_plain", "references": {"table": "y", "columns": ["id"]}},
        ]},
        {"name": "rentals", "foreign_keys": [
            {"name": "fk_film2", "references": {"schema": "sakila", "table": "film",
                                                "columns": ["film_id", "lang"]}},
        ]},
    ], "views": [
        {"name": "v", "reads": [{"schema": "sakila", "name": "actor"}, {"name": "orders"},
                                {"schema": "shop", "name": "rentals"}]},
    ]}
    needed = reference_check.referenced_objects(catalog, ("shop",))
    assert needed == {"sakila": {
        "film": {"columns": {"film_id", "lang"}, "by": [
            "the foreign key `fk_film` of `orders`", "the foreign key `fk_film2` of `rentals`"]},
        "actor": {"columns": set(), "by": ["the view `v`"]},
    }}


@pytest.fixture
def released(sandbox_session, tmp_path):
    """A project of SCHEMA whose orders refer to OTHER's film, released as
    1.0.0 with its deployment script: (session, project path)."""
    from msm_plugin.management import generate_deployment_script, prepare_release

    path = create_schema_project_folder(
        schema_name=SCHEMA, target_path=str(tmp_path), copyright_holder="Example Ltd.",
        license="MIT",
    )
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("140", TABLES_SQL, dev_file)
    modeling.update_schema_definition(path, LSP)
    prepare_release(schema_project_path=path, version="1.0.0", next_version="1.1.0")
    generate_deployment_script(schema_project_path=path, version="1.0.0")
    for schema in (SCHEMA, OTHER):
        sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{schema}`")
    yield sandbox_session, path
    for schema in (SCHEMA, OTHER):
        sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{schema}`")


def deploy(session, path, **kwargs):
    return management.deploy_schema(session, path, "1.0.0", **kwargs, verify=False)


def log_text() -> str:
    path = core.get_msm_schema_update_log_path()
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()


@needs_lsp
def test_a_deployment_is_refused_where_a_referenced_object_is_missing(released):
    session, path = released
    with pytest.raises(ValueError, match=f"needs what the server does not have: the schema "
                                         f"`{OTHER}`"):
        deploy(session, path, check_references=True)
    assert not core.db_schema_exists(session, SCHEMA)

    session.run_sql(f"CREATE SCHEMA `{OTHER}`")
    with pytest.raises(ValueError, match=re.escape(
        f"`{OTHER}`.`film` (needed by the foreign key `fk_orders_film` of `orders`)"
    )):
        deploy(session, path, check_references=True)
    session.run_sql(f"CREATE TABLE `{OTHER}`.`film` (id INT PRIMARY KEY)")
    with pytest.raises(ValueError, match=re.escape(f"the column(s) `film_id` of `{OTHER}`.`film`")):
        deploy(session, path, check_references=True)
    assert "the column(s) `film_id`" in log_text()

    session.run_sql(f"ALTER TABLE `{OTHER}`.`film` ADD COLUMN film_id INT, ADD KEY (film_id)")
    assert "completed successfully" in deploy(session, path, check_references=True)


@needs_lsp
def test_the_project_setting_turns_the_check_on_and_a_deployment_off(released):
    session, path = released
    management.set_project_settings(path, {"checkReferences": True}, LSP)
    with pytest.raises(ValueError, match="needs what the server does not have"):
        deploy(session, path)
    # Off for this deployment: the scripts run with foreign key checks off
    assert "completed successfully" in deploy(session, path, check_references=False)
    with pytest.raises(ValueError, match="`checkReferences` must be true or false"):
        management.set_project_settings(path, {"checkReferences": "yes"}, LSP)


@needs_lsp
def test_a_linked_project_is_named_to_deploy_first(released, tmp_path):
    session, path = released
    linked = os.path.join(str(tmp_path), "other.msm.project")
    management.set_project_settings(
        path, {"schemaDependencies": [{"schema": OTHER, "project": "../other.msm.project"}]}, LSP
    )
    with pytest.raises(ValueError, match=re.escape(
        f"Deploy the linked project `{os.path.normpath(linked)}` of `{OTHER}` first."
    )):
        deploy(session, path, check_references=True)


@needs_lsp
def test_a_view_reading_another_schema_is_checked(sandbox_session, tmp_path):
    from msm_plugin.management import generate_deployment_script, prepare_release

    path = create_schema_project_folder(
        schema_name=SCHEMA, target_path=str(tmp_path), copyright_holder="Example Ltd.",
        license="MIT",
    )
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("150", VIEW_SQL, dev_file)
    modeling.update_schema_definition(path, LSP)
    prepare_release(schema_project_path=path, version="1.0.0", next_version="1.1.0")
    generate_deployment_script(schema_project_path=path, version="1.0.0")
    sandbox_session.run_sql(f"CREATE SCHEMA IF NOT EXISTS `{OTHER}`")
    try:
        with pytest.raises(ValueError, match=re.escape(
            f"`{OTHER}`.`film_text` (needed by the view `titles`)"
        )):
            deploy(sandbox_session, path, check_references=True)
    finally:
        sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{OTHER}`")
        sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{SCHEMA}`")


@needs_lsp
def test_a_release_without_a_catalog_deploys_with_a_warning(released):
    session, path = released
    version_file = rest_removal.released_version_file(
        path, management.get_project_settings(path)["schemaFileName"], "1.0.0"
    )
    with open(version_file, encoding="utf-8") as f:
        script = f.read()
    sections = script_format.get_script_sections(script)
    content = sections["160"]["sql_content"]
    with open(version_file, "w", encoding="utf-8") as f:
        f.write(script.replace(content, "\n"))
    assert "completed successfully" in deploy(session, path, check_references=True)
    assert "The release 1.0.0 has no catalog" in log_text()
