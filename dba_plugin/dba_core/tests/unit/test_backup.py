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

"""The backup action (lib/cluster/backup.py) and its S3 targets
(lib/s3_targets.py): options, output parsing, the secret store, and runs on
the fake container engine."""

# cSpell:ignore MariaDB

import datetime
import json

import pytest

from dba_plugin.dba_core.lib import api_keys, deployments, s3_targets
from dba_plugin.dba_core.lib.cluster import backup as backup_lib, shell_client
from dba_plugin.dba_core.lib.container import images
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import document as doc_lib, needs
from dba_plugin.dba_core.tests.fake_docker import docker, packages  # noqa: F401 - the fixtures
from dba_plugin.dba_core.tests.fake_server import serve
from dba_plugin.dba_core.tests.fixtures import clean_api_keys, task_ended  # noqa: F401 - the fixture
from dba_plugin.dba_core.tests.unit.test_container_async import address, failed, run
from dba_plugin.dba_core.tests.unit.test_container_deployments import (  # noqa: F401 - the fixtures
    engine, files, node_containers)

DB = [f"shop-local-db-{i}" for i in (1, 2, 3)]
SECRET = "a-secret-access-key"


def test_the_options_have_defaults():
    assert backup_lib.check_options({}) == {"s3_target": None, "prefix": None, "threads": 4}
    assert backup_lib.check_options({"s3_target": " nightly ", "prefix": "/shop/2026/", "threads": 8}) == {
        "s3_target": "nightly", "prefix": "shop/2026", "threads": 8}


@pytest.mark.parametrize("options, refusal", [
    ({"prefix": "a/../b"}, "`prefix` is the folder of the dump in the bucket"),
    ({"prefix": "a//b"}, "`prefix` is the folder"),
    ({"prefix": "a b"}, "`prefix` is the folder"),
    ({"prefix": 3}, "`prefix` is the folder"),
    ({"threads": 0}, "`threads` is a whole number from 1 to 64."),
    ({"s3_target": ""}, "`s3_target` is the name of a stored S3 target."),
    ({"bucket": "b"}, "The backup takes no option `bucket`."),
])
def test_what_the_options_refuse(options, refusal):
    with pytest.raises(DbaError, match=refusal):
        backup_lib.check_options(options)


def test_a_run_gets_a_folder_of_its_own():
    now = datetime.datetime(2026, 12, 27, 9, 5, 7, tzinfo=datetime.timezone.utc)
    assert backup_lib.default_prefix("shop/local", "main", now) == "shop-local/main/20261227T090507Z"


def test_the_shell_output_gives_the_figures_or_the_error():
    lines = [{"info": "Locking instance for backup\n"}, {"status": "Schemas dumped: 1\n"},
             {"status": "Tables dumped: 3\n"}, {"status": "Rows written: 2\n"},
             {"status": "Bytes written: 17 bytes\n"}, {"status": "Dump duration: 00:00:01s\n"}]
    output = b"Cannot set LC_ALL\n" + b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    assert backup_lib.parse(output) == {"schemas": 1, "tables": 3, "rows": 2, "bytes_written": "17 bytes",
                                        "duration": "00:00:01s"}
    with pytest.raises(DbaError, match="The dump failed: Bucket 'b' does not exist"):
        backup_lib.parse(json.dumps({"error": "Bucket 'b' does not exist\n"}).encode())
    with pytest.raises(DbaError, match="The shell reported no dump"):
        backup_lib.parse(b"nothing\n")


def test_vms_get_the_backup_later():
    refused = needs.refusal("backup", vendor="hetzner", kind="async", capabilities={"node_access"})
    assert refused.kind == needs.NOT_YET
    assert refused.reason == "it needs a client apart from the servers, which a later version brings to this target"


# --- S3 targets ------------------------------------------------------------------------------


def test_a_target_is_stored_listed_read_and_deleted_without_showing_its_secret(clean_api_keys):  # noqa: F811
    stored = s3_targets.store_target("nightly", "shop-backups", "AKIAEXAMPLE", SECRET, endpoint="http://s3.lan:7070/",
                                     context=api_keys.CONTEXT_MCP)
    assert stored == {"name": "nightly", "bucket": "shop-backups", "region": "us-east-1",
                      "endpoint": "http://s3.lan:7070", "access_key_id": "AKIAEXAMPLE"}
    assert s3_targets.list_targets(api_keys.CONTEXT_MCP) == [stored]
    assert s3_targets.list_targets(api_keys.CONTEXT_GUI) == [], "the contexts are apart"
    assert s3_targets.read_target("nightly", api_keys.CONTEXT_MCP)["secret_access_key"] == SECRET
    assert s3_targets.delete_target("nightly", api_keys.CONTEXT_MCP)
    assert not s3_targets.delete_target("nightly", api_keys.CONTEXT_MCP)
    with pytest.raises(DbaError, match="No S3 target `nightly` is stored. The user stores one with `mariadb-shell -- "
                                       "mcp setup --setDbaS3Target=nightly"):
        s3_targets.read_target("nightly", api_keys.CONTEXT_MCP)


