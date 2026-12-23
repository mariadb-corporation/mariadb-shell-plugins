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

"""The dba operations, shared by the shell functions and the MCP tools.

Each takes the API key ``context`` its caller works in: the shell functions
and an MCP server started with ``--gui`` use the GUI keys, any other MCP
server the MCP keys (see :mod:`dba_plugin.dba_core.lib.api_keys`). Each raises
:class:`DbaError` only, which its caller turns into its own kind of error.

Reading - vendors, offerings, objects, a status - answers at once. Creating
and deleting take minutes, a managed service far longer, so they run as
background tasks of the shell's task manager (``mysqlsh.task_manager``, task
type ``dba``): the call checks what it can without the vendor, starts the
task and returns its id, and the caller follows it with ``task.get``. A
create task ends once the object is ready to use, a deletion's once the
object is gone; cancelling one stops the waiting, not what the vendor already
started. One object is worked on by one task at a time.
"""

# cSpell:ignore mysqlsh MariaDB

import atexit
import json
import threading
import time

from mysqlsh import task_manager

from dba_plugin.dba_core.lib import api_keys, endpoints, object_types as types, vendor as vendor_lib, vendors
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.policy import CLASS_CHANGE, CLASS_PROVISION, check_call

TASK_TYPE = "dba"
# How many dba tasks one owner may have running at once: a cluster takes a few
# VMs, volumes and a load balancer, created side by side.
MAX_RUNNING_TASKS = 16
# How long a task waits for the vendor, and how often it asks.
CREATE_TIMEOUT = 3600
UPDATE_TIMEOUT = 3600
# How many polls an update a vendor goes on with may still find the object as
# it was - ready - before that counts as done: the vendor may not have started.
UPDATE_SETTLE_POLLS = 6
DELETE_TIMEOUT = 1800
POLL_INTERVAL = 10
# How many asks in a row may fail - an API that answers 502 for a moment, an
# object not listed yet right after it was created - before a wait gives up.
MAX_POLL_ERRORS = 6

# The objects tasks are working on, as (vendor, project, type, name or id),
# each with the claim of the task working on it.
_busy = {}
_busy_lock = threading.Lock()


def list_vendors(feature_set=None, context=api_keys.CONTEXT_GUI) -> list:
    """The vendors, optionally only those implementing a feature set.

    Args:
        feature_set (str): Only vendors implementing this one.
        context (str): Whose API keys to report the projects of.

    Returns:
        list: One dict per vendor: ``name``, ``display_name``,
        ``feature_sets``, ``object_types``, ``api_key_projects``, the
        projects an API key is stored for, ``api_key_required``, whether the
        vendor needs a key at all, ``supports_organization``,
        whether an organization can be stored with a key, and
        ``needs_endpoint``, whether a key needs the API's URL stored with
        it; for such vendors also ``api_key_organizations`` /
        ``api_key_endpoints``, the organization / URL stored with each
        project's key that has one.
    """
    wanted = types.check_feature_set(feature_set) if feature_set else None
    keys = api_keys.list_api_keys(context)

    result = []
    for name, vendor_cls in vendors.all_vendors().items():
        if wanted and wanted not in vendor_cls.feature_sets:
            continue
        own = [key for key in keys if key["vendor"] == name]
        entry = {
            "name": name,
            "display_name": vendor_cls.display_name,
            "feature_sets": list(vendor_cls.feature_sets),
            "object_types": vendor_cls.object_types(),
            "api_key_projects": [key["project"] for key in own],
            "api_key_required": vendor_cls.api_key_required,
            "supports_organization": vendor_cls.supports_organization,
            "needs_endpoint": vendor_cls.needs_endpoint,
        }
        if vendor_cls.supports_organization:
            entry["api_key_organizations"] = {
                key["project"]: key["organization"] for key in own if key.get("organization")
            }
        if vendor_cls.needs_endpoint:
            entry["api_key_endpoints"] = {key["project"]: key["endpoint"] for key in own if key.get("endpoint")}
        result.append(entry)
    return result


def feature_set(vendor_name: str) -> list:
    """The feature sets a vendor implements."""
    return list(vendors.get_vendor(vendor_name).feature_sets)


