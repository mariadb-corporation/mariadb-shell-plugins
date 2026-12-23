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

"""Where a self-hosted vendor's API is, and which TLS certificate it is trusted by.

A vendor whose API runs on the user's own machines (``Vendor.needs_endpoint``,
such as Proxmox VE) has no fixed URL and usually no certificate a public CA
signed. Its key is stored with an endpoint, a dict:

* ``url`` - the API's base URL, ``https://<host>[:<port>]``.
* ``ca_certificate`` - a CA's certificate (PEM) the server's certificate must
  chain to, such as a Proxmox cluster's ``/etc/pve/pve-root-ca.pem``. The
  host name is checked as usual. It covers every node the CA signed, and
  survives their certificates' renewals.
* or ``certificate`` and ``fingerprint`` - the server's own certificate
  (PEM), pinned by its SHA-256 fingerprint. Exactly that certificate is
  accepted, whatever names it carries; it is stored anew when the server's
  certificate changes.
* neither - the system's CAs, for a server with a certificate they trust.
* ``addresses`` - optional: ``{"first", "last"}``, a range of IPv4 addresses
  on the user's network that the plugin may give the servers it creates as
  fixed addresses. It is reserved for the plugin - outside the network's DHCP
  range, used by nothing else. Without it, servers get their addresses by
  DHCP.

The trust is part of the TLS handshake, so no request - and no credential -
reaches a server that fails it. The endpoint is kept in the secret store with
the key: a pinned certificate a process could replace would let it read the key.
"""

# cSpell:ignore mysqlsh MariaDB cadata

import hashlib
import ipaddress
import re
import socket
import ssl
from urllib.parse import urlsplit

from dba_plugin.dba_core.lib.general import DbaError

CONNECT_TIMEOUT = 10
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
# The most addresses a range may hold: a /20.
MAX_RANGE = 4096


def normalize_url(url) -> str:
    """An API's base URL, checked: https, a host, an optional port and nothing else.

    Raises:
        DbaError: It is not such a URL.
    """
    if not isinstance(url, str) or not url.strip():
        raise DbaError("The endpoint must be the API's URL, such as https://192.0.2.10:8006.")
    text = url.strip().rstrip("/")
    try:
        parts = urlsplit(text)
        parts.port  # noqa: B018 - raises on a port that is not a number
    except ValueError as e:
        raise DbaError(f"The endpoint '{url}' is not a URL: {e}.") from e
    if parts.scheme != "https":
        raise DbaError(f"The endpoint '{url}' must start with https://: the API key is never sent in plain text.")
    # no credentials: "@" in the authority is a user, a password or both
    if not parts.hostname or parts.path or parts.query or parts.fragment or "@" in parts.netloc:
        raise DbaError(f"The endpoint '{url}' must be https://<host>[:<port>], with no path.")
    return f"https://{parts.netloc}"


def _host_port(url: str) -> tuple:
    parts = urlsplit(url)
    return parts.hostname, parts.port or 443


def normalize_fingerprint(fingerprint) -> str:
    """A SHA-256 fingerprint as lowercase hex, from any common spelling
    (colons, spaces, an ``sha256:`` prefix, either case).

    Raises:
        DbaError: It is not a SHA-256 fingerprint.
    """
    text = str(fingerprint or "").strip().lower()
    text = text.removeprefix("sha256:").removeprefix("sha256 fingerprint=")
    text = re.sub(r"[\s:]", "", text)
    if not _FINGERPRINT.fullmatch(text):
        raise DbaError(f"'{fingerprint}' is not a SHA-256 certificate fingerprint: 64 hex digits, "
                       "with or without colons.")
    return text


def fingerprint_of(der: bytes) -> str:
    """A certificate's SHA-256 fingerprint as the browsers and openssl show it."""
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def server_certificate(url: str) -> bytes:
    """The certificate a server presents, as DER, read without trusting it -
    only to compare its fingerprint. Nothing is sent but the handshake.

    Raises:
        DbaError: The server cannot be reached, or speaks no TLS.
    """
    host, port = _host_port(url)
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT) as raw:
            with context.wrap_socket(raw, server_hostname=host) as tls:
                der = tls.getpeercert(binary_form=True)
    except (OSError, ssl.SSLError) as e:
        raise DbaError(f"Could not read the TLS certificate of {url}: {e}.") from e
    if not der:
        raise DbaError(f"{url} presented no TLS certificate.")
    return der


def _check_ca(pem) -> str:
    if not isinstance(pem, str) or "-----BEGIN CERTIFICATE-----" not in pem:
        raise DbaError("The CA certificate must be a PEM certificate (-----BEGIN CERTIFICATE-----).")
    try:
        ssl.create_default_context(cadata=pem)
    except ssl.SSLError as e:
        raise DbaError(f"The CA certificate cannot be read: {e}.") from e
    return pem.strip() + "\n"


