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

"""Tests for the deployment's certificate authority and the nodes'
certificates (contract 10.3): the checks of a certificate, and deploys of
async and Galera sets with ``tls`` on, ``required`` and off on the fake
container engine, whose nodes run the TLS scripts in Python
(:mod:`..fake_tls`)."""

# cSpell:ignore mysqlsh MariaDB

import datetime
import os

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments
from dba_plugin.dba_core.lib.access.base import Result
from dba_plugin.dba_core.lib.access.fake import FakeAccess, fake_node
from dba_plugin.dba_core.lib.cluster import async_topology, tls
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests import fake_tls
from dba_plugin.dba_core.tests.fake_docker import docker, packages  # noqa: F401 - the fixtures
from dba_plugin.dba_core.tests.fake_server import serve
from dba_plugin.dba_core.tests.fixtures import task_ended as ended
from dba_plugin.dba_core.tests.unit.test_container_deployments import (  # noqa: F401 - the fixtures
    engine, files, the_record)

DB = [f"shop-local-db-{i}" for i in (1, 2, 3)]
NAMES = ["DNS:db-1", "IP:10.0.0.1"]


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _request(key, name="db-1"):
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import NameOID

    return (x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])).sign(key, hashes.SHA256()))


def _public(key) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def _state(names=NAMES, days=365, authority=None, key=None, not_after=None):
    ca_key, ca = authority or fake_tls.authority("dba-test")
    key = key or ec.generate_private_key(ec.SECP256R1())
    certificate = fake_tls.sign(_request(key), ca_key, ca, ",".join(names), days, not_after=not_after)
    return tls.NodeState(key=_public(key), certificate=certificate, authorities=[ca], authorities_pem=tls.pem([ca])), ca


# --- A certificate's checks -------------------------------------------------------------------


def test_a_fresh_certificate_of_the_authority_is_kept():
    state, ca = _state()
    assert tls.certificate_problem(state, ca, NAMES) is None
    assert tls.certificate_problem(state, ca, ["IP:10.0.0.1", "DNS:db-1"]) is None, "in any order"


def test_a_certificate_is_issued_again_where_it_must():
    state, ca = _state()
    assert tls.certificate_problem(tls.NodeState(), ca, NAMES) == "It has no certificate yet."
    other_key = ec.generate_private_key(ec.SECP256R1())
    assert tls.certificate_problem(tls.NodeState(key=_public(other_key), certificate=state.certificate), ca,
                                   NAMES) == "Its key changed."
    _, other = fake_tls.authority("dba-other")
    assert tls.certificate_problem(state, other, NAMES) == "Another authority issued it."
    assert tls.certificate_problem(state, ca, NAMES + ["IP:10.0.0.9"]) == "Its names changed."
    soon, ca = _state(not_after=_now() + datetime.timedelta(days=tls.RENEW_DAYS - 1))
    assert tls.certificate_problem(soon, ca, NAMES).startswith("It expires on ")
    later, ca = _state(not_after=_now() + datetime.timedelta(days=tls.RENEW_DAYS + 1))
    assert tls.certificate_problem(later, ca, NAMES) is None


def test_a_node_is_named_by_its_name_and_addresses_and_a_container_by_localhost_too():
    vm = FakeAccess(fake_node("db-1", private_address="10.0.0.1"))
    vm.node["public_address"] = "198.51.100.7"
    assert tls.wanted_names(vm) == ["DNS:db-1", "IP:10.0.0.1", "IP:198.51.100.7"]
    container = FakeAccess(fake_node("db-1", private_address="172.20.0.2"))
    container.is_container = True
    assert tls.wanted_names(container) == ["DNS:db-1", "IP:172.20.0.2", "DNS:localhost", "IP:127.0.0.1"]


def test_the_state_of_a_node_is_read_in_one_command():
    state, ca = _state()
    output = (b"--- key\n" + state.key + b"--- certificate\n" + tls.pem([state.certificate])
              + b"--- authorities\n" + tls.pem([ca]) + b"--- authority\n" + tls.pem([ca]))
    access = FakeAccess(fake_node("db-1"))
    access.expect("run", argv=["bash", "-c", tls.STATE_SCRIPT, "dba-tls"], as_root=True, answer=Result(0, output))
    read = tls.read_state(access)
    assert read.certificate == state.certificate and read.authorities == [ca] and read.authority == ca
    assert read.key.strip() == state.key.strip()
    access.assert_done()


def test_the_scripts_keep_the_authoritys_key_root_only_and_the_nodes_key_for_the_server():
    assert f"chmod 0700 {tls.AUTHORITY_DIR}" in tls.AUTHORITY_SCRIPT and "umask 077" in tls.AUTHORITY_SCRIPT
    assert tls.AUTHORITY_DIR.startswith("/etc/mariadb-dba/") and "/var/lib/mariadb-dba" not in tls.AUTHORITY_DIR
    assert "chmod 0640 server-key.pem.new" in tls.REQUEST_SCRIPT and 'chown "root:$(id -gn mysql)"' in tls.REQUEST_SCRIPT
    assert "extendedKeyUsage=serverAuth,clientAuth" in tls.SIGN_SCRIPT