def object_support(vendor_name=None) -> list:
    """The standardized object types, for one vendor or for all.

    Args:
        vendor_name (str): The vendor; None for every object type with the
            vendors that support it.

    Returns:
        list: For a vendor, what :meth:`Vendor.object_support` reports. For
        none, one dict per type: ``object_type``, ``description``,
        ``feature_set``, ``settings`` (the standardized settings to create objects with)
        and ``vendors``.
    """
    if vendor_name:
        return vendors.get_vendor(vendor_name).object_support()

    all_vendors = vendors.all_vendors()
    return [
        {
            "object_type": object_type,
            "description": details["description"],
            "feature_set": details["feature_set"],
            "settings": vendor_lib.settings_keys(object_type),
            "vendors": [
                name
                for name, vendor_cls in all_vendors.items()
                if object_type in vendor_cls.object_types()
            ],
        }
        for object_type, details in types.OBJECT_TYPES.items()
    ]


def check_api_key_options(
    vendor_name: str, organization=None, project=None, endpoint=None,
    tls_ca_certificate=None, tls_fingerprint=None, address_range=None,
) -> tuple:
    """Checks what set_api_key() is given besides the key, without a
    request, so a caller that has to ask for the key (mcp setup) can refuse
    before it does.

    Args:
        vendor_name (str): The vendor.
        organization (str): The organization; None (or empty) for none.
        project (str): The project; None for the default one.
        endpoint (str): The API's URL; required by a vendor that
            ``needs_endpoint``, refused by others.
        tls_ca_certificate (str): With endpoint: a CA certificate; only
            whether one is given is checked here.
        tls_fingerprint (str): With endpoint, instead of a CA certificate:
            the fingerprint of the server's certificate.
        address_range (str): With endpoint: the fixed addresses servers
            may get.

    Returns:
        tuple: The vendor's class and the organization, stripped (None for
        none).

    Raises:
        DbaError: The vendor is unknown, the project name invalid, an
            organization is given to a vendor without organizations, an
            endpoint is missing or given where it does not belong, TLS
            options or an address range come without an endpoint, both
            trusts are given, or the fingerprint or range is none.
    """
    vendor_cls = vendors.get_vendor(vendor_name)
    # The key's secret name is not used: making it refuses an invalid project
    api_keys.secret_key(vendor_cls.name, project)
    organization = api_keys.normalize_organization(organization)
    if organization is not None and not vendor_cls.supports_organization:
        raise DbaError(
            f"{vendor_cls.display_name} has no organizations: store its API key without one."
        )
    if not vendor_cls.api_key_required:
        raise DbaError(f"{vendor_cls.display_name} needs no API key.")
    if vendor_cls.needs_endpoint and not endpoint:
        raise DbaError(
            f"{vendor_cls.display_name} runs on your own machines: store its API key with the API's URL, "
            "such as https://192.0.2.10:8006, and the certificate it is trusted by."
        )
    if endpoint and not vendor_cls.needs_endpoint:
        raise DbaError(f"{vendor_cls.display_name} has a fixed API URL: store its API key without one.")
    if (tls_ca_certificate or tls_fingerprint or address_range) and not endpoint:
        raise DbaError("A TLS certificate, fingerprint or address range goes with an endpoint only.")
    if endpoint:
        endpoints.normalize_url(endpoint)
    if tls_ca_certificate and tls_fingerprint:
        raise DbaError("Trust the server by its CA certificate or by its certificate's fingerprint, not both.")
    if tls_fingerprint:
        endpoints.normalize_fingerprint(tls_fingerprint)
    if address_range:
        endpoints.parse_address_range(address_range)
    return vendor_cls, organization