@pytest.mark.parametrize("bucket, region, endpoint, refusal", [
    ("A_Bucket", None, None, "'A_Bucket' is no S3 bucket name"),
    ("ab", None, None, "'ab' is no S3 bucket name"),
    ("backups", "EU Central", None, "'EU Central' is no S3 region"),
    ("backups", None, "ftp://s3.lan", "'ftp://s3.lan' is no S3 endpoint"),
    ("backups", None, "https://key:secret@s3.lan", "is no S3 endpoint"),
])
def test_what_a_target_refuses(bucket, region, endpoint, refusal):
    with pytest.raises(DbaError, match=refusal):
        s3_targets.check_target("nightly", bucket, region, endpoint)


# --- On containers ---------------------------------------------------------------------------


def _topology(tmp_path, kind, tls=None):
    folder = tmp_path / "shop"
    folder.mkdir()
    path = str(folder / "shop.topology.json")
    document = doc_lib.new_document("shop", "11.8", kind=kind, nodes=3)
    if tls:
        document["design"]["sets"]["main"]["tls"] = tls
    doc_lib.save(path, document)
    return path


@pytest.fixture
def target(clean_api_keys):  # noqa: F811
    return s3_targets.store_target("default", "shop-backups", "AKIAEXAMPLE", SECRET, endpoint="http://s3.lan:7070")


@pytest.fixture
def async_set(engine, tmp_path, files):
    topology = _topology(tmp_path, "async")
    servers = serve(engine)
    run("deploy", topology, files)
    return topology, servers


def test_an_async_set_is_dumped_from_a_replica_to_its_target(engine, async_set, files, target):
    topology, servers = async_set
    servers[DB[1]].user_data = ["shop"]   # what the dump reads
    result = run("backup", topology, files, options={"prefix": "shop/first"})
    assert result["backup"] == {
        "set": "main", "source": DB[1], "from_writer": False, "s3_target": "default", "bucket": "shop-backups",
        "endpoint": "http://s3.lan:7070", "prefix": "shop/first", "url": "s3://shop-backups/shop/first", "tls": True,
        "schema_names": ["shop"], "schemas": 1, "tables": 1, "rows": 2, "bytes_written": "17 bytes", "duration": "00:00:01s"}
    assert result["summary"] == ("`main` dumped from shop-local-db-2 to s3://shop-backups/shop/first: 1 schemas, "
                                 "1 tables, 2 rows, 17 bytes. `shop/local` is ok.")
    [dump] = servers.dumps
    assert dump == {"host": address(engine, DB[1]), "prefix": "shop/first", "bucket": "shop-backups",
                    "endpoint": "http://s3.lan:7070", "tls": True, "threads": 4,
                    "credentials": f"[default]\naws_access_key_id = AKIAEXAMPLE\n"
                                   f"aws_secret_access_key = {SECRET}\n".encode(), "schemas": ["shop"]}
    assert [s["name"] for s in result["stages"]] == [
        "Prepare the backup client", "Read the deployment's certificate authority",
        f"Create the account `dba_backup` on {DB[0]}", f"Wait until {DB[1]} has the account `dba_backup`",
        f"Dump main from {DB[1]} to s3://shop-backups/shop/first", f"Drop the account `dba_backup` on {DB[0]}"]
    for name in DB:
        servers[name].sync()
        assert ("dba_backup", "%") not in servers[name].users
    assert [i for i in engine.images if i.startswith(images.CLIENT_REPOSITORY + ":shell-26.12.2-")]
    assert not [c for c in node_containers(engine) if "-shell-" in c], "the client containers are removed"
    assert SECRET not in json.dumps(result), "the secret is in no result"

    [record] = [r for r in deployments.get_deployment(topology, "local", detail="history", store=files)["records"]
                if r["action"] == "backup"]
    assert record["status"] == "succeeded" and record["backup"] == result["backup"]
    assert SECRET not in json.dumps(record)


def test_a_run_without_a_prefix_gets_one_of_its_own(engine, async_set, files, target):
    topology, servers = async_set
    result = run("backup", topology, files)
    assert result["backup"]["prefix"].startswith("shop-local/main/2")
    assert servers.dumps[0]["prefix"] == result["backup"]["prefix"]


