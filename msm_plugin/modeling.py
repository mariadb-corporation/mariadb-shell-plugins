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

"""The MariaDB Shell Schema Management Plugin - Modeling"""

import json
import os

from mysqlsh.plugin_manager import plugin_function
from msm_plugin import lib


def _project(kwargs) -> str:
    return kwargs.get("schema_project_path") or lib.core.get_working_dir()


def _plain(value):
    """A value as Python's own: the shell's dictionaries as dicts and its
    arrays (any iterable but a string) as lists, at every level; anything
    else as it is, for the lib function to refuse."""
    if hasattr(value, "keys"):
        return {key: _plain(value[key]) for key in value.keys()}
    if hasattr(value, "__iter__") and not isinstance(value, (str, bytes)):
        return [_plain(member) for member in value]
    return value


def _warned(call, *args, **kwargs):
    """Runs a lib call, with what msm warns about on its way (a damaged
    schema snapshot file, one made again): a dict answer gets the warnings
    as `warnings`, an interactive shell prints them."""
    with lib.modeling.collected_warnings() as warnings:
        result = call(*args, **kwargs)
    if warnings:
        if isinstance(result, dict):
            given = result.setdefault("warnings", [])
            given.extend(warning for warning in warnings if warning not in given)
        if lib.core.get_interactive_default():
            for warning in warnings:
                print(f"WARNING: {warning}")
    return result


def _json_argument(value, kwargs: dict, name: str, what: str):
    """An argument given as itself or, on the command line, as a JSON file
    (the keyword argument <name>_file)."""
    file_path = kwargs.get(f"{name}_file")
    if file_path is None:
        return value
    if value:
        raise ValueError(f"Give the {what} as {name} or as {name}_file, not both.")
    try:
        with open(os.path.expanduser(file_path), "r", encoding="utf-8") as f:
            return json.load(f)
    except OSError as e:
        raise ValueError(f"The {what} file could not be read: {e}")
    except json.JSONDecodeError as e:
        raise ValueError(f"The {what} file `{file_path}` is not valid JSON: {e}")


@plugin_function("msm.listSchemaDiagrams", shell=True, cli=True, web=True)
def list_schema_diagrams(**kwargs) -> dict:
    """Lists the schema diagrams of a schema project

    The diagrams are kept in MSM Section 160 of the development script, the
    `msm_schema_diagrams` VIEW, one row per EER diagram after the catalog of
    the schema objects the CREATE statements define. The schema snapshot,
    those objects with where each is written, is the project's file
    development/schema_definition.json.

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project. Defaults to the working directory.

    Returns:
        schema_definition: the snapshot's table count and whether it matches the development
        script as it is now (None without a snapshot), and diagrams: their names, figure and
        connection counts.
    """
    result = _warned(lib.modeling.list_diagrams, _project(kwargs))
    if lib.core.get_interactive_default():
        schema = result["schema_definition"]
        if schema is None:
            print("The project has no schema snapshot yet, see msm.updateSchemaDefinition().")
        else:
            print(
                f"Schema snapshot: {schema['tables']} table(s), "
                + ("current" if schema["current"] else "OUT OF DATE")
            )
        for diagram in result["diagrams"]:
            print(f"  {diagram['name']}: {diagram['figures']} figure(s)")
    else:
        return result


@plugin_function("msm.get.schemaDiagrams", shell=True, cli=True, web=True)
def get_schema_diagrams(**kwargs) -> list:
    """Returns the rows of a schema project's diagrams VIEW

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        diagram (str): Only this diagram, with the schema snapshot. Defaults to all rows.

    Returns:
        The rows, each name, format (msm-schema/1 for the snapshot, msm-diagram/1 for a
        diagram) and the document.
    """
    return _warned(lib.modeling.get_diagram_rows, _project(kwargs), kwargs.get("diagram"))


@plugin_function("msm.get.schemaDiagramImage", shell=True, cli=True, web=True)
def get_schema_diagram_image(diagram: str, figure_id: str, **kwargs) -> str:
    """Returns the picture of an image figure of a schema diagram

    The MCP server's msm.get_schema_diagrams leaves pictures out; this returns one.

    Args:
        diagram (str): The name of the diagram.
        figure_id (str): The id of the ImageFigure.
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project. Defaults to the working directory.

    Returns:
        The picture, a data URL.
    """
    return lib.modeling.get_diagram_image(_project(kwargs), diagram, figure_id)


