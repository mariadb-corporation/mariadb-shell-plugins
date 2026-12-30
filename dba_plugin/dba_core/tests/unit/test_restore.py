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

"""The restore action (lib/cluster/restore.py): options, finding the dump in
the history, output parsing, and runs on the fake container engine."""

# cSpell:ignore MariaDB

import json

import pytest

from dba_plugin.dba_core.lib import deployments, s3_targets
from dba_plugin.dba_core.lib.cluster import restore as restore_lib, shell_client
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import needs
from dba_plugin.dba_core.tests.fake_docker import docker, packages  # noqa: F401 - the fixtures
from dba_plugin.dba_core.tests.fake_server import serve
from dba_plugin.dba_core.tests.fixtures import AN_AGENT, clean_api_keys  # noqa: F401 - the fixture
from dba_plugin.dba_core.tests.unit.test_backup import DB, SECRET, _topology
from dba_plugin.dba_core.tests.unit.test_container_async import address, failed, run
from dba_plugin.dba_core.tests.unit.test_container_deployments import (  # noqa: F401 - the fixtures
    engine, files, node_containers)


def test_the_options_have_defaults():
    assert restore_lib.check_options({}) == {"s3_target": None, "prefix": None, "threads": 4, "replace": False,
                                             "users": False}
    assert restore_lib.check_options({"prefix": "/a/b/", "replace": True, "users": True, "threads": 2}) == {
        "s3_target": None, "prefix": "a/b", "threads": 2, "replace": True, "users": True}


@pytest.mark.parametrize("options, refusal", [
    ({"replace": "yes"}, "`replace` is true or false."),
    ({"users": 1}, "`users` is true or false."),
    ({"prefix": "a/../b"}, "`prefix` is the folder of the dump in the bucket"),
    ({"threads": 65}, "`threads` is a whole number from 1 to 64."),
    ({"schema": "x"}, "The restore takes no option `schema`."),
])
def test_what_the_options_refuse(options, refusal):
    with pytest.raises(DbaError, match=refusal):
        restore_lib.check_options(options)


def _record(prefix, set_name="main", target="default", status="succeeded", schemas=("shop",)):
    return {"action": "backup", "status": status, "finished": f"t-{prefix}",
            "backup": {"set": set_name, "s3_target": target, "prefix": prefix, "schema_names": list(schemas)}}


def test_the_newest_backup_of_the_set_is_the_default():
    records = [_record("failed", status="failed"), _record("other", set_name="second"),
               _record("nightly", target="nightly"), _record("newest"), _record("older")]
    assert restore_lib.find_dump(records, "main", None, None) == {
        "s3_target": "nightly", "prefix": "nightly", "schema_names": ["shop"], "backup_finished": "t-nightly"}
    assert restore_lib.find_dump(records, "main", "default", None)["prefix"] == "newest"
    # a named dump gets the schemas where the history knows it, else none
    assert restore_lib.find_dump(records, "main", None, "older")["schema_names"] == ["shop"]
    assert restore_lib.find_dump(records, "main", None, "elsewhere") == {
        "s3_target": "default", "prefix": "elsewhere", "schema_names": None}
    with pytest.raises(DbaError, match="The history holds no backup of `third` on this machine. Name the dump with "
                                       "`prefix`"):
        restore_lib.find_dump(records, "third", None, None)
    with pytest.raises(DbaError, match="no backup of `main` to the S3 target `weekly`"):
        restore_lib.find_dump(records, "main", "weekly", None)


def test_conflicts_are_unknown_without_the_backups_schemas():
    assert restore_lib.conflicts({"schema_names": ["shop", "crm"]}, ["crm", "hr"]) == ["crm"]
    assert restore_lib.conflicts({"schema_names": ["shop"]}, ["crm"]) == []
    assert restore_lib.conflicts({"schema_names": None}, ["crm"]) is None


