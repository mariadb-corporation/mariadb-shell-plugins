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

"""Monitoring (topology-manager-analysis.md, section 16.3): the ``agent`` on
the nodes and ``monitoring`` on the management node, both made of open-source
programs from their projects' official images.

* The ``agent`` is an OpenTelemetry Collector that reads the exporters of its
  node - Node Exporter for the host, the MySQL server exporter for the
  database server - and pushes to the management node. The exporters listen
  on the loopback address only.
* ``monitoring`` is an OpenTelemetry Collector taking what the agents push
  (:data:`OTLP_PORT`), Prometheus keeping it, and Grafana with the dashboards
  of :mod:`.dashboards`, which anyone who reaches its port may look at and
  no one may change.

Each program (:class:`Program`) is published both as a container image and as a
package, in the same version. On containers it runs from its image in the node's
network namespace; on VMs from its package, unpacked on the node
(:func:`.vm_install.ensure_program`), as :data:`SYSTEM_USER`. It is a service of
its own (:data:`catalogue.SERVICES`), described by a :class:`Service`: its
command and settings files. A deploy compares each with what is on the node and makes
again only what differs (:func:`_apply`): it is stopped before its files
change and started after, so a deploy that fails in between leaves it
stopped, which the next one completes.

For a time the figures can be collected more often (:func:`collect_faster`):
a second collector (:data:`FAST`) with the agent's settings but a shorter
interval runs beside the agent and is ended by the node itself, so that the
agent's own pace is never touched and nothing has to put it back.

The server exporter logs in over the loopback address - on a VM, whose server
does not listen there, through the server's socket - with an account of its
own (:data:`USER`), one per set, made on the writer. Its password is kept in
the exporters' settings only: a deploy takes it from there, and makes a new
one where none is left.

What differs between containers and VMs is in :class:`Place`.

Grafana needs no login, so on VMs it listens on the loopback address and is
reached through an SSH tunnel (:meth:`.provider.NodeProvider.endpoints`).
"""

# cSpell:ignore MariaDB mysqld otelcol otlp tsdb promql

import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Optional

from dba_plugin.dba_core.lib import vendor as vendor_lib
from dba_plugin.dba_core.lib.access.base import FileMissing, NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.cluster import dashboards, server as server_lib, tls as tls_lib
from dba_plugin.dba_core.lib.general import DbaError, as_dict, is_int, quoted
from dba_plugin.dba_core.lib.topology import catalogue as cat, validation


@dataclass(frozen=True)
class Program:
    """A published program of one version: its image, and its package as the
    package repository names it."""

    product: str
    version: str
    repository: str   # the image's, and what precedes the version in its tag
    home: str         # the image's folder with what the package holds
    path: str         # the program in it
    nested: bool = True   # whether the package has a top folder

    @property
    def image(self) -> str:
        return self.repository + self.version


COLLECTOR = Program("otel-collector", "0.167.0", "otel/opentelemetry-collector-contrib:", "", "otelcol-contrib", False)
NODE_EXPORTER = Program("node-exporter", "1.13.1", "prom/node-exporter:v", "/bin", "node_exporter")
SERVER_EXPORTER = Program("mysqld-exporter", "0.21.0", "prom/mysqld-exporter:v", "/bin", "mysqld_exporter")
PROMETHEUS = Program("prometheus", "3.17.0", "prom/prometheus:v", "/bin", "prometheus")
GRAFANA = Program("grafana", "13.4.1", "grafana/grafana:", "/usr/share/grafana", "bin/grafana")
#: What a component's services run, as :func:`.packages.service.needed` lists it.
PROGRAMS = {cat.AGENT: (COLLECTOR, NODE_EXPORTER, SERVER_EXPORTER), cat.MONITORING: (COLLECTOR, PROMETHEUS, GRAFANA)}
#: Whom the programs run as on a VM; in an image, its own user.
SYSTEM_USER = "mariadb-dba-monitor"

OTLP_PORT = 4318
PROMETHEUS_PORT = 9090
GRAFANA_PORT = 3000
#: On a VM: the users of its Workbench have a shell there, and none of them can listen below 1024 in its place.
VM_GRAFANA_PORT = 845
#: Below which path it is there, as the Workbench's nginx hands it on.
VM_GRAFANA_PATH = "/grafana/"
NODE_EXPORTER_PORT = 9100
SERVER_EXPORTER_PORT = 9104

