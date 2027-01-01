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

"""The provisioner of a container target (dba_plugin/docs/topology-manager-contract.md,
section 9.2; topology-manager-analysis.md, section 6).

:class:`ContainerProvider` is the :class:`provider.NodeProvider` of the
``container`` vendor, which the vendor names as its ``node_provider``. It
works through the vendor contract as the cloud provisioner does - the
vendor's object types are ``networking``, ``volumes`` and ``containers`` -
so finding a deployment's objects by label, applying a plan, listing its
resources and destroying it are the cloud provisioner's own code. What
differs is what a target asks for, and so the plan:

* one network ``<topology>-<target>``;
* per node a node container (:mod:`.layout`), from the node image of the
  set's release (:mod:`.images`), attached to the network under its name,
  publishing the target's ``publish`` ports, and with a data volume
  ``<node>-data`` where it hosts a database server;
* the node image, built where the engine lacks it, as a change of its own
  that ``apply`` makes first.

Nothing on the user's own engine is billed, so no change is. Labels on a
Docker object cannot change, so a new design revision relabels nothing: the
store's record holds the revision deployed, as it does for every target. A
node container whose ports or volumes differ from what the file asks for
is created again - it holds no data. A series stands for the newest release
of it a server of the deployment runs, so that a node added later runs what
the others run; a release published since is the upgrade action's, which
makes each member's ``mariadb`` container again from the new release's node
image and keeps the node container, and with it the node's address.

Preflight (:mod:`.preflight`) runs with every plan; what it finds goes into
the plan's ``blocked``. The deployment lock stays in the store
(contract section 10.2): a container deployment belongs to one machine.
"""

# cSpell:ignore mysqlsh MariaDB

import hashlib
import os
from typing import Optional
from dba_plugin.dba_core.lib import object_types as types, provider as provider_lib, server_packages
from dba_plugin.dba_core.lib.access.container import ContainerAccess
from dba_plugin.dba_core.lib.container import engine as engine_lib, images, layout, preflight
from dba_plugin.dba_core.lib.general import DbaError, as_dict, is_int, quoted
from dba_plugin.dba_core.lib.topology import catalogue as cat
from dba_plugin.dba_core.lib.topology import document as doc_lib

# A change that is no vendor object: the node image, built before the rest.
IMAGE = provider_lib.IMAGE


class ContainerChange(provider_lib.Change):
    """A change on the user's container engine: never billed."""

    @property
    def billed(self) -> bool:
        return False

    @property
    def keeps_volumes(self) -> bool:
        """A node container made again mounts the volumes it had."""
        return self.op == provider_lib.OP_REPLACE

    def as_dict(self) -> dict:
        answer = super().as_dict()
        answer.pop("price_hint", None)
        return answer


def _host_ports(document: dict, target: str, nodes: list, held=None, current=None) -> tuple:
    """The host ports the target's ``publish`` maps to the nodes, and what
    it asks for that cannot be published yet.

    The nodes hosting a component get its port one after the other: the
    first ``publish.<component>``, the next one more, and so on; a target
    naming no ``publish`` gets :data:`catalogue.DEFAULT_PUBLISH`. A port
    ``held(port)`` says a program of this machine holds is passed over for
    the next free one, and the plan says so. A node keeps the port its
    container publishes already (``current``, ``{node: {container port:
    host port}}``) where that is still free to it, so that a port given up
    later does not move it - and restart its server.

    Returns:
        tuple: ``{node: {container port: host port}}``, ``{host port: what}``
        and the ``not_applied`` entries.
    """
    by_node, used, not_applied = {}, {}, []
    publish = as_dict(document["targets"][target].get("publish", cat.DEFAULT_PUBLISH))
    for component, port in sorted(publish.items()):
        inner = layout.COMPONENT_PORTS.get(component)
        hosting = [node for node, components in nodes if component in components]
        if inner is None:
            not_applied.append({"what": "publish", "name": component, "message": (
                f"`{component}` is not published: its port comes with the component.")})
            continue
        candidate = port
        for offset, node in enumerate(hosting):
            wanted = port + offset
            kept = as_dict(as_dict(current).get(node)).get(str(inner))
            if is_int(kept) and kept >= port and kept not in used:
                candidate = kept
            else:
                kept = None
                candidate = max(candidate, wanted)
                while candidate in used or (held is not None and held(candidate)):
                    candidate += 1
            if kept is not None and kept != wanted:
                not_applied.append({"what": "publish", "name": f"{node}/{component}", "message": (
                    f"`{component}` of {node} stays on the host port {kept}, where it was published before.")})
            elif candidate != wanted:
                why = (f"is taken by {used[wanted]}" if wanted in used else "is held by a program on this machine")
                not_applied.append({"what": "publish", "name": f"{node}/{component}", "message": (
                    f"The host port {wanted} {why}: `{component}` of {node} is published on {candidate}.")})
            by_node.setdefault(node, {})[str(inner)] = candidate
            used[candidate] = f"`{component}` of {node}"
            candidate += 1
    return by_node, used, not_applied


