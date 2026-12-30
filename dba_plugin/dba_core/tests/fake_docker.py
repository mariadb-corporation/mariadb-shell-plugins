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

"""A container engine in the test process, for the container backend's tests.

:class:`FakeDocker` answers the Docker Engine API requests the client
sends - over ``httpx2.MockTransport``, so the real client's requests, paths
and parsing are what is tested - and keeps its images, containers, volumes,
networks and the files in containers in memory. A command run in a
container is answered by :attr:`FakeDocker.commands` (a callable taking the
container, the command, its stdin and user), else by the few commands node
access itself runs (``ln``, ``mv``, ``rm``, ``chown``, ``test -e``,
``cat``), on the container's files. The connection an exec or an attach
takes over is a :class:`FakeStream`. A command started by
``ContainerAccess.start`` - ``setsid -w sh -c ... sh <argv>`` - says a
process number first; ``sleep infinity`` runs until its group is killed,
``cat`` without arguments until its input is closed.

The ``docker`` fixture puts it under every engine client the code opens,
with the endpoint found as ``unix:///fake/docker.sock``; ``packages``
publishes server packages of 11.8.10 and 12.3.3 that need no network.
"""

# cSpell:ignore mysqlsh MariaDB httpx

import collections
import collections.abc
import hashlib
import io
import itertools
import json
import re
import socket
import tarfile
import threading
import urllib.parse

import pytest

from dba_plugin.dba_core.lib import server_packages
from dba_plugin.dba_core.lib.container import engine as engine_lib
from dba_plugin.dba_core.lib.container import layout

FAKE_SOCKET = "/fake/docker.sock"


_SHARED = (layout.TLS_MOUNT + "/", layout.MONITORING_DIR + "/")


class SharedFiles(collections.abc.MutableMapping):
    """The files of a container mounting a node's TLS or monitoring volume, or taking it
    with ``VolumesFrom``: those under its mount point are the volume's, kept
    while the volume is, the rest the container's own. (The data volume is
    modelled by the fakes that read it.)"""

    def __init__(self, source: dict):
        self.own, self.source = {}, source

    def _of(self, path: str) -> dict:
        return self.source if path.startswith(_SHARED) else self.own

    def __getitem__(self, path):
        return self._of(path)[path]

    def __setitem__(self, path, value):
        self._of(path)[path] = value

    def __delitem__(self, path):
        del self._of(path)[path]

    def __iter__(self):
        yield from self.own
        yield from (path for path in self.source if path.startswith(_SHARED))

    def __len__(self):
        return sum(1 for _ in self)


def frame(stream: int, data: bytes) -> bytes:
    """One frame of a multiplexed stream."""
    return bytes([stream, 0, 0, 0]) + len(data).to_bytes(4, "big") + data


def frames(out, err) -> list:
    """The frames of a command's output; ``out`` may be a list of pieces,
    each its own frame."""
    pieces = out if isinstance(out, list) else [out]
    return [frame(1, piece) for piece in pieces if piece] + ([frame(2, err)] if err else [])


class _Socket:
    def __init__(self, stream):
        self.stream = stream

    def shutdown(self, how):
        self.stream.closed_write = True
        self.stream.stdin_closed.set()


class FakeStream:
    """The connection an exec's start or a container's attach takes over:
    what is written is the command's stdin; reading runs the command once
    and answers its output, framed as the engine frames it.

    ``run`` answers ``(code, out, err)``, or a list of what is read in
    turn: bytes, an event waited for (a read timing out meanwhile), or a
    function answering more of the list when it is reached."""

    def __init__(self, run):
        self.run = run
        self.stdin = b""
        self.closed_write = False
        self.stdin_closed = threading.Event()
        self.output = None

    def write(self, data, timeout=None):
        self.stdin += data

    def get_extra_info(self, name):
        return _Socket(self) if name == "socket" else None

    def read(self, size, timeout=None):
        if self.output is None:
            produced = self.run(self.stdin if self.closed_write else None)
            self.output = collections.deque(produced if isinstance(produced, list) else frames(*produced[1:]))
        while self.output:
            head = self.output[0]
            if isinstance(head, threading.Event):
                if not head.wait(timeout):
                    raise socket.timeout("timed out")
                self.output.popleft()
            elif callable(head):
                self.output.popleft()
                self.output.extendleft(reversed(head()))
            elif len(head) > size:
                self.output[0] = head[size:]
                return head[:size]
            else:
                return self.output.popleft()
        return b""

    def close(self):
        pass