#: The management node's folder, a volume of its own on containers.
DIR = "/var/lib/mariadb-dba-monitoring"
CONFIG_DIR = f"{DIR}/config"
#: Its folders, each with its owner: what a program writes itself is its image's user's.
_ROOT = "0:0"
_FOLDERS = ((f"{CONFIG_DIR}/provisioning/datasources", _ROOT), (f"{CONFIG_DIR}/provisioning/dashboards", _ROOT),
            (f"{CONFIG_DIR}/dashboards", _ROOT), (f"{DIR}/prometheus", "65534:65534"), (f"{DIR}/grafana", "472:0"))
COLLECTOR_CONFIG = "/etc/otelcol-contrib/config.yaml"
EXPORTER_CONFIG = "/etc/mysqld-exporter.cnf"
#: The agent's settings files on a VM, one per service.
VM_CONFIG_DIR = "/etc/mariadb-dba-agent"
_EXPORTER_OWNER = "65534:65534"

#: The collector that runs beside the agent for a time.
FAST = "agent_fast"
FAST_SECONDS = 600
LEAST_FAST_SECONDS = 10
MOST_FAST_SECONDS = 24 * 3600
# How long a collector that refuses its settings takes at most to end.
_FAST_CHECK_SECONDS = 2

# How long a started Grafana may take to answer: a first start makes its database.
READY_SECONDS = 120

USER = "mariadb_dba_monitor"
HOST = "127.0.0.1"
PRIVILEGES = ("PROCESS", "SLAVE MONITOR")
_CONNECTIONS = 3


@dataclass(frozen=True)
class File:
    """A settings file: its content, mode and owner."""

    data: bytes
    mode: int = 0o644
    owner: Optional[str] = None


@dataclass(frozen=True)
class Service:
    """A program of a component on a node, with its command's arguments
    ``args``. ``files`` are in its own file system, or, with ``shared``, in
    the node's, which it sees too."""

    name: str
    program: Program
    args: list
    files: dict = field(default_factory=dict)
    shared: bool = False

    @property
    def holder(self) -> Optional[str]:
        """Whose file system holds the files, as node access names it."""
        return None if self.shared else self.name


@dataclass(frozen=True)
class Place:
    """Where a node's programs run - containers of their images, or a VM
    with their packages - and all that differs with it."""

    on_vm: bool

    @property
    def account_host(self) -> str:
        """Where the server exporter logs in from, as the server sees it."""
        return "localhost" if self.on_vm else HOST   # the first is who comes through the socket

    @property
    def grafana_port(self) -> int:
        return VM_GRAFANA_PORT if self.on_vm else GRAFANA_PORT

    def folder(self, program: Program) -> str:
        """The folder with what a program's package holds."""
        if not self.on_vm:
            return program.home
        from dba_plugin.dba_core.lib import vm_install

        return vm_install.program_dir(program.product, program.version)

    def command(self, service: Service) -> tuple:
        """A service's command, and what it runs from and as, as node access takes them."""
        return ([f"{self.folder(service.program)}/{service.program.path}", *service.args],
                {"user": SYSTEM_USER} if self.on_vm else {"image": service.program.image})

    def owner(self, owner: Optional[str]) -> Optional[str]:
        """A file's or folder's owner, named by an image's user: on a VM that
        is :data:`SYSTEM_USER` for each but root."""
        if not self.on_vm:
            return owner
        return "root:root" if owner in (None, _ROOT) else f"{SYSTEM_USER}:{SYSTEM_USER}"

    def config_path(self, service: str) -> str:
        """The settings file of a service of the agent: a container has its
        own file system, a VM one for all."""
        exporter = service == "agent_mariadb"
        if self.on_vm:
            return f"{VM_CONFIG_DIR}/{service}{'.cnf' if exporter else '.yaml'}"
        return EXPORTER_CONFIG if exporter else COLLECTOR_CONFIG

    def exporter_config(self, password: str, tls: bool) -> bytes:
        """The server exporter's settings; ``tls`` where the server requires it."""
        if self.on_vm:   # the server listens on the private address only, and needs no TLS on its socket
            server = f"socket={server_lib.SOCKET}\n"
        else:   # over the loopback address there is no one to impersonate the server: its certificate names the node
            server = f"host={HOST}\nport=3306\n" + ("tls=skip-verify\n" if tls else "")
        return f"[client]\nuser={USER}\npassword={password}\n{server}".encode("utf-8")


def _place(access) -> Place:
    return Place(not access.is_container)


def _json(value) -> bytes:
    """A settings file: JSON, which every YAML reader reads."""
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


# --- What the design asks for ------------------------------------------------------------


def designed(nodes: list, groups) -> list:
    """The nodes with the monitoring components the design's ``groups`` put
    on them besides those they have."""
    answer = []
    for node in nodes:
        have = list(node.get("components") or [])
        answer.append({**node, "components": have + [c for c in _wanted(node, groups) if c not in have]})
    return answer


