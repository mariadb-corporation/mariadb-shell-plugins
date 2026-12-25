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

"""The node scripts of :mod:`...lib.cluster.tls`, done in Python on a fake
node's files: what ``openssl`` would leave and print, with real keys and
certificates (``cryptography``), so that the engine's checks of them are
the real ones. :func:`run` answers a command as the fake engines do -
``(exit code, stdout, stderr)`` - or None for another command."""

# cSpell:ignore pkey

import datetime
import ipaddress

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from dba_plugin.dba_core.lib.cluster import tls


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _file(data: bytes, mode: int, gid: int = 0) -> dict:
    return {"data": data, "mode": mode, "uid": 0, "gid": gid}


def _key_pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def authority(name: str, days: int = tls.AUTHORITY_DAYS, not_after=None) -> tuple:
    """A new authority: ``(key, certificate)``."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(_now() - datetime.timedelta(days=1))
                   .not_valid_after(not_after or _now() + datetime.timedelta(days=days))
                   .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                   .sign(key, hashes.SHA256()))
    return key, certificate


def sign(request: x509.CertificateSigningRequest, ca_key, ca_certificate, names: str, days: int,
         not_after=None) -> x509.Certificate:
    """What the sign script makes of a request."""
    entries = []
    for name in names.split(","):
        kind, value = name.split(":", 1)
        entries.append(x509.IPAddress(ipaddress.ip_address(value)) if kind == "IP" else x509.DNSName(value))
    return (x509.CertificateBuilder().subject_name(request.subject).issuer_name(ca_certificate.subject)
            .public_key(request.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(_now() - datetime.timedelta(minutes=1))
            .not_valid_after(not_after or _now() + datetime.timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName(entries), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]),
                           critical=False)
            .sign(ca_key, hashes.SHA256()))


def _pem(certificate) -> bytes:
    return certificate.public_bytes(serialization.Encoding.PEM)


def run(files: dict, argv: list, stdin) -> tuple | None:
    """A TLS script run as root on a node whose files are ``files``."""
    if argv == ["id", "-g", "mysql"]:
        return 0, b"999\n", b""
    if argv[:2] != ["bash", "-c"] or len(argv) < 4:
        return None
    script, args = argv[2], argv[4:]
    if script == tls.STATE_SCRIPT:
        out = b"--- key\n"
        if tls.KEY_FILE in files:
            key = serialization.load_pem_private_key(files[tls.KEY_FILE]["data"], None)
            out += key.public_key().public_bytes(serialization.Encoding.PEM,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo)
        out += b"--- certificate\n" + (files.get(tls.CERT_FILE) or {}).get("data", b"")
        out += b"--- authorities\n" + (files.get(tls.CA_FILE) or {}).get("data", b"")
        out += b"--- authority\n"
        if tls.AUTHORITY_KEY in files:
            out += files[tls.AUTHORITY_CERT]["data"]
        return 0, out, b""
    if script == tls.AUTHORITY_SCRIPT:
        if tls.AUTHORITY_KEY not in files:
            key, certificate = authority(args[0], int(args[1]))
            files[tls.AUTHORITY_CERT] = _file(_pem(certificate), 0o600)
            files[tls.AUTHORITY_KEY] = _file(_key_pem(key), 0o600)
        return 0, files[tls.AUTHORITY_CERT]["data"], b""
    if script == tls.TRUST_SCRIPT:
        files[tls.CA_FILE] = _file(stdin, 0o644)
        return 0, b"", b""
    if script == tls.REQUEST_SCRIPT:
        if tls.KEY_FILE not in files:
            files[tls.KEY_FILE] = _file(_key_pem(ec.generate_private_key(ec.SECP256R1())), 0o640, 999)
        key = serialization.load_pem_private_key(files[tls.KEY_FILE]["data"], None)
        request = (x509.CertificateSigningRequestBuilder()
                   .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, args[0])]))
                   .sign(key, hashes.SHA256()))
        return 0, request.public_bytes(serialization.Encoding.PEM), b""
    if script == tls.SIGN_SCRIPT:
        if tls.AUTHORITY_KEY not in files:
            return 1, b"", b"Could not open file or uri for loading CA private key\n"
        request = x509.load_pem_x509_csr(stdin)
        ca_key = serialization.load_pem_private_key(files[tls.AUTHORITY_KEY]["data"], None)
        ca_certificate = x509.load_pem_x509_certificate(files[tls.AUTHORITY_CERT]["data"])
        return 0, _pem(sign(request, ca_key, ca_certificate, args[1], int(args[0]))), b""
    return None


def holds_tls(files: dict) -> bool:
    """Whether a node holds what a TLS connection of its needs."""
    return all(path in files for path in (tls.CA_FILE, tls.CERT_FILE, tls.KEY_FILE))