class FakeDocker:
    """An engine keeping everything in memory.

    Args:
        architecture (str): What ``/info`` says the engine runs on.
        memory (int): Its memory, in bytes.
        os_type (str): ``linux``, or ``windows`` for Docker Desktop in
            Windows mode.
        api_version (str): The API version ``/_ping`` answers.
    """

    def __init__(self, architecture="aarch64", memory=8 * 1024 ** 3, os_type="linux", api_version="1.47"):
        self.architecture = architecture
        self.memory = memory
        self.os_type = os_type
        self.api_version = api_version
        self.images = {}
        self.containers = {}
        self.volumes = {}
        # the files of each TLS volume (see SharedFiles), which outlive the containers
        self.volume_files = {}
        self.networks = {}
        self.execs = {}
        self.exec_stdin = {}
        self.builds = []
        self.pulls = []
        self.requests = []
        self.commands = None
        self.refuse_start = set()
        self.processes = {}
        self.archive_gate = None
        self.held_ports = set()
        self._ids = itertools.count(1)
        self._pids = itertools.count(100)

    # --- Helpers for tests ------------------------------------------------------------

    def _id(self) -> str:
        return f"{next(self._ids):012x}" * 4

    def add_image(self, tag: str, labels=None) -> None:
        self.images[tag] = {"Id": f"sha256:{self._id()}", "RepoTags": [tag], "Config": {"Labels": labels or {}}}

    def add_container(self, name: str, labels=None, image="debian:13", state="running", ports=None) -> dict:
        """A container the engine has, made outside the code under test."""
        details = self._new_container(name, {"Image": image, "Labels": labels or {}, "HostConfig": {}})
        details["State"]["Status"] = state
        if ports:
            details["HostConfig"]["PortBindings"] = {f"{inner}/tcp": [{"HostPort": str(host)}]
                                                     for inner, host in ports.items()}
        return details

    def by_name(self, name: str):
        return self._container(name)

    def files(self, name: str) -> dict:
        return self._container(name)["files"]

    # --- The API ------------------------------------------------------------------------

    def handle(self, request):
        import httpx2

        path = request.url.path
        params = dict(request.url.params)
        body = None
        if request.content and request.headers.get("content-type", "").startswith("application/json"):
            body = json.loads(request.content)
        self.requests.append({"method": request.method, "path": path, "params": params, "json": body})
        if path == "/_ping":
            return httpx2.Response(200, text="OK", headers={"Api-Version": self.api_version,
                                                            "OSType": self.os_type})
        match = re.fullmatch(r"/v(\d+\.\d+)(/.*)", path)
        if not match:
            return self._error(404, f"page not found: {path}")
        route = urllib.parse.unquote(match.group(2))
        for pattern, method, handler in self._routes():
            found = re.fullmatch(pattern, route)
            if found and request.method == method:
                return handler(request, params, body, *found.groups())
        return self._error(404, f"no route for {request.method} {route}")

    def _routes(self):
        return [
            (r"/info", "GET", lambda r, p, b: self._json({"OSType": self.os_type, "Architecture": self.architecture,
                                                          "MemTotal": self.memory, "NCPU": 4})),
            (r"/version", "GET", lambda r, p, b: self._json({"ApiVersion": self.api_version, "Version": "29.0"})),
            (r"/images/json", "GET", lambda r, p, b: self._json(
                [i for i in self.images.values() if self._matches(i["Config"]["Labels"], p)])),
            (r"/images/create", "POST", self._pull),
            (r"/images/(.+)/json", "GET", lambda r, p, b, name: self._json(self.images[name]) if name in self.images
             else self._error(404, f"No such image: {name}")),
            (r"/images/(.+)", "DELETE", self._remove_image),
            (r"/build", "POST", self._build),
            (r"/containers/json", "GET", self._list_containers),
            (r"/containers/create", "POST", self._create_container),
            (r"/containers/([^/]+)/json", "GET", lambda r, p, b, name: self._json(self._public(self._container(name)))
             if self._container(name) else self._error(404, f"No such container: {name}")),
            (r"/containers/([^/]+)/(start|stop|restart|kill)", "POST", self._action),
            (r"/containers/([^/]+)/wait", "POST", self._wait),
            (r"/containers/([^/]+)/logs", "GET", self._logs),
            (r"/containers/([^/]+)/exec", "POST", self._create_exec),
            (r"/containers/([^/]+)/attach", "POST", self._attach),
            (r"/containers/([^/]+)/archive", "PUT", self._put_archive),
            (r"/containers/([^/]+)/archive", "GET", self._get_archive),
            (r"/containers/([^/]+)", "DELETE", self._remove_container),
            (r"/exec/([^/]+)/start", "POST", self._start_exec),
            (r"/exec/([^/]+)/json", "GET", lambda r, p, b, exec_id: self._json(self.execs[exec_id])),
            (r"/volumes", "GET", lambda r, p, b: self._json({"Volumes": [
                v for v in self.volumes.values() if self._matches(v["Labels"], p)], "Warnings": []})),
            (r"/volumes/create", "POST", self._create_volume),
            (r"/volumes/([^/]+)", "GET", lambda r, p, b, name: self._json(self.volumes[name])
             if name in self.volumes else self._error(404, f"no such volume: {name}")),
            (r"/volumes/([^/]+)", "DELETE", self._remove_volume),
            (r"/networks", "GET", lambda r, p, b: self._json(
                [n for n in self.networks.values() if self._matches(n["Labels"], p)])),
            (r"/networks/create", "POST", self._create_network),
            (r"/networks/([^/]+)", "GET", lambda r, p, b, name: self._json(self._network(name))
             if self._network(name) else self._error(404, f"network {name} not found")),
            (r"/networks/([^/]+)", "DELETE", self._remove_network),
        ]

    @staticmethod
    def _json(answer, status=200):
        import httpx2

        return httpx2.Response(status, json=answer)

    @staticmethod
    def _error(status, message):
        import httpx2

        return httpx2.Response(status, json={"message": message})

    @staticmethod
    def _matches(labels, params) -> bool:
        filters = json.loads(params.get("filters") or "{}").get("label") or []
        labels = labels or {}
        for wanted in filters:
            key, separator, value = wanted.partition("=")
            if key not in labels or (separator and labels[key] != value):
                return False
        return True

    def _streamed(self, lines):
        import httpx2

        return httpx2.Response(200, content="".join(json.dumps(line) + "\n" for line in lines).encode())

    # images

    def _pull(self, request, params, body):
        name = f"{params['fromImage']}:{params.get('tag') or 'latest'}"
        self.pulls.append(name)
        self.add_image(name)
        return self._streamed([{"status": f"Pulling from {params['fromImage']}"}, {"status": "Downloaded"}])

    def _build(self, request, params, body):
        context = request.read()
        self.builds.append({"params": params, "context": context})
        labels = json.loads(params.get("labels") or "{}")
        self.add_image(params["t"], labels)
        return self._streamed([{"stream": "Step 1/6 : FROM debian:13-slim\n"}, {"stream": " ---> abc\n"},
                               {"aux": {"ID": self.images[params["t"]]["Id"]}},
                               {"stream": f"Successfully tagged {params['t']}\n"}])

    def _remove_image(self, request, params, body, name):
        if self.images.pop(name, None) is None:
            return self._error(404, f"No such image: {name}")
        return self._json([{"Untagged": name}])

    # containers

    def _container(self, name):
        for details in self.containers.values():
            if name in (details["Id"], details["Name"].lstrip("/")) or details["Id"].startswith(name):
                return details
        return None

    def _network(self, name):
        for details in self.networks.values():
            if name in (details["Id"], details["Name"]):
                return details
        return None

    @staticmethod
    def _public(details):
        return {key: value for key, value in details.items() if key != "files"}

    def _new_container(self, name, body) -> dict:
        container_id = self._id()
        host_config = body.get("HostConfig") or {}
        mounts = [{"Type": "volume", "Name": mount["Source"], "Destination": mount["Target"]}
                  for mount in host_config.get("Mounts") or ()]
        network = host_config.get("NetworkMode")
        networks = {}
        if network and not network.startswith("container:") and network not in ("none", "host"):
            networks[network] = {"IPAddress": f"172.20.0.{len(self.containers) + 2}"}
        details = {
            "Id": container_id, "Name": f"/{name}", "Created": "2026-12-23T10:00:00Z",
            "State": {"Status": "created", "Running": False, "ExitCode": 0},
            "Config": {"Image": body.get("Image"), "Labels": dict(body.get("Labels") or {}), "Cmd": body.get("Cmd"),
                       "Entrypoint": body.get("Entrypoint"),
                       "Hostname": body.get("Hostname"), "User": body.get("User", ""),
                       "OpenStdin": body.get("OpenStdin", False), "WorkingDir": body.get("WorkingDir", "")},
            "Image": f"sha256:{container_id}", "HostConfig": host_config, "Mounts": mounts,
            "NetworkSettings": {"Networks": networks}, "files": {}, "logs": [],
        }
        volume = next((m["Name"] for m in mounts if m["Destination"] in (layout.TLS_MOUNT, layout.MONITORING_DIR)), None)
        source = self._container((host_config.get("VolumesFrom") or [""])[0])
        if volume is not None:
            details["files"] = SharedFiles(self.volume_files.setdefault(volume, {}))
        elif source is not None and isinstance(source["files"], SharedFiles):
            details["files"] = SharedFiles(source["files"].source)
        self.containers[container_id] = details
        return details

    def _list_containers(self, request, params, body):
        listed = []
        for details in self.containers.values():
            if params.get("all") != "1" and details["State"]["Status"] != "running":
                continue
            if not self._matches(details["Config"]["Labels"], params):
                continue
            ports = [{"PrivatePort": int(inner.split("/")[0]), "PublicPort": int(binding["HostPort"]),
                      "Type": inner.split("/")[1], "IP": binding.get("HostIp") or "0.0.0.0"}
                     for inner, bindings in (details["HostConfig"].get("PortBindings") or {}).items()
                     for binding in bindings]
            state = details["State"]
            listed.append({
                "Id": details["Id"], "Names": [details["Name"]], "Image": details["Config"]["Image"],
                "State": state["Status"], "Labels": details["Config"]["Labels"], "Created": 1798020000,
                "Status": f"Exited ({state['ExitCode']}) 1 minute ago" if state["Status"] == "exited" else "Up",
                "Ports": ports, "Mounts": details["Mounts"], "NetworkSettings": details["NetworkSettings"],
            })
        return self._json(listed)

    def _create_container(self, request, params, body):
        name = params.get("name")
        if self._container(name):
            return self._error(409, f'Conflict. The container name "/{name}" is already in use.')
        if body.get("Image") not in self.images:
            return self._error(404, f"No such image: {body.get('Image')}")
        network = (body.get("HostConfig") or {}).get("NetworkMode")
        if network and network.startswith("container:") and body.get("Hostname"):
            return self._error(400, "conflicting options: hostname and the network mode")
        return self._json({"Id": self._new_container(name, body)["Id"], "Warnings": []}, 201)

    def _action(self, request, params, body, name, action):
        details = self._container(name)
        if details is None:
            return self._error(404, f"No such container: {name}")
        state = details["State"]
        if action == "start":
            if details["Name"].lstrip("/") in self.refuse_start:
                return self._error(500, "driver failed programming external connectivity: port is already allocated")
            if state["Status"] == "running":
                return self._json(None, 304)
            state.update(Status="running", Running=True, ExitCode=0, Starts=state.get("Starts", 0) + 1)
        elif action == "stop":
            if state["Status"] != "running":
                return self._json(None, 304)
            state.update(Status="exited", Running=False, ExitCode=0)
        elif action == "kill":
            if state["Status"] != "running":
                return self._error(409, f"Container {name} is not running")
            state.update(Status="exited", Running=False, ExitCode=137)
        else:
            state.update(Status="running", Running=True, ExitCode=0, Starts=state.get("Starts", 0) + 1)
        import httpx2

        return httpx2.Response(204)

    def _wait(self, request, params, body, name):
        details = self._container(name)
        return self._json({"StatusCode": details["State"]["ExitCode"]})

    def _logs(self, request, params, body, name):
        import httpx2

        details = self._container(name)
        lines = details["logs"][-int(params.get("tail") or 1000):]
        return httpx2.Response(200, content=b"".join(frame(stream, data) for stream, data in lines),
                               headers={"Content-Type": "application/vnd.docker.multiplexed-stream"})

    def _remove_container(self, request, params, body, name):
        details = self._container(name)
        if details is None:
            return self._error(404, f"No such container: {name}")
        if details["State"]["Status"] == "running" and params.get("force") != "1":
            return self._error(409, "You cannot remove a running container. Stop it first or force it.")
        del self.containers[details["Id"]]
        import httpx2

        return httpx2.Response(204)

    # commands

    def _run(self, details, argv, stdin, user, env):
        if argv[:3] == ["sh", "-c", 'kill -9 "-$1"']:
            process = self.processes.get(int(argv[4]))
            if process is None or process["ended"].is_set():
                return 1, b"", b"kill: No such process\n"
            process["killed"] = True
            process["ended"].set()
            return 0, b"", b""
        if self.commands is not None:
            answer = self.commands(details, list(argv), stdin, user)
            if answer is not None:
                return answer
        return self._builtin(details, list(argv), stdin)

    @staticmethod
    def _builtin(details, argv, stdin):
        files = details["files"]
        name = argv[0]
        if name == "ln" and len(argv) == 3:
            if argv[2] in files:
                return 1, b"", f"ln: failed to create hard link '{argv[2]}': File exists\n".encode()
            files[argv[2]] = dict(files[argv[1]])
            return 0, b"", b""
        if name == "mv":
            source, target = argv[-2], argv[-1]
            files[target] = files.pop(source)
            return 0, b"", b""
        if name == "rm":
            files.pop(argv[-1], None)
            return 0, b"", b""
        if name == "chown":
            owner, path = argv[1], argv[2]
            if owner.split(":")[0] not in ("root", "mysql", "0", "999"):
                return 1, b"", f"chown: invalid user: '{owner}'\n".encode()
            files[path]["owner"] = owner
            return 0, b"", b""
        if name == "install" and argv[1] == "-d":
            files[argv[-1] + "/."] = {"data": b"", "mode": 0o755}
            return 0, b"", b""
        if name == "test" and argv[1] == "-d":
            return (0 if argv[2] + "/." in files else 1), b"", b""
        if name == "test" and argv[1] == "-e":
            return (0 if argv[2] in files else 1), b"", b""
        if name == "cat":
            if stdin is not None:
                return 0, stdin, b""
            return 0, files[argv[1]]["data"], b""
        if name == "bash" and "/dev/tcp/" in argv[2]:   # a component of the node listens
            return 0, b"", b""
        if name in ("true", "sleep"):
            return 0, b"", b""
        if name == "false":
            return 1, b"", b""
        return 127, b"", f"{name}: not found\n".encode()

    def _create_exec(self, request, params, body, name):
        details = self._container(name)
        if details is None:
            return self._error(404, f"No such container: {name}")
        if details["State"]["Status"] != "running":
            return self._error(409, f"Container {details['Id']} is not running")
        exec_id = self._id()
        self.execs[exec_id] = {"ID": exec_id, "Container": details["Id"], "Cmd": body["Cmd"],
                               "User": body.get("User"), "Env": body.get("Env"), "Running": False, "ExitCode": None,
                               "AttachStdin": body.get("AttachStdin")}
        return self._json({"Id": exec_id}, 201)

    def _start_exec(self, request, params, body, exec_id):
        import httpx2

        details = self.execs[exec_id]
        container = self.containers[details["Container"]]
        details["Running"] = True

        def run(stdin):
            code, out, err = self._run(container, details["Cmd"], stdin, details["User"], details["Env"])
            details.update(ExitCode=code, Running=False)
            self.exec_stdin[exec_id] = stdin
            return code, out, err

        argv = details["Cmd"]
        if argv[:4] != ["setsid", "-w", "sh", "-c"]:
            stream = FakeStream(run)
        else:
            stream = FakeStream(lambda stdin: self._in_group(details, container, argv[6:], stream))
        return httpx2.Response(101, headers={"Content-Type": "application/vnd.docker.multiplexed-stream"},
                               extensions={"network_stream": stream})

    def _in_group(self, details, container, argv, stream) -> list:
        """A command started in a process group of its own: its number,
        then the command, which may wait for its input or a kill."""
        pid = next(self._pids)
        process = self.processes[pid] = {"ended": threading.Event(), "argv": argv}

        def end(code, out=b"", err=b""):
            details.update(ExitCode=code, Running=False)
            process["ended"].set()
            return frames(out, err)

        def finish():
            if process.get("killed"):
                return end(137)
            code, out, err = self._run(container, argv, stream.stdin if stream.closed_write else None,
                                       details["User"], details["Env"])
            self.exec_stdin[details["ID"]] = stream.stdin if stream.closed_write else None
            return end(code, out, err)

        head = [frame(2, f"dba-pid:{pid}\n".encode())]
        if argv == ["sleep", "infinity"]:
            return head + [process["ended"], finish]
        if argv == ["cat"]:
            return head + [stream.stdin_closed, finish]
        return head + [finish]

    def _attach(self, request, params, body, name):
        import httpx2

        details = self._container(name)

        def run(stdin):
            config = details["Config"]
            code, out, err = self._run(details, config["Cmd"], stdin, config.get("User"), None)
            details["State"].update(Status="exited", Running=False, ExitCode=code)
            details["stdin"] = stdin
            return code, out, err

        return httpx2.Response(101, extensions={"network_stream": FakeStream(run)})

    # files

    def _put_archive(self, request, params, body, name):
        import httpx2

        details = self._container(name)
        if details is None:
            return self._error(404, f"No such container: {name}")
        folder = params["path"]
        if folder.startswith("/missing"):
            return self._error(404, f"Could not find the file {folder} in container {name}")
        received = bytearray()
        for chunk in request.stream:
            received.extend(chunk)
            if self.archive_gate is not None:
                self.archive_gate.wait(10)
        with tarfile.open(fileobj=io.BytesIO(bytes(received))) as archive:
            for member in archive:
                details["files"][f"{folder.rstrip('/')}/{member.name}"] = {
                    "data": archive.extractfile(member).read(), "mode": member.mode, "uid": member.uid,
                    "gid": member.gid}
        return httpx2.Response(200)

    def _get_archive(self, request, params, body, name):
        import httpx2

        details = self._container(name)
        if details is None:
            return self._error(404, f"No such container: {name}")
        found = details["files"].get(params["path"])
        if found is None:
            return self._error(404, f"Could not find the file {params['path']} in container {name}")
        return httpx2.Response(200, content=engine_lib.single_file_tar(params["path"].rsplit("/", 1)[-1],
                                                                       found["data"], found["mode"]))

    # volumes and networks

    def _create_volume(self, request, params, body):
        name = body["Name"]
        self.volumes.setdefault(name, {"Name": name, "Driver": "local", "Labels": body.get("Labels") or {},
                                       "Mountpoint": f"/var/lib/docker/volumes/{name}/_data",
                                       "CreatedAt": "2026-12-23T10:00:00Z", "Scope": "local"})
        return self._json(self.volumes[name], 201)

    def _remove_volume(self, request, params, body, name):
        import httpx2

        if name not in self.volumes:
            return self._error(404, f"get {name}: no such volume")
        if any(mount.get("Name") == name for c in self.containers.values() for mount in c["Mounts"]):
            return self._error(409, f"remove {name}: volume is in use")
        del self.volumes[name]
        self.volume_files.pop(name, None)
        return httpx2.Response(204)

    def _create_network(self, request, params, body):
        if self._network(body["Name"]):
            return self._error(409, f"network with name {body['Name']} already exists")
        network_id = self._id()
        self.networks[network_id] = {"Id": network_id, "Name": body["Name"], "Driver": "bridge",
                                     "Labels": body.get("Labels") or {}, "Created": "2026-12-23T10:00:00Z",
                                     "IPAM": {"Config": [{"Subnet": "172.20.0.0/16"}]}}
        return self._json({"Id": network_id, "Warning": ""}, 201)

    def _remove_network(self, request, params, body, name):
        import httpx2

        details = self._network(name)
        if details is None:
            return self._error(404, f"network {name} not found")
        if any(details["Name"] in c["NetworkSettings"]["Networks"] for c in self.containers.values()):
            return self._error(403, f"error while removing network: network {details['Name']} has active endpoints")
        del self.networks[details["Id"]]
        return httpx2.Response(204)


