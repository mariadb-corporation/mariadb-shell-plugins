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

"""The deployment's certificate authority and its nodes' certificates
(contract section 10.3, the set setting ``tls``).

* **The authority** is made by the first deploy of a set with TLS on the
  first database node that answers (by set, group and index), under the
  deployment lock: its key never leaves that node. It lies in
  :data:`AUTHORITY_DIR` (0700, root), never under ``/var/lib/mariadb-dba``,
  which the admin user owns. A deploy finds it again on whichever node holds
  :data:`AUTHORITY_KEY`.
* **A node's certificate** is asked for on the node - its key made there,
  a signing request read back - signed on the authority's node with the
  request on stdin, and written back: only public data travels. It names
  the node, its private address (and its public one, and ``localhost`` on
  a container, whose port is published on the loopback address), serves
  both sides of a connection (``serverAuth`` and ``clientAuth``: the server,
  replication, Galera and the state transfer, and the replica seed), and is
  valid for :data:`CERTIFICATE_DAYS`. Deploy issues it again within
  :data:`RENEW_DAYS` of its end, where its names or key changed, or where
  another authority issued it.
* **The trusted authorities** on each node (:data:`CA_FILE`) are the
  deployment's authority and, while a member still holds a certificate of
  an authority that is gone, that one too: so that a lost authority node is
  replaced without a member refusing another's certificate. Deploy writes
  them first and reloads the servers, then issues the certificates and
  reloads again.
* On containers a node's files are made in its node container (where the
  replica seed receives) and copied into its server's container.

What the record keeps is public: the trusted authorities' certificates,
which ``dba.get_deployment`` hands to clients as a file.
"""

# cSpell:ignore MariaDB genpkey pkeyopt paramgen pubout keyid sha socat cafile mbstream

import datetime
import ipaddress
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.cluster import node_sql, server
from dba_plugin.dba_core.lib.general import DbaError, quoted
from dba_plugin.dba_core.lib.topology import catalogue as cat

OFF, ON, REQUIRED = cat.TLS_MODES

BASE_DIR = server.DBA_DIR
AUTHORITY_DIR = f"{BASE_DIR}/ca"
AUTHORITY_KEY = f"{AUTHORITY_DIR}/ca-key.pem"
AUTHORITY_CERT = f"{AUTHORITY_DIR}/ca.pem"
TLS_DIR = f"{BASE_DIR}/tls"
CA_FILE = f"{TLS_DIR}/ca.pem"
CERT_FILE = f"{TLS_DIR}/server-cert.pem"
KEY_FILE = f"{TLS_DIR}/server-key.pem"
#: The node's files, as :func:`.galera_config.config_file` and ``CHANGE MASTER`` take them.
FILES = {"ca": CA_FILE, "cert": CERT_FILE, "key": KEY_FILE}

AUTHORITY_DAYS = 3650
CERTIFICATE_DAYS = 365
RENEW_DAYS = 30

_SECTION = re.compile(r"^--- (\w+)$", re.MULTILINE)
_SAN_VALUE = re.compile(r"[A-Za-z0-9.:-]+")

