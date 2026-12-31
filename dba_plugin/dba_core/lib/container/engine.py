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

"""The container engine: where it is, and a small client of its API
(dba_plugin/docs/topology-manager-analysis.md, section 6.1).

The engine is spoken to over the Docker Engine API, which Docker, Podman,
colima and Rancher Desktop all serve, with the shell's bundled ``httpx2`` -
no Docker SDK, which the shell does not bundle.

Where the engine is (:func:`discover`), in the order the Docker CLI looks:

1. the endpoint given - a target's ``endpoint`` setting;
2. ``DOCKER_HOST`` (with ``DOCKER_TLS_VERIFY`` and ``DOCKER_CERT_PATH``);
3. the active Docker context: ``DOCKER_CONTEXT``, else ``currentContext``
   of ``~/.docker/config.json`` (``DOCKER_CONFIG`` names another folder),
   read from the context's ``meta.json``;
4. the platform's known sockets (:data:`DEFAULT_SOCKETS`), the first that
   exists.

Endpoints are ``unix://`` sockets and ``tcp://`` addresses, the latter with
TLS. Windows named pipes (``npipe://``) are found but not offered yet: the
bundled ``httpcore2`` has no network backend for them, and one on
``pywin32`` is the seam :meth:`EngineClient._transport` leaves for it
(analysis section 13, risk 2); a ``tcp://`` endpoint works meanwhile.
``ssh://`` endpoints are out of scope.

:class:`EngineClient` covers what the backend needs, each part named in
:data:`CAPABILITIES` so that an engine offering less - Apple's
``container``, one day - can say what it lacks: ``ping``, ``info``,
``images``, ``build``, ``containers``, ``exec``, ``archive``, ``logs``,
``volumes`` and ``networks``. Every object it creates carries the labels
it was given (:attr:`EngineClient.labels`) besides its own, so that a test
run marks everything it made.
"""

# cSpell:ignore mysqlsh MariaDB httpx httpcore colima podman npipe pywin
# cSpell:ignore uds dockerfile forcerm buildargs nocache

import hashlib
import json
import os
import socket
import ssl
import sys
import time
import urllib.parse
from dataclasses import dataclass
from typing import Callable, Optional

from dba_plugin.dba_core.lib.general import DbaError, NotOffered

# The API version the client speaks, and the oldest it accepts: Docker
# 25 and Podman 5 speak 1.44; 1.41 is Docker 20.10 and Podman 4.
API_VERSION = (1, 44)
MIN_API_VERSION = (1, 41)
DEFAULT_TIMEOUT = 60.0
CONNECT_TIMEOUT = 10.0
# How long a build may take: a base image pulled and packages installed.
BUILD_TIMEOUT = 1800.0

CAP_PING = "ping"
CAP_INFO = "info"
CAP_IMAGES = "images"
CAP_BUILD = "build"
CAP_CONTAINERS = "containers"
CAP_EXEC = "exec"
CAP_ARCHIVE = "archive"
CAP_LOGS = "logs"
CAP_VOLUMES = "volumes"
CAP_NETWORKS = "networks"
CAPABILITIES = frozenset({CAP_PING, CAP_INFO, CAP_IMAGES, CAP_BUILD, CAP_CONTAINERS, CAP_EXEC, CAP_ARCHIVE,
                          CAP_LOGS, CAP_VOLUMES, CAP_NETWORKS})

SCHEME_UNIX = "unix"
SCHEME_TCP = "tcp"
SCHEME_NPIPE = "npipe"
SCHEMES = (SCHEME_UNIX, SCHEME_TCP, SCHEME_NPIPE)

SOURCE_SETTING = "setting"
SOURCE_DOCKER_HOST = "DOCKER_HOST"
SOURCE_CONTEXT = "context"
SOURCE_DEFAULT = "default"

# The sockets tried last, per platform, in order (analysis section 6.1).
# ``~`` is the user's home and ``$XDG_RUNTIME_DIR`` the variable; an entry
# whose variable is not set is skipped.
DEFAULT_SOCKETS = {
    "linux": ("unix:///var/run/docker.sock", "unix://$XDG_RUNTIME_DIR/docker.sock",
              "unix://$XDG_RUNTIME_DIR/podman/podman.sock"),
    "darwin": ("unix://~/.docker/run/docker.sock", "unix://~/.colima/default/docker.sock",
               "unix://~/.rd/docker.sock",
               "unix://~/.local/share/containers/podman/machine/podman.sock",
               "unix://~/.local/share/containers/podman/machine/podman-machine-default/podman.sock",
               "unix:///var/run/docker.sock"),
    "win32": ("npipe:////./pipe/docker_engine", "npipe:////./pipe/podman-machine-default"),
}

# What starting an engine takes, for the message of one that does not answer.
START_HINT = ("Start the container engine (Docker Desktop, `colima start`, `podman machine start`, Rancher "
              "Desktop), or name its endpoint in the target's `endpoint` setting, such as "
              "`unix:///path/to/docker.sock` or `tcp://host:2376`.")

# Replaced by the tests: makes the transport of an endpoint, so that no
# request leaves the process.
_transport_factory: Optional[Callable] = None


class EngineError(DbaError):
    """A request the container engine refused, or that failed.

    Attributes:
        status (int): The HTTP status, or None when there was no answer.
    """

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class EngineUnreachable(EngineError):
    """The container engine does not answer at its endpoint."""


class EngineTimeout(EngineError):
    """A request - a command run in a container - did not finish in time."""


@dataclass(frozen=True)
class Tls:
    """How a ``tcp://`` endpoint is reached over TLS: the certificate
    authority to check the engine with (None: the system's), whether to
    check it at all, and the client's certificate and key."""

    verify: bool = True
    ca: Optional[str] = None
    cert: Optional[str] = None
    key: Optional[str] = None