@plugin_function("msm.updateSchemaDefinition", shell=True, cli=True, web=True)
def update_schema_definition(**kwargs) -> dict:
    """Makes the schema snapshot of a project's diagrams again

    The snapshot is made from the CREATE statements of the development script, with the files
    its SOURCE directives include, by the MariaDB SQL language server's binary mariadb-lsp. It is
    written to development/schema_definition.json, its catalog (the objects without their
    positions) into the diagrams VIEW of MSM Section 160. Diagrams lose the figures and
    connections of objects the schema no longer has. msm.prepareRelease does this too.

    Args:
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.
        references_only (bool): Only read again the referenced schemas (schemaDependencies)
            that changed since, e.g. after a linked project was edited; the project's own
            objects stay as the snapshot has them. Refused for a project without a snapshot.

    Returns:
        The number of tables, views, routines, triggers, events and sequences, the diagrams that
        changed, the files written and warnings, e.g. about a MySQL collation MariaDB before
        11.4.5 refuses; with references_only the files written (none where every referenced
        schema was current) and warnings.
    """
    references_only = kwargs.get("references_only", False)
    if references_only:
        result = lib.modeling.update_references_only(_project(kwargs), kwargs.get("lsp_path"))
    else:
        result = lib.modeling.update_schema_definition(_project(kwargs), kwargs.get("lsp_path"))
    if not lib.core.get_interactive_default():
        return result
    if references_only:
        print(f"{len(result['files'])} file(s) written.")
    else:
        print(
            f"The schema snapshot holds {result['tables']} table(s), {result['views']} view(s), "
            f"{result['routines']} routine(s) and {result['triggers']} trigger(s)."
        )
        if result["changed_diagrams"]:
            print("Diagrams that lost objects: " + ", ".join(result["changed_diagrams"]))
    for warning in result["warnings"]:
        print(f"WARNING: {warning}")


@plugin_function("msm.set.schemaDiagram", shell=True, cli=True, web=True)
def set_schema_diagram(document: dict = None, **kwargs) -> list:
    """Adds a diagram to a schema project, or replaces the one of the same name

    On the command line give the document as a JSON file with --documentFile, or one option
    per member with each value as JSON, for example --format=msm-diagram/1 --name=Main
    --layers='[]' --figures='[...]' --connections='[]'.

    Args:
        document (dict): The diagram, an msm-diagram/1 document: format, name, layers, figures
            and connections.
        **kwargs: Additional options.

    Keyword Args:
        document_file (str): A JSON file holding the diagram, instead of document.
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        base_hash (str): The hash of the stored diagram the document was made from; refused
            when the stored diagram has another. Defaults to replacing whatever is stored.

    Returns:
        The files written.
    """
    document = _json_argument(document, kwargs, "document", "diagram")
    if document is None:
        raise ValueError("No diagram given: pass document or document_file.")
    return _warned(
        lib.modeling.set_diagram, _project(kwargs), _plain(document), kwargs.get("base_hash")
    )


@plugin_function("msm.editSchema", shell=True, cli=True, web=True)
def edit_schema(edits: list = None, base_hash: str = None, **kwargs) -> dict:
    """Changes schema objects in the SQL of a schema project

    Tables, columns, indexes, keys, views and routines are changed in the CREATE statements of
    the development script, and the files it includes, by the MariaDB SQL language server's
    binary mariadb-lsp; diagrams follow renamed objects, and the schema snapshot is made again.
    Once the project has a release, the statements that take a deployed schema along are kept
    in development/<schema>_update_next.sql, whose sections msm.prepareRelease moves into the
    next release's update script. Everything is written, or nothing.

    With schema, a schema the project refers to as a stored reference (see
    msm.importSchemaReference), the edits change its tables, sequences and views in
    development/references/<schema>.sql instead, and keep nothing for an update script. A
    table or column the project's own foreign keys point at is not renamed or dropped. A
    schema the project links is changed in the linked project. A foreign key the edits add
    into another schema needs that schema in schemaDependencies; one in a stored reference
    stays between its own tables.

    On the command line give the edits as a JSON file with --editsFile.

    Args:
        edits (list): The edits in order, each an object with its op: rename_table,
            rename_view, rename_column, rename_routine, add_table, drop_table, add_column,
            modify_column, drop_column, set_table_options, add_index, drop_index,
            set_primary_key, add_foreign_key, drop_foreign_key, add_view, drop_view,
            add_routine, drop_routine, with their members as the language server's
            docs/edit-format.md gives them (modify_column takes new_column, the whole column,
            and after or first to move it).
            An add op gives no at or form: msm puts a new object next to those of its kind.
        base_hash (str): The source_hash of the schema snapshot the edits were made against. They
            are refused when the project's snapshot was made again since. With schema, the
            source_hash of that schema's entry in the snapshot's referenced_schemas.
        **kwargs: Additional options.

    Keyword Args:
        edits_file (str): A JSON file holding the edits, instead of edits.
        schema (str): A schema the project refers to as a stored reference, whose objects the
            edits change. Defaults to the project's own schema.
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        rows (the diagrams VIEW afterwards), files written, migration (the statements kept for
        the next update script), migration_file and notes on what was not changed.
    """
    edits = _json_argument(edits, kwargs, "edits", "edits")
    if base_hash is None:
        raise ValueError("No base_hash given: the source_hash of the snapshot the edits are for.")
    return _warned(
        lib.editing.edit_schema, _project(kwargs), _plain(edits), base_hash, kwargs.get("lsp_path"),
        schema=kwargs.get("schema"),
    )


@plugin_function("msm.get.objectTemplates", shell=True, cli=True, web=True)
def get_object_templates() -> dict:
    """Returns msm's templates of the objects a client adds with msm.set.schemaStatements

    Returns:
        templates (view, procedure, function, trigger, event, sequence: the CREATE statement,
        with string.Template placeholders) and placeholders (for each kind, those it takes:
        ${name} and ${schema}, and ${table} for a trigger).
    """
    return lib.editing.get_object_templates()


