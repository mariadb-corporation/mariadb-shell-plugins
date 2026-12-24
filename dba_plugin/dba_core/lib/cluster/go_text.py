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

"""Go's text handling, for the modules translated from mariadb-operator to
read text as upstream does: Python's ``strip``, ``split`` and
``splitlines`` take more characters for white space and line breaks (the
ASCII separators ``\\x1c``-``\\x1f``, ``\\v``, ``\\f``, ``\\x85``, ...), and
``int`` has no range. The differential test
(``tests/unit/test_cluster_differential.py``) found each of these.
"""

import re

# unicode.IsSpace: Latin-1's white space and Unicode's White_Space property.
SPACE = "\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a" \
        "\u2028\u2029\u202f\u205f\u3000"
_FIELDS = re.compile(f"[{SPACE}]+")
_ATOI = re.compile(r"[+-]?[0-9]+")
_INT64 = (-2**63, 2**63 - 1)


def trim_space(text: str) -> str:
    """strings.TrimSpace."""
    return text.strip(SPACE)


def fields(text: str) -> list:
    """strings.Fields: the text split around runs of white space."""
    return [field for field in _FIELDS.split(text) if field]


def scan_lines(text: str) -> list:
    """The lines bufio.ScanLines reads: split at ``\\n`` only, one ``\\r``
    before it dropped, no empty last line after a final line break."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def atoi(text: str) -> int:
    """strconv.Atoi on 64 bits: an optional sign, ASCII digits, in range.

    Raises:
        ValueError: It is not such a number.
    """
    if not _ATOI.fullmatch(text) or not _INT64[0] <= int(text) <= _INT64[1]:
        raise ValueError(f"{text!r} is no whole number of 64 bits")
    return int(text)
