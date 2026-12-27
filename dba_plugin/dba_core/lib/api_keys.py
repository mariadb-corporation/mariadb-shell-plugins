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

"""The vendors' API keys, kept in the shell's secret store.

A key is stored under ``<context>:DBA_API_KEY:<vendor>:<project>``. The
context keeps two owners apart, as the MCP plugin's two connection lists do:

* ``GUI`` - the keys the MariaDB VS Code extension stores, through
  ``dba.set.apiKey`` or an MCP server started with ``--gui``. Only those
  reach them.
* ``MCP`` - the keys ``mcp setup`` stores for the MCP server an agent talks
  to. An agent can use them, it cannot store or replace them.

A key belongs to one project: a Hetzner Cloud API token is issued for one
project, so the project picks the key. A vendor that has no projects of its
own falls back on the key stored without one (see :func:`read_api_key`).

A key that reaches several organizations of the vendor (MariaDB Cloud) can
have the organization to work in stored next to it, under
``<context>:DBA_ORGANIZATION:<vendor>:<project>``. It belongs to the key of
the same project: it is stored and deleted with it, and read from the
project whose key is used (see :func:`read_credentials`).

A key of a vendor whose API runs on the user's own machines (Proxmox VE) is
stored with its endpoint - the API's URL and the certificate it is trusted by
(:mod:`.endpoints`) - under ``<context>:DBA_ENDPOINT:<vendor>:<project>``, as
JSON, in the same way: stored, deleted and read with the key.
"""

# cSpell:ignore mysqlsh MariaDB

import json
from typing import NamedTuple

from dba_plugin.dba_core.lib import endpoints
from dba_plugin.dba_core.lib.general import DbaError

CONTEXT_GUI = "GUI"
CONTEXT_MCP = "MCP"
CONTEXTS = (CONTEXT_GUI, CONTEXT_MCP)

# The project a key is stored for when none is named.
DEFAULT_PROJECT = "default"

_KEY_NAME = "DBA_API_KEY"
_ORGANIZATION_NAME = "DBA_ORGANIZATION"
_ENDPOINT_NAME = "DBA_ENDPOINT"
# The kind of the S3 targets' secrets (:mod:`.s3_targets`).
S3_TARGET_NAME = "DBA_S3_TARGET"


class Credentials(NamedTuple):
    """A key and what is stored with it."""

    key: object
    organization: object = None
    endpoint: object = None


def _shell():
    """The shell global, imported when used so the module loads without it."""
    from mysqlsh.globals import shell

    return shell


def check_context(context) -> str:
    """Returns the context named, refusing one that does not exist."""
    name = str(context or "").strip().upper()
    if name not in CONTEXTS:
        raise DbaError(
            f"Unknown API key context '{context}'. Use one of: {', '.join(CONTEXTS)}."
        )
    return name


def _project(project) -> str:
    name = str(project).strip() if project is not None else ""
    if ":" in name:
        raise DbaError(f"A project name cannot contain ':': '{project}'.")
    return name or DEFAULT_PROJECT


def secret_key(vendor_name: str, project=None, context=CONTEXT_GUI) -> str:
    """Returns the secret store key a vendor's API key is stored under.

    Args:
        vendor_name (str): The vendor.
        project (str): The project; None for the default one.
        context (str): GUI or MCP.

    Returns:
        str: ``<context>:DBA_API_KEY:<vendor>:<project>``.
    """
    return f"{check_context(context)}:{_KEY_NAME}:{vendor_name}:{_project(project)}"


def organization_secret_key(vendor_name: str, project=None, context=CONTEXT_GUI) -> str:
    """Returns the secret store key the organization of a key is stored under.

    Returns:
        str: ``<context>:DBA_ORGANIZATION:<vendor>:<project>``.
    """
    return f"{check_context(context)}:{_ORGANIZATION_NAME}:{vendor_name}:{_project(project)}"


def endpoint_secret_key(vendor_name: str, project=None, context=CONTEXT_GUI) -> str:
    """Returns the secret store key the endpoint of a key is stored under.

    Returns:
        str: ``<context>:DBA_ENDPOINT:<vendor>:<project>``.
    """
    return f"{check_context(context)}:{_ENDPOINT_NAME}:{vendor_name}:{_project(project)}"