def set_api_key(
    vendor_name: str, key: str, project=None, context=api_keys.CONTEXT_GUI, organization=None,
    endpoint=None, tls_ca_certificate=None, tls_fingerprint=None, address_range=None,
) -> dict:
    """Stores a vendor's API key, with the organization it works in or the
    endpoint it works at. A vendor that can check a key
    (``Vendor.check_api_key``) refuses one its API rejects, before it is stored.

    Args:
        vendor_name (str): The vendor.
        key (str): The API key.
        project (str): The project the key is for; None for the default one.
        context (str): GUI or MCP.
        organization (str): The organization, for a vendor that
            ``supports_organization``; None (or empty) for the key's default
            one, which also deletes an organization stored before.
        endpoint (str): For a vendor that ``needs_endpoint``: the API's URL,
            such as https://192.0.2.10:8006.
        tls_ca_certificate (str): With endpoint: the PEM certificate of the
            CA the API's certificate must chain to.
        tls_fingerprint (str): Or the SHA-256 fingerprint of the API's own
            certificate, which is read from the server and pinned. Without
            either, the system's CAs are trusted.
        address_range (str): With endpoint: the fixed IPv4 addresses the
            vendor may give the servers it creates, such as
            192.0.2.230-239, reserved for it on the user's network. Without
            one, servers get their addresses by DHCP.

    Returns:
        dict: ``vendor``, ``project`` and ``secret`` (the secret store key
        it was stored under), ``organization`` and ``endpoint`` (its URL and
        trust, described) where one was stored, and ``checked``, what the
        vendor's API said of the key where it checks keys. Never the API key.

    Raises:
        DbaError: The vendor is unknown, the key empty or rejected, or an
            organization or endpoint given where it does not belong.
    """
    vendor_cls, organization = check_api_key_options(
        vendor_name, organization, project, endpoint, tls_ca_certificate, tls_fingerprint, address_range
    )
    if endpoint:
        endpoint = endpoints.make_endpoint(endpoint, tls_ca_certificate, tls_fingerprint, address_range)
    if not isinstance(key, str) or not key.strip():
        raise DbaError("The API key is empty.")
    key = key.strip()
    vendor = vendor_cls(api_key=key, project=project, organization=organization, endpoint=endpoint)
    try:
        checked = vendor.check_api_key()  # None where the vendor does not check keys
    finally:
        vendor.close()
    name = api_keys.store_api_key(vendor_cls.name, key, project, context, organization, endpoint)
    result = {
        "vendor": vendor_cls.name,
        "project": name.rsplit(":", 1)[1],
        "secret": name,
    }
    if organization:
        result["organization"] = organization
    if endpoint:
        result["endpoint"] = endpoints.describe(endpoint)
    if checked:
        result["checked"] = checked
    return result


def _credentials(vendor_cls, project, context) -> tuple:
    """The API key of the project and what is stored with it, or a refusal
    saying how to store a key.

    Returns:
        api_keys.Credentials: ``(key, organization, endpoint)``, organization
        and endpoint None where none is stored or the vendor has none.

    Raises:
        DbaError: No key is stored, or a vendor that needs an endpoint has none.
    """
    if not vendor_cls.api_key_required:
        return api_keys.Credentials(None)
    credentials = api_keys.read_credentials(
        vendor_cls.name,
        project,
        context,
        fall_back_to_default=not vendor_cls.native_projects,
        with_organization=vendor_cls.supports_organization,
        with_endpoint=vendor_cls.needs_endpoint,
    )
    if credentials.key and vendor_cls.needs_endpoint:
        endpoints.check_endpoint(credentials.endpoint)
    if not credentials.key:
        where = (
            f"dba.set.apiKey('{vendor_cls.name}', <key>"
            + (f", '{project}'" if project else "")
            + (", endpoint=<url>" if vendor_cls.needs_endpoint else "")
            + ")"
            if context == api_keys.CONTEXT_GUI
            else f"mariadb-shell -- mcp setup --setDbaApiKey={vendor_cls.name}"
            + (f" --dbaProject={project}" if project else "")
            + (" --dbaEndpoint=<url> --dbaTlsCaFile=<ca.pem>" if vendor_cls.needs_endpoint else "")
            + " --dbaApiKeyStdin"
        )
        raise DbaError(
            f"No {vendor_cls.display_name} API key is stored"
            + (f" for project '{project}'" if project else "")
            + f". Store one with {where}."
            + (f" {vendor_cls.api_key_help}" if vendor_cls.api_key_help else "")
        )
    return credentials


def _endpoint(vendor_cls, stored, given):
    """Where the vendor's API is: the endpoint stored with the key for a
    vendor that ``needs_endpoint``, else the one the caller names - a
    container target's engine - or None."""
    return stored if vendor_cls.needs_endpoint else given


