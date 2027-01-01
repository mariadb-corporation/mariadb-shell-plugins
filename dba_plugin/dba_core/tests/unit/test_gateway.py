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


"""Tests for the scripts of a private network's nodes, run here with their
paths in a folder of the test."""

# cSpell:ignore MariaDB nftables

import shutil
import subprocess
from types import SimpleNamespace

import pytest

from dba_plugin.dba_core.lib import gateway, vm_install
from dba_plugin.dba_core.lib.general import DbaError

INTERFACES = """auto lo
iface lo inet loopback

auto eth0
iface eth0 inet static
\taddress 192.0.2.5/24
\tgateway 192.0.2.1

auto eth1
iface eth1 inet static
\taddress 10.240.0.1/24
"""


class Access:
    """Runs a script here, with commands of its own first on the PATH."""

    node = {"name": "gw-1"}

    def __init__(self, root):
        self.root = root
        command = root / "bin" / "ip"
        command.parent.mkdir(exist_ok=True)
        command.write_text("""#!/bin/sh
case "$*" in
"-o -4 addr show") echo "2: eth0    inet 192.0.2.5/24 x"; echo "3: eth1    inet 10.240.0.1/24 x";;
"link set dev eth1 mtu 1450") echo 1450 > ROOT/sys/eth1/mtu;;
*) exit 9;;
esac
""".replace("ROOT", str(root)), encoding="utf-8")
        command.chmod(0o755)

    def run(self, argv, *, timeout, as_root):
        assert as_root
        argv = [part.replace("/etc/network", str(self.root)).replace("/sys/class/net", str(self.root / "sys"))
                for part in argv]
        done = subprocess.run(argv, capture_output=True, timeout=30, check=False,
                              env={"PATH": f"{self.root / 'bin'}:/usr/bin:/bin"})
        return SimpleNamespace(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)


@pytest.mark.skipif(not shutil.which("awk"), reason="needs awk")
def test_the_packet_size_is_set_now_and_for_the_next_start(tmp_path):
    (tmp_path / "interfaces").write_text(INTERFACES, encoding="utf-8")
    (tmp_path / "sys" / "eth1").mkdir(parents=True)
    (tmp_path / "sys" / "eth1" / "mtu").write_text("1500\n", encoding="utf-8")
    access = Access(tmp_path)
    assert gateway.set_mtu(access, "10.240.0.1", 1450) is True
    assert (tmp_path / "interfaces").read_text(encoding="utf-8") == INTERFACES.replace(
        "iface eth1 inet static\n", "iface eth1 inet static\n\tmtu 1450\n")
    assert (tmp_path / "sys" / "eth1" / "mtu").read_text(encoding="utf-8") == "1450\n"
    assert gateway.set_mtu(access, "10.240.0.1", 1450) is False, "a second run changes nothing"
    with pytest.raises(DbaError, match="no network device has the address 10.240.0.9"):
        gateway.set_mtu(access, "10.240.0.9", 1450)


@pytest.mark.skipif(not shutil.which("awk"), reason="needs awk")
def test_a_private_network_is_closed_unless_it_was_open_or_is_opened(tmp_path, monkeypatch):
    for folder in ("etc/sysctl.d", "proc"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "proc" / "ip_forward").write_text("0\n", encoding="utf-8")
    access = Access(tmp_path)
    (tmp_path / "bin" / "ip").write_text("""#!/bin/sh
case "$*" in
"-o -4 addr show") echo "3: eth1    inet 10.240.0.1/24 x";;
"-o -4 route show default") echo "default via 192.0.2.1 dev eth0";;
"-o -4 route show dev eth1 proto kernel") echo "10.240.0.0/24 scope link";;
*) exit 9;;
esac
""", encoding="utf-8")
    for name in ("nft", "systemctl"):
        (tmp_path / "bin" / name).write_text("#!/bin/sh\n", encoding="utf-8")
        (tmp_path / "bin" / name).chmod(0o755)
    # the rules loaded: whether the network is open, as of the last restart
    (tmp_path / "bin" / "nft").write_text(f"""#!/bin/sh
case "$*" in "list table ip "*) grep -qs dba_gateway_nat "{tmp_path}/loaded";; esac
""", encoding="utf-8")
    (tmp_path / "bin" / "systemctl").write_text(f"""#!/bin/sh
[ "$1" != restart ] || cp "{tmp_path}/etc/nftables.conf" "{tmp_path}/loaded"
""", encoding="utf-8")
    monkeypatch.setattr(gateway, "_GATEWAY", gateway._GATEWAY.replace("/etc/", f"{tmp_path}/etc/").replace(
        "/proc/sys/net/ipv4", f"{tmp_path}/proc"))
    monkeypatch.setattr(vm_install, "install_os_packages", lambda *_args, **_options: False)
    rules = tmp_path / "etc" / "nftables.conf"

    def is_open(internet):
        changed = gateway.ensure_gateway(access, "10.240.0.1", 1450, internet)
        text = rules.read_text(encoding="utf-8")
        assert "policy drop" in text and "maxseg size set 1410" in text
        assert ("masquerade" in text) == ('iifname "eth1" oifname "eth0" ip saddr 10.240.0.0/24 accept' in text)
        return changed, "masquerade" in text

    assert is_open(None) == (True, False), "a new one is closed"
    assert is_open(None) == (False, False)
    assert is_open(True) == (True, True)
    assert is_open(None) == (False, True), "one that is open stays so"
    opened = (tmp_path / "loaded").read_bytes()
    assert is_open(False) == (True, False)
    (tmp_path / "loaded").write_bytes(opened)
    assert is_open(False) == (True, False), "a run that ended before the restart"
    assert "masquerade" not in (tmp_path / "loaded").read_text(encoding="utf-8")


def test_a_node_without_a_private_address_is_refused():
    with pytest.raises(DbaError, match="`gw-1` has no address on the private network"):
        gateway.ensure_gateway(SimpleNamespace(node={"name": "gw-1"}), None, 1450)