@plugin_function("msm.get.objectScriptTemplates", shell=True, cli=True, web=True)
def get_object_script_templates() -> dict:
    """Returns msm's templates of the scripts msm.get.objectScript fills

    These scripts are run on a server as they are: CREATE OR REPLACE, the names schema-qualified,
    a DELIMITER where a body needs one, and statements that try the object out. They are not the
    templates of msm.get.objectTemplates, which are for a schema project's script.

    Returns:
        templates ({kind: {language: the script}}, kind one of view, procedure, function,
        trigger, event, sequence, language SQL) and placeholders (for each kind, those it takes:
        schema, name, table for a trigger, query for a view, and the marks cursor and
        cursor_end). A template is a string.Template: ${schema}, $$ for a $.
    """
    return lib.object_scripts.get_object_script_templates()


@plugin_function("msm.get.objectScript", shell=True, cli=True, web=True)
def get_object_script(
    object_type: str,
    schema_name: str,
    object_name: str,
    language: str = "SQL",
    **kwargs,
) -> dict:
    """Returns the SQL script a new view, routine, trigger, event or sequence is started from

    msm's template of the kind and language (msm.get.objectScriptTemplates), or the one given,
    filled with the names, each written between backticks with a backtick in it doubled. A name
    with a character MariaDB names cannot hold (outside the Basic Multilingual Plane, such as an
    emoji) is refused. Needs no connection.

    Args:
        object_type (str): view, procedure, function, trigger, event or sequence.
        schema_name (str): The schema the object goes into.
        object_name (str): The name of the object.
        language (str): The language of the object's body. SQL, the default, is the only one
            so far.
        **kwargs: Additional options

    Keyword Args:
        table_name (str): The table of a trigger: needed for a trigger, refused for the others.
        query (str): For a view only, the SELECT it is of; its trailing delimiter is left out.
            Defaults to SELECT 1. Read with the MariaDB SQL language server's binary mariadb-lsp.
        template (str): The template to fill in place of msm's: a string.Template taking the
            placeholders msm.get.objectScriptTemplates lists for the kind.
        lsp_path (str): The mariadb-lsp binary or its folder, for a query. By default it is
            looked for next to the shell, on the PATH and in ~/.local/bin.

    Returns:
        sql (the script), cursor ({line, column} where the cursor goes, at the start of the
        sample body) and selection_end ({line, column}, the end of the sample body, so the
        first key typed replaces it). Lines and columns count from 0, a column in UTF-16 units;
        lines break at \\r\\n, \\n or a lone \\r. With a query given, the cursor is after it and
        nothing is selected; a template without ${cursor} puts the cursor at its end.
    """
    return lib.object_scripts.get_object_script(
        object_type,
        schema_name,
        object_name,
        language,
        table_name=kwargs.get("table_name"),
        query=kwargs.get("query"),
        template=kwargs.get("template"),
        lsp_path=kwargs.get("lsp_path"),
    )


@plugin_function("msm.set.schemaStatements", shell=True, cli=True, web=True)
def set_schema_statements(statements: list = None, base_hash: str = None, **kwargs) -> dict:
    """Puts SQL statements of schema objects and REST items into a schema project

    Each statement is one CREATE or DROP of a table, sequence, view, procedure, function,
    trigger or event, named without its schema, or one CREATE or DROP of a REST service,
    schema, view, procedure or function. The MariaDB SQL language server's binary mariadb-lsp
    says which each one is, and msm decides where it goes and in what form.

    An object the project lacks is added (a table or sequence in MSM Section 140, the others in
    Section 150, written to be run again). A view, routine, trigger or event the project has is
    replaced where it stands; one whose definition is unchanged is left as it is. A table the
    project has is changed to the definition given: its columns, keys, checks and options are
    changed where the script defines them, and once the project has a release, the ALTER TABLE
    a deployed server needs is kept for the next update script. A sequence the project has is
    refused. A DROP removes the object's statements (DROP TABLE t, u both; with IF EXISTS, one
    the project lacks is left out); once released, the DROP is kept for the update script.

    A CREATE or DROP of a table, sequence or view qualified with a schema the project refers to
    as a stored reference (CREATE TABLE sakila.film ...) goes into that reference's file,
    development/references/<schema>.sql, and keeps nothing for an update script. A schema the
    project links is changed in the linked project. A foreign key of the project's own table
    into a schema the project refers to (REFERENCES sakila.film) is checked against that
    schema's tables; one into a schema it does not refer to is refused.

    REST statements go into MSM Section 180: a REST schema names its service (ON SERVICE
    /svc), an object its service and schema (ON SERVICE /svc SCHEMA /schema, FROM for a DROP).
    A CREATE is written as CREATE OR REPLACE and replaces an item the section has where it
    stands; a DROP removes every statement of the item and of what is on it.

    All statements are one change: everything is written, or nothing, and the schema snapshot
    is made again once.

    A column a table's new definition lacks is dropped, with its data on a deployed server: a
    rename has to be given in renames. Where a dropped and an added column are alike apart
    from the name, the edit is refused unless renames names the rename or dropped_columns
    confirms the drop.

    On the command line give the statements as a JSON file with --statementsFile.

    Args:
        statements (list): The statements, one SQL string each.
        base_hash (str): The source_hash of the schema snapshot the caller knows, as for
            msm.editSchema. Left out, the change is made against the project as it is, its
            snapshot made again first where it no longer matches the script.
        **kwargs: Additional options.

    Keyword Args:
        statements_file (str): A JSON file holding the statements, instead of statements.
        expect (list): One {kind, name, table, schema} or null per statement. A CREATE of a
            schema object that creates another object (a trigger on another table, an object of
            another schema than schema, by default the project's) is refused before anything is
            written.
        renames (dict): {table: {old column: new column}}: the columns renamed in the new
            definitions of tables the project has.
        dropped_columns (dict): {table: [column]}: the columns whose drop is meant where a
            dropped and an added column look like a rename.
        replaces (dict): {kind: "object", service, schema, object}: the REST object the one
            CREATE of a REST object renames. Its statements go, and the renamed one takes its
            place.
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        What msm.editSchema returns (rows, files, migration, migration_file, notes), rest_notes
        (notes on the REST changes), removed (the file and line of each REST statement a DROP
        removed) and statements: for each one, in order, its action (added, replaced,
        unchanged, dropped, or skipped for a DROP IF EXISTS of nothing) and what it is about:
        kind and name, file, line (1-based), replaced and changed for a CREATE of a schema
        object; kind, names and skipped for a DROP of schema objects (both with schema for a
        stored reference's); kind, service, schema,
        object (and file, line, replaced for a CREATE) for a REST item.
    """
    statements = _json_argument(statements, kwargs, "statements", "statements")
    return _warned(
        lib.statement_changes.apply_statements, _project(kwargs), _plain(statements), base_hash, expect=_plain(kwargs.get("expect")),
        renames=_plain(kwargs.get("renames")),
        dropped_columns=_plain(kwargs.get("dropped_columns")),
        replaces=_plain(kwargs.get("replaces")), lsp_path=kwargs.get("lsp_path"),
    )