def open_vendor(vendor_name: str, project=None, context=api_keys.CONTEXT_GUI, endpoint=None):
    """A new vendor instance holding the API key of the project; the caller closes it.

    Args:
        vendor_name (str): The vendor.
        project (str): The project whose key is used.
        context (str): Whose keys: the GUI's or the MCP server's.
        endpoint (dict): For a vendor whose endpoint is not stored with its
            key, where its API is (:mod:`.endpoints`' shape, ``{"url"}``):
            a container target's engine. Ignored for a vendor that
            ``needs_endpoint``, which uses the stored one.

    Raises:
        DbaError: There is no such vendor, or no key for it.
    """
    vendor_cls = vendors.get_vendor(vendor_name)
    key, organization, stored = _credentials(vendor_cls, project, context)
    return vendor_cls(api_key=key, project=project, organization=organization,
                      endpoint=_endpoint(vendor_cls, stored, endpoint))


# The vendors the reading operations share, one per vendor, project, key
# context, API key and organization: their HTTP clients keep connections open between
# calls, which an MCP server answering one call after the other - a GUI
# refreshing, an agent polling a status - would otherwise open anew each time.
_shared = {}
_shared_lock = threading.Lock()


def shared_vendor(vendor_name, project=None, context=api_keys.CONTEXT_GUI, endpoint=None):
    """The open vendor for the project's current API key, organization and
    endpoint (``endpoint`` as in :func:`open_vendor`).

    A key or organization stored anew gets a vendor of its own, and the one
    it replaced is closed.
    """
    vendor_cls = vendors.get_vendor(vendor_name)
    key, organization, stored = _credentials(vendor_cls, project, context)
    endpoint = _endpoint(vendor_cls, stored, endpoint)
    # a container target's engine is a vendor of its own beside the others; a stored endpoint
    # replaces the one stored before, as a key does
    where = None if vendor_cls.needs_endpoint else json.dumps(endpoint, sort_keys=True)
    wanted = (vendor_cls.name, project, context, where, key, organization, json.dumps(endpoint, sort_keys=True))
    with _shared_lock:
        vendor = _shared.get(wanted)
        if vendor is None:
            for stale in [k for k in _shared if k[:4] == wanted[:4]]:
                _shared.pop(stale).close()
            vendor = vendor_cls(api_key=key, project=project, organization=organization, endpoint=endpoint)
            # made here, under the lock: threads sharing the vendor share one client
            vendor.client  # noqa: B018 - creates it
            _shared[wanted] = vendor
    return vendor


def close_vendors() -> None:
    """Closes the vendors the reading operations share."""
    with _shared_lock:
        while _shared:
            _shared.popitem()[1].close()


atexit.register(close_vendors)


def _with_vendor(vendor_name, project, context, call):
    return call(shared_vendor(vendor_name, project, context))


def object_info(vendor_name: str, object_type: str, project=None, context=api_keys.CONTEXT_GUI) -> dict:
    """What of an object type the vendor offers to create."""
    return _with_vendor(vendor_name, project, context, lambda v: v.object_info(object_type))


def settings_info(vendor_name: str, object_type: str, project=None, context=api_keys.CONTEXT_GUI) -> dict:
    """The settings to create objects of a type with at a vendor, described for a dialog.

    See ``Vendor.settings_info``.
    """
    return _with_vendor(vendor_name, project, context, lambda v: v.settings_info(object_type))


def validate_settings(
    vendor_name: str,
    object_type: str,
    settings,
    project=None,
    context=api_keys.CONTEXT_GUI,
    object_name=None,
) -> dict:
    """Checks the settings to create an object with - or to change one with - against what the vendor offers too.

    See ``Vendor.validate_settings``. A setting that is not valid is
    reported, not raised.
    """
    return _with_vendor(
        vendor_name, project, context, lambda v: v.validate_settings(object_type, settings, object_name)
    )


def list_objects(
    vendor_name: str, object_type: str, tags=None, project=None, context=api_keys.CONTEXT_GUI
) -> list:
    """The deployed objects of a type, filtered by tags and project."""
    return _with_vendor(
        vendor_name, project, context, lambda v: v.list_objects(object_type, tags)
    )


def object_status(
    vendor_name: str, object_type: str, object_name: str, project=None, context=api_keys.CONTEXT_GUI
) -> dict:
    """The current status of one deployed object."""
    return _with_vendor(
        vendor_name, project, context, lambda v: v.object_status(object_type, object_name)
    )


def _busy_key(vendor, project, object_type, name_or_id) -> tuple:
    return (vendor.name, project or api_keys.DEFAULT_PROJECT, object_type, str(name_or_id))