class ContainerProvider(provider_lib.NodeProvider):
    """A container deployment's objects and nodes, over the container vendor.

    Args:
        vendor (Vendor): The container vendor, whose ``engine`` is the
            engine's client; closed by its owner, not here.
        deployment_id (str): The deployment's id, its ``dba_deployment`` label.
    """

    @property
    def engine(self):
        """The container engine's client, the vendor's."""
        return self.vendor.engine

    def capabilities(self) -> frozenset:
        """Data volumes that outlive a node's containers and node access over
        the engine's API; no firewall, no spreading across hosts and no SSH
        keys on one machine's engine."""
        return frozenset({provider_lib.CAP_VOLUMES, provider_lib.CAP_NODE_ACCESS, provider_lib.CAP_CLIENT})

    # --- The plan -----------------------------------------------------------------------

    def plan(self, document: dict, target: str, remove_nodes=None) -> provider_lib.Plan:
        """What creates and deletes the containers, volumes and network of a
        file's target, compared with those carrying the deployment's label,
        and what keeps the engine from hosting them.

        Args:
            document (dict): The topology document.
            target (str): The target, on the container vendor.
            remove_nodes (list): Node names to remove where a group's count
                went down; the highest indexes without them.

        Raises:
            DbaError: The document cannot be deployed to the target, or
                ``remove_nodes`` does not match the counts.
            EngineUnreachable: The engine does not answer.
        """
        self._check_target(document, target)
        remove_nodes = remove_nodes or []
        existing = self.resources()
        containers = existing.get(types.CONTAINERS, [])
        node_containers = [obj for obj in containers if _is_node_container(obj)]
        unknown = sorted(set(remove_nodes) - {obj["name"] for obj in node_containers})
        prefix = f"{document['name']}-{target}"
        if unknown:
            raise DbaError(f"`remove_nodes` names {quoted(unknown)}, which `{prefix}` does not have.")

        nodes = self._wanted_nodes(document, target, node_containers, remove_nodes)
        current = {obj["name"]: (obj.get("properties") or {}).get("ports") or {} for obj in node_containers}
        ports, used, not_applied = _host_ports(document, target, [(n["node"], n["components"]) for n in nodes],
                                               self._held(containers), current)
        engine = preflight.check(
            self.engine, server_nodes=sum(1 for n in nodes if cat.MARIADB in n["components"]),
            other_nodes=sum(1 for n in nodes if cat.MARIADB not in n["components"]), ports=used,
            own={obj["id"] for obj in containers},
            monitoring_nodes=sum(1 for n in nodes if cat.MONITORING in n["components"]),
            agent_nodes=sum(1 for n in nodes if cat.AGENT in n["components"]))
        blocked = list(engine.problems)
        image = arbiter = None
        if engine.platform is not None:
            try:
                image = images.node_image(self._release(document, containers, engine.platform), engine.platform)
            except DbaError as e:
                blocked.append({"what": "server_package", "message": str(e)})

        # an arbitrator's node keeps the garbd it has, whatever the package repository holds now
        have = {obj["name"]: (obj.get("properties") or {}).get("image") for obj in node_containers}
        arbiters = [n["node"] for n in nodes if cat.GARBD in n["components"]]
        tags = {name: have[name] for name in arbiters
                if images.is_arbiter(have.get(name)) and self.engine.image(have[name]) is not None}
        without = [name for name in arbiters if name not in tags]
        if without and engine.platform is not None:
            try:
                arbiter = images.arbiter_image(engine.platform)
            except DbaError as e:
                blocked.append({"what": "garbd_package", "message": str(e)})
            if arbiter is not None:
                tags.update(dict.fromkeys(without, arbiter.tag))
        changes = []
        for item, title in ((image, "The node image"), (arbiter, "The image of the arbitrator's node")):
            if item is None or self.engine.image(item.tag) is not None:
                continue
            changes.append(ContainerChange(
                provider_lib.OP_CREATE, IMAGE, item.tag,
                {"version": item.version, "platform": item.platform},
                f"{title}: {images.BASE_IMAGE} with {item.what} for {item.platform}, built on the engine."))
        wanted = self._wanted(document, target, prefix, nodes, ports, image, tags)
        changes += self._diff_containers(wanted, existing, {n["node"] for n in nodes}, not_applied)
        return provider_lib.Plan(changes, not_applied, blocked)

    def _held(self, containers: list):
        """Whether a program of this machine holds a host port - asked only
        of an engine on this machine, and never of a port the deployment's
        own containers publish (the engine holds those for them)."""
        if not preflight.is_local(self.engine.endpoint):
            return None
        own = {port for obj in containers for port in ((obj.get("properties") or {}).get("ports") or {}).values()}
        return lambda port: port not in own and preflight.host_port_held(port)

    @staticmethod
    def _release(document: dict, containers: list, platform: str) -> str:
        """The server release of the set the nodes serve (one set in version
        1): an exact version as it is; for a series, the newest release of
        it a server of the deployment runs - so a node added later gets what
        the others run, not a release published since, which the upgrade
        action brings - else its newest published release."""
        sets = as_dict(document["design"].get("sets"))
        version = str(as_dict(next(iter(sets.values()), {})).get("version"))
        major, minor, patch = server_packages.parse_version(version)
        if patch is None:
            running = server_packages.newest_of_series(f"{major}.{minor}", [
                images.release_of((obj.get("properties") or {}).get("image")) for obj in containers
                if obj["labels"].get(layout.LABEL_COMPONENT) == cat.MARIADB])
            if running:
                return running
        return images.release(version, platform)

    def _wanted_nodes(self, document: dict, target: str, node_containers: list, remove_nodes: list) -> list:
        """The nodes the file asks for, by group and index: each ``{node,
        group, index, set, components}``."""
        counts = doc_lib.group_counts(document, target)
        prefix = f"{document['name']}-{target}"
        nodes = []
        for group, details in document["design"]["groups"].items():
            have = sorted(index for index in (provider_lib.node_index(obj["name"]) for obj in node_containers
                                              if obj["labels"].get(provider_lib.LABEL_GROUP) == group)
                          if index is not None)
            for index in self._indexes(group, f"{prefix}-{group}", counts[group], have, remove_nodes):
                nodes.append({"node": f"{prefix}-{group}-{index}", "group": group, "index": index,
                              "set": details.get("set"), "components": list(details.get("components") or []),
                              "existing": index in have})
        return nodes

    def _wanted(self, document: dict, target: str, prefix: str, nodes: list, ports: dict, image, tags: dict) -> list:
        """The vendor objects the file asks for, as the changes creating them;
        ``tags`` names the images of the nodes that have another than the
        node image."""
        labels = {provider_lib.LABEL_DEPLOYMENT: self.label, provider_lib.LABEL_TOPOLOGY: document["name"],
                  provider_lib.LABEL_TARGET: target,
                  provider_lib.LABEL_DESIGN: doc_lib.design_revision(document, target)}
        wanted = [ContainerChange(provider_lib.OP_CREATE, types.NETWORKING, prefix,
                                  {"name": prefix, "labels": labels}, "The deployment's network.")]
        for node in nodes:
            name = node["node"]
            node_labels = {**labels, provider_lib.LABEL_GROUP: node["group"], provider_lib.LABEL_NODE: name,
                           provider_lib.LABEL_COMPONENTS: ".".join(node["components"])}
            if node["set"]:
                node_labels[provider_lib.LABEL_SET] = node["set"]
            settings = {"name": name, "image": tags.get(name) or (image.tag if image is not None else None),
                        "network": prefix,
                        "labels": node_labels}
            # the TLS volume for every member component (mariadb, garbd): it reaches their own containers
            # only as a volume of the node container; the data volume for the database server only
            volumes = [(layout.data_volume(name), layout.DATA_DIR, "data volume")] \
                if cat.MARIADB in node["components"] else []
            if set(cat.SET_MEMBERS) & set(node["components"]):
                volumes.append((layout.tls_volume(name), layout.TLS_MOUNT, "TLS volume"))
            if cat.MONITORING in node["components"]:
                volumes.append((layout.monitoring_volume(name), layout.MONITORING_DIR, "monitoring volume"))
            if volumes:
                settings["volumes"] = [f"{volume}:{mount}" for volume, mount, _ in volumes]
                for volume, _, what in volumes:
                    wanted.append(ContainerChange(provider_lib.OP_CREATE, types.VOLUMES, volume,
                                                  {"name": volume, "labels": node_labels},
                                                  f"The {what} of {name}.", node["group"], name))
            if ports.get(name):
                settings["ports"] = ports[name]
            reason = (f"A node of the group `{node['group']}`." if not node["existing"] else
                      f"The node {name} of the group `{node['group']}`.")
            wanted.append(ContainerChange(provider_lib.OP_CREATE, types.CONTAINERS, name, settings, reason,
                                          node["group"], name))
        return wanted

    @staticmethod
    def _diff_containers(wanted: list, existing: dict, nodes: set, not_applied: list) -> list:
        """The changes that make what exists what the file asks for."""
        found = {(object_type, obj["name"]): obj for object_type, objects in existing.items() for obj in objects}
        changes = []
        for item in wanted:
            obj = found.get((item.object_type, item.name))
            if obj is None:
                changes.append(item)
                continue
            if item.object_type != types.CONTAINERS:
                continue
            properties = obj.get("properties") or {}
            differs = [what for what, have, want in (
                ("published ports", properties.get("ports") or {}, item.settings.get("ports") or {}),
                ("volumes", sorted(properties.get("volumes") or []), sorted(item.settings.get("volumes") or [])),
            ) if have != want]
            if images.is_arbiter(item.settings.get("image")) and not images.is_arbiter(properties.get("image")):
                differs.append("installed programs")   # made before there was a garbd package
            if differs:
                changes.append(ContainerChange(
                    provider_lib.OP_REPLACE, item.object_type, item.name, item.settings,
                    f"The {' and '.join(differs)} of {item.name} differ from the file's: its node container is "
                    "created again, its volumes kept.", item.group, item.node, obj["id"]))

        names = {(item.object_type, item.name) for item in wanted}
        for object_type in reversed(provider_lib.ORDER):
            for obj in existing.get(object_type, []):
                if (object_type, obj["name"]) in names:
                    continue
                node = obj["labels"].get(provider_lib.LABEL_NODE)
                if object_type == types.VOLUMES:
                    not_applied.append({"what": "volume", "name": obj["name"], "message": (
                        f"{obj['name']} is kept with its data: a node it belonged to is gone. "
                        "dba.run_action's delete with delete_data deletes it.")})
                    continue
                if object_type == types.CONTAINERS and obj["labels"].get(layout.LABEL_COMPONENT) and node in nodes:
                    continue  # a component's container, which the engine looks after
                changes.append(ContainerChange(provider_lib.OP_DELETE, object_type, obj["name"], {},
                                               f"The file no longer asks for {obj['name']}.",
                                               obj["labels"].get(provider_lib.LABEL_GROUP), node, obj["id"]))
        return changes

    # --- Applying a plan ----------------------------------------------------------------

    def apply(self, changes: list, task) -> None:
        """Builds the node image where the plan asks for it, then makes the
        other changes as the cloud provisioner does. Safe to repeat.

        Args:
            changes (list): The plan's changes.
            task: The task the work runs in: its messages report each change.

        Raises:
            DbaError: The image cannot be built, or the engine refused a
                change; what was done stays done, and applying the plan
                again completes it.
        """
        for change in changes:
            if change.object_type == IMAGE:
                task.message(f"Preparing the node image {change.name}.")
                kind = images.ArbiterImage if images.is_arbiter(change.name) else images.NodeImage
                images.ensure(self.engine, kind(change.settings["version"], change.settings["platform"], "",
                                                change.name), log=task.message)
        super().apply([change for change in changes if change.object_type != IMAGE], task)

    # --- What exists ------------------------------------------------------------------

    def nodes(self) -> list:
        """The deployment's nodes, by group and index: its node containers,
        as :class:`provider.Node`."""
        containers = self.vendor.list_objects(types.CONTAINERS, {provider_lib.LABEL_DEPLOYMENT: self.label})
        # a node container keeps the labels it was made with: whether its node hosts a monitoring component,
        # which comes and goes without it, is told by that component's containers
        hosting = {}
        for obj in containers:
            part = cat.monitoring_component(obj["labels"].get(layout.LABEL_COMPONENT))
            if part is not None and not obj["labels"].get(layout.LABEL_OFFLINE):
                hosting.setdefault(obj["labels"].get(provider_lib.LABEL_NODE), set()).add(part)
        nodes = [self._container_node(obj, hosting) for obj in containers if _is_node_container(obj)]
        return sorted(nodes, key=lambda node: (str(node["group"]), node["index"] or 0))

    def _container_node(self, obj: dict, hosting: dict) -> provider_lib.Node:
        labels = obj["labels"]
        name = labels.get(provider_lib.LABEL_NODE) or obj["name"]
        addresses = self.vendor.addresses(types.CONTAINERS, obj)
        components = [c for c in str(labels.get(provider_lib.LABEL_COMPONENTS) or "").split(".")
                      if c and c not in cat.MONITORING_COMPONENTS]
        components += [c for c in cat.MONITORING_COMPONENTS if c in hosting.get(name, ())]
        return provider_lib.Node(
            name=name, id=obj["id"], group=labels.get(provider_lib.LABEL_GROUP),
            index=provider_lib.node_index(name), set=labels.get(provider_lib.LABEL_SET) or None,
            components=components,
            private_address=addresses["private"], public_address=addresses["public"], state=obj["state"],
            labels=labels)

    def endpoints(self, nodes: list, access=None, states=None) -> list:
        """Where Grafana is reached: its published port on the engine's machine."""
        found = []
        if not any(cat.MONITORING in node["components"] for node in nodes):
            return found
        for obj in self.vendor.list_objects(types.CONTAINERS, {provider_lib.LABEL_DEPLOYMENT: self.label}):
            port = as_dict((obj.get("properties") or {}).get("ports")).get(
                str(layout.COMPONENT_PORTS[cat.MONITORING])) if _is_node_container(obj) else None
            if port:
                found.append({"component": cat.MONITORING, "url": f"http://127.0.0.1:{port}/", "purpose": "dashboards"})
        return found

    def prepare(self, task, stages, sets: dict, nodes, new=None) -> list:
        """Nothing: the nodes' images hold the server and the arbitrator."""
        return []

    def server_install(self) -> provider_lib.ServerInstall:
        """The node image of a release on the engine, and each member's
        ``mariadb`` container made again from it."""
        return ContainerServerInstall(self.engine)

    def client(self, tool: str) -> provider_lib.ToolClient:
        """A one-off container on the deployment's network per client run."""
        return ContainerToolClient(self.engine, tool)

    def shared_lock(self) -> str:
        """One per engine: two deployments planning at once would pick the
        same free host ports."""
        return "container-engine-" + hashlib.sha256(self.engine.endpoint.url.encode("utf-8")).hexdigest()[:16]

    def node_lock(self, nodes: list, sets, avoid=()) -> None:
        """None: the store keeps a container deployment's lock, since the
        deployment belongs to one machine (contract section 10.2)."""
        return None

    def access(self, node) -> ContainerAccess:
        """Node access to a container node, over the engine's API."""
        labels = {key: value for key, value in node["labels"].items()
                  if key in provider_lib.LABELS or key == layout.LABEL_MANAGED}
        labels[layout.LABEL_MANAGED] = layout.MANAGED
        return ContainerAccess(node, self.engine, labels)