def test_the_shell_output_gives_the_figures_or_the_error():
    lines = [{"info": "Loading DDL and Data from 'p' using 4 threads.\n"},
             {"info": "12 chunks (1.20K rows, 3.40 MB) for 3 tables in 2 schemas were loaded in 2 sec (avg "
                      "throughput 1.70 MB/s, 600.00 rows/s)\n"},
             {"info": "3 accounts were loaded\n"}, {"info": "Total duration: 3 sec\n"},
             {"info": "1 warnings were reported during the load.\n"}]
    output = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    assert restore_lib.parse(output) == {"tables": 3, "schemas": 2, "rows": "1.20K rows",
                                         "bytes_loaded": "3.40 MB", "accounts": 3, "duration": "3 sec", "warnings": 1}
    empty = [{"info": "No data loaded.\n"}, {"info": "Total duration: 0 sec\n"}]
    assert restore_lib.parse(b"".join(json.dumps(line).encode() + b"\n" for line in empty)) == {
        "schemas": 0, "tables": 0, "rows": "0 rows", "duration": "0 sec"}
    with pytest.raises(DbaError, match="The load failed: ERROR: Schema `shop` already contains"):
        restore_lib.parse(json.dumps({"error": "ERROR: Schema `shop` already contains a table named `t1`\n"}).encode())
    with pytest.raises(DbaError, match="The shell reported no load"):
        restore_lib.parse(b"nothing\n")


def test_the_deployments_own_accounts_are_never_loaded():
    options = {"threads": 4, "users": True, "replace": False}
    argv = restore_lib.argv("10.0.0.2", "p", {"bucket": "b", "region": "r"}, options, False)
    [exclude] = [a for a in argv if a.startswith("--excludeUsers:json=")]
    assert set(json.loads(exclude.split("=", 1)[1])) >= {"root", "mysql", "dba_replication", "dba_restore",
                                                          "mariadb_dba_monitor"}
    assert "--loadUsers:bool=true" in argv and "--dropExistingObjects:bool=true" not in argv
    argv = restore_lib.argv("10.0.0.2", "p", {"bucket": "b", "region": "r"}, {**options, "users": False}, False)
    assert "--loadUsers:bool=false" in argv and not [a for a in argv if a.startswith("--excludeUsers")]


def test_readers_behind_share_one_deadline(monkeypatch):
    from dba_plugin.dba_core.lib.cluster import client_run

    clock, waited = [0.0], []

    def wait(stages, access, name, until, what, seconds):
        waited.append((name, seconds))
        clock[0] += seconds   # it waited all the time it got, in vain
        raise DbaError(f"{access.node['name']} is behind.")

    monkeypatch.setattr(client_run, "wait", wait)
    monkeypatch.setattr(client_run.time, "monotonic", lambda: clock[0])
    readers = [type("Access", (), {"node": {"name": name}})() for name in ("db-2", "db-3")]
    behind = client_run.wait_all(None, readers, "Wait until {} applied the load", None, "apply the load", 600)
    assert waited == [("Wait until db-2 applied the load", 600), ("Wait until db-3 applied the load", 1.0)]
    assert behind == ["db-2 is behind.", "db-3 is behind."]


def test_vms_get_the_restore_later():
    refused = needs.refusal("restore", vendor="hetzner", kind="async", capabilities={"node_access"})
    assert refused.kind == needs.NOT_YET


# --- On containers ---------------------------------------------------------------------------


@pytest.fixture
def target(clean_api_keys):  # noqa: F811
    return s3_targets.store_target("default", "shop-backups", "AKIAEXAMPLE", SECRET, endpoint="http://s3.lan:7070")


@pytest.fixture
def backed_up(engine, tmp_path, files, target):
    """An async set holding `shop` on every member, backed up to
    shop/first."""
    topology = _topology(tmp_path, "async")
    servers = serve(engine)
    run("deploy", topology, files)
    for name in DB:
        servers[name].user_data = ["shop"]
    run("backup", topology, files, options={"prefix": "shop/first"})
    return topology, servers


def _lose(servers, schema="shop"):
    for server in servers.values():
        server.user_data = [name for name in server.user_data if name != schema]