def _wanted(node: dict, groups) -> list:
    """The monitoring components the design puts on a node."""
    wanted = as_dict(as_dict(groups).get(node.get("group"))).get("components") or []
    return [c for c in cat.MONITORING_COMPONENTS if c in wanted]


def _collectors(settings: dict) -> list:
    """The collectors the agents run, as the catalog writes them: validation takes any case."""
    return [str(name).strip().lower() for name in settings.get("collectors") or cat.COLLECTORS]


def _exports_server(node: dict, settings: dict) -> bool:
    """Whether a node's agent reads a database server."""
    return cat.COLLECTOR_MARIADB in _collectors(settings) and cat.MARIADB in (node.get("components") or [])


def _pace(interval: int) -> dict:
    """How often a collector reads an exporter."""
    return {"scrape_interval": f"{interval}s", "scrape_timeout": f"{min(interval, 10)}s"}


def _agent_collector(name: str, config: bytes, place: Place) -> Service:
    """The agent's collector, or the one beside it (:data:`FAST`)."""
    path = place.config_path(name)
    return Service(name, COLLECTOR, [f"--config={path}"], {path: File(config)})


def _collector(receivers: dict, endpoint: str) -> bytes:
    """The settings of an OpenTelemetry Collector sending what its one receiver gets."""
    return _json({"receivers": receivers, "exporters": {"otlp_http": {"endpoint": endpoint}},
                  "service": {"telemetry": {"metrics": {"level": "none"}},
                              "pipelines": {"metrics": {"receivers": list(receivers), "exporters": ["otlp_http"]}}}})


def _agent(node: dict, settings: dict, server: str, password: Optional[str], tls: bool, place: Place) -> list:
    """The agent's services on a node, sending to the address ``server``;
    the server exporter only with a ``password`` (an empty one stands for
    one not known)."""
    interval = settings.get("interval") or cat.DEFAULT_INTERVAL
    labels = {"instance": node["name"], "dba_group": str(node.get("group"))}
    if node.get("set"):
        labels["dba_set"] = node["set"]
    services, jobs = [], []

    def scrape(job, port):
        jobs.append({"job_name": job, **_pace(interval),
                     "static_configs": [{"targets": [f"{HOST}:{port}"], "labels": labels}]})

    if cat.COLLECTOR_NODE in _collectors(settings):
        scrape(cat.COLLECTOR_NODE, NODE_EXPORTER_PORT)
        services.append(Service("agent_node", NODE_EXPORTER, [f"--web.listen-address={HOST}:{NODE_EXPORTER_PORT}"]))
    if _exports_server(node, settings) and password is not None:
        scrape(cat.COLLECTOR_MARIADB, SERVER_EXPORTER_PORT)
        path = place.config_path("agent_mariadb")
        services.append(Service("agent_mariadb", SERVER_EXPORTER, [
            f"--config.my-cnf={path}", f"--web.listen-address={HOST}:{SERVER_EXPORTER_PORT}"],
            {path: File(place.exporter_config(password, tls), 0o600, _EXPORTER_OWNER)}))
    # the collector refuses to start with nothing to scrape, as where only `mariadb` is asked for and there is none
    receiver = {"prometheus": {"config": {"scrape_configs": jobs}}} if jobs else {"nop": {}}
    config = _collector(receiver, f"http://{server}:{OTLP_PORT}")
    return services + [_agent_collector("agent", config, place)]


def _kept_password(access) -> Optional[str]:
    """The password a node's server exporter has; None without one.

    Raises:
        NodeUnreachable: The node does not answer.
    """
    text = (server_lib.read_file(access, _place(access).config_path("agent_mariadb"), "agent_mariadb")
            or b"").decode("utf-8", "replace")
    return next((line.partition("=")[2] for line in text.splitlines() if line.startswith("password=")), None) or None