class ContainerServerInstall(provider_lib.ServerInstall):
    """On containers: a node image per release, built once per engine, and
    the release a member runs is its ``mariadb`` container's image."""

    def __init__(self, engine):
        self.engine = engine
        self._platform = None

    def _image(self, release: str) -> images.NodeImage:
        if self._platform is None:
            self._platform = images.platform_of((self.engine.info() or {}).get("Architecture"))
        return images.node_image(release, self._platform)

    def installed(self, access) -> Optional[str]:
        return images.release_of(access.image(cat.MARIADB))

    def outdated(self, access) -> bool:
        """A node image rebuilt for the release - its tag's digest covers
        the Dockerfile and the package - is a newer build of it. Not where
        the release is published no more: there is nothing to go to."""
        image = access.image(cat.MARIADB)
        release = images.release_of(image)
        if release is None:
            return False
        try:
            return image != self._image(release).tag
        except DbaError:
            return False

    def stage(self, access, release: str, task) -> bool:
        return images.ensure(self.engine, self._image(release), log=task.message)

    def switch(self, access, release: str) -> bool:
        return access.use_image(cat.MARIADB, self._image(release).tag)


def _is_node_container(obj: dict) -> bool:
    """Whether a container of the deployment is a node container: neither a
    component's nor a client's, which carry the node's labels."""
    labels = obj["labels"]
    return not any(labels.get(label) for label in (layout.LABEL_COMPONENT, layout.LABEL_CLIENT,
                                                   layout.LABEL_BENCHMARK_CLIENT))


