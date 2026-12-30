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

"""Tests for the monitoring components on containers - ``agent`` and
``monitoring`` (:mod:`dba_core.lib.cluster.monitoring`) - through the
topology tools, against the engine of :mod:`..fake_docker`."""

# cSpell:ignore mysqlsh MariaDB otelcol

import json

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments
from dba_plugin.dba_core.lib.cluster import dashboards, monitoring
from dba_plugin.dba_core.lib.topology import catalogue as cat, document as doc_lib, validation
from dba_plugin.dba_core.tests.fake_docker import docker, packages  # noqa: F401 - the fixtures
from dba_plugin.dba_core.tests.fixtures import task_ended as ended
from dba_plugin.dba_core.tests.unit.test_container_deployments import engine, files  # noqa: F401 - the fixtures
from dba_plugin.dba_core.tests.unit.test_node_commands import act

DB = ["shop-local-db-1", "shop-local-db-2"]
MGMT = "shop-local-mgmt-1"


@pytest.fixture
def project(tmp_path):
    """An async set of two, its nodes with an agent, and a management node."""
    path = str(tmp_path / "shop.topology.json")
    document = doc_lib.new_document("shop", "11.8", kind="async", nodes=2)
    document["targets"]["local"].pop("publish", None)
    document["design"]["groups"]["db"]["components"] = ["mariadb", "agent"]
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring"], "count": 1}
    doc_lib.save(path, document)
    return path


def plan(project, files) -> dict:
    return deployments.get_deployment(project, "local", detail="plan", store=files)


def edit(project, change) -> None:
    document = doc_lib.load(project)
    change(document["design"])
    doc_lib.save(project, document)


def content(engine, container, path) -> str:
    return engine.by_name(container)["files"][path]["data"].decode()


def starts(engine, *names) -> dict:
    return {n: (engine.by_name(n)["Id"], engine.by_name(n)["State"]["Starts"]) for n in names}


def parts(node, component) -> list:
    return [f"{node}-{name}" for name in cat.SERVICES[component]]


def test_a_deploy_sets_up_the_agents_and_the_management_node(engine, project, files):
    changes = [(c["op"], c["name"]) for c in plan(project, files)["changes"] if c["what"] == "component"]
    assert {("create", f"{n}/agent") for n in DB} | {("create", f"{MGMT}/monitoring")} <= set(changes)
    result = act("deploy", project, files)
    assert result["state"] == "ok", result
    states = {c["id"]: c["state"] for n in result["nodes"] for c in n["components"]}
    assert states == {**{f"{n}/{c}": "running" for n in DB for c in ("mariadb", "agent")},
                      f"{MGMT}/monitoring": "running"}
    assert {"component": "monitoring", "url": "http://127.0.0.1:3300/", "purpose": "dashboards"} in result["endpoints"]
    for name in (*parts(DB[0], "agent"), *parts(MGMT, "monitoring")):
        container = engine.by_name(name)
        node = engine.by_name(DB[0] if name.startswith(DB[0]) else MGMT)
        assert container["HostConfig"]["NetworkMode"] == f"container:{node['Id']}"
    # the exporters are read on the loopback address, and only the collector sends
    config = json.loads(content(engine, f"{DB[0]}-agent", monitoring.COLLECTOR_CONFIG))
    jobs = {j["job_name"]: j for j in config["receivers"]["prometheus"]["config"]["scrape_configs"]}
    assert set(jobs) == {"node", "mariadb"} and jobs["mariadb"]["scrape_interval"] == "15s"
    assert jobs["node"]["static_configs"] == [{"targets": ["127.0.0.1:9100"], "labels": {
        "instance": DB[0], "dba_group": "db", "dba_set": "main"}}]
    assert config["exporters"]["otlp_http"]["endpoint"] == f"http://{MGMT}:4318"
    again = plan(project, files)
    assert again["changes"] == [] and again["in_sync"] is True, again["changes"]
    before = starts(engine, *parts(DB[0], "agent"), *parts(MGMT, "monitoring"))
    assert {s["status"] for s in act("deploy", project, files)["stages"]} == {"skipped"}
    assert starts(engine, *before) == before


def test_the_monitoring_account_is_the_sets_and_its_password_stays_in_the_exporters(engine, project, files):
    act("deploy", project, files)
    texts = {content(engine, f"{n}-agent_mariadb", monitoring.EXPORTER_CONFIG) for n in DB}
    assert len(texts) == 1, "one account per set"
    [text] = texts
    password = next(line for line in text.splitlines() if line.startswith("password="))[9:]
    assert engine.by_name(f"{DB[0]}-agent_mariadb")["files"][monitoring.EXPORTER_CONFIG]["mode"] == 0o600
    shown = json.dumps([files.list_records(), files.list_history(files.list_records()[0]["deployment_id"]),
                        [c["Config"] for c in engine.containers.values()]])
    assert len(password) > 20 and password not in shown


