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

"""The container vendor: the user's own container engine - Docker, Podman,
colima, Rancher Desktop - as a vendor of the dba plugin.

Its object types are ``containers``, ``volumes`` and ``networking``, in the
feature set ``Containers``. It needs no API key and has no projects: the
engine is found as the Docker CLI finds it, or named with ``endpoint``
(:func:`dba_plugin.dba_core.lib.container.engine.discover`).

It lists only what the dba plugin made - objects carrying the
``dba_managed`` label it puts on everything it creates - so no container,
volume or network of another program is ever listed, changed or deleted
through it. Docker objects keep the labels they were created with, so none
of the types is updated.

A topology's container target is provisioned by
:class:`~dba_plugin.dba_core.lib.container.provider.ContainerProvider`, its
``node_provider``.
"""

# cSpell:ignore mysqlsh MariaDB colima podman

import re
from datetime import datetime, timezone

from dba_plugin.dba_core.lib import object_types as types, vendor as vendor_lib, vendors
from dba_plugin.dba_core.lib.container import engine as engine_lib, layout
from dba_plugin.dba_core.lib.container.provider import ContainerProvider
from dba_plugin.dba_core.lib.general import DbaError, SettingError

# What a container's status is called, by the engine's state: the words
# vendor_lib.state_of reads.
_STATUSES = {"running": "running", "created": "stopped", "paused": "stopped", "restarting": "restarting",
             "removing": "deleting", "dead": "failed"}
_EXITED = re.compile(r"Exited \((\d+)\)")
# Where published ports listen: this machine only, so a database is never
# reachable from the network the machine is on.
HOST_IP = "127.0.0.1"
# What vendor_settings may not set in a container's create body: the host
# side - privileges, bind mounts, devices - and the labels that mark what
# the plugin made. The settings give those, checked.
_RESERVED = frozenset({"HostConfig", "Labels", "NetworkingConfig"})


def _status(state: str, exit_code) -> str:
    if state == "exited":   # 143: ended by the SIGTERM a stop sends
        return "failed" if exit_code not in (None, 0, 143) else "stopped"
    return _STATUSES.get(state, state or "unknown")


