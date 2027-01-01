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

"""What the shell functions and the topology tools call for the package
repository: reading it (:func:`get_packages`) and changing it
(:func:`change_packages`), each checked with the policy.

The MCP server has no tools of its own for it: ``dba.get_topology`` answers
the details ``packages`` and ``package_updates``, and
``dba.run_action`` takes the actions of :data:`ACTIONS`.
"""

# cSpell:ignore mysqlsh MariaDB

import os
import tempfile

from dba_plugin.dba_core.lib import api_keys, policy as policy_lib
from dba_plugin.dba_core.lib.general import DbaError, as_dict, quoted
from dba_plugin.dba_core.lib.packages import layout, publishers, settings as settings_lib

DETAIL_PACKAGES, DETAIL_UPDATES, DETAIL_PRODUCTS = "packages", "package_updates", "products"
TASK_TYPE = "dba"
MAX_RUNNING_TASKS = 10
# What an agent's fetch may download without the user being asked, in bytes.
FETCH_LIMIT = 2 * 1000 ** 3
# Where nodes run.
PLATFORMS = ("linux-x64", "linux-arm64")

_PRODUCT = "The product, such as `mariadb-server`; dba.get_topology's detail `packages` lists them."
_PLATFORMS = "A list of platforms, such as `linux-x64`"
_REPLACE = "true to replace other content under the same version; the user is asked then."
_DRY_RUN = "true to answer what would be done, with the sizes, and do nothing."

# Each action's options and what it does, as the options answer lists them.
# `topology` says whether it takes a project file in place of a product.
ACTIONS = {
    "fetch_packages": {
        "options": {"product": _PRODUCT,
                    "version": "The full version, or a series such as `11.8` for its newest release; the newest of "
                               "all without it.",
                    "platforms": _PLATFORMS + " (Linux on x64 and arm64 without it).", "dry_run": _DRY_RUN},
        "topology": True,
        "does": "Downloads a product from its publisher, checked against the published checksum, into the package "
                "repository; with a project file, the packages its deployment needs. The user is asked above 2 GB.",
    },
    "add_packages": {
        "options": {"product": _PRODUCT, "version": "The full version; a build of your own as `<version>-dev.<date>`.",
                    "platform": "The platform, such as `linux-x64`, `debian13-x64` or `any`.",
                    "files": "A list of the packages' paths on this machine.", "replace": _REPLACE},
        "topology": False,
        "does": "Adds files of this machine to the package repository.",
    },
    "copy_packages": {
        "options": {"to": "A folder, such as one on a USB disk, or `s3://<target>/<prefix>` with a stored S3 target. "
                          "It becomes a package repository.",
                    "product": _PRODUCT, "version": "Only this version, or this series.",
                    "platforms": _PLATFORMS + "; all without it.", "replace": _REPLACE, "dry_run": _DRY_RUN},
        "topology": True,
        "does": "Copies packages to another repository, the way into a closed network: all of them, a selection, or "
                "with a project file those its deployment needs.",
    },
    "verify_packages": {
        "options": {"product": _PRODUCT, "version": "Only this version, or this series.",
                    "platforms": _PLATFORMS + "; all without it.",
                    "write_checksums": "true to write a checksum file for each package that has none."},
        "topology": False,
        "does": "Checks the packages of the repository against their checksums.",
    },
    "remove_packages": {
        "options": {"product": _PRODUCT, "version": "The full version.",
                    "platforms": _PLATFORMS + "; all without it."},
        "topology": False,
        "does": "Deletes a version from the package repository. The user is always asked.",
    },
}
_FLAGS = ("replace", "dry_run", "write_checksums")
_CLASSES = {"verify_packages": policy_lib.CLASS_READ, "remove_packages": policy_lib.CLASS_DESTROY}


def describe_actions() -> dict:
    """The package actions as ``dba.get_topology``'s options answer lists them."""
    return {name: {"options": dict(action["options"]), "takes_topology": action["topology"], "does": action["does"],
                   "class": _CLASSES.get(name, policy_lib.CLASS_CHANGE)} for name, action in ACTIONS.items()}