def _monitoring(settings: dict, agent: dict, address: str, place: Place) -> list:
    """The management node's services, for agents with the settings
    ``agent`` that send to its ``address``."""
    interval = agent.get("interval") or cat.DEFAULT_INTERVAL
    days = settings.get("retention_days") or cat.DEFAULT_RETENTION_DAYS
    collector = _collector({"otlp": {"protocols": {"http": {"endpoint": f"{address}:{OTLP_PORT}"}}}},
                           f"http://{HOST}:{PROMETHEUS_PORT}/api/v1/otlp")
    # the agents resend what they could not deliver, which may then arrive out of order
    prometheus = {"storage": {"tsdb": {"out_of_order_time_window": "10m"}},
                  # the names stay the exporters' own: no "_total" or unit added
                  "otlp": {"translation_strategy": "UnderscoreEscapingWithoutSuffixes"}}
    grafana = "\n".join((
        "[server]", f"http_port = {place.grafana_port}",
        *([f"http_addr = {HOST}", "serve_from_sub_path = true",
           f"root_url = %(protocol)s://%(domain)s:%(http_port)s{VM_GRAFANA_PATH}"] if place.on_vm else []),
        "[auth]", "disable_login_form = true", "[auth.basic]", "enabled = false",
        "[auth.anonymous]", "enabled = true", "org_role = Viewer",
        "[analytics]", "reporting_enabled = false", "check_for_updates = false", "check_for_plugin_updates = false",
        "[plugins]", "preinstall_disabled = true",
        "[dashboards]", f"default_home_dashboard_path = {CONFIG_DIR}/dashboards/{dashboards.HOME}.json", ""))
    source = {"apiVersion": 1, "datasources": [{
        "name": "Prometheus", "uid": dashboards.DATASOURCE, "type": "prometheus", "access": "proxy",
        "url": f"http://{HOST}:{PROMETHEUS_PORT}", "isDefault": True,
        # what `$__rate_interval` spans four of: a rate needs two samples
        "jsonData": {"timeInterval": f"{interval}s"}}]}
    provider = {"apiVersion": 1, "providers": [{
        "name": "mariadb", "type": "file", "disableDeletion": True, "allowUiUpdates": False,
        "options": {"path": f"{CONFIG_DIR}/dashboards"}}]}
    return [
        Service("monitoring", PROMETHEUS, [
            f"--config.file={CONFIG_DIR}/prometheus.yml", f"--storage.tsdb.path={DIR}/prometheus",
            f"--storage.tsdb.retention.time={days}d", "--web.enable-otlp-receiver",
            # a figure is the current one until the next is due, five minutes at least
            f"--query.lookback-delta={max(300, 2 * interval)}s", f"--web.listen-address={HOST}:{PROMETHEUS_PORT}"],
            {f"{CONFIG_DIR}/prometheus.yml": File(_json(prometheus))}, shared=True),
        Service("monitoring_collector", COLLECTOR, [f"--config={CONFIG_DIR}/collector.yaml"],
                {f"{CONFIG_DIR}/collector.yaml": File(collector)}, shared=True),
        Service("monitoring_grafana", GRAFANA, [
            "server", f"--homepath={place.folder(GRAFANA)}",
            f"--config={CONFIG_DIR}/grafana.ini",
            # here, not in the file: the image's environment variables would win over it
            f"cfg:paths.data={DIR}/grafana", f"cfg:paths.plugins={DIR}/grafana/plugins",
            f"cfg:paths.provisioning={CONFIG_DIR}/provisioning"],
            {f"{CONFIG_DIR}/grafana.ini": File(grafana.encode("utf-8")),
             f"{CONFIG_DIR}/provisioning/datasources/prometheus.yaml": File(_json(source)),
             f"{CONFIG_DIR}/provisioning/dashboards/mariadb.yaml": File(_json(provider)),
             **{f"{CONFIG_DIR}/dashboards/{name}.json": File(_json(content))
                for name, content in dashboards.build(interval).items()}}, shared=True)]


# --- What is on a node -------------------------------------------------------------------


def state(access, component: str) -> str:
    """A component's state: its services' as one - ``missing`` without its
    main service - or without any of ``monitoring``'s, which has them all;
    the agent's depend on its collectors -, else the worst of those there are."""
    found = [access.service(name, "status") for name in cat.SERVICES[component]]
    if found[0] == "missing" or (component == cat.MONITORING and "missing" in found):
        return "missing"
    return next((s for s in ("failed", "unknown", "stopped") if s in found), "running")


def present(access, component: str) -> list:
    """The services of a component that are on a node."""
    return [name for name in cat.SERVICES[component] if access.service(name, "status") != "missing"]


def _may_have(access, node: dict, component: str) -> bool:
    """Whether a node may have services of a component. A VM's labels name
    what the design has now, also before a deploy took off what it no longer
    has, so there only the node itself tells."""
    return not access.is_container or component in (node.get("components") or [])


def logs(access, component: str, lines: int) -> str:
    """The last lines of a component's log: of each of its services, under its name."""
    return "\n".join(f"--- {name}\n{access.logs(name, lines=lines).rstrip()}"
                     for name in present(access, component) or [component])


def _files_differ(access, service: Service) -> bool:
    for path, wanted in service.files.items():
        try:
            if access.get_file(path, component=service.holder) != wanted.data:
                return True
        except FileMissing:
            return True
    return False


def _pending(access, service: Service) -> Optional[str]:
    """What a deploy does to a service: ``create``, ``configure``, ``start``,
    or None where it runs as it should."""
    status = access.service(service.name, "status")
    if status == "missing":
        return "create"
    argv, origin = _place(access).command(service)
    if not access.service_defined(service.name, argv, **origin) or _files_differ(access, service):
        return "configure"
    return None if status == "running" else "start"


