# Copyright (c) 2025, 2026, Oracle and/or its affiliates.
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

"""The MariaDB Shell Schema Management Plugin - Management"""

# cSpell:ignore mysqlsh

import json
import os
from mysqlsh.plugin_manager import plugin_function
from msm_plugin import lib
import re


@plugin_function("msm.createNewProjectFolder", shell=True, cli=True, web=True)
def create_new_project_folder(
    schema_name: str = None,
    target_path: str = None,
    copyright_holder: str = None,
    **kwargs,
) -> str | None:
    """Creates a new schema project folder.

    Args:
        schema_name (str): The name of the schema.
        target_path (str): The path to the schema project folder.
        copyright_holder (str): The name of the copyright holder.
        **kwargs: Additional options.

    Keyword Args:
        overwrite_existing (bool): If the project folder already exists, overwrite it.
        allow_special_chars (bool): If set to True, allows all characters
        license (str): The license to use for the project.
        enforce_target_path (bool): If set to true, the target_path is created if it does not yet exist.
        copyrights (list): The copyright notices of the project, for a project held
            by more than one copyright holder. When given, it takes the place of
            copyright_holder.
        year_of_creation (str): The year of creation of the copyright, for a
            project that existed before. Defaults to the current year. It is
            stored in msm.project.json, where it can be changed later; the
            year of the last update follows by itself when a change is
            applied in a later year.
        add_to_project_list (bool): Whether to add the new project to the
            project list (see msm.listProjects). Defaults to True.

    Returns:
        None
    """

    overwrite_existing = kwargs.get("overwrite_existing", False)
    allow_special_chars = kwargs.get("allow_special_chars", False)
    license = kwargs.get("license", None)
    enforce_target_path = kwargs.get("enforce_target_path", False)
    copyrights = kwargs.get("copyrights", None)
    year_of_creation = kwargs.get("year_of_creation", None)
    add_to_project_list = kwargs.get("add_to_project_list", True)

    if schema_name is None and lib.core.get_interactive_default():
        schema_name = lib.core.prompt("Enter the database schema name: ")

    lib.management.check_mysql_identifier(
        identifier=schema_name, must_be_usable_when_unquoted=not allow_special_chars
    )

    if target_path is None and lib.core.get_interactive_default():
        target_path = lib.core.prompt(
            "Enter the path the project folder should be created in: "
        )

    if (
        copyright_holder is None
        and not copyrights
        and lib.core.get_interactive_default()
    ):
        copyright_holder = lib.core.prompt("Enter the name of the copyright holder: ")
        if year_of_creation is None:
            # An empty answer is the current year
            year_of_creation = lib.core.prompt(
                "Enter the year of creation of the copyright "
                f"({lib.management.current_year()}): "
            )

    # The schema name was checked above, a missing one raised there
    if not target_path:
        raise ValueError("A target_path has to be given.")

    if license is None:
        license = "None"

    try:
        project_path = lib.management.create_schema_project_folder(
            schema_name=schema_name,
            target_path=target_path,
            copyright_holder=copyright_holder,
            license=license,
            overwrite_existing=overwrite_existing,
            allow_special_chars=allow_special_chars,
            enforce_target_path=enforce_target_path,
            copyrights=copyrights,
            year_of_creation=year_of_creation,
        )

        if add_to_project_list:
            lib.projects.add_project(project_path)

        if lib.core.get_interactive_default():
            print(f'The project folder "{project_path}" has been created successfully.')
    except ValueError as e:
        if lib.core.get_interactive_default():
            print(str(e))
        else:
            raise e

    if not lib.core.get_interactive_default():
        return project_path


@plugin_function("msm.listProjects", shell=True, cli=True, web=True)
def list_projects() -> list[dict]:
    """Returns the schema projects in the project list

    The project list holds the schema projects the user works with, each filed
    in a folder of the list and shown with an optional caption and color. A
    project is added with msm.addProject, or when msm.createNewProjectFolder
    creates it.

    Returns:
        One dict per project, sorted by project path: project_path, the
        folder it is filed in ("/" for the top level), caption and color ("" for
        none), mcp_access (whether LLMs may work on it), the schema_name its settings file states (None where that cannot
        be read), whether the folder still exists as a project and its
        last_released_version ("x.y.z", None where it has no release or cannot be read).
    """
    return lib.projects.list_projects()