@plugin_function("msm.dumpRestSdk", shell=True, cli=True, web=True)
def dump_rest_sdk(service: str, directory: str, **kwargs) -> dict:
    """Writes the REST client SDK of a REST service a schema project defines

    The same files rest.dumpSdkServiceFiles writes for a service on a server, made from MSM
    Section 180 of the project without a server: what the REST statements define is read
    with the MariaDB SQL language server's binary mariadb-lsp, the columns, keys and
    routines from the project's schema. The folder's mrs.config.json records the project
    (msmProject), so the SDK can be made again from it.

    Args:
        service (str): The service's path as Section 180 writes it, e.g. /svc or
            mike,anna@/svc.
        directory (str): The folder for the SDK files, made where it is missing.
        **kwargs: Additional options.

    Keyword Args:
        options (dict): service_url, sdk_language (TypeScript or Python), add_app_base_class
            and header, as rest.dumpSdkServiceFiles takes them. Those not given are the ones
            stored in the folder, so none makes the SDK again as it was.
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        directory, files (the paths written), service, sdk_language and warnings: what the
        SDK may not have as a server would give it, and REST objects left out.
    """
    return lib.rest_sdk.dump_rest_sdk(
        _project(kwargs), service, directory,
        options=kwargs.get("options"), lsp_path=kwargs.get("lsp_path"),
    )


@plugin_function("msm.removeSchemaDiagram", shell=True, cli=True, web=True)
def remove_schema_diagram(name: str, **kwargs) -> list:
    """Removes a diagram from a schema project

    Args:
        name (str): The name of the diagram.
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project. Defaults to the working directory.

    Returns:
        The files written.
    """
    return _warned(lib.modeling.remove_diagram, _project(kwargs), name)


@plugin_function("msm.renameSchemaDiagram", shell=True, cli=True, web=True)
def rename_schema_diagram(name: str, new_name: str, **kwargs) -> list:
    """Renames a diagram of a schema project

    Only the name changes; the diagram's figures, pictures and place among the diagrams stay.
    The new name may not be one another diagram of the project has, in any case.

    Args:
        name (str): The name of the diagram.
        new_name (str): Its new name.
        **kwargs: Additional options.

    Keyword Args:
        schema_project_path (str): The path to the schema project. Defaults to the working directory.

    Returns:
        The files written.
    """
    return _warned(lib.modeling.rename_diagram, _project(kwargs), name, new_name)