def _claim(claim, vendor, keys) -> None:
    """Marks objects as worked on under a claim, refusing one another claim holds.

    Raises:
        DbaError: Another task works on one of them.
    """
    with _busy_lock:
        for key in keys:
            if _busy.get(key, claim) is not claim:
                raise DbaError(
                    f"A task is already working on the {key[2]} '{key[3]}' at "
                    f"{vendor.display_name}; wait for it to end, see task.list."
                )
        for key in keys:
            _busy[key] = claim


def _release(claim) -> None:
    with _busy_lock:
        for key in [key for key, holder in _busy.items() if holder is claim]:
            del _busy[key]


def _open_for(operation, vendor_name, object_type, project, context, check=None):
    """A vendor with the API key, that supports the operation for the type.

    ``check(vendor)``, where given, checks what the operation is given -
    its settings - with the vendor, before any task starts.

    Raises:
        DbaError: There is no such vendor, no key, or no such support, or
            the check failed.
    """
    vendor = open_vendor(vendor_name, project, context)
    try:
        vendor.require(operation, object_type)
        if check:
            check(vendor)
    except DbaError:
        vendor.close()
        raise
    return vendor


def start_task(kind, title, owner, vendor, project, object_type, object_name, work) -> dict:
    """Starts a dba task running ``work(task, claim)``, which owns the vendor.

    The object, by the name or id given, is claimed for the task, and ``claim``
    claims it by more of them - its id once created, its name once found -
    so that no other task works on it meanwhile. The claims are released and
    the vendor closed when the task ends, or fails to start.

    Raises:
        DbaError: A task already works on the object, the owner runs too
            many, or the task cannot start.
    """
    claim = object()
    try:
        _claim(claim, vendor, [_busy_key(vendor, project, object_type, object_name)])
        task = task_manager.create(
            TASK_TYPE,
            kind,
            title,
            owner,
            MAX_RUNNING_TASKS,
            {"vendor": vendor.name, "project": project, "object_type": object_type},
        )
    except (DbaError, task_manager.TaskError) as e:
        _release(claim)
        vendor.close()
        raise DbaError(str(e)) from e

    def run(task):
        try:
            return work(task, lambda *names: _claim(
                claim, vendor, [_busy_key(vendor, project, object_type, n) for n in names]
            ))
        finally:
            _release(claim)
            vendor.close()

    try:
        task.start(run)
    except BaseException as e:
        # no thread to be had, or a Ctrl+C meanwhile: the task manager ended
        # the task, and the work, which would let go of all this, never runs
        _release(claim)
        vendor.close()
        if isinstance(e, task_manager.TaskError):
            raise DbaError(str(e)) from e
        raise
    return {"task_id": task.id, "status": task.status}


def wait_ready(task, vendor, object_type, describe, obj, timeout, settle=0):
    """The stage waiting until an object is ready to use - or stopped, where it is kept so.

    With ``settle``, a ready object counts only once the vendor reported it
    otherwise - working on it - or after that many polls: an object the
    vendor goes on changing may look as it was for a while.
    """
    polls = []

    def poll():
        answer = vendor.current_status(object_type, obj)
        polls.append(answer is None or vendor.is_ready(answer) or vendor.is_stopped(answer))
        return answer

    def done(answer):
        settled = not all(polls) or len(polls) > settle
        return (vendor.is_ready(answer) or vendor.is_stopped(answer)) and settled

    task.stage_started("Waiting until it is ready")
    ready = _wait(task, vendor, describe, poll, done, timeout)
    task.stage_finished("Waiting until it is ready")
    return ready