# --- Deploys on containers --------------------------------------------------------------------


def _topology(tmp_path, kind="async", tls_setting="on", nodes=3) -> str:
    folder = tmp_path / "shop"
    folder.mkdir(exist_ok=True)
    path = str(folder / "shop.topology.json")
    document = doc_lib.new_document("shop", "11.8", kind=kind, nodes=nodes)
    document["design"]["sets"]["main"]["tls"] = tls_setting
    doc_lib.save(path, document)
    return path


def _set_tls(path, setting) -> None:
    document = doc_lib.load(path)
    document["design"]["sets"]["main"]["tls"] = setting
    doc_lib.save(path, document)


def run(action, topology, files, **kwargs) -> dict:
    snapshot = ended(deployments.change_deployment(action, topology, "local", store=files, **kwargs))
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    return snapshot["result"]


def _certificate(files_of) -> x509.Certificate:
    return x509.load_pem_x509_certificate(files_of[tls.CERT_FILE]["data"])


def _component(engine, node) -> dict:
    return engine.by_name(f"{node}-mariadb")["files"]


def test_an_async_set_with_tls_gets_an_authority_on_one_node_and_certificates_everywhere(engine, tmp_path, files):
    topology = _topology(tmp_path)
    servers = serve(engine)
    result = run("deploy", topology, files)
    assert result["state"] == "ok", result["sets"]
    holders = [n for n in DB if tls.AUTHORITY_KEY in engine.files(n)]
    assert holders == [DB[0]], "the key stays on the first node"
    assert not any(tls.AUTHORITY_KEY in _component(engine, n) for n in DB), "never in the server's container"
    authority = x509.load_pem_x509_certificate(engine.files(DB[0])[tls.AUTHORITY_CERT]["data"])
    for name in DB:
        node, component = engine.files(name), _component(engine, name)
        certificate = _certificate(node)
        assert tls.issued_by(certificate, authority)
        assert tls.certificate_problem(tls.NodeState(key=_public(serialization.load_pem_private_key(
            node[tls.KEY_FILE]["data"], None)), certificate=certificate), authority,
            ["DNS:" + name, f"IP:{engine.by_name(name)['NetworkSettings']['Networks']['shop-local']['IPAddress']}",
             "DNS:localhost", "IP:127.0.0.1"]) is None
        assert {p: component[p]["data"] for p in tls.FILES.values()} == {p: node[p]["data"] for p in tls.FILES.values()}
        assert component[tls.KEY_FILE]["mode"] & 0o777 == 0o640
        config = component["/etc/my.cnf"]["data"].decode()
        assert f"\nssl_cert={tls.CERT_FILE}\n" in config and "require_secure_transport" not in config
    for name in DB[1:]:
        master = servers[name].master
        assert (master["ssl"], master["ssl_ca"], master["ssl_cert"], master["ssl_verify_server_cert"]) == (
            "1", tls.CA_FILE, tls.CERT_FILE, "1"), "replicas connect over TLS checking the primary"
    trusted = the_record(files)["ca_certificates"]
    assert trusted == authority.public_bytes(serialization.Encoding.PEM).decode()
    assert "PRIVATE KEY" not in str(the_record(files)), "the record keeps only public certificates"
    [endpoint] = deployments.get_deployment(topology, "local", store=files)["endpoints"]
    assert endpoint["component"] == "mariadb" and endpoint["purpose"] == "ca_certificate"
    with open(endpoint["path"], encoding="utf-8") as f:
        assert f.read() == trusted
    again = run("deploy", topology, files)
    assert {s["status"] for s in again["stages"]} == {"skipped"}
    snapshot = ended(deployments.delete_deployment(topology, "local", confirm="shop/local", store=files))
    assert snapshot["status"] == task_manager.COMPLETED, snapshot
    assert not os.path.exists(endpoint["path"])


def test_tls_required_makes_the_replication_account_and_clients_use_it(engine, tmp_path, files):
    topology = _topology(tmp_path, tls_setting="required")
    servers = serve(engine)
    assert run("deploy", topology, files)["state"] == "ok"
    account = (async_topology.REPLICATION_USER, async_topology.REPLICATION_HOST)
    assert account in servers[DB[0]].require_ssl
    config = _component(engine, DB[1])["/etc/my.cnf"]["data"].decode()
    assert "\nrequire_secure_transport=ON\n" in config
    _set_tls(topology, "on")
    assert run("deploy", topology, files)["state"] == "ok"
    assert account not in servers[DB[0]].require_ssl, "on: plain logins are allowed again"


