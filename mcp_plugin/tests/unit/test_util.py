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

"""Tests for the util function group and the background tasks it runs.

The registry of tasks is tested on its own first, without a server, then the
command line a utility is run with and the parsing of what the shell prints,
on lines recorded from a real shell. A fake shell then crashes, to show that a
load is resumed and nothing else is. The tools finally run end to end over
stdio against the shared sandbox: a dump, a load into another schema, an
export and an import, each followed with task.get, a cancelled dump, and
the refusals.
"""
# cSpell:ignore mysqlsh thds

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from types import SimpleNamespace

import pytest

import helpers
from mysqlsh import task_manager

from mcp_plugin.lib import db_functions, general, tasks, util_functions, util_process

CLIENT = general.ClientIdentity(None, None)
OTHER = general.ClientIdentity("10.0.0.2", "session-2")


def _create(kind, title, client=CLIENT, connection_id=None, max_running=tasks.MAX_RUNNING_UTIL_TASKS):
    """A util task, as a util tool creates one."""
    return tasks.create(
        tasks.TASK_TYPE_UTIL, kind, title, client, max_running, {"connection_id": connection_id}
    )


@pytest.fixture(autouse=True)
def no_tasks():
    """Every test starts and ends with no tasks."""
    tasks.clear()
    yield
    tasks.clear()


# --- the tasks of a client ---------------------------------------------------
# The task registry itself is the shell's (mysqlsh.task_manager), tested there;
# what the MCP side adds is that a task is its client's.


@pytest.fixture
def release():
    """An event the running tasks of a test wait on, set when it ends."""
    event = threading.Event()
    yield event
    event.set()


def _started(release, kind, title, client=CLIENT, max_running=tasks.MAX_RUNNING_UTIL_TASKS):
    """A util task that runs - holds its client's slot - until ``release`` is set."""
    task = _create(kind, title, client, max_running=max_running)
    tasks.start(task, lambda t: release.wait(5))
    return task


def test_a_task_belongs_to_its_client(release):
    # a task created and never started is nobody's: it is listed from its start
    _create("dump_schemas", "Never started")
    assert tasks.list_for(CLIENT) == []

    task = _started(release, "dump_schemas", "Dump")
    assert tasks.get(task.id, CLIENT) is task
    with pytest.raises(Exception, match="There is no task with the id"):
        tasks.get(task.id, OTHER)
    with pytest.raises(Exception, match="There is no task with the id"):
        tasks.get("nope", CLIENT)
    assert tasks.list_for(OTHER) == []
    assert tasks.list_for(CLIENT) == [task]


def test_running_tasks_are_limited_per_client(release):
    _started(release, "a", "A", max_running=2)
    _started(release, "b", "B", max_running=2)
    with pytest.raises(Exception, match="Already 2 util tasks are running"):
        _create("c", "C", max_running=2)
    # another client has its own allowance
    _started(release, "d", "D", OTHER, max_running=2)


def test_a_task_that_cannot_start_is_a_tool_error(monkeypatch):
    import threading

    def no_thread(self):
        raise RuntimeError("can't start new thread")

    task = _create("dump_schemas", "Dump")
    monkeypatch.setattr(threading.Thread, "start", no_thread)
    with pytest.raises(Exception, match="^The task could not start: can't start new thread$") as raised:
        tasks.start(task, lambda t: None)
    assert type(raised.value).__name__ == "ToolError"
    assert task.status == tasks.FAILED


def test_options_set_by_the_tools_are_refused():
    assert util_functions._options(None) == {}
    assert util_functions._options({"threads": 4}) == {"threads": 4}
    with pytest.raises(Exception, match="progressCallback, session"):
        util_functions._options({"session": 1, "progressCallback": 2})


def test_only_local_paths_are_checked():
    assert util_functions._local_paths(["/data/dump"], {}) == ["/data/dump"]
    assert util_functions._local_paths(["https://example.com/par/"], {}) == []
    assert util_functions._local_paths(["prefix/dump"], {"s3BucketName": "b"}) == []
    # a bucket option without a name makes no bucket: the URL is still local
    for name in ("s3BucketName", "osBucketName", "azureContainerName"):
        for value in (None, "", 0, False):
            assert util_functions._local_paths(["/etc/x"], {name: value}) == ["/etc/x"]
    # a pattern of files is checked where the files are
    assert util_functions._local_paths(["/data/in/part-*.tsv"], {}) == ["/data/in"]


def test_a_file_url_is_checked_as_the_path_it_names():
    # as the shell reads it: the scheme matched in any case, then stripped
    assert util_functions._local_paths(["file:///etc/passwd"], {}) == ["/etc/passwd"]
    assert util_functions._local_paths(["FILE:///etc/passwd"], {}) == ["/etc/passwd"]
    assert util_functions._local_paths(["File://~/dump"], {}) == ["~/dump"]
    assert util_functions._local_paths(["file:///data/in/*.tsv"], {}) == ["/data/in"]
    # every other scheme is remote
    assert util_functions._local_paths(["HTTPS://example.com/par/"], {}) == []


def test_the_file_options_are_checked_wherever_the_dump_is():
    options = {
        "progressFile": "file:///tmp/progress.json",
        "s3ConfigFile": "~/.aws/config",
        "s3CredentialsFile": "/home/u/.aws/credentials",
        "threads": 4,
    }
    assert util_functions._local_paths(["/data/dump"], options) == [
        "/data/dump",
        "/tmp/progress.json",
        "~/.aws/config",
        "/home/u/.aws/credentials",
    ]
    # in a bucket the URL is a prefix there, but the files are still local
    assert util_functions._local_paths(
        ["prefix/dump"], {"s3BucketName": "b", "progressFile": "/tmp/p.json"}
    ) == ["/tmp/p.json"]
    # a progress file of a PAR load can be remote too
    assert util_functions._local_paths(
        ["https://example.com/par/"], {"progressFile": "https://example.com/p"}
    ) == []
    # an empty one is not a path
    assert util_functions._local_paths([], {"progressFile": ""}) == []


# --- the command line --------------------------------------------------------


