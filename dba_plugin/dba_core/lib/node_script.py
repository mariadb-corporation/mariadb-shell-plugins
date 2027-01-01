# Copyright (c) 2027, MariaDB plc.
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


"""Scripts run as root on a node that say whether they changed anything."""

import ipaddress
from typing import Optional

from dba_plugin.dba_core.lib.general import DbaError

# Defines `put`, which writes stdin to the file $1 where that holds something else, and then sets `changed`. Given a
# here-document: in a pipe, what it sets would be lost.
PUT = r"""changed=
put() {
  cat > "$1.dba"
  if cmp -s "$1.dba" "$1"; then rm -f "$1.dba"; else chmod 0644 "$1.dba"; mv -f "$1.dba" "$1"; changed=1; fi
}
"""


def filled(text: str, **values) -> str:
    """A text with each ``@NAME@`` replaced by the value of that name."""
    for name, value in values.items():
        text = text.replace(f"@{name}@", str(value))
    return text


def run_script(access, script: str, *arguments, what: str, stdin: Optional[bytes] = None, timeout: int = 600) -> bool:
    """Runs a shell script on a node as root; whether it says ``changed``.

    Raises:
        DbaError: It failed: ``what`` it was for, and what it said.
    """
    options = {} if stdin is None else {"stdin": stdin}
    answer = access.run(["sh", "-c", script, "sh", *map(str, arguments)], timeout=timeout, as_root=True, **options)
    if answer.exit_code != 0:
        said = (answer.stderr or answer.stdout or b"").decode("utf-8", "replace").strip()
        raise DbaError(f"{what} failed on `{access.node['name']}`: {said[-600:]}")
    return b"changed" in answer.stdout


def private_ip(access, address: Optional[str]) -> str:
    """A node's address on its private network, without the prefix length.

    Raises:
        DbaError: It has none.
    """
    try:
        return str(ipaddress.IPv4Interface(address or "").ip)
    except ValueError:
        raise DbaError(f"The node `{access.node['name']}` has no address on the private network.") from None