def _apply(access, service: Service) -> bool:
    """Brings a service to what it should be and starts it; whether
    anything was to be done. Its program is there already (:func:`_install`)."""
    pending = _pending(access, service)
    if pending is None:
        return False
    if pending != "start":
        if pending == "configure":   # whatever its state: one that keeps failing is started again in between
            access.service(service.name, "stop")
        place = _place(access)
        argv, origin = place.command(service)
        access.define_service(service.name, argv, **origin)
        for path, wanted in service.files.items():
            access.put_file(path, wanted.data, mode=wanted.mode, owner=place.owner(wanted.owner), component=service.holder)
    access.service(service.name, "start")
    return True


def _answers(access) -> bool:
    return access.run(["bash", "-c", 'exec 3<>"/dev/tcp/$0/$1"', HOST, str(_place(access).grafana_port)], timeout=10).ok


def vm_endpoint(access, workbench: Optional[dict]) -> Optional[dict]:
    """How Grafana on a VM is reached, as the status's ``endpoints`` have
    it: by the name of the ``workbench`` (its endpoint) running there, or
    through a tunnel; None without an address."""
    entry = {"component": cat.MONITORING, "purpose": "dashboards"}
    if workbench:
        return {**entry, "url": workbench["url"].rstrip("/") + VM_GRAFANA_PATH, "names": workbench["names"][:1],
                **{key: workbench[key] for key in ("node", "address", "ca_certificate")}}
    port = cat.DEFAULT_PUBLISH[cat.MONITORING]
    command = access.tunnel(port, VM_GRAFANA_PORT)
    return {**entry, "url": f"http://{HOST}:{port}{VM_GRAFANA_PATH}", "tunnel": command} if command else None


def _wait_answering(access, task) -> bool:
    """Waits until a started Grafana takes connections; whether it had to.

    Raises:
        DbaError: It does not, or it stopped.
    """
    if _answers(access):
        return False
    deadline = time.monotonic() + READY_SECONDS
    while time.monotonic() < deadline:
        task.sleep(1)
        if _answers(access):
            return True
        if access.service("monitoring_grafana", "status") == "failed":
            break
    raise DbaError(f"Grafana does not answer on `{access.node['name']}`. "
                   f"{server_lib.log_tail(access, 'monitoring_grafana')}".strip())


def _prepare_folders(access, folders) -> bool:
    """Makes those of the ``folders`` - each with its owner - that are missing; whether any was."""
    missing = [folder for folder in folders if not access.run(["test", "-d", folder[0]], as_root=True).ok]
    for path, owner in missing:
        user, group = _place(access).owner(owner).split(":")
        made = access.run(["install", "-d", "-m", "755", "-o", user, "-g", group, path], as_root=True)
        if not made.ok:
            raise DbaError(f"{path} cannot be made on `{access.node['name']}`: {server_lib.tail(made.stderr)}")
    return bool(missing)


# --- Plan and deploy ---------------------------------------------------------------------


def _server(nodes: list, groups) -> Optional[dict]:
    """The management node: the one the design puts ``monitoring`` on."""
    return next((n for n in nodes if cat.MONITORING in _wanted(n, groups)), None)


def _address(access, server: dict) -> str:
    """Where the agent of a node reaches the management node: by its name
    on containers, whose engine resolves it, else by its private address."""
    return server["name"] if access.is_container else str(server.get("private_address"))


def _services_of_server(access, settings: dict, agent: dict) -> list:
    return _monitoring(settings, agent, access.listen_address(), _place(access))


def _requires_tls(design: dict, node: dict) -> bool:
    return tls_lib.mode(as_dict(as_dict(design.get("sets")).get(node.get("set")))) == tls_lib.REQUIRED


