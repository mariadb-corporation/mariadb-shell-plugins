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

"""mcp.setup's part for the dba tools: the cloud vendors' API keys.

The keys an MCP server uses for agents are stored here, as
``MCP:DBA_API_KEY:<vendor>:<project>`` secrets, and only here: the dba tools
an agent gets read with them and cannot store one. The MariaDB VS Code
extension keeps its own (``GUI:``) keys, through the dba plugin.

Everything here needs the dba plugin; without it the menu does not offer
these entries and the options are refused.
"""

# cSpell:ignore mysqlsh MariaDB

import importlib.util

import mysqlsh

from mcp_plugin.lib import config, setup_prompts as prompts


def is_available() -> bool:
    """Whether the dba plugin is installed."""
    try:
        return importlib.util.find_spec("dba_plugin.dba_core") is not None
    except ImportError:
        # find_spec imports the parent package, the dba_plugin group.
        return False


def _dba():
    """The dba plugin's modules this needs, or a refusal saying it is missing."""
    if not is_available():
        raise mysqlsh.Error(
            "The dba plugin is not installed, so there are no cloud vendors to "
            "store an API key for."
        )
    from dba_plugin.dba_core.lib import api_keys, operations
    from dba_plugin.dba_core.lib.general import DbaError

    return api_keys, operations, DbaError


def check_api_key(vendor_name: str, organization=None, project=None) -> None:
    """Refuses a vendor, project or organization store_api_key() would
    refuse, before the key is asked for.

    Raises:
        mysqlsh.Error: The dba plugin is missing, the vendor unknown, the
            project name invalid, or an organization given to a vendor
            without organizations.
    """
    _, operations, DbaError = _dba()
    try:
        operations.check_api_key_options(vendor_name, organization, project)
    except DbaError as e:
        raise mysqlsh.Error(str(e)) from e


def store_api_key(vendor_name: str, key: str, project=None, organization=None) -> str:
    """Stores a vendor's API key for the MCP server, with its organization.

    Returns:
        str: What was stored, for the user.

    Raises:
        mysqlsh.Error: The vendor is unknown, the key empty, or an
            organization given to a vendor without organizations.
    """
    api_keys, operations, DbaError = _dba()
    try:
        stored = operations.set_api_key(
            vendor_name, key, project, api_keys.CONTEXT_MCP, organization
        )
    except DbaError as e:
        raise mysqlsh.Error(str(e)) from e

    return (
        f"Stored the API key of {stored['vendor']} for project '{stored['project']}'"
        + (f", in organization '{stored['organization']}'" if stored.get("organization") else "")
        + ". A running server uses it from its next call."
    )


def delete_api_key(vendor_name: str, project=None) -> str:
    """Deletes a vendor's API key of the MCP server, and its organization.

    The vendor is not checked against the installed ones, so the key of a
    vendor whose plugin was removed can still be deleted.

    Returns:
        str: What was done, for the user.
    """
    api_keys, _, DbaError = _dba()
    try:
        deleted = api_keys.delete_api_key(str(vendor_name).strip().lower(), project, api_keys.CONTEXT_MCP)
    except DbaError as e:
        raise mysqlsh.Error(str(e)) from e

    where = f"{vendor_name} for project '{project or api_keys.DEFAULT_PROJECT}'"
    return f"Deleted the API key of {where}." if deleted else f"No API key of {where} was stored."


def describe_api_key(key: dict) -> str:
    """One stored API key, as the menu and --show list it."""
    return f"{key['vendor']}, project {key['project']}" + (
        f", organization {key['organization']}" if key.get("organization") else ""
    )


def list_api_keys():
    """The vendors and projects the MCP server has API keys for.

    Returns:
        list: ``{"vendor", "project"}`` dicts, with ``organization`` where
        one is stored, or None without the dba plugin.
    """
    if not is_available():
        return None
    from dba_plugin.dba_core.lib import api_keys

    return api_keys.list_api_keys(api_keys.CONTEXT_MCP)


def set_allow_billed_objects(allowed: bool) -> str:
    """Sets whether agents may create and delete cloud objects with fixed or larger costs.

    Returns:
        str: What was set, for the user.

    Raises:
        mysqlsh.Error: The dba plugin is not installed.
    """
    if not is_available():
        raise mysqlsh.Error(
            "The dba plugin is not installed, so there are no cloud objects for "
            "agents to create or delete."
        )
    config.set_dba_allow_billed_objects(bool(allowed))
    if allowed:
        return (
            "Agents may now create and delete cloud objects with fixed or larger costs, such "
            "as a dedicated MariaDB Cloud service. A running server follows from its next call."
        )
    return (
        "Agents may create and delete only pay-per-use cloud objects at their smallest, "
        "such as a MariaDB Cloud serverless service with the smallest storage size. A "
        "running server follows from its next call."
    )


def allows_billed_objects():
    """Whether agents may create and delete cloud objects with fixed or larger costs, or None without the dba plugin."""
    return config.get_dba_allow_billed_objects() if is_available() else None


# --- The interactive menu ----------------------------------------------------


def menu_entries() -> list:
    """The management menu's entries for the API keys, if the plugin is there."""
    if not is_available():
        return []
    allowed = config.get_dba_allow_billed_objects()
    return [
        ("Add a cloud vendor API key", add_api_key),
        ("Delete a cloud vendor API key", delete_api_key_prompt),
        (
            "Let agents create and delete only pay-per-use cloud objects at their smallest" if allowed
            else "Let agents create and delete cloud objects with fixed or larger costs too",
            lambda: print(set_allow_billed_objects(not allowed)),
        ),
    ]


def add_api_key() -> None:
    """Prompts for a vendor, a project and the key, and stores it."""
    api_keys, operations, _ = _dba()
    listed = operations.list_vendors(context=api_keys.CONTEXT_MCP)
    vendors = [vendor["name"] for vendor in listed]
    if not vendors:
        print("\nNo dba vendor plugin is installed.")
        return

    index = prompts.select_or_cancel("Select the cloud vendor", vendors)
    if index < 0:
        return

    project = prompts.ask("Enter the project the key is for (default: default): ")
    try:
        check_api_key(vendors[index], project=project or None)
    except mysqlsh.Error as e:
        print(f"{e} Nothing was stored.")
        return
    key = prompts.password(f"Enter the API key of {vendors[index]}: ")
    if not key:
        print("No API key entered. Nothing was stored.")
        return

    organization = None
    if listed[index]["supports_organization"]:
        organization = prompts.ask(
            "Enter the id of the organization the key works in "
            "(default: the key's default organization): "
        )

    print(store_api_key(vendors[index], key, project or None, organization or None))


def delete_api_key_prompt() -> None:
    """Prompts for one of the stored API keys and deletes it."""
    keys = list_api_keys() or []
    if not keys:
        print("\nNo cloud vendor API key is stored.")
        return

    index = prompts.select_or_cancel(
        "Select the API key to delete",
        [describe_api_key(key) for key in keys],
    )
    if index < 0:
        return

    print(delete_api_key(keys[index]["vendor"], keys[index]["project"]))
