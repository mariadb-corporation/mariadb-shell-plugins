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

"""The SSH host keys the tool makes for the nodes it creates (contract
section 9.1).

A node the tool creates gets an ed25519 host key pair made on this machine:
the private key is handed to the node - in its cloud-init user data, or by
the bootstrap of the admin user - and kept nowhere else; the public key goes
into the project file's ``deployments`` entry, so that every machine checks
the node against it, never trusting on first use.
"""

# cSpell:ignore MariaDB

import base64
import binascii
import hashlib
from typing import NamedTuple, Optional

KEY_TYPE = "ssh-ed25519"


class HostKeyPair(NamedTuple):
    """A host key pair: ``private`` in the OpenSSH format, as sshd reads
    ``/etc/ssh/ssh_host_ed25519_key``; ``public`` as one line,
    ``ssh-ed25519 AAAA...``."""

    private: str
    public: str

    def __repr__(self) -> str:
        # never the private key, should the pair end up in a message or a log
        return f"HostKeyPair(public={self.public!r})"


def new_pair() -> HostKeyPair:
    """A new ed25519 host key pair, made in memory."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    key = ed25519.Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                serialization.NoEncryption()).decode("ascii")
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                           serialization.PublicFormat.OpenSSH).decode("ascii")
    return HostKeyPair(private, public)


def fingerprint(public_key) -> Optional[str]:
    """The SHA-256 fingerprint of a public key line, ``SHA256:<base64>``, as
    the shell's SSH sessions name a host key; None for no public key."""
    parts = public_key.split() if isinstance(public_key, str) else []
    if len(parts) < 2:
        return None
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError):
        return None
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
