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
from dba_plugin.dba_core.lib.general import DbaError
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


def fast(engine, node):
    return engine.by_name(f"{node}-agent_fast"), engine.by_name(f"{node}-agent_fast_timer")


def test_set_collection_runs_a_faster_collector_beside_the_agent_until_its_timer_ends(engine, project, files):
    act("deploy", project, files)
    before = starts(engine, *parts(DB[0], "agent"))
    result = act("set_collection", project, files, node=DB[0], options={"interval": 1, "duration": 60})
    assert result["collection"]["nodes"] == [DB[0]] and result["collection"]["interval"] == 1
    assert result["summary"].startswith(f"`{DB[0]}` collects every second until ")
    collector, timer = fast(engine, DB[0])
    assert timer["Config"]["Entrypoint"] + timer["Config"]["Cmd"] == ["sleep", "60"]
    # the kernel ends the collector with the timer, and the engine removes both; no boot brings them back
    assert collector["HostConfig"]["PidMode"] == f"container:{DB[0]}-agent_fast_timer"
    for container in (collector, timer):
        assert container["HostConfig"]["AutoRemove"] and container["HostConfig"]["RestartPolicy"] == {"Name": "no"}
        assert container["State"]["Status"] == "running"
    config = json.loads(content(engine, f"{DB[0]}-agent_fast", monitoring.COLLECTOR_CONFIG))
    jobs = config["receivers"]["prometheus"]["config"]["scrape_configs"]
    assert [(j["job_name"], j["scrape_interval"], j["scrape_timeout"]) for j in jobs] == [
        ("node", "1s", "1s"), ("mariadb", "1s", "1s")]
    assert fast(engine, DB[1]) == (None, None) and starts(engine, *before) == before
    assert plan(project, files)["in_sync"] is True
    [record] = files.list_records()
    assert files.list_history(record["deployment_id"])[0]["collection"] == result["collection"]


def test_set_collection_again_replaces_it_and_a_duration_of_0_ends_it(engine, project, files):
    act("deploy", project, files)
    act("set_collection", project, files, options={"interval": 5})
    result = act("set_collection", project, files, set_name="main", options={"interval": 2, "collectors": ["node"]})
    assert result["collection"]["nodes"] == DB
    config = json.loads(content(engine, f"{DB[1]}-agent_fast", monitoring.COLLECTOR_CONFIG))
    assert [j["job_name"] for j in config["receivers"]["prometheus"]["config"]["scrape_configs"]] == ["node"]
    assert fast(engine, DB[1])[1]["Config"]["Cmd"] == ["600"]
    assert "interval again" in act("set_collection", project, files, options={"duration": 0})["summary"]
    assert fast(engine, DB[0]) == fast(engine, DB[1]) == (None, None)
    assert "already" in act("set_collection", project, files, options={"duration": 0})["summary"]


def test_a_stopped_agent_stops_its_faster_collector(engine, project, files):
    act("deploy", project, files)
    act("set_collection", project, files, options={"interval": 1})
    act("stop", project, files, component=f"{DB[0]}/agent")
    assert fast(engine, DB[0]) == (None, None) and None not in fast(engine, DB[1])


def test_an_agent_taken_off_takes_its_faster_collector_along(engine, project, files):
    act("deploy", project, files)
    act("set_collection", project, files, options={"interval": 1})
    edit(project, lambda design: (design["groups"].pop("mgmt"), design["groups"]["db"].update(components=["mariadb"])))
    act("deploy", project, files)
    assert fast(engine, DB[0]) == (None, None)


def test_a_deploy_that_changes_the_agent_ends_its_faster_collector(engine, project, files):
    act("deploy", project, files)
    act("set_collection", project, files, options={"interval": 1})
    act("deploy", project, files)
    assert None not in fast(engine, DB[0]), "nothing changed"
    edit(project, lambda design: design.setdefault("components", {}).update(agent={"collectors": ["node"]}))
    act("deploy", project, files)
    assert fast(engine, DB[0]) == (None, None)


