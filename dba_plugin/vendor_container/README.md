# Container vendor plugin for the MariaDB DBA plugin

Adds `dba.vendor.container` to MariaDB Shell: the user's own container
engine - Docker, Podman, colima, Rancher Desktop - as a vendor (feature set
`Containers`), spoken to over the Docker Engine API. It is what a topology's
`container` target deploys to: each node is a group of containers sharing
one network namespace, on a network of the deployment's own.

## No API key, no projects

The engine runs on the user's machine and needs no API key. It is found as
the Docker CLI finds it:

1. the endpoint given (a topology target's `endpoint` setting);
2. `DOCKER_HOST`, with `DOCKER_TLS_VERIFY` and `DOCKER_CERT_PATH`;
3. the active Docker context (`DOCKER_CONTEXT`, else `currentContext` in
   `~/.docker/config.json`);
4. the platform's known sockets: Docker Desktop, colima, Rancher Desktop and
   Podman on macOS; `/var/run/docker.sock` and the rootless Docker and
   Podman sockets on Linux.

Endpoints are `unix://` sockets and `tcp://` addresses, with TLS. Windows
named pipes are not offered yet: expose the engine on a `tcp://` endpoint
there. `ssh://` endpoints are not offered.

## Object types

| Object type  | Engine name | Operations                         |
| ------------ | ----------- | ---------------------------------- |
| `containers` | container   | list, status, create, delete       |
| `volumes`    | volume      | list, status, create, delete       |
| `networking` | network     | list, status, create, delete       |

Only what the dba plugin made is listed: everything it creates carries the
label `dba_managed=true`, and nothing without it is listed, changed or
deleted. Docker objects keep the labels they were created with, so nothing
is updated. Nothing on the user's engine is billed.

## Create settings

- `containers`: `name` and `image` (pulled where the engine lacks it);
  `command`, `network` (a network's name, reached there by the container's
  name, or `container:<name>` to share that container's network),
  `volumes` (`<volume>:<absolute path>`), `ports` (`{"3306": 13306}`, the
  container's port to the host's). The container is started at once and
  restarted with the engine unless stopped.
- `volumes` and `networking`: `name`.

## Tests

The unit tests run against an engine in the test process
(`dba_core/tests/fake_docker.py`). The live tests run against the local
engine with `run_tests.py --containers`; they label everything they create
and delete it again.