def test_a_certificate_near_its_end_is_renewed_and_reloaded_without_a_restart(engine, tmp_path, files):
    topology = _topology(tmp_path)
    servers = serve(engine)
    run("deploy", topology, files)
    node = engine.files(DB[1])
    ca_key = serialization.load_pem_private_key(engine.files(DB[0])[tls.AUTHORITY_KEY]["data"], None)
    ca = x509.load_pem_x509_certificate(engine.files(DB[0])[tls.AUTHORITY_CERT]["data"])
    key = serialization.load_pem_private_key(node[tls.KEY_FILE]["data"], None)
    old = _certificate(node)
    names = ",".join(f"DNS:{n.value}" if isinstance(n, x509.DNSName) else f"IP:{n.value}"
                     for n in old.extensions.get_extension_for_class(x509.SubjectAlternativeName).value)
    node[tls.CERT_FILE]["data"] = tls.pem([fake_tls.sign(_request(key, DB[1]), ca_key, ca, names, 10)])
    plan = deployments.get_deployment(topology, "local", detail="plan", store=files)
    [change] = [c for c in plan["changes"] if c["what"] == "certificate"]
    assert (change["op"], change["name"]) == ("renew", DB[1]) and change["reason"].startswith("It expires on ")
    starts = engine.by_name(f"{DB[1]}-mariadb")["State"]["Starts"]
    reloads = servers[DB[1]].ssl_reloads
    result = run("deploy", topology, files)
    ran = [s["name"] for s in result["stages"] if s["status"] == "succeeded"]
    assert ran[0].startswith(f"Renew the certificate of {DB[1]} (it expires on ")
    assert f"Reload the certificate of {DB[1]}" in ran
    assert servers[DB[1]].ssl_reloads == reloads + 1
    assert engine.by_name(f"{DB[1]}-mariadb")["State"]["Starts"] == starts, "no restart"
    assert _certificate(_component(engine, DB[1])).not_valid_after_utc > _now() + datetime.timedelta(days=300)


def test_a_lost_authority_is_made_again_and_trusted_beside_the_old_one_until_every_node_moved(engine, tmp_path, files):
    topology = _topology(tmp_path)
    servers = serve(engine)
    run("deploy", topology, files)
    old = x509.load_pem_x509_certificate(engine.files(DB[0])[tls.AUTHORITY_CERT]["data"])
    for path in (tls.AUTHORITY_KEY, tls.AUTHORITY_CERT):
        del engine.files(DB[0])[path]
    result = run("deploy", topology, files)
    assert result["state"] == "ok"
    new = x509.load_pem_x509_certificate(engine.files(DB[0])[tls.AUTHORITY_CERT]["data"])
    assert new != old
    ran = [s["name"] for s in result["stages"] if s["status"] == "succeeded"]
    assert ran.index(f"Reload the trusted authorities of {DB[2]}") < ran.index(
        f"Renew the certificate of {DB[0]} (another authority issued it)"), "trust first, then the new certificates"
    trusted = tls._pems(the_record(files)["ca_certificates"].encode())
    assert trusted == [new, old]
    assert all(tls.issued_by(_certificate(engine.files(n)), new) for n in DB)
    assert all(servers[n].replicating for n in DB[1:])
    run("deploy", topology, files)
    assert tls._pems(the_record(files)["ca_certificates"].encode()) == [new], "the old one goes once unused"
    assert tls._pems(_component(engine, DB[2])[tls.CA_FILE]["data"]) == [new]


def test_tls_off_makes_no_authority_and_turning_it_on_moves_the_replicas_onto_tls(engine, tmp_path, files):
    topology = _topology(tmp_path, tls_setting="off")
    servers = serve(engine)
    assert run("deploy", topology, files)["state"] == "ok"
    assert not any(path.startswith(tls.BASE_DIR) for n in DB for path in engine.files(n))
    assert "ca_certificates" not in the_record(files)
    assert deployments.get_deployment(topology, "local", store=files)["endpoints"] == []
    assert servers[DB[1]].master.get("ssl") is None
    _set_tls(topology, "on")
    plan = deployments.get_deployment(topology, "local", detail="plan", store=files)
    assert {(c["op"], c["what"]) for c in plan["changes"]} >= {("issue", "certificate"), ("configure", "component")}
    result = run("deploy", topology, files)
    assert result["state"] == "ok"
    assert all(servers[n].master["ssl"] == "1" for n in DB[1:])


def test_a_galera_set_with_tls_reloads_its_provider_on_a_renewal(engine, tmp_path, files):
    topology = _topology(tmp_path, kind="galera")
    servers = serve(engine)
    assert run("deploy", topology, files)["state"] == "ok"
    config = _component(engine, DB[0])["/etc/my.cnf"]["data"].decode()
    assert "socket.ssl=true" in config and "[sst]\nencrypt=3\n" in config
    del engine.files(DB[2])[tls.CERT_FILE]
    result = run("deploy", topology, files)
    ran = [s["name"] for s in result["stages"] if s["status"] == "succeeded"]
    assert f"Reload the certificate of {DB[2]}" in ran
    assert servers[DB[2]].variables.get("wsrep_provider_socket_ssl_reload") == "1"
    assert not any(s.startswith("Restart") for s in ran), "the provider reloaded its files"
