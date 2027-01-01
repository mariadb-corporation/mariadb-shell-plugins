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

"""Validation of a topology project file
(dba_plugin/docs/topology-manager-contract.md, section 3.6).

:func:`validate` returns findings, never raises, and needs no vendor and no
node. Each finding is a dict:

* ``code`` - stable, so that an editor can attach it to a figure;
* ``path`` - a JSON pointer to what it is about;
* ``message`` - what is wrong and what to do, worded for a person;
* ``severity`` - ``error`` or ``warning``;
* ``targets`` - only where it is about some targets and not others: the
  targets it applies to.

An error without ``targets`` keeps every target from being deployed; one
with ``targets`` keeps only those (:func:`deployable`). Warnings keep none.

Settings described as fields in the catalog (components' and targets')
are checked by their description: first that the value has the JSON type
the field's type asks for - a file is strict where a dialog is lenient, so
``"3"`` is no number here - and then by :func:`settings_fields.field_errors`.

A set's ``version`` is checked against the published server packages only
when the caller passes ``published``, the releases there are (the tools do,
from the shipped index); the file alone says nothing about which exist.

Node counts can differ per target (``targets.<target>.groups.<group>.count``),
so the checks on how many nodes a set or group has run per target, on the
counts that target gets. Targets that get the same counts share their
findings, and where every target gets the same - or there is no target -
the findings carry no ``targets``.
"""

# cSpell:ignore mysqlsh MariaDB garbd nginx maxscale ecdsa nistp

import base64
import binascii
import ipaddress
import re
import struct

from dba_plugin.dba_core.lib import settings_fields as sf
from dba_plugin.dba_core.lib.general import as_dict, is_int, quoted
from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology.document import FORMAT, is_deployment_uuid

ERROR = "error"
WARNING = "warning"

TOPOLOGY_NAME_LENGTH = 20
NAME_LENGTH = 12
# ends in a letter or digit: names become vendor label values, which must
_NAME = re.compile(r"[a-z]([a-z0-9-]*[a-z0-9])?")
_VERSION = re.compile(r"\d+\.\d+(\.\d+)?")

SSH_KEY_TYPES = (
    "ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521", "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
)

_TOP_KEYS = ("deployments", "design", "format", "layouts", "name", "targets")
_DESIGN_KEYS = ("components", "groups", "links", "sets", "ssh_keys")
_SET_KEYS = ("kind", "options", "packages", "tls", "version")
_GROUP_KEYS = ("components", "count", "set")
_FIGURE_KEYS = ("collapsed", "height", "left", "top", "width")
# what a deploy adds to a target's entry, all together
_DEPLOYED_KEYS = ("design_revision", "project", "vendor")
_DEPLOYMENT_KEYS = ("deployment_id", *_DEPLOYED_KEYS, "host_keys")


def pointer(*parts) -> str:
    """A JSON pointer (RFC 6901) to the value the parts lead to."""
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts)


def is_valid_name(name, limit: int = NAME_LENGTH) -> bool:
    """Whether a topology, target, set or group name follows the naming rule."""
    return isinstance(name, str) and bool(_NAME.fullmatch(name)) and len(name) <= limit


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# The JSON type each field type takes, and how a message names it.
_FIELD_JSON_TYPES = {
    sf.STRING: (lambda v: isinstance(v, str), "text"),
    sf.TEXT: (lambda v: isinstance(v, str), "text"),
    sf.INTEGER: (is_int, "a whole number"),
    sf.BOOLEAN: (lambda v: isinstance(v, bool), "true or false"),
    sf.LIST: (lambda v: isinstance(v, list), "a list"),
    sf.OBJECT_LIST: (lambda v: isinstance(v, list) and all(isinstance(i, dict) for i in v), "a list of objects"),
    sf.DICT: (lambda v: isinstance(v, dict), "a JSON object"),
}


def setting_problem(key: str, details: dict, value) -> str | None:
    """What is wrong with the value of a setting described by a field, or None."""
    kind = details.get("type", sf.STRING)
    is_type, type_name = _FIELD_JSON_TYPES[kind]
    if not is_type(value):
        return f"`{key}` must be {type_name}."
    if kind == sf.LIST and not all(isinstance(item, str) for item in value):
        return f"`{key}` must be a list of text."
    errors = sf.field_errors(key, details, value)
    return errors[0] if errors else None


