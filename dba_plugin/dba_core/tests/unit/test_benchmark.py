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

"""The benchmark action (lib/cluster/benchmark.py): its options and report
parsing, and runs on the fake container engine."""

# cSpell:ignore MariaDB sysbench

import pytest

from dba_plugin.dba_core.lib import deployments
from dba_plugin.dba_core.lib.cluster import benchmark as benchmark_lib
from dba_plugin.dba_core.lib.container import images
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import document as doc_lib, needs
from dba_plugin.dba_core.tests.fake_docker import docker, packages  # noqa: F401 - the fixtures
from dba_plugin.dba_core.tests.fake_server import SYSBENCH_REPORT, serve
from dba_plugin.dba_core.tests.unit.test_container_async import address, failed, run
from dba_plugin.dba_core.tests.unit.test_container_deployments import (  # noqa: F401 - the fixtures
    engine, files, node_containers)

DB = [f"shop-local-db-{i}" for i in (1, 2, 3)]


def test_the_options_have_defaults():
    assert benchmark_lib.check_options({}) == {"workloads": ["read_only", "read_write", "write_only"],
                                               "seconds": 60, "threads": None, "allow_data": False}
    assert benchmark_lib.check_options({"workloads": ["write_only", "write_only"], "seconds": 10, "threads": 4,
                                        "allow_data": True})["workloads"] == ["write_only"]


@pytest.mark.parametrize("options, refusal", [
    ({"workloads": ["oltp"]}, "`workloads` is a list of"),
    ({"workloads": []}, "`workloads` is a list of"),
    ({"seconds": 5}, "`seconds` is a whole number of seconds from 10 to 3600."),
    ({"seconds": "60"}, "`seconds` is a whole number"),
    ({"threads": 0}, "`threads` is a whole number from 1 to 1024."),
    ({"allow_data": "yes"}, "`allow_data` is true or false."),
    ({"tables": 4}, "The benchmark takes no option `tables`."),
])
def test_what_the_options_refuse(options, refusal):
    with pytest.raises(DbaError, match=refusal.replace("(", r"\(")):
        benchmark_lib.check_options(options)


def test_a_report_gives_its_figures():
    assert benchmark_lib.parse(SYSBENCH_REPORT) == {"transactions_per_second": 83.31, "queries_per_second": 1666.2,
                                                    "latency_p95_ms": 21.89, "ignored_errors": 2}
    with pytest.raises(DbaError, match="sysbench gave no report: FATAL: no such table"):
        benchmark_lib.parse(b"FATAL: no such table\n")


def test_vms_get_the_benchmark_later():
    refused = needs.refusal("benchmark", vendor="hetzner", kind="async", capabilities={"node_access"})
    assert refused.kind == needs.NOT_YET
    assert refused.reason == "it needs a client apart from the servers, which a later version " \
                           "brings to this target"


# --- On containers -------------------------------------------------------------------------


def _topology(tmp_path, kind):
    folder = tmp_path / "shop"
    folder.mkdir()
    path = str(folder / "shop.topology.json")
    doc_lib.save(path, doc_lib.new_document("shop", "11.8", kind=kind, nodes=3))
    return path


@pytest.fixture
def async_set(engine, tmp_path, files):
    topology = _topology(tmp_path, "async")
    servers = serve(engine)
    run("deploy", topology, files)
    return topology, servers


def test_an_async_set_is_benchmarked_writes_on_the_writer_reads_on_every_member(engine, async_set, files):
    topology, servers = async_set
    result = run("benchmark", topology, files, options={"seconds": 10})
    addresses = [address(engine, name) for name in DB]
    assert servers.sysbench_runs == [("oltp_read_write", addresses[:1], "prepare"),
                                     ("oltp_read_only", addresses, "run"),
                                     ("oltp_read_write", addresses[:1], "run"),
                                     ("oltp_write_only", addresses[:1], "run")]
    figures = {"transactions_per_second": 83.31, "queries_per_second": 1666.2, "latency_p95_ms": 21.89,
               "ignored_errors": 2}
    assert result["benchmark"] == {
        "set": "main", "seconds": 10, "tls": True,
        "sizing": {"tables": 8, "table_size": 33554, "threads": 8, "cores": 4, "buffer_pool_bytes": 134217728},
        "workloads": {"read_only": {**figures, "targets": DB}, "read_write": {**figures, "targets": DB[:1]},
                      "write_only": {**figures, "targets": DB[:1]}}}
    assert result["summary"] == (
        "`main`: read_only 83 transactions/s (95th percentile 21.9 ms); read_write 83 transactions/s (95th "
        "percentile 21.9 ms); write_only 83 transactions/s (95th percentile 21.9 ms), with 8 threads over 8 tables "
        "of 33554 rows. `shop/local` is ok.")
    stages = [s["name"] for s in result["stages"]]
    assert stages[:4] == ["Prepare the benchmark client", "Issue the benchmark's client certificate",
                          f"Create the schema `dba_benchmark` and its account on {DB[0]}",
                          f"Load 8 tables of 33554 rows on {DB[0]}"]
    assert f"Wait until {DB[1]} holds the benchmark's tables" in stages
    assert stages[-3:] == [f"Drop the schema `dba_benchmark` and its account on {DB[0]}",
                           f"Wait until {DB[1]} applied the benchmark's writes",
                           f"Wait until {DB[2]} applied the benchmark's writes"]
    assert "dba_benchmark" not in servers[DB[0]].schemas
    assert ("dba_benchmark", "%") not in servers[DB[0]].users
    assert [i for i in engine.images if i.startswith(images.CLIENT_REPOSITORY + ":sysbench-")]
    assert not [c for c in node_containers(engine) if "-sysbench-" in c], "the client containers are removed"

    [record] = [r for r in deployments.get_deployment(topology, "local", detail="history", store=files)["records"]
                if r["action"] == "benchmark"]
    assert record["status"] == "succeeded" and record["benchmark"] == result["benchmark"]