def plan(design: dict, nodes, planned: list) -> tuple:
    """What a deploy would do for the monitoring components.

    Args:
        design (dict): The design: its ``groups``, ``components`` and ``sets``.
        nodes (Nodes): The nodes there are and stay.
        planned (list): The nodes the provisioner makes, or makes again.

    Returns:
        tuple: The changes, as :func:`.engine.change` makes them, and the ``not_applied`` entries.
    """
    from dba_plugin.dba_core.lib.cluster import engine as engine_lib

    groups, settings = as_dict(design.get("groups")), as_dict(design.get("components"))
    remade = {n["name"] for n in planned}
    server = _server([*nodes.nodes, *planned], groups)
    changes = [engine_lib.change("create", f"{node['name']}/{c}", None, _REASONS[c])
               for node in planned for c in _wanted(node, groups)]

    def of_node(node):
        access, found, wanted = nodes.access(node), [], _wanted(node, groups)
        try:
            for component in cat.MONITORING_COMPONENTS:
                name = f"{node['name']}/{component}"
                there = present(access, component) if _may_have(access, node, component) else []
                if component not in wanted:
                    if there:
                        found.append(engine_lib.change("delete", name, None, "The file no longer asks for it."))
                    continue
                if component == cat.AGENT and server is None:
                    continue   # validation refuses it
                agent = as_dict(settings.get(cat.AGENT))
                services = (_services_of_server(access, as_dict(settings.get(component)), agent)
                            if component == cat.MONITORING else
                            _agent(node, agent, _address(access, server), _kept_password(access) or "",
                                   _requires_tls(design, node), _place(access)))
                if not there:
                    found.append(engine_lib.change("create", name, None, _REASONS[component]))
                elif set(there) - {s.name for s in services} or any(_pending(access, s) for s in services):
                    found.append(engine_lib.change("configure", name, None,
                                                   "Its programs or settings differ from the file's, or do not run."))
        except NodeUnreachable:
            pass   # the status says so
        return found

    for found in vendor_lib.parallel(*[lambda n=n: of_node(n) for n in nodes.nodes if n["name"] not in remade]):
        changes += found
    return changes, []


_REASONS = {cat.AGENT: "Collects the node's and its server's figures and sends them to `monitoring`.",
            cat.MONITORING: "Keeps the agents' figures and shows them: the collector, Prometheus and Grafana."}


def _ensure_account(access, password: str) -> bool:
    from dba_plugin.dba_core.lib.cluster import node_sql

    host = _place(access).account_host
    if node_sql.account_has_password(access, USER, host, password):
        return False
    node_sql.ensure_account(access, USER, host, PRIVILEGES, password=password, max_connections=_CONNECTIONS)
    return True


def _install(stages, access, programs) -> None:
    """Has a node hold programs: their images on its container engine, else
    their packages, unpacked."""
    if access.is_container:
        stages.run("Fetch the monitoring images", lambda: any(vendor_lib.parallel(
            *[lambda image=program.image: access.ensure_image(image) for program in programs])))
        return
    from dba_plugin.dba_core.lib import vm_install

    def install() -> bool:
        vm_install.ensure_service_user(access, SYSTEM_USER, data_dir=None)
        return any([vm_install.ensure_program(access, program.product, program.version, program.path,
                                              nested=program.nested, task=stages.task) for program in programs])

    stages.run(f"Install the monitoring programs on {access.node['name']}", install)


def _passwords(stages, design: dict, nodes, exporting: list) -> tuple:
    """The monitoring account of each set with nodes ``exporting`` a server's
    figures, made on its writer: the password by set, and the
    ``not_applied`` entries of those without one."""
    from dba_plugin.dba_core.lib.cluster import client_run

    def kept_on(node):
        try:
            return _kept_password(nodes.access(node))
        except (NodeUnreachable, NodeTimeout):
            return None   # another member has the same

    passwords, not_applied = {}, []
    for set_name in sorted({n["set"] for n in exporting}):
        kept = next(filter(None, (kept_on(n) for n in exporting if n["set"] == set_name)), None)
        try:
            writer = client_run.targets_of(set_name, as_dict(as_dict(design.get("sets")).get(set_name)), nodes).writer
        except DbaError as e:
            if kept is None:
                not_applied.append({"what": "component", "name": f"{set_name}/{cat.AGENT}", "message": (
                    f"The servers of `{set_name}` are not monitored yet: the monitoring account needs a writer. {e} "
                    "The next deploy completes it.")})
            passwords[set_name] = kept
            continue
        password = kept or secrets.token_urlsafe(24)
        stages.run(f"Make the monitoring account of {set_name}",
                   lambda: _ensure_account(nodes.access(writer), password))
        passwords[set_name] = password
    return passwords, not_applied


