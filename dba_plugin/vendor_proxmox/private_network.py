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

"""Sets up a private network for deployments on a Proxmox VE cluster.

The network is a VXLAN zone of the cluster's software-defined network, which
spans its nodes over the network they share, with one virtual network (VNet)
and its subnet. The deployments' limited token gets to use that VNet and
nothing else of it. Guests on it have no way out but through a gateway guest
(the ``private_network`` and ``gateway`` settings of :mod:`.vendor`).

Creating it takes an administrator's token (``SDN.Allocate`` and
``Permissions.Modify``), which nothing else here needs, and applying it reloads
the network configuration of every node: a person does this once per cluster.
"""

# cSpell:ignore MariaDB proxmox vxlan vnet vnets

import ipaddress
import re

from dba_plugin.dba_core.lib import api_keys, operations
from dba_plugin.dba_core.lib.general import DbaError, SettingError
from dba_plugin.vendor_proxmox import vendor as proxmox

DEFAULT_NAME = "dbanet"
DEFAULT_ZONE = "dbavx"
DEFAULT_SUBNET = "10.240.0.0/24"
ADMIN_PROJECT = "admin"
ROLE = "PVESDNUser"

# What Proxmox VE takes as the name of a zone or a VNet.
_NAME = re.compile(r"[a-z][a-z0-9]{1,7}")
# The first VXLAN id offered; the next free one is taken.
_FIRST_TAG = 10240


def _name(value, key: str) -> str:
    if not _NAME.fullmatch(str(value or "")):
        raise SettingError(f"'{value}' is no name for a {key}: 2 to 8 lowercase letters and digits, a letter "
                           "first.", key)
    return str(value)


def _subnet(value) -> ipaddress.IPv4Network:
    try:
        subnet = ipaddress.IPv4Network(str(value))
    except ValueError as e:
        raise SettingError(f"'{value}' is no IPv4 subnet, such as {DEFAULT_SUBNET}: {e}.", "subnet") from None
    if not subnet.is_private or subnet.prefixlen > 29:
        raise SettingError(f"The subnet {subnet} must be a private range with room for the nodes, such as "
                           f"{DEFAULT_SUBNET}.", "subnet")
    return subnet


def _addresses(values) -> list:
    return sorted((str(value).strip() for value in values if str(value).strip()), key=ipaddress.ip_address)


def _pending(vendor, kind: str, key: str) -> dict:
    """The cluster's zones or VNets by name, with the changes not applied yet in them (``state`` tells)."""
    return {item[key]: {**item, **(item.get("pending") or {})}
            for item in vendor._data(f"/cluster/sdn/{kind}", {"pending": 1}) or []}


def _pending_subnets(vendor, vnet: str) -> list:
    """A VNet's subnets, as :func:`_pending` reads the VNets."""
    return [{**item, **(item.get("pending") or {})}
            for item in vendor._data(f"/cluster/sdn/vnets/{vnet}/subnets", {"pending": 1}) or []]


def _peers(vendor) -> list:
    """The addresses the cluster's nodes know each other by."""
    found = [item.get("ip") for item in vendor._data("/cluster/status") or [] if item.get("type") == "node"]
    if not found or None in found:
        raise SettingError("The addresses of the cluster's nodes are not known: name them as `peers`.", "peers")
    return found


