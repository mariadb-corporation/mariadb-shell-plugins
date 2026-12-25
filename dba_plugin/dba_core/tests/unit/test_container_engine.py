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

"""Tests for the container engine's client and how its endpoint is found -
against the engine of :mod:`..fake_docker`."""

# cSpell:ignore mysqlsh MariaDB colima podman npipe

import hashlib
import json

import pytest

from dba_plugin.dba_core.lib.container import engine as engine_lib
from dba_plugin.dba_core.lib.container.engine import Endpoint, EngineClient, EngineError, EngineUnreachable
from dba_plugin.dba_core.lib.general import DbaError, NotOffered
from dba_plugin.dba_core.tests.fake_docker import FAKE_SOCKET, docker  # noqa: F401 - the fixture

HOME = "/home/anna"


def client(**labels) -> EngineClient:
    return EngineClient(Endpoint(f"unix://{FAKE_SOCKET}", "default"), labels=labels)


# --- Finding the engine ----------------------------------------------------------------


def test_an_endpoint_given_wins_and_a_bare_path_is_a_socket():
    assert engine_lib.discover("/run/docker.sock", environ={"DOCKER_HOST": "tcp://h:1"}).url == \
        "unix:///run/docker.sock"
    found = engine_lib.discover("tcp://build-host:2376/")
    assert (found.url, found.source, found.tls) == ("tcp://build-host:2376", "setting", None)


@pytest.mark.parametrize("url, message", [
    ("http://h:1", "is no container engine endpoint"),
    ("tcp://h", "names no port"),
    ("unix://run/docker.sock", "must be an absolute path"),
    ("", "is a URL such as"),
])
def test_what_is_no_endpoint_is_refused(url, message):
    with pytest.raises(DbaError, match=message):
        engine_lib.parse_endpoint(url)


def test_an_ssh_endpoint_is_not_offered():
    with pytest.raises(NotOffered, match="reached over SSH"):
        engine_lib.discover("ssh://anna@host")


def test_docker_host_comes_before_the_context_with_its_tls_material(tmp_path):
    (tmp_path / "ca.pem").write_text("ca")
    found = engine_lib.discover(environ={"DOCKER_HOST": "tcp://10.0.0.5:2376", "DOCKER_TLS_VERIFY": "1",
                                         "DOCKER_CERT_PATH": str(tmp_path), "DOCKER_CONTEXT": "colima"}, home=HOME)
    assert (found.url, found.source) == ("tcp://10.0.0.5:2376", "DOCKER_HOST")
    assert found.tls == engine_lib.Tls(verify=True, ca=str(tmp_path / "ca.pem"))


def context(home, name, host, current=True, skip_tls=False):
    folder = home / ".docker"
    digest = hashlib.sha256(name.encode()).hexdigest()
    meta = folder / "contexts" / "meta" / digest
    meta.mkdir(parents=True)
    (meta / "meta.json").write_text(json.dumps({"Name": name, "Endpoints": {
        "docker": {"Host": host, "SkipTLSVerify": skip_tls}}}))
    if current:
        (folder / "config.json").write_text(json.dumps({"currentContext": name}))
    return folder, digest


def test_the_active_docker_context_names_the_engine(tmp_path):
    context(tmp_path, "colima", "unix:///Users/anna/.colima/default/docker.sock")
    found = engine_lib.discover(environ={}, home=str(tmp_path), exists=lambda path: False)
    assert (found.url, found.source, found.context) == (
        "unix:///Users/anna/.colima/default/docker.sock", "context", "colima")
    assert "the Docker context `colima`" in found.describe()


def test_a_context_over_tcp_takes_its_tls_material(tmp_path):
    folder, digest = context(tmp_path, "remote", "tcp://10.1.1.1:2376", skip_tls=True)
    tls = folder / "contexts" / "tls" / digest / "docker"
    tls.mkdir(parents=True)
    (tls / "cert.pem").write_text("c")
    (tls / "key.pem").write_text("k")
    found = engine_lib.discover(environ={"DOCKER_CONFIG": str(folder)}, home="/elsewhere")
    assert found.tls == engine_lib.Tls(verify=False, cert=str(tls / "cert.pem"), key=str(tls / "key.pem"))


