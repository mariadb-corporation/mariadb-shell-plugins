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

"""The differential test of the operator port: the ported functions of
``lib/cluster`` and mariadb-operator's Go functions they come from get the
same inputs - table edges and a few thousand random ones per function, from
a fixed seed - and must answer the same: the same value, or both an error
(the messages are not compared).

Where the port departs from upstream on purpose, the departure is a row of
:data:`DEVIATIONS`: the function, the inputs it concerns and how the
answers differ, with the reason. Every other difference fails.

Runs with ``run_tests.py --go`` only. Needs Go (``go`` on the PATH,
``GO``, or ``/usr/local/go/bin/go``) and a mariadb-operator checkout at the
commit of ``lib/cluster/operator/UPSTREAM`` (``MARIADB_OPERATOR_DIR``, else
``mariadb-operator`` next to this repository); it is skipped without them.
The upstream side is ``tools/operator_port/differential``.
"""

# cSpell:ignore MariaDB grastate seqno wsrep mariabackup gcomm gmcast mysqldump libgalera smm tcert tkey
# cSpell:ignore basename

import importlib.util
import ipaddress
import json
import random
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import pytest

from dba_plugin.dba_core.lib.cluster import async_failover, galera_config, galera_recovery_state
from dba_plugin.dba_core.lib.cluster import galera_state, gtid, replication_config
from dba_plugin.dba_core.lib.cluster.galera_state import Bootstrap, GaleraState
from dba_plugin.dba_core.lib.general import DbaError

pytestmark = pytest.mark.go

REPO = Path(__file__).resolve().parents[4]
DIFFERENTIAL = REPO / "tools" / "operator_port" / "differential"
UPSTREAM = Path(__file__).resolve().parents[2] / "lib" / "cluster" / "operator" / "UPSTREAM"
SEED = 20261224
COUNT = 3000


# ---------------------------------------------------------------------------
# Running both sides