def create(vendor, token: str, *, name: str = DEFAULT_NAME, zone: str = DEFAULT_ZONE,
           subnet: str = DEFAULT_SUBNET, peers=None) -> dict:
    """Creates the private network, applies it, and lets a token use it.
    Safe to repeat: what is there already is left as it is.

    Args:
        vendor (Proxmox): The vendor, opened with an administrator's token.
        token (str): The id of the token to let use it, ``<user>@<realm>!<name>``.
        name (str): The VNet.
        zone (str): The VXLAN zone.
        subnet (str): The network's private IPv4 range.
        peers (list): The nodes' addresses the zone's traffic goes between;
            those the cluster knows its nodes by without them.

    Returns:
        dict: ``private_network``, ``zone``, ``subnet``, ``peers``, ``mtu``,
        ``token`` and ``changes``, what was done.

    Raises:
        SettingError: A value is wrong, or something of that name is there
            and is not what was asked for.
        DbaError: Others' network changes wait to be applied, or the cluster
            refused one of these.
    """
    name, zone, wanted = _name(name, "name"), _name(zone, "zone"), _subnet(subnet)
    try:
        addresses = _addresses(peers or _peers(vendor))
    except ValueError as e:
        raise SettingError(f"The peers are the nodes' IP addresses: {e}.", "peers") from None
    inside = [address for address in addresses if ipaddress.ip_address(address) in wanted]
    if inside:
        raise SettingError(f"The subnet {wanted} holds the nodes' own addresses ({', '.join(inside)}): choose "
                           "another.", "subnet")

    zones, vnets = _pending(vendor, "zones", "zone"), _pending(vendor, "vnets", "vnet")
    # applying applies everything that waits: never what someone else is preparing
    others = sorted(f"{kind} {key}" for kind, found, own in (("zone", zones, zone), ("network", vnets, name))
                    for key, item in found.items()
                    if item.get("state") and (key != own or item["state"] != "new"))
    subnets = {vnet: _pending_subnets(vendor, vnet) for vnet in vnets}
    others += sorted(f"subnet {item.get('cidr')} of {vnet}" for vnet, found in subnets.items() for item in found
                     if item.get("state") and (vnet != name or item["state"] != "new"))
    if others:
        raise DbaError(f"The cluster has network changes that are not applied yet ({', '.join(others)}). Apply or "
                       "revert them first (Datacenter > SDN): creating this network would apply them too.")

    mtu, changes = vendor.private_network_mtu, []
    found = zones.get(zone)
    if found is None:
        vendor._post("/cluster/sdn/zones", {"zone": zone, "type": "vxlan", "peers": ",".join(addresses), "mtu": mtu})
        changes.append(f"Created the VXLAN zone {zone} between {', '.join(addresses)}.")
    elif (found.get("type") != "vxlan" or _addresses(str(found.get("peers") or "").split(",")) != addresses
          or int(found.get("mtu") or mtu) != mtu):
        raise SettingError(f"There is a zone '{zone}' already, and it is no VXLAN zone between "
                           f"{', '.join(addresses)} with an MTU of {mtu}: name another.", "zone")

    network = vnets.get(name)
    if network is None:
        used = {int(item["tag"]) for item in vnets.values() if item.get("tag")}
        tag = next(number for number in range(_FIRST_TAG, 2**24) if number not in used)
        vendor._post("/cluster/sdn/vnets", {"vnet": name, "zone": zone, "tag": tag,
                                            "alias": "MariaDB deployments"})
        changes.append(f"Created the network {name} in it.")
    elif network.get("zone") != zone:
        raise SettingError(f"There is a network '{name}' already, in the zone '{network.get('zone')}': name another.",
                           "name")

    own_subnets = subnets.get(name, [])
    ranges = [str(item.get("cidr")) for item in own_subnets]
    if not ranges:
        vendor._post(f"/cluster/sdn/vnets/{name}/subnets", {"subnet": str(wanted), "type": "subnet"})
        changes.append(f"Gave it the subnet {wanted}.")
    elif ranges != [str(wanted)]:
        raise SettingError(f"The network '{name}' has the subnet {', '.join(ranges)} already.", "subnet")

    if changes or any(item.get("state") for item in (found or {}, network or {}, *own_subnets)):
        upid = proxmox._unwrap(vendor.client.put("/cluster/sdn", json={}))
        vendor._wait_task(upid.split(":")[1], upid, "apply the network configuration")
        changes.append("Applied it on every node.")
    # setting it again changes nothing
    vendor.client.put("/access/acl", json={"path": f"/sdn/zones/{zone}/{name}", "roles": ROLE, "tokens": token,
                                           "propagate": 1})
    changes.append(f"The token {token} may use it.")
    return {"private_network": name, "zone": zone, "subnet": str(wanted), "peers": addresses, "mtu": mtu,
            "token": token, "changes": changes}


def _open(project: str, own_key: bool = False):
    """The vendor with a project's key: this user's own, else the one stored for the MCP server. Where
    neither has one, the default project's, as everywhere for this vendor - but with ``own_key`` none."""
    name = proxmox.Proxmox.name
    for context in (api_keys.CONTEXT_GUI, api_keys.CONTEXT_MCP):
        if api_keys.read_credentials(name, project, context).key:
            return operations.open_vendor(name, project, context)
    if own_key:
        raise DbaError(f"No API key is stored for the project '{project}': store an administrator's API token as "
                       "its key first (see the vendor's README).")
    try:
        return operations.open_vendor(name, project, api_keys.CONTEXT_GUI)
    except DbaError:
        return operations.open_vendor(name, project, api_keys.CONTEXT_MCP)


def create_with_stored_keys(name: str = None, options: dict = None) -> dict:
    """:func:`create` with the API keys stored: the ``admin_project``'s
    creates the network, and the token of ``project`` gets to use it."""
    options = dict(options or {})
    admin_project = options.pop("admin_project", None) or ADMIN_PROJECT
    project = options.pop("project", None) or api_keys.DEFAULT_PROJECT
    unknown = sorted(set(options) - {"zone", "subnet", "peers"})
    if unknown:
        raise SettingError(f"There is no option {', '.join(unknown)}: zone, subnet, peers, project and "
                           "admin_project are.", unknown[0])
    user = _open(project)
    try:
        token, _ = proxmox.parse_token(user.api_key)
    finally:
        user.close()
    admin = _open(admin_project, own_key=True)
    try:
        return create(admin, token, name=name or DEFAULT_NAME,
                      **{key: value for key, value in options.items() if value})
    finally:
        admin.close()