@plugin_function("msm.addProject", shell=True, cli=True, web=True)
def add_project(project_path: str, **kwargs) -> dict:
    """Adds an existing schema project to the project list

    Adding a project that is listed already changes the details given and keeps
    the others.

    Args:
        project_path (str): The path to the schema project folder.
        **kwargs: Additional options.

    Keyword Args:
        folder (str): The folder of the list to file the project in, such as
            "/Shop/Production". Defaults to the top level for a new entry.
        caption (str): The caption to show the project with.
        color (str): The color to show the project in: red, orange, yellow,
            green, blue or purple.
        mcp_access (bool): Whether LLMs may work on the project through an MCP
            server started without --gui. Defaults to True for a new entry.

    Returns:
        The project as msm.listProjects reports it.
    """
    return lib.projects.add_project(
        project_path=project_path,
        folder=kwargs.get("folder", None),
        caption=kwargs.get("caption", None),
        color=kwargs.get("color", None),
        mcp_access=kwargs.get("mcp_access", None),
    )


@plugin_function("msm.updateProject", shell=True, cli=True, web=True)
def update_project(project_path: str, **kwargs) -> dict:
    """Changes how a listed schema project is filed and shown

    Each option left out keeps what the project has; an empty string clears it.

    Args:
        project_path (str): The path to the schema project folder, as listed.
        **kwargs: Additional options.

    Keyword Args:
        folder (str): The folder of the list to move the project to; "/" is
            the top level.
        caption (str): The caption to show the project with.
        color (str): The color to show the project in: red, orange, yellow,
            green, blue or purple.
        mcp_access (bool): Whether LLMs may work on the project through an MCP
            server started without --gui.

    Returns:
        The project as msm.listProjects reports it.
    """
    return lib.projects.update_project(
        project_path=project_path,
        folder=kwargs.get("folder", None),
        caption=kwargs.get("caption", None),
        color=kwargs.get("color", None),
        mcp_access=kwargs.get("mcp_access", None),
    )


@plugin_function("msm.removeProject", shell=True, cli=True, web=True)
def remove_project(project_path: str) -> str:
    """Removes a schema project from the project list

    The project folder on disk is left as it is.

    Args:
        project_path (str): The path to the schema project folder, as listed.

    Returns:
        The project path as it was listed.
    """
    return lib.projects.remove_project(project_path=project_path)


@plugin_function("msm.get.projectSettings", shell=True, cli=True, web=True)
def get_project_settings(**kwargs) -> dict | None:
    """Returns information about the schema project

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.

    Returns:
        A dict with information about the schema project.
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())

    project_settings = lib.management.get_project_settings(
        schema_project_path=schema_project_path
    )

    if lib.core.get_interactive_default():
        print(json.dumps(project_settings, indent=4))
    else:
        return project_settings


@plugin_function("msm.get.projectInformation", shell=True, cli=True, web=True)
def get_project_information(**kwargs) -> dict | None:
    """Returns information about the schema project

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.

    Returns:
        A dict with information about the schema project.
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())

    project_info = lib.management.get_project_info(
        schema_project_path=schema_project_path
    )

    if lib.core.get_interactive_default():
        print(json.dumps(project_info, indent=4))
    else:
        return project_info


@plugin_function("msm.set.developmentVersion", shell=True, cli=True, web=True)
def set_development_version(**kwargs) -> None:
    """Sets the development version inside the development/schema_next.sql file

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.
        version (str): The new version to create.

    Returns:
        None
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())
    version = kwargs.get("version", None)

    current_dev_version = lib.management.get_schema_development_version(
        schema_project_path
    )

    if version is None and lib.core.get_interactive_default():
        version = lib.core.prompt(
            "Please enter the version to be used for the release "
            f"({current_dev_version}): "
        )
        if version == "":
            version = current_dev_version
        elif re.fullmatch(r"\d+\.\d+\.\d+", version) is None:
            raise ValueError(
                "The version has to be provided in the following format: major.minor.patch"
            )
    elif version is None:
        raise ValueError("No version specified.")

    lib.management.set_development_version(
        schema_project_path=schema_project_path, new_version=version, write_to_file=True
    )


@plugin_function("msm.get.releasedVersions", shell=True, cli=True, web=True)
def get_released_versions(**kwargs) -> list[list[int, int, int]] | None:
    """Returns the all released version of the database schema

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.

    Returns:
        The list of released versions or None
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())

    released_versions = lib.management.get_released_versions(
        schema_project_path=schema_project_path
    )

    if lib.core.get_interactive_default():
        if len(released_versions) > 0:
            print(
                "\n".join(
                    ".".join(str(number) for number in version)
                    for version in released_versions
                )
            )
        else:
            print("None")
    else:
        return released_versions