def _wait(task, vendor, describe, poll, done, timeout):
    """Polls until ``done(answer)``, reporting each new status; returns the last answer.

    A poll that fails is tried again, :data:`MAX_POLL_ERRORS` times in a row
    at most: one failed request in an hour of asking must not fail a
    creation the vendor goes on with.

    Raises:
        DbaError: The vendor reports a failure, the polls keep failing, or
            ``timeout`` passed.
        mysqlsh.task_manager.TaskCancelled: The task was cancelled.
    """
    deadline = time.monotonic() + timeout
    status = None
    errors = 0
    while True:
        try:
            answer = poll()
        except DbaError as e:
            errors += 1
            if errors > MAX_POLL_ERRORS:
                raise
            task.message(f"Could not get the status: {e} Asking again.", "warning")
        else:
            errors = 0
            if answer is not None and answer.get("status") != status:
                status = answer.get("status")
                task.message(f"{describe} is {status}.")
            if done(answer):
                return answer
            if answer is not None and vendor.has_failed(answer):
                raise DbaError(f"{vendor.display_name} reports {describe} as {status}.")
        if time.monotonic() > deadline:
            raise DbaError(
                f"{describe} is still {status} after {timeout // 60} minutes. "
                f"{vendor.display_name} may still be working on it: follow it with "
                "dba.get.vendor.objectStatus."
            )
        task.sleep(POLL_INTERVAL)


def _after(task, describe, hook, vendor, object_type, obj):
    """Runs a caller's hook once a task's work is done; a failure is only a warning."""
    if hook is None:
        return {}
    try:
        return hook(vendor, object_type, obj) or {}
    except Exception as e:  # noqa: BLE001 - the object is done either way
        task.message(f"{describe} is done, but what follows failed: {e}", "warning")
        return {}


def create_object(
    vendor_name: str,
    object_type: str,
    settings,
    project=None,
    context=api_keys.CONTEXT_GUI,
    owner=None,
    on_ready=None,
    caller=None,
    policy=None,
) -> dict:
    """Starts a task creating one object, which ends once the object is ready.

    The settings are checked at once, as far as the vendor's rules need no
    request (``Vendor.check_create_settings``); what only the vendor's API
    refuses - a size it does not offer - fails the task.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type.
        settings (dict): The settings to create it with; ``name`` always.
        project (str): The project; None for the default one.
        context (str): Whose API keys to use.
        owner: Who starts the task, as the task manager compares owners;
            None for the shell's own tasks.
        on_ready: Called in the task as ``on_ready(vendor, object_type, obj)``
            once the object is ready - or stopped - such as to store a
            connection to it. What it returns, a dict, is added to the task's
            result; a failure is reported as a warning of the task, which the
            object outlives.
        caller (Caller): Who asks; a person without one.
        policy (Policy): What decides, before any task starts; the default
            one without one. Creating is ``provision``, billed unless
            ``Vendor.is_free_to_create``.

    Returns:
        dict: ``task_id`` and ``status``. The task's result is the object,
        ready to use - or stopped, where it was created not to start.
    """
    object_type = types.check_object_type(object_type)

    def check(v):
        checked = v.check_create_settings(object_type, settings)
        check_call(policy, caller, "dba.create_vendor_object", CLASS_PROVISION, "create",
                   subject=f"Creating the {object_type} '{checked['name']}' as given on {v.display_name}",
                   billed=lambda: not v.is_free_to_create(object_type, checked))

    vendor = _open_for("create", vendor_name, object_type, project, context, check)
    name = str(settings["name"])
    describe = f"The {object_type} '{name}'"

    def work(task, claim):
        task.stage_started("Creating")
        created = vendor.create_object(object_type, settings)
        claim(created["id"])
        task.message(
            f"{vendor.display_name} accepted the {object_type} '{name}' (id {created['id']})."
        )
        task.stage_finished("Creating")
        ready = wait_ready(task, vendor, object_type, describe, created, CREATE_TIMEOUT)
        return {**ready, **_after(task, describe, on_ready, vendor, object_type, ready)}

    return start_task(
        "create_object",
        f"Create {object_type} '{name}' on {vendor.display_name}",
        owner, vendor, project, object_type, name, work,
    )