def set_repository(location=None, downloads=True, require_checksums=False, context=api_keys.CONTEXT_GUI) -> dict:
    """Sets this machine's package repository: a person's to do, so no MCP
    tool does it."""
    return settings_lib.write(location, downloads, require_checksums, context).as_dict()


# --- Reading ---------------------------------------------------------------------


def get_packages(detail=None, product=None, version=None, platform=None, document=None, *, caller=None,
                 policy=None, tool="dba.get_topology") -> dict:
    """What the repository holds, what is newer at the publishers, or the
    products.

    Args:
        detail (str): ``packages`` (the default), ``package_updates`` or
            ``products``.
        product (str): Only this product.
        version (str): Only this version or series.
        platform (str): Only this platform.
        document (dict): A topology: ``packages`` then answers ``needs``
            too, what its deployment takes and whether it is there.
        caller (Caller): Who asks.
        policy (Policy): The policy; the default one if None.
        tool (str): The tool asked, for the policy.

    Raises:
        DbaError: Refused, or the repository cannot be read.
    """
    detail = detail or DETAIL_PACKAGES
    if detail not in (DETAIL_PACKAGES, DETAIL_UPDATES, DETAIL_PRODUCTS):
        raise DbaError(f"`detail` is one of {quoted((DETAIL_PACKAGES, DETAIL_UPDATES, DETAIL_PRODUCTS))}.")
    policy_lib.check_call(policy, caller, tool, policy_lib.CLASS_READ, detail)
    products = [{"product": name, "title": known.title, "can_fetch": name in publishers.FETCHABLE,
                 "needs_key": known.key} for name, known in layout.PRODUCTS.items()]
    if detail == DETAIL_PRODUCTS:
        return {"products": products}
    _check_product(product)
    settings = settings_lib.read()
    repository = settings_lib.open_repository(settings)
    if detail == DETAIL_UPDATES:
        _need_downloads(settings)
        return {"repository": settings.as_dict(), **_updates(repository, product)}
    units, findings = repository.read()
    answer = {"repository": settings.as_dict(), "findings": findings, "products": products,
              "packages": [unit.as_dict() for unit in units if product in (None, unit.product)
                           and platform in (None, unit.platform) and publishers.of_series(unit.version, version)]}
    if document is not None:
        answer["needs"] = [_need(repository, *wanted) for wanted in needed(document)]
    return answer


def needed(document: dict) -> list:
    """What the deployment of a topology takes, as ``(product, version or
    series)``: the server of each set, the arbitrator where a group hosts
    one, the Workbench and the monitoring programs where a target's nodes are VMs, and the
    shell, which its backups and restores run."""
    from dba_plugin.dba_core.lib.cluster import monitoring
    from dba_plugin.dba_core.lib.topology import catalogue as cat

    design = as_dict(document.get("design"))
    found = []
    for spec in as_dict(design.get("sets")).values():
        version = as_dict(spec).get("version")
        if isinstance(version, str) and (layout.SERVER, version) not in found:
            found.append((layout.SERVER, version))
    if not found:
        raise DbaError("The topology has no database set with a version, so it needs no packages yet.")
    hosted = {c for group in as_dict(design.get("groups")).values() for c in as_dict(group).get("components") or []}
    if layout.GARBD in hosted:
        found.append((layout.GARBD, None))
    vendors = [as_dict(target).get("vendor") for target in as_dict(document.get("targets")).values()]
    if cat.WORKBENCH in hosted:
        found += dict.fromkeys((product, None) for product in
                               (cat.component_package(vendor, cat.WORKBENCH) for vendor in vendors) if product)
    if any(cat.installs_packages(vendor) for vendor in vendors):
        found += dict.fromkeys((program.product, program.version) for component, programs in monitoring.PROGRAMS.items()
                               if component in hosted for program in programs)
    return [*found, (layout.SHELL, None)]