def _created(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return value


def _published(ports) -> dict:
    """Published ports as the containers type's ``ports`` setting has them:
    the container's port to the host's."""
    found = {}
    if isinstance(ports, dict):  # a container's details: HostConfig.PortBindings
        for inner, bindings in ports.items():
            for binding in bindings or ():
                if binding.get("HostPort"):
                    found[inner.split("/")[0] if inner.endswith("/tcp") else inner] = int(binding["HostPort"])
    else:  # a listing's Ports
        for port in ports or ():
            if port.get("PublicPort") and port.get("IP") in (None, "", "0.0.0.0", HOST_IP):
                inner = str(port["PrivatePort"]) + ("" if port.get("Type") in (None, "tcp") else f"/{port['Type']}")
                found[inner] = int(port["PublicPort"])
    return found


def container_object(found: dict) -> dict:
    """A container as the vendor contract makes objects, from the engine's
    listing of it or its details."""
    details = "State" in found and isinstance(found["State"], dict)
    labels = (found.get("Config") or {}).get("Labels") if details else found.get("Labels")
    if details:
        state = found["State"].get("Status")
        exit_code = found["State"].get("ExitCode")
        name = str(found.get("Name") or "").lstrip("/")
        image = (found.get("Config") or {}).get("Image")
        ports = _published((found.get("HostConfig") or {}).get("PortBindings"))
    else:
        state = found.get("State")
        match = _EXITED.search(str(found.get("Status") or ""))
        exit_code = int(match.group(1)) if match else None
        name = ((found.get("Names") or [""])[0]).lstrip("/")
        image = found.get("Image")
        ports = _published(found.get("Ports"))
    networks = ((found.get("NetworkSettings") or {}).get("Networks") or {})
    addresses = {network: settings.get("IPAddress") for network, settings in networks.items()
                 if settings and settings.get("IPAddress")}
    volumes = sorted(f"{mount['Name']}:{mount['Destination']}" for mount in found.get("Mounts") or ()
                     if mount.get("Type") == "volume" and mount.get("Name"))
    return vendor_lib.make_object(
        types.CONTAINERS, found.get("Id"), name, _status(state, exit_code), None, labels,
        _created(found.get("Created")), "container", image=image, ipv4=next(iter(addresses.values()), None), networks=addresses or None,
        ports=ports or None, volumes=volumes or None)


def volume_object(found: dict) -> dict:
    """A volume as the vendor contract makes objects; its name is its id."""
    return vendor_lib.make_object(types.VOLUMES, found.get("Name"), found.get("Name"), vendor_lib.STATUS_ACTIVE, None,
                                  found.get("Labels"), found.get("CreatedAt"), "volume", driver=found.get("Driver"))


def network_object(found: dict) -> dict:
    """A network as the vendor contract makes objects."""
    subnets = [entry.get("Subnet") for entry in ((found.get("IPAM") or {}).get("Config") or ()) if entry.get("Subnet")]
    return vendor_lib.make_object(types.NETWORKING, found.get("Id"), found.get("Name"), vendor_lib.STATUS_ACTIVE,
                                  None, found.get("Labels"), found.get("Created"), "network",
                                  driver=found.get("Driver"), ip_range=subnets[0] if subnets else None)


@vendors.register
class ContainerEngine(vendor_lib.Vendor):
    """The user's container engine.

    Args:
        api_key (str): Not used: the engine needs none.
        project (str): Not used: the engine has no projects.
        organization (str): Not used.
        endpoint (dict): Where the engine is, ``{"url"}`` (a target's
            ``endpoint``); found as the Docker CLI finds it without one.
        labels (dict): Labels put on everything created, besides its own:
            a test run's mark.
    """

    name = "container"
    display_name = "Container engine"
    feature_sets = (types.CONTAINERS_SET,)
    native_projects = True
    api_key_required = False
    node_provider = ContainerProvider
    create_settings = {
        types.CONTAINERS: {"required": ("name", "image")},
        types.VOLUMES: {"supported": ()},
        types.NETWORKING: {"supported": ()},
    }
    settings_groups = {"image": {"caption": "Image", "description": "The image the container runs."}}

    def __init__(self, api_key=None, project=None, organization=None, endpoint=None, labels=None):
        super().__init__(api_key=api_key, project=project, organization=organization, endpoint=endpoint)
        self.labels = dict(labels or {})

    def create_client(self):
        """The engine's client, at the endpoint found."""
        return engine_lib.EngineClient(engine_lib.discover((self.endpoint or {}).get("url")), labels=self.labels)

    @property
    def engine(self):
        """The engine's client, made at first use."""
        return self.client

    @staticmethod
    def _managed(labels=None) -> dict:
        """A label filter, or labels, with the mark of what the plugin made."""
        return {**(labels or {}), layout.LABEL_MANAGED: layout.MANAGED}

    # --- Containers ----------------------------------------------------------------------

    def _list_containers(self, labels=None) -> list:
        return [container_object(found) for found in self.engine.containers(self._managed(labels))]

    def _status_containers(self, obj: dict) -> dict:
        found = self.engine.container(obj["id"])
        if found is None or (found.get("Config") or {}).get("Labels", {}).get(layout.LABEL_MANAGED) != layout.MANAGED:
            raise vendor_lib.ObjectNotFound(f"There is no container with the id '{obj['id']}' at {self.display_name}.")
        return container_object(found)

    def _addresses_containers(self, obj: dict) -> dict:
        return {"public": None, "private": (obj.get("properties") or {}).get("ipv4")}

    def _create_containers(self, settings) -> dict:
        settings = self.check_create_settings(types.CONTAINERS, settings)
        name, image, network = settings["name"], settings["image"], settings.get("network")
        reserved = sorted(_RESERVED & set(settings.get("vendor_settings") or {}))
        if reserved:
            raise SettingError(f"vendor_settings may not set {', '.join(reserved)}: the container's host side "
                               "and labels come from its settings.", "vendor_settings")
        volumes = [str(volume).partition(":")[::2] for volume in vendor_lib.as_list(settings.get("volumes"))]
        self._require_managed_volumes([source for source, _ in volumes])
        if self.engine.image(image) is None:
            self.engine.pull(image)
        host_config = {"Init": True, "RestartPolicy": {"Name": "unless-stopped"}}
        body = {"Image": image, "Labels": self._managed(settings.get("labels")), "HostConfig": host_config}
        if settings.get("command"):
            body["Cmd"] = list(vendor_lib.as_list(settings["command"]))
        if network and network.startswith("container:"):
            host_config["NetworkMode"] = network
        else:
            body["Hostname"] = name
            if network:
                host_config["NetworkMode"] = network
                body["NetworkingConfig"] = {"EndpointsConfig": {network: {"Aliases": [name]}}}
        if volumes:
            host_config["Mounts"] = [{"Type": "volume", "Source": source, "Target": target}
                                     for source, target in volumes]
        ports = settings.get("ports") or {}
        if ports:
            inner = {key if "/" in key else f"{key}/tcp": value for key, value in ports.items()}
            body["ExposedPorts"] = {key: {} for key in inner}
            host_config["PortBindings"] = {key: [{"HostIp": HOST_IP, "HostPort": str(value)}]
                                           for key, value in inner.items()}
        body.update(settings.get("vendor_settings") or {})
        container = self.engine.create_container(name, body)
        try:
            self.engine.start(container)
        except DbaError:
            # a container that cannot start is not left behind half made
            self.engine.remove_container(container)
            raise
        return container_object(self.engine.container(container))

    def _require_managed_volumes(self, names: list) -> None:
        """Refuses a volume the plugin did not make: the engine would mount
        another program's data, or make a volume nothing lists or deletes."""
        for source in names:
            found = self.engine.volume(source)
            if found is None or (found.get("Labels") or {}).get(layout.LABEL_MANAGED) != layout.MANAGED:
                raise SettingError(f"The volume `{source}` is not one the dba plugin made; create it first.",
                                   "volumes")

    def _delete_containers(self, obj: dict) -> dict:
        self.engine.remove_container(obj["id"])
        return {"status": "deleted"}

    def _free_to_create_containers(self, settings) -> bool:
        return True

    def _free_containers(self, obj) -> bool:
        return True

    # --- Volumes ---------------------------------------------------------------------------

    def _list_volumes(self, labels=None) -> list:
        return [volume_object(found) for found in self.engine.volumes(self._managed(labels))]

    def _create_volumes(self, settings) -> dict:
        settings = self.check_create_settings(types.VOLUMES, settings)
        if self.engine.volume(settings["name"]) is not None:
            # the engine would answer with the volume there, without our labels
            raise DbaError(f"The container engine has a volume `{settings['name']}` already.")
        return volume_object(self.engine.create_volume(settings["name"], self._managed(settings.get("labels"))))

    def _delete_volumes(self, obj: dict) -> dict:
        self.engine.remove_volume(obj["name"])
        return {"status": "deleted"}

    def _free_to_create_volumes(self, settings) -> bool:
        return True

    def _free_volumes(self, obj) -> bool:
        return True

    # --- Networks --------------------------------------------------------------------------

    def _list_networking(self, labels=None) -> list:
        return [network_object(found) for found in self.engine.networks(self._managed(labels))]

    def _create_networking(self, settings) -> dict:
        settings = self.check_create_settings(types.NETWORKING, settings)
        network = self.engine.create_network(settings["name"], self._managed(settings.get("labels")))
        return network_object(self.engine.network(network))

    def _delete_networking(self, obj: dict) -> dict:
        self.engine.remove_network(obj["id"])
        return {"status": "deleted"}

    def _free_to_create_networking(self, settings) -> bool:
        return True

    def _free_networking(self, obj) -> bool:
        return True
