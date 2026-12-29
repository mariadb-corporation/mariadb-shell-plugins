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

"""What the shell functions - and the MCP tools to come - call for the
package repository: reading it (:func:`get_packages`) and changing it
(:func:`change_packages`), each checked with the policy.
"""

# cSpell:ignore mysqlsh MariaDB

import os

from dba_plugin.dba_core.lib import api_keys, policy as policy_lib
from dba_plugin.dba_core.lib.general import DbaError, quoted
from dba_plugin.dba_core.lib.packages import layout, settings as settings_lib

DETAILS = ("available", "products")
ACTIONS = ("add", "verify")
TASK_TYPE = "dba"
MAX_RUNNING_TASKS = 10


def set_repository(location=None, downloads=True, require_checksums=False, context=api_keys.CONTEXT_GUI) -> dict:
    """Sets this machine's package repository: a person's to do, so there is
    no MCP tool of it."""
    return settings_lib.write(location, downloads, require_checksums, context).as_dict()


def get_packages(detail=None, product=None, version=None, platform=None, *, caller=None, policy=None) -> dict:
    """``dba.get_packages``: what the repository holds, or the products.

    ``version`` names a version or a series, so ``11.8`` lists every 11.8
    release.

    Raises:
        DbaError: Refused, or the repository cannot be read.
    """
    detail = detail or "available"
    if detail not in DETAILS:
        raise DbaError(f"`detail` is one of {quoted(DETAILS)}.")
    policy_lib.check_call(policy, caller, "dba.get_packages", policy_lib.CLASS_READ, detail)
    if detail == "products":
        return {"products": [{"product": name, "title": known.title, "needs_key": known.key}
                             for name, known in layout.PRODUCTS.items()]}
    _known(product)
    settings = settings_lib.read()
    units, findings = settings_lib.open_repository(settings).read()
    return {"repository": settings.as_dict(), "findings": findings,
            "packages": [unit.as_dict() for unit in units if product in (None, unit.product)
                         and platform in (None, unit.platform) and _of(unit.version, version)]}


def _known(product) -> None:
    if product is not None and product not in layout.PRODUCTS:
        raise DbaError(f"`{product}` is not a product of the package repository. Known: {quoted(layout.PRODUCTS)}.")


def _of(version: str, wanted) -> bool:
    return wanted is None or version == wanted or version.startswith((f"{wanted}.", f"{wanted}-"))


def change_packages(action, product=None, version=None, platform=None, files=None, options=None, *, caller=None,
                    policy=None, owner=None, ask=None) -> dict:
    """``dba.change_packages``: starts a task adding or checking packages.

    Args:
        action (str): ``add`` - ``files`` as one version of a product for a
            platform - or ``verify``, of those the other arguments select.
        product (str): The product.
        version (str): The version; for ``verify`` a series too.
        platform (str): The platform.
        files (list): ``add``: the local files.
        options (dict): ``add``: ``replace``. ``verify``: ``write_checksums``.
        caller (Caller): Who asks.
        policy (Policy): The policy; the default one if None.
        owner: The task's owner.
        ask: Puts a question to the user.

    Returns:
        dict: ``task_id`` and ``status``.

    Raises:
        DbaError: Refused, or the arguments are not the action's.
    """
    if action not in ACTIONS:
        raise DbaError(f"`action` is one of {quoted(ACTIONS)}.")
    options = dict(options or {})
    flag = "replace" if action == "add" else "write_checksums"
    unknown = sorted(set(options) - {flag})
    if unknown or not isinstance(options.get(flag, False), bool):
        raise DbaError(f"`{action}` takes the option `{flag}`, true or false" +
                       (f", not {quoted(unknown)}." if unknown else "."))
    chosen = options.get(flag, False)
    _known(product)
    if action == "add":
        if not (product and version and platform and files) or isinstance(files, str):
            raise DbaError("`add` needs `product`, `version`, `platform` and `files`, the list of the packages' paths.")
        paths = [os.path.expanduser(str(path)) for path in files]
        layout.unit_path(product, version, platform)
    elif files:
        raise DbaError("`verify` takes no `files`: it checks what the repository holds.")
    # replacing takes away what deployed nodes may run
    action_class = policy_lib.CLASS_DESTROY if action == "add" and chosen else \
        policy_lib.CLASS_CHANGE if action == "add" or chosen else policy_lib.CLASS_READ
    policy_lib.check_call(policy, caller, "dba.change_packages", action_class, action, ask=ask,
                          subject=f"{product}/{version}/{platform}" if action == "add" else "the package repository")
    repository = settings_lib.open_repository()

    def add(task):
        return repository.add(product, version, platform, paths, replace=chosen, log=_log(task)).as_dict()

    def verify(task):
        units = [unit for unit in repository.units(product, platform=platform) if _of(unit.version, version)]
        found = repository.verify(units, write_missing=chosen, log=_log(task))
        return {"checked": len(found), "damaged": [f["path"] for f in found if f["state"] == "damaged"],
                "packages": found}

    title = f"Adding {product} {version} for {platform}" if action == "add" else "Checking the package repository"
    return _start(f"{action}_packages", title, owner, add if action == "add" else verify)


def _log(task):
    def log(line):
        task.message(line)
    return log


def _start(kind: str, title: str, owner, work) -> dict:
    from mysqlsh import task_manager

    try:
        task = task_manager.create(TASK_TYPE, kind, title, owner, MAX_RUNNING_TASKS, {})
        task.start(work)
    except task_manager.TaskError as e:
        raise DbaError(str(e)) from e
    return {"task_id": task.id, "status": task.status}