@dataclass(frozen=True)
class Endpoint:
    """Where a container engine is, and how it was found.

    ``url`` is ``unix:///path``, ``tcp://host:port`` or
    ``npipe:////./pipe/name``; ``source`` one of ``setting``,
    ``DOCKER_HOST``, ``context`` and ``default``; ``context`` the Docker
    context it came from; ``tls`` set for a ``tcp://`` endpoint reached over
    TLS.
    """

    url: str
    source: str
    context: Optional[str] = None
    tls: Optional[Tls] = None

    @property
    def scheme(self) -> str:
        return self.url.split("://", 1)[0]

    @property
    def path(self) -> str:
        """A socket's or pipe's path."""
        return self.url.split("://", 1)[1]

    def describe(self) -> str:
        """The endpoint as a message names it, with where it was found."""
        where = {SOURCE_SETTING: "the target's endpoint setting", SOURCE_DOCKER_HOST: "DOCKER_HOST",
                 SOURCE_CONTEXT: f"the Docker context `{self.context}`",
                 SOURCE_DEFAULT: "a default location"}.get(self.source, self.source)
        return f"{self.url} (from {where})"


def parse_endpoint(url, source: str = SOURCE_SETTING, context: Optional[str] = None,
                   tls: Optional[Tls] = None) -> Endpoint:
    """An endpoint as given, checked; a bare absolute path is a Unix socket.

    Args:
        url (str): ``unix:///path``, ``tcp://host:port``, ``npipe:////./pipe/name``
            or a socket's absolute path.
        source (str): Where it was found.
        context (str): The Docker context it came from.
        tls (Tls): For a ``tcp://`` endpoint: how it is reached over TLS.

    Raises:
        DbaError: It is no endpoint.
        NotOffered: An ``ssh://`` endpoint.
    """
    if not isinstance(url, str) or not url.strip():
        raise DbaError("A container engine's endpoint is a URL such as `unix:///var/run/docker.sock` or "
                       "`tcp://host:2376`.")
    url = url.strip()
    if url.startswith("/"):
        url = f"{SCHEME_UNIX}://{url}"
    scheme, separator, rest = url.partition("://")
    if scheme == "ssh":
        raise NotOffered(f"The endpoint {url} is reached over SSH, which is not available: forward the engine's "
                         "socket and name it, or use a `tcp://` endpoint.")
    if not separator or scheme not in SCHEMES or not rest:
        raise DbaError(f"`{url}` is no container engine endpoint: it is `unix://<socket path>`, "
                       "`tcp://<host>:<port>` or `npipe://<pipe>`.")
    if scheme == SCHEME_UNIX and not rest.startswith("/"):
        raise DbaError(f"The socket of `{url}` must be an absolute path.")
    if scheme == SCHEME_TCP:
        host, _, port = rest.rstrip("/").rpartition(":")
        if not host or not port.isdigit():
            raise DbaError(f"`{url}` names no port: a `tcp://` endpoint is `tcp://<host>:<port>`.")
        rest = f"{host}:{port}"
    return Endpoint(f"{scheme}://{rest}", source, context, tls if scheme == SCHEME_TCP else None)


def _platform(platform: Optional[str] = None) -> str:
    platform = platform or sys.platform
    return "linux" if platform.startswith("linux") else platform


def _expand(candidate: str, environ: dict, home: str) -> Optional[str]:
    """A default socket with the user's home and runtime folder filled in;
    None where its variable is not set."""
    if "$XDG_RUNTIME_DIR" in candidate:
        runtime = environ.get("XDG_RUNTIME_DIR")
        if not runtime:
            return None
        candidate = candidate.replace("$XDG_RUNTIME_DIR", runtime)
    return candidate.replace("://~/", f"://{home.rstrip('/')}/")


def _docker_config_dir(environ: dict, home: str) -> str:
    return environ.get("DOCKER_CONFIG") or os.path.join(home, ".docker")


def _tls_from_folder(folder: str, verify: bool) -> Tls:
    """TLS material as the Docker CLI keeps it: ``ca.pem``, ``cert.pem`` and
    ``key.pem`` in one folder, each where it exists."""

    def found(name):
        path = os.path.join(folder, name)
        return path if os.path.isfile(path) else None

    return Tls(verify=verify, ca=found("ca.pem"), cert=found("cert.pem"), key=found("key.pem"))


def _from_docker_host(environ: dict, home: str) -> Optional[Endpoint]:
    host = environ.get("DOCKER_HOST")
    if not host:
        return None
    tls = None
    verify = environ.get("DOCKER_TLS_VERIFY", "") not in ("", "0")
    if verify or environ.get("DOCKER_TLS"):
        tls = _tls_from_folder(environ.get("DOCKER_CERT_PATH") or _docker_config_dir(environ, home), verify)
    return parse_endpoint(host, SOURCE_DOCKER_HOST, tls=tls)


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as json_file:
            return json.load(json_file)
    except (OSError, ValueError):
        return None


def _from_context(environ: dict, home: str) -> Optional[Endpoint]:
    """The endpoint of the active Docker context, None for ``default`` or none."""
    folder = _docker_config_dir(environ, home)
    name = environ.get("DOCKER_CONTEXT")
    if not name:
        config = _read_json(os.path.join(folder, "config.json"))
        name = config.get("currentContext") if isinstance(config, dict) else None
    if not name or name == "default":
        return None
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()
    meta = _read_json(os.path.join(folder, "contexts", "meta", digest, "meta.json"))
    docker = (((meta or {}).get("Endpoints") or {}).get("docker") or {}) if isinstance(meta, dict) else {}
    host = docker.get("Host")
    if not host:
        raise DbaError(f"The active Docker context `{name}` names no engine: its meta.json under "
                       f"{os.path.join(folder, 'contexts', 'meta')} is missing or has no `Endpoints.docker.Host`. "
                       "Choose another with `docker context use`, or name the endpoint in the target.")
    tls_folder = os.path.join(folder, "contexts", "tls", digest, "docker")
    tls = None
    if host.startswith(f"{SCHEME_TCP}://") and (os.path.isdir(tls_folder) or docker.get("SkipTLSVerify")):
        tls = _tls_from_folder(tls_folder, not docker.get("SkipTLSVerify"))
    return parse_endpoint(host, SOURCE_CONTEXT, context=name, tls=tls)