def test_a_set_holding_data_needs_allow_data_and_a_yes(engine, async_set, files):
    topology, servers = async_set
    servers[DB[0]].user_data = ["shop"]
    with pytest.raises(DbaError, match="`main` holds data in `shop`. .*give the option `allow_data`"):
        deployments.change_deployment("benchmark", topology, "local", store=files)
    asked = []

    def no(question):
        asked.append(question)
        return False

    with pytest.raises(DbaError, match="The user did not confirm it. Nothing was done."):
        deployments.change_deployment("benchmark", topology, "local", store=files, options={"allow_data": True},
                                      ask=no)
    assert asked == ["`main` in `shop/local` holds data in `shop`. The benchmark adds the schema `dba_benchmark`, "
                     "drops it afterwards, and loads the servers for about 4 minutes. Run it?"]
    with pytest.raises(DbaError, match="cannot be asked here"):
        deployments.change_deployment("benchmark", topology, "local", store=files, options={"allow_data": True})
    assert servers.sysbench_runs == []

    result = run("benchmark", topology, files, options={"allow_data": True, "workloads": ["read_only"],
                                                        "seconds": 10}, ask=lambda question: True)
    assert list(result["benchmark"]["workloads"]) == ["read_only"]


def test_a_failed_workload_drops_the_schema_and_says_what_failed(engine, async_set, files, monkeypatch):
    topology, servers = async_set

    def broken(output):
        raise DbaError("sysbench gave no report: injected")

    monkeypatch.setattr(benchmark_lib, "parse", broken)
    assert "sysbench gave no report: injected" in failed("benchmark", topology, files, options={"seconds": 10})
    assert "dba_benchmark" not in servers[DB[0]].schemas
    assert ("dba_benchmark", "%") not in servers[DB[0]].users
    [record] = [r for r in deployments.get_deployment(topology, "local", detail="history", store=files)["records"]
                if r["action"] == "benchmark"]
    assert record["status"] == "failed" and "benchmark" not in record


def test_sysbench_saying_fatal_fails_the_run_though_it_ends_with_0(engine, async_set, files, monkeypatch):
    topology, servers = async_set
    real = benchmark_lib._create
    monkeypatch.setattr(benchmark_lib, "_create", lambda access, password: real(access, "another password"))
    error = failed("benchmark", topology, files, options={"seconds": 10})
    assert error == "sysbench failed (exit code 0): FATAL: error 1045: Access denied for user 'dba_benchmark'@'%'"
    assert "dba_benchmark" not in servers[DB[0]].schemas


def test_a_set_without_tls_is_benchmarked_without_it(engine, tmp_path, files):
    topology = _topology(tmp_path, "async")
    document = doc_lib.load(topology)
    document["design"]["sets"]["main"]["tls"] = "off"
    doc_lib.save(topology, document)
    servers = serve(engine)
    run("deploy", topology, files)
    result = run("benchmark", topology, files, options={"seconds": 10, "workloads": ["write_only"]})
    assert result["benchmark"]["tls"] is False
    assert [s["status"] for s in result["stages"] if s["name"] == "Issue the benchmark's client certificate"] == [
        "skipped"]


def test_a_galera_set_spreads_its_reads_over_every_synced_member(engine, tmp_path, files):
    topology = _topology(tmp_path, "galera")
    servers = serve(engine)
    run("deploy", topology, files)
    result = run("benchmark", topology, files, options={"seconds": 10, "workloads": ["read_only", "write_only"]})
    assert result["benchmark"]["workloads"]["read_only"]["targets"] == DB
    assert result["benchmark"]["workloads"]["write_only"]["targets"] == DB[:1]
    assert [run_[1] for run_ in servers.sysbench_runs[1:]] == [[address(engine, n) for n in DB],
                                                               [address(engine, DB[0])]]


def test_a_replica_that_does_not_replicate_serves_no_reads(engine, async_set, files):
    topology, servers = async_set
    servers[DB[2]].replicating = False
    result = run("benchmark", topology, files, options={"seconds": 10, "workloads": ["read_only"]})
    assert result["benchmark"]["workloads"]["read_only"]["targets"] == DB[:2]


def test_a_set_without_a_writer_is_refused_before_anyone_is_asked(engine, async_set, files):
    topology, servers = async_set
    for name in DB:
        servers[name].variables["read_only"] = "1"
    with pytest.raises(DbaError, match="No member of `main` takes writes: start the set, or deploy, first."):
        deployments.change_deployment("benchmark", topology, "local", store=files)


def test_the_benchmark_is_on_a_set_only(engine, async_set, files):
    topology, _ = async_set
    with pytest.raises(DbaError, match="`benchmark` applies to a set, not to a node."):
        deployments.change_deployment("benchmark", topology, "local", node=DB[0], store=files)
