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

"""The Grafana dashboards of a deployment's ``monitoring``
(:mod:`.monitoring`): servers - the home page -, replication, Galera and
hosts, made from the panels below. The metrics are those of the MySQL server
exporter (``mysql_*``) and Node Exporter (``node_*``), whose ``instance``
label is the node's name.
"""

# cSpell:ignore promql wsrep innodb fstype timeseries

DATASOURCE = "dba-prometheus"
HOME = "servers"

_SOURCE = {"type": "prometheus", "uid": DATASOURCE}
_NODE = 'instance=~"$node"'
_FS = _NODE + ',fstype!~"tmpfs|overlay|squashfs|ramfs"'
_NO_LO = _NODE + ',device!~"lo|veth.*"'

# Each panel: its title, its unit as Grafana names it, and its queries as
# (PromQL, legend); a "stat" shows the last value, a "graph" the course.
_STAT, _GRAPH = "stat", "timeseries"


def _words(zero: tuple, one: tuple) -> list:
    """What a stat shows for 0 and 1, each as ``(text, color)``."""
    return [{"type": "value", "options": {str(i): {"text": text, "color": color}
                                          for i, (text, color) in enumerate((zero, one))}}]


_UP_DOWN = _words(("Down", "red"), ("Up", "green"))
_NO_YES = _words(("No", "red"), ("Yes", "green"))
_WRITER = _words(("Writer", "green"), ("Read-only", "blue"))


def _now(name: str) -> str:
    return f"mysql_{name}{{{_NODE}}}"


def _status(name: str) -> str:
    return f"rate(mysql_global_status_{name}{{{_NODE}}}[$__rate_interval])"


_DASHBOARDS = {
    "servers": ("MariaDB servers", "mysql_up", [
        (_STAT, "Server", "none", [(_now("up"), "{{instance}}")], _UP_DOWN),
        (_STAT, "Role", "none", [(_now("global_variables_read_only"), "{{instance}}")], _WRITER),
        (_GRAPH, "Queries per second", "ops", [(_status("queries"), "{{instance}}")]),
        (_GRAPH, "Connections", "none", [
            (_now("global_status_threads_connected"), "{{instance}} connected"),
            (_now("global_status_threads_running"), "{{instance}} running")]),
        (_GRAPH, "Statements per second", "ops", [
            ('sum by (instance, command) (rate(mysql_global_status_commands_total{' + _NODE
             + ',command=~"select|insert|update|delete|replace|commit|rollback"}[$__rate_interval]))',
             "{{instance}} {{command}}")]),
        (_GRAPH, "Slow queries per second", "ops", [(_status("slow_queries"), "{{instance}}")]),
        (_GRAPH, "InnoDB buffer pool reads from disk", "percentunit", [
            # an idle server has no requests to divide by
            (f"{_status('innodb_buffer_pool_reads')} / clamp_min({_status('innodb_buffer_pool_read_requests')}, 1)",
             "{{instance}}")]),
        (_GRAPH, "InnoDB row lock waits per second", "ops", [(_status("innodb_row_lock_waits"), "{{instance}}")]),
        (_GRAPH, "Network traffic", "Bps", [(_status("bytes_received"), "{{instance}} in"),
                                            (_status("bytes_sent"), "{{instance}} out")]),
        (_GRAPH, "Temporary tables on disk per second", "ops", [
            (_status("created_tmp_disk_tables"), "{{instance}}")]),
    ]),
    "replication": ("MariaDB replication", "mysql_up", [
        (_STAT, "Replica receives", "none", [
            (_now("slave_status_slave_io_running"), "{{instance}}")], _NO_YES),
        (_STAT, "Replica applies", "none", [
            (_now("slave_status_slave_sql_running"), "{{instance}}")], _NO_YES),
        (_GRAPH, "Replication lag", "s", [
            (_now("slave_status_seconds_behind_master"), "{{instance}}")]),
        (_GRAPH, "Relay log space", "bytes", [
            (_now("slave_status_relay_log_space"), "{{instance}}")]),
        (_GRAPH, "Semi-synchronous replicas of the writer", "none", [
            (_now("global_status_rpl_semi_sync_master_clients"), "{{instance}}")]),
        (_GRAPH, "Binary log written", "Bps", [(_status("binlog_bytes_written"), "{{instance}}")]),
    ]),
    "galera": ("MariaDB Galera", "mysql_global_status_wsrep_cluster_size", [
        (_STAT, "Cluster size", "none", [(_now("global_status_wsrep_cluster_size"), "{{instance}}")]),
        (_STAT, "Ready", "none", [(_now("global_status_wsrep_ready"), "{{instance}}")], _NO_YES),
        (_GRAPH, "Flow control paused", "percentunit", [
            (_status("wsrep_flow_control_paused_ns") + " / 1e9", "{{instance}}")]),
        (_GRAPH, "Receive queue", "none", [
            (_now("global_status_wsrep_local_recv_queue"), "{{instance}}")]),
        (_GRAPH, "Certification failures and aborts per second", "ops", [
            (_status("wsrep_local_cert_failures"), "{{instance}} failures"),
            (_status("wsrep_local_bf_aborts"), "{{instance}} aborts")]),
        (_GRAPH, "Replicated traffic", "Bps", [(_status("wsrep_received_bytes"), "{{instance}} received"),
                                               (_status("wsrep_replicated_bytes"), "{{instance}} sent")]),
    ]),
    "hosts": ("Hosts", "node_load1", [
        (_GRAPH, "CPU used", "percentunit", [
            (f'1 - avg by (instance) (rate(node_cpu_seconds_total{{{_NODE},mode="idle"}}[$__rate_interval]))',
             "{{instance}}")]),
        (_GRAPH, "Load over one minute", "none", [(f"node_load1{{{_NODE}}}", "{{instance}}")]),
        (_GRAPH, "Memory used", "percentunit", [
            (f"1 - node_memory_MemAvailable_bytes{{{_NODE}}} / node_memory_MemTotal_bytes{{{_NODE}}}",
             "{{instance}}")]),
        (_GRAPH, "Disk space used", "percentunit", [
            (f"max by (instance) (1 - node_filesystem_avail_bytes{{{_FS}}} / node_filesystem_size_bytes{{{_FS}}})",
             "{{instance}} fullest")]),
        (_GRAPH, "Disk traffic", "Bps", [
            (f"sum by (instance) (rate(node_disk_read_bytes_total{{{_NODE}}}[$__rate_interval]))",
             "{{instance}} read"),
            (f"sum by (instance) (rate(node_disk_written_bytes_total{{{_NODE}}}[$__rate_interval]))",
             "{{instance}} written")]),
        (_GRAPH, "Network traffic", "Bps", [
            (f"sum by (instance) (rate(node_network_receive_bytes_total{{{_NO_LO}}}[$__rate_interval]))",
             "{{instance}} in"),
            (f"sum by (instance) (rate(node_network_transmit_bytes_total{{{_NO_LO}}}[$__rate_interval]))",
             "{{instance}} out")]),
    ]),
}