def is_dba_secret(name: str) -> bool:
    """Whether a secret store key is one the dba plugin stores: a key, an
    organization or an endpoint, of any context, or an S3 target
    (:mod:`.s3_targets`)."""
    return any(f":{kind}:" in name for kind in (_KEY_NAME, _ORGANIZATION_NAME, _ENDPOINT_NAME, S3_TARGET_NAME))


def normalize_organization(organization):
    """The organization given, stripped; None for none or an empty one.

    Raises:
        DbaError: It is not a string.
    """
    if organization is None:
        return None
    if not isinstance(organization, str):
        raise DbaError("The organization must be a string.")
    return organization.strip() or None


def _delete_secret(name) -> bool:
    try:
        _shell().delete_secret(name)
    except Exception:  # noqa: BLE001 - none stored is the shell's missing-secret error
        return False
    return True


def _read_secret(name):
    try:
        return _shell().read_secret(name)
    except Exception:  # noqa: BLE001 - none stored is the shell's missing-secret error
        return None


def store_api_key(
    vendor_name: str, key: str, project=None, context=CONTEXT_GUI, organization=None,
    endpoint=None,
) -> str:
    """Stores a vendor's API key, replacing the one stored before.

    The organization and the endpoint stored with the key before are
    replaced too, or deleted when none is given, so that they never outlive
    the key they were for.

    Args:
        vendor_name (str): The vendor.
        key (str): The API key.
        project (str): The project the key is for; None for the default one.
        context (str): GUI or MCP.
        organization (str): The vendor's organization the key works in;
            None for the key's default one.
        endpoint (dict): Where the vendor's API is and how it is trusted
            (:func:`endpoints.make_endpoint`); None for a vendor at a fixed URL.

    Returns:
        str: The secret store key it was stored under.

    Raises:
        DbaError: The key is empty, or what was stored with the old key
            could not be removed (nothing is changed then), or the new key
            or what goes with it could not be stored (neither is kept then).
    """
    if not isinstance(key, str) or not key.strip():
        raise DbaError("The API key is empty.")
    organization = normalize_organization(organization)

    name = secret_key(vendor_name, project, context)
    beside = {
        organization_secret_key(vendor_name, project, context): organization,
        endpoint_secret_key(vendor_name, project, context): json.dumps(endpoint) if endpoint else None,
    }
    # All of it before the key: an old organization or endpoint next to the
    # new key would send its requests there, so a failure changes nothing
    _remove_beside(list(beside), "The API key was not stored")
    try:
        _shell().store_secret(name, key.strip())
        for beside_name, value in beside.items():
            if value:
                _shell().store_secret(beside_name, value)
    except Exception as e:  # noqa: BLE001 - the secret store's own error
        # a key without what goes with it would work elsewhere: none is kept
        for stored_name in [name, *beside]:
            _delete_secret(stored_name)
        raise DbaError(f"The API key was not stored: the secret store failed ({e}). No key is stored for "
                       "the project now; store it again.") from e
    return name


def _remove_beside(names: list, outcome: str) -> None:
    """Removes what is stored with a key - its organization, its endpoint -
    where it is stored.

    Args:
        names (list): Their secret store keys.
        outcome (str): What the caller leaves undone on a failure, for the
            message.

    Raises:
        DbaError: The secret store could not list or remove them.
    """
    try:
        stored = set(_shell().list_secrets())
        for name in names:
            if name in stored:
                _shell().delete_secret(name)
    except Exception as e:  # noqa: BLE001 - the secret store's own error
        raise DbaError(
            f"{outcome}: what is stored with the key could not be removed ({e}). "
            "The key and what is stored with it stay as they were."
        ) from e


def delete_api_key(vendor_name: str, project=None, context=CONTEXT_GUI) -> bool:
    """Deletes a vendor's API key and the organization and endpoint stored with it.

    Returns:
        bool: Whether there was a key to delete.

    Raises:
        DbaError: What is stored with it could not be removed; the key is
            then kept too, so it never works without it.
    """
    _remove_beside(
        [organization_secret_key(vendor_name, project, context),
         endpoint_secret_key(vendor_name, project, context)],
        "The API key was not deleted",
    )
    return _delete_secret(secret_key(vendor_name, project, context))