def test_the_command_line_of_each_utility():
    assert util_process.build_command("dump_instance", ["/d"], {"threads": 4}) == [
        "util", "dump-instance", "/d", "--threads=4", "--showProgress=true",
    ]
    # what follows a list is named, and the list is JSON
    assert util_process.build_command("dump_schemas", [["a", "b,c"], "/d"], {}) == [
        "util", "dump-schemas", '["a", "b,c"]', "--outputUrl:str=/d", "--showProgress=true",
    ]
    assert util_process.build_command("dump_tables", ["s", [], "/d"], {"all": True}) == [
        "util", "dump-tables", "s", "[]", "--outputUrl:str=/d", "--all=true",
        "--showProgress=true",
    ]
    assert util_process.build_command("import_table", ["/in/a.tsv"], {"schema": "s"})[2:4] == [
        '["/in/a.tsv"]', "--schema:str=s",
    ]
    # every value typed, so that the shell does not guess: "100" stays a string
    assert util_process.build_command(
        "export_table", ["s.t", "/o.tsv"],
        {"maxRate": "100", "where": {"s.t": "id > 1"}, "compatibility": ["x"],
         "bytesPerChunk": None, "fieldsTerminatedBy": "\t"},
    )[4:-1] == [
        "--maxRate:str=100", '--where:json={"s.t": "id > 1"}',
        '--compatibility:json=["x"]', "--fieldsTerminatedBy:str=\t",
    ]


def test_a_copy_names_its_target_by_its_attributes():
    target = {"scheme": "mariadb", "user": "tgt", "host": "h", "port": 3307,
              "schema": "db", "password": "secret"}
    command = util_process.build_command(
        "copy_schemas", [["a"]], {"schema": "renamed"}, target
    )
    assert command == [
        "util", "copy-schemas", '["a"]', "--scheme:str=mariadb", "--user:str=tgt",
        "--host:str=h", "--port=3307", "--connection-data-schema:str=db",
        "--options-schema:str=renamed", "--showProgress=true",
    ]
    # the password is no argument
    assert not any("secret" in argument for argument in command)


_TARGET = {"user": "tgt", "host": "h", "port": 3307, "password": "secret"}


@pytest.mark.parametrize("name", [
    "host", "port", "user", "password", "socket", "uri", "ssh", "ssh-host",
    "ssh-password", "auth-method", "server-public-key-path", "connect-timeout",
    # every spelling the shell's command line reads as the same name
    "Host", "sslMode", "ssl_mode", "ssl-mode", "authMethod", "sshPassword",
])
@pytest.mark.parametrize("function,args", [
    ("copy_instance", []),
    ("copy_schemas", [["s"]]),
    ("copy_tables", ["s", ["t"]]),
])
def test_a_copy_takes_no_connection_attribute_in_its_options(function, args, name):
    # it would replace the target's: the copy, and the target's stored
    # password, would go to a server the client chose
    with pytest.raises(Exception, match="names a connection attribute"):
        util_process.build_command(function, args, {name: "203.0.113.10"}, _TARGET)


@pytest.mark.parametrize("name", [
    "outputUrl",
    # every spelling the shell's command line reads as the same name
    "output_url", "output-url", "OutputUrl",
])
def test_an_option_the_tool_forbids_is_refused_in_any_spelling(name):
    forbidden = {"outputUrl": "it is the tool's output_url argument."}
    with pytest.raises(Exception, match="cannot be given: it is the tool's output_url"):
        util_process.build_command(
            "dump_schemas", [["s"], "/allowed/dump"], {name: "/x"}, forbidden=forbidden
        )


def test_a_copy_keeps_its_own_options():
    command = util_process.build_command(
        "copy_schemas", [["s"]],
        {"threads": 4, "users": False, "ddlOnly": True, "schema": "renamed",
         "excludeTables": ["s.t"]},
        _TARGET,
    )
    assert command[-6:-1] == [
        "--threads=4", "--users=false", "--ddlOnly=true",
        "--options-schema:str=renamed", '--excludeTables:json=["s.t"]',
    ]


@pytest.mark.parametrize("name", ["host=evil", "host:json", "threads ", "-host", "", "1x"])
@pytest.mark.parametrize("function,args,target", [
    ("copy_instance", [], _TARGET),
    ("dump_schemas", [["s"], "/d"], None),
])
def test_an_option_name_that_would_write_another_option_is_refused(function, args, target, name):
    # '--host=evil:str=x' would set host, whatever the name was meant to be
    with pytest.raises(Exception, match="is not the name of an option"):
        util_process.build_command(function, args, {name: "x"}, target)


@pytest.mark.parametrize("value", ["2024", "true", "null", "[1]", "-x", ""])
def test_an_unnamed_value_the_shell_would_misread_is_refused(value):
    with pytest.raises(Exception, match="cannot be passed|non-empty"):
        util_process.build_command("load_dump", [value], {})


def test_a_string_the_shell_would_unescape_is_refused():
    with pytest.raises(Exception, match="cannot pass on unchanged"):
        util_process.build_command("export_table", ["s.t", "/o"], {"where": "v = 'a\\'b'"})
    # a number written differently is a string to the shell, and fine
    assert util_process.build_command("load_dump", ["1.50"], {})[2] == "1.50"


# --- what the shell prints ------------------------------------------------------


def _events(kind, lines):
    parser = util_process.OutputParser(kind)
    events = []
    for line in lines:
        events += parser.feed(json.dumps(line) + "\n")
    return parser, events