def ssh_key_problem(value) -> str | None:
    """What is wrong with a public SSH key, or None for a good one.

    A key is ``<type> <base64 blob> [comment]``, and the blob starts with its
    own type, so a key pasted into the wrong place or cut short is caught.
    """
    if not isinstance(value, str) or not value.strip():
        return "is empty"
    parts = value.split()
    if len(parts) < 2:
        return "is not a public key: it needs a type and a key, as in `ssh-ed25519 AAAA... name`"
    key_type, blob = parts[0], parts[1]
    if key_type not in SSH_KEY_TYPES:
        return f"has the type `{key_type}`, which is no public key type (use one of {quoted(SSH_KEY_TYPES)})"
    try:
        data = base64.b64decode(blob, validate=True)
        (length,) = struct.unpack(">I", data[:4])
        if len(data) <= 4 + length:
            raise ValueError("no key material after the type")
        inner = data[4:4 + length].decode("ascii")
    except (binascii.Error, struct.error, UnicodeDecodeError, ValueError):
        return "is not a complete public key: its key part is cut short or damaged"
    if inner != key_type:
        return f"says it is `{key_type}`, but its key part is `{inner}`"
    return None


class _Checker:
    """Collects the findings of one document."""

    def __init__(self, document: dict, download_key: bool, available_kinds, available_components,
                 published=None):
        self.document = document
        self.download_key = download_key
        self.published = None if published is None else frozenset(published)
        self.available_kinds = available_kinds
        self.available_components = available_components
        self.findings = []
        # Every set the design names, well-formed or not, so that a group
        # naming a set with a broken entry is not told the set is missing;
        # and the well-formed parts, which the checks between parts use.
        self.set_names = set()
        self.sets = {}
        self.groups = {}
        self.hosted = set()
        # Every target the file names, and those with a known vendor.
        self.target_names = set()
        self.targets = {}
        # The valid per-target node counts, by target and group.
        self.count_overrides = {}

    # --- reporting and reading -------------------------------------------------

    def check_published(self, version: str, path: str) -> None:
        """Reports a set's version the published releases do not satisfy.

        An error when nothing of its series is published. An exact version
        whose series still is, at a later release, is only a warning: the
        index keeps the latest release of each series, so a pin stops being
        listed at the next plugin release, and a deployment made with it must
        stay deployable.
        """
        series = ".".join(version.split(".")[:2])
        in_series = sorted((release for release in self.published if release.startswith(series + ".")),
                           key=lambda release: tuple(int(part) for part in release.split(".")))
        if not in_series:
            self.add("not_published", path,
                     f"No MariaDB {series} server package is published for Linux nodes. "
                     "dba.get_topology with `detail: \"options\"` lists the versions that are "
                     "(`package_sources.community.versions`).")
        elif version != series and version not in in_series:
            self.add("not_published", path,
                     f"MariaDB {version} is no longer published for Linux nodes; its series is, at "
                     f"{in_series[-1]}. Nodes added from now on cannot get {version}: set the version to "
                     f"`{series}` to follow the series.", WARNING)

    def add(self, code, path, message, severity=ERROR, targets=None) -> None:
        finding = {"code": code, "path": path, "message": message, "severity": severity}
        if targets:
            finding["targets"] = sorted(targets)
        self.findings.append(finding)

    def unknown_keys(self, value: dict, allowed, path, what, code="format", targets=None) -> None:
        for key in sorted(set(value) - set(allowed)):
            self.add(code, pointer(*path, key),
                     f"{what} has no setting `{key}`. It takes {quoted(sorted(allowed))}.",
                     targets=targets)

    def mapping(self, parent: dict, key, path, what, required=False, code="format", targets=None) -> dict:
        """The dict under ``key``; empty, and reported, where it is absent
        (when required) or no dict."""
        value = parent.get(key)
        if value is None:
            if required:
                self.add(code, pointer(*path, key), f"{what} is missing.", targets=targets)
            return {}
        if not isinstance(value, dict):
            self.add(code, pointer(*path, key), f"{what} must be a JSON object.", targets=targets)
            return {}
        return value

    def entries(self, mapping: dict, path, what, code="format", targets=None):
        """The entries of a mapping whose values are JSON objects, as
        ``(name, value, path)``, reporting those that are not."""
        for name, value in mapping.items():
            at = (*path, name)
            if isinstance(value, dict):
                yield name, value, at
            else:
                self.add(code, pointer(*at), f"{what.format(name)} must be a JSON object.", targets=targets)

    def fields(self, value: dict, fields: dict, path, what, code="format", targets=None) -> None:
        """Checks a mapping of settings against their fields: unknown keys,
        and the value of each known one."""
        self.unknown_keys(value, fields, path, what, code, targets)
        for key, details in fields.items():
            if key in value:
                problem = setting_problem(key, details, value[key])
                if problem:
                    self.add(code, pointer(*path, key), problem, targets=targets)

    def name(self, name, path, what, limit=NAME_LENGTH) -> None:
        if not is_valid_name(name, limit):
            self.add("name", path,
                     f"{what} `{name}` is not a valid name. Use lowercase letters, digits and dashes, "
                     f"starting with a letter, at most {limit} characters.")

    def placements(self):
        """Each component of each well-formed group, as
        ``(group name, group, component, path)``."""
        for name, group in self.groups.items():
            for index, component in enumerate(group["components"]):
                yield name, group, component, pointer("design", "groups", name, "components", index)

    # --- the parts ---------------------------------------------------------------

    def run(self) -> list:
        doc = self.document
        self.unknown_keys(doc, _TOP_KEYS, (), "A topology file")
        if doc.get("format") != FORMAT:
            self.add("format", pointer("format"),
                     f"The file's format is `{doc.get('format')}`; this version reads `{FORMAT}`.")
        if "name" not in doc:
            self.add("format", pointer("name"), "The topology has no name.")
        else:
            self.name(doc["name"], pointer("name"), "The topology", TOPOLOGY_NAME_LENGTH)

        design = self.mapping(doc, "design", (), "The design", required=True)
        self.unknown_keys(design, _DESIGN_KEYS, ("design",), "The design")
        self.read_sets(design)
        self.read_groups(design)
        self.read_component_settings(design)
        links = design.get("links", [])
        if not isinstance(links, list):
            self.add("format", pointer("design", "links"), "`links` must be a list.")
        elif links:
            self.add("one_set", pointer("design", "links"),
                     "Links between database sets are not supported yet. Remove them.")
        self.read_targets(doc)
        self.read_ssh_keys(design)
        self.read_layouts(doc)
        self.read_deployments(doc)

        self.check_sets()
        self.check_groups()
        self.check_counts()
        self.check_components()
        self.check_keys()
        self.check_available()
        return self.findings

    def read_sets(self, design) -> None:
        sets = self.mapping(design, "sets", ("design",), "The design's sets")
        self.set_names = set(sets)
        for name in sets:
            self.name(name, pointer("design", "sets", name), "The database set")
        for name, value, path in self.entries(sets, ("design", "sets"), "The set `{}`"):
            self.unknown_keys(value, _SET_KEYS, path, f"The set `{name}`")
            kind = value.get("kind")
            if kind in cat.RESERVED_KINDS:
                self.add("format", pointer(*path, "kind"),
                         f"The kind `{kind}` is reserved for a later version of the format.")
            elif kind not in cat.KINDS:
                self.add("format", pointer(*path, "kind"),
                         f"The set `{name}` needs a kind: one of {quoted(cat.KINDS)}.")
            version = value.get("version")
            if not is_version(version):
                self.add("format", pointer(*path, "version"),
                         f"The set `{name}` needs a server version: a series such as `11.8`, "
                         "or an exact version such as `11.8.10`.")
            elif self.published is not None:
                self.check_published(version, pointer(*path, "version"))
            for key, allowed in (("packages", cat.PACKAGE_SOURCES), ("tls", cat.TLS_MODES)):
                if key in value and not (isinstance(value[key], str) and value[key] in allowed):
                    self.add("format", pointer(*path, key),
                             f"`{key}` of the set `{name}` is `{value[key]}`; use one of {quoted(allowed)}.")
            options = self.mapping(value, "options", path, "`options`")
            for option, setting in options.items():
                if cat.is_engine_option(option):
                    self.add("engine_option", pointer(*path, "options", option),
                             f"`{option}` is set by the topology manager itself and cannot be "
                             "given in the set's options.")
                elif not isinstance(setting, (str, int, float, bool)):
                    self.add("format", pointer(*path, "options", option),
                             f"The option `{option}` must be a string, a number or true or false.")
            if kind in cat.KINDS:
                self.sets[name] = value

    def read_groups(self, design) -> None:
        groups = self.mapping(design, "groups", ("design",), "The design's groups")
        for name in groups:
            self.name(name, pointer("design", "groups", name), "The node group")
        for name, value, path in self.entries(groups, ("design", "groups"), "The group `{}`"):
            self.unknown_keys(value, _GROUP_KEYS, path, f"The group `{name}`")
            good = True
            count = value.get("count")
            if not is_int(count) or count < 1:
                self.add("format", pointer(*path, "count"),
                         f"The group `{name}` needs a count of 1 or more.")
                good = False
            components = value.get("components")
            if not isinstance(components, list) or not components:
                self.add("format", pointer(*path, "components"),
                         f"The group `{name}` needs a list of the components its nodes host.")
                good = False
            else:
                seen = set()
                for index, component in enumerate(components):
                    if not (isinstance(component, str) and component in cat.COMPONENTS):
                        self.add("format", pointer(*path, "components", index),
                                 f"`{component}` is no component. Use one of {quoted(cat.COMPONENTS)}.")
                        good = False
                    elif component in seen:
                        self.add("format", pointer(*path, "components", index),
                                 f"The group `{name}` names `{component}` twice.")
                    else:
                        seen.add(component)
            if "set" in value and not isinstance(value["set"], str):
                self.add("format", pointer(*path, "set"), "`set` must be the name of a database set.")
                good = False
            if good:
                self.groups[name] = value
        self.hosted = {component for _, _, component, _ in self.placements()}

    def read_component_settings(self, design) -> None:
        settings = self.mapping(design, "components", ("design",), "The component settings")
        for component, value, path in self.entries(settings, ("design", "components"), "The settings of `{}`"):
            if component not in cat.COMPONENTS:
                self.add("format", pointer(*path),
                         f"`{component}` is no component. Use one of {quoted(cat.COMPONENTS)}.")
                continue
            self.fields(value, cat.COMPONENTS[component].get("settings", {}), path, f"`{component}`")

    def read_targets(self, doc) -> None:
        targets = self.mapping(doc, "targets", (), "The targets")
        self.target_names = set(targets)
        for name in targets:
            self.name(name, pointer("targets", name), "The target")
        for name, value, path in self.entries(targets, ("targets",), "The target `{}`"):
            vendor = value.get("vendor")
            if not (isinstance(vendor, str) and vendor in cat.VENDORS):
                self.add("target_setting", pointer(*path, "vendor"),
                         f"The target `{name}` needs a vendor: one of {quoted(cat.VENDORS)}.",
                         targets=[name])
                continue
            self.targets[name] = value
            self.check_target(name, cat.VENDORS[vendor], value, path)

    def check_target(self, name, vendor, value, path) -> None:
        only = [name]

        def bad(key_path, message, code="target_setting", severity=ERROR):
            self.add(code, pointer(*path, *key_path), message, severity, targets=only)

        settings = {key: setting for key, setting in value.items() if key != "vendor"}
        allowed = dict(vendor["settings"])
        if vendor["group_settings"]:
            allowed["groups"] = None
        self.unknown_keys(settings, ("vendor", *allowed), path, f"A target on `{value['vendor']}`",
                          code="target_setting", targets=only)
        self.fields({k: v for k, v in settings.items() if k in vendor["settings"]}, vendor["settings"],
                    path, "", code="target_setting", targets=only)
        missing = [key for key, details in vendor["settings"].items()
                   if details.get("required") and value.get(key) in (None, "", [])]
        if missing:
            bad((), f"The target `{name}` cannot be deployed without {quoted(missing)}.", "target_incomplete")

        if vendor["group_settings"]:
            groups = self.mapping(value, "groups", path, "`groups`", code="target_setting", targets=only)
            overrides = {}
            for group, entry, at in self.entries(groups, (*path, "groups"), "The settings of the group `{}`",
                                                 code="target_setting", targets=only):
                if group not in self.groups:
                    bad(("groups", group),
                        f"The target `{name}` has settings for the group `{group}`, which the design does not have.")
                    continue
                self.fields(entry, vendor["group_settings"], at, f"A group on a `{value['vendor']}` target",
                            code="target_setting", targets=only)
                if "count" in entry and not setting_problem("count", vendor["group_settings"]["count"],
                                                            entry["count"]):
                    overrides[group] = entry["count"]
            self.count_overrides[name] = overrides
            required = [key for key, details in vendor["group_settings"].items() if details.get("required")]
            for group in self.groups:
                entry = groups.get(group)
                for key in required:
                    if not isinstance(entry, dict) or key not in entry:
                        bad(("groups",), f"The target `{name}` has no `{key}` for the group `{group}`.",
                            "target_incomplete")

        for index, source in enumerate(value.get("ssh_sources", []) if isinstance(value.get("ssh_sources"), list)
                                       else []):
            try:
                network = ipaddress.ip_network(source, strict=False)
            except (TypeError, ValueError):
                continue
            if network.prefixlen == 0:
                bad(("ssh_sources", index),
                    f"`{source}` lets every address on the internet try to log in over SSH. "
                    "Name the addresses you work from instead.", "ssh_open", WARNING)
        if "private_network" in vendor["settings"]:
            self.check_gateway(name, value, bad)
        if value.get("restart_window"):
            workbench = as_dict(as_dict(as_dict(self.document.get("design")).get("components")).get(cat.WORKBENCH))
            if cat.WORKBENCH not in self.hosted or not workbench.get("managers"):
                bad(("restart_window",), "The management node restarts nothing by itself unless it may drive the "
                    "deployment: add a `workbench` with `managers`, or remove `restart_window` and run `update_os`.")
        if value.get("private_nodes") is True:
            bad(("private_nodes",), "Nodes without a public address are not supported yet; remove `private_nodes`.")
        publish = value.get("publish")
        for component, port in (publish.items() if isinstance(publish, dict) else ()):
            if component not in self.hosted:
                bad(("publish", component), f"`{component}` is published, but no group of the design hosts it.")
            if not (is_int(port) and 1 <= port <= 65535):
                bad(("publish", component), "A port is a number from 1 to 65535.")

    def check_gateway(self, name, value, bad) -> None:
        """A target's private network needs a group whose one node is its
        gateway: not a database node, which would have the others' traffic
        go through it."""
        if not value.get("private_network"):
            if value.get("gateway"):
                bad(("gateway",), "A gateway is one of a private network: name the `private_network` too.")
            if value.get("internet") is False:
                bad(("internet",), "Only the nodes of a private network can be kept off the internet: name the "
                    "`private_network` too, or remove `internet`.")
            return
        named = value.get("gateway")
        if named is not None and not (isinstance(named, str) and named):
            return   # its field says so
        hosting = [group for group, details in self.groups.items() if cat.MONITORING in details["components"]]
        if named is None and len(hosting) != 1:
            bad((), f"The private network of `{name}` needs a gateway: a group with one node. Add one hosting "
                "`monitoring`, or name another as `gateway`." if not hosting else
                f"The groups {quoted(hosting)} host `monitoring`: name the one that is the private network's "
                "`gateway`.", "target_incomplete")
            return
        gateway = named or hosting[0]
        if gateway not in self.groups:
            bad(("gateway",), f"The gateway `{gateway}` is no group of the design.")
            return
        at = ("gateway",) if named else ("private_network",)
        if cat.MARIADB in self.groups[gateway]["components"]:
            bad(at, f"The group `{gateway}` hosts `mariadb`, so it cannot be the gateway: the traffic of the other "
                "nodes would go through a database node.")
            return
        count = self.count_overrides.get(name, {}).get(gateway, self.groups[gateway].get("count"))
        if count != 1:
            bad(at, f"The gateway is one node, and the group `{gateway}` has {count}.")

    def read_ssh_keys(self, design) -> None:
        keys = self.mapping(design, "ssh_keys", ("design",), "The SSH keys")
        good = 0
        for name, value in keys.items():
            problem = ssh_key_problem(value)
            if problem:
                self.add("ssh_key", pointer("design", "ssh_keys", name), f"The SSH key `{name}` {problem}.")
            else:
                good += 1
        needing = [name for name, target in self.targets.items() if cat.VENDORS[target["vendor"]]["ssh_key"]]
        if needing and not good:
            self.add("ssh_key", pointer("design", "ssh_keys"),
                     "Nodes on a cloud vendor need at least one public SSH key, so that someone can log in.",
                     targets=needing)

    def read_layouts(self, doc) -> None:
        layouts = self.mapping(doc, "layouts", (), "The layouts")
        self.unknown_keys(layouts, ("logical", "physical"), ("layouts",), "The layouts")
        if "logical" in layouts:
            self.read_figures(self.mapping(layouts, "logical", ("layouts",), "The logical layout"),
                              ("layouts", "logical"))
        physical = self.mapping(layouts, "physical", ("layouts",), "The physical layouts")
        for target in physical:
            if target not in self.target_names:
                self.add("format", pointer("layouts", "physical", target),
                         f"There is a physical layout for `{target}`, which is no target.")
        for _, layout, path in self.entries(physical, ("layouts", "physical"), "The layout of `{}`"):
            self.read_figures(layout, path)

    def read_figures(self, layout, path) -> None:
        self.unknown_keys(layout, ("figures",), path, "A layout")
        figures = self.mapping(layout, "figures", path, "The figures")
        for _, value, at in self.entries(figures, (*path, "figures"), "The figure `{}`"):
            self.unknown_keys(value, _FIGURE_KEYS, at, "A figure")
            if not (_is_number(value.get("left")) and _is_number(value.get("top"))):
                self.add("format", pointer(*at), "A figure's entry needs `left` and `top` as numbers.")
            for key in ("width", "height"):
                if key in value and not (_is_number(value[key]) and value[key] > 0):
                    self.add("format", pointer(*at, key), f"`{key}` must be a number above 0.")
            if "collapsed" in value and not isinstance(value["collapsed"], bool):
                self.add("format", pointer(*at, "collapsed"), "`collapsed` is true or false.")

    def read_deployments(self, doc) -> None:
        deployments = self.mapping(doc, "deployments", (), "The deployment records")
        for target in deployments:
            if target not in self.target_names:
                self.add("format", pointer("deployments", target),
                         f"There is a deployment record for `{target}`, which is no target.")
        holders = {}
        for target, record, path in self.entries(deployments, ("deployments",), "The deployment record of `{}`"):
            self.unknown_keys(record, _DEPLOYMENT_KEYS, path, "A deployment record")
            deployment_id = record.get("deployment_id")
            if not is_deployment_uuid(deployment_id):
                self.add("format", pointer(*path, "deployment_id"),
                         "The deployment record needs `deployment_id`, a UUID such as "
                         "`3f2b8c1e-9d4a-4b6e-8f0a-1c2d3e4f5a6b`.", targets=[target])
            else:
                holders.setdefault(deployment_id, []).append(target)
            # the vendor, its project and the revision come together, with the first deploy
            for key in (_DEPLOYED_KEYS if set(_DEPLOYED_KEYS) & set(record) else ()):
                if not (isinstance(record.get(key), str) and record[key]):
                    self.add("format", pointer(*path, key), f"The deployment record needs `{key}`.")
            # the public host keys the tool made for the nodes it created, by node
            keys = self.mapping(record, "host_keys", path, "The host keys", targets=[target])
            for node, key in keys.items():
                problem = ssh_key_problem(key)
                if problem is not None:
                    self.add("format", pointer(*path, "host_keys", node), f"The host key of `{node}` {problem}.",
                             targets=[target])
        for targets in holders.values():
            for target in sorted(targets) if len(targets) > 1 else ():
                self.add("deployment_id_twice", pointer("deployments", target, "deployment_id"),
                         f"The targets {quoted(sorted(targets))} hold the same deployment id: a target copied "
                         "with its entry in `deployments`. Each target needs its own; remove the copy's entry "
                         "from the file, and dba.edit_topology or its next deploy gives it a new one.",
                         targets=targets)

    # --- between the parts -------------------------------------------------------

    def check_sets(self) -> None:
        count = len(self.set_names)
        if count != 1:
            self.add("one_set", pointer("design", "sets"),
                     "The design has no database set. Add one." if count == 0 else
                     f"This version takes one database set; the design has {count}.")
        for name in self.sets:
            if not any(cat.MARIADB in g["components"] and g.get("set") == name for g in self.groups.values()):
                self.add("set_needs_nodes", pointer("design", "sets", name),
                         f"No group hosts `mariadb` in the set `{name}`. Add a group of database nodes.")

    def check_groups(self) -> None:
        members_text = " nor ".join(f"`{m}`" for m in cat.SET_MEMBERS)
        for name, group in self.groups.items():
            path = ("design", "groups", name)
            members = [c for c in group["components"] if c in cat.SET_MEMBERS]
            set_name = group.get("set")
            if len(members) > 1:
                self.add("one_kind_per_node", pointer(*path, "components"),
                         f"The group `{name}` hosts {quoted(members)}. A node is a member of its set in one "
                         "way only; put them in separate groups.")
            if members and set_name is None:
                self.add("group_needs_set", pointer(*path),
                         f"The group `{name}` hosts {quoted(members)} and needs the `set` it belongs to.")
            elif members and set_name not in self.set_names:
                self.add("group_needs_set", pointer(*path, "set"),
                         f"The group `{name}` names the set `{set_name}`, which the design does not have.")
            elif not members and set_name is not None:
                self.add("group_needs_set", pointer(*path, "set"),
                         f"The group `{name}` names a set, but hosts neither {members_text}. Remove `set`.")
            kind = self.sets.get(set_name, {}).get("kind")
            for member in members:
                allowed = cat.COMPONENTS[member].get("set_kinds")
                if kind and allowed and kind not in allowed:
                    self.add("garbd_kind", pointer(*path, "components"),
                             f"`{member}` can only be a member of a {quoted(allowed)} set, and the set "
                             f"`{set_name}` is `{kind}`.")

    def counts(self, target=None) -> dict:
        """Each group's node count, as a target gets it."""
        overrides = self.count_overrides.get(target, {})
        return {name: overrides.get(name, group["count"]) for name, group in self.groups.items()}

    def check_counts(self) -> None:
        """The checks on how many nodes there are, per distinct set of counts."""
        variants = {}
        for target in self.targets:
            variants.setdefault(tuple(sorted(self.counts(target).items())), []).append(target)
        if not variants:
            variants[tuple(sorted(self.counts().items()))] = []
        everywhere = len(variants) == 1
        groups_by_set = {}
        for name, group in self.groups.items():
            groups_by_set.setdefault(group.get("set"), []).append(name)
        for counts, targets in variants.items():
            self.check_count_variant(dict(counts), None if everywhere else targets, groups_by_set)

    def check_count_variant(self, counts: dict, targets, groups_by_set: dict) -> None:
        def count_path(group):
            if targets and len(targets) == 1 and group in self.count_overrides.get(targets[0], {}):
                return pointer("targets", targets[0], "groups", group, "count")
            return pointer("design", "groups", group, "count")

        def hosting(group_names, component):
            return sum(counts[g] for g in group_names if component in self.groups[g]["components"])

        where = f" on {quoted(targets)}" if targets else ""
        for set_name, settings in self.sets.items():
            in_set = groups_by_set.get(set_name, [])
            nodes = hosting(in_set, cat.MARIADB)
            arbitrators = hosting(in_set, cat.GARBD)
            path = count_path(in_set[0]) if in_set else pointer("design", "sets", set_name)
            if settings["kind"] == cat.KIND_GALERA and nodes:
                votes = nodes + arbitrators
                if arbitrators > 1:
                    self.add("garbd_kind", path,
                             f"The set `{set_name}` has {arbitrators} arbitrators{where}; it takes one.",
                             targets=targets)
                if votes < 3:
                    self.add("galera_votes", path,
                             f"The Galera set `{set_name}` has {votes} vote(s){where}: {nodes} database "
                             f"node(s) and {arbitrators} arbitrator(s). It needs at least 3 to survive the "
                             "loss of a node. Add a node, or `garbd` on a node of its own.",
                             targets=targets)
                elif votes % 2 == 0:
                    self.add("galera_even_votes", path,
                             f"The Galera set `{set_name}` has {votes} votes{where}. Use an odd number: "
                             f"with {votes}, losing {votes // 2} nodes stops the set, as with {votes - 1}.",
                             WARNING, targets)
            elif settings["kind"] == cat.KIND_ASYNC and nodes == 1:
                self.add("async_nodes", path,
                         f"The set `{set_name}` has one node{where}, so there is no replica to fail over to.",
                         WARNING, targets)
        for name, group in self.groups.items():
            single = [c for c in group["components"] if cat.COMPONENTS[c].get("single")]
            if single and counts[name] != 1:
                self.add("monitoring_once", count_path(name),
                         f"The group `{name}` hosts {quoted(single)}, so it has one node; it has "
                         f"{counts[name]}{where}.", targets=targets)

    def check_components(self) -> None:
        for component, details in cat.COMPONENTS.items():
            if details.get("single"):
                hosting = [name for name, g in self.groups.items() if component in g["components"]]
                if len(hosting) > 1:
                    self.add("monitoring_once", pointer("design", "groups"),
                             f"`{component}` is hosted by {quoted(hosting)}; a deployment runs it on one node.")
        for name, group, component, path in self.placements():
            details = cat.COMPONENTS[component]
            needs = details.get("needs")
            if needs and not self.hosted & set(needs[0]):
                self.add("component_needs", path, f"`{component}` needs {needs[1]} in the topology.")
            partner = details.get("with")
            if partner and partner not in group["components"]:
                self.add("monitoring_once", path,
                         f"`{component}` runs on the node that hosts `{partner}`, and the group `{name}` "
                         f"does not host it.")

    def check_keys(self) -> None:
        if self.download_key:
            return
        for _, _, component, path in self.placements():
            if cat.COMPONENTS[component].get("key"):
                self.add("key_required", path, f"`{component}` needs a registered commercial download key.")
        for name, settings in self.sets.items():
            packages = settings.get("packages", cat.PACKAGES_COMMUNITY)
            if isinstance(packages, str) and cat.PACKAGE_SOURCES.get(packages, {}).get("key"):
                self.add("key_required", pointer("design", "sets", name, "packages"),
                         f"`{packages}` packages need a registered commercial download key.")

    def check_available(self) -> None:
        for name, settings in self.sets.items():
            if settings["kind"] not in self.available_kinds:
                self.add("not_available", pointer("design", "sets", name, "kind"),
                         f"Sets of the kind `{settings['kind']}` cannot be deployed by this version yet.",
                         WARNING)
        reported = set()
        for name, _, component, path in self.placements():
            if component not in self.available_components and component not in reported:
                reported.add(component)
                self.add("not_available", path, f"`{component}` cannot be deployed by this version yet.",
                         WARNING)
            if component == cat.WORKBENCH and component in self.available_components:
                self.check_workbench(name, path)

    def check_workbench(self, group, path) -> None:
        """The Workbench needs a target whose nodes can have it, users, and a node large enough."""
        settings = as_dict(as_dict(as_dict(self.document.get("design")).get("components")).get(cat.WORKBENCH))

        def named(setting) -> list:
            value = settings.get(setting)
            return [user.strip() for user in value if isinstance(user, str)] if isinstance(value, list) else []

        for target, value in self.targets.items():
            if not cat.has_workbench(value["vendor"]):
                self.add("not_available", path, f"`{cat.WORKBENCH}` runs on VMs only: `{target}` is "
                         "deployed without it.", WARNING, [target])
                continue
            if cat.MARIADB in self.groups[group]["components"] and cat.component_package(value["vendor"], cat.WORKBENCH):
                self.add("component_needs", path, f"`{cat.WORKBENCH}` needs a node without `{cat.MARIADB}`: its "
                         "package installs Debian's MariaDB server for its login, which would take over the data "
                         "folder and the port of the set's. Put it, with `monitoring`, in a group of its own.",
                         targets=[target])
            if not settings.get("users"):
                self.add("component_needs", path, f"`{cat.WORKBENCH}` needs the setting `users`: who may sign in.",
                         targets=[target])
            reserved = [user for user in named("users") if user in cat.WORKBENCH_RESERVED_USERS]
            if reserved:
                self.add("component_needs", pointer("design", "components", cat.WORKBENCH, "users"),
                         f"The Workbench's node has accounts or groups named {quoted(reserved)} of its own: such a "
                         "user could not sign in. Choose another name.", targets=[target])
            strangers = [user for user in named("managers") if user not in named("users")]
            if strangers:
                self.add("component_needs", pointer("design", "components", cat.WORKBENCH, "managers"),
                         f"{quoted(strangers)} cannot manage from the Workbench without signing in to it: name them "
                         "in `users` too.", targets=[target])
            entry = as_dict(as_dict(value.get("groups")).get(group))
            memory = re.fullmatch(r"\d+c-(\d+)g", str(entry.get("size")))
            if memory and int(memory[1]) < cat.WORKBENCH_MEMORY_GB:
                self.add("workbench_size", pointer("targets", target, "groups", group, "size"),
                         f"The Workbench needs {cat.WORKBENCH_MEMORY_GB} GB of memory or more, about 1.3 GB per user "
                         f"at work: `{entry['size']}` is too small.", WARNING, [target])
            disk = entry.get("disk_gb")
            if is_int(disk) and disk < cat.WORKBENCH_DISK_GB:
                self.add("workbench_size", pointer("targets", target, "groups", group, "disk_gb"),
                         f"The Workbench needs a disk of {cat.WORKBENCH_DISK_GB} GB or more.", WARNING, [target])