def deploy(stages, design: dict, nodes) -> list:
    """Sets up the monitoring components, after the sets: the management
    node first, then the agents; those the design no longer has are taken off.

    Args:
        stages (Stages): Where the stages run.
        design (dict): The design: its ``groups``, ``components`` and ``sets``.
        nodes (Nodes): The deployment's nodes.

    Returns:
        list: The ``not_applied`` entries.

    Raises:
        DbaError: An image cannot be fetched, a service not be made, or
            Grafana does not answer.
    """
    groups = as_dict(design.get("groups"))
    agent, central = (as_dict(as_dict(design.get("components")).get(c)) for c in cat.MONITORING_COMPONENTS)
    server = _server(nodes.nodes, groups)
    wanted = {n["name"]: _wanted(n, groups) for n in nodes.nodes}
    agents = [n for n in nodes.nodes if cat.AGENT in wanted[n["name"]]] if server is not None else []
    not_applied = []

    def passed_over(node, e) -> None:
        not_applied.append({"what": "component", "name": f"{node['name']}/{cat.AGENT}", "message": (
            f"The monitoring of `{node['name']}` was not set up: {e} The next deploy completes it.")})

    def of_agent(node, password) -> list:
        access = nodes.access(node)
        return _agent(node, agent, _address(access, server), password, _requires_tls(design, node), _place(access))

    def programs(of) -> list:
        """What the agents of nodes run, whether or not their set gets an account."""
        return [service.program for node in of for service in of_agent(node, "")]

    if server is not None:
        access = nodes.access(server)
        services = _services_of_server(access, central, agent)
        # on containers, one engine has the images of every node
        here = agents if access.is_container else [n for n in agents if n is server]
        _install(stages, access, dict.fromkeys([s.program for s in services] + programs(here)))
        stages.run(f"Make the monitoring folders on {server['name']}", lambda: _prepare_folders(access, _FOLDERS))
        for service in services:
            stages.run(f"Set up {service.name} on {server['name']}", lambda service=service: _apply(access, service))
    # one node after the other: a copy is canceled with the task, which knows one at a time
    left_alone = set()
    for node in [n for n in agents if n is not server and not nodes.access(n).is_container]:
        try:
            _install(stages, nodes.access(node), dict.fromkeys(programs([node])))
        except (NodeUnreachable, NodeTimeout) as e:
            passed_over(node, e)
            agents.remove(node)
            left_alone.add(node["name"])   # should it answer again meanwhile, its agent is not taken for one to remove
    passwords, left_out = _passwords(stages, design, nodes, [n for n in agents if _exports_server(n, agent)])
    not_applied += left_out

    def answering(node) -> bool:
        """:func:`set_up`, passing over a node that does not answer, as the set may have been set up without it."""
        try:
            return set_up(node)
        except (NodeUnreachable, NodeTimeout) as e:
            if node in agents or set(cat.MONITORING_COMPONENTS) & set(node.get("components") or []):
                passed_over(node, e)
            return False

    def set_up(node) -> bool:
        """The agent of one node, and what the design no longer has there."""
        access, name = nodes.access(node), node["name"]
        services = of_agent(node, passwords.get(node.get("set"))) if node in agents else []
        if services and not access.is_container:
            _prepare_folders(access, [(VM_CONFIG_DIR, _ROOT)])
        changed = [_apply(access, service) for service in services]
        keep = {s.name for s in services} | set(cat.SERVICES[cat.MONITORING] if cat.MONITORING in wanted[name] else ())
        # one with settings the agent no longer has, or in the network of a node container replaced since, ends too
        if _may_have(access, node, cat.AGENT) and (not services or any(changed)):
            changed.append(access.end_run(FAST))
        changed += [access.remove_service(left) for c in cat.MONITORING_COMPONENTS
                    if _may_have(access, node, c) for left in present(access, c) if left not in keep]
        return any(changed)

    touched = [n for n in nodes.nodes if n["name"] not in left_alone and (
        n in agents or any(_may_have(nodes.access(n), n, c) for c in cat.MONITORING_COMPONENTS))]
    if touched:
        stages.run("Set up the agents on the nodes",
                   lambda: any(vendor_lib.parallel(*[lambda n=n: answering(n) for n in touched])))
    if server is not None:   # last: a first start takes a while, and nothing else waits for it
        stages.run(f"Wait until Grafana answers on {server['name']}",
                   lambda: _wait_answering(nodes.access(server), stages.task))
    return not_applied


# --- For a time --------------------------------------------------------------------------


def _faster(access, interval: int, collectors) -> Optional[bytes]:
    """The settings of a node's agent with a shorter interval, for those of
    its collectors named; None where none of them would collect more often,
    or the agent does not run or its node does not answer."""
    try:
        if access.service(cat.AGENT, "status") != "running":
            return None
        settings = json.loads(access.get_file(_place(access).config_path(cat.AGENT), component=cat.AGENT))
    except (NodeUnreachable, NodeTimeout):
        return None
    config = as_dict(as_dict(as_dict(settings.get("receivers")).get("prometheus")).get("config"))
    jobs = [{**job, **_pace(interval)} for job in config.get("scrape_configs") or []
            if job["job_name"] in collectors and int(job["scrape_interval"].rstrip("s")) > interval]
    if not jobs:
        return None
    config["scrape_configs"] = jobs
    return _json(settings)