def test_the_default_context_and_a_broken_one(tmp_path):
    context(tmp_path, "default", "unix:///ignored")
    found = engine_lib.discover(environ={}, home=str(tmp_path), platform="linux",
                                exists=lambda path: path == "/var/run/docker.sock")
    assert (found.url, found.source) == ("unix:///var/run/docker.sock", "default")
    with pytest.raises(DbaError, match="The active Docker context `gone` names no engine"):
        engine_lib.discover(environ={"DOCKER_CONTEXT": "gone"}, home=str(tmp_path))


def test_the_platform_defaults_are_tried_in_order():
    exists = {f"{HOME}/.colima/default/docker.sock", "/var/run/docker.sock"}.__contains__
    found = engine_lib.discover(environ={}, home=HOME, platform="darwin", exists=exists)
    assert found.url == f"unix://{HOME}/.colima/default/docker.sock"
    linux = [e.url for e in engine_lib.default_endpoints("linux", {"XDG_RUNTIME_DIR": "/run/user/1000"}, HOME)]
    assert linux == ["unix:///var/run/docker.sock", "unix:///run/user/1000/docker.sock",
                     "unix:///run/user/1000/podman/podman.sock"]
    assert len(engine_lib.default_endpoints("linux", {}, HOME)) == 1, "no runtime folder, no rootless sockets"
    pipe = engine_lib.discover(environ={}, home=HOME, platform="win32",
                               exists=lambda path: path == "\\\\.\\pipe\\docker_engine")
    assert pipe.url == "npipe:////./pipe/docker_engine"


def test_no_engine_found_says_what_was_tried_and_how_to_start_one():
    with pytest.raises(EngineUnreachable, match=r"none of the default sockets exists \(unix:///var/run/docker.sock\)."
                                                r" Start the container engine"):
        engine_lib.discover(environ={}, home=HOME, platform="linux", exists=lambda path: False)


def test_a_named_pipe_is_found_but_not_offered_yet():
    pipe = EngineClient(engine_lib.parse_endpoint("npipe:////./pipe/docker_engine"))
    with pytest.raises(NotOffered, match="Windows named pipe.*tcp://"):
        pipe.ping()


# --- The client --------------------------------------------------------------------------


def test_the_api_version_is_agreed_on_once(docker):
    engine = client()
    assert engine.ping() == {"api_version": "1.47", "os_type": "linux"}
    engine.info()
    engine.version()
    assert [r["path"] for r in docker.requests] == ["/_ping", "/_ping", "/v1.44/info", "/v1.44/version"]

    docker.api_version = "1.43"
    older = client()
    older.info()
    assert docker.requests[-1]["path"] == "/v1.43/info", "an older engine's version is spoken"
    docker.api_version = "1.40"
    with pytest.raises(EngineError, match="speaks API 1.40, older than 1.41.*Docker 20.10 or later"):
        client().info()


def test_an_engine_that_does_not_answer_says_how_to_start_it():
    engine = EngineClient(Endpoint("unix:///nowhere/docker.sock", "context", "colima"))
    with pytest.raises(EngineUnreachable, match=r"at unix:///nowhere/docker.sock \(from the Docker context "
                                                r"`colima`\) cannot be reached: .*Start the container engine"):
        engine.ping()


def test_a_refusal_carries_the_engines_message_and_status(docker):
    with pytest.raises(EngineError, match=r"refused POST /containers/create with HTTP 404: No such image: x:1") as e:
        client().create_container("c", {"Image": "x:1"})
    assert e.value.status == 404
    assert client().container("nothing") is None, "a missing object is None, not an error"


def test_everything_created_carries_the_clients_labels(docker):
    docker.add_image("debian:13")
    engine = client(dba_test="run-1")
    engine.create_container("c1", {"Image": "debian:13", "Labels": {"own": "1"}})
    engine.create_volume("v1", {"own": "2"})
    engine.create_network("n1", {"own": "3"})
    engine.build([b"context"], "img:1", labels={"own": "4"})
    assert docker.by_name("c1")["Config"]["Labels"] == {"own": "1", "dba_test": "run-1"}
    assert docker.volumes["v1"]["Labels"] == {"own": "2", "dba_test": "run-1"}
    assert next(iter(docker.networks.values()))["Labels"] == {"own": "3", "dba_test": "run-1"}
    assert docker.images["img:1"]["Config"]["Labels"] == {"own": "4", "dba_test": "run-1"}
    assert [c["Names"] for c in engine.containers({"dba_test": "run-1", "own": None})] == [["/c1"]]
    assert engine.containers({"dba_test": "other"}) == []