def test_a_changed_setting_restarts_only_what_it_changes(engine, project, files):
    act("deploy", project, files)
    server, exporters = f"{DB[0]}-mariadb", [f"{DB[0]}-agent_node", f"{DB[0]}-agent_mariadb"]
    before = starts(engine, server, *exporters, f"{DB[0]}-agent", MGMT)
    edit(project, lambda design: design.update(components={"agent": {"interval": 5}, "monitoring": {"retention_days": 3}}))
    assert [(c["op"], c["name"]) for c in plan(project, files)["changes"]] == [
        ("configure", f"{DB[0]}/agent"), ("configure", f"{DB[1]}/agent"), ("configure", f"{MGMT}/monitoring")]
    assert act("deploy", project, files)["state"] == "ok"
    after = starts(engine, *before)
    assert after.pop(f"{DB[0]}-agent") != before.pop(f"{DB[0]}-agent") and after == before
    assert '"scrape_interval": "5s"' in content(engine, f"{DB[0]}-agent", monitoring.COLLECTOR_CONFIG)
    assert "--storage.tsdb.retention.time=3d" in engine.by_name(f"{MGMT}-monitoring")["Config"]["Cmd"]
    # the dashboards' rates span the agents' interval
    source = f"{monitoring.CONFIG_DIR}/provisioning/datasources/prometheus.yaml"
    assert json.loads(content(engine, f"{MGMT}-monitoring_grafana", source))["datasources"][0]["jsonData"] == {
        "timeInterval": "5s"}
    assert plan(project, files)["in_sync"] is True


def test_monitoring_comes_to_a_running_deployment_and_goes_without_touching_its_servers(engine, project, files):
    def without(design):
        design["groups"].pop("mgmt")
        design["groups"]["db"]["components"] = ["mariadb"]

    def with_it(design):
        design["groups"]["mgmt"] = {"components": ["monitoring"], "count": 1}
        design["groups"]["db"]["components"] = ["mariadb", "agent"]

    edit(project, without)
    assert act("deploy", project, files)["state"] == "ok"
    before = starts(engine, *DB, *[f"{n}-mariadb" for n in DB])
    edit(project, with_it)
    result = act("deploy", project, files)
    assert result["state"] == "ok" and starts(engine, *before) == before
    assert [c["component"] for c in result["nodes"][0]["components"]] == ["mariadb", "agent"]
    # by its id alone, the status still knows of them
    [record] = files.list_records()
    status = deployments.get_deployment(deployment_id=record["deployment_id"], store=files)
    assert "agent" in [c["component"] for c in status["nodes"][0]["components"]]
    edit(project, without)
    assert ("delete", f"{DB[0]}/agent") in [(c["op"], c["name"]) for c in plan(project, files)["changes"]]
    result = act("deploy", project, files)
    assert result["state"] == "ok" and starts(engine, *before) == before, result
    assert not [c for c in engine.containers.values() if "agent" in c["Name"] or "monitoring" in c["Name"]]
    assert plan(project, files)["in_sync"] is True


def test_a_service_gone_or_stopped_shows_and_the_next_deploy_brings_it_back(engine, project, files):
    act("deploy", project, files)
    engine.by_name(f"{DB[0]}-agent_mariadb")["State"].update(Status="exited", Running=False, ExitCode=1)
    for name in parts(DB[1], "agent"):
        del engine.containers[engine.by_name(name)["Id"]]
    status = deployments.get_deployment(project, "local", store=files)
    states = {c["id"]: c["state"] for n in status["nodes"] for c in n["components"]}
    assert states[f"{DB[0]}/agent"] == "failed" and states[f"{DB[1]}/agent"] == "missing"
    assert status["state"] == "degraded"
    del engine.containers[engine.by_name(f"{MGMT}-monitoring_grafana")["Id"]]
    status = deployments.get_deployment(project, "local", store=files)
    assert f"{MGMT}/monitoring" in [c["id"] for n in status["nodes"] for c in n["components"] if c["state"] == "missing"]
    assert act("deploy", project, files)["state"] == "ok"


def test_the_node_commands_and_logs_reach_every_service(engine, project, files):
    act("deploy", project, files)
    act("stop", project, files, component=f"{DB[0]}/agent")
    assert {engine.by_name(n)["State"]["Status"] for n in parts(DB[0], "agent")} == {"exited"}
    act("start", project, files, component=f"{DB[0]}/agent")
    assert {engine.by_name(n)["State"]["Status"] for n in parts(DB[0], "agent")} == {"running"}
    lines = deployments.get_deployment(project, "local", detail="logs", component=f"{MGMT}/monitoring",
                                       store=files)["lines"]
    assert [line for line in lines if line.startswith("--- ")] == [f"--- {n}" for n in cat.SERVICES["monitoring"]]


