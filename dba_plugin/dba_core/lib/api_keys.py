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
"""

# cSpell:ignore mysqlsh MariaDB

from dba_plugin.dba_core.lib.general import DbaError

CONTEXT_GUI = "GUI"
CONTEXT_MCP = "MCP"
CONTEXTS = (CONTEXT_GUI, CONTEXT_MCP)

# The project a key is stored for when none is named.
DEFAULT_PROJECT = "default"

_KEY_NAME = "DBA_API_KEY"
_ORGANIZATION_NAME = "DBA_ORGANIZATION"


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


def is_dba_secret(name: str) -> bool:
    """Whether a secret store key is one this module stores: a key or an
    organization, of any context."""
    return f":{_KEY_NAME}:" in name or f":{_ORGANIZATION_NAME}:" in name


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
    vendor_name: str, key: str, project=None, context=CONTEXT_GUI, organization=None
) -> str:
    """Stores a vendor's API key, replacing the one stored before.

    The organization stored with the key before is replaced too, or deleted
    when none is given, so that it never outlives the key it was for.

    Args:
        vendor_name (str): The vendor.
        key (str): The API key.
        project (str): The project the key is for; None for the default one.
        context (str): GUI or MCP.
        organization (str): The vendor's organization the key works in;
            None for the key's default one.

    Returns:
        str: The secret store key it was stored under.

    Raises:
        DbaError: The key is empty, or the organization stored with the old
            key could not be removed (nothing is stored then).
    """
    if not isinstance(key, str) or not key.strip():
        raise DbaError("The API key is empty.")
    organization = normalize_organization(organization)

    name = secret_key(vendor_name, project, context)
    org_name = organization_secret_key(vendor_name, project, context)
    if not organization:
        # Before the key: an old organization left behind would send the new
        # key's requests to it, so a failure stores nothing
        _remove_organization(org_name, "The API key was not stored")
    _shell().store_secret(name, key.strip())
    if organization:
        _shell().store_secret(org_name, organization)
    return name


def _remove_organization(org_name: str, outcome: str) -> None:
    """Removes an organization stored with a key, where one is stored.

    Args:
        org_name (str): Its secret store key.
        outcome (str): What the caller leaves undone on a failure, for the
            message.

    Raises:
        DbaError: The secret store could not list or remove it.
    """
    try:
        if org_name in list(_shell().list_secrets()):
            _shell().delete_secret(org_name)
    except Exception as e:  # noqa: BLE001 - the secret store's own error
        raise DbaError(
            f"{outcome}: the organization stored with the key could not be removed ({e}). "
            "The key and its organization stay as they were."
        ) from e


def delete_api_key(vendor_name: str, project=None, context=CONTEXT_GUI) -> bool:
    """Deletes a vendor's API key and the organization stored with it.

    Returns:
        bool: Whether there was a key to delete.

    Raises:
        DbaError: The organization could not be removed; the key is then
            kept too, so it never works without its organization.
    """
    _remove_organization(
        organization_secret_key(vendor_name, project, context), "The API key was not deleted"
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
    )[0]


def read_credentials(
    vendor_name: str,
    project=None,
    context=CONTEXT_GUI,
    fall_back_to_default=False,
    with_organization=True,
) -> tuple:
    """Returns a vendor's API key and the organization stored with it.

    The organization comes from the project whose key is returned: a project
    falling back on the default project's key also gets its organization.

    Args:
        vendor_name (str): The vendor.
        project (str): The project; None for the default one.
        context (str): GUI or MCP.
        fall_back_to_default (bool): See :func:`read_api_key`.
        with_organization (bool): Whether to read the organization; False
            for a vendor without organizations, saving a secret store read.

    Returns:
        tuple: ``(key, organization)``; ``(None, None)`` without a key, and
        organization None where none is stored.
    """
    projects = [project]
    if fall_back_to_default:
        projects.append(None)

    for candidate in projects:
        key = _read_secret(secret_key(vendor_name, candidate, context))
        if key:
            if not with_organization:
                return key, None
            return key, _read_secret(organization_secret_key(vendor_name, candidate, context))

    return None, None


def list_api_keys(context=CONTEXT_GUI) -> list:
    """Lists the vendors and projects there are API keys for. Never the keys.

    Args:
        context (str): GUI or MCP.

    Returns:
        list: One ``{"vendor", "project"}`` dict per key, sorted, with
        ``organization`` where one is stored with the key. An
        organization is no secret: it only picks where the key works.
    """
    context = check_context(context)
    prefix = f"{context}:{_KEY_NAME}:"
    org_prefix = f"{context}:{_ORGANIZATION_NAME}:"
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
        found.append(entry)

    return sorted(found, key=lambda entry: (entry["vendor"], entry["project"]))


def download_key_registered() -> bool:
    """Whether a commercial download key - the key the commercial server
    packages are downloaded with - is registered. None can be yet: the key
    and the commercial packages come in a later phase, and the key will be
    kept in the secret store beside the vendors' API keys."""
    return False