def is_version(value) -> bool:
    """Whether a value is a server version as a set takes it: ``11.8`` or ``11.8.10``."""
    return isinstance(value, str) and bool(_VERSION.fullmatch(value))


def validate(document: dict, *, download_key: bool = False,
             available_kinds=None, available_components=None, published=None) -> list:
    """The findings on a topology document; empty for one without any.

    Args:
        document (dict): The document, as read from its file.
        download_key (bool): Whether a commercial download key is registered.
        available_kinds: The kinds this version can deploy;
            ``catalogue.AVAILABLE_KINDS`` by default.
        available_components: The components it can deploy;
            ``catalogue.AVAILABLE_COMPONENTS`` by default.
        published: The ``major.minor.patch`` releases server packages are
            published for, which a set's ``version`` must name or be the
            series of. None (the default) checks nothing.

    Returns:
        list: The findings, as the module's docstring describes them.
    """
    if not isinstance(document, dict):
        return [{"code": "format", "path": "", "severity": ERROR,
                 "message": "A topology document is a JSON object."}]
    return _Checker(
        document,
        download_key,
        cat.AVAILABLE_KINDS if available_kinds is None else frozenset(available_kinds),
        cat.AVAILABLE_COMPONENTS if available_components is None else frozenset(available_components),
        published,
    ).run()


def blocking(findings: list, target: str) -> list:
    """The errors that keep a target from being deployed: those of every
    target, and those naming it."""
    return [f for f in findings if f["severity"] == ERROR and ("targets" not in f or target in f["targets"])]


def deployable(findings: list, target: str) -> bool:
    """Whether no error keeps a target from being deployed."""
    return not blocking(findings, target)
