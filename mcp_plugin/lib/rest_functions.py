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

"""MCP tools wrapping the MariaDB REST Service (``rest``) plugin.

The REST services themselves are managed with REST SQL (``CREATE REST
SERVICE ...``, ``SHOW REST SERVICES FORMAT=JSON``), which the shell's
built-in ``mrs`` module handles, so a client sends it through
``db.execute_sql`` like any other statement. What REST SQL cannot do is work
with the client's files, and that is what the ``rest_plugin`` functions
wrapped here are for: client SDK generation, dumping and loading services and
projects, uploading a directory as a content set, MRS script analysis and the
audit log export.

The tools run while the shell is in non-interactive mode, so the wrapped
plugin functions return their results instead of printing them. Path
arguments are authorized through
:func:`mcp_plugin.lib.general.require_allowed_path`, which may ask the user -
via MCP elicitation - to trust a path that is not yet allowed.

An agent is served the tools that write and load files. The readers of MRS
scripts and SDK sources, the version and the audit log export serve the
MariaDB VS Code extension's views and commands, so they are ``gui_only``.
"""

# cSpell:ignore mysqlsh MariaDB mcpserver

from typing import Optional

from mcp_plugin.lib import db_functions, general
from mcp_plugin.lib.tool_registrar import check_arguments, tool_error, tool_registrar

# What each kind of rest.dump_service needs, and what it takes besides: a REST
# SQL script of one service, or an MRS project of services and schemas.
_DUMP_KINDS = {
    "script": (("service_path", "file_path"), ("endpoints",)),
    "project": (("project_path", "services", "settings"), ("schemas", "zip")),
}
# The same for rest.load_service.
_LOAD_KINDS = {
    "script": (("file_path",), ("as_path",)),
    "project": (("project_path",), ()),
}