@plugin_function("msm.createSchemaDiagram", shell=True, cli=True, web=True)
def create_schema_diagram(name: str, **kwargs) -> dict:
    """Adds a diagram of the schema's tables to a schema project, laid out

    The tables are laid out in layers: a table referred to by a foreign key goes above the
    tables referring to it, with as few crossing connections as the layout finds, and tables
    without foreign keys are packed in rows below. Every foreign key between two tables shown
    gets a connection. Views and sequences get a figure each, routines are listed on one
    routine group figure and events on one event group figure, placed below the tables; none
    of them gets connections. Objects of the schemas the project references are shown only
    when named in referenced; a foreign key into one of them gets a connection too. The schema snapshot is made
    again first where the development script changed since it was made, which needs the
    mariadb-lsp binary.

    On the command line give the lists as JSON, for example --tables='["customer","orders"]'.

    Args:
        name (str): The name of the new diagram.
        **kwargs: Additional options.

    Keyword Args:
        tables (list): The tables to show. Defaults to all tables of the schema.
        views (list): Views to show as well. Defaults to none.
        routines (list): Routines (procedures and functions) to list on a routine group figure.
            Defaults to none.
        events (list): Events to list on an event group figure. Defaults to none.
        sequences (list): Sequences to show. Defaults to none.
        referenced (dict): Tables, views and sequences of the schemas the project references
            (schemaDependencies in msm.project.json) to show, by schema, for example
            {"sakila": ["film", "language"]}. Defaults to none.
        setup (dict): The diagram's settings: pageSettings (paper A3, A4, A5, Letter, Legal or
            Tabloid, orientation portrait or landscape, marginLeft, marginTop, marginRight and
            marginBottom in mm, scale in diagram units per mm; A4 portrait by default), pages
            ({"horizontal": n, "vertical": m}, 1 x 1 by default, more where the figures need
            them), description, and showIndexes, showForeignKeys and showSectionNames.
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        The diagram's name, its number of figures and connections, and the files written.
    """
    result = _warned(
        lib.modeling.create_diagram,
        _project(kwargs),
        name,
        kwargs.get("tables"),
        kwargs.get("lsp_path"),
        views=kwargs.get("views"),
        routines=kwargs.get("routines"),
        events=kwargs.get("events"),
        sequences=kwargs.get("sequences"),
        referenced=_plain(kwargs.get("referenced")),
        setup=_plain(kwargs.get("setup")),
    )
    if lib.core.get_interactive_default():
        print(
            f"The diagram `{name}` shows {result['figures']} figure(s) with "
            f"{result['connections']} connection(s)."
        )
    else:
        return result


@plugin_function("msm.layoutSchemaDiagram", shell=True, cli=True, web=True)
def layout_schema_diagram(name: str, **kwargs) -> dict:
    """Adds tables, views, sequences, routines and events to a diagram of a schema project and lays its figures out

    By default only the figures without a position (the objects just added, or figures a
    document given to msm.set.schemaDiagram leaves left and top out of) are laid out, as a block
    below the others; with keep_placed set to false every table, view, sequence and group
    figure is laid out again. Figures on a layer, notes and images keep their place. Foreign keys
    between tables on the diagram that are not drawn get a connection. The schema snapshot is
    made again first where the development script changed since it was made, which needs the
    mariadb-lsp binary.

    On the command line give the lists as JSON, for example --tables='["invoice"]'.

    Args:
        name (str): The name of the diagram.
        **kwargs: Additional options.

    Keyword Args:
        tables (list): Tables to add to the diagram. Defaults to none.
        views (list): Views to add. Defaults to none.
        routines (list): Routines to list on the diagram's routine group figure, which is added
            where the diagram has none. Defaults to none.
        events (list): Events to list on the diagram's event group figure, likewise. Defaults
            to none.
        sequences (list): Sequences to add. Defaults to none.
        referenced (dict): Tables, views and sequences of the schemas the project references
            (schemaDependencies in msm.project.json) to add, by schema, for example
            {"sakila": ["film"]}. Defaults to none.
        keep_placed (bool): Whether figures that have a position keep it. Defaults to true.
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        The diagram's name, the objects added, the figures laid out (the tables, views, sequences
        and groups they show), the number of connections added, and the files written.
    """
    keep_placed = kwargs.get("keep_placed")
    result = _warned(
        lib.modeling.layout_diagram,
        _project(kwargs),
        name,
        kwargs.get("tables"),
        True if keep_placed is None else bool(keep_placed),
        kwargs.get("lsp_path"),
        views=kwargs.get("views"),
        routines=kwargs.get("routines"),
        events=kwargs.get("events"),
        sequences=kwargs.get("sequences"),
        referenced=_plain(kwargs.get("referenced")),
    )
    if lib.core.get_interactive_default():
        print(
            f"Laid out {len(result['placed'])} figure(s) of the diagram `{name}`"
            + (f", {len(result['added'])} of them added" if result["added"] else "")
            + "."
        )
    else:
        return result


# The diagram actions of edit_schema_diagram: the arguments each one needs
# (the diagram's name, or the document set takes it from) and those it may
# take besides
_OBJECTS = {"tables", "views", "routines", "events", "sequences", "referenced"}
_DIAGRAM_ACTIONS = {
    "create": ({"name"}, _OBJECTS | {"setup"}),
    "layout": ({"name"}, _OBJECTS | {"keep_placed"}),
    "set": ({"document"}, {"base_hash"}),
    "edit": ({"name", "edits"}, {"base_hash"}),
    "rename": ({"name", "new_name"}, set()),
    "remove": ({"name"}, set()),
}


def edit_schema_diagram(action: str, name: str = None, **kwargs) -> dict:
    """Creates, lays out, sets, edits, renames or removes a diagram (the mcp
    tool msm.edit_schema_diagram), see _edit_schema_diagram(); the answer
    has warnings where msm gave any (_warned)."""
    return _warned(_edit_schema_diagram, action, name, **kwargs)


