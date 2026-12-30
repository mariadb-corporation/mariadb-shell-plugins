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

from dba_plugin.dba_core.lib import gateway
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
        for name, text in (
                ("ip", 'case "$*" in\n"-o -4 addr show") echo "2: eth0    inet 192.0.2.5/24 x"; '
                       'echo "3: eth1    inet 10.240.0.1/24 x";;\n'
                       '"link set dev eth1 mtu 1450") echo 1450 > ROOT/sys/eth1/mtu;;\n*) exit 9;; esac'),):
            command = root / "bin" / name
            command.parent.mkdir(exist_ok=True)
            command.write_text("#!/bin/sh\n" + text.replace("ROOT", str(root)) + "\n")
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
    (tmp_path / "interfaces").write_text(INTERFACES)
    (tmp_path / "sys" / "eth1").mkdir(parents=True)
    (tmp_path / "sys" / "eth1" / "mtu").write_text("1500\n")
    access = Access(tmp_path)
    assert gateway.set_mtu(access, "10.240.0.1", 1450) is True
    assert (tmp_path / "interfaces").read_text() == INTERFACES.replace(
        "iface eth1 inet static\n", "iface eth1 inet static\n\tmtu 1450\n")
    assert (tmp_path / "sys" / "eth1" / "mtu").read_text() == "1450\n"
    assert gateway.set_mtu(access, "10.240.0.1", 1450) is False, "a second run changes nothing"
    with pytest.raises(DbaError, match="no network device has the address 10.240.0.9"):
        gateway.set_mtu(access, "10.240.0.9", 1450)


def test_a_node_without_a_private_address_is_refused():
    with pytest.raises(DbaError, match="`gw-1` has no address on the private network"):
        gateway.ensure_gateway(SimpleNamespace(node={"name": "gw-1"}), None, 1450)
