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

"""What every part of the plugin shares: its version and its error."""

# cSpell:ignore mysqlsh MariaDB

import re

VERSION = "26.12.2"


class DbaError(Exception):
    """A refusal or failure of a dba operation, worded for the user.

    The library raises only this. The shell functions turn it into a
    ``mysqlsh.Error`` and the MCP tools into a ``ToolError``, so that each
    caller reports it the way its own surface expects.
    """


class BilledObjectError(DbaError):
    """An object with fixed or larger costs, where only pay-per-use objects at their smallest may be created or deleted.

    The MCP server's agents get it unless the user allowed them billed
    objects (``mcp setup --allowDbaBilledObjects``).
    """


class NotOffered(DbaError):
    """Something this version, or this target, does not offer."""


class SettingError(DbaError):
    """A setting to create an object with that is not valid, naming the settings it is about.

    Args:
        message (str): What is wrong, worded for the user.
        settings: The keys of the settings concerned, so that a dialog can
            point at them; empty where it is about the settings as a whole.
    """

    def __init__(self, message: str, settings=()):
        super().__init__(message)
        self.settings = [settings] if isinstance(settings, str) else list(settings or ())

    def as_dict(self) -> dict:
        """The problem as a validation reports it: ``settings`` and ``message``."""
        return {"settings": self.settings, "message": str(self)}


def quoted(names) -> str:
    """Names as a message lists them: ``a``, ``b``."""
    return ", ".join(f"`{name}`" for name in names)


def is_int(value) -> bool:
    """Whether a value is a whole number; JSON's true and false are not."""
    return isinstance(value, int) and not isinstance(value, bool)


def as_dict(value) -> dict:
    """A value read from a file that should be a JSON object, or an empty one
    where it is not, so that a broken file is read as far as it goes."""
    return value if isinstance(value, dict) else {}


def key_material(public_key) -> str:
    """A public SSH key without its comment: its type and its base64 blob."""
    return " ".join(str(public_key or "").split()[:2])


_SSH_HOST = re.compile(r"(?:(?P<user>[A-Za-z_][A-Za-z0-9_.-]*)@)?"
                       r"(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<host>[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?))"
                       r"(?::(?P<port>[0-9]{1,5}))?")


def ssh_host(text) -> dict | None:
    """An SSH host written as ``[user@]host[:port]`` - an IPv6 address in
    brackets - as ``{"host", "port", "user"}`` (``user`` None where it is not
    given); None where the text is not one."""
    found = _SSH_HOST.fullmatch(text.strip()) if isinstance(text, str) else None
    if not found:
        return None
    port = int(found.group("port") or 22)
    if not 1 <= port <= 65535:
        return None
    return {"host": found.group("v6") or found.group("host"), "port": port, "user": found.group("user")}