def default_endpoints(platform: Optional[str] = None, environ: Optional[dict] = None,
                      home: Optional[str] = None) -> list:
    """The endpoints tried last on a platform, in order.

    Args:
        platform (str): ``sys.platform``'s value; this machine's if None.
        environ (dict): The environment; this process's if None.
        home (str): The user's home folder; this user's if None.
    """
    environ = os.environ if environ is None else environ
    home = home or os.path.expanduser("~")
    candidates = (_expand(c, environ, home) for c in DEFAULT_SOCKETS.get(_platform(platform), ()))
    return [parse_endpoint(c, SOURCE_DEFAULT) for c in candidates if c]


def discover(explicit=None, *, environ: Optional[dict] = None, home: Optional[str] = None,
             platform: Optional[str] = None, exists: Callable = os.path.exists) -> Endpoint:
    """The container engine's endpoint, found as the Docker CLI finds it.

    Args:
        explicit (str): The endpoint given, such as a target's ``endpoint``.
        environ (dict): The environment; this process's if None.
        home (str): The user's home folder; this user's if None.
        platform (str): ``sys.platform``'s value; this machine's if None.
        exists: Tells whether a default socket or pipe is there.

    Raises:
        DbaError: No engine is found, or the one named is no endpoint.
        NotOffered: The one named is reached over SSH.
    """
    if explicit not in (None, ""):
        return parse_endpoint(explicit, SOURCE_SETTING)
    environ = os.environ if environ is None else environ
    home = home or os.path.expanduser("~")
    found = _from_docker_host(environ, home) or _from_context(environ, home)
    if found is not None:
        return found
    defaults = default_endpoints(platform, environ, home)
    for endpoint in defaults:
        path = endpoint.path
        if endpoint.scheme == SCHEME_NPIPE:
            path = path.replace("/", "\\")
        if exists(path):
            return endpoint
    tried = ", ".join(endpoint.url for endpoint in defaults) or "none on this platform"
    raise EngineUnreachable(f"No container engine was found: DOCKER_HOST is not set, no Docker context is "
                            f"active, and none of the default sockets exists ({tried}). {START_HINT}")


def _version_text(version: tuple) -> str:
    return f"{version[0]}.{version[1]}"


def parse_api_version(text) -> Optional[tuple]:
    """``"1.44"`` as ``(1, 44)``; None where it is no such version."""
    try:
        major, minor = str(text).strip().split(".")[:2]
        return int(major), int(minor)
    except (ValueError, AttributeError):
        return None


def label_filter(labels: Optional[dict]) -> Optional[str]:
    """A ``filters`` query parameter selecting objects by labels: a value of
    None matches any value of the key."""
    if not labels:
        return None
    return json.dumps({"label": [key if value is None else f"{key}={value}" for key, value in sorted(labels.items())]})


def demultiplex(data: bytes) -> tuple:
    """The stdout and stderr of an engine's multiplexed stream: frames of an
    8-byte header (stream, three zero bytes, big-endian size) and the bytes."""
    out, err = bytearray(), bytearray()
    position = 0
    while position + 8 <= len(data):
        stream = data[position]
        size = int.from_bytes(data[position + 4:position + 8], "big")
        chunk = data[position + 8:position + 8 + size]
        (err if stream == 2 else out).extend(chunk)
        position += 8 + size
    return bytes(out), bytes(err)


class _Frames:
    """Reads a multiplexed stream as it arrives, into stdout and stderr."""

    def __init__(self):
        self.pending = bytearray()
        self.out = bytearray()
        self.err = bytearray()

    def feed(self, data: bytes) -> list:
        """Takes what arrived; returns the pieces it completed, as
        ``("stdout" or "stderr", bytes)``."""
        self.pending.extend(data)
        pieces = []
        while len(self.pending) >= 8:
            size = int.from_bytes(self.pending[4:8], "big")
            if len(self.pending) < 8 + size:
                break
            stream = self.pending[0]
            chunk = bytes(self.pending[8:8 + size])
            (self.err if stream == 2 else self.out).extend(chunk)
            pieces.append(("stderr" if stream == 2 else "stdout", chunk))
            del self.pending[:8 + size]
        return pieces


def json_lines(chunks) -> list:
    """The JSON objects of a streamed answer - a build's or a pull's - which
    an engine sends one after the other, not always one per line."""
    decoder = json.JSONDecoder()
    text = "".join(chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else chunk for chunk in chunks)
    objects, position = [], 0
    while True:
        while position < len(text) and text[position].isspace():
            position += 1
        if position >= len(text):
            return objects
        try:
            obj, position = decoder.raw_decode(text, position)
        except ValueError:
            return objects
        objects.append(obj)


def _ssl_context(tls: Tls) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=tls.ca)
    if not tls.verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    if tls.cert and tls.key:
        context.load_cert_chain(tls.cert, tls.key)
    return context


