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

"""Tool registration that re-raises a shell API's exception as a ``ToolError``.

Used by the ``db``, ``msm`` and ``sandbox`` groups, whose tools call shell APIs
and shell plugin functions - ``shell.open_session``, a session's ``run_sql``,
the ``msm`` plugin - which raise ``mysqlsh.Error`` and ``mysqlsh.DBError``. The
tools' own refusals are raised as ``ToolError`` from the start, through
:func:`tool_error`. The ``migrator`` group does not use the registrar: those
tools drive a program of their own, are not wrappers around anything, and raise
``ToolError`` themselves (see :mod:`mcp_plugin.lib.migrator_functions`).

**This is LOAD-BEARING on MCP SDK 2.1 and later**, and the reason is worth
knowing, because the SDK changed its mind and the module was briefly deleted on
the strength of the older behavior (commit d530e97d, reverted):

* 1.28.x and 2.0.0 APPEND a tool's message whatever type was raised -
  ``Tool.run`` ends in a single ``except Exception`` that raises
  ``ToolError(f"Error executing tool {self.name}: {e}")``. Against those two,
  this module changes nothing a client sees.
* 2.1.0 sorts a failure into one of three buckets instead
  (``mcp/server/mcpserver/tools/base.py``): ``ToolError`` and ``ResourceError``
  keep their message, ``MCPError`` becomes a JSON-RPC protocol error, and
  **everything else is re-raised as
  ``UnexpectedToolError(f"Error executing tool {self.name}")``** - a crash,
  whose own text is logged server-side and withheld from the client.

``mysqlsh.Error`` lands in that third bucket, so without this module every
anticipated refusal - a path that is not allowed, an unknown connection id, an
unsupported object type - reaches the model as a bare "Error executing tool
<name>" with the reason stripped off. Measured, not read: deleting the module
turned exactly three tests red on the CI shell 26.9.0 (run 34115890193, PR #19)
and the same three locally once the bundled SDK was 2.1.1, while restoring it
returns the suite to green.

Converting here is portable rather than a patch for one version: on 1.28.x and
2.0.0 the client-visible payload is byte-identical either way, because this
raises ``ToolError(str(exc))`` and ``str(ToolError(s)) == s``, so the SDK
composes the same string whether or not it had to wrap anything.

Three exception types are deliberately NOT converted, mirroring the buckets
above: ``ToolError`` and ``ResourceError``, which the SDK already reports with
their own message, and ``MCPError``, which MEANS "answer with a protocol error"
- the SDK re-raises it ahead of its own generic handler for that reason, and
converting it here would quietly downgrade it to a tool failure.

One exception is no failure at all: ``user_input.InputNeeded``, a tool's
question to the user on a 2026-07-28 connection, where a server may not send
a client a request. The wrapper answers the call with the
``InputRequiredResult`` that names the question; the client asks the user and
calls the tool again with the answer (see :mod:`mcp_plugin.lib.user_input`).

The wrapper is also where a multi-tenant server checks who is calling, because
it is the one place every tool of every group passes through (see
:func:`_check_caller`): a tool that forgot the check would otherwise be a tool
anyone can call.

Nothing in this module imports the MCP SDK at module import time: the shell
imports this plugin package eagerly, and pulling in ``mcp`` that early binds
``mcp.client.stdio.stdio_client``'s ``errlog=sys.stderr`` default to the shell's
``mysqlsh.shell_stderr``, which has no usable ``fileno()``.
"""

import inspect
import re
from functools import wraps
from typing import Any, Callable


def tool_error(message: str) -> Exception:
    """Returns a ``ToolError`` carrying ``message``, for a tool to raise.

    A function rather than an import because the plugin's modules are imported
    when the shell starts, and ``ToolError`` pulls in the MCP SDK (see the
    module docstring); by the time a tool raises one, the server has loaded it.

    Args:
        message (str): What the client is told.

    Returns:
        The ``ToolError``.
    """
    from mcp.server.mcpserver.exceptions import ToolError

    return ToolError(message)


def check_arguments(parameter: str, value: str, choices: dict, arguments: dict) -> None:
    """Refuses a call whose arguments are not those of the choice made: an
    unknown choice, one it needs left out, or one it does not take.

    Args:
        parameter (str): The parameter the choice is made with.
        value (str): The choice.
        choices (dict): Per choice what it needs, and what it takes besides.
        arguments (dict): The arguments, None for one not given.

    Raises:
        ToolError: Naming the arguments that are wrong.
    """
    def named(names):
        return ", ".join(f"`{name}`" for name in names)

    if value not in choices:
        raise tool_error(f"`{parameter}` is one of {named(choices)}, not `{value}`.")
    needed, optional = choices[value]
    given = [name for name, argument in arguments.items() if argument is not None]
    missing = [name for name in needed if name not in given]
    if missing:
        raise tool_error(f"The {parameter} `{value}` needs {named(missing)}.")
    unknown = [name for name in given if name not in (*needed, *optional)]
    if unknown:
        raise tool_error(f"The {parameter} `{value}` does not take {named(unknown)}.")