def check_options(options: dict) -> tuple:
    """What the set_collection action's options ask for: the seconds it
    lasts - 0 to end it now -, the interval and the collectors.

    Raises:
        DbaError: They are refused.
    """
    seconds, interval = options.get("duration", FAST_SECONDS), options.get("interval")
    if seconds == 0 and is_int(seconds):
        if interval is not None or options.get("collectors") is not None:
            raise DbaError("A `duration` of 0 ends it now; it takes no `interval` and no `collectors`.")
        return 0, None, []
    if not is_int(seconds) or not LEAST_FAST_SECONDS <= seconds <= MOST_FAST_SECONDS:
        raise DbaError(f"`duration` must be a whole number from {LEAST_FAST_SECONDS} to {MOST_FAST_SECONDS}, "
                       "or 0 to end it now.")
    if interval is None:
        raise DbaError("Name the seconds between collections with the option `interval`.")
    settings = cat.COMPONENTS[cat.AGENT]["settings"]
    for key in ("interval", "collectors"):
        if options.get(key) is not None:
            problem = ("`collectors` names one or more." if options[key] == [] else
                       validation.setting_problem(key, settings[key], options[key]))
            if problem:
                raise DbaError(problem)
    return seconds, interval, _collectors(options)


def agents(nodes, set_name: Optional[str] = None, node: Optional[str] = None) -> list:
    """The nodes with an agent: every one, a set's or the one named.

    Raises:
        DbaError: There is no node of that name.
    """
    chosen = [nodes.node(node)] if node else nodes.nodes
    return [n for n in chosen if cat.AGENT in (n.get("components") or []) and set_name in (None, n.get("set"))]


def fast_settings(nodes, chosen: list, interval: int, collectors: list) -> dict:
    """What :func:`collect_faster` runs on each of the nodes ``chosen``: the
    settings by node, without those where nothing would be collected more
    often.

    Raises:
        DbaError: That is none of them.
    """
    if not chosen:
        raise DbaError("There is no `agent` to collect more often: add it, and a `monitoring`, to the topology and "
                       "deploy it.")
    found = vendor_lib.parallel(*[lambda n=n: _faster(nodes.access(n), interval, collectors) for n in chosen])
    answer = {n["name"]: settings for n, settings in zip(chosen, found) if settings is not None}
    if not answer:
        raise DbaError(f"No agent would collect more often: each collects {quoted(collectors)} every {interval} "
                       "seconds or less already, does not collect it, does not run, or its node does not answer.")
    return answer


def collect_faster(stages, nodes, settings: dict, seconds: int) -> None:
    """Has nodes collect with the ``settings`` of :func:`fast_settings` for
    some seconds, in place of what an earlier call started there.

    Raises:
        DbaError: One cannot be started, or ended at once; then none is left.
    """
    # the agents may run a program of another version of this plugin
    on_containers = [n for n in settings if nodes.access(n).is_container]
    for name in [n for n in settings if n not in on_containers] or on_containers[:1]:
        _install(stages, nodes.access(name), [COLLECTOR])

    def start(name, config):
        access = nodes.access(name)
        service = _agent_collector(FAST, config, _place(access))
        argv, origin = _place(access).command(service)
        access.run_for(FAST, argv, seconds, files={path: file.data for path, file in service.files.items()}, **origin)
        return True

    def end(name) -> None:
        try:
            nodes.access(name).end_run(FAST)
        except DbaError:
            pass   # the failure that led here is the one to tell, and the node ends it after its time

    def start_all() -> bool:
        try:
            return any(vendor_lib.parallel(*[lambda item=item: start(*item) for item in settings.items()]))
        except DbaError:
            vendor_lib.parallel(*[lambda n=n: end(n) for n in settings])
            raise

    stages.run("Collect more often", start_all)

    def check():
        # one that ends is removed with its log, so nothing else would tell
        stages.task.sleep(_FAST_CHECK_SECONDS)
        states = vendor_lib.parallel(*[lambda n=n: nodes.access(n).service(FAST, "status") for n in settings])
        ended = [n for n, state in zip(settings, states) if state != "running"]
        if ended:
            vendor_lib.parallel(*[lambda n=n: end(n) for n in settings])
            raise DbaError(f"The faster collector ended at once on {quoted(ended)}; the agents collect at the design's "
                           "interval. Deploy, which brings the agents' settings up to date, then try again.")
        return True

    stages.run("Check that the collectors run", check)


def collect_as_designed(stages, nodes, chosen: list) -> bool:
    """Ends on the nodes ``chosen`` what :func:`collect_faster` started; whether there was any."""
    return bool(stages.run("Collect at the design's pace again", lambda: any(vendor_lib.parallel(
        *[lambda n=n: nodes.access(n).end_run(FAST) for n in chosen]))))
