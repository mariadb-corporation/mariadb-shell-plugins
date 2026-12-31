# Topology manager: monitoring

Part of [../PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). `lib/cluster/monitoring.py` and `dashboards.py`; the design
is in `docs/topology-manager-analysis.md`, 16.3. The programs come from the projects' official images on containers and from
their publishers' packages on VMs, with no package of our own.

- A component is several services, its main one named as it is
  (`cat.SERVICES`): `agent` (OpenTelemetry Collector), `agent_node`,
  `agent_mariadb` (exporters on 127.0.0.1); `monitoring` (Prometheus),
  `monitoring_collector`, `monitoring_grafana`. `NodeAccess.define_service`
  takes an `image=`; status, logs and the start/stop actions go over all
  services of a component.
- `Program` pins one version for the image and the package; `Place` holds
  all that differs between containers and VMs (folders, users, settings
  paths, how the exporter logs in). A node gets only the programs its
  services run (`_install`), one VM after the other, since a task cancels
  one copy at a time. On VMs `vm_install.ensure_program` unpacks it to `/opt/mariadb-dba/<product>/<version>`
  (from `server_packages.published_package`: the package repository, else its
  publisher where downloads are on). The units run as `mariadb-dba-monitor`
  with `Restart=on-failure` (the private address can come late at boot), and
  the agent's settings are in `/etc/mariadb-dba-agent/<service>.yaml`. One
  that keeps failing is `activating (auto-restart)` most of the time, which
  `SshAccess` reports as `failed` for these services only.
- On VMs the collector listens on the private address (4318), Grafana and
  Prometheus on the loopback address: Grafana needs no login. The status's
  endpoint is the Workbench's `/grafana/` where that runs ([topology-workbench.md](topology-workbench.md)),
  else names the SSH `tunnel` (`SshAccess.tunnel`): through a jump host
  with a key as a `ProxyCommand`, since `ssh -J` does not use the `-i` key there.
- On VMs the server listens on its private address only, so the exporter logs in
  through the socket, as `@localhost`.
- Agents reach the management node by its name on containers, by its private
  address on VMs.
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
  over (`not_applied`), and left alone for the rest of the deploy, or its
  agent would be taken for one to remove. The nodes a
  deploy looks at get the components of the design (`designed`): labels
  cannot change on a running container. A VM's labels are the design's
  before the engine runs, so what the design dropped is found by asking the
  VM for its services (`_may_have`), never by its labels.
- Account `mariadb_dba_monitor`@`127.0.0.1` (VMs: `@localhost`) with `PROCESS, SLAVE MONITOR`,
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
  On VMs it is a transient unit (`systemd-run`, `RuntimeMaxSec`, `--collect`).
- Limits: on containers host figures are those of the engine's host; the
  dashboards are our own (PMM's are AGPL: take ideas, no code).
- Tests: `test_monitoring.py`; live: `run_tests.py --containers -k
  monitors_a_set` and `--proxmox -k monitors_a_set_of_vms`, which ask Grafana
  every query of the dashboards.