@plugin_function("msm.get.lastReleasedVersion", shell=True, cli=True, web=True)
def get_last_released_version(**kwargs) -> list[int, int, int] | None:
    """Returns the last released version of the database schema

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.

    Returns:
        The last released version
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())

    last_version = lib.management.get_last_released_version(
        schema_project_path=schema_project_path
    )

    if lib.core.get_interactive_default():
        print("%d.%d.%d" % tuple(last_version) if last_version is not None else "None")
    else:
        return last_version


@plugin_function("msm.get.lastDeploymentVersion", shell=True, cli=True, web=True)
def get_last_deployment_version(**kwargs) -> list[int, int, int] | None:
    """Returns the last deployment version of the database schema

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.

    Returns:
        The last deployment version
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())

    versions = lib.management.get_deployment_script_versions(schema_project_path)
    last_version = versions[-1] if versions else None

    if lib.core.get_interactive_default():
        print("%d.%d.%d" % tuple(last_version) if last_version is not None else "None")
    else:
        return last_version


@plugin_function("msm.prepareRelease", shell=True, cli=True, web=True)
def prepare_release(**kwargs) -> list[str]:
    """Adds a new database schema release

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.
        version (str): The new version to create.
        next_version (str): The next development version.
        allow_to_stay_on_same_version (bool): Whether to allow to stay on the same version for further development
            work. Defaults to False.
        overwrite_existing (bool): Whether existing files should be overwritten. Defaults to False.
        lsp_path (str): The MariaDB SQL language server's binary, mariadb-lsp, or its folder.
            By default it is looked for next to the shell, on the PATH and in ~/.local/bin.
            A release makes the schema snapshot of its diagrams again and fails without it.
            It also works out the update script's Section 280: a DROP ... IF EXISTS of every
            REST service, schema and object, and a REMOVE AUTH APP ... IF EXISTS of every auth
            app link, the previous release's Section 180 created and this one's no longer does.

    Returns:
        The list of generated files
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())
    version = kwargs.get("version", None)
    next_version = kwargs.get("next_version", None)
    allow_to_stay_on_same_version = kwargs.get("allow_to_stay_on_same_version", False)
    overwrite_existing = kwargs.get("overwrite_existing", False)

    project_info = lib.management.get_project_info(
        schema_project_path=schema_project_path
    )
    current_dev_version = project_info.get("currentDevelopmentVersion")
    last_released_version = project_info.get("lastReleasedVersion")

    if version is None and lib.core.get_interactive_default():
        version = lib.core.prompt(
            "Please enter the version to be used for the release "
            f"({current_dev_version}): "
        )
        if version == "":
            version = current_dev_version
        elif re.fullmatch(r"\d+\.\d+\.\d+", version) is None:
            raise ValueError(
                "The version has to be provided in the following format: major.minor.patch"
            )
    elif version is None:
        raise ValueError("No version specified.")

    if last_released_version is not None and lib.core.convert_version_str_to_list(
        last_released_version
    ) > lib.core.convert_version_str_to_list(version):
        raise ValueError(
            f"The given version {version} is lower than the last released version {last_released_version}."
        )

    if next_version is None and lib.core.get_interactive_default():
        next_version = lib.core.convert_version_str_to_list(version)
        next_version[2] = next_version[2] + 1
        next_version_proposal = ".".join(str(number) for number in next_version)
        next_version = lib.core.prompt(
            "Please enter the next version to used for development "
            f"({next_version_proposal}): "
        )
        if next_version == "":
            next_version = next_version_proposal
        elif not allow_to_stay_on_same_version and lib.core.convert_version_str_to_list(
            next_version
        ) <= lib.core.convert_version_str_to_list(version):
            confirmation = lib.core.prompt(
                "Are you sure to not increase the version of the database schema that is being worked on?"
                f"(yes/NO): "
            )
            if confirmation != "yes":
                raise ValueError(
                    "The next development version needs to be higher than the version for release "
                    f"{version}."
                )
            allow_to_stay_on_same_version = True
    elif next_version is None:
        raise ValueError("No next_version specified.")

    warnings = []
    files_for_release = lib.management.prepare_release(
        schema_project_path=schema_project_path,
        version=version,
        next_version=next_version,
        allow_to_stay_on_same_version=allow_to_stay_on_same_version,
        overwrite_existing=overwrite_existing,
        lsp_path=kwargs.get("lsp_path"),
        warnings=warnings,
    )

    if lib.core.get_interactive_default():
        print(
            "The following file(s) have been prepared for release:\n"
            + "\n".join(files_for_release)
        )
        for warning in warnings:
            print(f"WARNING: {warning}")
    else:
        return files_for_release


@plugin_function("msm.get.sqlContentFromSection", shell=True, cli=True, web=True)
def get_sql_content_from_section(file_path: str, section_id: str) -> str:
    """Returns the SQL content of a MSM section

    Args:
        file_path (str): The path of the SQL file.
        section_id (str): The id of the section.

    Returns:
        The SQL content as string
    """
    section = lib.management.get_file_section(
        file_path=file_path, section_id=section_id
    )

    if section is not None:
        sql_content, _start_position, _end_position = lib.management.get_sql_content(
            section["full_content"]
        )
        return sql_content
    else:
        return None


@plugin_function("msm.set.sectionSqlContent", shell=True, cli=True, web=True)
def set_section_sql_content(file_path: str, section_id: str, sql_content: str) -> None:
    """Sets the SQL content of a MSM section of a file

    Args:
        file_path (str): The path of the SQL file.
        section_id (str): The id of the section.
        sql_content (str): The sql content to set

    Returns:
        None
    """
    lib.management.set_section_sql_content(
        file_path=file_path, section_id=section_id, sql_content=sql_content
    )


@plugin_function("msm.splitSections", shell=True, cli=True, web=True)
def split_sections(**kwargs) -> dict:
    """Splits sections of a project's development script into breakout files by object kind

    Section 140 goes into development/sections/140-10_tables.sql, 140-20_table_additions.sql
    and 140-30_inserts.sql, Section 150 into 150-10_procedures_functions.sql, 150-20_views.sql,
    150-30_triggers.sql and 150-40_events.sql (routines first, as a view cannot be created
    before a function it calls), and Section 170 into 170_roles.sql. Each section then includes
    its files by SOURCE directives. Statements keep the comments above them and their order
    within a file. The statements are found by the mariadb-lsp binary. A section that includes
    a file already, has nothing to move, or has a statement that fits no file between two that
    move is left as it is and reported. Every section of the template the script lacks is added.
    A schema snapshot of the diagrams that matched the script before is made again.

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        sections (list): The sections to split, of 140, 150 and 170 (or a comma separated
            string of them). Defaults to all three.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        split: the breakout files of each section split, skipped: the reason for each section
        left as it is, sections_added: the template sections that were missing, files: the
        files written, snapshot_updated: whether the schema snapshot was made again, and
        snapshot_error: why it could not be, where it could not.
    """
    project = kwargs.get("schema_project_path") or lib.core.get_working_dir()
    section_ids = kwargs.get("sections")
    if isinstance(section_ids, (str, int)):
        section_ids = [part.strip() for part in str(section_ids).split(",") if part.strip()]
    result = lib.modeling.split_sections(
        project,
        section_ids=[str(section_id) for section_id in section_ids] if section_ids else None,
        lsp_path=kwargs.get("lsp_path"),
    )
    if lib.core.get_interactive_default():
        for section_id, files in result["split"].items():
            print(f"MSM Section {section_id} now includes {', '.join(files)}.")
        for section_id, reason in result["skipped"].items():
            print(f"MSM Section {section_id} was left as it is. {reason}")
        if result.get("snapshot_error"):
            print(f"The schema snapshot could not be made again: {result['snapshot_error']}")
        if result["sections_added"]:
            print(f"Added the missing MSM Section(s) {', '.join(result['sections_added'])}.")
        if not result["files"]:
            print("No file was changed.")
    else:
        return result


@plugin_function("msm.generateDeploymentScript", shell=True, cli=True, web=True)
def generate_deployment_script(**kwargs) -> str:
    """Generate the deployment script for a release

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.
        version (str): The released version to create the deployment script for. Defaults to
            the last release, which an interactive session is asked to confirm.
        overwrite_existing (bool): Whether existing files should be overwritten. Defaults to False.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin. It is needed where an update script
            removes REST endpoints (its Section 280) and the version has a Section 180: a
            removal of what the version defines again is commented out, so it keeps its id.

    Returns:
        The file path of the deployment script
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())
    overwrite_existing = kwargs.get("overwrite_existing", False)

    version = kwargs.get("version", None)
    if version is None:
        # The last release by default; asked only when interactive
        last_released_version = lib.management.get_last_released_version(
            schema_project_path
        )
        if last_released_version is None:
            raise ValueError(
                f"The schema project {schema_project_path} has no release yet. "
                "Please prepare a release with msm.prepareRelease first."
            )
        version = lib.core.convert_version_list_to_str(last_released_version)
        if lib.core.get_interactive_default():
            answer = lib.core.prompt(
                "Please enter the version to generate the deployment script for "
                f"({version}): "
            ).strip()
            if answer != "":
                version = answer
    lib.core.convert_version_str_to_list(version)  # refuses one not major.minor.patch

    deployment_script_path = lib.management.generate_deployment_script(
        schema_project_path=schema_project_path,
        version=version,
        overwrite_existing=overwrite_existing,
        lsp_path=kwargs.get("lsp_path"),
    )

    if lib.core.get_interactive_default():
        print(
            f"The deployment script `{deployment_script_path}` was created successfully."
        )
    else:
        return deployment_script_path