def _need(repository, product: str, wanted) -> dict:
    versions = repository.versions(product)
    release = publishers.newest(versions, wanted)
    there = versions.get(release, set())
    return {"product": product, "wanted": wanted, "version": release,
            "missing_platforms": [p for p in PLATFORMS if p not in there and layout.ANY_PLATFORM not in there]}


def _updates(repository, product) -> dict:
    """For each product held - or the one asked for - the newest published
    release of each series held, and of each newer series."""
    held = {name: repository.versions(name) for name in ((product,) if product else layout.PRODUCTS)}
    wanted = [name for name, versions in held.items() if versions and name in publishers.FETCHABLE]
    if product:
        publishers.check_fetchable(product)
        wanted = [product]
    updates, findings = [], []
    for name in wanted:
        try:
            published = {offer.version for offer in publishers.offers(name) if offer.platform in PLATFORMS}
        except DbaError as e:
            findings.append({"code": "publisher", "path": name, "message": str(e)})
            continue
        updates += _newer(name, held[name], published)
    return {"updates": updates, "findings": findings}


def _newer(product: str, held, published) -> list:
    # only the server is maintained in several series at a time
    series = (lambda v: ".".join(v.split(".")[:2])) if product == layout.SERVER else (lambda v: "")
    best = {}
    for version in held:
        if not layout.is_dev(version):
            best[series(version)] = max(best.get(series(version), version), version, key=layout.version_key)
    top = max(best.values(), key=layout.version_key, default=None)
    newest = {}
    for version in published:
        newest[series(version)] = max(newest.get(series(version), version), version, key=layout.version_key)
    found = []
    for name in sorted(newest, key=lambda s: layout.version_key(newest[s])):
        version, have = newest[name], best.get(name)
        than = have if have is not None else top
        if than is None or layout.version_key(version) > layout.version_key(than):
            found.append({"product": product, "version": version, "held": have})
    return found


def _check_product(product) -> None:
    if product is not None and product not in layout.PRODUCTS:
        raise DbaError(f"`{product}` is not a product of the package repository. Known: {quoted(layout.PRODUCTS)}.")


def _need_downloads(settings) -> None:
    if not settings.downloads:
        raise DbaError("Downloads are turned off on this machine, so nothing is asked of the publishers. Fetch on a "
                       "machine with internet access and copy the packages over; only the user can turn downloads on.")


# --- Changing --------------------------------------------------------------------


def change_packages(action, options=None, document=None, *, caller=None, policy=None, owner=None, ask=None,
                    context=api_keys.CONTEXT_GUI, tool="dba.run_action") -> dict:
    """Starts a task changing or checking the package repository.

    What a fetch, copy or removal takes is found before the task starts, so
    that a mistake and a question to the user come at once.

    Args:
        action (str): One of :data:`ACTIONS`.
        options (dict): Its options.
        document (dict): The topology whose packages are meant.
        caller (Caller): Who asks.
        policy (Policy): The policy; the default one if None.
        owner: The task's owner.
        ask: Puts a question to the user.
        context (str): Whose S3 targets a copy may name.
        tool (str): The tool asked, for the policy.

    Returns:
        dict: ``task_id`` and ``status``.

    Raises:
        DbaError: Refused, or the options are not the action's.
    """
    options = _checked(action, options, document)

    def check(action_class, subject, large=False):
        policy_lib.check_call(policy, caller, tool, action_class, action, subject=subject, ask=ask, large=large)

    title, work = _PREPARE[action](options, document, check, context)
    return _start(action, title, owner, work)


def local_paths(action, options) -> list:
    """The paths of this machine an action's options name, absolute: what a
    server checks before the call. The options are not checked yet."""
    if action not in ACTIONS or not isinstance(options, dict):
        return []
    files, target = options.get("files"), options.get("to")
    named = [name for name in (files if isinstance(files, list) else ()) if isinstance(name, str)]
    if isinstance(target, str) and not target.startswith("s3://"):
        named.append(target)
    return [os.path.abspath(os.path.expanduser(name)) for name in named]


