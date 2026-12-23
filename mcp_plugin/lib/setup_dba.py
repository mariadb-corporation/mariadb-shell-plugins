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


def check_api_key(vendor_name: str, organization=None, project=None, endpoint=None, address_range=None) -> None:
    """Refuses a vendor, project, organization or endpoint store_api_key()
    would refuse, before the key is asked for.

    Raises:
        mysqlsh.Error: The dba plugin is missing, the vendor unknown, the
            project name invalid, an organization given to a vendor without
            organizations, an endpoint missing or given where it does not
            belong, or an address range that is none.
    """
    _, operations, DbaError = _dba()
    try:
        operations.check_api_key_options(vendor_name, organization, project, endpoint)
        if address_range:
            from dba_plugin.dba_core.lib import endpoints

            endpoints.parse_address_range(address_range)
    except DbaError as e:
        raise mysqlsh.Error(str(e)) from e


def store_api_key(
    vendor_name: str, key: str, project=None, organization=None, endpoint=None,
    tls_ca_certificate=None, tls_fingerprint=None, address_range=None,
) -> str:
    """Stores a vendor's API key for the MCP server, with its organization
    or its endpoint. A vendor that checks keys refuses one its API rejects.

    Returns:
        str: What was stored and what the vendor's API said of the key, for
        the user.

    Raises:
        mysqlsh.Error: The vendor is unknown, the key empty or rejected, or
            an organization or endpoint given where it does not belong.
    """
    api_keys, operations, DbaError = _dba()
    try:
        stored = operations.set_api_key(
            vendor_name, key, project, api_keys.CONTEXT_MCP, organization, endpoint,
            tls_ca_certificate, tls_fingerprint, address_range,
        )
    except DbaError as e:
        raise mysqlsh.Error(f"{e} Nothing was stored.") from e

    text = (
        f"Stored the API key of {stored['vendor']} for project '{stored['project']}'"
        + (f", in organization '{stored['organization']}'" if stored.get("organization") else "")
        + (f", at {stored['endpoint']}" if stored.get("endpoint") else "")
        + ". A running server uses it from its next call."
    )
    return text + describe_check(stored.get("checked"))