def test_the_newest_backup_is_loaded_into_the_writer_and_reaches_the_replicas(engine, backed_up, files):
    topology, servers = backed_up
    _lose(servers)
    result = run("restore", topology, files)
    assert result["restore"] == {
        "set": "main", "writer": DB[0], "s3_target": "default", "bucket": "shop-backups",
        "endpoint": "http://s3.lan:7070", "prefix": "shop/first", "url": "s3://shop-backups/shop/first", "tls": True,
        "replace": False, "users": False, "tables": 1, "schemas": 1, "rows": "2 rows", "bytes_loaded": "17 bytes",
        "duration": "1 sec", "warnings": 0}
    assert result["summary"] == ("s3://shop-backups/shop/first loaded into `main` on shop-local-db-1: 1 schemas, "
                                 "1 tables, 2 rows. `shop/local` is ok.")
    [load] = servers.loads
    assert load == {"host": address(engine, DB[0]), "prefix": "shop/first", "bucket": "shop-backups",
                    "endpoint": "http://s3.lan:7070", "tls": True, "threads": 4, "users": False,
                    "exclude_users": None, "replace": False, "progress": "load-progress.json",
                    "credentials": f"[default]\naws_access_key_id = AKIAEXAMPLE\n"
                                   f"aws_secret_access_key = {SECRET}\n".encode()}
    assert [s["name"] for s in result["stages"]] == [
        "Prepare the restore client", "Read the deployment's certificate authority",
        f"Create the account `dba_restore` on {DB[0]}", f"Wait until {DB[1]} has the account `dba_restore`",
        f"Wait until {DB[2]} has the account `dba_restore`", f"Load s3://shop-backups/shop/first into main on {DB[0]}",
        f"Drop the account `dba_restore` on {DB[0]}", f"Wait until {DB[1]} applied the load",
        f"Wait until {DB[2]} applied the load"]
    for name in DB:
        assert servers[name].loaded == {"shop": "shop/first"}
        assert ("dba_restore", "%") not in servers[name].users
    assert not [c for c in node_containers(engine) if "-shell-" in c], "the client containers are removed"
    assert SECRET not in json.dumps(result)
    [record] = [r for r in deployments.get_deployment(topology, "local", detail="history", store=files)["records"]
                if r["action"] == "restore"]
    assert record["status"] == "succeeded" and record["restore"] == result["restore"]


def test_the_backup_records_the_schemas_it_dumped(engine, backed_up, files):
    topology, _ = backed_up
    [record] = [r for r in deployments.get_deployment(topology, "local", detail="history", store=files)["records"]
                if r["action"] == "backup"]
    assert record["backup"]["schema_names"] == ["shop"]


def test_schemas_the_set_holds_are_refused_before_the_task_without_replace(engine, backed_up, files):
    topology, servers = backed_up
    with pytest.raises(DbaError, match=r"`main` holds tables in `shop` already, which the dump in "
                                       r"s3://shop-backups/shop/first holds too\. To drop the dump's objects there "
                                       r"and load them again, give the option `replace`\."):
        deployments.run_action("restore", topology, "local", store=files)
    assert servers.loads == []


def test_replace_asks_naming_the_schemas_and_drops_them(engine, backed_up, files):
    topology, servers = backed_up
    asked = []
    result = run("restore", topology, files, options={"replace": True},
                 ask=lambda question: asked.append(question) or True)
    assert asked == ["Restoring s3://shop-backups/shop/first into `main` in `shop/local` drops the objects of the "
                     "dump in `shop` and loads them again from the dump; what they hold now is lost. Run it?"]
    assert result["restore"]["replace"] is True and servers.loads[0]["replace"] is True
    assert ", replacing the objects it had already:" in result["summary"]


def test_an_agents_replace_is_asked_once(engine, backed_up, files):
    topology, _ = backed_up
    asked = []
    run("restore", topology, files, options={"replace": True}, caller=AN_AGENT,
        ask=lambda question: asked.append(question) or True)
    assert len(asked) == 1, asked