# --- Published tool names ----------------------------------------------------
#
# The tools are registered as ``<group>.<name>``. A server whose
# ``mcp setup --toolNameSeparator`` is not ``.`` publishes them with that
# separator instead, for gateways that refuse a dot in a tool name although the
# MCP specification (SEP-986) allows it - Arcade, and OpenAI's function names.
# The tools also name each other, in their descriptions ("the UUID returned by
# db.connect") and in their errors, so those are rewritten to match: a model
# told to call a tool that does not exist would be worse than no hint at all.

_separator = "."

# The tools registered under a dotted name, which is what gets rewritten; a
# dotted word that is not one of them (a table, a schema) never is.
_registered = set()

_TOOL_REFERENCE = re.compile(r"\b[a-z]+\.[a-z_]+\b")


def tool_group(tool_name) -> str:
    """Returns the group of a tool, whichever separator its name uses."""
    return re.split(r"[._-]", str(tool_name), maxsplit=1)[0]


def published_name(tool_name, separator=None) -> str:
    """Returns the name a tool is published under.

    Args:
        tool_name: The tool's name, as group.name.
        separator (str): The separator to publish it with, or None for the
            one the server being built uses (see use_tool_name_separator).
    """
    return str(tool_name).replace(
        ".", _separator if separator is None else separator, 1
    )


def translate_tool_names(text):
    """Rewrites the tools a text names to the names they are published under."""
    if _separator == "." or not text:
        return text

    return _TOOL_REFERENCE.sub(
        lambda match: published_name(match.group(0)) if match.group(0) in _registered
        else match.group(0),
        text,
    )


def _translating_errors(func):
    """Wraps a tool so that the tools its errors name are published names."""
    from mcp.server.mcpserver.exceptions import ToolError

    @wraps(func)
    async def async_wrapper(*call_args: Any, **call_kwargs: Any) -> Any:
        try:
            return await func(*call_args, **call_kwargs)
        except ToolError as error:
            raise ToolError(translate_tool_names(str(error))) from error

    @wraps(func)
    def sync_wrapper(*call_args: Any, **call_kwargs: Any) -> Any:
        try:
            return func(*call_args, **call_kwargs)
        except ToolError as error:
            raise ToolError(translate_tool_names(str(error))) from error

    return async_wrapper if inspect.iscoroutinefunction(func) else sync_wrapper


def use_tool_name_separator(server, separator: str) -> None:
    """Makes every tool registered on server from now on use the separator.

    Called before the groups register their tools; :func:`finish_tool_names`
    after them. With ``.`` nothing is changed.

    Args:
        server: The MCPServer.
        separator (str): What separates a tool's group from its name.
    """
    global _separator

    _separator = separator
    _registered.clear()
    if separator == ".":
        return

    register = server.tool

    def tool(*args: Any, **kwargs: Any):
        name = kwargs.get("name")
        if name:
            _registered.add(name)
            kwargs = {**kwargs, "name": published_name(name)}
        decorate = register(*args, **kwargs)

        return lambda func: decorate(_translating_errors(func))

    server.tool = tool


# The schema keywords whose keys are names, each mapping to a schema.
_NAME_MAPS = ("properties", "patternProperties", "$defs", "definitions")


def _is_null(schema) -> bool:
    return schema == {"type": "null"}


def _trim_schema(schema):
    """Returns the published schema without what only costs tokens.

    The SDK builds it from the function's signature through pydantic, and
    only publishes it: a call is validated with the pydantic model, never
    with this schema, so what is dropped here changes nothing the server
    accepts. Dropped are:

    - the titles: every parameter gets its own name in words ("Connection
      Id") and every schema its function's name, which a model never uses;
    - the null alternative of an optional parameter: ``Optional[str] =
      None`` is published as ``anyOf [string, null], default null`` (and
      ``Union[str, int, None]`` as ``anyOf [string, integer, null]``), which
      a model reads as "leave it out" just as it reads a plain type that is
      not required - and an explicit null is still accepted, the model
      allows it. The ``default: null`` goes with it, as a null default of
      an omitted parameter says nothing and would not match the type left;
      real defaults (false, "json") stay.

    Together they were a fifth of the whole tool listing a client sends
    with every request. The keys of a name map (properties, $defs) are
    parameter and model names, not keywords: a parameter called title is
    kept.
    """
    if isinstance(schema, dict):
        if "anyOf" in schema and any(map(_is_null, schema["anyOf"])):
            kept = [choice for choice in schema["anyOf"] if not _is_null(choice)]
            rest = {
                key: value
                for key, value in schema.items()
                if key != "anyOf" and not (key == "default" and value is None)
            }
            # One type left stands for itself; several stay alternatives
            return _trim_schema({**kept[0], **rest} if len(kept) == 1 else {"anyOf": kept, **rest})
        return {
            key: (
                {name: _trim_schema(value) for name, value in value.items()}
                if key in _NAME_MAPS and isinstance(value, dict)
                else _trim_schema(value)
            )
            for key, value in schema.items()
            if key != "title"
        }
    if isinstance(schema, list):
        return [_trim_schema(value) for value in schema]
    return schema


