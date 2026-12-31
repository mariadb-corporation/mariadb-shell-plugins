# Topology manager: the Workbench

Part of [../PROJECT_CONTEXT.md](../PROJECT_CONTEXT.md). `lib/cluster/workbench.py`; the design is in
`docs/topology-manager-analysis.md`, 16.4. The template and the scripts in it are `deploy/Proxmox` and
`deploy/Debian` of mariadb-shell-workbench.

- Installed, not configured, in an LXC template. `VENDORS["proxmox"]["component_images"]` names it by its
  start; the provisioner makes a node hosting `workbench` from it, on a host whose template storage has it
  (`_hosts_with`), and refuses the plan where none has it and the node is new or made again by another
  `size`: a node deleted first could not be made again.
- A deploy runs the template's own scripts: `configure-workbench.sh <host> <users>` with `CERTIFICATE=own`,
  `setup-keycloak-realm.sh` for users added later. What was configured is kept in
  `/etc/mariadb-shell-workbench/deployment.json` on the node (`RECORD`): written before with `unfinished`, and
  last without it. While it is `unfinished` the next deploy configures again (the scripts are safe to repeat).
- The host name differs per place, so it is a target setting (`workbench_host`); `deployments._engine_design`
  hands it to the engine as the component's `host`.
- Its units are the template's: nginx, the spawner, and two that podman's generator makes (Keycloak,
  oauth2-proxy). A generated unit cannot be disabled: a stop masks it, a start unmasks it and reloads
  systemd first. `NodeAccess.service` knows `dba-*` units only, so state, logs and actions
  of this component go through `workbench.py` (`engine.component_handler`). `_look` reads all of it in one
  round trip.
- The state is the worst of the units', so whether there is anything to stop is `Found.down`: one unit down
  hides three that run. A stop clears systemd's `failed`, which a killed unit keeps.
- Before a stopped one is configured again nginx has to run (`_PREPARE`): the template's scripts reload it.
  Users are added only once Keycloak is ready; `systemctl start` returns before that.
- Another host name configures it again. The login leads back to the new name because
  `setup-keycloak-realm.sh` sets the client's addresses at each run; a template whose script sets them only
  when it makes the realm refuses the sign-in (400) after a change.
- Keycloak takes no user name under 3 characters, and the spawner none that is an account or group of the
  node: `WORKBENCH_RESERVED_USERS`.
- Dropping the component stops it and takes `host` out of the record, which makes it `missing`; its data
  and accounts stay on the node.
  A user the file no longer names keeps the account: a `not_applied` entry says so at each deploy.
- An existing management node is not converted. A changed `size` makes it again, from the template.
- Never read or show `initial-passwords`; the status's endpoint names the file only.
- Tests: `test_workbench.py`; live: `run_tests.py --proxmox -k workbench`, which needs the template on a host
  and, for the one on a gateway, the private network.
