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
#
# Translated from mariadb-operator, pkg/galera/config/config_test.go,
# kv_option_test.go and provider_options_test.go, at the commit named in
# lib/cluster/operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT
# licence; see lib/cluster/operator/LICENSE.

"""Tests for a Galera node's configuration file."""

# cSpell:ignore MariaDB wsrep mariabackup gcomm galera libgalera smm gmcast tcert tkey tca autoinc InnoDB
# cSpell:ignore svc fc_limit

import pytest

from dba_plugin.dba_core.lib.cluster import galera_config as gc
from dba_plugin.dba_core.lib.general import DbaError

# The upstream tests' members: a StatefulSet's pods by their DNS names.
MEMBERS = [f"mariadb-galera-{i}.mariadb-galera-internal.default.svc.cluster.local" for i in range(3)]
GCOMM = "gcomm://" + ",".join(MEMBERS)
PROVIDER = "/usr/lib/galera/libgalera_smm.so"
TLS_FILES = {"ca": "/etc/pki/ca.crt", "cert": "/etc/pki/server.crt", "key": "/etc/pki/server.key",
             "client_cert": "/etc/pki/client.crt", "client_key": "/etc/pki/client.key"}


def config(**changes) -> str:
    """The configuration the upstream tests make, with their pod environment."""
    args = {"cluster_name": "mariadb-operator", "members": MEMBERS, "node_name": "mariadb-galera-1",
            "node_address": "10.244.0.32", "provider": PROVIDER, "replica_threads": 1,
            "sst_method": gc.SST_MARIABACKUP, "sst_user": "root", "sst_password": "mariadb"}
    args.update(changes)
    return gc.config_file(**args)


def expected(*, threads=1, address="10.244.0.32", node="mariadb-galera-1", options=None, sst="mariabackup",
             auth='wsrep_sst_auth="root:mariadb"\n', receive="10.244.0.32:4444", tail="") -> str:
    options = options or "gmcast.listen_addr=tcp://0.0.0.0:4567;ist.recv_addr=10.244.0.32:4568;socket.ssl=false"
    return f"""[mariadb]
bind_address=*
default_storage_engine=InnoDB
binlog_format=row
innodb_autoinc_lock_mode=2

# Cluster
wsrep_on=ON
wsrep_cluster_address="{GCOMM}"
wsrep_cluster_name=mariadb-operator
wsrep_slave_threads={threads}

# Node
wsrep_node_address="{address}"
wsrep_node_name="{node}"

# Provider
wsrep_provider={PROVIDER}
wsrep_provider_options="{options}"

# SST
wsrep_sst_method="{sst}"
{auth}wsrep_sst_receive_address="{receive}"
{tail}"""


_TLS_OPTIONS = ("gmcast.listen_addr=tcp://0.0.0.0:4567;ist.recv_addr=10.244.0.32:4568;socket.dynamic={};"
                "socket.ssl=true;socket.ssl_ca=/etc/pki/ca.crt;socket.ssl_cert=/etc/pki/server.crt;"
                "socket.ssl_key=/etc/pki/server.key")
_SST_TLS = "[sst]\nencrypt=3\ntca=/etc/pki/ca.crt\ntcert=/etc/pki/client.crt\ntkey=/etc/pki/client.key\n"
_IPV6_OPTIONS = "gmcast.listen_addr=tcp://[::]:4567;ist.recv_addr=[2001:db8::a1]:4568;socket.ssl=false"


# operator: pkg/galera/config/config_test.go TestGaleraConfigMarshal
@pytest.mark.parametrize("changes, want", [
    ({"members": []}, None),                                   # no replicas
    ({"node_address": "foo"}, None),                           # invalid IP
    ({"sst_method": gc.SST_RSYNC, "node_name": "mariadb-galera-0"},
     expected(sst="rsync", auth="", node="mariadb-galera-0")),
    ({"replica_threads": 2}, expected(threads=2)),             # mariabackup
    ({"node_address": "2001:db8::a1"},
     expected(address="2001:db8::a1", options=_IPV6_OPTIONS, receive="[2001:db8::a1]:4444")),
    ({"node_address": "2001:db8::a1", "provider_options": {"gcache.size": "1G", "gcs.fc_limit": "128"}},
     expected(address="2001:db8::a1", options="gcache.size=1G;gcs.fc_limit=128;" + _IPV6_OPTIONS,
              receive="[2001:db8::a1]:4444")),
    ({"replica_threads": 2, "tls": "required", "tls_files": TLS_FILES},
     expected(threads=2, options=_TLS_OPTIONS.format("false"), tail=_SST_TLS)),
    ({"replica_threads": 2, "tls": "required", "tls_files": TLS_FILES, "encrypt_sst": False},
     expected(threads=2, options=_TLS_OPTIONS.format("false"))),
    ({"replica_threads": 2, "tls": "on", "tls_files": TLS_FILES},
     expected(threads=2, options=_TLS_OPTIONS.format("true"), tail=_SST_TLS)),
])
def test_config_file(changes, want):
    if want is None:
        with pytest.raises(DbaError):
            config(**changes)
    else:
        assert config(**changes) == want