@plugin_function("msm.get.deploymentScriptVersions", shell=True, cli=True, web=True)
def get_deployment_script_versions(**kwargs) -> list[list[int, int, int]] | None:
    """Returns the versions that have a deployment script

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.

    Returns:
        The list of deployment script versions or None
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())

    deployed_versions = lib.management.get_deployment_script_versions(
        schema_project_path=schema_project_path
    )

    if lib.core.get_interactive_default():
        if len(deployed_versions) > 0:
            print(
                "\n".join(
                    ".".join(str(number) for number in version)
                    for version in deployed_versions
                )
            )
        else:
            print("None")
    else:
        return deployed_versions


@plugin_function("msm.get.availableLicenses", shell=True, cli=True, web=True)
def get_available_licenses() -> list[str]:
    """Returns the list of available licenses

    Returns:
        The available licenses as a list of strings
    """
    available_licenses = lib.management.get_available_licenses()

    if lib.core.get_interactive_default():
        print("\n".join(available_licenses))
    else:
        return available_licenses


@plugin_function("msm.get.schemaExists", shell=True, cli=True, web=True)
def get_schema_exists(**kwargs) -> bool:
    """Checks whether the given schema exists

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.
        session (object): The database session to use.

    Returns:
        True if the schema exists
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())
    session = lib.core.get_current_session(kwargs.get("session", None))

    return lib.management.get_schema_exists(
        session=session, schema_project_path=schema_project_path
    )