def _edit_schema_diagram(action: str, name: str = None, **kwargs) -> dict:
    """Creates, lays out, sets, edits, renames or removes a diagram (the mcp
    tool msm.edit_schema_diagram).

    Args:
        action: create, layout, set, edit, rename or remove.
        name: The diagram's name; set takes it from the document instead.
        **kwargs: schema_project_path and lsp_path, and the arguments of
            the action (_DIAGRAM_ACTIONS); one of another action is
            refused, naming the action and what it takes.

    Returns:
        The action's result, with files: the files written, and but for
        remove hash: the diagram's hash (lib.diagrams.diagram_hash) after it.
    """
    if action not in _DIAGRAM_ACTIONS:
        raise ValueError(
            f"Unknown action `{action}`: take one of {', '.join(_DIAGRAM_ACTIONS)}."
        )
    needs, may = _DIAGRAM_ACTIONS[action]
    project = _project(kwargs)
    lsp_path = kwargs.pop("lsp_path", None)
    kwargs.pop("schema_project_path", None)
    given = {key: value for key, value in kwargs.items() if value is not None}
    for member in ("referenced", "setup"):
        if member in given:
            # The shell's dictionary and arrays, which the lib checks as Python's
            given[member] = _plain(given[member])
    if name is not None:
        if action == "set":
            raise ValueError(
                "Action set takes the diagram's name from the document: leave the name out."
            )
        given["name"] = name
    extra = sorted(set(given) - needs - may)
    if extra:
        takes = sorted((needs | may) - {"name"})
        takes_text = f", which takes {', '.join(takes)}" if takes else ""
        raise ValueError(f"{', '.join(extra)} does not go with action {action}{takes_text}.")
    missing = sorted(needs - set(given))
    if missing:
        what = {"name": "the diagram's name", "document": "the document",
                "edits": "edits, a list of {op, ...}"}
        raise ValueError(
            f"Action {action} needs " + " and ".join(what.get(key, key) for key in missing) + "."
        )

    modeling = lib.modeling
    if action == "create":
        return modeling.create_diagram(
            project, name, given.pop("tables", None), lsp_path,
            **{key: given.get(key) for key in _OBJECTS - {"tables"}}, setup=given.get("setup"),
        )
    if action == "layout":
        return modeling.layout_diagram(
            project, name, given.get("tables"), bool(given.get("keep_placed", True)), lsp_path,
            **{key: given.get(key) for key in _OBJECTS - {"tables"}},
        )
    if action == "set":
        # The copy set_diagram gives the stored pictures to is the one hashed
        document = _plain(given["document"])
        files = modeling.set_diagram(project, document, given.get("base_hash"))
        return {"files": files, "hash": lib.diagrams.diagram_hash(document)}
    if action == "edit":
        return modeling.edit_diagram(project, name, _plain(given["edits"]), given.get("base_hash"))
    if action == "remove":
        return {"files": modeling.remove_diagram(project, name)}
    # rename: read back under the lock, so the hash is that of what it wrote
    with lib.project_changes.project_lock(project):
        files = modeling.rename_diagram(project, name, given["new_name"])
        return {"files": files, "hash": modeling.diagram_hash(project, given["new_name"].strip())}


def _prompted_copyright_holder(kwargs) -> str:
    """An import's copyright holder, asked for in an interactive shell where none is given."""
    copyright_holder = kwargs.get("copyright_holder")
    if (
        copyright_holder is None
        and not kwargs.get("copyrights")
        and lib.core.get_interactive_default()
    ):
        copyright_holder = lib.core.prompt("Enter the name of the copyright holder: ")
    return copyright_holder


def _print_notes(result: dict) -> None:
    for warning in result["warnings"]:
        print(f"Note: {warning}")


@plugin_function("msm.importWorkbenchModel", shell=True, cli=True, web=True)
def import_workbench_model(model_path: str, target_path: str, **kwargs) -> dict:
    """Creates a schema project from a MySQL Workbench model (.mwb)

    The development script gets the CREATE statements of a schema of the model: its tables and
    foreign keys, and the rows the model holds as INSERTs (MSM Section 140), its views, routines,
    triggers and events (Section 150), and its roles with their GRANTs (Section 170). A section
    larger than the project's maxInlineSectionSize goes into breakout files under
    development/sections/. User-defined types are replaced by their SQL definition. Then the
    schema snapshot is made from that SQL by the mariadb-lsp binary, and the model's EER
    diagrams are added. Scripts attached to the model are not imported, they are listed.

    Args:
        model_path (str): The .mwb file.
        target_path (str): The folder to create the project folder in.
        **kwargs: Additional options.

    Keyword Args:
        schema (str): The schema of the model to import. Needed when the model has several.
        copyright_holder (str): The name of the copyright holder.
        license (str): The license to use for the project.
        copyrights (list): The copyright notices of the project, instead of copyright_holder.
        year_of_creation (str): The year of creation of the copyright. Defaults to the current year.
        overwrite_existing (bool): If the project folder already exists, overwrite it.
        enforce_target_path (bool): Create the target_path if it does not yet exist.
        add_to_project_list (bool): Whether to add the new project to the project list (see
            msm.listProjects). Defaults to True.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        The project's path and schema, the numbers of tables, views, routines, triggers, events,
        roles and inserted rows, the diagrams, the attached scripts that were not imported,
        warnings on what else was left out, and the files written.
    """
    copyright_holder = _prompted_copyright_holder(kwargs)

    result = lib.modeling.create_project_from_workbench_model(
        model_path,
        target_path,
        copyright_holder=copyright_holder,
        license=kwargs.get("license"),
        schema=kwargs.get("schema"),
        overwrite_existing=bool(kwargs.get("overwrite_existing", False)),
        enforce_target_path=bool(kwargs.get("enforce_target_path", False)),
        copyrights=kwargs.get("copyrights"),
        year_of_creation=kwargs.get("year_of_creation"),
        lsp_path=kwargs.get("lsp_path"),
    )
    if kwargs.get("add_to_project_list", True):
        lib.projects.add_project(result["project_path"])

    if lib.core.get_interactive_default():
        print(
            f"Created the project `{result['project_path']}` with {result['tables']} table(s), "
            f"{result['views']} view(s), {result['routines']} routine(s), "
            f"{result['triggers']} trigger(s), {result['events']} event(s), "
            f"{result['roles']} role(s) and {len(result['diagrams'])} diagram(s)."
        )
        if result["scripts_not_imported"]:
            print(
                "Scripts of the model that were not imported: "
                + ", ".join(result["scripts_not_imported"])
            )
        _print_notes(result)
    else:
        return result