def update_object(
    vendor_name: str,
    object_type: str,
    object_name: str,
    settings,
    project=None,
    context=api_keys.CONTEXT_GUI,
    owner=None,
    caller=None,
    policy=None,
) -> dict:
    """Starts a task changing one object, by name or id, which ends once it is ready again.

    The settings are checked at once, as far as the vendor's rules need no
    request (``Vendor.check_update_settings``): only those that change,
    each one the vendor can change.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type.
        object_name (str): The object's name or id.
        settings (dict): The settings to change, with their new values.
        project (str): The project; None for the default one.
        context (str): Whose API keys to use.
        owner: Who starts the task, as the task manager compares owners;
            None for the shell's own tasks.
        caller (Caller): Who asks; a person without one.
        policy (Policy): What decides, before any task starts; the default
            one without one. Changing is ``change``.

    Returns:
        dict: ``task_id`` and ``status``. The task's result is the object,
        changed - ready to use, or stopped where it was.
    """
    if object_name in (None, ""):
        raise DbaError("object_name is empty.")
    object_type = types.check_object_type(object_type)
    def check(v):
        v.check_update_settings(object_type, settings)
        check_call(policy, caller, "dba.update_vendor_object", CLASS_CHANGE, "update",
                   subject=f"Changing the {object_type} '{object_name}' on {v.display_name}")

    vendor = _open_for("update", vendor_name, object_type, project, context, check)
    describe = f"The {object_type} '{object_name}'"

    def work(task, claim):
        task.stage_started("Updating")
        found = vendor.find_object(object_type, object_name)
        claim(*filter(None, (found["name"], found["id"], settings.get("name"))))
        updated = vendor.update_found(object_type, found, settings)
        task.message(f"{vendor.display_name} accepted the change of the {object_type} '{object_name}'.")
        task.stage_finished("Updating")
        # an object the vendor reports as being changed is waited for until it is done
        changing = not (vendor.is_ready(updated) or vendor.is_stopped(updated))
        return wait_ready(
            task, vendor, object_type, f"The {object_type} '{updated.get('name') or object_name}'",
            updated, UPDATE_TIMEOUT, UPDATE_SETTLE_POLLS if changing else 0,
        )

    return start_task(
        "update_object",
        f"Update {object_type} '{object_name}' on {vendor.display_name}",
        owner, vendor, project, object_type, object_name, work,
    )


def delete_object(
    vendor_name: str,
    object_type: str,
    object_name: str,
    project=None,
    context=api_keys.CONTEXT_GUI,
    owner=None,
    on_deleted=None,
    caller=None,
    policy=None,
) -> dict:
    """Starts a task deleting one object, by name or id, which ends once it is gone.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type.
        object_name (str): The object's name or id.
        project (str): The project; None for the default one.
        context (str): Whose API keys to use.
        owner: Who starts the task, as the task manager compares owners;
            None for the shell's own tasks.
        on_deleted: Called in the task as ``on_deleted(vendor, object_type,
            obj)``, with the object as it was, once it is gone - such as to
            drop the connection to it; a failure is reported as a warning of
            the task.
        caller (Caller): Who asks; a person without one.
        policy (Policy): What decides, before any task starts; the default
            one without one. Deleting is ``provision``, billed unless
            ``Vendor.is_free``, which finds the object first.

    Returns:
        dict: ``task_id`` and ``status``. The task's result is ``deleted``
        (the object as it was) and ``result`` (what the vendor reported).
    """
    if object_name in (None, ""):
        raise DbaError("object_name is empty.")
    object_type = types.check_object_type(object_type)
    # the object billed() found, where a policy asked; the task deletes that one
    checked = {}

    def check(v):
        def billed():
            checked["found"] = v.find_object(object_type, object_name)
            return not v.is_free(object_type, checked["found"])

        check_call(policy, caller, "dba.delete_vendor_object", CLASS_PROVISION, "delete",
                   subject=f"Deleting the {object_type} '{object_name}' on {v.display_name}", billed=billed)

    vendor = _open_for("delete", vendor_name, object_type, project, context, check)
    describe = f"The {object_type} '{object_name}'"

    def work(task, claim):
        task.stage_started("Deleting")
        found = checked.get("found") or vendor.find_object(object_type, object_name)
        claim(found["name"], found["id"])
        deleted = vendor.delete_found(object_type, found)
        task.stage_finished("Deleting")

        def poll():
            try:
                return vendor.current_status(object_type, found)
            except vendor_lib.ObjectNotFound:
                return None

        task.stage_started("Waiting until it is gone")
        _wait(
            task, vendor, describe, poll,
            lambda answer: answer is None or str(answer.get("status")).lower() == "deleted",
            DELETE_TIMEOUT,
        )
        task.message(f"{describe} is gone.")
        task.stage_finished("Waiting until it is gone")
        _after(task, describe, on_deleted, vendor, object_type, found)
        return deleted

    return start_task(
        "delete_object",
        f"Delete {object_type} '{object_name}' on {vendor.display_name}",
        owner, vendor, project, object_type, object_name, work,
    )