@plugin_function("msm.get.schemaIsManaged", shell=True, cli=True, web=True)
def get_schema_is_managed(**kwargs) -> bool:
    """Checks whether the given schema is managed by MSM

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.
        session (object): The database session to use.

    Returns:
        True if the schema is managed by MSM
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())
    session = lib.core.get_current_session(kwargs.get("session", None))

    return lib.management.get_schema_is_managed(
        session=session, schema_project_path=schema_project_path
    )


@plugin_function("msm.get.schemaVersion", shell=True, cli=True, web=True)
def get_schema_version(**kwargs) -> str | None:
    """Returns the current version of the database schema

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.
        session (object): The database session to use.

    Returns:
        The current version as string or None if not managed by MSM
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())
    session = lib.core.get_current_session(kwargs.get("session", None))

    return lib.management.get_schema_version(
        session=session, schema_project_path=schema_project_path
    )


@plugin_function("msm.deploySchema", shell=True, cli=True, web=True)
def deploy_schema(**kwargs) -> str:
    """Deploys the database schema

    Deploys the given version of the database schema. If no version is given,
    the latest available version will be deployed.

    If an existing schema version is upgraded and backups are enabled, a dump
    of that schema is created first, and is loaded back should the update fail.
    Without backups the schema is left as the failed update leaves it, so no
    dump is written and nothing is restored.

    A log will be written during the update.

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project.
        version (str): The version to deploy.
        backup_directory (str): The directory to be used for backups
        backup (bool): Whether to dump an existing schema before updating it,
            so it can be restored if the update fails. Defaults to False.
        substitutions (dict): The values of the substitutions the project
            declares in msm.project.json, e.g. {"schema_prefix": "acme_"}.
            Every /*<msm:name>*/ comment in the scripts and in the schema
            name is replaced with its value before the scripts run.
        online_alter (dict): This deployment's online ALTER TABLE setting,
            over the project's `onlineAlter` in msm.project.json, e.g.
            {"maxRebuildBytes": 1073741824} or {"enabled": false}. The keys
            are enabled, maxRebuildBytes, galeraMaxBytes, nboLock,
            maxLockedBytes, lockWait, maxRetries and tables (per table, the same keys but tables).
        check_references (bool): Whether to check first that the server has the other schemas'
            tables, views and columns the version's foreign keys and views name, refusing the
            deployment where one is missing (Section 010 turns the foreign key checks off, so
            without it the deployment succeeds without them). Defaults to the project's
            `checkReferences` setting, false where it has none.
        check_drift (bool): Whether to check, before an upgrade, that the schema on the server
            is still what the release it is on deployed (nothing changed by hand since) and that
            release's file what was deployed of it, refusing the upgrade where either drifted or
            the check cannot run (it needs mariadb-lsp, unless the deployment fingerprint shows
            both unchanged). Defaults to the project's `checkDrift` setting, false where it has
            none.
        verify (bool): Whether to compare the schema on the server with the
            deployed release afterwards and tell the result in the message
            (the differences also go to the update log). Only a report, the
            deployment stands whatever it finds. Where it verifies, a
            fingerprint of the deployment is added to the msm_metadata VIEW,
            which a later drift check compares first. Defaults to true.
        lsp_path (str): The mariadb-lsp binary or its folder, for the
            verification. By default it is looked for next to the shell,
            on the PATH and in ~/.local/bin.
        with_verification (bool): Whether to return a dict instead of the
            message alone, with the message as `result` and what the
            verification found as `verification` (status verified, differs
            or failed, version, and objects that differ, uncertain or
            reason); `verification` is left out where none ran. What the
            drift check found is `driftCheck` (status clean, version, what
            it compared with as `against`, deployed or release, how as
            `method`, fingerprint or comparison, and uncertain), where one
            ran.
        session (object): The database session to use.

    Returns:
        A string containing information about the performed operation, or
        the dict with_verification asks for
    """
    schema_project_path = kwargs.get("schema_project_path", lib.core.get_working_dir())
    version = kwargs.get("version", None)
    backup_directory = kwargs.get("backup_directory", None)
    backup = kwargs.get("backup", False)
    substitutions = kwargs.get("substitutions", None)
    online_alter = kwargs.get("online_alter", None)
    check_references = kwargs.get("check_references", None)
    check_drift = kwargs.get("check_drift", None)
    verify = kwargs.get("verify", True)
    lsp_path = kwargs.get("lsp_path", None)
    with_verification = kwargs.get("with_verification", False)
    session = lib.core.get_current_session(kwargs.get("session", None))

    return lib.management.deploy_schema(
        session=session,
        schema_project_path=schema_project_path,
        version=version,
        backup_directory=backup_directory,
        backup=backup,
        substitutions=substitutions,
        online_alter=online_alter,
        check_references=check_references,
        check_drift=check_drift,
        verify=verify,
        lsp_path=lsp_path,
        with_verification=with_verification,
    )