def _checked(action, options, document) -> dict:
    """An action's options, each of its type."""
    if action not in ACTIONS:
        raise DbaError(f"`{action}` is no package action. Use one of {quoted(ACTIONS)}.")
    known = ACTIONS[action]
    if options is not None and not isinstance(options, dict):
        raise DbaError("`options` must be a JSON object.")
    options = {name: value for name, value in (options or {}).items() if value is not None}
    unknown = sorted(set(options) - set(known["options"]))
    if unknown:
        raise DbaError(f"`{action}` takes the options {quoted(known['options'])}, not {quoted(unknown)}.")
    for name, value in options.items():
        if name in _FLAGS:
            if not isinstance(value, bool):
                raise DbaError(f"The option `{name}` is true or false.")
        elif name in ("platforms", "files"):
            if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
                raise DbaError(f"The option `{name}` is a list of texts.")
        elif not isinstance(value, str) or not value:
            raise DbaError(f"The option `{name}` is a text.")
    _check_product(options.get("product"))
    for platform in options.get("platforms", ()):
        if not layout.is_platform(platform):
            raise DbaError(f"`{platform}` is not a platform, such as `linux-x64`.")
    if document is not None:
        if not known["topology"]:
            raise DbaError(f"`{action}` takes no topology file.")
        if options.get("product") or options.get("version"):
            raise DbaError("Give a topology file, or a `product` and its `version`, not both.")
    if options.get("version") and not options.get("product"):
        raise DbaError("The option `version` needs the `product` it is of.")
    return options


def _selected(repository, options: dict) -> list:
    platforms = options.get("platforms")
    return [unit for unit in repository.units(options.get("product"))
            if publishers.of_series(unit.version, options.get("version"))
            and (platforms is None or unit.platform in platforms)]


def _count(packages) -> str:
    return f"{len(packages)} package{'' if len(packages) == 1 else 's'}"


def _fetch(options, document, check, context):
    settings = settings_lib.read()
    _need_downloads(settings)
    if document is None and not options.get("product"):
        raise DbaError("`fetch_packages` needs the option `product`, or a topology file.")
    if document is None:
        wanted, elsewhere = [(options["product"], options.get("version"))], []
    else:   # what is published nowhere yet does not keep the rest from being fetched
        needs = needed(document)
        wanted = [need for need in needs if need[0] in publishers.FETCHABLE]
        elsewhere = [product for product, _ in needs if product not in publishers.FETCHABLE]
    check(policy_lib.CLASS_CHANGE, "download of packages")   # before the publishers are asked
    repository = settings_lib.open_repository(settings)
    platforms, offers, present, different = options.get("platforms") or list(PLATFORMS), [], [], []
    for product, version in wanted:
        published = [o for o in publishers.offers(product, version) if o.platform in platforms]
        release = publishers.newest({o.version for o in published}, version)
        if release is None and document is not None and product == layout.WORKBENCH:
            elsewhere.append(product)   # no release has it yet: a deploy leaves it out
            continue
        if release is None:
            raise DbaError(f"{layout.PRODUCTS[product].title}{f' {version}' if version else ''} is not published for "
                           f"{quoted(platforms)}.")
        chosen = [o for o in published if o.version == release]
        lacking = sorted(set(platforms) - {o.platform for o in chosen})
        if lacking:
            raise DbaError(f"{layout.PRODUCTS[product].title} {release} is not published for {quoted(lacking)}. Name "
                           "the `platforms` to fetch.")
        for offer in chosen:
            unit = next(iter(repository.units(product, release, offer.platform)), None)
            if unit is None or not unit.usable:
                offers.append(publishers.with_size(offer))
            elif repository.recorded_checksum(unit, unit.package) in (None, offer.sha256) \
                    and repository.checksum(unit, unit.package) == offer.sha256:
                present.append(unit.path)
            else:
                different.append(unit.path)
    left_out = (f" {quoted(elsewhere)}: not published where this version could fetch it, add it with `add_packages`."
                if elsewhere else "")
    total = sum(offer.size or 0 for offer in offers)
    plan = {"fetch": [{"path": layout.unit_path(o.product, o.version, o.platform), "file": o.name, "size": o.size}
                      for o in offers], "size": total, "present": present, "different": different, "not_fetched": elsewhere}
    if options.get("dry_run"):
        return "Planning a download of packages", lambda task: {
            **plan, "summary": f"Would download {_count(offers)}, {layout.size_text(total)}. Nothing was changed.{left_out}"}
    if total > FETCH_LIMIT:
        check(policy_lib.CLASS_CHANGE, f"download of {layout.size_text(total)} of packages into {repository.location}", True)

    def work(task):
        from dba_plugin.dba_core.lib import server_packages

        fetched = []
        for offer in offers:
            path = layout.unit_path(offer.product, offer.version, offer.platform)
            task.message(f"downloading {offer.name}" + (f", {layout.size_text(offer.size)}" if offer.size else ""))
            with tempfile.TemporaryDirectory(prefix="dba-package-") as folder:
                target = os.path.join(folder, layout.check_file_name(offer.name))
                server_packages.download(offer.url, target, offer.sha256)
                # replace: only what is incomplete is there, as found above
                repository.add(offer.product, offer.version, offer.platform, [target], replace=True,
                               checksums={offer.name: offer.sha256}, log=task.message)
            fetched.append(path)
        return {"fetched": fetched, "present": present, "different": different, "not_fetched": elsewhere,
                "size": total, "summary": f"Downloaded {_count(fetched)}, {layout.size_text(total)}; {len(present)} were there already."
                + (f" {quoted(different)}: the repository holds other content than is published now, and was left as "
                   "it is." if different else "") + left_out}
    return f"Fetching packages into {repository.location}", work