class EngineClient:
    """A client of one container engine's API.

    It keeps no state of a request, so threads may share it. The API
    version is agreed on at the first request: the client's, or the
    engine's where that is older, down to :data:`MIN_API_VERSION`.

    Args:
        endpoint (Endpoint): Where the engine is.
        labels (dict): Labels put on every container, volume, network and
            image this client creates, besides their own.
        timeout (float): Seconds an ordinary request may take.
    """

    capabilities = CAPABILITIES

    def __init__(self, endpoint: Endpoint, labels: Optional[dict] = None, timeout: float = DEFAULT_TIMEOUT):
        self.endpoint = endpoint
        self.labels = dict(labels or {})
        self.timeout = timeout
        self._client = None
        self._api = None

    # --- The connection -------------------------------------------------------------

    def _transport(self):
        """The transport that reaches the endpoint.

        Raises:
            NotOffered: A named pipe: the seam for a ``pywin32`` network
                backend, not built yet.
        """
        import httpx2

        if _transport_factory is not None:
            return _transport_factory(self.endpoint)
        if self.endpoint.scheme == SCHEME_NPIPE:
            raise NotOffered(f"The container engine at {self.endpoint.url} is reached over a Windows named pipe, "
                             "which this version does not offer yet. Expose the engine on a `tcp://` endpoint "
                             "(Docker Desktop: Settings > General > Expose daemon on tcp://localhost:2375) and "
                             "name it in the target's `endpoint` setting.")
        if self.endpoint.scheme == SCHEME_UNIX:
            return httpx2.HTTPTransport(uds=self.endpoint.path)
        if self.endpoint.tls is not None:
            return httpx2.HTTPTransport(verify=_ssl_context(self.endpoint.tls))
        return httpx2.HTTPTransport()

    def _base_url(self) -> str:
        if self.endpoint.scheme == SCHEME_TCP:
            return f"{'https' if self.endpoint.tls is not None else 'http'}://{self.endpoint.path}"
        return "http://docker"

    @property
    def client(self):
        """The HTTP client, made at first use."""
        if self._client is None:
            import httpx2

            self._client = httpx2.Client(
                transport=self._transport(), base_url=self._base_url(),
                timeout=httpx2.Timeout(self.timeout, connect=CONNECT_TIMEOUT))
        return self._client

    def close(self) -> None:
        """Closes the client's connections."""
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def _unreachable(self, error) -> EngineUnreachable:
        return EngineUnreachable(f"The container engine at {self.endpoint.describe()} cannot be reached: "
                                 f"{error}. {START_HINT}")

    def _send(self, method: str, path: str, *, params=None, json_body=None, content=None, headers=None,
              timeout=None, stream: bool = False, versioned: bool = True):
        """Sends a request; returns the response, or with ``stream`` the
        open response, which the caller closes.

        Raises:
            EngineUnreachable: The engine does not answer.
            EngineTimeout: It did not answer in time.
        """
        import httpx2

        url = f"{self._prefix() if versioned else ''}{path}"
        params = {key: value for key, value in (params or {}).items() if value is not None}
        options = {"params": params or None, "headers": headers}
        if json_body is not None:
            options["json"] = json_body
        if content is not None:
            options["content"] = content
        if timeout is not None:
            options["timeout"] = httpx2.Timeout(timeout, connect=CONNECT_TIMEOUT)
        try:
            return self.client.send(self.client.build_request(method, url, **options), stream=stream)
        except httpx2.TimeoutException as e:
            if isinstance(e, httpx2.ConnectTimeout):
                raise self._unreachable("the connection timed out") from e
            raise EngineTimeout(f"The container engine did not answer {method} {path} in time.") from e
        except httpx2.TransportError as e:
            raise self._unreachable(e) from e

    def _prefix(self) -> str:
        if self._api is None:
            self._api = self.negotiate()
        return f"/v{_version_text(self._api)}"

    def negotiate(self) -> tuple:
        """The API version to speak: the client's, or the engine's where that
        is older.

        Raises:
            EngineError: The engine's is older than :data:`MIN_API_VERSION`.
        """
        engine = parse_api_version(self.ping().get("api_version"))
        if engine is None:
            return API_VERSION
        if engine < MIN_API_VERSION:
            raise EngineError(f"The container engine at {self.endpoint.url} speaks API {_version_text(engine)}, "
                              f"older than {_version_text(MIN_API_VERSION)}, the oldest this version supports. "
                              "Update it (Docker 20.10 or later, Podman 4 or later).")
        return min(engine, API_VERSION)

    @staticmethod
    def _message(response) -> str:
        try:
            body = response.json()
        except ValueError:
            body = None
        message = body.get("message") if isinstance(body, dict) else None
        return message or (response.text or "").strip()[:500] or response.reason_phrase

    def _check(self, response, method: str, path: str, allowed=()):
        """The response, or the engine's refusal of it raised; a status in
        ``allowed`` is no refusal."""
        if response.is_success or response.status_code in allowed:
            return response
        raise EngineError(f"The container engine refused {method} {path} with HTTP {response.status_code}: "
                          f"{self._message(response)}", response.status_code)

    def request(self, method: str, path: str, *, params=None, json_body=None, content=None, headers=None,
                timeout=None, allowed=()):
        """Sends a request and returns its JSON answer: None for an empty
        one, or for a status in ``allowed``.

        Args:
            method (str): The HTTP method.
            path (str): The path, below the API version.
            params (dict): The query parameters; None values are left out.
            json_body: The body, sent as JSON.
            content: The body, as bytes or an iterator of them.
            headers (dict): More headers.
            timeout (float): Seconds it may take, in place of the client's.
            allowed (tuple): Statuses answered with None, not raised: 404
                for "is there such an object".

        Raises:
            EngineError: The engine refused it.
            EngineUnreachable: The engine does not answer.
            EngineTimeout: It did not answer in time.
        """
        response = self._send(method, path, params=params, json_body=json_body, content=content, headers=headers,
                              timeout=timeout)
        self._check(response, method, path, allowed)
        if response.status_code in allowed and not response.is_success:
            return None
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return response.content

    # --- The engine -------------------------------------------------------------------

    def ping(self) -> dict:
        """Whether the engine answers: ``api_version`` and ``os_type`` as its
        ``/_ping`` headers say them.

        Raises:
            EngineUnreachable: It does not answer.
            EngineError: It answers with an error.
        """
        response = self._send("GET", "/_ping", versioned=False)
        self._check(response, "GET", "/_ping")
        return {"api_version": response.headers.get("api-version"), "os_type": response.headers.get("ostype")}

    def version(self) -> dict:
        """The engine's ``/version``: its version, API version, OS and architecture."""
        return self.request("GET", "/version")

    def info(self) -> dict:
        """The engine's ``/info``: OS type, architecture, memory, CPUs."""
        return self.request("GET", "/info")

    # --- Images ------------------------------------------------------------------------

    def image(self, name: str) -> Optional[dict]:
        """An image's details, by name or id; None where the engine has none."""
        return self.request("GET", f"/images/{urllib.parse.quote(name, safe='')}/json", allowed=(404,))

    def images(self, labels: Optional[dict] = None) -> list:
        """The images, those carrying the labels where given."""
        return self.request("GET", "/images/json", params={"filters": label_filter(labels)}) or []

    def pull(self, name: str, on_line: Optional[Callable] = None) -> None:
        """Pulls an image.

        Args:
            name (str): The image, ``repository[:tag]``.
            on_line: Called with each status line of the pull.

        Raises:
            EngineError: The pull failed.
        """
        repository, _, tag = name.rpartition(":") if ":" in name.rsplit("/", 1)[-1] else (name, "", "latest")
        self._streamed("POST", "/images/create", {"fromImage": repository, "tag": tag}, None, None,
                       f"Pulling the image {name}", on_line, BUILD_TIMEOUT)

    def build(self, context, tag: str, *, labels: Optional[dict] = None, on_line: Optional[Callable] = None,
              timeout: float = BUILD_TIMEOUT) -> Optional[str]:
        """Builds an image from a build context - a tar archive holding a
        ``Dockerfile`` - with the classic builder, which needs no session.

        Args:
            context: The archive, as bytes or an iterator of bytes.
            tag (str): The image's name, ``repository:tag``.
            labels (dict): Labels of the image, besides the client's.
            on_line: Called with each line of the build's output.
            timeout (float): Seconds the build may take.

        Returns:
            The image's id, where the engine says it.

        Raises:
            EngineError: The build failed; the message holds the engine's
                reason.
        """
        params = {"t": tag, "rm": "1", "forcerm": "1", "version": "1",
                  "labels": json.dumps({**(labels or {}), **self.labels})}
        found = self._streamed("POST", "/build", params, context, {"Content-Type": "application/x-tar"},
                               f"Building the image {tag}", on_line, timeout)
        return next((obj["aux"]["ID"] for obj in found if isinstance(obj.get("aux"), dict)
                     and obj["aux"].get("ID")), None)

    def _streamed(self, method, path, params, content, headers, what, on_line, timeout) -> list:
        """Sends a request answered with a stream of JSON objects, passing
        their lines on, and raises the error one of them reports."""
        response = self._send(method, path, params=params, content=content, headers=headers, timeout=timeout,
                              stream=True)
        try:
            if not response.is_success:
                response.read()
                self._check(response, method, path)
            objects, pending = [], b""
            for chunk in response.iter_bytes():
                pending += chunk
                if b"\n" not in pending:
                    continue
                complete, _, pending = pending.rpartition(b"\n")
                objects += self._report(json_lines([complete]), what, on_line)
            objects += self._report(json_lines([pending]), what, on_line)
            return objects
        finally:
            response.close()

    @staticmethod
    def _report(objects: list, what: str, on_line) -> list:
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            if obj.get("error") or obj.get("errorDetail"):
                detail = obj.get("error") or (obj.get("errorDetail") or {}).get("message")
                raise EngineError(f"{what} failed: {str(detail).strip()}")
            line = obj.get("stream") or obj.get("status")
            if line and on_line is not None and str(line).strip():
                on_line(str(line).strip())
        return objects

    def remove_image(self, name: str, force: bool = False) -> None:
        """Removes an image; one that is gone already is no error.

        Args:
            name (str): The image, by name or id.
            force (bool): Also when containers use it.
        """
        self.request("DELETE", f"/images/{urllib.parse.quote(name, safe='')}",
                     params={"force": "1" if force else None}, allowed=(404,))

    # --- Containers --------------------------------------------------------------------

    def containers(self, labels: Optional[dict] = None, all_states: bool = True) -> list:
        """The containers - running or not, with ``all_states`` - those
        carrying the labels where given, as the engine lists them."""
        return self.request("GET", "/containers/json",
                            params={"all": "1" if all_states else None, "filters": label_filter(labels)}) or []

    def container(self, name: str) -> Optional[dict]:
        """A container's details, by name or id; None where there is none."""
        return self.request("GET", f"/containers/{urllib.parse.quote(name, safe='')}/json", allowed=(404,))

    def create_container(self, name: str, body: dict) -> str:
        """Creates a container, labeled with the client's labels too.

        Args:
            name (str): Its name.
            body (dict): The engine's create body: ``Image``, ``Cmd``,
                ``Labels``, ``HostConfig`` and so on.

        Returns:
            Its id.

        Raises:
            EngineError: The engine refused it - the name is taken (409),
                the image is missing (404).
        """
        body = {**body, "Labels": {**(body.get("Labels") or {}), **self.labels}}
        return self.request("POST", "/containers/create", params={"name": name}, json_body=body)["Id"]

    def _container_action(self, name: str, action: str, params=None, allowed=(), timeout=None) -> None:
        self.request("POST", f"/containers/{urllib.parse.quote(name, safe='')}/{action}", params=params,
                     allowed=allowed, timeout=timeout)

    def start(self, name: str) -> None:
        """Starts a container; one running already is no error."""
        self._container_action(name, "start", allowed=(304,))

    def stop(self, name: str, seconds: int = 30) -> None:
        """Stops a container, killing it after ``seconds``; one stopped already is no error."""
        self._container_action(name, "stop", {"t": str(seconds)}, (304,), timeout=seconds + self.timeout)

    def restart(self, name: str, seconds: int = 30) -> None:
        """Restarts a container, killing it after ``seconds`` if it does not stop."""
        self._container_action(name, "restart", {"t": str(seconds)}, timeout=seconds + self.timeout)

    def kill(self, name: str) -> None:
        """Kills a container; one not running is no error."""
        self._container_action(name, "kill", allowed=(409,))

    def wait(self, name: str, timeout: Optional[float] = None) -> int:
        """Waits until a container stops; returns its exit code."""
        answer = self.request("POST", f"/containers/{urllib.parse.quote(name, safe='')}/wait",
                              params={"condition": "not-running"}, timeout=timeout)
        return int((answer or {}).get("StatusCode", -1))

    def remove_container(self, name: str, force: bool = True) -> None:
        """Removes a container - running or not, with ``force`` - leaving its
        named volumes; the unnamed ones its image asks for go with it. One
        that is gone already is no error, and one the engine is removing by
        itself (``AutoRemove``) is waited for."""
        try:
            self.request("DELETE", f"/containers/{urllib.parse.quote(name, safe='')}",
                         params={"force": "1" if force else None, "v": "1"}, allowed=(404,))
        except EngineError as e:
            if e.status != 409 or "already in progress" not in str(e):
                raise
            deadline = time.monotonic() + self.timeout
            while self.container(name) is not None:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)

    def logs(self, name: str, lines: int = 200) -> tuple:
        """The last lines a container wrote: its stdout and its stderr."""
        response = self._send("GET", f"/containers/{urllib.parse.quote(name, safe='')}/logs",
                              params={"stdout": "1", "stderr": "1", "tail": str(lines)})
        self._check(response, "GET", f"/containers/{name}/logs")
        if response.headers.get("content-type", "").startswith("application/vnd.docker.raw-stream"):
            return response.content, b""
        return demultiplex(response.content)

    # --- Commands in containers --------------------------------------------------------

    def exec(self, name: str, argv: list, *, stdin: Optional[bytes] = None, env: Optional[dict] = None,
             user: Optional[str] = None, timeout: Optional[float] = None) -> tuple:
        """Runs a command in a running container, never through a shell.

        Args:
            name (str): The container.
            argv (list): The program and its arguments.
            stdin (bytes): What the command reads; nothing where None.
            env (dict): Variables to set.
            user (str): Whom to run it as; the container's user if None.
            timeout (float): Seconds it may take.

        Returns:
            tuple: Its exit code, stdout and stderr.

        Raises:
            EngineError: The container does not run (409) or is gone (404).
            EngineTimeout: It did not finish in time; it may still run.
        """
        if stdin is not None and not self._half_closes():
            # TLS has no half-close: the command reads a file put beside it instead
            path = _stdin_path()
            self.put_archive(name, "/tmp", single_file_tar(os.path.basename(path), stdin, 0o600))
            argv, stdin = _reading_file(path, argv), None
        body = {"Cmd": list(argv), "AttachStdin": stdin is not None, "AttachStdout": True, "AttachStderr": True,
                "Tty": False, "Env": [f"{key}={value}" for key, value in (env or {}).items()] or None}
        if user is not None:
            body["User"] = user
        exec_id = self.request("POST", f"/containers/{urllib.parse.quote(name, safe='')}/exec",
                               json_body={key: value for key, value in body.items() if value is not None})["Id"]
        out, err = self._attached("POST", f"/exec/{exec_id}/start", None, {"Detach": False, "Tty": False},
                                  stdin, timeout)
        return self._exit_code(exec_id), out, err

    def start_exec(self, name: str, argv: list, *, env: Optional[dict] = None,
                   user: Optional[str] = None) -> "ExecSession":
        """Starts a command in a running container and hands back its
        connection, for output read as it comes and input written as it is
        known; never through a shell.

        Raises:
            EngineError: The container does not run (409) or is gone (404).
        """
        body = {"Cmd": list(argv), "AttachStdin": True, "AttachStdout": True, "AttachStderr": True,
                "Tty": False, "Env": [f"{key}={value}" for key, value in (env or {}).items()] or None}
        if user is not None:
            body["User"] = user
        exec_id = self.request("POST", f"/containers/{urllib.parse.quote(name, safe='')}/exec",
                               json_body={key: value for key, value in body.items() if value is not None})["Id"]
        path = f"/exec/{exec_id}/start"
        response = self._send("POST", path, json_body={"Detach": False, "Tty": False},
                              headers={"Connection": "Upgrade", "Upgrade": "tcp"}, stream=True)
        stream = response.extensions.get("network_stream") if response.status_code == 101 else None
        if stream is None:
            try:
                response.read()
                self._check(response, "POST", path)
            finally:
                response.close()
            raise EngineError("The container engine did not hand over the connection of the command.")
        return ExecSession(self, exec_id, response, stream)

    def _exit_code(self, exec_id: str) -> int:
        """An exec's exit code, once the engine noticed its end."""
        for _ in range(50):
            details = self.request("GET", f"/exec/{exec_id}/json")
            if not details.get("Running") and details.get("ExitCode") is not None:
                return int(details["ExitCode"])
            time.sleep(0.05)
        raise EngineError(f"The container engine did not report the end of the command {exec_id}.")

    def run_once(self, name: str, body: dict, *, stdin: Optional[bytes] = None,
                 timeout: Optional[float] = None, files=()) -> tuple:
        """Runs a one-off container to its end and removes it.

        Args:
            name (str): The container's name.
            body (dict): The engine's create body; ``Cmd`` is the command.
            stdin (bytes): What the command reads; nothing where None.
            timeout (float): Seconds it may take.
            files: ``(folder, tar archive)`` pairs unpacked into the
                container before it starts.

        Returns:
            tuple: Its exit code, stdout and stderr.

        Raises:
            EngineError: It could not be created or started.
            EngineTimeout: It did not end in time; it is removed all the same.
        """
        if stdin is not None and not self._half_closes():
            path = _stdin_path()
            body = {**body, "Cmd": _reading_file(path, body["Cmd"])}
        attach_stdin = stdin is not None and self._half_closes()
        body = {**body, "AttachStdin": attach_stdin, "OpenStdin": attach_stdin, "StdinOnce": attach_stdin,
                "AttachStdout": True, "AttachStderr": True, "Tty": False}
        container = self.create_container(name, body)
        try:
            for folder, archive in files:
                self.put_archive(container, folder, archive)
            if stdin is not None and not attach_stdin:
                self.put_archive(container, "/tmp", single_file_tar(os.path.basename(path), stdin, 0o600))
            params = {"stream": "1", "stdout": "1", "stderr": "1", "stdin": "1" if attach_stdin else None}
            out, err = self._attached("POST", f"/containers/{container}/attach", params, None,
                                      stdin if attach_stdin else None, timeout, start=container)
            return self.wait(container, timeout=timeout), out, err
        finally:
            self.remove_container(container)

    def _half_closes(self) -> bool:
        """Whether the connection can say "no more input" and still read:
        a plain socket can, TLS cannot."""
        return not (self.endpoint.scheme == SCHEME_TCP and self.endpoint.tls is not None)

    def _attached(self, method, path, params, body, stdin, timeout, start=None) -> tuple:
        """Sends a request that takes the connection over - an exec's start,
        a container's attach - writes ``stdin`` to it, says that is all, and
        reads the command's output until it ends.

        ``start`` names a container to start once attached.
        """
        import httpcore2
        import httpx2

        deadline = None if timeout is None else time.monotonic() + timeout
        headers = {"Connection": "Upgrade", "Upgrade": "tcp"}
        response = self._send(method, path, params=params, json_body=body, headers=headers, stream=True,
                              timeout=timeout)
        frames = _Frames()
        try:
            if response.status_code not in (101, 200):
                response.read()
                self._check(response, method, path)
            stream = response.extensions.get("network_stream") if response.status_code == 101 else None
            if start is not None:
                self.start(start)
            if stream is None:
                if stdin:
                    raise EngineError("The container engine did not hand over the connection, so the command "
                                      "cannot be given its input.")
                for chunk in response.iter_raw():
                    frames.feed(chunk)
                return bytes(frames.out), bytes(frames.err)
            if stdin:
                stream.write(stdin)
            if stdin is not None:
                raw = stream.get_extra_info("socket")
                if raw is not None:
                    raw.shutdown(socket.SHUT_WR)
            while True:
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    raise EngineTimeout(f"The command did not end within {timeout:g} seconds.")
                try:
                    data = stream.read(65536, timeout=left)
                except (httpcore2.ReadTimeout, httpx2.ReadTimeout, socket.timeout) as e:
                    raise EngineTimeout(f"The command did not end within {timeout:g} seconds.") from e
                except (httpcore2.ReadError, OSError):
                    data = b""
                if not data:
                    break
                frames.feed(data)
            return bytes(frames.out), bytes(frames.err)
        finally:
            response.close()

    # --- Files in containers -----------------------------------------------------------

    def put_archive(self, name: str, folder: str, archive, size: Optional[int] = None,
                    timeout: Optional[float] = None) -> None:
        """Unpacks a tar archive into a folder of a container, running or not.

        Args:
            name (str): The container.
            folder (str): Where it is unpacked.
            archive: The archive, as bytes or, streamed, an iterator of them.
            size (int): The bytes of a streamed archive.
            timeout (float): Seconds between two pieces it may take, in
                place of the client's.

        Raises:
            EngineError: The folder or the container is missing (404).
        """
        headers = {"Content-Type": "application/x-tar"}
        if size is not None:
            headers["Content-Length"] = str(size)
        self.request("PUT", f"/containers/{urllib.parse.quote(name, safe='')}/archive", params={"path": folder},
                     content=archive, headers=headers, timeout=timeout)

    def get_archive(self, name: str, path: str) -> Optional[bytes]:
        """A file or folder of a container as a tar archive; None where it is not there."""
        response = self._send("GET", f"/containers/{urllib.parse.quote(name, safe='')}/archive",
                              params={"path": path})
        self._check(response, "GET", f"/containers/{name}/archive", allowed=(404,))
        return None if response.status_code == 404 else response.content

    # --- Volumes and networks ----------------------------------------------------------

    def volumes(self, labels: Optional[dict] = None) -> list:
        """The volumes, those carrying the labels where given."""
        answer = self.request("GET", "/volumes", params={"filters": label_filter(labels)}) or {}
        return answer.get("Volumes") or []

    def volume(self, name: str) -> Optional[dict]:
        """A volume's details; None where there is none."""
        return self.request("GET", f"/volumes/{urllib.parse.quote(name, safe='')}", allowed=(404,))

    def create_volume(self, name: str, labels: Optional[dict] = None) -> dict:
        """Creates a named local volume, labeled with the client's labels too."""
        return self.request("POST", "/volumes/create",
                            json_body={"Name": name, "Driver": "local", "Labels": {**(labels or {}), **self.labels}})

    def remove_volume(self, name: str) -> None:
        """Removes a volume; one that is gone already is no error.

        Raises:
            EngineError: A container still uses it (409).
        """
        self.request("DELETE", f"/volumes/{urllib.parse.quote(name, safe='')}", allowed=(404,))

    def networks(self, labels: Optional[dict] = None) -> list:
        """The networks, those carrying the labels where given."""
        return self.request("GET", "/networks", params={"filters": label_filter(labels)}) or []

    def network(self, name: str) -> Optional[dict]:
        """A network's details; None where there is none."""
        return self.request("GET", f"/networks/{urllib.parse.quote(name, safe='')}", allowed=(404,))

    def create_network(self, name: str, labels: Optional[dict] = None) -> str:
        """Creates a bridge network, labeled with the client's labels too; returns its id."""
        answer = self.request("POST", "/networks/create", json_body={
            "Name": name, "Driver": "bridge", "Attachable": True, "CheckDuplicate": True,
            "Labels": {**(labels or {}), **self.labels}})
        return answer["Id"]

    def remove_network(self, name: str) -> None:
        """Removes a network; one that is gone already is no error.

        Raises:
            EngineError: A container is still attached (403 or 409).
        """
        self.request("DELETE", f"/networks/{urllib.parse.quote(name, safe='')}", allowed=(404,))