# Run as root by bash, each with its arguments after the script.
# What a node holds: the public key of its key, its certificate, the
# authorities it trusts and, on the authority's node, the authority.
STATE_SCRIPT = f"""set -u
echo '--- key'
if [ -s {KEY_FILE} ]; then openssl pkey -in {KEY_FILE} -pubout; fi
echo '--- certificate'
cat {CERT_FILE} 2>/dev/null
echo '--- authorities'
cat {CA_FILE} 2>/dev/null
echo '--- authority'
if [ -s {AUTHORITY_KEY} ]; then cat {AUTHORITY_CERT}; fi
exit 0
"""
# Makes the authority where there is none ($1 its name, $2 its days);
# prints its certificate.
AUTHORITY_SCRIPT = f"""set -eu
umask 077
mkdir -p {AUTHORITY_DIR}
chmod 0755 {BASE_DIR}
chmod 0700 {AUTHORITY_DIR}
cd {AUTHORITY_DIR}
if [ ! -s ca-key.pem ]; then
  rm -f ca-key.pem.new ca.pem.new
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out ca-key.pem.new
  openssl req -x509 -new -key ca-key.pem.new -out ca.pem.new -days "$2" -subj "/CN=$1" \\
    -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign'
  mv ca.pem.new ca.pem
  mv ca-key.pem.new ca-key.pem
fi
cat ca.pem
"""
# Writes the authorities the node trusts, from stdin.
TRUST_SCRIPT = f"""set -eu
mkdir -p {TLS_DIR}
chmod 0755 {BASE_DIR} {TLS_DIR}
cat > {CA_FILE}.new
chmod 0644 {CA_FILE}.new
mv {CA_FILE}.new {CA_FILE}
"""
# Makes the node's key where it has none, readable by the server's group;
# prints a signing request for it ($1 the node's name).
REQUEST_SCRIPT = f"""set -eu
mkdir -p {TLS_DIR}
chmod 0755 {BASE_DIR} {TLS_DIR}
cd {TLS_DIR}
if [ ! -s server-key.pem ]; then
  rm -f server-key.pem.new
  (umask 077; openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out server-key.pem.new)
  chown "root:$(id -gn {server.SERVER_USER})" server-key.pem.new
  chmod 0640 server-key.pem.new
  mv server-key.pem.new server-key.pem
fi
openssl req -new -key server-key.pem -subj "/CN=$1"
"""
# Signs the request on stdin with the authority ($1 days, $2 the names);
# prints the certificate.
SIGN_SCRIPT = f"""set -eu
umask 077
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cat > "$work/request.pem"
openssl req -verify -noout -in "$work/request.pem" 2>/dev/null
printf '%s\\n' 'basicConstraints=critical,CA:FALSE' 'keyUsage=critical,digitalSignature,keyEncipherment,keyAgreement' \\
  'extendedKeyUsage=serverAuth,clientAuth' "subjectAltName=$2" 'subjectKeyIdentifier=hash' \\
  'authorityKeyIdentifier=keyid' > "$work/extensions"
openssl x509 -req -in "$work/request.pem" -CA {AUTHORITY_CERT} -CAkey {AUTHORITY_KEY} \\
  -set_serial "0x$(openssl rand -hex 16)" -days "$1" -sha256 -extfile "$work/extensions" 2>/dev/null
"""


def mode(spec: dict) -> str:
    """A set's ``tls`` setting; ``on`` where the design leaves it out."""
    return (spec or {}).get("tls") or ON


def enabled(spec: dict) -> bool:
    """Whether a set's servers get certificates."""
    return mode(spec) != OFF


def server_lines(tls: str) -> list:
    """The ``[mariadb]`` lines of a server with this ``tls`` setting."""
    if tls == OFF:
        return []
    lines = [f"ssl_ca={CA_FILE}", f"ssl_cert={CERT_FILE}", f"ssl_key={KEY_FILE}"]
    return lines + (["require_secure_transport=ON"] if tls == REQUIRED else [])


def _script(script: str, *args: str) -> list:
    return ["bash", "-c", script, "dba-tls", *args]


def _failed(what: str, access, result) -> DbaError:
    return DbaError(f"{what} on `{access.node['name']}` failed: " + server.tail(result.stderr or result.stdout, 4))