def test_one_certificate_serves_both_sides_of_the_state_transfer():
    files = {"ca": "/etc/mariadb/tls/ca.pem", "cert": "/etc/mariadb/tls/node.pem", "key": "/etc/mariadb/tls/node.key"}
    text = config(tls="on", tls_files=files, sst_user=None)
    assert "socket.ssl_cert=/etc/mariadb/tls/node.pem;socket.ssl_key=/etc/mariadb/tls/node.key" in text
    assert text.endswith("[sst]\nencrypt=3\ntca=/etc/mariadb/tls/ca.pem\ntcert=/etc/mariadb/tls/node.pem\n"
                         "tkey=/etc/mariadb/tls/node.key\n")
    assert "wsrep_sst_auth" not in text


@pytest.mark.parametrize("changes", [
    {"tls": "on"},
    {"tls": "yes", "tls_files": TLS_FILES},
    {"tls": "on", "tls_files": {**TLS_FILES, "key": "server.key"}},
    {"sst_method": "mysqldump"},
    {"cluster_name": "my cluster"},
    {"replica_threads": 0},
    {"replica_threads": True},
    {"provider": "libgalera_smm.so"},
    {"provider_options": {"socket.ssl": "false"}},
    {"provider_options": {"gcache.size": "1G;socket.ssl=false"}},
    {"sst_password": 'a"b'},
    {"node_name": "db\n[mysqld]"},
    {"members": ["db-1", "db 2"]},
])
def test_what_the_file_cannot_hold_is_refused(changes):
    with pytest.raises(DbaError):
        config(**changes)


def test_members_by_address_and_the_provider_of_a_package():
    assert gc.cluster_address(["10.0.0.2", "2001:db8::a1", "db-3"]) == "gcomm://10.0.0.2,[2001:db8::a1],db-3"
    assert gc.provider_path("/opt/mariadb/11.8.10") == "/opt/mariadb/11.8.10/lib/libgalera_smm.so"
    with pytest.raises(DbaError):
        gc.provider_path("opt/mariadb")


@pytest.mark.parametrize("members", [[167772162], ["10.0.0.2", None]])
def test_a_member_address_is_text(members):
    with pytest.raises(DbaError):
        gc.cluster_address(members)


def test_the_node_address_is_text():
    with pytest.raises(DbaError):
        config(node_address=167772162)


_IPV4_CONFIG = expected(threads=2, options="gmcast.listen_addr=tcp://0.0.0.0:4567;ist.recv_addr=10.244.0.32:4568")
_IPV6_CONFIG = expected(address="2001:db8::a1", receive="[2001:db8::a1]:4444",
                        options="gcache.size=1G;gcs.fc_limit=128;gmcast.listen_addr=tcp://[::]:4567;"
                                "ist.recv_addr=[2001:db8::a1]:4568")


# operator: pkg/galera/config/config_test.go TestGaleraConfigUpdate
@pytest.mark.parametrize("before, address, after", [
    (_IPV4_CONFIG, "foo", None),
    (_IPV4_CONFIG, "10.244.0.33", _IPV4_CONFIG.replace("10.244.0.32", "10.244.0.33")),
    (_IPV6_CONFIG, "2001:db8::a2", _IPV6_CONFIG.replace("2001:db8::a1", "2001:db8::a2")),
    # As upstream: no IPv6 zone, and lines end at \n (\r\n too) only.
    (_IPV6_CONFIG, "fe80::1%eth0", None),
    (_IPV4_CONFIG.replace("\n", "\r\n"), "10.244.0.33", _IPV4_CONFIG.replace("10.244.0.32", "10.244.0.33")),
    ('[mariadb]\x1cwsrep_node_address="10.244.0.32"', "10.244.0.33", '[mariadb]\x1cwsrep_node_address="10.244.0.32"'),
])
def test_update_config(before, address, after):
    before = before.rstrip("\n")
    if after is None:
        with pytest.raises(DbaError):
            gc.update_config(before, address)
    else:
        assert gc.update_config(before, address) == after.rstrip("\n")