def finish_tool_names(server) -> None:
    """Rewrites the tools the registered tools' descriptions name, and
    trims every tool's published parameter schema (see _trim_schema).

    Afterwards, because a description can name a tool registered after its
    own. Reaches into the SDK's private tool manager, as the descriptions are
    only settled once a tool is registered; test_tool_names_with_a_separator
    pins it.
    """
    import json

    for tool in server._tool_manager.list_tools():
        tool.parameters = _trim_schema(tool.parameters)
        if _separator == ".":
            continue
        tool.description = translate_tool_names(tool.description)
        tool.parameters = json.loads(translate_tool_names(json.dumps(tool.parameters)))


def _tool_scope(tool_name) -> str:
    """Returns the scope a tool needs: ``mcp:`` and the tool's group."""
    return f"mcp:{tool_group(tool_name)}"


def _context_argument(signature, call_args, call_kwargs):
    """Returns the ``ctx`` a tool was called with, or None if it takes none."""
    try:
        bound = signature.bind_partial(*call_args, **call_kwargs)
    except TypeError:
        return None

    return bound.arguments.get("ctx")


def _check_caller(tool_name, signature, call_args, call_kwargs) -> None:
    """Refuses a tool call a multi-tenant server must not run.

    Every call has to come from an authenticated user - which the SDK's bearer
    authentication already demands of every HTTP request, so this is the
    second, independent check - and the user's token has to grant the scope of
    the tool's group. A server that is not multi-tenant checks nothing here.

    Args:
        tool_name (str): The name the tool is registered under.
        signature: The tool function's ``inspect.Signature``.
        call_args: The positional arguments it was called with.
        call_kwargs: The keyword arguments it was called with.

    Raises:
        ToolError: If the call is refused.
    """
    # Imported here: general imports this module.
    from mcp_plugin.lib import general

    if not general.is_multi_tenant():
        return

    principal = general.get_principal(_context_argument(signature, call_args, call_kwargs))
    if principal is None:
        raise tool_error(
            "This server serves authenticated users only, and the request was "
            "not authenticated."
        )

    scope = _tool_scope(tool_name)
    if scope not in principal.scopes:
        general.log_event(
            f"auth: REFUSED {published_name(tool_name)} to "
            f"{general.log_user(principal.mcp_user_id)}, whose token lacks the "
            f"scope {scope}"
        )
        raise tool_error(
            f"The tool {published_name(tool_name)} needs the scope '{scope}', which your "
            "access was not granted."
        )


# The attribute a server gets once a tool that starts background tasks is
# registered on it (see tool_registrar and starts_tasks).
_STARTS_TASKS = "_mcp_plugin_starts_tasks"


def starts_tasks(server) -> bool:
    """Whether a tool that starts background tasks is registered on server.

    Where one is, the task tools that follow the tasks are needed too (see
    :mod:`mcp_plugin.lib.task_functions`). Decided by what was registered,
    not by which groups are served: a group registers its task tools only
    where it can (dba's only with --gui, msm's only with db, util's only with
    db), and so does a plugin's extension group.
    """
    return getattr(server, _STARTS_TASKS, False)


def serves_gui_only_tools() -> bool:
    """Whether tools registered with ``gui_only=True`` are served: only by a
    server started with ``--gui``, for the MariaDB VS Code extension. Every
    tool counts against an MCP client's limit (GitHub Copilot in VS Code
    takes at most 128), so a tool that serves the extension's views only is
    left out for agents."""
    # Imported lazily, as general imports the shell.
    from mcp_plugin.lib import general

    return general.is_gui_mode()