@plugin_function("msm.listLiveSchemaObjects", shell=True, cli=True, web=True)
def list_live_schema_objects(schema: str, **kwargs) -> dict:
    """Lists the objects of a schema on a server that msm.importLiveSchema can import

    Args:
        schema (str): The schema on the server.
        **kwargs: Additional options.

    Keyword Args:
        session (object): The database session to use. Defaults to the global session.
        lsp_path (str): The mariadb-lsp binary or its folder, which finds what each view reads.
            By default it is looked for next to the shell, on the PATH and in ~/.local/bin.

    Returns:
        The tables (with their comments and triggers), views (with what they read), procedures, functions, triggers
        (with their tables), events and sequences of the schema, the version msm deployed of it
        where it has one, and msm's own objects, which are never imported.
    """
    session = lib.core.get_current_session(kwargs.get("session", None))
    result = lib.live_schema.list_schema_objects(session, schema, kwargs.get("lsp_path"))
    if lib.core.get_interactive_default():
        print(json.dumps(result, indent=4))
        return None
    return result


@plugin_function("msm.importSchemaReference", shell=True, cli=True, web=True)
def import_schema_reference(schema: str, **kwargs) -> dict:
    """Stores the tables, sequences and views of another schema on a server in a schema project

    A project whose tables refer to another schema keeps that schema's objects as a stored
    reference: their CREATE statements in development/references/<schema>.sql, read for the
    diagrams and the foreign keys, never released or deployed. This writes that file from the
    schema on the server, as msm.importLiveSchema writes a project: DEFINER clauses, the
    schema's own name in qualified names and AUTO_INCREMENT counters are left out, and so are
    foreign keys to tables the reference does not hold. The whole file is written again, so
    a second import refreshes it. The schema is added to the project's schemaDependencies
    setting where it is not there yet, and the schema snapshot's referenced schemas are made
    again.

    Args:
        schema (str): The schema on the server.
        **kwargs: Additional options.

    Keyword Args:
        objects (dict): The objects to store, {tables, sequences, views: [names]}; a kind left
            out stores none of it. Defaults to the objects the reference holds already, and
            for a new one to every table and sequence.
        session (object): The database session to use. Defaults to the global session.
        schema_project_path (str): The path to the schema project. Defaults to the working directory.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        The schema, the file written, whether the schema was added to schemaDependencies, the
        numbers of tables, sequences and views, the files written and warnings on what was
        left out.
    """
    session = lib.core.get_current_session(kwargs.get("session", None))
    result = _warned(
        lib.reference_editing.import_schema_reference, session, _project(kwargs), schema,
        objects=_plain(kwargs.get("objects")), lsp_path=kwargs.get("lsp_path"),
    )
    if lib.core.get_interactive_default():
        print(
            f"Stored {result['tables']} table(s), {result['sequences']} sequence(s) and "
            f"{result['views']} view(s) of `{result['schema']}` in `{result['file']}`."
        )
        return None
    return result