def test_set_collection_fetches_the_collectors_image_where_the_engine_lacks_it(engine, project, files):
    act("deploy", project, files)
    del engine.images[monitoring.COLLECTOR_IMAGE]   # the agents run another version's
    act("set_collection", project, files, options={"interval": 1})
    assert monitoring.COLLECTOR_IMAGE in engine.images and None not in fast(engine, DB[0])


def test_a_faster_collector_that_ends_at_once_fails_the_action(engine, project, files, monkeypatch):
    from dba_plugin.dba_core.lib.access.container import ContainerAccess

    act("deploy", project, files)
    run_for = ContainerAccess._run_for

    def ends(self, component, *args, **kwargs):
        run_for(self, component, *args, **kwargs)
        if self.node["name"] == DB[0]:
            self._remove_service(component)   # as the engine does with one that ended

    monkeypatch.setattr(ContainerAccess, "_run_for", ends)
    result = ended(deployments.run_action("set_collection", project, "local", store=files, options={"interval": 1}))
    assert result["status"] != "COMPLETED" and f"ended at once on `{DB[0]}`" in str(result)
    assert fast(engine, DB[0]) == fast(engine, DB[1]) == (None, None)


def test_the_policy_of_set_collection_sees_the_set_and_group_of_the_node(engine, project, files, monkeypatch):
    act("deploy", project, files)
    [record] = files.list_records()
    seen = {}

    def check(*args, labels=None, **kwargs):
        seen.update(labels)
        raise DbaError("refused")

    monkeypatch.setattr(deployments.policy_lib, "check_call", check)
    with pytest.raises(DbaError, match="refused"):
        deployments.run_action("set_collection", deployment_id=record["deployment_id"], node=DB[0], store=files,
                               options={"interval": 1})
    assert (seen["dba_set"], seen["dba_group"]) == ("main", "db")


def test_a_container_the_engine_is_removing_already_is_waited_for(monkeypatch):
    from dba_plugin.dba_core.lib.container import engine as engine_lib

    client = engine_lib.EngineClient(engine_lib.parse_endpoint("unix:///nowhere.sock"))
    there = [{"Id": "1"}, None]

    def request(*args, **kwargs):
        raise engine_lib.EngineError("removal of container 1 is already in progress", 409)

    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(client, "container", lambda name: there.pop(0))
    client.remove_container("1")
    assert there == []


@pytest.mark.parametrize("arguments, message", [
    ({"options": {}}, "option `interval`"), ({"options": {"interval": 0}}, "interval must be at least 1"),
    ({"options": {"interval": 1, "duration": 5}}, "`duration` must be .* from 10 to 86400, or 0"),
    ({"options": {"interval": 1, "duration": 86401}}, "`duration` must be"),
    ({"options": {"interval": 1, "collectors": ["redis"]}}, "must be one of: node, mariadb"),
    ({"options": {"interval": 1, "collectors": []}}, "names one or more"),
    ({"options": {"interval": 1, "duration": 0}}, "takes no `interval`"),
    ({"options": {"interval": 15}}, "No agent would collect more often"),
    ({"options": {"interval": 1}, "node": MGMT}, "There is no `agent`"),
])
def test_what_set_collection_refuses(engine, project, files, arguments, message):
    act("deploy", project, files)
    with pytest.raises(DbaError, match=message):
        deployments.run_action("set_collection", project, "local", store=files, **arguments)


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
    built = dashboards.build(15)
    assert set(built) == {"servers", "replication", "galera", "hosts"} and dashboards.HOME in built
    for dashboard in built.values():
        assert dashboard["panels"] and len({p["id"] for p in dashboard["panels"]}) == len(dashboard["panels"])
        assert all(t["expr"].count("{") == t["expr"].count("}") for p in dashboard["panels"] for t in p["targets"])
    assert cat.monitoring_component("agent_node") == "agent" and cat.monitoring_component("mariadb") is None