def _panel(number: int, kind: str, title: str, unit: str, queries: list, mappings=()) -> dict:
    return {
        "id": number + 1, "type": kind, "title": title, "datasource": _SOURCE,
        "gridPos": {"x": 12 * (number % 2), "y": 8 * (number // 2), "w": 12, "h": 8},
        "fieldConfig": {"defaults": {"unit": unit, "mappings": list(mappings),
                                     **({"custom": {"axisSoftMin": 0, "axisSoftMax": 1}} if unit == "percentunit"
                                        else {})}, "overrides": []},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "textMode": "value_and_name"} if kind == _STAT else {},
        "targets": [{"refId": chr(ord("A") + i), "expr": expression, "legendFormat": legend, "datasource": _SOURCE,
                     "interval": "$resolution"}
                    for i, (expression, legend) in enumerate(queries)],
    }


def queries() -> list:
    """Every query of every dashboard, as ``(dashboard, panel title, PromQL)``."""
    return [(name, panel[1], query) for name, (_, _, panels) in _DASHBOARDS.items()
            for panel in panels for query, _ in panel[3]]


def build(interval: int) -> dict:
    """The dashboards as Grafana reads them, by file name, for agents that
    collect every ``interval`` seconds: the finest their graphs show, but for
    a finer ``Resolution`` picked while the agents collect more often."""
    steps = [f"{interval}s", *(f"{step}s" for step in (10, 5, 2, 1) if step < interval)]
    links = [{"type": "dashboards", "tags": ["mariadb"], "title": "Dashboards", "asDropdown": False,
              "keepTime": True, "includeVars": True}]
    return {name: {
        "uid": f"dba-{name}", "title": title, "tags": ["mariadb"], "schemaVersion": 41, "editable": False,
        "refresh": "15s", "time": {"from": "now-1h", "to": "now"}, "links": links,
        "templating": {"list": [{
            "name": "node", "label": "Node", "type": "query", "datasource": _SOURCE, "refresh": 2, "sort": 1,
            "multi": True, "includeAll": True, "allValue": ".*", "current": {"text": "All", "value": "$__all"},
            "query": {"query": f"label_values({metric}, instance)", "refId": "node"}}, {
            "name": "resolution", "label": "Resolution", "type": "custom", "query": ",".join(steps),
            "current": {"text": steps[0], "value": steps[0]},
            "options": [{"text": step, "value": step, "selected": step == steps[0]} for step in steps]}]},
        "panels": [_panel(i, *panel) for i, panel in enumerate(panels)],
    } for name, (title, metric, panels) in _DASHBOARDS.items()}