def single_file_tar(name: str, data: bytes, mode: int = 0o600, uid: int = 0, gid: int = 0) -> bytes:
    """A tar archive of one file, as :meth:`EngineClient.put_archive` takes it.

    Args:
        name (str): The file's name, without a folder.
        data (bytes): Its content.
        mode (int): Its permissions.
        uid (int): Its owner's number.
        gid (int): Its group's number.
    """
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo(name)
        info.size, info.mode, info.uid, info.gid, info.mtime = len(data), mode, uid, gid, int(time.time())
        archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class ExecSession:
    """A command started with :meth:`EngineClient.start_exec`, its
    connection held open. Not for two threads at once."""

    def __init__(self, client: EngineClient, exec_id: str, response, stream):
        self.client = client
        self.exec_id = exec_id
        self._response = response
        self._stream = stream
        self._frames = _Frames()
        self.ended = False

    def write(self, data: bytes) -> None:
        """Sends bytes to the command's input."""
        try:
            self._stream.write(data)
        except OSError as e:
            raise EngineUnreachable(f"The command's input cannot be written: {e}") from e

    def close_stdin(self) -> None:
        """Ends the command's input, where the connection can say so: a
        plain socket can, TLS cannot (:meth:`EngineClient._half_closes`)."""
        if not self.client._half_closes():
            raise EngineError("Over TLS the container engine cannot end a command's input: give the input "
                              "when the command starts.")
        raw = self._stream.get_extra_info("socket")
        if raw is not None:
            raw.shutdown(socket.SHUT_WR)

    def read(self, timeout: Optional[float]) -> list:
        """The output that arrives within ``timeout`` seconds, as
        ``("stdout" or "stderr", bytes)``: nothing where none came; sets
        :attr:`ended` once the command's output ended."""
        import httpcore2
        import httpx2

        if self.ended:
            return []
        try:
            data = self._stream.read(65536, timeout=timeout)
        except (httpcore2.ReadTimeout, httpx2.ReadTimeout, socket.timeout):
            return []
        except (httpcore2.ReadError, OSError):
            data = b""
        if not data:
            self.ended = True
            self.close()
            return []
        return self._frames.feed(data)

    def exit_code(self) -> int:
        """The command's exit code, once its output ended."""
        return self.client._exit_code(self.exec_id)

    def close(self) -> None:
        """Lets go of the connection."""
        self._response.close()