def test_a_dump_is_parsed_into_stages_progress_and_messages():
    parser, events = _events("dump_schemas", [
        {"prompt": "Please provide the password for 'root@h': ", "type": "password"},
        {"info": "Initializing"},
        {"info": "Acquiring global read lock\n"},
        {"info": "Initializing - done"},
        {"info": "Writing DDL - 0 / 3 ", "numericProgressUpdate": {
            "current": 0, "description": "Writing DDL", "total": 3, "totalKnown": True}},
        {"note": "Progress information uses estimated values and may not be accurate.\n"},
        {"info": "Writing DDL - done", "numericProgressUpdate": {
            "current": 3, "description": "Writing DDL", "total": 3, "totalKnown": True}},
        {"info": "2 thds dumping - 13% (80.00K rows / ~595.79K rows)",
         "dumpProgress": {}, "throughputProgressConfig": {
             "itemsFull": "rows", "totalIsApproximate": True}},
        {"info": "2 thds dumping - 13% (80.00K rows / ~595.79K rows)",
         "dumpProgress": {}, "throughputProgressUpdate": {
             "current": 80000, "etaSeconds": 7, "total": 595788,
             "throughput": {"items": 126000, "seconds": 2}}},
        {"status": "Dump duration: 00:00:09s\n"},
        {util_process.EXIT_MARKER: {"returncode": 0}},
    ])
    kinds = [(e["type"], e.get("stage") or e.get("text")) for e in events]
    assert kinds == [
        ("stageStarted", "Initializing"),
        ("message", "Acquiring global read lock"),
        ("stageFinished", "Initializing"),
        ("stageStarted", "Writing DDL"),
        ("progress", "Writing DDL"),
        ("message", "Progress information uses estimated values and may not be accurate."),
        ("progress", "Writing DDL"),
        ("stageFinished", "Writing DDL"),
        ("stageStarted", "Dumping data"),
        ("progress", "Dumping data"),
        ("message", "Dump duration: 00:00:09s"),
    ]
    assert events[5]["level"] == "note"
    assert events[-2] == {
        "type": "progress", "stage": "Dumping data", "current": 80000, "total": 595788,
        "throughput": 63000.0, "etaSeconds": 7, "items": "rows",
        "totalIsApproximate": True, "totalKnown": True,
    }
    assert parser.exit_code == 0
    # the data stage ends with the run
    assert [e["stage"] for e in parser.finish_all()] == ["Dumping data"]


def test_a_copy_has_the_stages_of_both_sides():
    _, events = _events("copy_schemas", [
        {"info": "SRC: Writing DDL - 0 / 3 ", "numericProgressUpdate": {
            "current": 0, "description": "Writing DDL", "total": 3, "totalKnown": True}},
        {"status": "TGT: Opening dump...\n"},
        {"status": "TGT: Opening dump - done\n"},
        {"info": "SRC: 100% (600.00K rows / ~595.79K rows)", "dumpProgress": {},
         "throughputProgressUpdate": {"current": 1, "total": 2}},
        {"info": "TGT: ?% (58.58 MB / ?)", "loadProgress": {},
         "throughputProgressUpdate": {"current": 5, "total": 0}},
    ])
    started = [e["stage"] for e in events if e["type"] == "stageStarted"]
    assert started == ["SRC: Writing DDL", "TGT: Opening dump", "SRC: Dumping data", "TGT: Loading data"]
    assert [e["stage"] for e in events if e["type"] == "stageFinished"] == ["TGT: Opening dump"]
    # an unknown total is no percentage
    assert task_manager._progress_of(events[-1])["percent"] is None


def test_the_last_error_is_the_task_error_and_earlier_ones_are_messages():
    parser, events = _events("load_dump", [
        {"error": "[Worker001] Error loading t1\n"},
        {"error": "Exception: x\n", "exceptionInfo": {}},
        {"error": "Util.load_dump: Error loading dump\n"},
        {util_process.EXIT_MARKER: {"returncode": 1}},
    ])
    assert [e["text"] for e in events] == ["[Worker001] Error loading t1"]
    assert parser.error == "Util.load_dump: Error loading dump"
    assert parser.exit_code == 1


def test_other_output_is_kept_as_a_message():
    parser = util_process.OutputParser("load_dump")
    assert parser.feed("not json\n") == [{"type": "message", "level": "info", "text": "not json"}]
    assert parser.feed("\n") == []


# --- the shell binary ------------------------------------------------------------


def test_the_utility_runs_in_the_shell_the_server_runs_in():
    assert util_process.shell_executable() == util_process.mysqlsh.executable
    assert os.path.isfile(util_process.shell_executable())


def test_outside_a_shell_the_one_on_path(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("the fake shell is a POSIX script")

    executable = tmp_path / "mariadb-shell"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    monkeypatch.delattr(util_process.mysqlsh, "executable", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))

    assert util_process.shell_executable() == str(executable)

    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    with pytest.raises(Exception, match="Put mariadb-shell on the PATH"):
        util_process.shell_executable()


class _ToolServer:
    """Keeps the tools registered on it, to call them without a client."""

    def __init__(self):
        self.tools = {}

    def tool(self, *args, **kwargs):
        def register(func):
            self.tools[kwargs.get("name")] = func
            return func
        return register