def read_api_key(
    vendor_name: str, project=None, context=CONTEXT_GUI, fall_back_to_default=False
):
    """Returns a vendor's API key, or None when none is stored.

    Args:
        vendor_name (str): The vendor.
        project (str): The project; None for the default one.
        context (str): GUI or MCP.
        fall_back_to_default (bool): Use the default project's key when the
            project has none - for a vendor whose projects are only labels
            the plugin puts on objects, so that one key serves them all.

    Returns:
        str: The key, or None.
    """
    return read_credentials(
        vendor_name, project, context, fall_back_to_default, with_organization=False
    ).key


def read_credentials(
    vendor_name: str,
    project=None,
    context=CONTEXT_GUI,
    fall_back_to_default=False,
    with_organization=True,
    with_endpoint=False,
) -> Credentials:
    """Returns a vendor's API key and the organization and endpoint stored with it.

    They come from the project whose key is returned: a project falling back
    on the default project's key also gets its organization and endpoint.

    Args:
        vendor_name (str): The vendor.
        project (str): The project; None for the default one.
        context (str): GUI or MCP.
        fall_back_to_default (bool): See :func:`read_api_key`.
        with_organization (bool): Whether to read the organization; False
            for a vendor without organizations, saving a secret store read.
        with_endpoint (bool): Whether to read the endpoint, for a vendor
            that ``needs_endpoint``.

    Returns:
        Credentials: ``(key, organization, endpoint)``, all None without a
        key; organization and endpoint None where none is stored.

    Raises:
        DbaError: The endpoint stored is not JSON.
    """
    projects = [project]
    if fall_back_to_default:
        projects.append(None)

    for candidate in projects:
        key = _read_secret(secret_key(vendor_name, candidate, context))
        if key:
            organization = (_read_secret(organization_secret_key(vendor_name, candidate, context))
                            if with_organization else None)
            endpoint = (_read_endpoint(endpoint_secret_key(vendor_name, candidate, context))
                        if with_endpoint else None)
            return Credentials(key, organization, endpoint)

    return Credentials(None)


def _read_endpoint(name: str):
    """The endpoint stored under a name, checked; None where none is."""
    text = _read_secret(name)
    if not text:
        return None
    try:
        endpoint = json.loads(text)
    except ValueError:
        endpoint = False  # damaged: refused as such below
    return endpoints.check_endpoint(endpoint)


def list_api_keys(context=CONTEXT_GUI) -> list:
    """Lists the vendors and projects there are API keys for. Never the keys.

    Args:
        context (str): GUI or MCP.

    Returns:
        list: One ``{"vendor", "project"}`` dict per key, sorted, with
        ``organization`` where one is stored with the key, and ``endpoint``,
        the API's URL, where one is. Neither is a secret: they only pick
        where the key works.
    """
    context = check_context(context)
    prefix = f"{context}:{_KEY_NAME}:"
    org_prefix = f"{context}:{_ORGANIZATION_NAME}:"
    endpoint_prefix = f"{context}:{_ENDPOINT_NAME}:"
    names = list(_shell().list_secrets())
    stored = set(names)
    found = []
    for name in names:
        if not name.startswith(prefix):
            continue
        rest = name[len(prefix):]
        vendor, _, project = rest.partition(":")
        entry = {"vendor": vendor, "project": project}
        # only stored ones are read: a miss costs the store an error
        organization = _read_secret(org_prefix + rest) if org_prefix + rest in stored else None
        if organization:
            entry["organization"] = organization
        if endpoint_prefix + rest in stored:
            try:
                endpoint = _read_endpoint(endpoint_prefix + rest)
            except DbaError:
                endpoint = None  # damaged: listed without it
            if endpoint:
                entry["endpoint"] = endpoint["url"]
        found.append(entry)

    return sorted(found, key=lambda entry: (entry["vendor"], entry["project"]))


def download_key_registered() -> bool:
    """Whether a commercial download key - the key the commercial server
    packages are downloaded with - is registered. None can be yet: the key
    and the commercial packages come in a later phase, and the key will be
    kept in the secret store beside the vendors' API keys."""
    return False