def streamed_file_tar(name: str, path: str, mode: int, on_chunk: Callable, chunk_size: int = 1024 * 1024) -> tuple:
    """A tar archive of one file of this machine, read as it is sent.

    Args:
        name (str): The file's name in the archive.
        path (str): The file.
        mode (int): Its permissions.
        on_chunk: Called with the bytes of the file read so far, before
            each piece is sent; it may raise to stop the archive.
        chunk_size (int): The bytes read at a time.

    Returns:
        tuple: The archive's size and an iterator of its bytes.
    """
    import tarfile

    size = os.path.getsize(path)
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime = size, mode, int(time.time())
    header = info.tobuf(format=tarfile.PAX_FORMAT)
    padding = (-size) % tarfile.BLOCKSIZE
    trailer = b"\0" * (padding + 2 * tarfile.BLOCKSIZE)

    def pieces():
        yield header
        done = 0
        with open(path, "rb") as source:
            while done < size:
                chunk = source.read(min(chunk_size, size - done))
                if not chunk:
                    raise EngineError(f"{path} became shorter while it was copied.")
                done += len(chunk)
                on_chunk(done)
                yield chunk
        yield trailer

    return len(header) + size + len(trailer), pieces()


def file_from_tar(archive: bytes) -> Optional[bytes]:
    """The content of the first regular file of a tar archive; None where it holds none."""
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as opened:
        for member in opened:
            if member.isfile():
                return opened.extractfile(member).read()
    return None


def _stdin_path() -> str:
    """Where a command's input is put where the connection cannot carry it."""
    return f"/tmp/.dba-stdin-{os.urandom(8).hex()}"


def _reading_file(path: str, argv: list) -> list:
    """A command that reads a file in place of its standard input and
    removes it: the file and the command's arguments are passed to ``sh``
    as arguments, never parsed by it."""
    script = 'f=$1; shift; "$@" < "$f"; s=$?; rm -f "$f"; exit $s'
    return ["sh", "-c", script, "sh", path, *argv]