def test_without_a_shell_the_call_fails_before_any_task(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    monkeypatch.delattr(util_process.mysqlsh, "executable", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    server = _ToolServer()
    util_functions.register_util_tools(server, [general.FUNCTION_GROUP_DB])
    dump = next(func for name, func in server.tools.items() if name.endswith(".dump"))

    # no context is needed: the shell is looked for before anything else
    with pytest.raises(Exception, match="Put mariadb-shell on the PATH"):
        asyncio.run(dump(None, "c1", "instance", "/d"))
    assert task_manager._tasks == {}


# --- the process, with a fake shell ---------------------------------------------

_FAKE_SHELL = """
import json, os, signal, sys
state = os.environ["FAKE_SHELL_STATE"]
runs = json.load(open(state)) if os.path.exists(state) else []
runs.append({"argv": sys.argv[1:], "stdin": sys.stdin.read()})
def save():
    # whole or not at all: the test reads the file while this runs
    with open(state + ".tmp", "w") as file:
        json.dump(runs, file)
    os.replace(state + ".tmp", state)
save()
def out(line):
    print(json.dumps(line), flush=True)
mode = os.environ["FAKE_SHELL_MODE"]
if mode == "fail-at-startup":
    # what the shell does with a malformed --uri: no JSON yet, only stderr
    print("Invalid URI: Expected token at position 2 but no tokens left.", file=sys.stderr, flush=True)
    sys.exit(1)
if mode == "hang":
    # deaf to ^C: only a kill ends it
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    runs[-1]["pid"] = os.getpid()
    save()
    out({"info": "Dumping data", "dumpProgress": {}, "throughputProgressUpdate": {"current": 1, "total": 2}})
    import time
    time.sleep(60)
if mode == "crash-early" and len(runs) == 1:
    os.kill(os.getpid(), signal.SIGKILL)
out({"info": "Scanning metadata - done", "numericProgressUpdate": {"description": "Scanning metadata", "current": 1, "total": 1}})
out({"info": "Loading data", "loadProgress": {}, "throughputProgressUpdate": {"current": len(runs), "total": 3}})
if mode == "error-then-crash":
    out({"error": "Fatal error during dump\\n"})
    os.kill(os.getpid(), signal.SIGKILL)
if mode == "error-then-success":
    out({"error": "Error loading chunk 1, retrying\\n"})
    sys.exit(0)
if mode == "crash" or (mode == "crash-once" and len(runs) == 1):
    print("the shell's last words", file=sys.stderr, flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
if mode == "fail":
    out({"error": "Util.load_dump: Error loading dump\\n"})
    sys.exit(1)
out({"info": "1 chunks were loaded\\n"})
"""


@pytest.fixture
def fake_shell(tmp_path, monkeypatch):
    """A shell that records its runs, and crashes or fails when told to."""
    if os.name == "nt":
        pytest.skip("the fake shell is a POSIX script")

    script = tmp_path / "fake_shell.py"
    script.write_text(_FAKE_SHELL)
    executable = tmp_path / "mariadb-shell"
    executable.write_text(f"#!/bin/sh\nexec '{sys.executable}' -I '{script}' \"$@\"\n")
    executable.chmod(0o755)
    state = tmp_path / "runs.json"

    monkeypatch.setattr(util_process, "shell_executable", lambda: str(executable))
    monkeypatch.setenv("FAKE_SHELL_STATE", str(state))

    def runs():
        return json.loads(state.read_text()) if state.exists() else []

    return runs


def _run(function, args, options, monkeypatch, mode, target=None):
    monkeypatch.setenv("FAKE_SHELL_MODE", mode)
    task = _create(function, function)
    task.start(lambda task: util_process.run(
        task, function, args, options, ("mariadb://u@h:3306", "pw"), target
    ))
    helpers.finished(task, timeout=30)
    return task.snapshot()


def test_the_utility_runs_in_a_process_with_the_passwords_on_stdin(fake_shell, monkeypatch):
    target = {"user": "t", "host": "h2", "port": 3307, "password": "pw2"}
    snapshot = _run("copy_schemas", [["s"]], {}, monkeypatch, "ok", target)

    assert snapshot["status"] == "completed", snapshot["error"]
    (run,) = fake_shell()
    assert run["stdin"] == "pw\npw2\n"
    assert run["argv"][:4] == ["--json=raw", "--passwords-from-stdin", "--uri=mariadb://u@h:3306", "--"]
    assert "pw" not in " ".join(run["argv"]).replace("--passwords", "")
    assert [(stage["name"], stage["status"]) for stage in snapshot["stages"]] == [
        ("Scanning metadata", "completed"), ("Loading data", "completed"),
    ]
    assert [m["text"] for m in snapshot["messages"]] == ["1 chunks were loaded"]


def test_a_crashed_load_is_resumed(fake_shell, monkeypatch):
    snapshot = _run("load_dump", ["/d"], {"resetProgress": True}, monkeypatch, "crash-once")

    assert snapshot["status"] == "completed", snapshot["error"]
    first, second = fake_shell()
    # the second run continues where the first stopped
    assert "--resetProgress=true" in first["argv"]
    assert "--resetProgress=true" not in second["argv"]
    texts = [m["text"] for m in snapshot["messages"]]
    assert "the shell's last words" in texts
    assert any("crashed: it was ended by SIGKILL. Resuming the load, attempt 2 of 4." in t for t in texts)
    assert [stage["status"] for stage in snapshot["stages"]] == [
        "completed", "failed", "completed", "completed",
    ]


def test_a_load_that_crashed_before_reading_its_progress_file_keeps_its_reset(fake_shell, monkeypatch):
    snapshot = _run("load_dump", ["/d"], {"resetProgress": True}, monkeypatch, "crash-early")

    assert snapshot["status"] == "completed", snapshot["error"]
    # the progress file might still be another load's: it is still reset
    assert all("--resetProgress=true" in run["argv"] for run in fake_shell())


def test_a_load_that_keeps_crashing_fails_in_the_end(fake_shell, monkeypatch):
    snapshot = _run("load_dump", ["/d"], {}, monkeypatch, "crash")

    assert snapshot["status"] == "failed"
    assert len(fake_shell()) == util_process.MAX_RESTARTS + 1
    assert "crashed: it was ended by SIGKILL. It was started 4 times." in snapshot["error"]


@pytest.mark.parametrize("function,args,options", [
    ("dump_schemas", [["s"], "/d"], {}),
    ("load_dump", ["https://example.com/par/"], {}),
    ("load_dump", ["/d"], {"progressFile": ""}),
])
def test_nothing_else_is_resumed(fake_shell, monkeypatch, function, args, options):
    snapshot = _run(function, args, options, monkeypatch, "crash")

    assert snapshot["status"] == "failed"
    assert len(fake_shell()) == 1
    assert "crashed" in snapshot["error"]


def test_a_shell_that_does_not_stop_on_cancel_is_killed(fake_shell, monkeypatch):
    monkeypatch.setattr(util_process, "CANCEL_GRACE_SECONDS", 0.5)
    monkeypatch.setenv("FAKE_SHELL_MODE", "hang")
    task = _create("dump_schemas", "Dump")
    task.start(lambda task: util_process.run(
        task, "dump_schemas", [["s"], "/d"], {}, ("mariadb://u@h", "pw")
    ))
    deadline = time.monotonic() + 10
    while not (fake_shell() and "pid" in fake_shell()[0]) and time.monotonic() < deadline:
        time.sleep(0.05)
    pid = fake_shell()[0]["pid"]

    task.cancel()
    assert helpers.finished(task, timeout=10) == tasks.CANCELLED
    # the shell itself is gone, not only the watchdog above it
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(pid, signal.SIGKILL)
        raise AssertionError("the shell is still running")


def test_a_failure_is_no_crash(fake_shell, monkeypatch):
    snapshot = _run("load_dump", ["/d"], {}, monkeypatch, "fail")

    assert snapshot["status"] == "failed"
    assert len(fake_shell()) == 1
    assert snapshot["error"] == "Util.load_dump: Error loading dump"


def test_a_failure_reported_only_on_stderr_is_no_crash(fake_shell, monkeypatch):
    # started again, it would fail the same way
    snapshot = _run("load_dump", ["/d"], {}, monkeypatch, "fail-at-startup")

    assert snapshot["status"] == "failed"
    assert len(fake_shell()) == 1
    assert snapshot["error"] == (
        "The MariaDB Shell process running the utility failed with exit code 1: "
        "Invalid URI: Expected token at position 2 but no tokens left."
    )
    assert not any("crashed" in m["text"] for m in snapshot["messages"])


def test_a_crash_after_an_error_reports_the_error(fake_shell, monkeypatch):
    snapshot = _run("dump_schemas", [["s"], "/d"], {}, monkeypatch, "error-then-crash")

    assert snapshot["status"] == "failed"
    assert snapshot["error"] == (
        "The MariaDB Shell process running the utility crashed: it was ended by "
        "SIGKILL. Its last error: Fatal error during dump"
    )
    assert {"level": "error", "text": "Fatal error during dump"} in [
        {"level": m["level"], "text": m["text"]} for m in snapshot["messages"]
    ]


def test_an_error_before_a_success_is_a_message(fake_shell, monkeypatch):
    snapshot = _run("load_dump", ["/d"], {}, monkeypatch, "error-then-success")

    assert snapshot["status"] == "completed", snapshot["error"]
    assert {"level": "error", "text": "Error loading chunk 1, retrying"} in [
        {"level": m["level"], "text": m["text"]} for m in snapshot["messages"]
    ]


@pytest.mark.parametrize("returncode,crashed", [
    (None, True), (-9, True), (1, False), (10, False), (0xC0000005, False),
])
def test_what_is_a_crash(monkeypatch, returncode, crashed):
    monkeypatch.setattr(util_process, "os", helpers.OsNamed("posix"))
    assert util_process._crashed(returncode) is crashed


@pytest.mark.parametrize("returncode,crashed", [
    (1, False), (10, False), (0xC0000005, True), (0xC0000409, True),
])
def test_what_is_a_crash_on_windows(monkeypatch, returncode, crashed):
    # a crash there is an exception code, which is positive
    monkeypatch.setattr(util_process, "os", helpers.OsNamed("nt"))
    assert util_process._crashed(returncode) is crashed


# --- the tools, end to end ----------------------------------------------------

TOOLS = {
    "util.dump", "util.copy", "util.export_table", "util.load_dump", "util.inspect_dump", "util.import_table",
}
TASK_TOOLS = {"task.get", "task.list", "task.cancel"}


def test_util_tools_need_the_db_group():
    pytest.importorskip("mcp")

    assert not TOOLS & set(helpers.list_tool_names(["util"]))
    assert TOOLS | TASK_TOOLS <= set(helpers.list_tool_names(["util", "db"]))
    # the task tools come with a group that starts tasks, not on their own
    assert not TASK_TOOLS & set(helpers.list_tool_names(["db"]))


def _started_utilities(monkeypatch, tool, **arguments):
    """Runs util.dump or util.copy in-process up to the task's start.

    Returns:
        list: (kind, title, function, args) of the task that would start.
    """
    started = []
    monkeypatch.setattr(util_process, "shell_executable", lambda: "mariadb-shell")
    monkeypatch.setattr(general, "is_gui_mode", lambda: True)
    monkeypatch.setattr(db_functions, "connection_credentials", lambda *_: ("mariadb://u@h", "pw"))
    monkeypatch.setattr(db_functions, "connection_data", lambda *_: {"host": "h2", "user": "u", "password": "pw"})
    monkeypatch.setattr(util_functions.util_process, "build_command",
                        lambda function, args, options, target, forbidden: started.append((function, args)))
    monkeypatch.setattr(util_functions.tasks, "create", lambda type_, kind, title, *_: started.append(
        (kind, title)) or SimpleNamespace(id="t1", status="running"))
    monkeypatch.setattr(util_functions.tasks, "start", lambda task, work: None)
    recorder = helpers.ToolRecorder()
    util_functions.register_util_tools(recorder, ["db", "util"])
    answer = asyncio.run(recorder.tools[tool](None, connection_id="c1", **arguments))
    assert answer == {"task_id": "t1", "status": "running"}
    [(function, args), (kind, title)] = started
    return kind, title, function, args


@pytest.mark.parametrize("arguments, named, args", [
    ({"scope": "instance"}, "the instance", []),
    ({"scope": "schemas", "schemas": ["a", "b"]}, "a, b", [["a", "b"]]),
    ({"scope": "tables", "schema": "s", "tables": ["t"]}, "tables of s", ["s", ["t"]]),
    # an empty list is given: with the option `all`, it dumps every table
    ({"scope": "tables", "schema": "s", "tables": []}, "tables of s", ["s", []]),
])
def test_a_scope_runs_the_shell_s_utility_for_it(monkeypatch, arguments, named, args):
    utility = arguments["scope"]
    assert _started_utilities(monkeypatch, "util.dump", output_url="/d", **arguments) == (
        f"dump_{utility}", f"Dump {named} to /d", f"dump_{utility}", [*args, "/d"])
    assert _started_utilities(monkeypatch, "util.copy", target_connection_id="c2", **arguments) == (
        f"copy_{utility}", f"Copy {named}", f"copy_{utility}", args)


@pytest.mark.parametrize("arguments, message", [
    ({"scope": "server"}, "`scope` is one of `instance`, `schemas`, `tables`, not `server`"),
    ({"scope": "instance", "schemas": []}, "`instance` does not take `schemas`"),
    ({"scope": "schemas"}, "`schemas` needs `schemas`"),
    ({"scope": "schemas", "schemas": ["a"], "tables": ["t"]}, "`schemas` does not take `tables`"),
    ({"scope": "tables", "tables": ["t"]}, "`tables` needs `schema`"),
])
def test_a_scope_refuses_what_it_does_not_take(arguments, message):
    recorder = helpers.ToolRecorder()
    util_functions.register_util_tools(recorder, ["db", "util"])
    with pytest.raises(Exception, match=re.escape(message)):
        asyncio.run(recorder.tools["util.dump"](None, connection_id="c1", output_url="/d", **arguments))
    with pytest.raises(Exception, match=re.escape(message)):
        asyncio.run(recorder.tools["util.copy"](
            None, connection_id="c1", target_connection_id="c2", **arguments))


def test_the_scope_has_to_be_named():
    """Left out, it must not mean the whole server."""
    tools = helpers.list_tools(["db", "util"])
    for name in ("util.dump", "util.copy"):
        assert "scope" in tools[name].input_schema["required"]


def _wait_for_file_text(path: str, text: str, timeout: float = 30) -> bool:
    """Waits until a file holds a text."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with open(path, encoding="utf-8") as file:
                if text in file.read():
                    return True
        except OSError:
            pass
        time.sleep(0.005)
    return False


def _kill_shell_running(argument: str, timeout: float = 10) -> bool:
    """Kills the shell process whose command line has an argument, at once.

    The shell, not the watchdog above it: a crash of the utility.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        listing = subprocess.run(
            ["ps", "-axo", "pid=,command="], capture_output=True, text=True, encoding="utf-8"
        ).stdout
        for line in listing.splitlines():
            pid, _, command = line.strip().partition(" ")
            if argument in command and "--json=raw" in command and "util_watchdog" not in command:
                os.kill(int(pid), signal.SIGKILL)
                return True
        time.sleep(0.02)

    return False


def test_stdio_dump_load_export_import(allowed_temp_dir, sandbox):
    """Runs the utilities as tasks against the sandbox and follows them."""
    pytest.importorskip("mcp")

    if not sandbox.deployed:
        pytest.skip("sandbox was not deployed")

    async def _run():
        async with helpers.mcp_session(function_groups=["util", "db"]) as call:
            def payload(result):
                assert result.is_error is False, helpers.tool_payload(result)
                return helpers.tool_payload(result)

            async def follow(task_id):
                """Follows a task to its end, collecting its messages."""
                since, messages, seen_progress = 0, [], False
                for _ in range(600):
                    state = payload(await call("task.get", {"task_id": task_id, "since": since, "wait_ms": 2000}))
                    messages += state["messages"]
                    since = state["next_since"]
                    seen_progress = seen_progress or state["progress"] is not None
                    if state["status"] in ("completed", "failed", "cancelled"):
                        return state, messages, seen_progress
                raise AssertionError("the task did not end")

            async def sql(statement):
                return payload(await call("db.execute_sql", {"connection_id": connection_id, "sql": statement}))

            connection_id = payload(await call("db.connect", {"uri": sandbox.uri}))
            try:
                await sql("SET GLOBAL local_infile = 1")
                await sql("DROP SCHEMA IF EXISTS mcp_util")
                await sql("DROP SCHEMA IF EXISTS mcp_util_loaded")
                await sql("CREATE SCHEMA mcp_util")
                await sql("CREATE TABLE mcp_util.t (id INT PRIMARY KEY AUTO_INCREMENT, v VARCHAR(100))")
                await sql("INSERT INTO mcp_util.t (v) SELECT REPEAT('x', 100) FROM mcp_util.seq_1_to_20000")

                # a dump of the schema
                dump_dir = os.path.join(allowed_temp_dir, "dump")
                started = payload(await call("util.dump", {
                    "scope": "schemas", "connection_id": connection_id, "schemas": ["mcp_util"],
                    "output_url": dump_dir, "options": {"threads": 2},
                }))
                assert started["status"] == "running"
                state, messages, seen_progress = await follow(started["task_id"])
                assert state["status"] == "completed", state["error"]
                assert state["result"] == {"output_url": dump_dir}
                assert os.path.isfile(os.path.join(dump_dir, "@.done.json"))
                assert "Dumping data" in [stage["name"] for stage in state["stages"]]
                assert all(stage["status"] == "completed" for stage in state["stages"])
                assert any(m["text"].startswith("Dump duration") for m in messages)
                assert seen_progress

                # the connection's own session was never taken: it answers
                # at once, also while nothing runs
                assert payload(await call("db.list_schemas", {"connection_id": connection_id}))

                # loaded into another schema
                started = payload(await call("util.load_dump", {
                    "connection_id": connection_id, "url": dump_dir,
                    "options": {"schema": "mcp_util_loaded"},
                }))
                state, _, _ = await follow(started["task_id"])
                assert state["status"] == "completed", state["error"]
                rows = helpers.result_set(await sql("SELECT COUNT(*) AS n FROM mcp_util_loaded.t"))["rows"]
                assert rows[0][0] == 20000 if isinstance(rows[0], list) else rows[0]["n"] == 20000

                # a load whose shell process is killed is resumed
                if os.name != "nt":
                    await sql("DROP SCHEMA IF EXISTS mcp_util_resumed")
                    started = payload(await call("util.load_dump", {
                        "connection_id": connection_id, "url": dump_dir,
                        "options": {"schema": "mcp_util_resumed", "resetProgress": True},
                    }))
                    assert await asyncio.to_thread(_kill_shell_running, "mcp_util_resumed")
                    state, messages, _ = await follow(started["task_id"])
                    assert state["status"] == "completed", state["error"]
                    assert any("Resuming the load, attempt 2 of 4" in m["text"] for m in messages)
                    rows = helpers.result_set(await sql("SELECT COUNT(*) FROM mcp_util_resumed.t"))["rows"]
                    assert 20000 in (rows[0] if isinstance(rows[0], list) else list(rows[0].values()))
                    await sql("DROP SCHEMA IF EXISTS mcp_util_resumed")

                # exported and imported again
                tsv = os.path.join(allowed_temp_dir, "t.tsv")
                started = payload(await call("util.export_table", {
                    "connection_id": connection_id, "table": "mcp_util.t", "output_url": tsv,
                }))
                state, _, _ = await follow(started["task_id"])
                assert state["status"] == "completed", state["error"]
                assert os.path.isfile(tsv)
                await sql("TRUNCATE mcp_util_loaded.t")
                started = payload(await call("util.import_table", {
                    "connection_id": connection_id, "urls": tsv,
                    "options": {"schema": "mcp_util_loaded", "table": "t"},
                }))
                state, _, _ = await follow(started["task_id"])
                assert state["status"] == "completed", state["error"]
                rows = helpers.result_set(await sql("SELECT COUNT(*) FROM mcp_util_loaded.t"))["rows"]
                assert 20000 in (rows[0] if isinstance(rows[0], list) else list(rows[0].values()))

                # a slow dump, cancelled
                started = payload(await call("util.dump", {
                    "scope": "schemas", "connection_id": connection_id, "schemas": ["mcp_util"],
                    "output_url": os.path.join(allowed_temp_dir, "cancelled"),
                    "options": {"threads": 1, "maxRate": "50k"},
                }))
                # cancelled once it dumps data: the task's shell takes a while to
                # start and connect, and a cancel that lands in the connect ends
                # with "Cancelled" instead
                since = 0
                for _ in range(60):
                    state = payload(await call("task.get", {"task_id": started["task_id"], "since": since, "wait_ms": 1000}))
                    since = state["next_since"]
                    if "Dumping data" in [stage["name"] for stage in state["stages"]]:
                        break
                    assert state["status"] == "running", state["error"]
                else:
                    raise AssertionError("the dump did not start dumping data")
                cancelled = payload(await call("task.cancel", {"task_id": started["task_id"]}))
                assert cancelled["cancel_requested"] is True
                state, _, _ = await follow(started["task_id"])
                assert state["status"] == "cancelled"
                assert "Interrupted by user" in state["error"]

                # a copy onto the same server fails as a task, with the reason
                started = payload(await call("util.copy", {
                    "scope": "schemas", "connection_id": connection_id, "schemas": ["mcp_util"],
                    "target_connection_id": connection_id,
                }))
                state, _, _ = await follow(started["task_id"])
                assert state["status"] == "failed"
                assert "same as the source" in state["error"]

                # all of them are listed, without their messages
                listed = payload(await call("task.list", {"task_type": "util"}))
                listed = listed if isinstance(listed, list) else [listed]
                assert {task["task_type"] for task in listed} == {"util"}
                assert [task["kind"] for task in listed] == (
                    ["dump_schemas", "load_dump"]
                    + (["load_dump"] if os.name != "nt" else [])
                    + ["export_table", "import_table", "dump_schemas", "copy_schemas"]
                )
                assert all("messages" not in task for task in listed)

                # refusals
                result = await call("util.copy", {
                    "scope": "instance", "connection_id": connection_id, "target_connection_id": connection_id,
                    "options": {"host": "203.0.113.10", "port": 3306},
                })
                assert result.is_error
                assert "names a connection attribute" in str(helpers.tool_payload(result))
                result = await call("util.dump", {
                    "scope": "schemas", "connection_id": connection_id, "schemas": ["mcp_util"],
                    "output_url": dump_dir, "options": {"session": 1},
                })
                assert result.is_error and "set by the tool" in str(helpers.tool_payload(result))
                # an outputUrl option would replace output_url, which alone was checked
                for arguments in (
                    {"scope": "instance"},
                    {"scope": "schemas", "schemas": ["mcp_util"]},
                    {"scope": "tables", "schema": "mcp_util", "tables": ["t"]},
                ):
                    result = await call("util.dump", {
                        "connection_id": connection_id, **arguments,
                        "output_url": os.path.join(allowed_temp_dir, "redirected"),
                        "options": {"output_url": "/tmp/elsewhere"},
                    })
                    assert result.is_error and "output_url argument" in str(helpers.tool_payload(result))
                result = await call("util.dump", {
                    "scope": "schemas", "connection_id": "no-such-connection", "schemas": ["mcp_util"],
                    "output_url": os.path.join(allowed_temp_dir, "x"),
                })
                assert result.is_error
                result = await call("task.get", {"task_id": "no-such-task"})
                assert result.is_error and "no task with the id" in str(helpers.tool_payload(result))
            finally:
                await sql("DROP SCHEMA IF EXISTS mcp_util")
                await sql("DROP SCHEMA IF EXISTS mcp_util_loaded")
                await sql("DROP SCHEMA IF EXISTS mcp_util_resumed")
                await call("db.close", {"connection_id": connection_id})

    asyncio.run(_run())


def test_stdio_dump_and_load_a_zip(allowed_temp_dir, sandbox):
    """A dump to a .mariadb.dump.zip file, and loads of it, also one resumed."""
    pytest.importorskip("mcp")

    if not sandbox.deployed:
        pytest.skip("sandbox was not deployed")

    from mcp_plugin.lib import util_zip

    async def _run():
        async with helpers.mcp_session(function_groups=["util", "db"]) as call:
            def payload(result):
                assert result.is_error is False, helpers.tool_payload(result)
                return helpers.tool_payload(result)

            async def follow(task_id):
                since, messages = 0, []
                for _ in range(600):
                    state = payload(await call("task.get", {"task_id": task_id, "since": since, "wait_ms": 2000}))
                    messages += state["messages"]
                    since = state["next_since"]
                    if state["status"] in ("completed", "failed", "cancelled"):
                        return state, messages
                raise AssertionError("the task did not end")

            async def sql(statement):
                return payload(await call("db.execute_sql", {"connection_id": connection_id, "sql": statement}))

            async def count(table):
                rows = helpers.result_set(await sql(f"SELECT COUNT(*) FROM {table}"))["rows"]
                return rows[0][0] if isinstance(rows[0], list) else list(rows[0].values())[0]

            connection_id = payload(await call("db.connect", {"uri": sandbox.uri}))
            try:
                await sql("SET GLOBAL local_infile = 1")
                for schema in ("mcp_zip", "mcp_zip_loaded", "mcp_zip_resumed"):
                    await sql(f"DROP SCHEMA IF EXISTS {schema}")
                await sql("CREATE SCHEMA mcp_zip")
                await sql("CREATE TABLE mcp_zip.t (id INT PRIMARY KEY AUTO_INCREMENT, v VARCHAR(100))")
                await sql("INSERT INTO mcp_zip.t (v) SELECT MD5(seq) FROM mcp_zip.seq_1_to_300000")
                await sql("CREATE TABLE mcp_zip.left_out (id INT PRIMARY KEY)")
                await sql("INSERT INTO mcp_zip.left_out SELECT seq FROM mcp_zip.seq_1_to_100")

                # a dump to a zip, in many chunks
                zip_path = os.path.join(allowed_temp_dir, f"shop{util_zip.ZIP_SUFFIX}")
                started = payload(await call("util.dump", {
                    "scope": "schemas", "connection_id": connection_id, "schemas": ["mcp_zip"],
                    "output_url": zip_path, "options": {"threads": 2, "bytesPerChunk": "128k"},
                }))
                state, _ = await follow(started["task_id"])
                assert state["status"] == "completed", state["error"]
                assert state["result"]["output_url"] == zip_path and state["result"]["files"] > 20
                assert os.path.getsize(zip_path) == state["result"]["bytes"]
                assert not os.path.exists(util_zip.dump_directory(zip_path))
                assert [s["name"] for s in state["stages"]][-1] == "Packing the dump"
                archive = util_zip.DumpArchive.open(zip_path)
                assert len(archive.chunks) > 10

                # the zip tells what it holds, as the same dump in a folder does
                info = payload(await call("util.inspect_dump", {"url": zip_path}))
                assert info["kind"] == "dumpSchemas" and info["complete"] is True
                assert info["format"] == "zip" and info["rows"] == 300100
                assert [s["name"] for s in info["schemas"]] == ["mcp_zip"]
                assert sorted(info["schemas"][0]["tables"]) == ["left_out", "t"]
                folder = os.path.join(allowed_temp_dir, "zip_as_folder")
                with zipfile.ZipFile(zip_path) as zipped:
                    zipped.extractall(folder)
                same = payload(await call("util.inspect_dump", {"url": folder}))
                assert same["format"] == "folder"
                differ = ("url", "format", "size_bytes", "disk_needed_bytes")
                assert {k: v for k, v in same.items() if k not in differ} == {
                    k: v for k, v in info.items() if k not in differ
                }

                # loaded into another schema, a table left out, with a small budget
                started = payload(await call("util.load_dump", {
                    "connection_id": connection_id, "url": zip_path,
                    "options": {"schema": "mcp_zip_loaded", "excludeTables": ["mcp_zip.left_out"]},
                    "extraction_budget_mb": 1,
                }))
                state, messages = await follow(started["task_id"])
                assert state["status"] == "completed", state["error"]
                assert state["result"] == {"url": zip_path}
                assert await count("mcp_zip_loaded.t") == 300000
                tables = helpers.result_set(await sql(
                    "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = 'mcp_zip_loaded'"
                ))["rows"]
                assert "left_out" not in str(tables)
                assert state["stages"][0]["name"] == "Extracting the dump"
                assert any(m["text"].startswith("Extracted ") for m in messages)
                assert not os.path.exists(util_zip.extraction_directory(zip_path))

                # a load whose shell process is killed is resumed, from the folder
                if os.name != "nt":
                    started = payload(await call("util.load_dump", {
                        "connection_id": connection_id, "url": zip_path,
                        "options": {"schema": "mcp_zip_resumed", "threads": 1},
                        "extraction_budget_mb": 1,
                    }))
                    # once a loaded chunk was emptied: the resumed load must skip it
                    assert await asyncio.to_thread(
                        _wait_for_file_text,
                        os.path.join(util_zip.extraction_directory(zip_path), util_zip.STATE_FILE),
                        '"emptied"',
                    )
                    assert await asyncio.to_thread(_kill_shell_running, "mcp_zip_resumed")
                    state, messages = await follow(started["task_id"])
                    assert state["status"] == "completed", state["error"]
                    assert any("Resuming the load, attempt 2 of 4" in m["text"] for m in messages)
                    assert await count("mcp_zip_resumed.t") == 300000
                    assert not os.path.exists(util_zip.extraction_directory(zip_path))

                # a dry run dumps nothing, and writes no zip
                dry = os.path.join(allowed_temp_dir, f"dry{util_zip.ZIP_SUFFIX}")
                started = payload(await call("util.dump", {
                    "scope": "schemas", "connection_id": connection_id, "schemas": ["mcp_zip"],
                    "output_url": dry, "options": {"dryRun": True},
                }))
                state, _ = await follow(started["task_id"])
                assert state["status"] == "completed", state["error"]
                assert state["result"] == {"output_url": dry, "files": 0, "bytes": 0}
                assert not os.path.exists(dry) and not os.path.exists(util_zip.dump_directory(dry))

                # refusals, before any task
                for name, arguments, message in (
                    ("util.dump", {"scope": "schemas", "schemas": ["mcp_zip"], "output_url": zip_path},
                     "already exists"),
                    ("util.load_dump", {"url": zip_path, "options": {"progressFile": ""}}, "cannot be empty"),
                    ("util.load_dump", {"url": zip_path, "options": {"waitDumpTimeout": 5}}, "set by the tool"),
                    ("util.load_dump", {"url": "https://example.com/x" + util_zip.ZIP_SUFFIX}, "file on this machine"),
                    ("util.load_dump", {"url": os.path.join(allowed_temp_dir, "dir"), "extraction_budget_mb": 5}, "only for a dump"),
                ):
                    result = await call(name, {"connection_id": connection_id, **arguments})
                    assert result.is_error, name
                    assert message in str(helpers.tool_payload(result)), helpers.tool_payload(result)
            finally:
                for schema in ("mcp_zip", "mcp_zip_loaded", "mcp_zip_resumed"):
                    await sql(f"DROP SCHEMA IF EXISTS {schema}")
                await call("db.close", {"connection_id": connection_id})

    asyncio.run(_run())