@plugin_function("msm.compareSchema", shell=True, cli=True, web=True)
def compare_schema(schema: str = None, **kwargs) -> dict:
    """Compares two versions of a schema: on a server, deployed, in development or released

    The schema's objects are read from the server (SHOW CREATE) by the mariadb-lsp binary, as a
    project's are from its script. By default the schema on the server is compared with what its
    deployment left in the schema itself, which tells what was changed by hand since; it can also
    be compared with a project's development snapshot or one of its releases, and two versions of
    a project can be compared with each other, without a server. Tables compare by their columns,
    indexes, foreign keys, checks and options; routines, triggers and events also by their bodies.
    What only spells differently on the server (types, defaults, the names and indexes it adds
    itself) is no difference. Nothing is written.

    Args:
        schema (str): The schema on the server, where a side is `deployed`, `live` or `release`.
        **kwargs: Additional options.

    Keyword Args:
        expected (str): What the schema should be: `deployed` (the default), the catalog the
            deployment left in the schema's msm_schema_diagrams view; `release`, the released
            version the server says the schema has; `development`, the project's development
            snapshot; `previous`, the last release before the development version; or a release's
            version, x.y.z.
        actual (str): What it is: `live` (the default), the schema on the server; `development`;
            or a release's version.
        schema_project_path (str): The path to the schema project, for every side but `deployed`
            and `live`. Defaults to the working directory.
        substitutions (dict): Where a version of the project is compared with the server or its
            deployed catalog, the values the schema was deployed with for the project's
            substitutions. Defaults to their defaults.
        objects (dict): Only these objects, on both sides: lists of names by kind (tables, views,
            procedures, functions, triggers, events, sequences). The tables bring their triggers
            without a triggers list. Defaults to all.
        reference (str): One of the project's referenced schemas (a name of its
            schemaDependencies), compared instead of the project's own: its development state
            (a stored reference's file, on the objects it holds, or a linked project's
            development snapshot) with the schema of that name on the server. Then expected is
            `development` and actual `live`, and schema defaults to the reference's name.
        session (object): The database session to use. Defaults to the global session.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        The schema, the two sides compared, the version msm deployed of it on the server, the
        differences by kind of object (added: only on the actual side, dropped: missing there,
        changed: with the members that differ, expected and actual), whether the two are equal,
        the texts that could not be told changed from only written differently (a view's SELECT,
        an expression; uncertain; with a mariadb-lsp that has the `canonical` command, only those
        it could not key, each with its reason), and warnings.
    """
    expected, actual = kwargs.get("expected"), kwargs.get("actual")
    reference = kwargs.get("reference")
    on_server, of_project = lib.live_compare.needs(expected, actual, reference)
    result = lib.live_compare.compare_schema(
        lib.core.get_current_session(kwargs.get("session", None)) if on_server else None,
        schema,
        expected,
        actual,
        schema_project_path=_project(kwargs) if of_project else None,
        lsp_path=kwargs.get("lsp_path"),
        substitutions=_plain(kwargs.get("substitutions")),
        objects=_plain(kwargs.get("objects")),
        reference=reference,
    )
    if lib.core.get_interactive_default():
        for line in lib.live_compare.summary_lines(result):
            print(line)
        for warning in result["warnings"]:
            print(f"WARNING: {warning}")
        return None
    return result


@plugin_function("msm.importLiveSchema", shell=True, cli=True, web=True)
def import_live_schema(schema: str, target_path: str, **kwargs) -> dict:
    """Creates a schema project from a schema on a server

    The development script gets the CREATE statements the server gives for the schema's objects,
    or for the selected ones: its tables and sequences (MSM Section 140), its views, routines,
    triggers and events (Section 150). DEFINER clauses, the schema's own name in qualified names
    and the tables' AUTO_INCREMENT counters are left out, so the project deploys anywhere under
    any name. A section larger than the project's maxInlineSectionSize goes into breakout files
    under development/sections/. Then the schema snapshot is made from that SQL by the
    mariadb-lsp binary. Data, users, roles and grants are not imported, nor msm's own objects.

    Args:
        schema (str): The schema on the server; the project gets its name.
        target_path (str): The folder to create the project folder in.
        **kwargs: Additional options.

    Keyword Args:
        objects (dict): The objects to import, {tables, views, procedures, functions, triggers,
            events, sequences: [names]}; a kind left out imports none of it. Defaults to all
            objects. A trigger needs its table.
        session (object): The database session to use. Defaults to the global session.
        copyright_holder (str): The name of the copyright holder.
        license (str): The license to use for the project.
        copyrights (list): The copyright notices of the project, instead of copyright_holder.
        year_of_creation (str): The year of creation of the copyright. Defaults to the current year.
        overwrite_existing (bool): If the project folder already exists, overwrite it.
        enforce_target_path (bool): Create the target_path if it does not yet exist.
        add_to_project_list (bool): Whether to add the new project to the project list (see
            msm.listProjects). Defaults to True.
        lsp_path (str): The mariadb-lsp binary or its folder. By default it is looked for next to
            the shell, on the PATH and in ~/.local/bin.

    Returns:
        The project's path and schema, the numbers of tables, sequences, views, routines, triggers
        and events, the version msm deployed of the schema where it has one, warnings on what was
        left out, and the files written.
    """
    session = lib.core.get_current_session(kwargs.get("session", None))
    copyright_holder = _prompted_copyright_holder(kwargs)

    result = lib.modeling.create_project_from_live_schema(
        session,
        schema,
        target_path,
        objects=kwargs.get("objects"),
        copyright_holder=copyright_holder,
        license=kwargs.get("license"),
        overwrite_existing=bool(kwargs.get("overwrite_existing", False)),
        enforce_target_path=bool(kwargs.get("enforce_target_path", False)),
        copyrights=kwargs.get("copyrights"),
        year_of_creation=kwargs.get("year_of_creation"),
        lsp_path=kwargs.get("lsp_path"),
    )
    if kwargs.get("add_to_project_list", True):
        lib.projects.add_project(result["project_path"])

    if lib.core.get_interactive_default():
        print(
            f"Created the project `{result['project_path']}` with {result['tables']} table(s), "
            f"{result['sequences']} sequence(s), {result['views']} view(s), "
            f"{result['routines']} routine(s), {result['triggers']} trigger(s) and "
            f"{result['events']} event(s)."
        )
        _print_notes(result)
    else:
        return result