def _returned(value):
    """Prints the value in an interactive shell, returns it otherwise."""
    if lib.core.get_interactive_default():
        print(json.dumps(value, indent=4))
        return None
    return value


@plugin_function("msm.onlineAlterTable", shell=True, cli=True, web=True)
def online_alter_table(schema: str, table: str, spec: str, **kwargs) -> dict:
    """Runs one ALTER TABLE online, the least disruptive way the server accepts

    Tries ALGORITHM=INSTANT, then NOCOPY, INPLACE and COPY with LOCK=NONE, then a Galera NBO where
    allowed, then LOCK=SHARED and LOCK=EXCLUSIVE, each with explicit clauses the server
    either honours or refuses at once. The result says which applied the change, or
    NEEDS_EXTERNAL where none did and nothing was changed.

    Args:
        schema (str): The table's schema.
        table (str): The table.
        spec (str): Everything after ALTER TABLE <table>, without ALGORITHM or LOCK.
        **kwargs: Additional options.

    Keyword Args:
        options (dict): The limits, with the keys of msm.project.json's onlineAlter
            (maxRebuildBytes, galeraMaxBytes, nboLock, maxLockedBytes, lockWait,
            maxRetries); the defaults for those left out.
        session (object): The database session to use. Defaults to the global one.

    Returns:
        A dict with method, applied, reason, table_size, galera and steps.
    """
    options = lib.online_alter.Options.from_dict(kwargs.get("options", None))
    session = lib.core.get_current_session(kwargs.get("session", None))
    result = lib.online_alter.alter_table(session, schema, table, spec, options)
    return _returned(lib.online_alter.result_dict(result))