def _pems(data: bytes) -> list:
    """The certificates in a PEM text, in order; unreadable ones left out."""
    found = []
    for block in re.findall(rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", data or b"", re.DOTALL):
        try:
            found.append(x509.load_pem_x509_certificate(block + b"\n"))
        except ValueError:
            continue
    return found


def pem(certificates) -> bytes:
    """Certificates as one PEM text."""
    return b"".join(c.public_bytes(serialization.Encoding.PEM) for c in certificates)


@dataclass
class NodeState:
    """A node's TLS files as :data:`STATE_SCRIPT` read them."""

    key: Optional[bytes] = None              # the public key of its key, PEM
    certificate: Optional[x509.Certificate] = None
    authorities: list = field(default_factory=list)   # what it trusts
    authorities_pem: bytes = b""
    authority: Optional[x509.Certificate] = None      # the authority it holds the key of


def read_state(access) -> NodeState:
    """A node's TLS files (where the authority and its key are made: the node
    container on containers).

    Raises:
        NodeUnreachable: The node does not answer.
        DbaError: They cannot be read.
    """
    result = access.run(_script(STATE_SCRIPT), as_root=True, timeout=60)
    if not result.ok:
        raise _failed("Reading the TLS files", access, result)
    text = result.stdout.decode("utf-8", "replace")
    marks = list(_SECTION.finditer(text))
    parts = {mark.group(1): text[mark.end():marks[i + 1].start() if i + 1 < len(marks) else len(text)].strip().encode()
             for i, mark in enumerate(marks)}
    certificates = _pems(parts.get("certificate", b""))
    authorities = _pems(parts.get("authorities", b""))
    held = _pems(parts.get("authority", b""))
    return NodeState(key=parts.get("key") or None, certificate=certificates[0] if certificates else None,
                     authorities=authorities, authorities_pem=pem(authorities), authority=held[0] if held else None)


def _public_key(certificate: x509.Certificate) -> bytes:
    return certificate.public_key().public_bytes(serialization.Encoding.PEM,
                                                serialization.PublicFormat.SubjectPublicKeyInfo).strip()


def issued_by(certificate: x509.Certificate, authority: x509.Certificate) -> bool:
    """Whether an authority signed a certificate."""
    try:
        certificate.verify_directly_issued_by(authority)
        return True
    except (ValueError, TypeError, InvalidSignature):
        return False


def wanted_names(access) -> list:
    """The names a node's certificate carries, as ``subjectAltName`` entries:
    its name, its private and public addresses, and on a container
    ``localhost`` (its server's port is published on the loopback address)."""
    node = access.node
    names = [f"DNS:{node['name']}"]
    for address in (node.get("private_address"), node.get("public_address")):
        if address and f"IP:{address}" not in names:
            names.append(f"IP:{address}")
    if access.is_container:
        names += ["DNS:localhost", "IP:127.0.0.1"]
    for name in names:
        if not _SAN_VALUE.fullmatch(name.split(":", 1)[1]):
            raise DbaError(f"{name!r} cannot go into a certificate.")
    return names


def _names_of(certificate: x509.Certificate) -> set:
    try:
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return set()
    return ({f"DNS:{n}" for n in san.get_values_for_type(x509.DNSName)}
            | {f"IP:{ipaddress.ip_address(a)}" for a in san.get_values_for_type(x509.IPAddress)})


def _normal(names) -> set:
    found = set()
    for name in names:
        kind, value = name.split(":", 1)
        found.add(f"IP:{ipaddress.ip_address(value)}" if kind == "IP" else name)
    return found


def certificate_problem(state: NodeState, authority: x509.Certificate, names, now=None) -> Optional[str]:
    """Why a node's certificate is issued (again); None where it is fine.

    Args:
        state (NodeState): The node's files.
        authority: The deployment's authority.
        names: The names it must carry (:func:`wanted_names`).
        now (datetime): For the tests.
    """
    certificate = state.certificate
    if certificate is None or not state.key:
        return "It has no certificate yet."
    if _public_key(certificate) != state.key.strip():
        return "Its key changed."
    if not issued_by(certificate, authority):
        return "Another authority issued it."
    now = now or datetime.datetime.now(datetime.timezone.utc)
    left = certificate.not_valid_after_utc - now
    if left < datetime.timedelta(days=RENEW_DAYS):
        return f"It expires on {certificate.not_valid_after_utc:%Y-%m-%d}."
    if _names_of(certificate) != _normal(names):
        return "Its names changed."
    return None


# --- The authority -------------------------------------------------------------------------


@dataclass
class Authority:
    """The deployment's authority, found or made, and what the nodes hold."""

    node: str
    access: object
    certificate: x509.Certificate
    states: dict                  # node name -> NodeState, of the nodes that answered
    trusted: list                 # the certificates every node trusts, the authority first

    @property
    def trusted_pem(self) -> bytes:
        return pem(self.trusted)


def candidates(nodes) -> list:
    """The nodes the authority may be on: those hosting a database server,
    by set, group and index."""
    return sorted((n for n in nodes.nodes if cat.MARIADB in (n.get("components") or [])),
                  key=lambda n: (str(n.get("set")), str(n.get("group")), n.get("index") or 0, n["name"]))


def _read_all(nodes, among: list) -> dict:
    """The TLS files of the nodes that answer, by name; a node that does
    not, or whose files cannot be read, is left out."""
    def one(node):
        try:
            return read_state(nodes.access(node))
        except DbaError:
            return None
    found = vendor_lib.parallel(*[lambda node=node: one(node) for node in among])
    return {node["name"]: state for node, state in zip(among, found) if state is not None}


def _trusted(current: x509.Certificate, states: dict) -> list:
    """The current authority, and those that issued a certificate some node
    still holds - found among the authorities the nodes trust - while they
    have not expired."""
    trusted = [current]
    now = datetime.datetime.now(datetime.timezone.utc)
    for state in states.values():
        if state.certificate is None or issued_by(state.certificate, current):
            continue
        for other in state.authorities:
            if other not in trusted and other.not_valid_after_utc > now and issued_by(state.certificate, other):
                trusted.append(other)
    return trusted


def find(nodes) -> tuple:
    """The authority as the nodes hold it, without making one: ``(Authority
    or None, the names of candidates that did not answer)``."""
    among = candidates(nodes)
    states = _read_all(nodes, among)
    holder = next((n for n in among if n["name"] in states and states[n["name"]].authority is not None), None)
    missing = [n["name"] for n in among if n["name"] not in states]
    if holder is None:
        return None, missing
    current = states[holder["name"]].authority
    return Authority(holder["name"], nodes.access(holder), current, states, _trusted(current, states)), missing


def _authority_name(node: dict) -> str:
    deployment = (node.get("labels") or {}).get("dba_deployment") or node["name"]
    if not _SAN_VALUE.fullmatch(deployment):
        raise DbaError(f"{deployment!r} cannot name a certificate authority.")
    return f"dba-{deployment}"


def authority(stages, nodes) -> Authority:
    """The deployment's authority: found on the node holding its key, else
    made on the first candidate that answers - unless one that does not
    answer may hold it. Kept on ``nodes`` for the deploy.

    Raises:
        DbaError: No node answers, or the authority may be on one that does not.
    """
    cached = nodes.cache.get("tls_authority")
    if cached is not None:
        return cached
    found, missing = find(nodes)
    if found is None:
        if missing:
            raise DbaError("The deployment's certificate authority may be on " + ", ".join(f"`{n}`" for n in missing)
                           + ", which does not answer or whose TLS files cannot be read: deploy again once it does.")
        among = candidates(nodes)
        if not among:
            raise DbaError("The deployment has no database node to keep its certificate authority.")
        holder = among[0]
        access = nodes.access(holder)

        def make():
            result = access.run(_script(AUTHORITY_SCRIPT, _authority_name(holder), str(AUTHORITY_DAYS)),
                                as_root=True, timeout=120)
            if not result.ok:
                raise _failed("Making the certificate authority", access, result)
            return True

        stages.run(f"Make the deployment's certificate authority on {holder['name']}", make)
        found, _ = find(nodes)
        if found is None:
            raise DbaError(f"The certificate authority made on `{holder['name']}` cannot be read back.")
    nodes.cache["tls_authority"] = found
    return found


# --- The nodes' files ----------------------------------------------------------------------


def _write_trusted(access, data: bytes) -> bool:
    result = access.run(_script(TRUST_SCRIPT), stdin=data, as_root=True, timeout=60)
    if not result.ok:
        raise _failed("Writing the trusted authorities", access, result)
    return True


def _sign(holder, request: bytes, days: int, names: list, what: str) -> bytes:
    """A request signed on the authority's node: the certificate, as PEM.

    Raises:
        DbaError: It could not be signed; ``what`` names it.
    """
    signed = holder.run(_script(SIGN_SCRIPT, str(days), ",".join(names)), stdin=request, as_root=True, timeout=120)
    certificates = _pems(signed.stdout) if signed.ok else []
    if not certificates:
        raise _failed(f"Signing the certificate of {what}", holder, signed)
    return pem(certificates[:1])


def _issue(access, holder, names: list) -> bool:
    """A certificate for the node: its request made there, signed on the
    authority's node."""
    request = access.run(_script(REQUEST_SCRIPT, access.node["name"]), as_root=True, timeout=120)
    if not request.ok or b"BEGIN CERTIFICATE REQUEST" not in request.stdout:
        raise _failed("Making a certificate request", access, request)
    access.put_file(CERT_FILE, _sign(holder, request.stdout, CERTIFICATE_DAYS, names, f"`{access.node['name']}`"),
                    mode=0o644, owner="root")
    return True


def _server(access) -> Optional[str]:
    """The state of the member component that uses a node's files - the
    server, or garbd on an arbitrator - (``missing`` before it is made);
    None where it cannot be read."""
    from dba_plugin.dba_core.lib.cluster import engine as engine_lib

    try:
        return access.service(engine_lib.member_component(access.node), "status")
    except DbaError:
        return None


def _state(found: Optional[Authority], access) -> Optional[NodeState]:
    """A member's files, as the authority's search read them or read now;
    None where it does not answer."""
    state = found.states.get(access.node["name"]) if found else None
    if state is None:
        try:
            state = read_state(access)
        except DbaError:
            return None
        if found:
            found.states[access.node["name"]] = state
    return state


def ensure(stages, nodes, members: list, reload: Callable) -> bool:
    """Gives each member the trusted authorities and a valid certificate,
    stage by stage, reloading the running servers: the authorities first,
    so that no member refuses a certificate another got meanwhile. A
    member that does not answer is passed over (its set up fails on its
    own). Answers whether anything changed.

    Args:
        stages (Stages): Where the stages run.
        nodes (Nodes): The deployment's nodes.
        members (list): The set's nodes: its members, and any arbitrators.
        reload: ``reload(access)``: a node's running member component
            takes its new files.
    """
    found = authority(stages, nodes)
    trusted = found.trusted_pem
    answering = []
    for node in members:
        access = nodes.access(node)
        state = _state(found, access)
        if state is not None:
            answering.append((node["name"], access, state))

    def phase(changed: list, what: str) -> None:
        for name, access in changed:
            if _server(access) == "running":
                stages.run(f"Reload the {what} of {name}", lambda access=access: reload(access) or True)

    written = []
    for name, access, state in answering:
        if state.authorities_pem != trusted:
            stages.run(f"Write the trusted authorities on {name}",
                       lambda access=access: _write_trusted(access, trusted))
            written.append((name, access))
    phase(written, "trusted authorities")
    issued = []
    for name, access, state in answering:
        names = wanted_names(access)
        problem = certificate_problem(state, found.certificate, names)
        if problem is not None:
            verb = "Issue" if state.certificate is None else "Renew"
            stages.run(f"{verb} the certificate of {name} ({problem.rstrip('.').lower()})",
                       lambda access=access, names=names: _issue(access, found.access, names))
            issued.append((name, access))
    phase(issued, "certificate")
    return bool(written or issued)


def plan(set_name: str, nodes, members: list, new: list) -> list:
    """The certificates deploy issues or renews, as the plan reports them
    (contract 10.3): ``issue`` for a new member or one without, ``renew``
    for one that expires within :data:`RENEW_DAYS`, names another address,
    or another authority issued."""
    from dba_plugin.dba_core.lib.cluster import engine as engine_lib

    changes = [engine_lib.change("issue", n["name"], set_name, "A new member gets a certificate of the deployment's "
                                 "authority.", what="certificate") for n in new]
    replaced = {n["name"] for n in new}
    kept = [n for n in members if n["name"] not in replaced]
    if not kept:
        return changes
    found, _ = find(nodes)
    for node in kept:
        access = nodes.access(node)
        state = _state(found, access)
        if state is None:
            continue
        if found is None:
            if state.certificate is None:
                changes.append(engine_lib.change("issue", node["name"], set_name, (
                    "It has no certificate yet: deploy makes the deployment's authority and issues one."),
                    what="certificate"))
            continue
        problem = certificate_problem(state, found.certificate, wanted_names(access))
        if problem is not None:
            changes.append(engine_lib.change("issue" if state.certificate is None else "renew", node["name"],
                                             set_name, f"{problem} Deploy issues it again.", what="certificate"))
    return changes


# --- Reloading -------------------------------------------------------------------------------


def reload_server(access) -> None:
    """A running server takes its TLS files again (``FLUSH SSL``)."""
    node_sql.execute(access, ["FLUSH SSL"])


def reload_galera(access) -> bool:
    """A running Galera member takes its TLS files again: the server
    (``FLUSH SSL``) and the provider (``socket.ssl_reload``, a variable of
    the ``wsrep_provider`` plugin, else a provider option). Answers False
    where the provider cannot: the member is restarted then."""
    reload_server(access)
    try:
        node_sql.set_global(access, "wsrep_provider_socket_ssl_reload", True)
        return True
    except node_sql.SqlError as e:
        if e.code != node_sql.ER_UNKNOWN_SYSTEM_VARIABLE:
            return False
    try:
        node_sql.set_global(access, "wsrep_provider_options", "socket.ssl_reload=1")
        return True
    except node_sql.SqlError:
        return False


# --- The replica seed ----------------------------------------------------------------------


def seed_options() -> str:
    """The ``socat`` options of both ends of a seed over TLS: the node's
    certificate, and the peer's checked against the trusted authorities
    (the receiver's names too, by the address the donor connects to)."""
    return f"cert={CERT_FILE},key={KEY_FILE},cafile={CA_FILE},verify=1"


def _authority(nodes, what: str):
    """The deployment's authority, as :func:`find` finds it; None where it
    has none.

    Raises:
        DbaError: It may be on a node that did not answer, so ``what``.
    """
    found, missing = find(nodes)
    if found is None and missing:
        raise DbaError(f"The deployment's certificate authority may be on {quoted(missing)}, which did not "
                       f"answer, so {what}.")
    return found


def trusted_ca(nodes) -> Optional[bytes]:
    """The authorities the nodes trust, as PEM bytes, for a client the
    engine runs apart from the nodes that checks their certificates (the
    backup's); None where the deployment has no authority (``tls`` off).

    Raises:
        DbaError: The authority may be on a node that did not answer.
    """
    found = _authority(nodes, "the servers' certificates cannot be checked")
    return found.trusted_pem if found is not None else None


def client_certificate(nodes, name: str, days: int = 1) -> Optional[dict]:
    """A short-lived client certificate from the deployment's authority, for
    a client the engine runs apart from the nodes (the benchmark's): its key
    made here, never written to a node, its request signed on the
    authority's node. None where the deployment has no authority (``tls``
    off).

    Args:
        nodes (Nodes): The nodes.
        name (str): The certificate's name, a DNS name.
        days (int): How long it is valid.

    Returns:
        dict: ``key``, ``cert`` and ``ca`` (the authorities the nodes
        trust), as PEM bytes.

    Raises:
        DbaError: It could not be signed.
    """
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    found = _authority(nodes, "no client certificate can be issued")
    if found is None:
        return None
    key = ec.generate_private_key(ec.SECP256R1())
    request = (x509.CertificateSigningRequestBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
               .sign(key, hashes.SHA256()))
    certificate = _sign(found.access, request.public_bytes(serialization.Encoding.PEM), days, [f"DNS:{name}"],
                        f"the client `{name}`")
    return {"key": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()),
            "cert": certificate, "ca": found.trusted_pem}