def test_replace_without_a_yes_does_nothing(engine, backed_up, files):
    topology, servers = backed_up
    with pytest.raises(DbaError, match="The user did not confirm it. Nothing was done."):
        deployments.run_action("restore", topology, "local", store=files, options={"replace": True},
                               ask=lambda question: False)
    with pytest.raises(DbaError, match="This needs the user's confirmation, which cannot be asked here."):
        deployments.run_action("restore", topology, "local", store=files, options={"replace": True})
    assert servers.loads == []


def test_replace_where_nothing_clashes_asks_nobody(engine, backed_up, files):
    topology, servers = backed_up
    _lose(servers)
    result = run("restore", topology, files, options={"replace": True}, caller=AN_AGENT)
    assert result["restore"]["replace"] is True


def test_a_dump_the_history_does_not_know_is_loaded_and_the_shell_refuses_what_clashes(engine, backed_up, files):
    topology, servers = backed_up
    servers.dumps.append({**servers.dumps[0], "prefix": "elsewhere/copy", "schemas": ["shop"]})
    # the schemas are not known before the task, so the shell's own check refuses them
    error = failed("restore", topology, files, options={"prefix": "elsewhere/copy"})
    assert error.startswith("The load failed: ERROR: Schema `shop` already contains a table named `t1`")
    for name in DB:
        servers[name].sync()
        assert ("dba_restore", "%") not in servers[name].users
    # with replace, the question cannot name them
    asked = []
    run("restore", topology, files, options={"prefix": "elsewhere/copy", "replace": True},
        ask=lambda question: asked.append(question) or True)
    assert "drops every object of the dump that it holds already" in asked[0]


def test_users_are_loaded_only_when_asked_for_without_the_deployments_own(engine, backed_up, files):
    topology, servers = backed_up
    _lose(servers)
    result = run("restore", topology, files, options={"users": True})
    assert result["restore"]["accounts"] == 3 and ", 3 accounts." in result["summary"]
    assert servers.loads[0]["users"] is True
    assert "dba_replication" in servers.loads[0]["exclude_users"]


def test_a_failed_load_drops_the_account_and_says_what_failed(engine, backed_up, files, monkeypatch):
    topology, servers = backed_up
    _lose(servers)
    real = shell_client.create_account
    monkeypatch.setattr(shell_client, "create_account",
                        lambda access, user, password, *args: real(access, user, "another password", *args))
    error = failed("restore", topology, files)
    assert error == ("The load failed: DBError 1045 (28000): Access denied for user 'dba_restore'@'"
                     f"{address(engine, DB[0])}' (using password: YES) (exit code 1)")
    for name in DB:
        servers[name].sync()
        assert ("dba_restore", "%") not in servers[name].users


def test_a_set_without_a_backup_in_the_history_is_refused(engine, tmp_path, files, target):
    topology = _topology(tmp_path, "async")
    serve(engine)
    run("deploy", topology, files)
    with pytest.raises(DbaError, match="The history holds no backup of `main` on this machine."):
        deployments.run_action("restore", topology, "local", store=files)


def test_a_galera_set_is_loaded_into_its_writer(engine, tmp_path, files, target):
    topology = _topology(tmp_path, "galera")
    servers = serve(engine)
    run("deploy", topology, files)
    servers.dumps.append({"bucket": "shop-backups", "prefix": "p", "schemas": ["shop"]})
    result = run("restore", topology, files, options={"prefix": "p"})
    assert result["restore"]["writer"] == DB[0] and servers.loads[0]["host"] == address(engine, DB[0])
    for name in DB:
        assert servers[name].loaded == {"shop": "p"}


def test_the_restore_is_of_the_change_class_and_on_a_set_only(engine, backed_up, files):
    topology, _ = backed_up
    assert needs.need("restore").policy == "change"
    with pytest.raises(DbaError, match="`restore` applies to a set, not to a node."):
        deployments.run_action("restore", topology, "local", node=DB[0], store=files)