@plugin_function("msm.get.onlineAlterDefaults", shell=True, cli=True, web=True)
def get_online_alter_defaults() -> dict:
    """Returns the online ALTER TABLE options msm uses where nothing is set

    The same as the defaults of msm.get.onlineAlterSettings, without a project: for a live
    table's settings.

    Returns:
        A dict with maxRebuildBytes, galeraMaxBytes, nboLock, maxLockedBytes, lockWait and
        maxRetries.
    """
    return _returned(lib.online_alter.Options().to_dict())


@plugin_function("msm.get.onlineAlterSettings", shell=True, cli=True, web=True)
def get_online_alter_settings(**kwargs) -> dict:
    """Returns the project's online ALTER TABLE setting, and what it gives a table

    Args:
        **kwargs: Additional options.

    Keyword Args:
        table (str): A table to resolve the options of.
        schema_project_path (str): The path to the schema project. Defaults to the working directory.

    Returns:
        A dict with defaults, setting, table, enabled and options.
    """
    return _returned(lib.management.get_online_alter_settings(
        kwargs.get("schema_project_path", lib.core.get_working_dir()), kwargs.get("table", None)))


@plugin_function("msm.set.projectSettings", shell=True, cli=True, web=True)
def set_project_settings(settings: dict, **kwargs):
    """Changes settings of a schema project's msm.project.json

    Only the keys given change; null removes an optional one (customLicense, onlineAlter,
    substitutions, maxInlineSectionSize, schemaDependencies, checkReferences, checkDrift). A value replaces
    the stored one as a whole. Everything is checked first, and nothing is
    written when anything is refused. Changed copyright years, holders or a
    changed license are brought into the notices and license blocks of the
    development files; released files stay as released. A schema no longer
    in schemaDependencies loses its figures on the diagrams, and a stored
    reference that goes (or becomes a linked project) loses its file in
    development/references.

    Args:
        settings (dict): The settings to change: copyrights (a list of
            {holder, yearOfCreation, yearOfLastUpdate, tracksUpdates}), license
            (BSD, GPL-2.0, MIT, None or CUSTOM), customLicense (the text of a
            CUSTOM license; placeholders ${copyright_notices}, ${copyright_holder},
            ${year}), onlineAlter, substitutions, maxInlineSectionSize,
            schemaDependencies (the schemas the project's objects reference, each
            a schema name, whose objects are stored in development/references, or
            {schema, project} linking another MSM project by its relative path),
            checkReferences (true: msm.deploySchema checks the referenced schemas'
            tables and columns before it runs the scripts), checkDrift (true
            makes msm.deploySchema refuse an upgrade of a schema that is no
            longer what its release deployed).
            schemaName and schemaFileName cannot be changed here;
            msm.renameSchema renames the schema.
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        lsp_path (str): The MariaDB SQL language server binary to make the schema snapshot
            again with. Defaults to looking for it.
        preview (bool): Check the settings and write nothing; tell what removing
            referenced schemas would do instead.

    Returns:
        The files written or deleted. With preview, removed_schemas (each with schema,
        origin, project, file (the stored reference's file that is deleted), diagrams
        (name, figures, connections: what each loses), foreign_keys and views (the
        project's own that use the schema)) and warnings (also for a schema read from a new
        source, a stored reference becoming a linked project or a link to another folder,
        naming the diagrams whose figures of it follow the new source's objects).
    """
    return lib.management.set_project_settings(
        kwargs.get("schema_project_path") or lib.core.get_working_dir(), settings,
        lsp_path=kwargs.get("lsp_path"), preview=bool(kwargs.get("preview")))