def _add(options, document, check, context):
    missing = [name for name in ("product", "version", "platform", "files") if not options.get(name)]
    if missing:
        raise DbaError(f"`add_packages` needs the options {quoted(missing)} as well.")
    product, version, platform = options["product"], options["version"], options["platform"]
    path = layout.unit_path(product, version, platform)
    files, replace = local_paths("add_packages", options), options.get("replace", False)
    # replacing takes away what deployed nodes may run
    check(policy_lib.CLASS_DESTROY if replace else policy_lib.CLASS_CHANGE,
          f"replacement of {path} in the package repository" if replace else None)
    repository = settings_lib.open_repository()

    def work(task):
        unit = repository.add(product, version, platform, files, replace=replace, log=task.message)
        return {**unit.as_dict(), "summary": f"{path} is in {repository.location}."}
    return f"Adding {path} to the package repository", work


def _copy(options, document, check, context):
    if not options.get("to"):
        raise DbaError("`copy_packages` needs the option `to`, the folder or `s3://` location to copy to.")
    repository = settings_lib.open_repository()
    if document is None:
        units = _selected(repository, options)
    else:
        units, missing = [], []
        for product, version in needed(document):
            release = publishers.newest(repository.versions(product), version)
            found = [unit for unit in repository.units(product, release)
                     if options.get("platforms") is None or unit.platform in options["platforms"]] if release else []
            units += found
            if not found:
                missing.append(f"{product} {version}" if version else product)
        if missing:
            raise DbaError(f"The package repository lacks {quoted(missing)}, which the topology needs. Fetch or add it "
                           "first.")
    if not units:
        raise DbaError("The package repository holds nothing of what you asked to copy.")
    skipped, units = [u.path for u in units if not u.usable], [u for u in units if u.usable]
    total, replace = sum(sum(unit.files.values()) for unit in units), options.get("replace", False)
    if options.get("dry_run"):
        check(policy_lib.CLASS_READ, None)
        return "Planning a copy of packages", lambda task: {
            "copy": [unit.path for unit in units], "size": total, "incomplete": skipped,
            "summary": f"Would copy up to {_count(units)}, {layout.size_text(total)}, to {options['to']}. "
                       "Nothing was changed."}
    check(policy_lib.CLASS_DESTROY if replace else policy_lib.CLASS_CHANGE,
          f"replacement of packages in {options['to']}" if replace else None)
    target = settings_lib.open_target(options["to"], context)
    if target.location == repository.location:
        raise DbaError(f"{target.location} is the package repository itself.")

    def work(task):
        states = {"copied": [], "present": [], "different": []}
        for unit in units:
            task.message(f"copying {unit.path}")
            states[repository.copy_to(unit, target, replace, log=task.message)].append(unit.path)
        return {**states, "incomplete": skipped, "to": target.location,
                "summary": f"Copied {_count(states['copied'])} to {target.location}; {len(states['present'])} "
                           "were there already."
                + (f" {quoted(states['different'])}: there with other content, left as it is." if states["different"]
                   else "")
                + (f" {quoted(skipped)}: incomplete here, not copied." if skipped else "")}
    return f"Copying packages to {target.location}", work