def tool_registrar(server):
    """Returns a ``server.tool`` replacement bound to ``server``.

    The returned decorator factory forwards every argument to ``server.tool``
    unchanged, so it accepts whatever that accepts, and four more:
    ``starts_tasks=True`` for a tool that starts background tasks (see
    :func:`starts_tasks`), ``gui_only=True`` for a tool only a ``--gui``
    server serves (see :func:`serves_gui_only_tools`; elsewhere the
    decorator leaves the function unregistered), and ``read_only=True`` for
    a tool that changes nothing and ``destructive=True`` for one that may
    remove what it changes: they are published as the readOnlyHint and
    destructiveHint annotations, so a client may run a read without asking.

    Args:
        server: The MCPServer the tools are registered on.

    Returns:
        A decorator factory with the same signature as ``server.tool``.
    """

    def mcp_tool(
        *args: Any, starts_tasks: bool = False, gui_only: bool = False, read_only: bool = False,
        destructive: bool = False, **kwargs: Any,
    ):
        if gui_only and not serves_gui_only_tools():
            return lambda func: func
        if read_only or destructive:
            if "annotations" in kwargs:
                raise TypeError("pass read_only / destructive or annotations, not both")
            from mcp.types import ToolAnnotations

            kwargs["annotations"] = ToolAnnotations(
                readOnlyHint=read_only or None, destructiveHint=destructive or None
            )

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            from mcp.server.mcpserver.exceptions import ResourceError, ToolError
            from mcp.shared.exceptions import MCPError

            from mcp_plugin.lib import user_input

            # What the SDK already handles faithfully goes straight through; see
            # the module docstring for the buckets these mirror. All three names
            # have been importable from these two modules since 2.0.0, so naming
            # them does not tie the plugin to 2.1.
            reported_as_is = (ToolError, ResourceError, MCPError)
            tool_name = kwargs.get("name") or func.__name__
            # Once, here, not on every call: it is what finds the ctx argument.
            signature = inspect.signature(func)

            @wraps(func)
            async def async_wrapper(*call_args: Any, **call_kwargs: Any) -> Any:
                try:
                    _check_caller(tool_name, signature, call_args, call_kwargs)
                    return await func(*call_args, **call_kwargs)
                except user_input.InputNeeded as needed:
                    # A question to the user on a 2026-07-28 connection: the
                    # client asks it and calls the tool again with the answer.
                    return needed.result()
                except reported_as_is:
                    raise
                except Exception as exc:
                    raise ToolError(str(exc)) from exc

            @wraps(func)
            def sync_wrapper(*call_args: Any, **call_kwargs: Any) -> Any:
                try:
                    _check_caller(tool_name, signature, call_args, call_kwargs)
                    return func(*call_args, **call_kwargs)
                except user_input.InputNeeded as needed:
                    return needed.result()
                except reported_as_is:
                    raise
                except Exception as exc:
                    raise ToolError(str(exc)) from exc

            wrapper = (
                async_wrapper if inspect.iscoroutinefunction(func) else sync_wrapper
            )
            registered = server.tool(*args, **kwargs)(wrapper)
            if starts_tasks:
                setattr(server, _STARTS_TASKS, True)
            return registered

        return decorator

    return mcp_tool


# The line a tool's docstring holds for the argument only a --gui server
# offers, at column 0.
GUI_ARGUMENT_DOC = "{gui_argument_doc}\n"


def register_with_gui_argument(tool, name, function, argument, doc, **hints) -> None:
    """Registers a tool with an argument only a ``--gui`` server offers.

    Some choices are the user's alone, made in the MariaDB VS Code extension,
    which runs the ``--gui`` server: which connection list a sandbox goes
    into, whether LLMs may work on a schema project. Without ``--gui`` the
    argument is taken out of the signature the SDK builds the tool's schema
    from - and its lines out of the description, the docstring's
    ``{gui_argument_doc}`` line - so the tool does not ADVERTISE it, rather
    than advertising it and refusing it. The function keeps the parameter at
    its default.

    Args:
        tool: The tool decorator factory of the server.
        name (str): The tool's name.
        function: The tool's implementation.
        argument (str): The parameter only a --gui server offers.
        doc (str): Its lines in the Args section, indented as the
            docstring's other arguments are.
        **hints: What else the registrar takes, such as destructive.

    Returns:
        None
    """
    # Imported lazily, as general imports the shell.
    from mcp_plugin.lib import general

    # The placeholder line sits at column 0, so the compiler's docstring
    # dedent found nothing to strip; cleandoc does it once it is filled.
    if general.is_gui_mode():
        function.__doc__ = function.__doc__.replace(GUI_ARGUMENT_DOC, doc)
    else:
        function.__doc__ = function.__doc__.replace(GUI_ARGUMENT_DOC, "")
        signature = inspect.signature(function)
        function.__signature__ = signature.replace(
            parameters=[
                parameter
                for parameter in signature.parameters.values()
                if parameter.name != argument
            ]
        )
    function.__doc__ = inspect.cleandoc(function.__doc__)

    tool(name=name, **hints)(function)