# A client's working directory, holding the files it is given.
_CLIENT_DIR = "/tmp"


class ContainerToolClient(provider_lib.ToolClient):
    """A client on containers: a one-off container of the tool's image
    (:func:`images.client_image`) on the network of the member it runs
    near, carrying the deployment's labels, so that one left behind goes
    with the deployment."""

    def __init__(self, engine, tool: str):
        self.engine = engine
        self.tool = tool
        self._image = None

    def prepare(self, task) -> bool:
        self._image, built = images.ensure_client(self.engine, self.tool, log=task.message)
        return built

    def run(self, near, argv: list, *, stdin: bytes, timeout: float, files: dict) -> tuple:
        node = self.engine.container(near.node["name"])
        networks = list(((node or {}).get("NetworkSettings") or {}).get("Networks") or {})
        if not networks:
            raise DbaError(f"The node `{near.node['name']}` has no container on a network.")
        if self._image is None:
            raise DbaError("The client is not prepared.")
        body = {"Image": self._image, "Cmd": list(argv), "WorkingDir": _CLIENT_DIR,
                "Labels": {**near.labels, layout.LABEL_CLIENT: self.tool},
                "HostConfig": {"NetworkMode": networks[0], "Init": True}}
        return self.engine.run_once(f"{near.node['name']}-{self.tool}-{os.urandom(3).hex()}", body, stdin=stdin,
                                    timeout=timeout,
                                    files=[(_CLIENT_DIR, engine_lib.single_file_tar(n, d)) for n, d in files.items()])