def _load_build():
    spec = importlib.util.spec_from_file_location("operator_differential_build", DIFFERENTIAL / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def upstream(tmp_path_factory):
    """Runs vectors through the Go program: a list of {"fn", "args"} in, a
    list of answers out."""
    build = _load_build()
    go, operator = build.go_command(), build.default_operator()
    if not go:
        pytest.skip("no Go: put go on the PATH or set GO")
    if not (operator / "go.mod").is_file():
        pytest.skip(f"no mariadb-operator checkout at {operator}: set MARIADB_OPERATOR_DIR")
    pin = dict(line.split(": ", 1) for line in UPSTREAM.read_text(encoding="utf-8").splitlines() if ": " in line)
    head = subprocess.run(["git", "-C", str(operator), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=False).stdout.strip()
    if head != pin["commit"]:
        pytest.fail(f"The checkout {operator} is at {head[:12] or 'no commit'}, the port at {pin['commit'][:12]}: "
                    "check the pinned commit out (a worktree will do) and point MARIADB_OPERATOR_DIR at it.")
    binary = build.build(operator, tmp_path_factory.mktemp("differential") / "differential", go)

    def run(vectors):
        text = "".join(json.dumps(v, ensure_ascii=False) + "\n" for v in vectors)
        done = subprocess.run([str(binary)], input=text.encode("utf-8"), capture_output=True, check=False)
        assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
        answers = [json.loads(line) for line in done.stdout.decode("utf-8").split("\n")[:-1]]
        assert len(answers) == len(vectors)
        return answers

    return run


def outcome(function, *args, **kwargs) -> dict:
    """What a port function answers, as the Go side writes it; a crash is
    an answer of its own, which no upstream answer equals."""
    try:
        return {"ok": json.loads(json.dumps(function(*args, **kwargs)))}
    except DbaError as e:
        return {"err": str(e)}
    except Exception as e:  # noqa: BLE001 - a crash is a finding
        return {"crash": repr(e)}


def _plain(answer):
    """An answer with every error message dropped: only that it failed counts."""
    if isinstance(answer, dict):
        if set(answer) == {"err"}:
            return {"err": True}
        return {k: _plain(v) for k, v in answer.items()}
    if isinstance(answer, list):
        return [_plain(v) for v in answer]
    return answer


def failed(answer: dict) -> bool:
    return "err" in answer


def port_refuses(go: dict, port: dict) -> bool:
    return failed(port) and "ok" in go


# ---------------------------------------------------------------------------
# Input pools: the table edges the random inputs draw from

SPACES = [" ", "\t", "\n", "\r", "\v", "\f", "\x85", "\xa0", "\u2028", "\u3000", "\x1c", "\x1f", "\u200b"]
NUMBERS = ["0", "1", "9", "10", "007", "42", "4294967295", "4294967296", "18446744073709551615",
           "18446744073709551616", "9223372036854775807", "9223372036854775808", "-1", "+1", "-0", "", "a",
           "1_0", "0x1", "\uff11", "\u0663", "1.0"]
UUIDS = ["6f9b4a1c-1f1e-4b9e-9a0e-2b2b2b2b2b2b", "6F9B4A1C-1F1E-4B9E-9A0E-2B2B2B2B2B2B",
         galera_state.ZERO_UUID, "{6f9b4a1c-1f1e-4b9e-9a0e-2b2b2b2b2b2b}", "6f9b4a1c1f1e4b9e9a0e2b2b2b2b2b2b",
         "urn:uuid:6f9b4a1c-1f1e-4b9e-9a0e-2b2b2b2b2b2b", "6f9b4a1c-1f1e-4b9e-9a0e-2b2b2b2b2b2", "",
         "6f9b4a1c-1f1e-4b9e-9a0e-2b2b2b2b2b2g", "6f9b4a1c+1f1e-4b9e-9a0e-2b2b2b2b2b2b",
         "11111111-2222-3333-4444-555555555555"]
SEQNOS = ["-1", "0", "5", "+5", "-0", "007", "9223372036854775807", "9223372036854775808",
          "-9223372036854775808", "-9223372036854775809", "5.0", "", "x", "-2"]
LINE_ENDS = ["\n"] * 6 + ["\r\n", "\r", "\v", "\f", "\x1c", "\x85", "\u2028"]


def _seqno_ints(r) -> int:
    return r.choice([-2, -1, 0, 1, 5, 7, 2**31, 2**63 - 1, -2**63, r.randint(-3, 9)])


def _ipv4(r) -> str:
    return ".".join(str(r.randint(0, 255)) for _ in range(4))


def _ipv6(r) -> str:
    address = ipaddress.IPv6Address(r.getrandbits(128) & r.choice([2**128 - 1, (2**128 - 1) ^ (2**64 - 1),
                                                                    0xffff]))
    text = r.choice([address.compressed, address.exploded])
    return text.upper() if r.random() < 0.2 else text


IP_EDGES = ["::", "::1", "0.0.0.0", "127.0.0.1", "::ffff:1.2.3.4", "::ffff:102:304", "::1.2.3.4", "fe80::1%eth0",
            "1.2.3.4%1", "01.2.3.4", "1.2.3", "256.1.1.1", "1.2.3.4 ", " 1.2.3.4", "[::1]", "", "localhost",
            "1::2::3", "2001:db8::1", "2001:DB8::1", "::ffff:10.0.0.1", "1.2.3.4.5", "64:ff9b::1.2.3.4"]


def ip(r) -> str:
    pick = r.random()
    if pick < 0.35:
        return _ipv4(r)
    if pick < 0.6:
        return _ipv6(r)
    if pick < 0.7:
        return "::ffff:" + _ipv4(r)
    return r.choice(IP_EDGES)


def edge(r, valid: list, invalid: list, share: float = 0.08):
    """Mostly a valid value, so that answers are compared and not only
    refusals; now and then an invalid one."""
    return r.choice(invalid) if r.random() < share else r.choice(valid)


def number(r) -> str:
    return r.choice(NUMBERS) if r.random() < 0.5 else str(r.randint(0, 99))


def spaced(r, text: str) -> str:
    if r.random() < 0.15:
        text = r.choice(SPACES) + text
    if r.random() < 0.15:
        text = text + r.choice(SPACES)
    return text


def gtid_text(r) -> str:
    pick = r.random()
    if pick < 0.6:
        return f"{r.randint(0, 3)}-{r.randint(0, 20)}-{r.randint(0, 100)}"
    if pick < 0.9:
        return "-".join(number(r) for _ in range(3))
    return "-".join(number(r) for _ in range(r.choice([0, 1, 2, 4])))


def position(r) -> str:
    parts = [spaced(r, gtid_text(r) if r.random() < 0.85 else r.choice(["", " ", "x"]))
             for _ in range(r.randint(1, 4))]
    return ",".join(parts)


def gtid_value(r, domains=(0, 1)) -> list:
    return [r.choice(domains), r.randint(0, 2**32 - 1),
            r.choice([0, 1, 5, 2**63 - 1, 2**63, 2**64 - 1, r.randint(0, 2**64 - 1), r.randint(0, 50)])]


def lines(r, pool: list) -> str:
    chosen = [spaced(r, r.choice(pool)(r)) for _ in range(r.randint(0, 7))]
    return "".join(line + r.choice(LINE_ENDS) for line in chosen)[:r.choice([10**6, 10**6, 10**6, 60])]


def as_gtid(value):
    return None if value is None else gtid.Gtid(*value)


def gtid_json(value):
    return None if value is None else [value.domain_id, value.server_id, value.sequence]


def reading_json(reading) -> dict:
    if isinstance(reading, GaleraState):
        return {"kind": "state", "version": reading.version, "uuid": reading.uuid, "seqno": reading.seqno,
                "safe_to_bootstrap": reading.safe_to_bootstrap}
    return {"kind": "bootstrap", "version": "", "uuid": reading.uuid, "seqno": reading.seqno,
            "safe_to_bootstrap": False}


def as_reading(value):
    if value is None:
        return None
    if value["kind"] == "state":
        return GaleraState(value["version"], value["uuid"], value["seqno"], value["safe_to_bootstrap"])
    return Bootstrap(value["uuid"], value["seqno"])


def random_reading(r, kind=None) -> dict:
    return {"kind": kind or r.choice(["state", "bootstrap"]), "version": "2.1",
            "uuid": r.choice([galera_state.ZERO_UUID, UUIDS[0], UUIDS[-1]]), "seqno": r.randint(-2, 6),
            "safe_to_bootstrap": r.random() < 0.2}


# ---------------------------------------------------------------------------
# The functions: inputs, and the port's answer to them


@dataclass(frozen=True)
class Case:
    """A function under test: ``vectors(r)`` makes one input, ``port(args)``
    answers it with the ported function and ``upstream(args)``, where given,
    turns it into the Go side's arguments."""

    vectors: Callable
    port: Callable
    count: int = COUNT
    upstream: Callable = None


def _grastate_line(r) -> str:
    return r.choice([
        lambda: "# GALERA saved state",
        lambda: "version: " + r.choice(["2.1", "", "a:b"]),
        lambda: "uuid: " + r.choice(UUIDS),
        lambda: "seqno: " + r.choice(SEQNOS),
        lambda: "safe_to_bootstrap: " + r.choice(["0", "1", "2", "-1", "+1", "", "x"]),
        lambda: r.choice(["seqno:1:2", "junk", "", "uuid :" + UUIDS[0], " seqno : 3 "]),
    ])()


def _grastate(r) -> str:
    """A whole state file, now and then with a line changed, added or dropped."""
    file = ["# GALERA saved state", "version: 2.1", "uuid: " + edge(r, UUIDS[:3], UUIDS[3:], 0.2),
            "seqno: " + edge(r, ["-1", "0", "5", str(r.randint(0, 10**9))], SEQNOS, 0.2),
            "safe_to_bootstrap: " + edge(r, ["0", "1"], ["2", "+1", "", "x"], 0.1)]
    if r.random() < 0.3:
        file.insert(r.randint(0, len(file)), spaced(r, _grastate_line(r)))
    if r.random() < 0.1:
        file.pop(r.randrange(len(file)))
    end = edge(r, ["\n", "\r\n"], LINE_ENDS, 0.15)
    return end.join(spaced(r, line) if r.random() < 0.2 else line for line in file) + r.choice(["", end])


def _recovered_line(r) -> str:
    seqno = r.choice([
        lambda: r.choice(SEQNOS),
        lambda: f"{r.choice(SEQNOS)},{gtid_text(r)}",
        lambda: f"{gtid_text(r)},{r.choice(SEQNOS)}",
        lambda: r.choice([",", "a,b", " , 5", "0-1-5,12", "5,", ",5"]),
    ])()
    return r.choice([
        lambda: f"2026-12-24 10:00:00 0 [Note] WSREP: Recovered position: {r.choice(UUIDS)}:{spaced(r, seqno)}",
        lambda: f"WSREP: Recovered position: {r.choice(UUIDS[:3])}:{seqno}",
        lambda: "WSREP: Recovered position: " + r.choice(["", "a:b:c", UUIDS[0]]),
        lambda: r.choice(["[Note] InnoDB: started", "", "WSREP: Recovered position: x WSREP: Recovered position: y"]),
    ])()


def _kv_text(r) -> str:
    return "".join(r.choice(['a', 'b', '=', '"', ' ', ';', '.', '\t', '\xa0', '\x1c', 'é'])
                   for _ in range(r.randint(0, 10)))


def _provider_text(r) -> str:
    parts = [spaced(r, edge(r, [f"k{r.randint(0, 3)}={r.choice(['1', 'x', '', 'tcp://0.0.0.0:4567'])}"],
                            [_kv_text(r), "", " "], 0.15)) for _ in range(r.randint(1, 4))]
    return ";".join(parts)


def _option_key(r) -> str:
    return "".join(r.choice(["a", "B", ".", "_", "-", "1", "é", "日", "\U0001f600", " "])
                   for _ in range(r.randint(1, 4)))


def _config_line(r) -> str:
    return r.choice([
        lambda: f'wsrep_node_address="{ip(r)}"',
        lambda: f'wsrep_sst_receive_address="{ip(r)}:4444"',
        lambda: f'wsrep_provider_options="{_provider_text(r)}"',
        lambda: "wsrep_provider_options=" + _provider_text(r),
        lambda: r.choice(["[mariadb]", "", "# Node", "wsrep_on=ON", "wsrep_node_address_x=1", " wsrep_node_address=1",
                          "wsrep_provider_options", "wsrep_provider_options="]),
    ])()


def _galera_config_args(r) -> dict:
    replicas = r.choice([0, 1, 2, 3, 3, 3, 5])
    tls = r.random() < 0.5

    def path(name):
        return edge(r, [f"/etc/pki/{name}.pem"], ["", "relative.pem", "/a;b.pem", '/a"b.pem'], 0.03)

    return {
        "name": r.choice(["db", "mariadb-galera", "x1"]), "namespace": r.choice(["default", "ns-1"]),
        "replicas": replicas, "pod_index": r.randint(0, max(replicas - 1, 0)),
        "pod_ip": ip(r) if r.random() < 0.15 else r.choice([_ipv4(r), _ipv6(r)]),
        "lib_path": edge(r, ["/usr/lib/galera/libgalera_smm.so", "/opt/mariadb/lib/libgalera_smm.so"],
                         ["libgalera.so", "/with space/x.so", ""], 0.04),
        "threads": edge(r, [1, 1, 2, 8], [0, -1], 0.04),
        "sst": edge(r, ["mariabackup", "mariabackup", "rsync"], ["mysqldump", ""], 0.05),
        "root_password": edge(r, ["", "secret", "s3cr:t", "semi;colon", "ünï", "a b"],
                              ['with"quote', "back\\slash", "new\nline"], 0.05),
        "provider_options": edge(r, [None, None, {}, {"gcache.size": "1G"}, {"pc.weight": "2", "evs.k": "v"}],
                                 [{"socket.ssl": "true"}, {"ist.recv_addr": "1.2.3.4:1"}, {"evs.x": "a;b"},
                                  {"bad key": "1"}, {"k": ""}, {"k": 'a"b'}], 0.06),
        "tls": tls, "tls_required": r.random() < 0.5, "tls_sst": r.random() < 0.5,
        "ca": path("ca"), "server_cert": path("cert"), "server_key": path("key"),
        "client_cert": edge(r, [path("client-cert")], [""], 0.2),
        "client_key": edge(r, [path("client-key")], [""], 0.2),
    }


def _galera_config_port(a: dict):
    tls = "off" if not a["tls"] else ("required" if a["tls_required"] else "on")
    files = {name: a[key] for name, key in (("ca", "ca"), ("cert", "server_cert"), ("key", "server_key"),
                                            ("client_cert", "client_cert"), ("client_key", "client_key")) if a[key]}
    members = [f"{a['name']}-{i}.{a['name']}-internal.{a['namespace']}.svc.cluster.local" for i in range(a["replicas"])]
    return outcome(galera_config.config_file, cluster_name="mariadb-operator", members=members,
                   node_name=f"{a['name']}-{a['pod_index']}", node_address=a["pod_ip"], provider=a["lib_path"],
                   replica_threads=a["threads"], sst_method=a["sst"],
                   sst_user="root" if a["sst"] == "mariabackup" else None, sst_password=a["root_password"],
                   provider_options=a["provider_options"], tls=tls, tls_files=files, encrypt_sst=a["tls_sst"])


def _pod_name(r) -> str:
    return r.choice([
        lambda: f"{r.choice(['db', 'a-b', 'x'])}-{r.randint(0, 20)}",
        lambda: f"{r.choice(['db', 'a-b', ''])}-{r.choice(NUMBERS)}",
        lambda: r.choice(["db", "7", "db-", "-3", "db--3", "db-+3", "db-٣", "db-9223372036854775808"]),
    ])()


def _replication_args(r) -> dict:
    name = edge(r, ["db", "shop-db", "db_1"], ["-db", "db.x"])
    values = {
        "start": edge(r, [None, None, 0, 1, 10, 2**32 - 3], [-5, 2**32]),
        "gtid_strict_mode": r.choice([None, True, False]),
        "gtid_domain_id": edge(r, [None, None, 0, 1, 7, 2**32 - 1], [-1, 2**32]),
        "semi_sync": r.choice([None, True, True, False]),
        "semi_sync_boot_as_replica": r.choice([None, True, False]),
        "semi_sync_master_timeout": edge(r, [None, 0, 10000, 2**32 - 1], [-1, 2**33]),
        "semi_sync_master_wait_point": r.choice([None, "AFTER_SYNC", "AFTER_COMMIT"]),
        "semi_sync_master_wait_no_slave": r.choice([None, True, False]),
        "sync_binlog": edge(r, [None, 0, 1, 2**32 - 1], [-1, 2**32]),
    }
    return {"name": name, "pod": f"{name}-{edge(r, [0, 1, 2], [4294967290])}", **values}


def _env(a: dict) -> dict:
    def text(value):
        return "" if value is None else (str(value).lower() if isinstance(value, bool) else str(value))

    return {"env": {
        "PodName": a["pod"], "MariadbName": a["name"], "MariaDBReplEnabled": "true",
        "MariaDBReplGtidStrictMode": text(a["gtid_strict_mode"]), "MariaDBReplGtidDomainID": text(a["gtid_domain_id"]),
        "MariaDBReplServerIDStartIndex": text(a["start"]), "MariaDBReplSemiSyncEnabled": text(a["semi_sync"]),
        "MariaDBReplSemiSyncMasterTimeout": text(a["semi_sync_master_timeout"]),
        "MariaDBReplSemiSyncMasterWaitPoint": text(a["semi_sync_master_wait_point"]),
        "MariaDBReplSemiSyncMasterWaitNoSlave": text(a["semi_sync_master_wait_no_slave"]),
        "MariaDBReplSemiSyncBootAsReplica": text(a["semi_sync_boot_as_replica"]),
        "MariaDBReplMasterSyncBinlog": text(a["sync_binlog"]),
    }}


def _replication_port(a: dict):
    def config():
        start = replication_config.SERVER_ID_START if a["start"] is None else a["start"]
        server_id = replication_config.server_id(replication_config.node_index(a["pod"]), start)
        return replication_config.config_file(
            log_basename=a["name"], server_id=server_id, gtid_strict_mode=bool(a["gtid_strict_mode"]),
            gtid_domain_id=a["gtid_domain_id"], semi_sync=bool(a["semi_sync"]),
            semi_sync_boot_as_replica=bool(a["semi_sync_boot_as_replica"]),
            semi_sync_master_timeout=a["semi_sync_master_timeout"],
            semi_sync_master_wait_point=a["semi_sync_master_wait_point"],
            semi_sync_master_wait_no_slave=a["semi_sync_master_wait_no_slave"], sync_binlog=a["sync_binlog"])
    return outcome(config)


def _replica_position(r):
    """A position as a replica reports it: one GTID per domain, now and then none or junk."""
    return r.choice([
        lambda: f"0-1-{r.randint(0, 8)}",
        lambda: f"1-1-{r.randint(0, 3)},0-1-{r.randint(0, 8)}",
        lambda: f"0-1-{r.randint(0, 8)},2-1-1",
        lambda: r.choice([None, "", "junk", "1-1-5"]),
    ])()


def _replica(r, name: str) -> dict:
    def flag():
        return r.choice([True] * 6 + [False, None])

    current = _replica_position(r)
    return {"name": name, "ready": flag(), "io_running": flag(), "sql_running": flag(),
            "domain": r.choice([0] * 6 + [1, None]), "io_pos": current if r.random() < 0.6 else _replica_position(r),
            "current_pos": current}


def _promotion_port(a: dict):
    replicas = [{"node": x["name"], "ready": x["ready"], "io_running": x["io_running"],
                 "sql_running": x["sql_running"], "gtid_domain_id": x["domain"], "gtid_io_pos": x["io_pos"],
                 "gtid_current_pos": x["current_pos"]} for x in a["replicas"]]
    return outcome(async_failover.promotion_candidate, replicas)


def _recovery_args(r) -> dict:
    replicas = r.choice([0, 1, 2, 3, 3, 4])
    pods = [f"db-{i}" for i in range(replicas)] + ["db-9"]
    return {"name": "db", "replicas": replicas,
            "state": {p: random_reading(r, "state") for p in pods if r.random() < 0.6},
            "recovered": {p: random_reading(r, "bootstrap") for p in pods if r.random() < 0.5},
            "force": r.choice([None] * 8 + ["db-1", "nope"])}


def _recovery_port(a: dict):
    status = galera_recovery_state.RecoveryStatus(
        {p: as_reading(v) for p, v in a["state"].items()}, {p: as_reading(v) for p, v in a["recovered"].items()})
    nodes = [f"{a['name']}-{i}" for i in range(a["replicas"])]

    def source():
        found = status.bootstrap_source(nodes, a["force"])
        answer = {"pod": found.node}
        if found.bootstrap is not None:
            answer.update(uuid=found.bootstrap.uuid, seqno=found.bootstrap.seqno)
        return answer
    return {"ok": {"complete": status.is_complete(nodes), "source": outcome(source)}}


def _compare_port(a: dict):
    g, o = as_gtid(a["a"]), as_gtid(a["b"])
    return {"ok": {"less": outcome(g.less_than, o), "greater": outcome(g.greater_than, o),
                   "diff": outcome(g.diff, o)}}


CASES = {
    # pkg/replication/gtid.go
    "gtid_parse": Case(lambda r: {"raw": spaced(r, gtid_text(r))},
                       lambda a: outcome(lambda: gtid_json(gtid.parse(a["raw"])))),
    "gtid_parse_for_domain": Case(lambda r: {"raw": position(r), "domain": r.randint(0, 3)},
                                  lambda a: outcome(lambda: gtid_json(gtid.parse_for_domain(a["raw"], a["domain"])))),
    "gtid_compare": Case(lambda r: {"a": gtid_value(r), "b": None if r.random() < 0.05 else gtid_value(r)},
                         _compare_port),
    "gtid_raw_in_meta_file": Case(
        lambda r: {"data": r.choice(SPACES + [""]).join(
            spaced(r, t)
            for t in [r.choice(["mariadb-bin.000001", ""]), number(r), position(r), "x"][:r.randint(0, 4)])},
        lambda a: outcome(gtid.raw_gtid_in_binlog_info, a["data"].encode("utf-8"))),
    "gtid_parse_all": Case(lambda r: {"raw": position(r) if r.random() < 0.9 else r.choice(["", ",", " "])},
                           lambda a: outcome(lambda: [gtid_json(g) for g in gtid.parse_all(a["raw"])])),
    "gtid_filter_by_domain": Case(
        lambda r: {"gtids": [gtid_value(r, (0, 1, 2)) for _ in range(r.randint(0, 5))],
                   "domains": [r.randint(0, 3) for _ in range(r.randint(0, 3))]},
        lambda a: outcome(lambda: [gtid_json(g) for g in gtid.filter_by_domain([as_gtid(g) for g in a["gtids"]],
                                                                               *a["domains"])])),
    "gtid_to_position": Case(lambda r: {"gtids": [gtid_value(r, (0, 1, 2**32 - 1)) for _ in range(r.randint(0, 4))]},
                             lambda a: outcome(gtid.to_position, *[as_gtid(g) for g in a["gtids"]])),
    "gtid_merge_by_domain": Case(
        lambda r: {"lists": [[gtid_value(r, (0, 1, 2, 3)) for _ in range(r.randint(0, 4))]
                             for _ in range(r.randint(0, 3))]},
        lambda a: outcome(lambda: [gtid_json(g) for g in gtid.merge_by_domain(
            *[[as_gtid(g) for g in lst] for lst in a["lists"]])])),

    # pkg/galera/recovery/recovery.go
    "grastate_unmarshal": Case(lambda r: {"text": lines(r, [_grastate_line]) if r.random() < 0.3 else _grastate(r)},
                               lambda a: outcome(lambda: reading_json(galera_state.parse_grastate(
                                   a["text"].encode("utf-8"))))),
    "grastate_marshal": Case(lambda r: {**random_reading(r, "state"), "uuid": r.choice(UUIDS),
                                        "seqno": _seqno_ints(r), "version": r.choice(["2.1", "", "x y"])},
                             lambda a: outcome(lambda: as_reading(a).to_file().decode("utf-8"))),
    "bootstrap_validate": Case(lambda r: {**random_reading(r, "bootstrap"), "uuid": r.choice(UUIDS),
                                          "seqno": _seqno_ints(r)},
                               lambda a: outcome(as_reading(a).validate)),
    "bootstrap_unmarshal": Case(lambda r: {"text": lines(r, [_recovered_line])},
                                lambda a: outcome(lambda: reading_json(
                                    galera_state.parse_recovered_position(a["text"])))),
    "recoverer_compare": Case(lambda r: {"a": random_reading(r), "b": None if r.random() < 0.1 else random_reading(r)},
                              lambda a: outcome(galera_state.compare, as_reading(a["a"]), as_reading(a["b"]))),

    # pkg/galera/config
    "kv_marshal": Case(lambda r: {"key": _kv_text(r), "value": _kv_text(r), "quoted": r.random() < 0.5},
                       lambda a: outcome(galera_config.option_line, a["key"], a["value"], a["quoted"])),
    "kv_unmarshal": Case(lambda r: {"text": _kv_text(r)},
                         lambda a: outcome(galera_config.parse_option_line, a["text"])),
    "provider_options_marshal": Case(lambda r: {"options": {_option_key(r): _kv_text(r)
                                                            for _ in range(r.randint(0, 5))}},
                                     lambda a: outcome(galera_config.provider_options_text, a["options"])),
    "provider_options_unmarshal": Case(lambda r: {"text": _provider_text(r)},
                                       lambda a: outcome(galera_config.parse_provider_options, a["text"])),
    **{function: Case(lambda r: {"ip": ip(r)}, lambda a, ported=ported: outcome(ported, a["ip"]))
       for function, ported in (("wrap_ip", galera_config._wrapped), ("this_host_ip", galera_config._any_address),
                                ("sst_receive_address", galera_config._sst_receive_address),
                                ("gmcast_listen_address", galera_config._gmcast_listen_address),
                                ("ist_receive_address", galera_config._ist_receive_address))},
    "updated_config_line": Case(lambda r: {"line": _config_line(r), "ip": ip(r)},
                                lambda a: outcome(galera_config._updated_line, a["line"], a["ip"])),
    "update_config": Case(lambda r: {"config": lines(r, [_config_line]), "ip": ip(r)},
                          lambda a: outcome(galera_config.update_config, a["config"], a["ip"])),
    "galera_config_file": Case(_galera_config_args, _galera_config_port, 2000),

    # pkg/controller/replication/config.go, pkg/statefulset/statefulset.go
    "pod_index": Case(lambda r: {"name": _pod_name(r)}, lambda a: outcome(replication_config.node_index, a["name"])),
    "server_id": Case(lambda r: {"pod": _pod_name(r), "start": r.choice([0, 1, 10, -5, -20, 2**32 - 1, 2**32, 2**40])},
                      lambda a: outcome(lambda: replication_config.server_id(
                          replication_config.node_index(a["pod"]), a["start"]))),
    "replication_config": Case(_replication_args, _replication_port, upstream=_env),

    # pkg/controller/replication/relay_log.go, failover.go
    "has_relay_log_events": Case(
        lambda r: {"io_pos": _replica_position(r) if r.random() < 0.7 else position(r),
                   "current_pos": _replica_position(r) if r.random() < 0.7 else position(r),
                   "domain": r.choice([0, 0, 1, 2])},
        lambda a: outcome(async_failover.has_relay_log_events, a["io_pos"], a["current_pos"], a["domain"])),
    "furthest_advanced": Case(
        lambda r: {"candidates": [{"name": f"db-{i}", "gtid": None if r.random() < 0.1 else
                                   [r.choice([0, 0, 0, 1]), 1, r.randint(0, 6)]}
                                  for i in r.sample(range(9), r.randint(0, 5))]},
        lambda a: outcome(lambda: (async_failover.furthest_advanced(
            [{"node": c["name"], "position": as_gtid(c["gtid"])} for c in a["candidates"]]) or {}).get("node"))),
    "promotion_candidate": Case(lambda r: {"replicas": [_replica(r, f"db-{i}")
                                                        for i in r.sample(range(9), r.randint(0, 5))]},
                                _promotion_port),

    # pkg/controller/galera/recovery_status.go
    "recovery": Case(_recovery_args, _recovery_port),
    "valid_seqno": Case(lambda r: {"reading": None if r.random() < 0.1 else random_reading(r)},
                        lambda a: outcome(galera_recovery_state.valid_seqno, as_reading(a["reading"]))),
    "should_skip": Case(lambda r: {"reading": None if r.random() < 0.1 else random_reading(r)},
                        lambda a: outcome(galera_recovery_state.should_skip, as_reading(a["reading"]))),
}


# ---------------------------------------------------------------------------
# Where the port departs from upstream on purpose


@dataclass(frozen=True)
class Deviation:
    """A departure: for ``function``, ``applies(args, go, port)`` says that
    a difference is this one; ``reason`` says why the port does it."""

    function: str
    reason: str
    applies: Callable


def _python_ip(text):
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _mapped_ipv4(text) -> bool:
    address = _python_ip(text)
    return address is not None and address.version == 6 and address.ipv4_mapped is not None


def _single_other_domain(raw, domain) -> bool:
    if not isinstance(raw, str) or "," in raw:
        return False
    try:
        return gtid.parse(raw).domain_id != domain
    except DbaError:
        return False


def _uuid_values(text: str):
    for line in text.split("\n"):
        parts = line.split(":")
        if len(parts) == 2 and parts[0].strip() == "uuid":
            yield parts[1].strip()
    for line in text.split("\n"):
        parts = line.split("WSREP: Recovered position: ")
        if len(parts) == 2 and len(parts[1].split(":")) == 2:
            yield parts[1].split(":")[0].strip()


def _canonical_uuid(value: str) -> bool:
    return len(value) == 36 and value.count("-") == 4


_IPV6_BRACKETS = ("An IPv4-mapped IPv6 address is an IPv6 address: in brackets, and the IPv6 any address; "
                  "upstream's To4() takes it for IPv4 and writes it unbracketed before a port.")
_CANONICAL_UUID = ("Only the canonical 8-4-4-4-12 UUID form (any case); upstream's uuid.Parse also takes "
                   "{...}, urn:uuid: and 32 hex digits, which Galera never writes.")
_BREAKS_FILE = ("A value with a double quote, backslash or line break (or `;` and empty in a provider option) "
                "would break the option file; upstream writes it.")
_TYPED = "Typed inputs: the port checks the values upstream gets from validated Kubernetes objects."
_SINGLE_DOMAIN = ("A position of a single GTID is not taken for another domain than the one asked for; "
                  "upstream returns it without checking its domain.")


def _config_file_refusal(a: dict) -> bool:
    extra = a["provider_options"] or {}
    files = [a["ca"], a["server_cert"], a["server_key"]] + [a["client_cert"], a["client_key"]]
    return (a["sst"] == "mysqldump" or a["threads"] < 1 or not galera_config._PATH.fullmatch(a["lib_path"])
            or any(k in galera_config.ENGINE_PROVIDER_OPTIONS for k in extra)
            or any(not galera_config._NAME.fullmatch(k) or not v or galera_config._UNSAFE.search(v) or ";" in v
                   for k, v in extra.items())
            or (a["sst"] == "mariabackup" and galera_config._UNSAFE.search(a["root_password"]))
            or (a["tls"] and any(f and (not f.startswith("/") or ";" in f or galera_config._UNSAFE.search(f))
                                 for f in files))
            or (a["tls"] and not all(files[:3])))


def _replication_refusal(a: dict) -> bool:
    start = replication_config.SERVER_ID_START if a["start"] is None else a["start"]
    in_range = [v for v in (a["gtid_domain_id"], a["semi_sync_master_timeout"], a["sync_binlog"]) if v is not None]
    return (start < 0 or not 1 <= start + int(a["pod"].rsplit("-", 1)[1]) <= 2**32 - 1
            or any(not 0 <= v <= 2**32 - 1 for v in in_range)
            or not replication_config._BASENAME.fullmatch(a["name"]))


DEVIATIONS = [
    Deviation("gtid_parse_for_domain", _SINGLE_DOMAIN,
              lambda a, go, port: _single_other_domain(a["raw"], a["domain"]) and port_refuses(go, port)),
    Deviation("has_relay_log_events", _SINGLE_DOMAIN,
              lambda a, go, port: (_single_other_domain(a["io_pos"], a["domain"])
                                   or _single_other_domain(a["current_pos"], a["domain"]))),
    Deviation("promotion_candidate", _SINGLE_DOMAIN,
              lambda a, go, port: any(_single_other_domain(x["io_pos"], x["domain"])
                                      or _single_other_domain(x["current_pos"], x["domain"]) for x in a["replicas"])),
    Deviation("gtid_compare", "Upstream's Diff converts the uint64 difference to int: past 2^63-1 it turns "
              "negative (an upstream bug); the port answers the difference.",
              lambda a, go, port: a["b"] is not None and a["a"][0] == a["b"][0]
              and a["b"][2] - a["a"][2] > 2**63 - 1 and go["ok"]["diff"]["ok"] < 0),
    *[Deviation(fn, _CANONICAL_UUID,
                lambda a, go, port: port_refuses(go, port) and any(
                    not _canonical_uuid(u) for u in ([a["uuid"]] if "uuid" in a else _uuid_values(a["text"]))))
      for fn in ("grastate_unmarshal", "grastate_marshal", "bootstrap_validate", "bootstrap_unmarshal")],
    *[Deviation(fn, _IPV6_BRACKETS, lambda a, go, port: _mapped_ipv4(a["ip"]))
      for fn in ("wrap_ip", "this_host_ip", "sst_receive_address", "gmcast_listen_address", "ist_receive_address",
                 "updated_config_line", "update_config")],
    Deviation("galera_config_file", _IPV6_BRACKETS, lambda a, go, port: _mapped_ipv4(a["pod_ip"])),
    Deviation("provider_options_unmarshal", "Empty parts (a trailing `;`) are skipped; upstream fails on them.",
              lambda a, go, port: not failed(port) and failed(go)
              and any(not p.strip() for p in a["text"].strip().split(";"))),
    Deviation("updated_config_line", "Empty provider option parts are skipped (see provider_options_unmarshal).",
              lambda a, go, port: not failed(port) and failed(go) and ";" in a["line"]),
    Deviation("update_config", "Empty provider option parts are skipped (see provider_options_unmarshal).",
              lambda a, go, port: not failed(port) and failed(go) and ";" in a["config"]),
    Deviation("update_config", "The new address is checked first; upstream checks it only on the lines that "
              "need it and writes it unchecked into wsrep_node_address.",
              lambda a, go, port: port_refuses(go, port) and failed(outcome(galera_config._ip, a["ip"]))),
    Deviation("galera_config_file", f"{_TYPED} {_BREAKS_FILE} The engine sets its provider options; others may "
              "not override them. No mysqldump state transfer: the server package has no mariadb-dump.",
              lambda a, go, port: port_refuses(go, port) and _config_file_refusal(a)),
    Deviation("galera_config_file", "Without client certificate and key, the state transfer's side uses the "
              "node's; upstream writes empty tcert and tkey.",
              lambda a, go, port: a["tls"] and a["tls_sst"] and not (a["client_cert"] and a["client_key"])),
    Deviation("pod_index", "Node names end in -<digits>; upstream's Atoi also takes a sign, and a name without `-`.",
              lambda a, go, port: port_refuses(go, port)
              and ("-" not in a["name"] or a["name"].rsplit("-", 1)[1][:1] in "+-")),
    Deviation("server_id", "Node names end in -<digits> (see pod_index), and a server id is 1 to 2^32-1 "
              "from a start of at least 0; upstream adds whatever it gets.",
              lambda a, go, port: port_refuses(go, port) and (
                  failed(outcome(replication_config.node_index, a["pod"])) or a["start"] < 0
                  or not 1 <= go["ok"] <= 2**32 - 1)),
    Deviation("replication_config", f"{_TYPED} A server id is 1 to 2^32-1, gtid_domain_id, the timeout and "
              "sync_binlog 0 to 2^32-1, the log base name letters, digits, `-` and `_`.",
              lambda a, go, port: port_refuses(go, port) and _replication_refusal(a)),
]


# ---------------------------------------------------------------------------
# The test


@pytest.mark.parametrize("function", sorted(CASES))
def test_the_port_answers_as_upstream(upstream, function):
    case = CASES[function]
    r = random.Random(f"{SEED}-{function}")
    vectors = [case.vectors(r) for _ in range(case.count)]
    answers = upstream([{"fn": function, "args": case.upstream(v) if case.upstream else v} for v in vectors])
    deviations = [d for d in DEVIATIONS if d.function == function]
    unexpected, accepted = [], {}
    for args, go in zip(vectors, answers):
        port = case.port(args)
        if "panic" not in go and _plain(go) == _plain(port):
            continue
        deviation = next((d for d in deviations if "panic" not in go and d.applies(args, go, port)), None)
        if deviation is None:
            unexpected.append((args, go, port))
        else:
            accepted[deviation.reason] = accepted.get(deviation.reason, 0) + 1
    for reason, count in accepted.items():
        print(f"{function}: {count} of {len(vectors)} differ as accepted: {reason}")
    assert not unexpected, f"{len(unexpected)} of {len(vectors)} differ:\n" + "\n".join(
        f"  {json.dumps(a, ensure_ascii=False)}\n    upstream: {json.dumps(g, ensure_ascii=False)}\n"
        f"    port:     {json.dumps(p, ensure_ascii=False)}" for a, g, p in unexpected[:12])
