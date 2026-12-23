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

"""Tests for the endpoints of self-hosted vendors: the URL, the fingerprint,
and the TLS trust - against a TLS server in the test, with certificates made
for it."""

# cSpell:ignore mysqlsh MariaDB cadata

import datetime
import socket
import ssl
import threading

import pytest

from dba_plugin.dba_core.lib import endpoints
from dba_plugin.dba_core.lib.general import DbaError


def _certificates(tmp_path):
    """A CA, and a server certificate for 127.0.0.1 it signed: PEM texts and the key file."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.timezone.utc)

    def build(subject, issuer, public_key, signing_key, ca, names=()):
        # the key identifiers Python's strict X.509 checks want, as Proxmox's certificates have them
        builder = (x509.CertificateBuilder()
                   .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
                   .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
                   .public_key(public_key).serial_number(x509.random_serial_number())
                   .not_valid_before(now - datetime.timedelta(days=1))
                   .not_valid_after(now + datetime.timedelta(days=30))
                   .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
                   .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()),
                                  critical=False))
        if ca:
            builder = builder.add_extension(
                x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                              data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                              encipher_only=False, decipher_only=False), critical=True)
        if names:
            builder = builder.add_extension(x509.SubjectAlternativeName(list(names)), critical=False)
        return builder.sign(signing_key, hashes.SHA256())

    import ipaddress

    ca_key, server_key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca = build("dba test CA", "dba test CA", ca_key.public_key(), ca_key, True)
    server = build("localhost", "dba test CA", server_key.public_key(), ca_key, False,
                   [x509.IPAddress(ipaddress.ip_address("127.0.0.1")), x509.DNSName("localhost")])
    pem = serialization.Encoding.PEM
    key_file = tmp_path / "server.key"
    key_file.write_bytes(server_key.private_bytes(pem, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
    cert_file = tmp_path / "server.pem"
    cert_file.write_bytes(server.public_bytes(pem))
    return ca.public_bytes(pem).decode(), server.public_bytes(pem).decode(), cert_file, key_file


@pytest.fixture
def tls_server(tmp_path):
    """A TLS server on 127.0.0.1 that completes handshakes and answers nothing:
    ``(url, ca_pem, server_pem)``."""
    ca_pem, server_pem, cert_file, key_file = _certificates(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    stop = threading.Event()

    def serve():
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                continue
            try:
                with context.wrap_socket(conn, server_side=True):
                    pass
            except (OSError, ssl.SSLError):
                pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield f"https://127.0.0.1:{port}", ca_pem, server_pem
    stop.set()
    thread.join()
    listener.close()


def _handshake(url: str, endpoint: dict) -> None:
    host, port = url.removeprefix("https://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as raw:
        with endpoints.ssl_context(endpoint).wrap_socket(raw, server_hostname=host):
            pass


@pytest.mark.parametrize("url, expected", [
    ("https://192.0.2.10:8006", "https://192.0.2.10:8006"),
    (" https://pve1.example.com:8006/ ", "https://pve1.example.com:8006"),
    ("https://[2001:db8::1]:8006", "https://[2001:db8::1]:8006"),
])
def test_a_url_is_checked_and_trimmed(url, expected):
    assert endpoints.normalize_url(url) == expected


@pytest.mark.parametrize("url, message", [
    ("http://192.0.2.10:8006", "must start with https"),
    ("https://192.0.2.10:8006/api2/json", "no path"),
    ("https://user@192.0.2.10:8006", "no path"),
    ("https://:s3cret@192.0.2.10:8006", "no path"),
    ("https://192.0.2.10:port", "not a URL"),
    ("", "the API's URL"),
])
def test_a_url_that_is_not_an_api_base_is_refused(url, message):
    with pytest.raises(DbaError, match=message):
        endpoints.normalize_url(url)


def test_a_fingerprint_is_read_in_every_common_spelling():
    plain = "ab" * 32
    colons = ":".join(["AB"] * 32)
    assert endpoints.normalize_fingerprint(colons) == plain
    assert endpoints.normalize_fingerprint(f"sha256 Fingerprint={colons}") == plain
    assert endpoints.normalize_fingerprint(f"SHA256:{plain}") == plain
    with pytest.raises(DbaError, match="64 hex digits"):
        endpoints.normalize_fingerprint("ab" * 20)


def test_the_ca_trusts_the_server_it_signed_with_its_name_checked(tls_server):
    url, ca_pem, _ = tls_server
    endpoint = endpoints.make_endpoint(url, ca_certificate=ca_pem)
    assert endpoint == {"url": url, "ca_certificate": ca_pem.strip() + "\n"}
    _handshake(url, endpoint)
    # the same server under a name its certificate does not carry
    port = url.rsplit(":", 1)[1]
    with pytest.raises(ssl.SSLCertVerificationError, match="match"):
        with socket.create_connection(("127.0.0.1", int(port)), timeout=5) as raw:
            endpoints.ssl_context(endpoint).wrap_socket(raw, server_hostname="other.example.com")


def test_a_pinned_certificate_is_trusted_and_nothing_else(tls_server):
    url, ca_pem, server_pem = tls_server
    fingerprint = endpoints.fingerprint_of(ssl.PEM_cert_to_DER_cert(server_pem))
    endpoint = endpoints.make_endpoint(url, fingerprint=fingerprint.lower().replace(":", ""))
    assert endpoint["fingerprint"] == fingerprint and endpoint["certificate"].strip() == server_pem.strip()
    _handshake(url, endpoint)
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(url, {"url": url})  # the system's CAs do not know the test CA


def test_a_wrong_fingerprint_is_refused_with_the_one_found(tls_server):
    url, _, server_pem = tls_server
    found = endpoints.fingerprint_of(ssl.PEM_cert_to_DER_cert(server_pem))
    with pytest.raises(DbaError, match=f"has the fingerprint {found}, not the one given"):
        endpoints.make_endpoint(url, fingerprint="00" * 32)


def test_one_trust_at_a_time_and_a_ca_must_be_a_certificate(tls_server):
    url, ca_pem, _ = tls_server
    with pytest.raises(DbaError, match="not both"):
        endpoints.make_endpoint(url, ca_certificate=ca_pem, fingerprint="00" * 32)
    with pytest.raises(DbaError, match="PEM certificate"):
        endpoints.make_endpoint(url, ca_certificate="not a certificate")


def test_an_unreachable_server_has_no_certificate_to_read():
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    with pytest.raises(DbaError, match="Could not read the TLS certificate"):
        endpoints.server_certificate(f"https://127.0.0.1:{port}")


def test_the_trust_is_described_for_the_user():
    assert endpoints.describe({"url": "https://a:8006", "ca_certificate": "x"}) == (
        "https://a:8006, trusted by its CA certificate")
    assert endpoints.describe({"url": "https://a:8006", "certificate": "x", "fingerprint": "AB:CD"}) == (
        "https://a:8006, trusted by its certificate AB:CD")
    assert endpoints.describe({"url": "https://a:8006"}) == "https://a:8006, trusted by the system's CAs"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("192.0.2.230-239", ("192.0.2.230", "192.0.2.239")),
        (" 192.0.2.230 - 192.0.3.4 ", ("192.0.2.230", "192.0.3.4")),
        ("192.0.2.230", ("192.0.2.230", "192.0.2.230")),
    ],
)
def test_an_address_range_is_read_in_its_spellings(text, expected):
    found = endpoints.parse_address_range(text)
    assert (found["first"], found["last"]) == expected


@pytest.mark.parametrize(
    "text, message",
    [
        ("", "no range of IPv4 addresses"),
        ("192.0.2.230-300", "no range of IPv4 addresses"),
        ("2001:db8::1", "no range of IPv4 addresses"),
        ("192.0.2.239-230", "ends before it starts"),
        ("10.0.0.0-10.0.16.0", "more than 4096 addresses"),
    ],
)
def test_what_is_no_address_range_is_refused(text, message):
    with pytest.raises(DbaError, match=message):
        endpoints.parse_address_range(text)


def test_an_endpoint_lists_its_addresses_and_says_it_has_them():
    endpoint = endpoints.make_endpoint("https://a:8006", address_range="192.0.2.254-192.0.3.1")
    assert endpoints.addresses(endpoint) == ["192.0.2.254", "192.0.2.255", "192.0.3.0", "192.0.3.1"]
    assert endpoints.addresses({"url": "https://a:8006"}) == []
    assert endpoints.describe(endpoint) == (
        "https://a:8006, trusted by the system's CAs, fixed addresses 192.0.2.254 to 192.0.3.1")