# operator: pkg/galera/config/kv_option_test.go TestKvOptionMarshal
@pytest.mark.parametrize("key, value, quoted, line", [
    ("gmcast.listen_addr", "tcp://0.0.0.0:4567", False, "gmcast.listen_addr=tcp://0.0.0.0:4567"),
    ("wsrep_provider_options", "gcache.size=1G;ist.recv_addr=[2001:db8::a1]:4568", False,
     "wsrep_provider_options=gcache.size=1G;ist.recv_addr=[2001:db8::a1]:4568"),
    ("wsrep_node_address", "10.244.0.33", True, 'wsrep_node_address="10.244.0.33"'),
    ("wsrep_provider_options", "gcache.size=1G;ist.recv_addr=[2001:db8::a1]:4568", True,
     'wsrep_provider_options="gcache.size=1G;ist.recv_addr=[2001:db8::a1]:4568"'),
])
def test_option_line(key, value, quoted, line):
    assert gc.option_line(key, value, quoted) == line


# operator: pkg/galera/config/kv_option_test.go TestKvOptionUnmarshal
@pytest.mark.parametrize("line, parsed", [
    (" ", None),
    ("wsrep_node_address: 2001:db8::a2", None),
    ("wsrep_cluster_name=mariadb-operator", ("wsrep_cluster_name", "mariadb-operator", False)),
    ("wsrep_provider_options=gcache.size=1G;gcs.fc_limit=128",
     ("wsrep_provider_options", "gcache.size=1G;gcs.fc_limit=128", False)),
    ('wsrep_sst_receive_address="[2001:db8::a2]:4444"', ("wsrep_sst_receive_address", "[2001:db8::a2]:4444", True)),
    ('wsrep_provider_options="gcache.size=1G;gcs.fc_limit=128"',
     ("wsrep_provider_options", "gcache.size=1G;gcs.fc_limit=128", True)),
    # As upstream: Go's white space is trimmed, which has no \x1c to \x1f.
    ("\u3000a = 1\x85", ("a", "1", False)),
    ("a=1\x1c", ("a", "1\x1c", False)),
])
def test_parse_option_line(line, parsed):
    if parsed is None:
        with pytest.raises(DbaError):
            gc.parse_option_line(line)
    else:
        assert gc.parse_option_line(line) == parsed


# operator: pkg/galera/config/provider_options_test.go TestProviderOptsMarshal
@pytest.mark.parametrize("options, text", [
    ({}, ""),
    ({"gmcast.listen_addr": "tcp://0.0.0.0:4567"}, "gmcast.listen_addr=tcp://0.0.0.0:4567"),
    ({"ist.recv_addr": "[2001:db8::a1]:4568", "gcs.fc_limit": "128", "gcache.size": "1G"},
     "gcache.size=1G;gcs.fc_limit=128;ist.recv_addr=[2001:db8::a1]:4568"),
])
def test_provider_options_text(options, text):
    assert gc.provider_options_text(options) == text


# operator: pkg/galera/config/provider_options_test.go TestProviderOptsUnmarshal
@pytest.mark.parametrize("text, options", [
    (" ", None),
    ("gmcast.listen_addr", None),
    ("gmcast.listen_addr;ist.recv_addr", None),
    ("gmcast.listen_addr=tcp://[::]:4567;gcs.fc_limit;ist.recv_addr", None),
    ("gmcast.listen_addr=tcp://[::]:4567", {"gmcast.listen_addr": "tcp://[::]:4567"}),
    ("gcache.size=1G;gcs.fc_limit=128;gmcast.listen_addr=tcp://[::]:4567;ist.recv_addr=[2001:db8::a1]:4568",
     {"gcache.size": "1G", "gcs.fc_limit": "128", "gmcast.listen_addr": "tcp://[::]:4567",
      "ist.recv_addr": "[2001:db8::a1]:4568"}),
    # Not upstream: a trailing `;` is no option of its own.
    ("gcache.size=1G;", {"gcache.size": "1G"}),
    # As upstream: Go's white space is trimmed, which has no \x1c to \x1f.
    ("\xa0a=1;\x1fb=2", {"a": "1", "\x1fb": "2"}),
])
def test_parse_provider_options(text, options):
    if options is None:
        with pytest.raises(DbaError):
            gc.parse_provider_options(text)
    else:
        assert gc.parse_provider_options(text) == options
