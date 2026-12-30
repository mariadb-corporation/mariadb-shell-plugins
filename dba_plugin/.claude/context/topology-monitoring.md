# Topology manager: monitoring

Part of [../PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). `lib/cluster/monitoring.py` and `dashboards.py`; the design
is in `docs/topology-manager-analysis.md`, 16.3. Containers only so far. The agent is built from the projects'
official images, with no package of our own (user decision 2026-12-30).

- A component is several services, its main one named as it is
  (`cat.SERVICES`): `agent` (OpenTelemetry Collector), `agent_node`,
  `agent_mariadb` (exporters on 127.0.0.1); `monitoring` (Prometheus),
  `monitoring_collector`, `monitoring_grafana`. `NodeAccess.define_service`
  takes an `image=`; status, logs and the start/stop actions go over all
  services of a component.
- Data path: exporters -> the agent's collector -> OTLP/HTTP 4318 on the
  management node -> Prometheus (127.0.0.1:9090) -> Grafana 3000.
  `translation_strategy` keeps the exporters' metric names (without it
  Prometheus adds `_total` to typed counters only, e.g. `queries`).
- The management node's settings and data are in its volume
  `<node>-monitoring`; settings files are JSON, which YAML readers read.
  Grafana's folders are `cfg:` arguments: the image's `GF_PATHS_*`
  variables win over `grafana.ini`, and provisioning was silently ignored.
- Deploy compares each service with the node and makes again only what
  differs; it runs after the sets and restarts no server. The agents are
  set up side by side in one stage; a node that does not answer is passed
  over (`not_applied`). `deployments._monitored` decides from the target's
  vendor (`cat.runs_on`) whether the engine gets the design at all. The nodes a
  deploy looks at get the components of the design (`designed`): labels
  cannot change on a running container.
- Account `mariadb_dba_monitor`@`127.0.0.1` with `PROCESS, SLAVE MONITOR`,
  one per set, made on the writer; its password is only in the exporters'
  settings. Removing the agent leaves the account.
  A restore never loads it (`restore.OWN_ACCOUNTS`).
- The agents' interval also sets Grafana's `timeInterval` and Prometheus'
  lookback: a rate over less than two samples is empty. A collector with
  nothing to scrape gets the `nop` receiver, without which it exits. The
  exporters end with 143 on a stop, which reads `stopped`.
- The memory check adds rough figures: 384 MiB for `monitoring`, 64 per
  agent (`preflight.py`).
- `set_collection` (`monitoring.collect_faster`, `NodeAccess.run_for`): a
  second collector `agent_fast` beside the agent, in the PID namespace of
  `agent_fast_timer` (`sleep <duration>`): the kernel ends it with the
  timer, the engine removes both (`AutoRemove`), no restart policy. The
  agent is never reconfigured, so nothing has to put the rate back.
  Grafana's `Resolution` variable (each query's min step) shows the finer
  samples; `timeInterval` alone keeps graphs at the design's interval.
  It is checked two seconds after its start, because an ended one is removed
  with its log. Stopping the agent, or a deploy that changes it, ends it.
  `EngineClient.remove_container` waits where the engine is removing the
  container itself (409): the timer's end takes the collector along.
- `Need.component` (`needs.py`) refuses an action as "not yet" on vendors
  whose nodes do not get that component (`cat.runs_on`): `set_collection`
  opens on VMs with `COMPONENT_VENDORS`.
- Limits: host figures are those of the container engine's host; the
  dashboards are our own (PMM's are AGPL: take ideas, no code).
- Tests: `test_monitoring.py`; live: `run_tests.py --containers -k
  monitors_a_set`, which asks Grafana every query of the dashboards.