def test_only_the_collectors_asked_for_run(engine, project, files):
    act("deploy", project, files)
    edit(project, lambda design: design.update(components={"agent": {"collectors": ["node"]}}))
    act("deploy", project, files)
    assert engine.by_name(f"{DB[0]}-agent_mariadb") is None and engine.by_name(f"{DB[0]}-agent_node") is not None
    assert plan(project, files)["in_sync"] is True
    edit(project, lambda design: design.update(components={"agent": {"collectors": ["redis"]}}))
    [blocked] = plan(project, files)["blocked"]
    assert "must be one of: node, mariadb; not 'redis'" in blocked["message"]


def test_a_failed_image_fetch_fails_the_deploy_after_the_sets_and_the_next_completes_it(engine, project, files,
                                                                                        monkeypatch):
    from dba_plugin.dba_core.lib.container import engine as engine_lib

    pull = engine_lib.EngineClient.pull

    def refused(self, name, on_line=None):
        raise engine_lib.EngineError(f"Pulling the image {name} failed: no route")

    monkeypatch.setattr(engine_lib.EngineClient, "pull", refused)
    snapshot = ended(deployments.run_action("deploy", project, "local", store=files))
    assert snapshot["status"] == task_manager.FAILED and "prom/prometheus" in str(snapshot["error"])
    assert engine.by_name(f"{DB[0]}-mariadb")["State"]["Status"] == "running"
    assert files.list_records()[0]["ca_certificates"], "clients can check the servers all the same"
    monkeypatch.setattr(engine_lib.EngineClient, "pull", pull)
    assert act("deploy", project, files)["state"] == "ok"


def test_a_node_that_does_not_answer_is_passed_over_and_the_next_deploy_completes_it(engine, project, files,
                                                                                    monkeypatch):
    from dba_plugin.dba_core.lib.access.base import NodeUnreachable

    apply = monitoring._apply

    def refused(access, service):
        if access.node["name"] == DB[1]:
            raise NodeUnreachable("It does not run.")
        return apply(access, service)

    def unreadable(access):
        if access.node["name"] == DB[0]:   # asked first
            raise NodeUnreachable("It does not run.")
        return None

    monkeypatch.setattr(monitoring, "_apply", refused)
    monkeypatch.setattr(monitoring, "_kept_password", unreadable)
    result = act("deploy", project, files)
    assert {c["id"]: c["state"] for n in result["nodes"] for c in n["components"] if c["component"] == "agent"} == {
        f"{DB[0]}/agent": "running", f"{DB[1]}/agent": "missing"}
    monkeypatch.setattr(monitoring, "_apply", apply)
    assert act("deploy", project, files)["state"] == "ok"


def test_an_engine_too_small_for_the_monitoring_too_is_refused(engine, project, files):
    engine.memory = 1600 * 1024 ** 2   # enough for the three nodes without it
    [blocked] = plan(project, files)["blocked"]
    assert "MiB of memory" in blocked["message"]


def test_an_agent_with_nothing_to_read_still_gets_settings_its_collector_starts_with():
    node = {"name": "n", "group": "proxy", "components": ["nginx"]}
    [service] = monitoring._agent(node, {"collectors": ["mariadb"]}, MGMT, None, False)
    config = json.loads(service.files[monitoring.COLLECTOR_CONFIG].data)
    assert config["receivers"] == {"nop": {}} and config["service"]["pipelines"]["metrics"]["receivers"] == ["nop"]


def test_on_vms_it_is_said_to_come_later():
    document = doc_lib.new_document("shop", "11.8")
    document["design"]["groups"]["db"]["components"] = ["mariadb", "agent"]
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring"], "count": 1}
    assert not [f for f in validation.validate(document) if f["code"] == "not_available"]
    document["targets"]["lab"] = {"vendor": "proxmox", "groups": {"db": {"size": "2c-4g"}, "mgmt": {"size": "1c-1g"}}}
    found = [f for f in validation.validate(document) if f["code"] == "not_available"]
    assert len(found) == 2 and all(f["targets"] == ["lab"] and f["severity"] == "warning" for f in found)


def test_tls_required_has_the_exporter_log_in_over_tls():
    assert b"tls=" not in monitoring._exporter_config("x", False)
    assert b"tls=skip-verify\n" in monitoring._exporter_config("x", True)


def test_every_dashboard_has_its_panels_and_the_home_page_is_one():
    built = dashboards.build()
    assert set(built) == {"servers", "replication", "galera", "hosts"} and dashboards.HOME in built
    for dashboard in built.values():
        assert dashboard["panels"] and len({p["id"] for p in dashboard["panels"]}) == len(dashboard["panels"])
        assert all(t["expr"].count("{") == t["expr"].count("}") for p in dashboard["panels"] for t in p["targets"])
    assert cat.monitoring_component("agent_node") == "agent" and cat.monitoring_component("mariadb") is None
