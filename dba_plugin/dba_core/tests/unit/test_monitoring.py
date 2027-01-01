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
topology tools, against the engine of :mod:`..fake_docker`, and on simulated VMs."""

# cSpell:ignore mysqlsh MariaDB otelcol

import json
import shlex

import pytest
from mysqlsh import task_manager

from dba_plugin.dba_core.lib import deployments, vm_install
from dba_plugin.dba_core.lib.access import ssh
from dba_plugin.dba_core.lib.access.base import FileMissing, NodeUnreachable, Result
from dba_plugin.dba_core.lib.access.fake import fake_node
from dba_plugin.dba_core.lib.access.ssh import SshAccess
from dba_plugin.dba_core.lib.cluster import dashboards, engine as engine_lib, monitoring
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import service
from dba_plugin.dba_core.lib.topology import catalogue as cat, document as doc_lib
from dba_plugin.dba_core.tests.fake_cloud import FakeTask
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
    del engine.images[monitoring.COLLECTOR.image]   # the agents run another version's
    act("set_collection", project, files, options={"interval": 1})
    assert monitoring.COLLECTOR.image in engine.images and None not in fast(engine, DB[0])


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
    assert snapshot["status"] == task_manager.FAILED and "Pulling the image" in str(snapshot["error"])
    assert engine.by_name(f"{DB[0]}-mariadb")["State"]["Status"] == "running"
    assert files.list_records()[0]["ca_certificates"], "clients can check the servers all the same"
    monkeypatch.setattr(engine_lib.EngineClient, "pull", pull)
    assert act("deploy", project, files)["state"] == "ok"


def test_a_node_that_does_not_answer_is_passed_over_and_the_next_deploy_completes_it(engine, project, files,
                                                                                    monkeypatch):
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
    [service] = monitoring._agent(node, {"collectors": ["mariadb"]}, MGMT, None, False, monitoring.Place(on_vm=False))
    config = json.loads(service.files[monitoring.COLLECTOR_CONFIG].data)
    assert config["receivers"] == {"nop": {}} and config["service"]["pipelines"]["metrics"]["receivers"] == ["nop"]


class Vm(SshAccess):
    """A VM with systemd, simulated: its files, units and which run."""

    def __init__(self, node):
        super().__init__(node, user="dba", key_file="/home/me/.ssh/lab")
        self.files, self.folders, self.running, self.installed, self.runs = {}, {}, set(), {}, []

    def ensure_work_dir(self):
        pass

    def _put_file(self, path, data, *, mode, owner, component, exclusive):
        self.files[path] = (data, mode, owner)

    def _get_file(self, path, *, component):
        if path not in self.files:
            raise FileMissing(path)
        return self.files[path][0]

    def _run(self, argv, *, stdin, env, timeout, component, as_root):
        def answer(ok=True, out=b""):
            return Result(0 if ok else 1, out, b"")

        unit = lambda name: f"/etc/systemd/system/{name}"   # noqa: E731
        if argv[:2] == ["systemctl", "show"]:
            there = unit(argv[-1]) in self.files or argv[-1] in self.running
            return answer(out=f"LoadState={'loaded' if there else 'not-found'}\nActiveState="
                              f"{'active' if argv[-1] in self.running else 'inactive'}\n".encode())
        if argv[0] == "cat":
            return answer(argv[-1] in self.files, self.files.get(argv[-1], (b"",))[0])
        if argv[:2] == ["test", "-d"]:
            return answer(argv[2] in self.folders)
        if argv[0] == "install":
            self.folders[argv[-1]] = argv[argv.index("-o") + 1]
        elif argv[0] == "systemd-run":
            self.runs.append(argv)
            self.running.add(argv[1].partition("=")[2])
        elif argv[:2] == ["systemctl", "stop"]:
            self.running.discard(argv[-1])
        elif argv[:2] == ["sh", "-c"] and argv[2] in (ssh._START, ssh._STOP, ssh._REMOVE):
            (self.running.add if argv[2] == ssh._START else self.running.discard)(argv[4])
            if argv[2] == ssh._REMOVE:
                self.files.pop(unit(argv[4]))
        return answer()


@pytest.fixture
def vms(monkeypatch):
    """Two database VMs with an agent and a management node, with their design."""
    access = {n: Vm(fake_node(n, group="db", index=i, set="main", components=["mariadb", "agent"],
                              private_address=f"10.0.0.{i}")) for i, n in enumerate(DB, 1)}
    access[MGMT] = Vm(fake_node(MGMT, group="mgmt", index=1, components=["monitoring"], private_address="10.0.0.9"))

    def program(node, product, version, path, *, nested, task):
        new = (product, version) not in node.installed
        node.installed[(product, version)] = (path, nested)
        return new

    monkeypatch.setattr(vm_install, "ensure_program", program)
    monkeypatch.setattr(monitoring, "_passwords", lambda stages, design, nodes, exporting: ({"main": "secret"}, []))
    design = {"sets": {"main": {"kind": "async"}},
              "groups": {"db": {"components": ["mariadb", "agent"], "set": "main"},
                         "mgmt": {"components": ["monitoring"]}}}
    return access, design


def set_up(access, design) -> list:
    stages = engine_lib.Stages(FakeTask())
    with engine_lib.Nodes([a.node for a in access.values()], lambda node: access[node["name"]]) as handles:
        assert monitoring.deploy(stages, design, handles) == []
        assert monitoring.plan(design, handles, []) == ([], [])
    return [s["name"] for s in stages.records if s["status"] != "skipped"]


def test_on_vms_the_programs_run_from_their_packages_as_units(vms):
    access, design = vms
    assert set_up(access, design)
    db, mgmt = access[DB[0]], access[MGMT]
    assert set(db.installed) == {(p.product, p.version) for p in monitoring.PROGRAMS["agent"]}
    assert set(mgmt.installed) == {(p.product, p.version) for p in monitoring.PROGRAMS["monitoring"]}
    assert db.running == {f"dba-{s}.service" for s in cat.SERVICES["agent"]}
    unit = db.files["/etc/systemd/system/dba-agent.service"][0].decode()
    assert "User=mariadb-dba-monitor\n" in unit
    assert "ExecStart=/opt/mariadb-dba/otel-collector/0.167.0/otelcol-contrib --config=/etc/mariadb-dba-agent/agent.yaml" in unit
    # the collector listens on the private address, Grafana and Prometheus on the loopback address only
    config = json.loads(db.files["/etc/mariadb-dba-agent/agent.yaml"][0])
    assert config["exporters"]["otlp_http"]["endpoint"] == "http://10.0.0.9:4318"
    assert b'"10.0.0.9:4318"' in mgmt.files[f"{monitoring.CONFIG_DIR}/collector.yaml"][0]
    assert b"http_addr = 127.0.0.1" in mgmt.files[f"{monitoring.CONFIG_DIR}/grafana.ini"][0]
    assert "--homepath=/opt/mariadb-dba/grafana/13.4.1" in mgmt.files[
        "/etc/systemd/system/dba-monitoring_grafana.service"][0].decode()
    assert mgmt.folders[f"{monitoring.DIR}/grafana"] == "mariadb-dba-monitor"
    data, mode, owner = db.files["/etc/mariadb-dba-agent/agent_mariadb.cnf"]
    assert b"password=secret\nsocket=/run/mysqld/mysqld.sock" in data and mode == 0o600 and owner == "mariadb-dba-monitor:mariadb-dba-monitor"
    assert set_up(access, design) == [], "a second deploy has nothing to do"
    design["groups"]["db"]["components"] = ["mariadb"]
    del design["groups"]["mgmt"]
    set_up(access, design)
    assert not any(a.running or [p for p in a.files if "/systemd/" in p] for a in access.values())


def test_on_vms_a_faster_collector_is_a_unit_with_a_maximal_run_time(vms):
    access, design = vms
    set_up(access, design)
    stages, db = engine_lib.Stages(FakeTask()), access[DB[0]]
    agent = db.files["/etc/mariadb-dba-agent/agent.yaml"]
    with engine_lib.Nodes([a.node for a in access.values()], lambda node: access[node["name"]]) as handles:
        settings = monitoring.fast_settings(handles, monitoring.agents(handles, node=DB[0]), 1, ["node"])
        monitoring.collect_faster(stages, handles, settings, 60)
        [run] = db.runs
        assert {"--unit=dba-agent_fast.service", "--property=RuntimeMaxSec=60", "--collect",
                "--uid=mariadb-dba-monitor"} <= set(run)
        assert run[-1] == "--config=/etc/mariadb-dba-agent/agent_fast.yaml"
        assert db.files["/etc/mariadb-dba-agent/agent.yaml"] == agent, "the agent's own settings stay"
        assert monitoring.collect_as_designed(stages, handles, monitoring.agents(handles))
    assert "dba-agent_fast.service" not in db.running and not access[DB[1]].runs


def test_a_vm_that_does_not_answer_for_the_install_keeps_its_agent(vms, monkeypatch):
    access, design = vms
    set_up(access, design)
    before, program = set(access[DB[1]].running), vm_install.ensure_program

    def refused(node, *args, **kwargs):
        if node is access[DB[1]]:   # it answers again right after
            raise NodeUnreachable("It does not answer.")
        return program(node, *args, **kwargs)

    monkeypatch.setattr(vm_install, "ensure_program", refused)
    with engine_lib.Nodes([a.node for a in access.values()], lambda node: access[node["name"]]) as handles:
        [entry] = monitoring.deploy(engine_lib.Stages(FakeTask()), design, handles)
    assert entry["name"] == f"{DB[1]}/agent" and access[DB[1]].running == before


def test_what_the_design_no_longer_has_goes_from_a_vm_whose_labels_say_so_already(vms):
    access, design = vms
    set_up(access, design)
    design["groups"] = {"db": {"components": ["mariadb"], "set": "main"}, "mgmt": {"components": []}}
    for vm in access.values():   # as the provisioner labels them, before the engine's part
        vm.node["components"] = design["groups"][vm.node["group"]]["components"]
    with engine_lib.Nodes([a.node for a in access.values()], lambda node: access[node["name"]]) as handles:
        assert {(c["op"], c["name"]) for c in monitoring.plan(design, handles, [])[0]} == {
            ("delete", f"{MGMT}/monitoring"), *(("delete", f"{n}/agent") for n in DB)}
    set_up(access, design)
    assert not any(vm.running for vm in access.values())


def test_a_faster_collector_that_cannot_be_started_leaves_none_and_a_silent_vm_is_passed_over(vms, monkeypatch):
    access, design = vms
    set_up(access, design)
    run_for = Vm._run_for

    def refused(self, *args, **kwargs):
        if self is access[DB[1]]:
            raise DbaError("No space left.")
        run_for(self, *args, **kwargs)

    monkeypatch.setattr(Vm, "_run_for", refused)
    with engine_lib.Nodes([a.node for a in access.values()], lambda node: access[node["name"]]) as handles:
        chosen = monitoring.agents(handles)
        settings = monitoring.fast_settings(handles, chosen, 1, ["node"])
        with pytest.raises(DbaError, match="No space left"):
            monitoring.collect_faster(engine_lib.Stages(FakeTask()), handles, settings, 60)
        assert access[DB[0]].runs and "dba-agent_fast.service" not in access[DB[0]].running

        def silent(*args, **kwargs):
            raise NodeUnreachable("It does not answer.")

        monkeypatch.setattr(access[DB[1]], "_run", silent)
        assert list(monitoring.fast_settings(handles, chosen, 1, ["node"])) == [DB[0]]


def test_a_vm_gets_only_the_programs_it_runs(vms):
    access, design = vms
    design["groups"]["mgmt"]["components"] = access[MGMT].node["components"] = ["agent", "monitoring"]
    set_up(access, design)
    on_mgmt = [product for product, _ in access[MGMT].installed]
    assert "node-exporter" in on_mgmt and "mysqld-exporter" not in on_mgmt
    # an agent left by another version of the plugin lacks this one's collector
    access[DB[0]].installed.clear()
    with engine_lib.Nodes([a.node for a in access.values()], lambda node: access[node["name"]]) as handles:
        settings = monitoring.fast_settings(handles, monitoring.agents(handles, node=DB[0]), 1, ["node"])
        monitoring.collect_faster(engine_lib.Stages(FakeTask()), handles, settings, 60)
    assert [product for product, _ in access[DB[0]].installed] == ["otel-collector"]


def test_grafana_on_a_vm_is_reached_through_a_tunnel(vms):
    access, _ = vms
    node = access[MGMT]
    node.address = "203.0.113.9"
    assert node.tunnel(3300, 845) == "ssh -N -L 3300:127.0.0.1:845 -i /home/me/.ssh/lab dba@203.0.113.9"
    node.jump = {"host": "198.51.100.1", "user": "me"}
    # `-J` would leave the key out for the jump host
    words = shlex.split(node.tunnel(3300, 845))
    assert words[-2:] == ["ProxyCommand=ssh -i /home/me/.ssh/lab -p 22 -W '[%h]:%p' me@198.51.100.1", "dba@203.0.113.9"]
    node.key_file = None
    assert "-J me@198.51.100.1:22 dba@" in node.tunnel(3300, 845)
    node.unreachable = "It has no address yet."
    assert node.tunnel(3300, 845) is None


def test_a_topology_on_vms_needs_the_programs_packages():
    document = doc_lib.new_document("shop", "11.8")
    document["design"]["groups"]["db"]["components"] = ["mariadb", "agent"]
    assert "otel-collector" not in dict(service.needed(document)), "containers run the publishers' images"
    document["targets"]["lab"] = {"vendor": "proxmox"}
    assert {(p.product, p.version) for p in monitoring.PROGRAMS["agent"]} <= set(service.needed(document))
    assert "grafana" not in dict(service.needed(document))
    document["design"]["groups"]["mgmt"] = {"components": ["monitoring", "workbench"]}
    assert "mariadb-shell-workbench" not in dict(service.needed(document)), "its template has it"
    document["targets"]["cloud"] = {"vendor": "hetzner"}
    assert ("mariadb-shell-workbench", None) in service.needed(document)
    del document["targets"]["cloud"]
    document["targets"]["lab"] = {"vendor": "mariadb_cloud"}
    assert "otel-collector" not in dict(service.needed(document)), "nothing is installed there"


def test_tls_required_has_the_exporter_log_in_over_tls():
    assert b"tls=" not in monitoring.Place(on_vm=False).exporter_config("x", False)
    assert b"tls=skip-verify\n" in monitoring.Place(on_vm=False).exporter_config("x", True)


def test_every_dashboard_has_its_panels_and_the_home_page_is_one():
    built = dashboards.build(15)
    assert set(built) == {"servers", "replication", "galera", "hosts"} and dashboards.HOME in built
    for dashboard in built.values():
        assert dashboard["panels"] and len({p["id"] for p in dashboard["panels"]}) == len(dashboard["panels"])
        assert all(t["expr"].count("{") == t["expr"].count("}") for p in dashboard["panels"] for t in p["targets"])
    assert cat.monitoring_component("agent_node") == "agent" and cat.monitoring_component("mariadb") is None