def register_rest_tools(server, function_groups=()) -> None:
    """Registers the MariaDB REST Service tools on the given server.

    The ones that work on a REST service need a database connection opened
    with db.connect, so they are only registered when the db function group
    is served as well. The others only a --gui server serves, so an agent's
    server without the db group has no rest tool.

    Args:
        server: The MCPServer instance to register the tools on.
        function_groups (list): All function groups being served.

    Returns:
        None
    """
    import anyio.to_thread
    from mcp.server.mcpserver import Context
    from rest_plugin import content_sets, dump, general as rest_general
    from rest_plugin import services as rest_services
    from rest_plugin.lib import content_sets as content_set_files
    from rest_plugin.lib import open_api_ui as open_api_ui_files

    tool = tool_registrar(server)

    def _kwargs(**pairs) -> dict:
        """Builds a kwargs dict, dropping keys whose value is None."""
        return {key: value for key, value in pairs.items() if value is not None}

    async def _on_session(ctx, connection_id, work):
        """Runs work(session) on the connection, on a worker thread.

        Everything work does blocks - waiting for the connection's lock, then
        the plugin's SQL - so it must not run on the thread driving the event
        loop, see msm.deploy_schema.
        """
        # Read here, while this is still the request's own context; the
        # worker thread has no request context to read it from.
        client = general.get_client_identity(ctx)

        def _run():
            with db_functions.use_session(connection_id, client) as session:
                return work(session)

        return await anyio.to_thread.run_sync(_run)

    @tool(name="rest.version", gui_only=True, read_only=True)
    def version() -> str:
        """Returns the version of the MariaDB REST Service plugin.

        Returns:
            The plugin version.
        """
        return rest_general.version()

    @tool(name="rest.get_sdk_base_classes", gui_only=True, read_only=True)
    def get_sdk_base_classes(
        sdk_language: str = "TypeScript",
        prepare_for_runtime: bool = False,
    ) -> str:
        """Returns the source of the client SDK base classes.

        Args:
            sdk_language: The SDK language, TypeScript or Python.
            prepare_for_runtime: Prepare the code to run in an editor at
                runtime rather than to be written to files.

        Returns:
            The source of the base classes.
        """
        return rest_services.get_sdk_base_classes(
            sdk_language=sdk_language, prepare_for_runtime=prepare_for_runtime
        )

    @tool(name="rest.get_sdk_options", gui_only=True, read_only=True)
    async def get_sdk_options(ctx: Context, directory: str) -> Optional[dict]:
        """Reads the SDK options stored with an exported client SDK.

        Args:
            directory: The directory holding the mrs.config.json file.

        Returns:
            The stored SDK options, or an empty dict if there are none.
        """
        await general.require_allowed_path(ctx, directory)
        return rest_services.get_stored_sdk_options(directory)

    @tool(name="rest.get_folder_mrs_script_language", gui_only=True, read_only=True)
    async def get_folder_mrs_script_language(
        ctx: Context,
        path: str,
        ignore_list: Optional[str] = None,
    ) -> Optional[str]:
        """Checks whether a directory holds MRS scripts.

        Args:
            path: The directory to check.
            ignore_list: Comma-separated file patterns to ignore.

        Returns:
            "TypeScript" if the directory holds MRS scripts, else None.
        """
        await general.require_allowed_path(ctx, path)
        return content_sets.get_folder_mrs_scripts_language(
            path, **_kwargs(ignore_list=ignore_list)
        )

    @tool(name="rest.get_folder_mrs_script_definitions", gui_only=True, read_only=True)
    async def get_folder_mrs_script_definitions(
        ctx: Context,
        path: str,
        ignore_list: Optional[str] = None,
        language: Optional[str] = None,
    ) -> Optional[dict]:
        """Returns the MRS script definitions of the files in a directory.

        Args:
            path: The directory to analyze.
            ignore_list: Comma-separated file patterns to ignore.
            language: The language the MRS scripts are written in. Detected
                from the files if not given.

        Returns:
            A dict with the script_modules, the interfaces they use and the
            errors found.
        """
        await general.require_allowed_path(ctx, path)
        return await anyio.to_thread.run_sync(
            lambda: content_sets.get_folder_mrs_script_definitions(
                path, **_kwargs(ignore_list=ignore_list, language=language)
            )
        )

    @tool(name="rest.get_file_mrs_script_definitions", gui_only=True, read_only=True)
    async def get_file_mrs_script_definitions(
        ctx: Context,
        path: str,
        language: str = "TypeScript",
    ) -> list:
        """Returns the MRS script modules defined in one file.

        Args:
            path: The file to analyze.
            language: The language the MRS scripts are written in, the only
                one supported being TypeScript.

        Returns:
            The script modules of the file, each with its class_name,
            properties and scripts.
        """
        await general.require_allowed_path(ctx, path)
        return content_sets.get_file_mrs_script_definitions(path, language=language)

    # Registered only together with the db group: these work on a REST
    # service and need a connection opened with db.connect, which they would
    # have no way to obtain otherwise.
    if general.FUNCTION_GROUP_DB not in function_groups:
        return

    @tool(name="rest.get_sdk_service_classes", gui_only=True, read_only=True)
    async def get_sdk_service_classes(
        ctx: Context,
        connection_id: str,
        service_id: Optional[str] = None,
        service_url: Optional[str] = None,
        sdk_language: str = "TypeScript",
        prepare_for_runtime: bool = False,
    ) -> str:
        """Returns the source of the client SDK classes of a REST service.

        Args:
            connection_id: The UUID returned by db.connect.
            service_id: The id of the REST service. Defaults to the current
                service, or the only one.
            service_url: The URL the REST service is reached at.
            sdk_language: The SDK language, TypeScript or Python.
            prepare_for_runtime: Prepare the code to run in an editor at
                runtime rather than to be written to files.

        Returns:
            The source of the service classes.
        """
        return await _on_session(
            ctx,
            connection_id,
            lambda session: rest_services.get_sdk_service_classes(
                session=session,
                sdk_language=sdk_language,
                prepare_for_runtime=prepare_for_runtime,
                **_kwargs(service_id=service_id, service_url=service_url),
            ),
        )

    @tool(name="rest.dump_sdk_service_files")
    async def dump_sdk_service_files(
        ctx: Context,
        connection_id: str,
        directory: str,
        options: Optional[dict] = None,
    ) -> bool:
        """Writes the client SDK files of a REST service to a directory.

        Args:
            connection_id: The UUID returned by db.connect.
            directory: The directory to write the SDK files to.
            options: How the SDK is generated: service_id or
                url_context_root (the service), sdk_language, service_url
                (required unless stored in the directory already),
                add_app_base_class, header, db_connection_uri.

        Returns:
            True on success.
        """
        await general.require_allowed_path(ctx, directory)
        return await _on_session(
            ctx,
            connection_id,
            lambda session: rest_services.dump_sdk_service_files(
                session=session, directory=directory, **_kwargs(options=options)
            ),
        )

    @tool(name="rest.get_runtime_management_code", gui_only=True, read_only=True)
    async def get_runtime_management_code(ctx: Context, connection_id: str) -> str:
        """Returns the TypeScript code that manages REST services at runtime.

        Args:
            connection_id: The UUID returned by db.connect.

        Returns:
            The TypeScript source.
        """
        return await _on_session(
            ctx,
            connection_id,
            lambda session: rest_services.get_runtime_management_code(session=session),
        )

    @tool(name="rest.dump_service")
    async def dump_service(
        ctx: Context,
        connection_id: str,
        kind: str = "script",
        service_path: Optional[str] = None,
        file_path: Optional[str] = None,
        endpoints: Optional[str] = None,
        project_path: Optional[str] = None,
        services: Optional[list] = None,
        settings: Optional[dict] = None,
        schemas: Optional[list] = None,
        zip: Optional[bool] = None,
        overwrite: bool = False,
    ) -> dict:
        """Writes a REST service to a REST SQL script, or REST services with their database schemas to an MRS project.

        Args:
            connection_id: The UUID returned by db.connect.
            kind: script (the default): the REST SQL script that recreates one
                service; needs service_path and file_path. project: a folder
                or zip file that rest.load_service sets up on another server;
                needs project_path, services and settings.
            service_path: script: the request path of the REST service.
            file_path: script: the file to write.
            endpoints: script: the endpoints to include: DATABASE (the
                default), DATABASE AND STATIC, DATABASE AND STATIC AND DYNAMIC
                or ALL. An empty string writes only the CREATE REST SERVICE
                statement.
            project_path: project: the directory to create the project in, or
                with zip the zip file to write.
            services: project: the services to include, each a dict with name
                (the request path) and the include_database_endpoints,
                include_static_endpoints and include_dynamic_endpoints flags.
            settings: project: its details: name, icon_path, description,
                publisher, version.
            schemas: project: the database schemas to include, each a dict
                with name and file_path (a schema script to copy).
            zip: project: write a zip file instead of a directory.
            overwrite: Overwrite what is there already.

        Returns:
            'message', saying what was written, and 'path', where.
        """
        check_arguments("kind", kind, _DUMP_KINDS, {
            "service_path": service_path, "file_path": file_path, "endpoints": endpoints,
            "project_path": project_path, "services": services, "settings": settings, "schemas": schemas,
            "zip": zip})
        if kind == "script":
            await general.require_allowed_path(ctx, file_path)
            await _on_session(
                ctx,
                connection_id,
                lambda session: rest_services.dump_service(
                    service_path,
                    file_path,
                    session=session,
                    overwrite=overwrite,
                    **_kwargs(endpoints=endpoints),
                ),
            )
            return {"message": f"Wrote the REST service {service_path} to {file_path}.", "path": file_path}

        await general.require_allowed_path(ctx, project_path)
        await general.require_allowed_path(ctx, settings.get("icon_path"))
        for schema in schemas or []:
            await general.require_allowed_path(ctx, schema.get("file_path"))
        await _on_session(
            ctx,
            connection_id,
            lambda session: rest_services.dump_service_as_project(
                session=session,
                destination=project_path,
                services=services,
                schemas=schemas or [],
                settings=settings,
                overwrite=overwrite,
                zip=bool(zip),
            ),
        )
        return {"message": f"Wrote the REST service project to {project_path}.", "path": project_path}

    @tool(name="rest.load_service")
    async def load_service(
        ctx: Context,
        connection_id: str,
        kind: str = "script",
        file_path: Optional[str] = None,
        as_path: Optional[str] = None,
        project_path: Optional[str] = None,
    ) -> dict:
        """Loads what rest.dump_service wrote: a REST service's script, or a project with its database schemas.

        Args:
            connection_id: The UUID returned by db.connect.
            kind: script (the default; needs file_path) or project (needs
                project_path).
            file_path: script: the REST SQL script.
            as_path: script: create the REST service under this request path
                instead of the one in the script.
            project_path: project: its directory or zip file. Its database
                schemas are loaded too, then its REST services, which must not
                exist yet.

        Returns:
            'message', saying what was loaded, and 'path', from where.
        """
        check_arguments("kind", kind, _LOAD_KINDS, {
            "file_path": file_path, "as_path": as_path, "project_path": project_path})
        path = file_path if kind == "script" else project_path
        await general.require_allowed_path(ctx, path)

        def load(session):
            if kind == "script":
                rest_services.load_service(path, session=session, **_kwargs(as_path=as_path))
            else:
                rest_services.load_service_project(session=session, source=path)

        await _on_session(ctx, connection_id, load)
        what = "REST service" if kind == "script" else "REST service project"
        return {"message": f"Loaded the {what} in {path}.", "path": path}

    @tool(name="rest.load_content_set")
    async def load_content_set(
        ctx: Context,
        connection_id: str,
        directory: Optional[str] = None,
        content_set_path: Optional[str] = None,
        service_path: Optional[str] = None,
        ignore_list: Optional[str] = None,
        load_scripts: Optional[bool] = None,
        replace: bool = False,
        open_api_ui: bool = False,
        requires_auth: Optional[bool] = None,
    ) -> Optional[dict]:
        """Uploads the files of a directory as a REST content set.

        Or, with open_api_ui, the REST service's OpenAPI UI: Swagger UI,
        downloaded from github.com and patched to show the service's OpenAPI
        catalog and sign in with the REST Daemon, served at the content
        set's path (default /openApiUi).

        Args:
            connection_id: The UUID returned by db.connect.
            directory: The directory holding the files. Leave empty with
                open_api_ui.
            content_set_path: The request path of the content set. Required
                unless open_api_ui is set.
            service_path: The request path of the REST service. Defaults to
                the current one.
            ignore_list: Comma-separated file patterns to ignore, relative
                to the directory. Defaults to "*node_modules/*, */.*".
            load_scripts: Register the MRS scripts of the files. By default
                they are registered if the directory holds any.
            replace: Replace the content set if it exists.
            open_api_ui: Upload the REST service's OpenAPI UI instead of a
                directory's files.
            requires_auth: Whether the content set and its files require
                authentication. By default they do, except the OpenAPI UI.

        Returns:
            A dict with the request paths of the uploaded files and a
            message.
        """
        # Checked as the plugin checks them, before anything is downloaded.
        try:
            content_set_files.check_load_options(
                directory, content_set_path, open_api_ui, ignore_list, load_scripts
            )
        except ValueError as error:
            raise tool_error(str(error)) from error
        if directory is not None:
            await general.require_allowed_path(ctx, directory)

        if open_api_ui:
            # Downloaded before the connection's lock is taken, so a slow
            # github.com holds up no other call on it; the plugin then reads
            # the files from where they are kept.
            await anyio.to_thread.run_sync(open_api_ui_files.download_assets)

        return await _on_session(
            ctx,
            connection_id,
            lambda session: content_sets.load_content_set(
                directory,
                content_set_path,
                session=session,
                replace=replace,
                open_api_ui=open_api_ui,
                **_kwargs(
                    service_path=service_path,
                    ignore_list=ignore_list,
                    load_scripts=load_scripts,
                    requires_auth=requires_auth,
                ),
            ),
        )

    @tool(name="rest.dump_audit_log", gui_only=True)
    async def dump_audit_log(
        ctx: Context,
        connection_id: str,
        file_path: str,
        audit_log_position_file: Optional[str] = None,
        audit_log_position: Optional[int] = None,
        starting_from_today: Optional[bool] = None,
        when_server_is_writeable: Optional[bool] = None,
    ) -> None:
        """Appends the new entries of the MRS audit log to a file.

        Args:
            connection_id: The UUID returned by db.connect.
            file_path: The file to write the audit log to.
            audit_log_position_file: The file keeping the export position.
                Defaults to mrs_audit_log_position.json next to file_path.
            audit_log_position: The position to export from; everything up
                to it counts as exported.
            starting_from_today: Only export entries from today on when no
                position is known. Defaults to true.
            when_server_is_writeable: Only export when the server is not
                read only. Defaults to false.

        Returns:
            None
        """
        await general.require_allowed_path(ctx, file_path)
        await general.require_allowed_path(ctx, audit_log_position_file)
        return await _on_session(
            ctx,
            connection_id,
            lambda session: dump.export_audit_log(
                file_path,
                session=session,
                **_kwargs(
                    audit_log_position_file=audit_log_position_file,
                    audit_log_position=audit_log_position,
                    starting_from_today=starting_from_today,
                    when_server_is_writeable=when_server_is_writeable,
                ),
            ),
        )