def describe_check(checked) -> str:
    """What a vendor's API said of a key, as lines for the user."""
    if not checked:
        return ""
    lines = [f"\nThe API took the key {checked.get('token') or ''}".rstrip()
             + (f" (version {checked['version']})" if checked.get("version") else "") + "."]
    privileges = checked.get("privileges")
    if privileges is not None:
        lines.append("Its privileges:" if privileges else "It has no privileges yet.")
        lines += [f"  {path}: {', '.join(names) or '-'}" for path, names in privileges.items()]
    return "\n".join(lines)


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
    return (
        f"{key['vendor']}, project {key['project']}"
        + (f", organization {key['organization']}" if key.get("organization") else "")
        + (f", at {key['endpoint']}" if key.get("endpoint") else "")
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
    """The management menu's entries for the API keys, if the plugin is there.
    Deleting one is in the menu's delete step (:func:`delete_entries`), what
    agents may create in its advanced settings (:func:`advanced_entries`)."""
    if not is_available():
        return []
    return [("Add a deployment vendor", add_api_key)]


def advanced_entries() -> list:
    """The advanced settings' entries, if the plugin is there: what agents
    may create and delete."""
    if not is_available():
        return []
    allowed = config.get_dba_allow_billed_objects()
    return [
        (
            "Let agents create and delete only pay-per-use cloud objects at their smallest" if allowed
            else "Let agents create and delete cloud objects with fixed or larger costs too",
            lambda: print(set_allow_billed_objects(not allowed)),
        ),
    ]


def print_vendors() -> None:
    """Prints the deployment vendors set up for the MCP server, for the
    management menu; nothing without the dba plugin."""
    keys = list_api_keys()
    if keys is None:
        return
    if keys:
        print("\nDeployment vendors:")
        for index, key in enumerate(keys, start=1):
            print(f"  {index}. {describe_api_key(key)}")
    else:
        print("\nNo deployment vendors set up yet.")


def delete_entries() -> list:
    """The delete step's entries for the API keys, if the plugin is there."""
    return [("A deployment vendor", delete_api_key_prompt)] if is_available() else []


def add_api_key() -> None:
    """Sets up a deployment vendor - a cloud, an on-premises cluster: prompts
    for it, where its API is and its key, and stores them."""
    api_keys, operations, _ = _dba()
    listed = operations.list_vendors(context=api_keys.CONTEXT_MCP)
    vendors = [vendor["name"] for vendor in listed]
    if not vendors:
        print("\nNo dba vendor plugin is installed.")
        return

    index = prompts.select_or_cancel("Select the deployment vendor", vendors)
    if index < 0:
        return

    # Always asked: a second key of the same vendor - another cluster, a
    # token with other privileges - needs a project of its own, or it
    # replaces the first.
    project = prompts.ask(
        "Enter the project the key is for; keys of one vendor under different projects are kept side by "
        "side (default: default): "
    )
    trust = {}
    if listed[index]["needs_endpoint"]:
        trust = _ask_endpoint()
        if trust is None:
            return
    try:
        check_api_key(vendors[index], project=project or None, endpoint=trust.get("endpoint"))
    except mysqlsh.Error as e:
        print(f"{e} Nothing was stored.")
        return
    try:
        key = ask_api_key(vendors[index])
    except mysqlsh.Error as e:
        print(f"{e} Nothing was stored.")
        return
    if not key:
        print("No API key entered. Nothing was stored.")
        return

    organization = None
    if listed[index]["supports_organization"]:
        organization = prompts.ask(
            "Enter the id of the organization the key works in "
            "(default: the key's default organization): "
        )

    try:
        print(store_api_key(vendors[index], key, project or None, organization or None, **trust))
    except mysqlsh.Error as e:
        print(e)


def vendors_lib():
    """The dba plugin's vendor registry."""
    _dba()
    from dba_plugin.dba_core.lib import vendors

    return vendors


def ask_api_key(vendor_name: str) -> str:
    """Asks for a vendor's API key: as one value, hidden, or part by part
    where the vendor's key is made of several (``api_key_fields``, such as a
    Proxmox VE token's user, realm, name and secret), the secret ones hidden.

    Returns:
        str: The key; empty where none was entered.

    Raises:
        mysqlsh.Error: The parts do not make a key.
    """
    _, _, DbaError = _dba()
    vendor_cls = vendors_lib().get_vendor(vendor_name)
    if not vendor_cls.api_key_fields:
        return prompts.password(f"Enter the API key of {vendor_name}: ")
    values = {}
    for field in vendor_cls.api_key_fields:
        default = field.get("default")
        message = f"Enter {field['caption']}" + (f" (default: {default})" if default else "") + ": "
        value = (prompts.password(message) if field.get("secret") else prompts.ask(message)).strip()
        if not value and not default:
            return ""
        values[field["name"]] = value or default
    try:
        return vendor_cls.join_api_key(values)
    except DbaError as e:
        raise mysqlsh.Error(str(e)) from e


def _ask_endpoint():
    """Asks where a vendor's API is, which certificate it is trusted by - a
    CA certificate file, or the server's own certificate, whose fingerprint
    is shown to be confirmed - and the fixed addresses its servers may get.
    None where the user gives up."""
    _, _, DbaError = _dba()
    from dba_plugin.dba_core.lib import endpoints

    url = prompts.ask("Enter the API's URL, such as https://192.0.2.10:8006: ").strip()
    if not url:
        print("No URL entered. Nothing was stored.")
        return None
    ca_file = prompts.ask(
        "Enter the path of the CA certificate the API's certificate is signed by, such as a copy of a "
        "Proxmox cluster's /etc/pve/pve-root-ca.pem (empty: trust the server's own certificate): "
    ).strip()
    try:
        if ca_file:
            trust = {"endpoint": url, "tls_ca_certificate": read_certificate_file(ca_file)}
        else:
            fingerprint = endpoints.fingerprint_of(endpoints.server_certificate(endpoints.normalize_url(url)))
    except (DbaError, mysqlsh.Error) as e:
        print(f"{e} Nothing was stored.")
        return None
    if not ca_file:
        print(f"The server's certificate has the SHA-256 fingerprint\n  {fingerprint}\n"
              "Compare it with the one the server shows (Proxmox: the node's System > Certificates).")
        if not prompts.yes_no("Trust this certificate?", default=False):
            print("Nothing was stored.")
            return None
        trust = {"endpoint": url, "tls_fingerprint": fingerprint}
    while True:
        address_range = prompts.ask(
            "Enter the fixed IPv4 addresses the servers may get, such as 192.0.2.230-239: a range on your "
            "network that nothing else uses, outside its DHCP range (empty: servers get theirs by DHCP): "
        ).strip()
        if not address_range:
            return trust
        try:
            endpoints.parse_address_range(address_range)
        except DbaError as e:
            print(e)
            continue
        return {**trust, "address_range": address_range}


def read_certificate_file(path: str) -> str:
    """The text of a PEM certificate file.

    Raises:
        mysqlsh.Error: It cannot be read.
    """
    import os

    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise mysqlsh.Error(f"Could not read the CA certificate file {path}: {e}.") from e


def delete_api_key_prompt() -> None:
    """Prompts for one of the stored API keys and deletes it."""
    keys = list_api_keys() or []
    if not keys:
        print("\nNo deployment vendor is set up.")
        return

    index = prompts.select_or_cancel(
        "Select the deployment vendor to delete",
        [describe_api_key(key) for key in keys],
    )
    if index < 0:
        return

    print(delete_api_key(keys[index]["vendor"], keys[index]["project"]))
