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

"""MCP tools wrapping the MariaDB Schema Management (``msm``) plugin.

Each tool registered here wraps the corresponding function of the
``msm_plugin/management.py`` module and is exposed on the MCPServer built
in :mod:`mcp_plugin.lib.server`.

The tools run while the shell is in non-interactive mode, so the wrapped
``msm`` plugin functions return their results instead of prompting for input.
Path arguments are authorized through
:func:`mcp_plugin.lib.general.require_allowed_path`, which may ask the user - via
MCP elicitation - to trust a path that is not yet allowed.

The project list tools (``msm.get_project`` for its detail projects, and the
three that change the list) go to :mod:`msm_plugin.lib.projects` directly rather than through the
shell-facing wrappers: in multi-tenant mode every user has a list of their
own, selected by the ``owner`` those functions take, and the shell functions -
which serve the shell user's one list - have no business taking it. The owner
is the calling user's ``mcp_user_id`` there and None otherwise.

Every entry of the list says whether LLMs may work on the project
(``mcp_access``). Only the ``--gui`` server - the VS Code extension's - sets it
and sees the projects that say no; a server without ``--gui`` leaves them out
of msm.get_project's list and refuses every path in them (see
:func:`mcp_plugin.lib.general.require_project_access`), so an agent can neither
read such a project nor grant itself access. A project the extension adds
starts without access, one an agent adds with it.
"""

# cSpell:ignore mysqlsh MariaDB mcpserver

from typing import Literal, NotRequired, Optional, TypedDict, Union

from mcp_plugin.lib import db_functions, general, tasks
from mcp_plugin.lib.tool_registrar import (
    check_arguments,
    register_with_gui_argument,
    tool_error,
    tool_registrar,
)

class DeploymentVerification(TypedDict):
    """What msm.deploy_schema's verification found (msm_plugin's
    lib.management._verified_deployment)."""

    status: Literal["verified", "differs", "failed"]
    version: str
    objects: NotRequired[list[dict[str, str]]]
    uncertain: NotRequired[int]
    reason: NotRequired[str]


class DeploymentDriftCheck(TypedDict):
    """What msm.deploy_schema's drift check found where it let the upgrade
    run (msm_plugin's lib.drift_check.check_drift); drift refuses it."""

    status: Literal["clean"]
    version: str
    against: Literal["deployed", "release"]
    method: Literal["fingerprint", "comparison"]
    uncertain: NotRequired[int]


class DeploymentAnswer(TypedDict):
    """msm.deploy_schema's answer. A TypedDict, so every SDK the shells ship
    publishes it as the object itself: `result` stays the message, as when
    the tool returned a string."""

    result: str
    verification: NotRequired[DeploymentVerification]
    driftCheck: NotRequired[DeploymentDriftCheck]


# The tasks msm starts (msm.online_alter_table), and how many one client may
# have running at once: each holds two sessions.
TASK_TYPE_MSM = "msm"
MAX_RUNNING_MSM_TASKS = 4


# The arguments only a --gui server offers, by tool, with the lines that
# describe them (see tool_registrar.register_with_gui_argument). Whether LLMs
# may work on a project is the user's call, made in the VS Code extension: a
# server without --gui serves the agents the setting restricts.
_NEW_PROJECT_MCP_ACCESS = (
    "mcp_access",
    """            mcp_access: Whether LLMs may work on the project through an MCP
                server started without --gui. Defaults to False: the
                project stays the extension's until the user says otherwise.
""",
)
_GUI_ARGUMENTS = {
    "msm.create_project": _NEW_PROJECT_MCP_ACCESS,
    "msm.import_schema": (
        "mcp_access",
        """            mcp_access: live, workbench: whether LLMs may work on the new
                project through an MCP server started without --gui. Defaults
                to False: the project stays the extension's until the user
                says otherwise.
""",
    ),
    "msm.add_project": (
        "mcp_access",
        """            mcp_access: Whether LLMs may work on the project through an MCP
                server started without --gui. Left out, a listed project
                keeps its setting and a new one gets none.
""",
    ),
    "msm.update_project": (
        "mcp_access",
        """            mcp_access: Whether LLMs may work on the project through an MCP
                server started without --gui. Left out, it keeps its
                setting.
""",
    ),
}

# What each detail of msm.get_project needs, and what it takes besides.
_PROJECT_DETAILS = {
    "project": ((), ("schema_project_path",)),
    "projects": ((), ()),
    "section": (("file_path", "section_id"), ()),
}
# The same for each action of msm.run_release_action, of what not every action takes.
_RELEASE_ACTIONS = {
    "set_version": ((), ()),
    "prepare": (("next_version",), ("allow_to_stay_on_same_version", "overwrite_existing")),
    "generate_script": ((), ("overwrite_existing",)),
}
# The same for each source of msm.import_schema, and for the two a dry_run
# lists the objects of.
_NEW_PROJECT_ARGUMENTS = (
    "copyright_holder", "license", "overwrite_existing", "enforce_target_path", "copyrights",
    "year_of_creation", "mcp_access",
)
_IMPORT_SOURCES = {
    "live": (
        ("connection_id", "schema", "target_path"),
        ("objects", "folder", "caption", "color", *_NEW_PROJECT_ARGUMENTS),
    ),
    "reference": (("connection_id", "schema"), ("objects", "schema_project_path")),
    "workbench": (("model_path", "target_path"), ("schema", *_NEW_PROJECT_ARGUMENTS)),
}
_IMPORT_LISTINGS = {
    "live": (("connection_id", "schema"), ()),
    "reference": (("connection_id", "schema"), ()),
}


def _register_with_gui_argument(tool, name, function, **options) -> None:
    """Registers an msm tool with its argument only a --gui server offers;
    options go to the registrar (gui_only, starts_tasks)."""
    register_with_gui_argument(
        lambda **kwargs: tool(**options, **kwargs), name, function, *_GUI_ARGUMENTS[name]
    )


