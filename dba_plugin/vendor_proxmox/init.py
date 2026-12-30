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

"""Plugin registration

This file is automatically loaded by the MariaDB Shell at startup time.

It registers the Proxmox vendor and its dba.vendor.proxmox shell object,
whose functions dba_plugin.dba_core.lib.objects makes for every vendor.
Its plugin.json requires dba.vendor, so it loads after dba_core.
"""

# cSpell:ignore mysqlsh MariaDB

from mysqlsh.plugin_manager import plugin_function

from dba_plugin.dba_core.lib import objects

from dba_plugin.vendor_proxmox.vendor import Proxmox

objects.register_vendor_plugin(Proxmox)


@plugin_function("dba.vendor.proxmox.createPrivateNetwork", shell=True, cli=False)
def create_private_network(name=None, options=None):
    """Creates a private network for deployments on the cluster.

    Creates a VXLAN zone between the cluster's nodes, with one virtual
    network and its subnet, applies it, and lets the API token of a project
    use it. A Proxmox VE target names the network as its private_network.
    Applying it reloads the network configuration of every node. Safe to
    repeat: what is there already is left as it is.

    It takes an administrator's API token, stored as the key of the project
    'admin', with the privileges SDN.Allocate and Permissions.Modify.

    Args:
        name (str): The network's name, 2 to 8 lowercase letters and
            digits; dbanet without one.
        options (dict): Options, see below.

    Allowed options for options:
        zone (str): The VXLAN zone's name; dbavx without one.
        subnet (str): The network's private IPv4 range;
            10.240.0.0/24 without one.
        peers (list): The addresses of the cluster's nodes to
            connect; those the cluster knows its nodes by without them.
        project (str): The project whose API token gets to
            use the network; default without one.
        admin_project (str): The project whose API token
            creates it; admin without one.

    Returns:
        A dict with the network and the changes made.
    """
    from dba_plugin.vendor_proxmox import private_network

    return objects.shell_call(lambda: private_network.create_with_stored_keys(name, objects.plain(options)))
