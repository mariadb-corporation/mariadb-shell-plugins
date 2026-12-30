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

The gateway has a device on each network. It forwards what comes from the
private one to the outside, under its own address, and lets nothing in from
there but answers: a node on the private network is reached over SSH through
the gateway, and by nothing else outside.

A private network that spans hosts (VXLAN) carries smaller packets than its
devices start with, and nothing tells them: large packets are lost, and
connections hang. Each node sets its own device's packet size, and the
gateway limits that of every connection through it, so that a node reaches the
outside - its first packages - before its own is set.

Everything is safe to repeat, and says whether it changed anything.
"""

# cSpell:ignore MariaDB nftables conntrack iifname oifname maxseg ifupdown

import ipaddress

from dba_plugin.dba_core.lib.general import DbaError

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

# Makes the node the gateway of the network the address $1 is on, with TCP segments of at most $2 bytes.
_GATEWAY = _DEVICE + r"""changed=
outside=$(ip -o -4 route show default | awk '{ for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit } }')
subnet=$(ip -o -4 route show dev "$device" proto kernel | awk '{ print $1; exit }')
[ -n "$outside" ] && [ "$outside" != "$device" ] || { echo "no way out besides $device" >&2; exit 1; }
[ -n "$subnet" ] || { echo "$device is on no network" >&2; exit 1; }
put() {
  cat > "$1.dba"
  if cmp -s "$1.dba" "$1"; then rm -f "$1.dba"; else chmod 0644 "$1.dba"; mv -f "$1.dba" "$1"; changed=1; fi
}
put /etc/nftables.conf <<EOF
#!/usr/sbin/nft -f
# Written by the MariaDB Shell dba plugin: this node is the gateway of $subnet.
flush ruleset
table inet dba_gateway {
  chain forward {
    type filter hook forward priority filter; policy drop;
    tcp flags syn tcp option maxseg size > $2 tcp option maxseg size set $2
    ct state established,related accept
    iifname "$device" oifname "$outside" ip saddr $subnet accept
  }
}
table ip dba_gateway_nat {
  chain postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    ip saddr $subnet oifname "$outside" masquerade
  }
}
EOF
put /etc/sysctl.d/90-dba-gateway.conf <<EOF
net.ipv4.ip_forward = 1
EOF
nft -c -f /etc/nftables.conf
if [ -n "$changed" ] || ! nft list table ip dba_gateway_nat >/dev/null 2>&1 || ! systemctl is-enabled -q nftables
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


def _checked(access, address) -> str:
    try:
        return str(ipaddress.IPv4Interface(address or "").ip)
    except ValueError:
        raise DbaError(f"The node `{access.node['name']}` has no address on the private network.") from None


def _run(access, script: str, address: str, *arguments, what: str) -> bool:
    result = access.run(["sh", "-c", script, "sh", address, *map(str, arguments)], timeout=600, as_root=True)
    if result.exit_code != 0:
        output = (result.stderr or result.stdout or b"").decode("utf-8", "replace").strip()
        raise DbaError(f"{what} failed on `{access.node['name']}`: {output}")
    return b"changed" in result.stdout


def set_mtu(access, address: str, mtu: int) -> bool:
    """Sets the packet size of the device holding a node's private address,
    now and for its next starts; whether anything changed.

    Raises:
        DbaError: The node has no such device, or refused it.
    """
    return _run(access, _MTU, _checked(access, address), int(mtu), what="Setting the packet size of the private network")


def ensure_gateway(access, address: str, mtu: int, *, task=None) -> bool:
    """Makes a node the gateway of the private network its address is on:
    what comes from there is forwarded to the outside under the node's own
    address, and nothing from outside is let in; whether anything changed.

    Raises:
        DbaError: The node has no way out itself, or a step failed.
    """
    from dba_plugin.dba_core.lib import vm_install

    address = _checked(access, address)
    installed = vm_install.install_os_packages(access, ("nftables",), task=task)
    return _run(access, _GATEWAY, address, int(mtu) - _HEADERS, what="Setting up the gateway") or installed