def register_msm_tools(server, function_groups=()) -> None:
    """Registers the MariaDB Schema Management tools on the given server.

    Every server gets the tools an agent needs to develop, release and
    deploy a schema project with SQL; those that serve the MariaDB VS Code
    extension's views (the project list's folders, captions and colors, the
    diagram pictures, settings forms, templates, online ALTER TABLE, the
    REST SDK dump) are registered gui_only (see
    tool_registrar.serves_gui_only_tools). Those
    that need a database connection opened with db.connect
    (msm.deploy_schema, msm.online_alter_table, msm.compare_schema) are only
    registered when the db function group is served as well - they would have
    no way to obtain a connection otherwise. msm.import_schema refuses its
    sources live and reference there.

    Args:
        server: The MCPServer instance to register the tools on.
        function_groups (list): All function groups being served.

    Returns:
        None
    """
    import os

    import anyio.to_thread
    from mcp.server.mcpserver import Context
    from msm_plugin import management as msm
    from msm_plugin import modeling as msm_modeling
    from msm_plugin.lib import lsp as msm_lsp
    from msm_plugin.lib import management as msm_management
    from msm_plugin.lib import projects as msm_projects

    tool = tool_registrar(server)
    db_served = general.FUNCTION_GROUP_DB in function_groups

    def _kwargs(**pairs) -> dict:
        """Builds a kwargs dict, dropping keys whose value is None."""
        return {key: value for key, value in pairs.items() if value is not None}

    async def _authorize_project(ctx, schema_project_path) -> str:
        """Authorizes the project a tool works on, and returns its path.

        A project left out is the server's working directory, checked like a
        path that was given: leaving it out is no way around a check. The
        tools hand on the path returned, never None, for which msm would take
        its own working directory - the one msm.cd stored, which may be a
        project nobody checked.
        """
        path = schema_project_path or os.getcwd()
        await general.require_allowed_path(ctx, path)
        return path

    async def _in_project(ctx, schema_project_path, function, *args, **kwargs):
        """Runs an msm function on an authorized project, off the event loop.

        Every file a SOURCE directive of the project names is read (or, for a
        breakout file, written) without asking the user, so msm checks each
        with the rule db.execute_sql_script's includes are, inside
        source.checked_includes().
        """
        path = await _authorize_project(ctx, schema_project_path)
        user = general.get_client_identity(ctx).user
        kwargs = _kwargs(schema_project_path=path, **kwargs)
        return await _with_checked_includes(user, function, *args, **kwargs)

    async def _with_checked_includes(user, function, *args, **kwargs):
        """Runs an msm function off the event loop, every include it reads
        or writes checked as db.execute_sql_script's are for the user."""
        from msm_plugin.lib import source

        def run():
            with source.checked_includes(lambda path: db_functions.allowed_include(path, user)):
                return function(*args, **kwargs)

        return await anyio.to_thread.run_sync(run)

    def _require_new_project_access(ctx, target_path, schema_name):
        """Checks the folder a new project gets, whether it is replaced
        (overwriting deletes it first) or made anew where a listed project's
        folder went missing: either way one kept from LLMs stays theirs, and
        adding it to the list must not open it."""
        general.require_project_access(
            ctx, msm_management.project_folder_path(target_path, schema_name)
        )

    async def _add_new_project(project_path, owner, mcp_access, *details):
        """Adds a new project to the owner's list. The extension's projects
        start as its own; an agent's have to be open to it, or it could not
        go on with what it made."""
        await anyio.to_thread.run_sync(
            lambda: msm_projects.add_project(
                project_path,
                *details,
                owner=owner,
                mcp_access=mcp_access if general.is_gui_mode() else True,
            )
        )

    def _lsp_path() -> Optional[str]:
        """The mariadb-lsp `mcp setup --lspPath` names; else msm looks for it
        as the sql tools do (next to the shell, on the PATH, ~/.local/bin)."""
        from mcp_plugin.lib import config

        return config.get_lsp_path() or None

    async def create_project(
        ctx: Context,
        schema_name: str,
        target_path: str,
        copyright_holder: Optional[str] = None,
        license: Optional[str] = None,
        overwrite_existing: bool = False,
        allow_special_chars: bool = False,
        enforce_target_path: bool = False,
        copyrights: Optional[list] = None,
        year_of_creation: Union[str, int, None] = None,
        folder: Optional[str] = None,
        caption: Optional[str] = None,
        color: Optional[str] = None,
        mcp_access: bool = False,
    ) -> Optional[str]:
        """Creates a new database schema project folder.

        Args:
            schema_name: The name of the database schema.
            target_path: The path the project folder should be created in.
            copyright_holder: The name of the copyright holder.
            license: The license to use for the project.
            overwrite_existing: Overwrite the project folder if it exists.
            allow_special_chars: Allow all characters in the schema name.
            enforce_target_path: Create the target_path if it does not exist.
            copyrights: The copyright notices of the project, for a project held
                by more than one copyright holder. Each entry takes a holder
                (written into the notice as given, a final period included),
                a yearOfCreation, an optional yearOfLastUpdate and a
                tracksUpdates flag marking the holders whose yearOfLastUpdate
                is moved to the current year when a change is applied in a
                later year. When given, it takes the place of copyright_holder.
            year_of_creation: The year of creation of the copyright, such as
                "2024" for a schema that existed before. Defaults to the
                current year; an entry of copyrights without one gets it.
            folder: The folder of the project list to file it in, such as
                "/Shop". Defaults to the top level.
            caption: The caption to show it with in the project list.
            color: The color to show it in (red, orange, yellow, green, blue
                or purple).
{gui_argument_doc}

        Returns:
            The path of the created project folder. The project is added to
            the project list (see msm.get_project).
        """
        await general.require_allowed_path(ctx, target_path)
        _require_new_project_access(ctx, target_path, schema_name)
        # Checked before the folder is made, which a bad one would outlive.
        msm_projects.normalize_details(folder, caption, color)
        # Read before anything else: the caller's list is where the project
        # goes, not the shell user's, which the wrapper would add it to.
        owner = general.get_client_identity(ctx).user
        project_path = msm.create_new_project_folder(
            schema_name=schema_name,
            target_path=target_path,
            copyright_holder=copyright_holder,
            add_to_project_list=False,
            **_kwargs(
                license=license,
                overwrite_existing=overwrite_existing,
                allow_special_chars=allow_special_chars,
                enforce_target_path=enforce_target_path,
                copyrights=copyrights,
                year_of_creation=year_of_creation,
            ),
        )
        await _add_new_project(project_path, owner, mcp_access, folder, caption, color)
        return project_path

    _register_with_gui_argument(tool, "msm.create_project", create_project)

    @tool(name="msm.get_project", read_only=True)
    async def get_project(
        ctx: Context,
        detail: str = "project",
        schema_project_path: Optional[str] = None,
        file_path: Optional[str] = None,
        section_id: Optional[str] = None,
    ) -> dict:
        """Reads a schema project's settings and versions, the project list, or one section of a project's SQL file.

        Args:
            detail: What to read.
                project (the default): the project's settings of
                msm.project.json (schemaName, copyrights, license, ...), and
                its versions as "major.minor.patch":
                currentDevelopmentVersion; lastReleasedVersion (null before
                the first release); releasedVersions and
                deploymentScriptVersions, oldest first; what keeps
                msm.deploy_schema from running: missingDeploymentScripts, the
                released versions without a deployment script (generate each
                with the action generate_script of msm.run_release_action),
                and unreleasedDeploymentScripts, deployment scripts of no
                release; schemaDevelopmentFilePath, the development script;
                and lspEditOps, what msm's mariadb-lsp answers to `edit --ops`
                (its edit ops, and column_moves where modify_column takes
                after or first), null without one.
                projects: the projects the user works with, so there is no
                need to search the disk, sorted by path. A project enters the
                list when msm.create_project or msm.import_schema makes it,
                or when the MariaDB VS Code extension adds it. Each with its
                project_path, the folder of the list it is filed in ("/" for
                the top level, "/Shop/Production" for a nested one), the
                caption and color to show it with ("" for none), mcp_access
                (whether LLMs may work on it through a server without --gui;
                such a server lists only those that may), the schema_name its
                settings file states (null where that cannot be read), exists
                (false for one whose folder was moved or deleted, which stays
                listed), development_version and last_released_version (null
                where there is none or it cannot be read).
                section: the SQL of an MSM section of a file, null where the
                file has no such section.
            schema_project_path: project: the path to the schema project.
                Defaults to the current working directory.
            file_path: section: the path of the SQL file.
            section_id: section: the id of the section, such as "140".

        Returns:
            An object holding the answer under the detail's name: project an
            object, projects a list, section a string.
        """
        check_arguments("detail", detail, _PROJECT_DETAILS, {
            "schema_project_path": schema_project_path, "file_path": file_path,
            "section_id": section_id})
        if detail == "projects":
            return {detail: _listed_projects(ctx)}
        if detail == "section":
            await general.require_allowed_path(ctx, file_path)
            return {detail: msm.get_sql_content_from_section(
                file_path=file_path, section_id=section_id)}

        path = await _authorize_project(ctx, schema_project_path)
        info = msm.get_project_information(schema_project_path=path)
        if info is not None:

            def edit_ops():
                binary = msm_lsp.find_lsp(_lsp_path())
                return msm_lsp.edit_ops_answer(binary) if binary else None

            # The binary msm.edit_schema runs, asked once (lsp._answer keeps the answer)
            info["lspEditOps"] = await anyio.to_thread.run_sync(edit_ops)
        return {detail: info}

    def _listed_projects(ctx) -> list:
        """The projects of the caller's list, with their development versions."""
        listed = msm_projects.list_projects(
            general.get_client_identity(ctx).user, mcp_access_only=not general.is_gui_mode()
        )
        for project in listed:
            project["development_version"] = _development_version(project)
        return listed

    def _development_version(project) -> Optional[str]:
        """Returns a listed project's development version, or None."""
        if not project["exists"]:
            return None
        try:
            return msm_management.get_schema_development_version(
                schema_project_path=project["project_path"]
            )
        except Exception:  # pylint: disable=broad-except
            # A broken project is still listed; its row shows no version.
            return None

    async def add_project(
        ctx: Context,
        schema_project_path: str,
        folder: Optional[str] = None,
        caption: Optional[str] = None,
        color: Optional[str] = None,
        mcp_access: Optional[bool] = None,
    ) -> dict:
        """Adds an existing schema project to the project list.

        Adding a project that is listed already changes the details given
        and keeps the others, so this is safe to call again.

        Args:
            schema_project_path: The path of the schema project folder, which
                has to hold a msm.project.json.
            folder: The folder of the list to file it in, such as "/Shop";
                "/" is the top level. Left out, a new entry goes to the top
                level and a listed one stays where it is.
            caption: The caption to show it with; "" removes it. Left out, a
                listed project keeps its caption.
            color: The color to show it in (red, orange, yellow, green, blue
                or purple); "" removes it. Left out, a listed project keeps
                its color.
{gui_argument_doc}

        Returns:
            The project as msm.get_project lists it.
        """
        await general.require_allowed_path(ctx, schema_project_path)
        gui = general.is_gui_mode()
        return msm_projects.add_project(
            schema_project_path,
            folder,
            caption,
            color,
            owner=general.get_client_identity(ctx).user,
            mcp_access=mcp_access if gui else None,
            default_mcp_access=not gui,
        )

    _register_with_gui_argument(tool, "msm.add_project", add_project, gui_only=True)

    async def update_project(
        ctx: Context,
        schema_project_path: str,
        folder: Optional[str] = None,
        caption: Optional[str] = None,
        color: Optional[str] = None,
        mcp_access: Optional[bool] = None,
    ) -> dict:
        """Changes how a listed schema project is filed and shown.

        Args:
            schema_project_path: The project, as msm.get_project lists it
                (its project_path). It does not have to exist on disk any
                more.
            folder: The folder of the list to move it to, such as
                "/Archive"; "/" is the top level. Left out, it stays where it
                is.
            caption: The caption to show it with; "" removes it. Left out,
                it keeps its caption.
            color: The color to show it in (red, orange, yellow, green, blue
                or purple); "" removes it. Left out, it keeps its color.
{gui_argument_doc}

        Returns:
            The project as msm.get_project lists it.
        """
        general.require_project_access(ctx, schema_project_path)
        return msm_projects.update_project(
            schema_project_path,
            folder,
            caption,
            color,
            owner=general.get_client_identity(ctx).user,
            mcp_access=mcp_access if general.is_gui_mode() else None,
        )

    _register_with_gui_argument(tool, "msm.update_project", update_project, gui_only=True)

    @tool(name="msm.remove_project", gui_only=True)
    async def remove_project(ctx: Context, schema_project_path: str) -> str:
        """Removes a schema project from the project list.

        Only the list changes: the project folder on disk is left as it is.

        Args:
            schema_project_path: The project, as msm.get_project lists it
                (its project_path).

        Returns:
            The project path as it was listed.
        """
        general.require_project_access(ctx, schema_project_path)
        return msm_projects.remove_project(schema_project_path, owner=general.get_client_identity(ctx).user)

    @tool(name="msm.run_release_action")
    async def run_release_action(
        ctx: Context,
        action: str,
        version: str,
        schema_project_path: Optional[str] = None,
        next_version: Optional[str] = None,
        allow_to_stay_on_same_version: Optional[bool] = None,
        overwrite_existing: Optional[bool] = None,
    ) -> dict:
        """Sets a schema project's development version, prepares a release, or generates its deployment script.

        Args:
            action: What to do.
                set_version: sets the development version to version.
                prepare: makes the development script the release version, with
                an update script from the release before it, and goes on at
                next_version. It first makes the schema snapshot of the
                diagrams again from the development script, and fails where it
                cannot. The update script's Section 280 gets a DROP ... IF
                EXISTS of every REST service, schema and object, and a REMOVE
                AUTH APP ... IF EXISTS of every auth app link, the previous
                release's Section 180 created and this one's no longer does.
                generate_script: generates the deployment script of the
                release version, which msm.deploy_schema runs. The update
                scripts' REST removals (Section 280) run before the version's
                Section 180; a drop of what the version defines again is
                commented out, so the endpoint keeps its id.
            version: The version the action is about (major.minor.patch).
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.
            next_version: prepare: the next development version, needed.
            allow_to_stay_on_same_version: prepare: allow a next_version that
                is not higher than version. Defaults to false.
            overwrite_existing: prepare, generate_script: overwrite existing
                files. Defaults to false.

        Returns:
            version, and files, the paths of the files the action wrote: for
            set_version the development script, for prepare the release's
            files, for generate_script the deployment script.
        """
        check_arguments("action", action, _RELEASE_ACTIONS, {
            "next_version": next_version,
            "allow_to_stay_on_same_version": allow_to_stay_on_same_version,
            "overwrite_existing": overwrite_existing})
        # In a later year each moves the copyright years along, which reads
        # the project's includes for the snapshot's hash
        if action == "set_version":
            await _in_project(ctx, schema_project_path, msm.set_development_version, version=version)
            files = [msm_management.get_schema_development_file_path(
                schema_project_path or os.getcwd())]
        elif action == "prepare":
            files = await _in_project(
                ctx, schema_project_path, msm.prepare_release,
                version=version,
                next_version=next_version,
                allow_to_stay_on_same_version=bool(allow_to_stay_on_same_version),
                overwrite_existing=bool(overwrite_existing),
                lsp_path=_lsp_path(),
            )
        else:
            files = [await _in_project(
                ctx, schema_project_path, msm.generate_deployment_script,
                version=version,
                overwrite_existing=bool(overwrite_existing),
                lsp_path=_lsp_path(),
            )]
        return {"version": version, "files": files}

    @tool(name="msm.get_schema_diagrams", read_only=True)
    async def get_schema_diagrams(
        ctx: Context,
        schema_project_path: Optional[str] = None,
        diagram: Optional[str] = None,
        all_rows: bool = False,
    ) -> Union[dict, list]:
        """Reads the schema diagrams of a database schema project.

        A project keeps its diagrams in MSM Section 160 of the development
        script, the `msm_metadata` VIEW, one row per EER diagram
        (format msm-diagram/1), and its schema snapshot (format
        msm-schema/1: the schema objects the CREATE statements define, as
        the MariaDB SQL language server outlines them) in
        development/schema_definition.json. The rows read here are the
        snapshot's first, then the diagrams'. The VIEW's own first row, the
        one a deployed server has, is the snapshot's catalog (format
        msm-catalog/1: the same objects without their positions, files and
        notes).

        Args:
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.
            diagram: Read this diagram, with the schema snapshot.
            all_rows: Read every row, the snapshot and all diagrams.

        Returns:
            Without diagram and all_rows, the summary: schema_definition, the
            snapshot's table count, whether it was made from the
            development script as it is now (current) and its source_hash
            (msm.edit_schema's base_hash), or null without one; diagrams,
            the name, figures, connections and hash of each.
            Otherwise the rows, each name, format and document, and a
            diagram's row its hash too. A diagram's hash is what
            msm.edit_schema_diagram's set and edit take as base_hash. The
            msm-schema/1 document holds the snapshot: tables (columns,
            indexes, foreign_keys with many, mandatory and
            referenced_mandatory, checks), views, routines, triggers, events
            and sequences as the language server's outline writes them, with
            their positions in files (0-based lines and UTF-16 characters;
            source n is files[n + 1]), and source_hash. An msm-diagram/1
            document holds layers, figures and connections. An ImageFigure's
            picture, a data URL, is left out: image_size says its length,
            and msm.edit_schema_diagram's set keeps the stored picture of a
            figure sent without one.
        """
        from msm_plugin.lib import diagrams as msm_diagrams

        if diagram is not None and all_rows:
            raise ValueError("Give diagram or all_rows, not both.")
        if diagram is None and not all_rows:
            return await _in_project(
                ctx, schema_project_path, msm_modeling.list_schema_diagrams
            )
        rows = await _in_project(
            ctx, schema_project_path, msm_modeling.get_schema_diagrams, **_kwargs(diagram=diagram)
        )
        return msm_diagrams.elide_row_images(rows)

    @tool(name="msm.get_schema_diagram_image", gui_only=True, read_only=True)
    async def get_schema_diagram_image(
        ctx: Context,
        diagram: str,
        figure_id: str,
        schema_project_path: Optional[str] = None,
    ) -> str:
        """Returns the picture of an ImageFigure of a schema project's diagram.

        msm.get_schema_diagrams leaves pictures out (image_size says their
        length); this returns one, for a client that draws the diagram.

        Args:
            diagram: The name of the diagram.
            figure_id: The id of the ImageFigure.
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.

        Returns:
            The picture, a data URL (up to 512 KB as msm imports them).
        """
        return await _in_project(
            ctx, schema_project_path, msm_modeling.get_schema_diagram_image, diagram, figure_id
        )

    @tool(name="msm.update_schema_definition", gui_only=True)
    async def update_schema_definition(
        ctx: Context, schema_project_path: Optional[str] = None, references_only: bool = False
    ) -> dict:
        """Makes the schema snapshot of a project's diagrams again.

        Use it after changing the CREATE statements of the development
        script. The snapshot is made by the MariaDB SQL language server's
        binary from the development script and the files its SOURCE
        directives include; a statement it cannot read fails the call.
        Diagrams lose the figures and connections of objects the schema no
        longer has. Preparing a release does this too.

        Args:
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.
            references_only: Only read again the snapshot's referenced
                schemas (schemaDependencies) that are not current, e.g.
                after a linked project's tables were edited (msm.list_diagrams
                says `current: false` for one); the project's own objects
                stay as the snapshot has them and its script is not read.
                Refused for a project without a snapshot.

        Returns:
            The counts of tables, views, routines, triggers, events and
            sequences, the diagrams that changed, the files written and
            warnings: a MySQL collation (utf8mb4_0900_ai_ci and the like)
            the schema, a table or a column uses, which MariaDB before
            11.4.5 refuses, with the MariaDB collation to use instead.
            With references_only: {files: the files written, none where
            every referenced schema was current, warnings: a referenced
            schema that could not be read, which keeps its objects}.
        """
        return await _in_project(
            ctx,
            schema_project_path,
            msm_modeling.update_schema_definition,
            **_kwargs(lsp_path=_lsp_path(), references_only=references_only or None),
        )

    @tool(name="msm.split_sections", gui_only=True)
    async def split_sections(
        ctx: Context,
        sections: Optional[list[str]] = None,
        schema_project_path: Optional[str] = None,
    ) -> dict:
        """Splits sections of a project's development script into files by object kind.

        Section 140 goes into development/sections/140-10_tables.sql,
        140-20_table_additions.sql and 140-30_inserts.sql, Section 150 into
        150-10_procedures_functions.sql, 150-20_views.sql,
        150-30_triggers.sql and 150-40_events.sql (routines first: a view
        cannot be created before a function it calls), and Section 170 into
        170_roles.sql; each section then includes its files by SOURCE
        directives. Statements keep the comments above them, and their order
        within a file. A section that includes a file already, has nothing to
        move, or has a statement that fits no file between two that move is
        left as it is and reported. Every section of the template the script
        lacks is added. A schema snapshot that matched the script before is
        made again.

        Args:
            sections: The sections to split, of "140", "150" and "170".
                Defaults to all three.
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.

        Returns:
            split (the files of each section split), skipped (the reason for
            each section left as it is), sections_added (the template
            sections that were missing), files (the files written),
            snapshot_updated (whether the schema snapshot was made again), and
            snapshot_error (why it could not be, where it could not).
        """
        return await _in_project(
            ctx,
            schema_project_path,
            msm.split_sections,
            **_kwargs(sections=sections, lsp_path=_lsp_path()),
        )

    @tool(name="msm.edit_schema")
    async def edit_schema(
        ctx: Context,
        edits: list,
        base_hash: str,
        schema_project_path: Optional[str] = None,
        schema: Optional[str] = None,
    ) -> dict:
        """Changes schema objects in the SQL of a schema project, by structured edits.

        The CREATE statements are the source of truth, so tables, columns,
        indexes, keys, views, routines, triggers, events and sequences are
        changed in the development script and the files it includes (by the
        MariaDB SQL language server's binary): new tables and sequences go
        into MSM Section 140, the others into Section 150, written so it can
        run again, next to the objects of their kind; msm decides where, so
        an edit gives no `at` or `form`. Diagrams follow renamed objects and the schema snapshot
        is made again. Once the project has a release, the statements that
        take a deployed schema along are kept for the next release's update
        script. Everything is written, or nothing. To add, replace or drop
        objects with SQL, use msm.set_schema_statements.

        With schema, a schema the project refers to as a stored reference
        (schemaDependencies; msm.import_schema), the edits change
        its tables, sequences and views in development/references/<schema>.sql
        instead and keep nothing for an update script; a table or column
        the project's own foreign keys point at is not renamed or dropped.
        A schema the project links ({schema, project}) is refused: change
        it in the linked project. A foreign key the edits add into another
        schema needs that schema in schemaDependencies; one in a stored
        reference stays between its own tables.

        Args:
            edits: The edits, applied in order (a later one uses the names
                an earlier one gave), each an object with its op and members.
                rename_table (table, new_name), rename_view (view,
                new_name), rename_column (table, column, new_name),
                rename_routine (routine, new_name, kind), add_table (table),
                drop_table (table), add_column (table, column, after or
                first), modify_column (table, column, new_column, and
                after or first to move the column), drop_column (table,
                column), set_table_options (table,
                options; null removes one), add_index (table, index),
                drop_index (table, and name, kind "primary" or columns),
                set_primary_key (table, columns), add_foreign_key (table,
                foreign_key), drop_foreign_key (table, and name or columns),
                add_view (view), replace_view (view), drop_view (view),
                add_routine (routine), replace_routine (routine),
                drop_routine (routine, kind), add_trigger (trigger),
                replace_trigger (trigger), rename_trigger (trigger,
                new_name), drop_trigger (trigger, table?), add_event
                (event), replace_event (event), rename_event (event,
                new_name), drop_event (event), add_sequence (sequence),
                rename_sequence (sequence, new_name), drop_sequence
                (sequence). kind is "procedure" or "function", needed when
                both kinds have the name. Objects are given as
                msm.get_schema_diagrams' snapshot has them; a member left out
                takes the snapshot's default, so modify_column needs the
                column's whole definition. A binary without an op or member
                refuses it.
            base_hash: The snapshot's source_hash the edits were made
                against: msm.get_schema_diagrams' summary has it as
                schema_definition.source_hash (and the snapshot row as its
                document's source_hash). Refused when the snapshot was made
                again since: read it again and redo the edits. With schema,
                the source_hash of that schema's entry in the snapshot's
                referenced_schemas.
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.
            schema: A schema the project refers to as a stored reference,
                whose objects the edits change. Defaults to the project's
                own.

        Returns:
            rows (the metadata VIEW afterwards, the new snapshot first, with
            the source_hash for the next call, each diagram with its hash;
            pictures left out as by msm.get_schema_diagrams), files written, migration (the
            statements kept for the next update script), migration_file and
            notes on what the edits could not change, for a person to check
            (still-referenced, no-migration, name-in-string, ...).
        """
        from msm_plugin.lib import diagrams as msm_diagrams

        result = await _in_project(
            ctx,
            schema_project_path,
            msm_modeling.edit_schema,
            edits,
            base_hash,
            **_kwargs(lsp_path=_lsp_path(), schema=schema),
        )
        result["rows"] = msm_diagrams.elide_row_images(msm_diagrams.with_hashes(result["rows"]))
        return result

    @tool(name="msm.get_object_templates", gui_only=True, read_only=True)
    def get_object_templates() -> dict:
        """Returns msm's templates of the objects to add with msm.set_schema_statements.

        Returns:
            {templates: {view, procedure, function, trigger, event, sequence:
            the plain CREATE statement, with string.Template placeholders},
            placeholders: {kind: the placeholders it takes: name and schema,
            and table for a trigger}}. msm adds what its sections need (the
            form that runs again, the DELIMITER) itself.
        """
        return msm_modeling.get_object_templates()

    @tool(name="msm.get_object_script_templates", gui_only=True, read_only=True)
    def get_object_script_templates() -> dict:
        """Returns msm's templates of the scripts msm.get_object_script fills.

        Scripts run on a server as they are (CREATE OR REPLACE, names
        schema-qualified, DELIMITER where a body needs one, statements that
        try the object out), not msm.get_object_templates' statements for a
        schema project.

        Returns:
            {templates: {kind: {language: the script}}, placeholders: {kind:
            the placeholders it takes}}. Kinds: view, procedure, function,
            trigger, event, sequence; language: SQL. A template is a
            string.Template ($$ is a $): ${schema}, ${name}, ${table} (a
            trigger), ${query} (a view), and the marks ${cursor} and
            ${cursor_end}, which expand to nothing.
        """
        return msm_modeling.get_object_script_templates()

    @tool(name="msm.get_object_script", gui_only=True, read_only=True)
    def get_object_script(
        object_type: Literal["view", "procedure", "function", "trigger", "event", "sequence"],
        schema_name: str,
        object_name: str,
        language: str = "SQL",
        table_name: Optional[str] = None,
        query: Optional[str] = None,
        template: Optional[str] = None,
    ) -> dict:
        """Returns the SQL script a new schema object on a server is started from.

        msm's template of the kind and language
        (msm.get_object_script_templates), or the one given, filled with the
        names, each between backticks, a backtick in it doubled; a name
        with a character MariaDB names cannot hold (an emoji) is refused.
        Needs no connection.

        Args:
            object_type: The kind of object.
            schema_name: The schema the object goes into.
            object_name: The name of the object.
            language: The language of the object's body: SQL, the only one
                so far (JavaScript is refused as not supported yet).
            table_name: The table of a trigger: needed for a trigger, refused
                for the other kinds.
            query: For a view only, the SELECT it is of; its trailing
                delimiter is left out. Defaults to SELECT 1.
            template: The template to fill in place of msm's: a
                string.Template taking the placeholders
                msm.get_object_script_templates lists for the kind. A
                placeholder the kind does not take, or a stray $, is refused.

        Returns:
            {sql, cursor: {line, column}, selection_end: {line, column}}:
            the cursor at the start of the sample body, selection_end at its
            end, so the first key typed replaces it. Lines and columns count
            from 0, a column in UTF-16 units, lines broken at \\r\\n, \\n or a
            lone \\r. With a query given, the cursor is after it and nothing
            is selected; a template without ${cursor} puts the cursor at its
            end.
        """
        return msm_modeling.get_object_script(
            object_type,
            schema_name,
            object_name,
            language,
            table_name=table_name,
            query=query,
            template=template,
            lsp_path=_lsp_path(),
        )

    # The MSM extensions this server lists and runs: all on the --gui server
    # (None), else those `mcp setup --msmExtensions` allows, read once when
    # the server starts, as the extension groups are. A server without --gui
    # offers the extension tools only where the user allowed one: every tool
    # counts against a client's limit, and installing a plugin alone gives
    # agents nothing new.
    if general.is_gui_mode():
        served = None
    else:
        from mcp_plugin.lib import config

        served = set(config.get_msm_extensions())
    extension_tool = tool if served != set() else (lambda **_: (lambda f: f))

    @extension_tool(name="msm.list_extensions", read_only=True)
    async def list_extensions(
        ctx: Context,
        schema_project_path: Optional[str] = None,
        target: Optional[str] = None,
    ) -> dict:
        """Lists the MSM extensions: functions of installed shell plugins
        that work on a schema project, e.g. one generating audit log triggers.

        Args:
            schema_project_path: The path to the schema project, for each
                extension's last run there. Defaults to the current working
                directory.
            target: Only the extensions offered for this target: project,
                schema, table, view, procedure, function, trigger, event,
                sequence or diagram.

        Returns:
            extensions: each one's id (`extension`, what msm.run_extension
            takes), caption, description, icon, targets, the `objects`
            (kinds) or `object` it works on, `diagram` ({} where it works
            on one), its `parameters` (name, type,
            required, default, description, caption, choices), its
            `last_run` in the project (objects/object/options) and `stale`
            (the schema changed since that run); problems: why functions
            are not offered.
        """
        from msm_plugin import extension_functions
        from msm_plugin.lib import extensions as msm_extensions

        if schema_project_path or msm_projects.is_project_folder(os.getcwd()):
            result = await _in_project(
                ctx, schema_project_path, extension_functions.list_extensions,
                **_kwargs(target=target),
            )
        else:
            # Outside a project there are no last runs to read
            result = await anyio.to_thread.run_sync(msm_extensions.list_extensions, None, target)
        if served is not None:
            result["extensions"] = [
                extension for extension in result["extensions"]
                if extension["extension"] in served
            ]
        return result

    @extension_tool(name="msm.run_extension")
    async def run_extension(
        ctx: Context,
        extension: str,
        schema_project_path: Optional[str] = None,
        objects: Optional[dict] = None,
        object: Optional[dict] = None,  # noqa: A002 - the extensions' own name
        options: Optional[dict] = None,
        diagram: Optional[dict] = None,
    ) -> dict:
        """Runs an MSM extension (see msm.list_extensions) on a schema project.

        The extension changes the project's files, e.g. writes a part of a
        section it generates, and its arguments are stored as its last run.

        Args:
            extension: The extension's id, e.g. msmCoreExt.generateAuditLogTriggers.
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.
            objects: For an extension working on a selection, the names by
                kind, e.g. {"tables": ["orders"]}; left out, its own default.
            object: For an extension working on one object, {kind, name,
                table?}.
            options: Its other parameters, by name.
            diagram: For an extension working on a diagram (target
                "diagram"), {name, figures: [ids of the figures selected]};
                the extension gets the objects those figures show too.

        Returns:
            extension, message, files (written), warnings, diagrams (the
            names of those it changed) and result (what the extension
            returned beyond them).
        """
        if served is not None and extension not in served:
            raise tool_error(
                f"The MSM extension {extension} is not allowed on this server: "
                "the user allows one with `mcp setup --msmExtensions`."
            )
        from msm_plugin import extension_functions
        from msm_plugin.lib import extensions as msm_extensions

        path = await _authorize_project(ctx, schema_project_path)
        # A folder an option names is read or written like any other path
        for parameter in msm_extensions.get_extension(extension).parameters:
            directory = (options or {}).get(parameter["name"])
            if parameter["input"] == "directory" and directory is not None:
                await general.require_allowed_path(
                    ctx, msm_extensions.directory_path(path, directory))
        return await _in_project(
            ctx, path, extension_functions.run_extension, extension,
            **_kwargs(objects=objects, object=object, options=options, diagram=diagram,
                      lsp_path=_lsp_path()),
        )

    @tool(name="msm.dump_rest_sdk", gui_only=True)
    async def dump_rest_sdk(
        ctx: Context,
        service: str,
        directory: str,
        options: Optional[dict] = None,
        schema_project_path: Optional[str] = None,
    ) -> dict:
        """Writes the REST client SDK of a REST service a schema project defines.

        The same files rest.dump_sdk_service_files writes for a service on a
        server, made from MSM Section 180 of the project, with no server:
        the REST statements are read with mariadb-lsp, the columns, keys and
        routines from the project's schema. The folder's mrs.config.json
        records the project (msmProject: {path, service}, path relative to
        the folder), so the SDK can be made again from it.

        Args:
            service: The service's path as Section 180 writes it (/svc,
                mike,anna@/svc).
            directory: The folder for the SDK files, made where it is
                missing.
            options: service_url, sdk_language (TypeScript or Python),
                add_app_base_class and header, as rest.dump_sdk_service_files
                takes them. Those not given are the ones stored in the
                folder, so {} makes the SDK again as it was.
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.

        Returns:
            {directory, files: the paths written, service, sdk_language,
            warnings: what the SDK may not have as a server would give it,
            and REST objects left out}.
        """
        await general.require_allowed_path(ctx, directory)
        return await _in_project(
            ctx,
            schema_project_path,
            msm_modeling.dump_rest_sdk,
            service,
            directory,
            **_kwargs(options=options, lsp_path=_lsp_path()),
        )

    @tool(name="msm.set_schema_statements")
    async def set_schema_statements(
        ctx: Context,
        statements: list[str],
        base_hash: Optional[str] = None,
        expect: Optional[list[Optional[dict]]] = None,
        renames: Optional[dict[str, dict[str, str]]] = None,
        dropped_columns: Optional[dict[str, list[str]]] = None,
        replaces: Optional[dict] = None,
        schema_project_path: Optional[str] = None,
    ) -> dict:
        """Puts SQL statements into a schema project: CREATE and DROP of schema objects and REST endpoints.

        Use this, not msm.set_section_sql_content, to add, change or drop a
        table, sequence, view, procedure, function, trigger or event, or a
        REST service, schema, view, procedure or function: pass plain SQL,
        one statement per item, and msm decides where each goes and in what
        form. All statements are one change: everything is written, or
        nothing, and the snapshot is made again once.

        - CREATE of a schema object, named without its schema: one the
          project lacks is added (a table or sequence in MSM Section 140, the
          others in Section 150, written to run again); a view, routine,
          trigger or event it has is replaced where it stands, an unchanged
          one left as it is. A table it has is changed to the definition
          given, complete as a CREATE TABLE (give its table options as the
          project has them: one left out is removed); once the project has a
          release, the ALTER TABLE a deployed server needs is kept for the
          next update script. A sequence the project has is refused.
        - DROP of a schema object (DROP TABLE t, u drops both): its
          statements go; once released, the DROP is kept for the update
          script. Refused for an object another one needs. With IF EXISTS,
          one the project lacks is skipped.
        - CREATE REST SERVICE, SCHEMA, VIEW, PROCEDURE or FUNCTION: written
          into MSM Section 180 as CREATE OR REPLACE (IF NOT EXISTS is
          refused); a schema names its service (ON SERVICE /svc), an object
          its service and schema (ON SERVICE /svc SCHEMA /schema). An item
          the section creates is replaced where it stands; a new one goes
          after the statements of its service or schema, a new schema
          before its objects.
        - DROP REST SERVICE, SCHEMA, VIEW, PROCEDURE or FUNCTION (FROM
          SERVICE /svc SCHEMA /schema): every statement of the item and of
          what is on it goes. No DROP is written: the next release's update
          script drops what the release no longer defines.

        - CREATE or DROP of a table, sequence or view qualified with a
          schema the project refers to as a stored reference (CREATE TABLE
          sakila.film ...): written into that reference's file,
          development/references/<schema>.sql, and nothing is kept for an
          update script. A schema the project links is refused (change it
          in the linked project), and so is one it does not refer to.

        A table of the project may have foreign keys into a schema the
        project refers to (REFERENCES sakila.film (film_id)): its table and
        columns are checked against that schema's objects. A key into a
        schema the project does not refer to is refused (add it to
        schemaDependencies first, or import it with
        msm.import_schema). A stored reference keeps foreign keys
        between its own tables only.

        Anything else (ALTER, RENAME, SELECT, DELIMITER lines) is refused,
        naming the statement. A column a table's new definition lacks is
        dropped, with its data on a deployed server: name a renamed column
        in renames, which keeps the data. Where a dropped and an added
        column are alike apart from the name, the call is refused unless
        renames names the rename or dropped_columns confirms the drop.

        Args:
            statements: The SQL statements, one per item, without DELIMITER
                lines; a trailing ; is optional.
            base_hash: The source_hash of the schema snapshot the caller
                knows: refused where the snapshot was made again since.
                Left out, the change is made against the project as it is.
            expect: One {kind, name, table?, schema?} or null per statement
                (kind: table, sequence, view, procedure, function, trigger
                or event; table for a trigger; schema for a stored
                reference's object, else the project's own): a CREATE of a
                schema object that creates another object is refused before
                anything is written. Only for CREATEs of schema objects.
            renames: {table: {old column: new column}}: the columns renamed
                in the new definitions of tables the project has.
            dropped_columns: {table: [column]}: the columns whose drop is
                meant where the call was refused as a possible rename.
            replaces: {kind: "object", service, schema, object}: the REST
                object the one CREATE of a REST object renames; its
                statements go, and the renamed one takes its place.
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.

        Returns:
            rows (the metadata VIEW afterwards, the schema snapshot first,
            with its source_hash), files (written), migration (the
            statements kept for the next release's update script),
            migration_file, notes (what could not be changed or should be
            checked), rest_notes (on the REST changes), removed (file and
            line of each REST statement a DROP removed), and statements: one
            entry per statement, in order, with its action (added, replaced,
            unchanged, dropped, or skipped for a DROP IF EXISTS of nothing):
            {kind, name, file, line, replaced, changed} for a CREATE of a
            schema object, {kind, names, skipped} for a DROP of schema
            objects (both with schema for a stored reference's), {kind, service, schema, object} for a REST item (with
            file, line and replaced for a CREATE).
        """
        from msm_plugin.lib import diagrams as msm_diagrams

        result = await _in_project(
            ctx,
            schema_project_path,
            msm_modeling.set_schema_statements,
            statements,
            base_hash,
            **_kwargs(expect=expect, renames=renames, dropped_columns=dropped_columns,
                      replaces=replaces, lsp_path=_lsp_path()),
        )
        result["rows"] = msm_diagrams.elide_row_images(result["rows"])
        return result

    @tool(name="msm.edit_schema_diagram")
    async def edit_schema_diagram(
        ctx: Context,
        action: Literal["create", "layout", "set", "edit", "rename", "remove"],
        diagram: Optional[str] = None,
        schema_project_path: Optional[str] = None,
        tables: Optional[list[str]] = None,
        views: Optional[list[str]] = None,
        routines: Optional[list[str]] = None,
        events: Optional[list[str]] = None,
        sequences: Optional[list[str]] = None,
        referenced: Optional[dict[str, list[str]]] = None,
        keep_placed: Optional[bool] = None,
        setup: Optional[dict] = None,
        document: Optional[dict] = None,
        edits: Optional[list[dict]] = None,
        base_hash: Optional[str] = None,
        new_name: Optional[str] = None,
    ) -> dict:
        """Creates, lays out, sets, edits, renames or removes a schema diagram of a project.

        action create adds a diagram of the schema's tables, laid out: a
        table a foreign key refers to goes above the tables referring to it,
        with few crossing connections, tables without foreign keys are packed
        in rows below, and every foreign key between two tables shown gets a
        connection. Views and sequences get a figure each, routines are
        listed on one routine group figure and events on one event group
        figure, placed below the tables, without connections. Tables,
        views and sequences of the schemas the project references
        (schemaDependencies) are shown only when named in referenced; a
        foreign key into one of them gets a connection, as do the keys
        between two of them.

        action layout adds tables, views, sequences, routines and events to
        a diagram and lays its figures out. With keep_placed (the default)
        only figures without a position are laid out - the objects added, or
        figures a set document leaves left and top out of - as a block below
        the others; with keep_placed false every table, view, sequence and
        group figure is laid out again. Figures on a layer, notes and images
        keep their place. Foreign keys between tables on the diagram that
        are not drawn get a connection.

        create and layout make the schema snapshot again first where the
        development script changed since it was made.

        action set adds a diagram, or replaces the one of its name, from an
        msm-diagram/1 document.

        action edit changes the stored diagram by edits, applied in order,
        all or nothing. Figures are named by the object they show (table,
        view or sequence name, schema.name for one of a referenced schema;
        a REST object by its restObject path), a
        note, image or group figure by its name, or any figure by its id;
        layers by name or id; a name more than one has is refused, naming
        their ids. Coordinates given and returned are page coordinates,
        also for figures on a layer (msm converts). A layer figures are put
        on grows to cover them and never shrinks; so does the page. Adding
        schema objects to a diagram is action layout's.

        set and edit take base_hash, the diagram's hash from
        msm.get_schema_diagrams or the last answer: refused, with "The
        diagram `<name>` changed since the version the change was made
        against", when the stored diagram has another. Left out, the
        change applies to the diagram as stored.

        action rename changes only the name: the
        figures, pictures and place among the diagrams stay; refused for a
        name another diagram has already (case-insensitively) and for
        `schema_definition`. action remove removes the diagram.

        Args:
            action: create, layout, set, rename or remove.
            diagram: The diagram's name; set takes it from the document.
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.
            tables: create: the tables to show, all of the schema's by
                default; layout: tables to add.
            views: create, layout: views to show or add.
            routines: create, layout: routines (procedures and functions) to
                list on the routine group figure, added where there is none.
            events: create, layout: events to list on the event group figure,
                likewise.
            sequences: create, layout: sequences to show or add.
            referenced: create, layout: tables, views and sequences of the
                referenced schemas to show or add, by schema, e.g.
                {"sakila": ["film", "language"]}; refused for a schema the
                project does not reference.
            keep_placed: layout: whether figures that have a position keep
                it (true by default).
            setup: create: the diagram's settings, what the set_diagram
                edit takes (pageSettings, pages, description, showIndexes,
                showForeignKeys, showSectionNames); 1 x 1 A4 portrait pages
                by default, more where the figures need them.
            document: set: the msm-diagram/1 document: format "msm-diagram/1",
                name, width, height, optional pageSettings, description and
                diagram options (as set_diagram takes them; set stores them
                as given, refusing wrong pageSettings), layers, figures and
                connections (each
                id, foreignKey, table - the table owning the foreign key -,
                startFigure, endFigure, visible). A figure has id, type, name,
                left, top, width, height, color and layer; a figure without
                left and top is placed by the layout action. By type:
                "TableFigure" has table (and triggersExpanded, for the
                card's section of the table's triggers), "ViewFigure" view,
                "SequenceFigure" sequence; these three take schema for an
                object of a referenced schema (left out: the project's own); "RoutineGroupFigure" routines
                (names), "EventGroupFigure" events (names), "NoteFigure" text,
                "ImageFigure" image (a data URL; left out, the figure keeps
                the picture stored under its id), "RestObjectFigure"
                restService, restSchema, restObject (the paths as Section
                180 writes them); it is never laid out, and is dropped once
                Section 180 no longer creates its object. Any card figure may
                have upright (true: the card stands on the page, covering
                width x depth of it, depth 20 by default, and height is how
                high it stands; false: it lies flat, covering width x height).
                Without it, a REST object figure stands and the others lie.
            edits: edit: the edits, each an object with its op:
                move_figures (figures, and dx and dy or left and top: the
                figures keep their arrangement, its top left corner goes
                there), resize_figure (figure, width and/or height; sets
                manualSizing), set_figure (figure and any of color, upright,
                depth, expanded, columnsExpanded, indicesExpanded,
                foreignKeysExpanded, triggersExpanded; name for a note,
                image or group figure, text for a note; a changed expanded
                or *Expanded flag sizes the figure's height again unless
                it has manualSizing), remove_figures
                (figures; their connections go too), add_note (text, left,
                top, width?, height?, color?), add_layer (name, color?,
                figures?, left?, top?, width?, height?: the rectangle all
                four or none, then the figures' bounding box plus a margin;
                refused with neither), set_layer (layer and any of name,
                color, left, top, width, height; its figures stay where
                they are on the page), move_layer (layer, dx, dy; its
                figures move with it), remove_layer (layer; its figures
                stay where they are on the page), put_on_layer (figures,
                layer; null takes them off any layer; they stay where they
                are on the page), set_connection (table, foreignKey and any
                of visible, caption, middleSegmentOffset, drawSplit; the
                foreign key needs a connection on the diagram; table is
                schema.table for a referenced schema's), set_diagram (any of
                showIndexes, showForeignKeys: whether table cards have that
                section at all, false by default; showSectionNames: whether
                table and view cards head their sections, true by default,
                without them a closed section is left out; a changed option
                sizes every figure's height again unless it has
                manualSizing; description, "" removing it; pageSettings
                {paper: A3, A4, A5, Letter, Legal or Tabloid, orientation:
                portrait or landscape, marginLeft, marginTop, marginRight,
                marginBottom in mm, scale in diagram units per mm}, A4
                portrait, margins 6.35/6.35/6.35/14.46 and scale 5 where left
                out, keeping the number of pages; pages {horizontal,
                vertical}: the number of pages, refused where the figures
                would not fit). The diagram's width and height are whole
                pages: the page grows a page at a time.
            base_hash: set, edit: the diagram's hash the change was made
                against.
            new_name: rename: the new name (surrounding whitespace is
                dropped).

        Returns:
            files, the files written (none where rename keeps the name),
            and but for remove hash, the diagram's hash afterwards; for
            create also name, figures and connections (counts); for layout
            also name, added (the objects added), placed (the figures laid
            out, by the tables, views, sequences and groups they show) and
            connections_added; for edit also changed, each {type: figure,
            layer, connection or diagram, id (a diagram's: its name),
            action: added, changed or removed},
            the ids of added notes and layers among them.
        """
        return await _in_project(
            ctx, schema_project_path, msm_modeling.edit_schema_diagram, action, diagram,
            **_kwargs(
                tables=tables, views=views, routines=routines, events=events,
                sequences=sequences, referenced=referenced, keep_placed=keep_placed,
                setup=setup, document=document,
                edits=edits, base_hash=base_hash, new_name=new_name,
            ),
            lsp_path=_lsp_path(),
        )

    @tool(name="msm.rename_schema", gui_only=True)
    async def rename_schema(
        ctx: Context,
        new_schema_name: Optional[str] = None,
        dry_run: bool = False,
        schema_project_path: Optional[str] = None,
    ) -> dict:
        """Renames the schema of a schema project that has no release yet.

        Everything that names the schema follows, all or nothing: schemaName
        and schemaFileName in msm.project.json, the development script's file
        names, the USE, CREATE SCHEMA, every schema qualifier and the banners
        in its SQL and the files it includes (found by the language server's
        parser), the pending update script, the README/CHANGELOG lines the
        template wrote, the schema snapshot of the diagrams and - where it
        still has msm's name for the old schema - the project folder, which
        the project lists follow. The other listed projects that link to this
        one follow too: their link, the SQL and diagrams that name the schema,
        their snapshot.

        Ask with dry_run first: it changes nothing and answers a refusal
        instead of raising it. Without new_schema_name it only checks what
        does not depend on the name.

        Args:
            new_schema_name: The new name. A name with substitution
                placeholders (/*<msm:name>*/) is written as is.
            dry_run: Work the rename out without changing anything.
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.

        Returns:
            {allowed, reason, message, project_path, previous_project_path,
            files, migration, warnings, dependents}. allowed is false only for a refused
            dry run, with reason released (the project has a release),
            invalid-name, same-name, folder-exists (the new folder exists),
            lsp-missing (no mariadb-lsp that renames schemas) or restricted
            (the project is closed to LLMs), and message, which tells the user
            why. project_path is the project's folder afterwards,
            previous_project_path the one before (the same where the folder
            keeps its name); files are those written (or that would be), at
            their new paths; migration is empty, as there is no release;
            warnings are what the user has to check by hand (names in strings,
            projects with a stored reference of the schema, linking projects
            this server may not change); dependents the linking projects
            changed (or that would be), each {project_path, files, warnings}.
        """
        from msm_plugin.lib import renaming as msm_renaming

        path = msm_projects.normalize_project_path(schema_project_path or os.getcwd())
        user = general.get_client_identity(ctx).user
        refusal = general.project_refusal(path, user)
        if refusal is not None and dry_run:
            return msm_renaming.refused(path, msm_renaming.REASON_RESTRICTED, refusal)
        general.require_project_access(ctx, path)
        await _authorize_project(ctx, path)
        if new_schema_name is not None:
            # The rename works in a copy next to the folder, and may move it
            await general.require_allowed_path(ctx, os.path.dirname(path))
        return await _with_checked_includes(
            user, msm_renaming.rename_schema, path, new_schema_name,
            dry_run=dry_run, lsp_path=_lsp_path(), owner=user,
            mcp_access_only=not general.is_gui_mode(),
        )

    @tool(name="msm.get_online_alter_defaults", gui_only=True, read_only=True)
    def get_online_alter_defaults() -> dict:
        """Returns the online ALTER TABLE options msm uses where nothing is set.

        The same as `defaults` of msm.get_online_alter_settings, without a
        project: for a live table's settings.

        Returns:
            {maxRebuildBytes, galeraMaxBytes, nboLock, maxLockedBytes, lockWait,
            maxRetries}.
        """
        return msm.get_online_alter_defaults()

    @tool(name="msm.get_online_alter_settings", gui_only=True, read_only=True)
    async def get_online_alter_settings(
        ctx: Context, table: Optional[str] = None, schema_project_path: Optional[str] = None
    ) -> dict:
        """Returns a project's online ALTER TABLE setting, and what it gives a table.

        Deployments run each ALTER TABLE of an update the least disruptive way
        the server accepts, within these limits: msm.project.json's
        `onlineAlter`, with general values and a `tables` entry per table.

        Args:
            table: A table to resolve the options of.
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.

        Returns:
            {defaults: the options where nothing is set, setting: the
            project's setting, normalized, table, enabled: whether it is on
            for the table, options: what the table gets (None where it is off
            or no table is given)}. The option keys: maxRebuildBytes,
            galeraMaxBytes, nboLock, maxLockedBytes, lockWait, maxRetries.
        """
        return await _in_project(
            ctx, schema_project_path, msm.get_online_alter_settings, **_kwargs(table=table)
        )

    @tool(name="msm.set_project_settings", gui_only=True)
    async def set_project_settings(
        ctx: Context,
        settings: dict,
        schema_project_path: Optional[str] = None,
        preview: bool = False,
    ) -> Union[list, dict]:
        """Changes settings of a schema project's msm.project.json.

        Only the keys given change; null removes an optional one (customLicense, onlineAlter,
        substitutions, maxInlineSectionSize, schemaDependencies, checkReferences, checkDrift), so it takes
        msm's default again. Each value replaces the stored one as a whole:
        read the settings with msm.get_project, change them, send
        the keys back. Everything is checked first; nothing is written when
        anything is refused. Changed copyright years, holders or a changed
        license are brought into the notices and license blocks of the
        development files (released files stay as released), and a schema
        snapshot that was current is kept current. A schema no longer in
        schemaDependencies loses its figures and their connections on the
        diagrams, and a stored reference that goes (or becomes a linked
        project) loses its file in development/references.

        Args:
            settings: The keys to change:
                copyrights: [{holder, yearOfCreation (YYYY), yearOfLastUpdate
                    (YYYY, optional), tracksUpdates (whether a change in a
                    later year moves yearOfLastUpdate along)}]. The
                    copyrightHolder and yearOfCreation keys of the older
                    single holder format are refused.
                license: BSD, GPL-2.0, MIT, None or CUSTOM.
                customLicense: The text of a CUSTOM license; it may use
                    ${copyright_notices}, ${copyright_holder} and ${year}.
                onlineAlter: The whole online ALTER TABLE setting: enabled,
                    maxRebuildBytes (largest table size for an online
                    rebuild, INPLACE or COPY; 0 = never, null = no limit),
                    galeraMaxBytes, nboLock (SHARED or EXCLUSIVE to allow a
                    Galera NBO), maxLockedBytes (largest table size for a
                    step that blocks writes), lockWait (seconds per attempt),
                    maxRetries, and tables: {table: the same keys but
                    tables}. msm.get_online_alter_settings gives the defaults.
                substitutions: {name: {default, pattern}} for /*<msm:name>*/.
                maxInlineSectionSize: The largest section body, in
                    characters, kept inline in the development script.
                schemaDependencies: The schemas this one's objects
                    reference, whose objects diagrams can show: a name (its
                    objects stored in development/references/<name>.sql)
                    or {schema, project} (another MSM project, its path
                    relative to this one, read from there).
                checkReferences: true makes msm.deploy_schema check the
                    referenced schemas' tables and columns before it runs
                    the scripts (its check_references, which overrides it).
                checkDrift: true makes msm.deploy_schema refuse an upgrade
                    of a schema that drifted from its release (its
                    check_drift, which overrides it).
                schemaName and schemaFileName cannot be changed, nor
                formatVersion, which msm writes.
            schema_project_path: The path to the schema project. Defaults to
                the current working directory.
            preview: Check the settings and write nothing; answer what
                removing referenced schemas would do instead.

        Returns:
            The files written or deleted; none where nothing changed. With
            preview: {removed_schemas: [{schema, origin (file or project),
            project (a linked one, as stored), file (the stored reference's
            file that is deleted, also when it becomes a linked project),
            diagrams: [{name, figures (their labels), connections (how
            many)}] (what each diagram loses), foreign_keys: [{table, name,
            references: {schema, table}}] and views: [{name}] (the project's
            own that use the schema)}], warnings}. A schema read from a new
            source (a stored reference becoming a linked project, a link to
            another folder) shown on diagrams gets a warning naming them:
            they follow the new source's objects, which the preview does
            not read.
        """
        return await _in_project(
            ctx, schema_project_path, msm.set_project_settings, settings,
            **_kwargs(lsp_path=_lsp_path(), preview=preview or None),
        )

    @tool(name="msm.set_section_sql_content")
    async def set_section_sql_content(
        ctx: Context, file_path: str, section_id: str, sql_content: str
    ) -> None:
        """Sets the SQL content of an MSM section of a file.

        The content is written as given: nothing follows from it. To add or
        change a table, view, routine, trigger, event or sequence, use
        msm.set_schema_statements, which once the project has a release
        also keeps the ALTER TABLE a deployed server needs; a table changed
        here in Section 140 gets none.

        Args:
            file_path: The path of the SQL file.
            section_id: The id of the section.
            sql_content: The SQL content to set.

        Returns:
            None
        """
        await general.require_allowed_path(ctx, file_path)
        # In a later year it moves the copyright years of the file's project
        # along, which reads the project's includes for the snapshot's hash
        return await _with_checked_includes(
            general.get_client_identity(ctx).user,
            msm.set_section_sql_content,
            file_path=file_path,
            section_id=section_id,
            sql_content=sql_content,
        )

    async def _list_schema_objects(ctx, connection_id, schema) -> dict:
        """The objects of a schema on a server an import can take."""
        from msm_plugin.lib import live_schema as msm_live_schema

        client = general.get_client_identity(ctx)

        def _list():
            with db_functions.use_session(connection_id, client) as session:
                try:
                    return msm_live_schema.list_schema_objects(session, schema, _lsp_path())
                except ValueError as error:
                    raise tool_error(str(error)) from error

        return await anyio.to_thread.run_sync(_list)

    async def _import_live_schema(
        ctx, connection_id, schema, target_path, objects, details, mcp_access, options
    ) -> dict:
        """Makes a project from a schema on a server, as a task. details is
        its folder, caption and color in the project list, options what every
        new project takes."""
        from msm_plugin.lib import modeling as msm_lib_modeling
        from msm_plugin.lib import source

        await general.require_allowed_path(ctx, target_path)
        _require_new_project_access(ctx, target_path, schema)
        msm_projects.normalize_details(*details)
        client = general.get_client_identity(ctx)
        owner = client.user
        lsp_path = _lsp_path()
        # Resolved before the task starts, so that a wrong connection
        # fails the call itself, as do the checks below.
        open_session = await anyio.to_thread.run_sync(
            db_functions.session_opener, connection_id, client
        )

        options = dict(options, objects=objects, lsp_path=lsp_path)

        def prepare():
            session = open_session()
            try:
                return msm_lib_modeling.prepare_live_import(
                    session, schema, target_path, **options
                )
            except ValueError as error:
                raise tool_error(str(error)) from error
            finally:
                session.close()

        # What refuses the import refuses this call, before the task starts
        prepared = await anyio.to_thread.run_sync(prepare)
        task = tasks.create(
            TASK_TYPE_MSM, "import_live_schema",
            f"Create an MSM project from the schema `{schema}`", client,
            MAX_RUNNING_MSM_TASKS,
            {"connection_id": connection_id, "schema": schema, "target_path": target_path},
        )

        def work(task):
            session = open_session()
            try:
                with source.checked_includes(
                    lambda path: db_functions.allowed_include(path, owner)
                ):
                    result = msm_lib_modeling.create_project_from_live_schema(
                        session, schema, target_path, task=task, prepared=prepared,
                        **options,
                    )
            finally:
                session.close()
            msm_projects.add_project(
                result["project_path"], *details, owner=owner,
                mcp_access=mcp_access if general.is_gui_mode() else True,
            )
            return result

        tasks.start(task, work)
        return {"task_id": task.id, "status": task.status}

    async def _import_schema_reference(
        ctx, connection_id, schema, objects, schema_project_path
    ) -> dict:
        """Stores another schema's objects in a project as a reference."""
        client = general.get_client_identity(ctx)
        lsp_path = _lsp_path()

        def _import(path):
            with db_functions.use_session(connection_id, client) as session:
                try:
                    return msm_modeling.import_schema_reference(
                        schema, session=session, schema_project_path=path,
                        **_kwargs(objects=objects, lsp_path=lsp_path),
                    )
                except ValueError as error:
                    raise tool_error(str(error)) from error

        path = await _authorize_project(ctx, schema_project_path)
        return await _with_checked_includes(client.user, _import, path)

    async def _import_workbench_model(
        ctx, model_path, target_path, schema, mcp_access, options
    ) -> dict:
        """Makes a project from a MySQL Workbench model; options is what every
        new project takes."""
        from msm_plugin.lib import modeling as msm_lib_modeling
        from msm_plugin.lib import workbench as msm_workbench

        await general.require_allowed_path(ctx, model_path)
        await general.require_allowed_path(ctx, target_path)
        # Read once, here: the schema's name decides the project folder.
        model = await anyio.to_thread.run_sync(msm_workbench.read_model, model_path)
        _require_new_project_access(ctx, target_path, model.schema(schema)["name"])
        owner = general.get_client_identity(ctx).user
        result = await _with_checked_includes(
            owner,
            msm_lib_modeling.create_project_from_workbench_model,
            model_path,
            target_path,
            schema=schema,
            lsp_path=_lsp_path(),
            model=model,
            **options,
        )
        await _add_new_project(result["project_path"], owner, mcp_access)
        return result

    async def import_schema(
        ctx: Context,
        source: str,
        schema: Optional[str] = None,
        connection_id: Optional[str] = None,
        model_path: Optional[str] = None,
        target_path: Optional[str] = None,
        schema_project_path: Optional[str] = None,
        objects: Optional[dict[str, list[str]]] = None,
        dry_run: bool = False,
        copyright_holder: Optional[str] = None,
        license: Optional[str] = None,
        overwrite_existing: Optional[bool] = None,
        enforce_target_path: Optional[bool] = None,
        copyrights: Optional[list] = None,
        year_of_creation: Union[str, int, None] = None,
        folder: Optional[str] = None,
        caption: Optional[str] = None,
        color: Optional[str] = None,
        mcp_access: Optional[bool] = None,
    ) -> dict:
        """Creates a schema project from a schema on a server or a MySQL Workbench model, or stores another schema in a project as a reference.

        Args:
            source: What to import.
                live: creates a project from a schema on a server, the reverse
                of a deployment. The development script gets the CREATE
                statements the server gives for the schema's objects: tables
                and sequences (MSM Section 140), views, routines, triggers and
                events (Section 150, written to be run again), in breakout
                files under development/sections/ where a section is large.
                DEFINER clauses, the schema's own name in qualified names and
                the tables' AUTO_INCREMENT counters are left out, so the
                project deploys anywhere under any name. The schema snapshot
                is then made from that SQL. Data, users, roles and grants are
                not imported, nor msm's own objects.
                reference: stores the tables, sequences and views of another
                schema on a server in an existing project whose tables refer
                to it (a foreign key REFERENCES sakila.film): their CREATE
                statements in development/references/<schema>.sql, read for
                the diagrams and the foreign keys, never released or deployed.
                Left out is what live leaves out, and foreign keys to tables
                the reference does not hold. The whole file is written again,
                so a second call refreshes it. The schema is added to the
                project's schemaDependencies where it is not there yet.
                Afterwards change the stored objects with
                msm.set_schema_statements (qualified with the schema) or
                msm.edit_schema (with schema).
                workbench: creates a project from a MySQL Workbench model
                (.mwb): tables, foreign keys and the model's rows as INSERTs
                (Section 140), views, routines, triggers and events (Section
                150), roles and their GRANTs (Section 170). User-defined types
                are replaced by their SQL definition. The schema snapshot is
                made from that SQL, and the model's EER diagrams are added.
                Scripts attached to the model are listed, not imported.
            schema: live, reference: the schema on the server, needed; a live
                project gets its name, a reference is not the project's own
                schema, nor one it links to another project. workbench: the
                schema of the model, needed when it has several.
            connection_id: live, reference: the UUID returned by db.connect,
                needed.
            model_path: workbench: the .mwb file, needed.
            target_path: live, workbench: the path the project folder should
                be created in, needed.
            schema_project_path: reference: the path to the schema project.
                Defaults to the current working directory.
            objects: The names of the objects to import by kind, as dry_run
                lists them; a kind left out imports none of it. live: {tables,
                views, procedures, functions, triggers, events, sequences},
                by default all objects. Without a triggers list, the selected
                tables bring their triggers; a listed trigger needs its table.
                A foreign key to a table of the schema that is not imported is
                left out, with a warning. reference: {tables, sequences,
                views}, by default the objects the reference holds already,
                and for a new one every table and sequence.
            dry_run: live, reference: imports nothing and lists the schema's
                objects instead. Takes connection_id and schema only.
            copyright_holder: live, workbench: the name of the copyright
                holder.
            license: live, workbench: the license to use for the project.
            overwrite_existing: live, workbench: overwrite the project folder
                if it exists. Defaults to false.
            enforce_target_path: live, workbench: create the target_path if it
                does not exist. Defaults to false.
            copyrights: live, workbench: the copyright notices of the project,
                instead of copyright_holder (see msm.create_project).
            year_of_creation: live, workbench: the year of creation of the
                copyright (see msm.create_project).
            folder: live: the folder of the project list to file it in, such
                as "/Shop". Defaults to the top level.
            caption: live: the caption to show it with in the project list.
            color: live: the color to show it in (red, orange, yellow, green,
                blue or purple).
{gui_argument_doc}

        Returns:
            live: {task_id, status}: the import runs as a task of type msm and
            kind import_live_schema, followed with task.get, stopped with
            task.cancel (a cancelled import leaves no project behind). Its
            stages: "Reading the objects" (a step per object), "Writing the
            project", "Making the schema snapshot". Its result: project_path,
            schema, the numbers of tables, sequences, views, routines,
            triggers and events, schema_version (the version msm deployed of
            the schema, or null), warnings on what was left out, and the files
            written. What refuses the import (the target path, an existing
            project folder, the license, the copyrights, the selection, a
            missing mariadb-lsp) refuses this call, before the task starts.
            reference: {schema, file, dependency_added, tables, sequences,
            views (the numbers stored), files (written), warnings?}.
            workbench: project_path, schema, the numbers of tables, views,
            routines, triggers, events, roles and inserted_rows, diagrams
            (names), scripts_not_imported, warnings and the files written.
            A new project is added to the project list (see msm.get_project).
            dry_run: {schema, tables: [{name, comment, triggers: [names]}],
            views: [{name, comment, reads}], procedures: [{name}], functions:
            [{name}], triggers: [{name, table}], events: [{name}], sequences:
            [{name}], project_folder_name: the folder a project of the schema
            gets (<schema>.msm.project), schema_version: the version msm
            deployed of the schema ("x.y.z") or null, left_out: msm's own
            objects (views and routines named msm_*), which are never
            imported}. Each list is sorted by name. A view's reads: [{kind,
            name}] of the listed tables, views, sequences and functions it
            reads, [] for none; null where its definition cannot be read or
            parsed, and for every view without a mariadb-lsp whose parser
            tells what views read. An import warns about a view that reads an
            object it does not import, from these same reads.
        """
        if dry_run and source == "workbench":
            raise tool_error("The source `workbench` has no dry_run: only live and reference do.")
        listing = dry_run and source in _IMPORT_LISTINGS
        check_arguments(
            "dry_run of the source" if listing else "source", source,
            _IMPORT_LISTINGS if listing else _IMPORT_SOURCES,
            {
                "connection_id": connection_id, "schema": schema, "model_path": model_path,
                "target_path": target_path, "schema_project_path": schema_project_path,
                "objects": objects, "copyright_holder": copyright_holder, "license": license,
                "overwrite_existing": overwrite_existing,
                "enforce_target_path": enforce_target_path, "copyrights": copyrights,
                "year_of_creation": year_of_creation, "folder": folder, "caption": caption,
                "color": color, "mcp_access": mcp_access,
            },
        )
        if source != "workbench" and not db_served:
            raise tool_error(
                f"The source `{source}` needs a connection, and this server does not serve "
                "the db function group that opens one."
            )
        if dry_run:
            return await _list_schema_objects(ctx, connection_id, schema)
        if source == "reference":
            return await _import_schema_reference(
                ctx, connection_id, schema, objects, schema_project_path
            )

        options = dict(
            copyright_holder=copyright_holder,
            license=license,
            overwrite_existing=bool(overwrite_existing),
            enforce_target_path=bool(enforce_target_path),
            copyrights=copyrights,
            year_of_creation=year_of_creation,
        )
        if source == "workbench":
            return await _import_workbench_model(
                ctx, model_path, target_path, schema, bool(mcp_access), options
            )
        return await _import_live_schema(
            ctx, connection_id, schema, target_path, objects, (folder, caption, color),
            bool(mcp_access), options,
        )

    # The source live starts a task: the task tools come with it
    _register_with_gui_argument(tool, "msm.import_schema", import_schema, starts_tasks=db_served)

    # Registered last, and only together with the db group: deploying needs a
    # connection opened with db.connect, so without that group the tool could
    # never obtain one and is left unadvertised rather than exposed as something
    # that cannot succeed.
    if db_served:

        @tool(name="msm.deploy_schema")
        async def deploy_schema(
            ctx: Context,
            connection_id: str,
            version: Optional[str] = None,
            schema_project_path: Optional[str] = None,
            backup_directory: Optional[str] = None,
            backup: bool = False,
            online_alter: Optional[dict] = None,
            check_references: Optional[bool] = None,
            verify: bool = True,
            check_drift: Optional[bool] = None,
        ) -> DeploymentAnswer:
            """Deploys a version of a database schema onto an open connection.

            Runs the deployment script of the given version, which has to have
            been generated with msm.run_release_action first. If the
            schema already exists it is updated to the requested version.

            Args:
                connection_id: The UUID returned by db.connect, identifying the
                    connection to deploy onto.
                version: The version to deploy. Defaults to the latest version a
                    deployment script exists for.
                schema_project_path: The path to the schema project. Defaults to
                    the current working directory.
                backup_directory: The directory to write the backup to. Only
                    used when backup is enabled.
                backup: Whether to dump an existing schema before updating it,
                    so it can be restored if the update fails. Defaults to
                    False.
                online_alter: This deployment's online ALTER TABLE setting,
                    over the project's `onlineAlter` in msm.project.json. An
                    update runs each ALTER TABLE the least disruptive way the
                    server accepts (INSTANT, then NOCOPY, INPLACE and COPY
                    with LOCK=NONE, then with a lock); keys: enabled (false
                    runs them as written), maxRebuildBytes (largest table for
                    INPLACE or COPY; 0 = never, null = no limit),
                    galeraMaxBytes, nboLock (SHARED or EXCLUSIVE to allow
                    Galera NBO), maxLockedBytes (largest table for
                    a step that blocks writes), lockWait (seconds per
                    attempt), maxRetries, tables ({<table>: {the same keys}}).
                check_references: Whether to check, before any script runs,
                    that the server has the other schemas' tables, views and
                    columns the version's foreign keys and views name (from
                    the release's catalog), refusing the deployment with
                    what is missing (and the linked project to deploy
                    first). The scripts run with foreign key checks off, so
                    without it a missing referenced table is only found
                    later. Defaults to the project's `checkReferences`
                    setting (msm.set_project_settings), false where unset.
                verify: Whether to compare the schema on the server with the
                    deployed release once the deployment succeeded, as
                    msm.compare_schema does, and add the result to the
                    message: verified, the objects that differ, or why it
                    could not be verified. Only a report, the deployment
                    stands whatever it finds; msm.compare_schema with the
                    release's version as `expected` lists the differences.
                    Where it verifies, a fingerprint of the deployment is
                    added to the schema's msm_metadata VIEW, which a later
                    drift check compares first. Defaults to true.
                check_drift: Whether to check, before an upgrade's scripts
                    run, that the schema on the server is still what the
                    release it is on deployed (nothing changed by hand
                    since) and that release's file what was deployed of it
                    (not changed afterwards), as msm.compare_schema compares
                    them. Drift refuses the upgrade, naming the objects; so
                    does a check that cannot run (it needs mariadb-lsp,
                    unless the deployment's fingerprint shows the schema
                    and the release file unchanged).
                    Texts the server keeps in its own form that stay
                    uncertain are only told. Not for a first deployment.
                    Defaults to the project's `checkDrift` setting
                    (msm.set_project_settings), false where unset.

            Returns:
                {result: a message describing what was deployed and what
                the verification found, verification: {status: verified,
                differs or failed, version: the release compared with,
                objects: [{kind, name}] that differ (kind as
                msm.compare_schema's diff names it, e.g. tables),
                uncertain: how many texts could not be told rewritten from
                changed, reason: why it failed}}. `verification` is left
                out where none ran (verify false, or nothing deployed).
                driftCheck: {status: clean, version: the release the server
                was on, against: deployed (its deployment's catalog) or
                release (the release file, for a schema deployed before
                msm wrote a catalog), method: fingerprint (the deployment
                fingerprint showed both unchanged) or comparison,
                uncertain}, where the check ran.
            """
            path = await _authorize_project(ctx, schema_project_path)
            await general.require_allowed_path(ctx, backup_directory)

            # Read here, while this is still the request's own context; the
            # worker thread below has no request context to read it from.
            client = general.get_client_identity(ctx)

            def _deploy():
                with db_functions.use_session(connection_id, client) as session:
                    return msm.deploy_schema(
                        session=session,
                        **_kwargs(
                            version=version,
                            schema_project_path=path,
                            backup_directory=backup_directory,
                            backup=backup,
                            online_alter=online_alter,
                            check_references=check_references,
                            check_drift=check_drift,
                            verify=verify,
                            lsp_path=_lsp_path(),
                            with_verification=True,
                        ),
                    )

            # On a worker thread, not here. This function is a coroutine, so its
            # body runs on the thread driving the event loop, and everything in
            # _deploy blocks: waiting for the connection's lock, and then running
            # a whole deployment script on it. Inline, that would stop the server
            # answering any client at all for as long as it took. The sync db
            # tools get this for free - the SDK already runs them on a worker
            # thread - and use_session now refuses to be entered anywhere else.
            return await anyio.to_thread.run_sync(_deploy)

        @tool(name="msm.online_alter_table", starts_tasks=True, gui_only=True)
        async def online_alter_table(
            ctx: Context,
            connection_id: str,
            schema: str,
            table: str,
            spec: str,
            options: Optional[dict] = None,
        ) -> dict:
            """Starts one ALTER TABLE, run online, as a background task.

            Tries ALGORITHM=INSTANT, then NOCOPY, INPLACE and COPY with
            LOCK=NONE, then a Galera NBO where allowed, then LOCK=SHARED and
            LOCK=EXCLUSIVE: each step either runs the change that way or is
            refused at once, without touching data. The task runs in sessions
            of its own; each step is a stage, with the server's progress;
            task.cancel stops the running statement. Its result: {method,
            applied, reason, table_size, galera, steps}; method NEEDS_EXTERNAL (applied false) means no
            allowed step could run it and nothing was changed.

            Args:
                connection_id: The UUID returned by db.connect.
                schema: The table's schema.
                table: The table.
                spec: Everything after ALTER TABLE <table>, e.g. "ADD COLUMN
                    `note` VARCHAR(100), ADD INDEX `ix_note` (`note`)", without
                    ALGORITHM or LOCK.
                options: The limits: maxRebuildBytes (largest table size for an
                    online rebuild, INPLACE or COPY; 0 = never, null = no
                    limit; default 10 GiB),
                    galeraMaxBytes, nboLock, maxLockedBytes (largest table size
                    for a step that blocks writes; default no limit), lockWait
                    (seconds per attempt, default 5), maxRetries (default 10).

            Returns:
                A dict with the task_id to follow and the task's status.
            """
            from msm_plugin.lib import online_alter

            try:
                limits = online_alter.Options.from_dict(options)
                spec = online_alter.check_spec(spec)
            except ValueError as error:
                raise tool_error(str(error)) from error
            client = general.get_client_identity(ctx)

            # Resolved before the task starts, so that a wrong connection
            # fails the call itself. Its sessions are opened as db.connect's
            # are: still configured, under the user's default role.
            # (On a worker thread: dropping an expired connection waits for it.)
            open_session = await anyio.to_thread.run_sync(
                db_functions.session_opener, connection_id, client
            )
            task = tasks.create(
                TASK_TYPE_MSM, "online_alter_table",
                f"ALTER TABLE `{schema}`.`{table}` online", client, MAX_RUNNING_MSM_TASKS,
                {"connection_id": connection_id, "schema": schema, "table": table},
            )

            def work(task):
                session = open_session()
                try:
                    # The second session reads the progress and stops the
                    # statement on a cancel
                    monitor = open_session()
                    try:
                        return online_alter.run_in_task(
                            task, session, monitor, schema, table, spec, limits
                        )
                    finally:
                        monitor.close()
                finally:
                    session.close()

            tasks.start(task, work)
            return {"task_id": task.id, "status": task.status}

        @tool(name="msm.compare_schema", read_only=True)
        async def compare_schema(
            ctx: Context,
            connection_id: Optional[str] = None,
            schema: Optional[str] = None,
            expected: Optional[str] = None,
            actual: Optional[str] = None,
            schema_project_path: Optional[str] = None,
            substitutions: Optional[dict] = None,
            objects: Optional[dict] = None,
            reference: Optional[str] = None,
        ) -> dict:
            """Compares two versions of a schema: its drift on a server, or
            what changed between two versions of its project.

            The sides are read as catalogs by mariadb-lsp: a server's schema
            from its SHOW CREATE output, a project's from its script. By
            default the schema on the server is compared with the catalog
            its deployment left: whether it was changed by hand. Compare it
            with a project to see how far the server is from it, or two
            versions of a project (the previous release and development, by
            default the pair to read) without any server. Nothing is
            written, on the server or in the project.

            Tables compare by their columns, indexes, foreign keys, checks
            and options; procedures, functions, triggers and events also by
            their bodies; sequences by their settings; views by ALGORITHM,
            SQL SECURITY and CHECK OPTION. What the server only spells
            differently is no difference: its type names, defaults, the
            names it gives unnamed keys and checks, the index it adds for a
            foreign key. msm's own objects (msm_*) are left out.

            Args:
                connection_id: The UUID returned by db.connect; needed where
                    a side is deployed, live or release.
                schema: The schema on the server; needed with connection_id.
                expected: What the schema should be. deployed (the default):
                    the catalog the deployment left in the schema's
                    msm_metadata view; refused for a schema msm did
                    not deploy or deployed before it wrote a catalog.
                    release: the released version the server says the schema
                    has. development: the project's development snapshot.
                    previous: the last release before the development
                    version. Or a release's version, "x.y.z".
                actual: What it is. live (the default): the schema on the
                    server. development, or a release's version "x.y.z".
                schema_project_path: The project, needed where a side is
                    not deployed or live. Defaults to the working directory.
                substitutions: Where a version of the project is compared
                    with live or deployed, the values the schema was
                    deployed with for the project's substitutions, as
                    msm.deploy_schema takes them. Defaults to their
                    defaults.
                objects: Only these objects, on both sides: {tables, views,
                    procedures, functions, triggers, events, sequences:
                    [name]}, each kind optional; the tables bring their
                    triggers without a triggers list. A name only one side
                    has is added or dropped (an object renamed: both
                    names), one neither has is left out. On the server only
                    these are read. Defaults to all.
                reference: One of the project's referenced schemas (a name
                    of its schemaDependencies), compared instead of its own
                    schema: its development state with the schema of that
                    name on the server, to see whether the reference still
                    matches the server. expected is then development (the
                    default) and actual live; schema defaults to the
                    reference's name, connection_id and the project are
                    needed, substitutions refused. A stored reference is
                    compared on the objects it holds only (tables, views,
                    sequences; the server's foreign keys between those
                    tables only, as msm.import_schema stores
                    them): a warning says to import it again where it
                    differs. A linked project is compared with all its
                    objects.

            Returns:
                {schema, expected, actual: the sides compared, a release by
                its version ("x.y.z"; previous and release resolved),
                version: the version msm deployed of the schema on the
                server or null, expected_version: the release compared with
                where expected is one, snapshot_current: whether the
                project's snapshot matches its development script (where a
                side is development; when false, run
                msm.update_schema_definition first), source_hash: the
                source_hash of the development side compared (the snapshot
                as it is; with reference the stored reference file's hash
                or the linked project's development hash), left out where
                no side is development, partial: true where
                objects was given (merge it into a full comparison by
                object), reference: {name, origin: file or project,
                project: the linked project's folder as stored} where
                reference was given, equal, diff, uncertain, warnings}.

                diff: {tables, views, procedures, functions, triggers,
                events, sequences: {added: [name], dropped: [name],
                changed: [...]}, equal}. added is what only the actual side
                has, dropped what it lacks. A changed table: {name,
                columns: {added, dropped, changed, reordered}, indexes,
                foreign_keys, checks: {added, dropped, changed}, options:
                [{member, expected, actual}]}, each part's changed a list of
                {name, member, expected, actual}, one per member that
                differs (a column's type, nullable, default, ...). A changed
                object of another kind: {name, changes: [{member, expected,
                actual}]}.

                uncertain: texts that are written differently and may still
                mean the same (the server keeps only its own form of a
                view's SELECT and of expressions; a project's may only have
                been reformatted): [{kind, name, part, item, member,
                expected, actual}] with member definition (a view),
                expression (a check), generated or default (a column) or
                partitioning (a table). They are not counted in equal: read
                expected and actual to judge them. Where mariadb-lsp keys
                what the texts mean (its canonical command), a pair that
                means the same is not listed and one that means something
                else is a change in diff; what it could not key stays here
                with its reason (syntax-error, unknown-function,
                unknown-table, unresolved-column, ambiguous-column,
                unsupported; no-key where it gave none) and a detail. A
                partitioning stays where the binary does not key PARTITION
                BY clauses.
            """
            from msm_plugin.lib import live_compare as msm_live_compare

            on_server, of_project = msm_live_compare.needs(expected, actual, reference)
            if on_server and not connection_id:
                raise tool_error(
                    "Comparing with deployed, live or release needs a `connection_id`."
                )
            if not of_project and schema_project_path is not None:
                raise tool_error(
                    "`schema_project_path` is only given where a side is development or a "
                    "release."
                )
            client = general.get_client_identity(ctx)
            lsp_path = _lsp_path()

            def _run(session, path):
                try:
                    return msm_live_compare.compare_schema(
                        session, schema, expected, actual, schema_project_path=path,
                        lsp_path=lsp_path,
                        substitutions=substitutions, objects=objects, reference=reference,
                    )
                except ValueError as error:
                    raise tool_error(str(error)) from error

            def _compare(path=None):
                if not on_server:
                    return _run(None, path)
                with db_functions.use_session(connection_id, client) as session:
                    return _run(session, path)

            if not of_project:
                return await anyio.to_thread.run_sync(_compare)
            path = await _authorize_project(ctx, schema_project_path)
            return await _with_checked_includes(client.user, _compare, path)
