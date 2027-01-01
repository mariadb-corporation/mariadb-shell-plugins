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


"""A node's part of a private network whose gateway is another node.

The gateway has a device on each network. A node on the private network is
reached over SSH through the gateway, and by nothing else outside; it gets its
packages from the gateway's repository (:mod:`.package_server`) and reaches
nothing else outside either, unless the target's ``internet`` is on: the
gateway then forwards what comes from the private network to the outside,
under its own address, and lets in only the answers.

A private network that spans hosts (VXLAN) carries smaller packets than its
devices start with, and nothing tells them: large packets are lost, and
connections hang. Each node sets its own device's packet size, and the
gateway limits that of every connection through it, so that a node reaches the
outside before its own is set.

Everything is safe to repeat, and says whether it changed anything.
"""

# cSpell:ignore MariaDB nftables conntrack iifname oifname maxseg ifupdown

from typing import Optional

from dba_plugin.dba_core.lib.node_script import PUT, private_ip, run_script

# IPv4 and TCP headers: what a packet holds besides the data of a TCP segment.
_HEADERS = 40

# Defines `device`, the network device holding the address $1.
_DEVICE = r"""set -eu
device=$(ip -o -4 addr show | awk -v wanted="$1" '{ split($4, a, "/"); if (a[1] == wanted) print $2 }' | head -n 1)
device=${device%%@*}
[ -n "$device" ] || { echo "no network device has the address $1" >&2; exit 1; }
"""

# Sets the MTU $2 on the device, now and in /etc/network/interfaces for the next start.
_MTU = _DEVICE + r"""changed=
file=/etc/network/interfaces
if ! awk -v d="$device" -v m="$2" '
    /^[^ \t#]/ { mine = ($1 == "iface" && $2 == d && $3 == "inet") }
    mine && $1 == "mtu" && $2 == m { found = 1 }
    END { exit !found }' "$file"; then
  awk -v d="$device" -v m="$2" '
    /^[^ \t#]/ { mine = ($1 == "iface" && $2 == d && $3 == "inet") }
    mine && $1 == "mtu" { next }
    { print }
    mine && $1 == "iface" { print "\tmtu " m; done = 1 }
    END { exit !done }' "$file" > "$file.dba" || {
      rm -f "$file.dba"; echo "$file does not configure $device" >&2; exit 1; }
  chmod 0644 "$file.dba"
  mv -f "$file.dba" "$file"
  changed=1
fi
if [ "$(cat "/sys/class/net/$device/mtu")" != "$2" ]; then
  ip link set dev "$device" mtu "$2"
  changed=1
fi
[ -z "$changed" ] || echo changed
"""

# Makes the node the gateway of the network the address $1 is on, with TCP segments of at most $2 bytes. $3 says
# whether the network's nodes reach the outside: open, closed, or kept as it is, which is closed on a new gateway.
_GATEWAY = _DEVICE + PUT + r"""outside=$(ip -o -4 route show default | awk '{ for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit } }')
subnet=$(ip -o -4 route show dev "$device" proto kernel | awk '{ print $1; exit }')
[ -n "$outside" ] && [ "$outside" != "$device" ] || { echo "no way out besides $device" >&2; exit 1; }
[ -n "$subnet" ] || { echo "$device is on no network" >&2; exit 1; }
way=$3
if [ "$way" = kept ]; then
  way=closed
  ! grep -qs 'table ip dba_gateway_nat' /etc/nftables.conf || way=open
fi
if [ "$way" = open ]; then
  forward="iifname \"$device\" oifname \"$outside\" ip saddr $subnet accept"
  nat="table ip dba_gateway_nat {
  chain postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    ip saddr $subnet oifname \"$outside\" masquerade
  }
}"
else
  forward="# the private network is closed: nothing leaves it"
  nat=
fi
put /etc/nftables.conf <<EOF
#!/usr/sbin/nft -f
# Written by the MariaDB Shell dba plugin: this node is the gateway of $subnet.
flush ruleset
table inet dba_gateway {
  chain forward {
    type filter hook forward priority filter; policy drop;
    tcp flags syn tcp option maxseg size > $2 tcp option maxseg size set $2
    ct state established,related accept
    $forward
  }
}
$nat
EOF
put /etc/sysctl.d/90-dba-gateway.conf <<EOF
net.ipv4.ip_forward = 1
EOF
nft -c -f /etc/nftables.conf
# what is loaded may not be what the file says, after a run that ended in between
loaded=open
nft list table ip dba_gateway_nat >/dev/null 2>&1 || loaded=closed
if [ -n "$changed" ] || [ "$loaded" != "$way" ] || ! nft list table inet dba_gateway >/dev/null 2>&1 || ! systemctl is-enabled -q nftables
then
  systemctl enable -q nftables
  systemctl restart nftables
  changed=1
fi
if [ "$(cat /proc/sys/net/ipv4/ip_forward)" != 1 ]; then
  echo 1 > /proc/sys/net/ipv4/ip_forward
  changed=1
fi
[ -z "$changed" ] || echo changed
"""


def set_mtu(access, address: str, mtu: int) -> bool:
    """Sets the packet size of the device holding a node's private address,
    now and for its next starts; whether anything changed.

    Raises:
        DbaError: The node has no such device, or refused it.
    """
    return run_script(access, _MTU, private_ip(access, address), int(mtu), what="Setting the packet size of the private network")


def ensure_gateway(access, address: str, mtu: int, internet: Optional[bool] = False, *, task=None) -> bool:
    """Makes a node the gateway of the private network its address is on,
    which nothing from outside gets into; whether anything changed.

    Args:
        access (NodeAccess): The node.
        address (str): Its address on the private network.
        mtu (int): The packet size that network carries.
        internet (bool): Whether the network's nodes reach the outside, under
            the gateway's own address. None: as they do now, and not through
            a new gateway.
        task: The task the work runs in.

    Raises:
        DbaError: The node has no way out itself, or a step failed.
    """
    from dba_plugin.dba_core.lib import vm_install

    address = private_ip(access, address)
    installed = vm_install.install_os_packages(access, ("nftables",), task=task)
    way = "kept" if internet is None else "open" if internet else "closed"
    return run_script(access, _GATEWAY, address, int(mtu) - _HEADERS, way, what="Setting up the gateway") or installed