def test_a_build_streams_its_context_and_reports_its_steps(docker):
    lines = []
    image_id = client().build(iter([b"part one ", b"part two"]), "img:2", on_line=lines.append)
    assert image_id == docker.images["img:2"]["Id"]
    assert docker.builds[0]["context"] == b"part one part two"
    assert docker.builds[0]["params"]["version"] == "1", "the classic builder, which needs no session"
    assert lines[0] == "Step 1/6 : FROM debian:13-slim"


def test_a_failed_build_raises_the_engines_reason(docker, monkeypatch):
    def failing(request, params, body):
        return docker._streamed([{"stream": "Step 1/2 : RUN false\n"},
                                 {"errorDetail": {"message": "The command returned a non-zero code: 1"},
                                  "error": "The command returned a non-zero code: 1"}])

    monkeypatch.setattr(docker, "_build", failing)
    with pytest.raises(EngineError, match="Building the image img:3 failed: The command returned a non-zero code"):
        client().build(b"", "img:3")


def test_json_lines_and_frames_are_read_however_they_arrive():
    assert engine_lib.json_lines([b'{"a": 1}{"b"', b': 2}\n {"c": 3}']) == [{"a": 1}, {"b": 2}, {"c": 3}]
    framed = bytes([1, 0, 0, 0, 0, 0, 0, 3]) + b"out" + bytes([2, 0, 0, 0, 0, 0, 0, 3]) + b"err"
    assert engine_lib.demultiplex(framed) == (b"out", b"err")


def test_exec_runs_a_command_with_its_input_and_answers_its_output(docker):
    docker.add_container("node-1")
    code, out, err = client().exec("node-1", ["cat"], stdin=b"SELECT 1;\n", env={"A": "1"}, user="0")
    assert (code, out, err) == (0, b"SELECT 1;\n", b"")
    [details] = docker.execs.values()
    assert (details["Cmd"], details["User"], details["Env"], details["AttachStdin"]) == (
        ["cat"], "0", ["A=1"], True)
    assert client().exec("node-1", ["false"])[0] == 1, "a failed command is its exit code"


def test_exec_in_a_stopped_container_is_refused(docker):
    docker.add_container("node-1", state="exited")
    with pytest.raises(EngineError, match="is not running") as e:
        client().exec("node-1", ["true"])
    assert e.value.status == 409


def test_over_tls_a_command_reads_its_input_from_a_file(docker):
    docker.add_container("node-1")
    seen = []

    def commands(container, argv, stdin, user):
        seen.append((argv, stdin))
        return 0, b"done", b""

    docker.commands = commands
    tls = EngineClient(Endpoint("tcp://h:2376", "setting", tls=engine_lib.Tls()))
    assert tls.exec("node-1", ["mariadb", "--xml"], stdin=b"secret") == (0, b"done", b"")
    [(argv, stdin)] = seen
    assert argv[:2] == ["sh", "-c"] and argv[-2:] == ["mariadb", "--xml"] and stdin is None
    path = argv[4]
    assert docker.files("node-1")[path]["data"] == b"secret" and docker.files("node-1")[path]["mode"] == 0o600


def test_run_once_runs_a_container_to_its_end_and_removes_it(docker):
    docker.add_image("node:1")
    code, out, err = client().run_once("one-off", {"Image": "node:1", "Cmd": ["cat"]}, stdin=b"input")
    assert (code, out) == (0, b"input")
    assert docker.containers == {}, "the one-off container is removed"


def test_files_go_in_and_out_as_tar_archives(docker):
    docker.add_container("node-1")
    engine = client()
    engine.put_archive("node-1", "/etc", engine_lib.single_file_tar("dba.cnf", b"[mariadb]\n", 0o640, 999, 999))
    assert docker.files("node-1")["/etc/dba.cnf"] == {"data": b"[mariadb]\n", "mode": 0o640, "uid": 999, "gid": 999}
    assert engine_lib.file_from_tar(engine.get_archive("node-1", "/etc/dba.cnf")) == b"[mariadb]\n"
    assert engine.get_archive("node-1", "/etc/none") is None


def test_objects_gone_already_are_no_error_to_remove(docker):
    engine = client()
    engine.remove_container("none")
    engine.remove_volume("none")
    engine.remove_network("none")
    engine.remove_image("none:1")