@plugin_function("msm.renameSchema", shell=True, cli=True, web=True)
def rename_schema(new_schema_name: str = None, **kwargs) -> dict:
    """Renames the schema of a project that has no release yet

    Everything that names the schema follows: schemaName and schemaFileName in
    msm.project.json, the development script's file names, the USE, CREATE SCHEMA, every
    qualifier and the banners in its SQL and the files it includes (found by the MariaDB SQL
    language server's binary mariadb-lsp), the pending update script, the lines of README.md
    and CHANGELOG.md the template wrote, the schema snapshot of the diagrams and - where it
    still has msm's name for the old schema - the project folder, which the project lists
    follow. Everything is changed, or nothing.

    A project with a release is refused: the databases deployed from it would keep the old
    name.

    Args:
        new_schema_name (str): The new name. A dry run may leave it out, to learn whether the
            project can be renamed at all.
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        dry_run (bool): Work the rename out and tell what it would change, without changing
            anything. A refusal is then answered, not raised.
        allow_special_chars (bool): Allow a name that has to be quoted in SQL.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        allowed, reason (released, invalid-name, same-name, folder-exists or lsp-missing where
        a dry run is refused), message, project_path (the folder afterwards),
        previous_project_path, files (written, or that would be), migration (none: there is no
        release), warnings and dependents (the other listed projects that link to this one and
        follow the rename, each with its project_path, files and warnings).
    """
    result = lib.renaming.rename_schema(
        kwargs.get("schema_project_path") or lib.core.get_working_dir(),
        new_schema_name,
        dry_run=bool(kwargs.get("dry_run", False)),
        lsp_path=kwargs.get("lsp_path"),
        allow_special_chars=bool(kwargs.get("allow_special_chars", False)),
    )
    if not kwargs.get("dry_run"):
        _follow_working_dir(result["previous_project_path"], result["project_path"])
    if lib.core.get_interactive_default():
        if not result["allowed"]:
            print(result["message"])
            return
        verb = "would be" if kwargs.get("dry_run") else "was"
        if result["project_path"] != result["previous_project_path"]:
            print(f"The project {verb} moved to {result['project_path']}.")
        print(f"{len(result['files'])} file(s) {verb} written.")
        for warning in result["warnings"]:
            print(f"Warning: {warning}")
        for dependent in result["dependents"]:
            print(f"The project {dependent['project_path']} {verb} changed to follow: "
                  f"{len(dependent['files'])} file(s).")
            for warning in dependent["warnings"]:
                print(f"Warning: {warning}")
    else:
        return result


def _follow_working_dir(previous_path: str, new_path: str) -> None:
    """Moves msm's working directory along where it was in a moved project."""
    if previous_path == new_path:
        return
    working_dir = os.path.abspath(lib.core.get_working_dir())
    previous_path = os.path.abspath(previous_path)
    if working_dir != previous_path and not working_dir.startswith(previous_path + os.sep):
        return
    config_file = lib.core.ConfigFile()
    config_file.settings["workingDirectory"] = os.path.normpath(
        os.path.join(new_path, os.path.relpath(working_dir, previous_path))
    )
    config_file.store()
