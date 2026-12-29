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

"""mcp.setup's part for the dba tools: the cloud vendors' API keys and the
S3 targets of backups.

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


def _dba(missing: str = "there are no cloud vendors to store an API key for"):
    """The dba plugin's modules this needs, or a refusal saying it is missing."""
    if not is_available():
        raise mysqlsh.Error(f"The dba plugin is not installed, so {missing}.")
    from dba_plugin.dba_core.lib import api_keys, operations
    from dba_plugin.dba_core.lib.general import DbaError

    return api_keys, operations, DbaError


def check_api_key(
    vendor_name: str, organization=None, project=None, endpoint=None,
    tls_ca_certificate=None, tls_fingerprint=None, address_range=None,
) -> None:
    """Refuses a vendor, project, organization, endpoint or endpoint option
    store_api_key() would refuse, before the key is asked for.

    Raises:
        mysqlsh.Error: The dba plugin is missing, or one of them is refused
            (see the dba plugin's ``operations.check_api_key_options``).
    """
    _, operations, DbaError = _dba()
    try:
        operations.check_api_key_options(
            vendor_name, organization, project, endpoint, tls_ca_certificate, tls_fingerprint, address_range
        )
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


_NO_BACKUPS = "there are no backups to store an S3 target for"


def _s3_targets():
    """The dba plugin's S3 target module, its context names and its error,
    or a refusal saying the plugin is missing."""
    api_keys, _, DbaError = _dba(_NO_BACKUPS)
    from dba_plugin.dba_core.lib import s3_targets

    return s3_targets, api_keys, DbaError


def check_s3_target(name, bucket, access_key_id, region=None, endpoint=None) -> None:
    """Refuses an S3 target store_s3_target() would refuse, before its
    secret is asked for.

    Raises:
        mysqlsh.Error: The dba plugin is missing, the bucket or the access
            key id is not given, or one of them is refused.
    """
    s3_targets, _, DbaError = _s3_targets()
    if not bucket:
        raise mysqlsh.Error("--setDbaS3Target needs --dbaS3Bucket, the bucket the backups go to.")
    if not access_key_id:
        raise mysqlsh.Error("--setDbaS3Target needs --dbaS3AccessKeyId, the access key id that writes to it.")
    try:
        s3_targets.check_target(name, bucket, region, endpoint)
    except DbaError as e:
        raise mysqlsh.Error(str(e)) from e


def store_s3_target(name, bucket, access_key_id, secret_access_key, region=None, endpoint=None) -> str:
    """Stores an S3 target for the MCP server's backups.

    Returns:
        str: What was stored, for the user.

    Raises:
        mysqlsh.Error: The target is refused or the secret is empty.
    """
    s3_targets, api_keys, DbaError = _s3_targets()
    try:
        stored = s3_targets.store_target(name, bucket, access_key_id, secret_access_key, region, endpoint,
                                         api_keys.CONTEXT_MCP)
    except DbaError as e:
        raise mysqlsh.Error(f"{e} Nothing was stored.") from e
    return f"Stored the S3 target {describe_s3_target(stored)}. A running server uses it from its next call."


def delete_s3_target(name) -> str:
    """Deletes an S3 target of the MCP server.

    Returns:
        str: What was done, for the user.
    """
    s3_targets, api_keys, DbaError = _s3_targets()
    try:
        deleted = s3_targets.delete_target(name, api_keys.CONTEXT_MCP)
    except DbaError as e:
        raise mysqlsh.Error(str(e)) from e
    return f"Deleted the S3 target {name}." if deleted else f"No S3 target {name} was stored."


def describe_s3_target(target: dict) -> str:
    """One stored S3 target, as --show lists it."""
    if target.get("damaged"):
        return f"{target['name']} (damaged: store it again)"
    return (f"{target['name']}: bucket {target['bucket']} in {target['region']}"
            + (f" at {target['endpoint']}" if target.get("endpoint") else "")
            + f", access key id {target['access_key_id']}")


def list_s3_targets():
    """The S3 targets the MCP server's backups can use, or None without the
    dba plugin."""
    if not is_available():
        return None
    from dba_plugin.dba_core.lib import api_keys, s3_targets

    return s3_targets.list_targets(api_keys.CONTEXT_MCP)


def _package_settings():
    api_keys, _, DbaError = _dba("there is no package repository to set")
    from dba_plugin.dba_core.lib.packages import settings

    return settings, api_keys, DbaError


def set_package_repository(location=None, downloads=None, require_checksums=None) -> str:
    """Sets where the dba tools take packages from; what is None stays.

    Returns:
        str: The settings, for the user.

    Raises:
        mysqlsh.Error: The dba plugin is missing, or the location is no
            folder or S3 target.
    """
    settings, api_keys, DbaError = _package_settings()
    try:
        changed = settings.change(location, downloads, require_checksums, api_keys.CONTEXT_MCP)
    except DbaError as e:
        raise mysqlsh.Error(f"{e} Nothing was changed.") from e
    return f"Package repository: {describe_package_repository(changed.as_dict())}"


def package_repository():
    """The package repository's settings, or None without the dba plugin;
    ``damaged`` says why they cannot be read."""
    if not is_available():
        return None
    settings, _, DbaError = _package_settings()
    try:
        return settings.read().as_dict()
    except DbaError as e:
        return {"damaged": str(e)}


def describe_package_repository(current: dict) -> str:
    """The settings, as --show prints them."""
    if current.get("damaged"):
        return current["damaged"]
    return (f"{current['location']}, downloads {'on' if current['downloads'] else 'off'}, "
            + ("packages without a checksum refused" if current["require_checksums"]
               else "packages without a checksum allowed"))


def ask_s3_secret(name: str) -> str:
    """Asks for the secret access key of an S3 target, hidden."""
    return prompts.password(f"Enter the secret access key of the S3 target {name}: ")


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
        trust = _ask_endpoint(vendors[index])
        if trust is None:
            return
    try:
        check_api_key(vendors[index], project=project or None, **trust)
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


def _ask_endpoint(vendor_name: str):
    """Asks where a vendor's API is, which certificate it is trusted by - a
    CA certificate file, or the server's own certificate, whose fingerprint
    is shown to be confirmed - and the fixed addresses its servers may get.
    None where the user gives up."""
    _, _, DbaError = _dba()
    from dba_plugin.dba_core.lib import endpoints

    hints = vendors_lib().get_vendor(vendor_name).endpoint_help
    url = prompts.ask("Enter the API's URL, such as https://192.0.2.10:8006: ").strip()
    if not url:
        print("No URL entered. Nothing was stored.")
        return None
    ca_hint = f", such as {hints['ca_certificate']}" if hints.get("ca_certificate") else ""
    ca_file = prompts.ask(
        f"Enter the path of the CA certificate the API's certificate is signed by{ca_hint} "
        "(empty: trust the server's own certificate): "
    ).strip()
    try:
        if ca_file:
            trust = {"endpoint": url, "tls_ca_certificate": read_certificate_file(ca_file)}
        else:
            fingerprint = endpoints.fingerprint_of(endpoints.server_certificate(endpoints.normalize_url(url)))
            where = f" ({hints['fingerprint']})" if hints.get("fingerprint") else ""
            print(f"The server's certificate has the SHA-256 fingerprint\n  {fingerprint}\n"
                  f"Compare it with the one the server shows{where}.")
            if not prompts.yes_no("Trust this certificate?", default=False):
                print("Nothing was stored.")
                return None
            trust = {"endpoint": url, "tls_fingerprint": fingerprint}
    except (DbaError, mysqlsh.Error) as e:
        print(f"{e} Nothing was stored.")
        return None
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