def test_a_set_without_a_replica_is_dumped_from_its_writer(engine, async_set, files, target):
    topology, servers = async_set
    for name in DB[1:]:
        servers[name].replicating = False
    result = run("backup", topology, files, options={"prefix": "p"})
    assert (result["backup"]["source"], result["backup"]["from_writer"]) == (DB[0], True)
    assert "(the writer, as no other member serves reads)" in result["summary"]
    assert not [s for s in result["stages"] if s["name"].startswith("Wait until")]


def test_a_failed_dump_drops_the_account_and_says_what_failed(engine, async_set, files, target, monkeypatch):
    topology, servers = async_set
    real = shell_client.create_account
    monkeypatch.setattr(shell_client, "create_account",
                        lambda access, user, password, *args: real(access, user, "another password", *args))
    error = failed("backup", topology, files, options={"prefix": "p"})
    assert error == ("The dump failed: DBError 1045 (28000): Access denied for user 'dba_backup'@'"
                     f"{address(engine, DB[1])}' (using password: YES) (exit code 1)")
    for name in DB:
        servers[name].sync()
        assert ("dba_backup", "%") not in servers[name].users
    [record] = [r for r in deployments.get_deployment(topology, "local", detail="history", store=files)["records"]
                if r["action"] == "backup"]
    assert record["status"] == "failed" and "backup" not in record


def test_a_cancel_after_the_dump_keeps_where_it_went(engine, async_set, files, target, monkeypatch):
    from mysqlsh import task_manager

    topology, servers = async_set
    real = backup_lib._dump

    def dump_then_cancel(*args, **kwargs):
        figures = real(*args, **kwargs)
        for task in task_manager.list_tasks():
            if task.status not in task_manager.FINISHED_STATES:
                task.cancel()
        return figures

    monkeypatch.setattr(backup_lib, "_dump", dump_then_cancel)
    snapshot = task_ended(deployments.change_deployment("backup", topology, "local", store=files,
                                                        options={"prefix": "p"}))
    # the task manager calls it cancelled, as asked; the result says where the dump went all the same
    assert snapshot["status"] == task_manager.CANCELLED
    result = snapshot["result"]
    assert result["backup"]["url"] == "s3://shop-backups/p"
    assert result["backup"]["note"] == "The task was cancelled after the dump had finished."
    for name in DB:
        servers[name].sync()
        assert ("dba_backup", "%") not in servers[name].users
    [record] = [r for r in deployments.get_deployment(topology, "local", detail="history", store=files)["records"]
                if r["action"] == "backup"]
    assert record["status"] == "succeeded" and record["backup"]["url"] == "s3://shop-backups/p"


def test_a_set_without_tls_is_dumped_without_it(engine, tmp_path, files, target):
    topology = _topology(tmp_path, "async", tls="off")
    servers = serve(engine)
    run("deploy", topology, files)
    result = run("backup", topology, files, options={"prefix": "p"})
    assert result["backup"]["tls"] is False and servers.dumps[0]["tls"] is False
    assert [s["status"] for s in result["stages"] if s["name"] == "Read the deployment's certificate authority"] == [
        "skipped"]


def test_a_galera_set_is_dumped_from_a_member_that_takes_no_writes(engine, tmp_path, files, target):
    topology = _topology(tmp_path, "galera")
    servers = serve(engine)
    run("deploy", topology, files)
    result = run("backup", topology, files, options={"prefix": "p"})
    assert (result["backup"]["source"], result["backup"]["from_writer"]) == (DB[1], False)
    assert servers.dumps[0]["host"] == address(engine, DB[1])


def test_a_backup_without_a_stored_target_is_refused_before_the_task(engine, async_set, files, clean_api_keys):  # noqa: F811
    topology, servers = async_set
    with pytest.raises(DbaError, match="No S3 target `nightly` is stored. Store one with dba.set.s3Target"):
        deployments.change_deployment("backup", topology, "local", store=files, options={"s3_target": "nightly"})
    assert servers.dumps == []


def test_a_set_without_a_writer_is_refused_before_the_task(engine, async_set, files, target):
    topology, servers = async_set
    for name in DB:
        servers[name].variables["read_only"] = "1"
    with pytest.raises(DbaError, match="No member of `main` takes writes: start the set, or deploy, first."):
        deployments.change_deployment("backup", topology, "local", store=files)


def test_the_backup_is_on_a_set_only(engine, async_set, files, target):
    topology, _ = async_set
    with pytest.raises(DbaError, match="`backup` applies to a set, not to a node."):
        deployments.change_deployment("backup", topology, "local", node=DB[0], store=files)