@pytest.fixture
def docker(monkeypatch):
    """The fake engine, under every engine client the code opens; the
    endpoint is found as ``unix:///fake/docker.sock``."""
    import httpx2

    fake = FakeDocker()
    monkeypatch.setattr(engine_lib, "_transport_factory", lambda endpoint: httpx2.MockTransport(fake.handle))
    # no port of the machine running the tests is held for the fake engine;
    # a test names those that are in held_ports
    from dba_plugin.dba_core.lib.container import preflight

    monkeypatch.setattr(preflight, "host_port_held", lambda port: port in fake.held_ports)
    monkeypatch.setenv("DOCKER_HOST", f"unix://{FAKE_SOCKET}")
    yield fake


@pytest.fixture
def packages(monkeypatch, tmp_path):
    """The server packages of 11.8.10 and 12.3.3 for both architectures, without the network."""
    package = tmp_path / "mariadb-11.8.10-linux.tar.gz"
    package.write_bytes(b"the server package")
    fetched = []
    monkeypatch.setattr(server_packages, "published_versions",
                        lambda platforms, latest=False: ["11.8.10", "12.3.3"])
    monkeypatch.setattr(server_packages, "package_info", lambda version, platform: {
        "version": version, "url": f"https://example.com/{version}-{platform}.tar.gz",
        "sha256": hashlib.sha256(f"{version}-{platform}".encode()).hexdigest()})

    def fetch(version, platform, log=None):
        fetched.append((version, platform))
        return str(package)

    monkeypatch.setattr(server_packages, "fetch_package", fetch)
    shell = server_packages.ShellPackage("26.12.2", "mariadb-shell-26.12.2-linux.tar.gz",
                                         "https://example.com/mariadb-shell.tar.gz", "https://example.com/SHA256SUMS")
    monkeypatch.setattr(server_packages, "shell_package", lambda platform: shell)

    def fetch_shell(found, platform, log=None):
        fetched.append(("shell", platform))
        return str(package)

    monkeypatch.setattr(server_packages, "fetch_shell_package", fetch_shell)
    return fetched