def _verify(options, document, check, context):
    write = options.get("write_checksums", False)
    check(policy_lib.CLASS_CHANGE if write else policy_lib.CLASS_READ, None)
    repository = settings_lib.open_repository()

    def work(task):
        found = repository.verify(_selected(repository, options), write_missing=write, log=task.message)
        damaged = [entry["path"] for entry in found if entry["state"] == "damaged"]
        return {"checked": len(found), "damaged": damaged, "packages": found,
                "summary": f"Checked {_count(found)}; "
                           + (f"damaged: {quoted(damaged)}." if damaged else "none is damaged.")}
    return "Checking the package repository", work


def _remove(options, document, check, context):
    if not options.get("product") or not options.get("version"):
        raise DbaError("`remove_packages` needs the options `product` and `version`.")
    product, version = options["product"], options["version"]
    layout.unit_path(product, version, layout.ANY_PLATFORM)
    repository = settings_lib.open_repository()
    units = [unit for unit in _selected(repository, options) if unit.version == version]
    if not units:
        raise DbaError(f"The package repository has no {product} {version}"
                       + (f" for {quoted(options['platforms'])}" if options.get("platforms") else "")
                       + ". Name the full version.")
    paths, used = [unit.path for unit in units], _users(product, version)
    check(policy_lib.CLASS_DESTROY, f"removal of {quoted(paths)} from the package repository {repository.location}"
          + (f", which {quoted(used)} may run" if used else ""))

    def work(task):
        for unit in units:
            task.message(f"removing {unit.path}")
            repository.remove(unit)
        return {"removed": paths, "used_by": used,
                "summary": f"Removed {quoted(paths)} from {repository.location}."}
    return f"Removing {product} {version} from the package repository", work


def _users(product: str, version: str) -> list:
    """The deployments of this machine whose topology asks for a server
    version or its series: what they run is not asked of their nodes."""
    from dba_plugin.dba_core.lib import store
    from dba_plugin.dba_core.lib.topology import document as doc_lib

    if product != layout.SERVER:
        return []
    found = []
    for record in store.FileStore().list_records():
        try:
            wanted = needed(doc_lib.load(record["topology_path"]))
        except (DbaError, KeyError, TypeError):
            continue  # its file is gone or cannot be read
        if any(name == product and publishers.of_series(version, asked) for name, asked in wanted):
            found.append(f"{record.get('topology')}/{record.get('target')}")
    return sorted(set(found))


_PREPARE = {"fetch_packages": _fetch, "add_packages": _add, "copy_packages": _copy, "verify_packages": _verify,
            "remove_packages": _remove}


def _start(kind: str, title: str, owner, work) -> dict:
    from mysqlsh import task_manager

    try:
        task = task_manager.create(TASK_TYPE, kind, title, owner, MAX_RUNNING_TASKS, {})
        task.start(work)
    except task_manager.TaskError as e:
        raise DbaError(str(e)) from e
    return {"task_id": task.id, "status": task.status}