def parse_address_range(text) -> dict:
    """A range of IPv4 addresses, as ``{"first", "last"}``, from
    ``192.0.2.230-239``, ``192.0.2.230-192.0.2.239`` or one address.

    Raises:
        DbaError: It is no such range, or holds more than :data:`MAX_RANGE`.
    """
    first_text, _, last_text = str(text or "").strip().partition("-")
    try:
        first = ipaddress.IPv4Address(first_text.strip())
        last_text = last_text.strip() or first_text.strip()
        if "." not in last_text:
            # only the last part: 192.0.2.230-239
            last_text = first_text.strip().rpartition(".")[0] + "." + last_text
        last = ipaddress.IPv4Address(last_text)
    except ValueError as e:
        raise DbaError(f"'{text}' is no range of IPv4 addresses, such as 192.0.2.230-239.") from e
    if last < first:
        raise DbaError(f"The range '{text}' ends before it starts.")
    if int(last) - int(first) + 1 > MAX_RANGE:
        raise DbaError(f"The range '{text}' holds more than {MAX_RANGE} addresses.")
    return {"first": str(first), "last": str(last)}


def addresses(endpoint) -> list:
    """The addresses of an endpoint's range, in order; none without one."""
    found = (endpoint or {}).get("addresses")
    if not found:
        return []
    first, last = ipaddress.IPv4Address(found["first"]), ipaddress.IPv4Address(found["last"])
    return [str(ipaddress.IPv4Address(number)) for number in range(int(first), int(last) + 1)]


def make_endpoint(url, ca_certificate=None, fingerprint=None, address_range=None) -> dict:
    """The endpoint to store with a key.

    Args:
        url (str): The API's URL.
        ca_certificate (str): A CA's certificate, PEM.
        fingerprint (str): Or the SHA-256 fingerprint of the server's own
            certificate, which is read from the server and pinned if it matches.
        address_range (str): The fixed addresses the plugin may give servers,
            as :func:`parse_address_range` reads them; DHCP without.

    Raises:
        DbaError: The URL, certificate or range is not valid, both trusts are
            given, or the server's certificate does not have the fingerprint.
    """
    url = normalize_url(url)
    if ca_certificate and fingerprint:
        raise DbaError("Trust the server by its CA certificate or by its certificate's fingerprint, not both.")
    extra = {"addresses": parse_address_range(address_range)} if address_range else {}
    if ca_certificate:
        return {"url": url, "ca_certificate": _check_ca(ca_certificate), **extra}
    if fingerprint:
        wanted = normalize_fingerprint(fingerprint)
        der = server_certificate(url)
        found = fingerprint_of(der)
        if found.replace(":", "").lower() != wanted:
            raise DbaError(f"The certificate of {url} has the fingerprint {found}, not the one given. "
                           "Compare it with the server's certificate before trusting it.")
        return {"url": url, "certificate": ssl.DER_cert_to_PEM_cert(der), "fingerprint": found, **extra}
    return {"url": url, **extra}


def check_endpoint(endpoint) -> dict:
    """An endpoint as read back from the secret store, checked.

    Raises:
        DbaError: There is none, or it is not one :func:`make_endpoint` makes.
    """
    if endpoint is None:
        raise DbaError("The API key has no endpoint stored with it. Store it again with the API's URL.")
    if not isinstance(endpoint, dict) or not isinstance(endpoint.get("url"), str):
        raise DbaError("The endpoint stored with the API key is damaged. Store the key again.")
    return endpoint


def ssl_context(endpoint: dict) -> ssl.SSLContext:
    """The TLS context that trusts what the endpoint says, and nothing else."""
    if endpoint.get("ca_certificate"):
        return ssl.create_default_context(cadata=endpoint["ca_certificate"])
    if endpoint.get("certificate"):
        # Exactly the pinned certificate: it is the trust anchor, its names are not checked.
        context = ssl.create_default_context(cadata=endpoint["certificate"])
        context.check_hostname = False
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        return context
    return ssl.create_default_context()


def describe(endpoint) -> str:
    """The endpoint and how it is trusted, for the user."""
    if not endpoint:
        return ""
    trust = ("its CA certificate" if endpoint.get("ca_certificate")
             else f"its certificate {endpoint['fingerprint']}" if endpoint.get("certificate")
             else "the system's CAs")
    found = endpoint.get("addresses")
    fixed = f", fixed addresses {found['first']} to {found['last']}" if found else ""
    return f"{endpoint['url']}, trusted by {trust}{fixed}"
