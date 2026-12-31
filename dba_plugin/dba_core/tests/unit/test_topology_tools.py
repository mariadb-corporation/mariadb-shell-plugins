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

"""Tests for what the five topology tools do: edits, the options, the store,
the policy and the functions in deployments.py."""

# cSpell:ignore mysqlsh MariaDB garbd jsonl

import ast
import copy
import json
import os
import subprocess
import sys

import pytest

from dba_plugin.dba_core.lib import deployments, policy as policy_lib, server_packages, store as store_lib
from dba_plugin.dba_core.lib.cluster import galera_set
from dba_plugin.dba_core.lib.deployments import NotOffered
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.policy import Caller, DefaultPolicy, PolicyRefusal, PolicyRequest
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.lib.topology import options as options_lib
from dba_plugin.dba_core.lib.topology.edits import EditError, apply_edits
from dba_plugin.dba_core.tests.fixtures import AN_AGENT


def base() -> dict:
    """A topology with two groups, a cloud target and figures of both views."""
    document = doc_lib.new_document("shop", "11.8")
    document["design"]["groups"]["db2"] = {"components": ["mariadb"], "count": 1, "set": "main"}
    document["design"]["components"]["agent"] = {"interval": 60, "collectors": ["node"]}
    document["targets"]["test"] = {
        "vendor": "hetzner", "location": "fsn1", "network": "10.0.0.0/24",
        "groups": {"db": {"size": "cx22", "volume": 40}, "db2": {"size": "cx22"}},
    }
    document["layouts"]["logical"]["figures"] = {
        "group:db": {"left": 1, "top": 1}, "node:db-1": {"left": 2, "top": 2},
        "component:db-1/mariadb": {"left": 3, "top": 3}, "group:db2": {"left": 4, "top": 4},
        "set:main": {"left": 5, "top": 5},
    }
    document["layouts"]["physical"]["test"] = {"figures": {"node:db-2": {"left": 6, "top": 6}}}
    return document


# --- Edits -------------------------------------------------------------------------


def test_an_edit_merges_and_null_removes():
    before = base()
    after = apply_edits(before, [
        {"op": "set_group", "group": "db", "count": 5},
        {"op": "set_target", "target": "test", "settings": {"groups": {"db": {"size": "cx32", "volume": None}}}},
        {"op": "set_component", "component": "agent", "settings": {"interval": None}},
    ])
    assert after["design"]["groups"]["db"]["count"] == 5
    assert after["targets"]["test"]["groups"] == {"db": {"size": "cx32"}, "db2": {"size": "cx22"}}
    assert after["design"]["components"]["agent"] == {"collectors": ["node"]}
    assert before == base(), "the document given is never changed"


def test_edits_are_all_or_nothing():
    with pytest.raises(EditError, match=r"Edit 2 \(`add_group`\): The topology already has a group `db`"):
        apply_edits(base(), [{"op": "set_group", "group": "db", "count": 5},
                             {"op": "add_group", "group": "db", "count": 1, "components": ["mariadb"]}])


def test_renaming_a_group_renames_its_target_settings_and_figures():
    after = apply_edits(base(), [{"op": "rename_group", "group": "db", "new_name": "data"}])
    assert set(after["design"]["groups"]) == {"data", "db2"}
    assert set(after["targets"]["test"]["groups"]) == {"data", "db2"}
    assert set(after["layouts"]["logical"]["figures"]) == {
        "group:data", "node:data-1", "component:data-1/mariadb", "group:db2", "set:main"}
    assert set(after["layouts"]["physical"]["test"]["figures"]) == {"node:data-2"}


def test_removing_a_group_removes_its_target_settings_and_figures():
    after = apply_edits(base(), [{"op": "remove_group", "group": "db"}])
    assert set(after["targets"]["test"]["groups"]) == {"db2"}
    assert set(after["layouts"]["logical"]["figures"]) == {"group:db2", "set:main"}
    assert after["layouts"]["physical"]["test"]["figures"] == {}


@pytest.mark.parametrize("edit, message", [
    ({"op": "set_set", "set": "main", "kind": "async"}, "The `kind` of the set `main` cannot change"),
    ({"op": "set_group", "group": "db", "set": "other"}, "The set of the group `db` cannot change"),
    ({"op": "rename_group", "group": "db", "new_name": "data"}, "The name of the group `db` cannot change"),
    ({"op": "rename_target", "target": "test", "new_name": "prod"}, "The name of the target `test`"),
    ({"op": "remove_target", "target": "test"}, "is deployed. Delete its deployment first"),
    ({"op": "set_target", "target": "test", "settings": {"location": "nbg1"}}, "The `location` of the target"),
])
def test_what_a_deployment_fixes(edit, message):
    with pytest.raises(EditError, match=message):
        apply_edits(base(), [edit], deployed={"test"})


def test_a_deployment_fixes_only_its_own_target():
    after = apply_edits(base(), [{"op": "remove_target", "target": "local"},
                                 {"op": "set_target", "target": "test", "settings": {"groups": {"db": {"size": "cx32"}}}}],
                        deployed={"test"})
    assert set(after["targets"]) == {"test"}


def test_a_series_does_not_go_back():
    with pytest.raises(EditError, match="cannot go from 11.8 back to 10.11"):
        apply_edits(base(), [{"op": "set_set", "set": "main", "version": "10.11"}])
    assert apply_edits(base(), [{"op": "set_set", "set": "main", "version": "12.3"}])["design"]["sets"]["main"][
        "version"] == "12.3"


@pytest.mark.parametrize("edit, message", [
    ({"op": "add_set", "set": "dr"}, "reserved for a later version"),
    ({"op": "drop_everything"}, "is no edit"),
    ({"op": "set_group", "group": "db", "colour": "red"}, "not `colour`"),
    ({"op": "set_group", "group": "db"}, "needs at least one of"),
    ({"op": "remove_group"}, "needs `group`"),
    ({"op": "set_group", "group": "nope", "count": 1}, "has no group `nope`. It has: `db`, `db2`"),
    ({"op": "set_layout", "view": "physical", "figures": {}}, "name the `target`"),
    ({"op": "set_layout", "view": "logical", "target": "test", "figures": {}}, "leave out `target`"),
    ("set_group", "is a JSON object with `op`"),
])
def test_edits_that_are_refused(edit, message):
    with pytest.raises(EditError, match=message):
        apply_edits(base(), [edit])


def test_layouts_and_ssh_keys():
    after = apply_edits(base(), [
        {"op": "set_layout", "view": "logical", "figures": {"set:main": None, "clients": {"left": 0, "top": 0}}},
        {"op": "set_ssh_key", "name": "anna", "public_key": "ssh-ed25519 AAAA anna"},
        {"op": "set_ssh_key", "name": "anna", "public_key": None},
    ])
    assert "set:main" not in after["layouts"]["logical"]["figures"]
    assert after["layouts"]["logical"]["figures"]["clients"] == {"left": 0, "top": 0}
    assert after["design"]["ssh_keys"] == {}


def test_a_broken_section_is_named():
    document = base()
    document["design"]["groups"] = []
    with pytest.raises(EditError, match="`design.groups` in the file is no JSON object"):
        apply_edits(document, [{"op": "set_group", "group": "db", "count": 2}])


# --- Options -----------------------------------------------------------------------


def test_the_options_say_what_is_offered_yet():
    answer = options_lib.options()
    assert answer["download_key"] is False
    assert answer["package_sources"]["enterprise"] == {"needs_download_key": True, "usable": False,
                                                      "versions": []}
    assert answer["package_sources"]["community"]["versions"] == []
    assert answer["actions"]["switchover"]["available"] is True
    assert answer["actions"]["set_collection"]["available_scopes"] == ["deployment", "set", "node"]
    assert answer["actions"]["upgrade"]["available"] is True
    assert answer["actions"]["failover"]["kinds"] == ["async", "galera"]
    assert "break_lock" in answer["actions"]["deploy"]["options"]
    assert answer["edits"]["add_set"] == {"reserved": True}
    location = answer["vendors"]["hetzner"]["settings"]["location"]
    assert location["key"] == "location" and location["required"] is True and location["position"] == 2
    assert answer["components"]["agent"]["needs"]["any_of"] == ["monitoring"]


# --- Store -------------------------------------------------------------------------


@pytest.fixture
def files(tmp_path):
    """This machine's store, in a folder of the test's own."""
    return store_lib.FileStore(str(tmp_path / "deployments.json"))


@pytest.fixture
def project(tmp_path):
    """A topology file in a folder of its own."""
    folder = tmp_path / "shop"
    folder.mkdir()
    path = str(folder / "shop.topology.json")
    doc_lib.save(path, base())
    return path


def _record(path, target="test", revision="0" * 16):
    return {"topology": "shop", "target": target, "vendor": "hetzner", "project": "shop-test",
            "design_revision": revision, "topology_path": path}


def test_records(files, project):
    files.put_record("dp-00000001", _record(project))
    assert files.get_record("dp-00000001")["deployment_id"] == "dp-00000001"
    assert [r["target"] for r in files.list_records()] == ["test"]
    files.delete_record("dp-00000001")
    assert files.list_records() == [] and files.get_record("dp-00000001") is None


def test_an_unchanged_record_is_not_written_again(files, project):
    files.put_record("dp-00000001", _record(project))
    written = os.stat(files.records_path).st_mtime_ns
    os.utime(files.records_path, ns=(written - 10**9, written - 10**9))
    files.put_record("dp-00000001", _record(project))
    assert os.stat(files.records_path).st_mtime_ns == written - 10**9


def test_history_is_newest_first_and_capped(files, project, monkeypatch):
    monkeypatch.setattr(store_lib, "HISTORY_LIMIT", 3)
    files.put_record("dp-1", _record(project))
    files.put_record("dp-2", _record(project, "local"))
    ids = [files.append_history("dp-1", {"action": "restart", "n": n}) for n in range(5)]
    files.append_history("dp-2", {"action": "deploy"})
    assert ids == [f"op-00000{n}" for n in range(1, 6)]
    assert os.path.exists(project.replace(".topology.json", ".topology.history.jsonl"))
    assert [r["n"] for r in files.list_history("dp-1")] == [4, 3, 2]
    assert [r["n"] for r in files.list_history("dp-1", before="op-000005", limit=1)] == [3]
    files.update_history("dp-1", "op-000005", {"status": "succeeded"})
    assert files.list_history("dp-1", limit=1)[0]["status"] == "succeeded"
    with pytest.raises(store_lib.StoreError, match="no history record op-000001"):
        files.update_history("dp-1", "op-000001", {})
    with pytest.raises(store_lib.StoreError, match="no deployment dp-9 on this machine"):
        files.append_history("dp-9", {})


# A process of its own working on a store's lock: renewing it many times,
# each renewal slowed down between reading the lock and writing it, or
# taking it over after a pause.
_LOCK_WORKER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from dba_plugin.dba_core.lib import lock_file, store
files = store.FileStore(sys.argv[2])
if sys.argv[3] == "renew":
    dumps = lock_file.dumps
    lock_file.dumps = lambda value: (time.sleep(0.002), dumps(value))[1]
    for n in range(int(sys.argv[4])):
        files.update_lock("dp-1", "a", {"expires": "2000-01-01T00:00:00Z", "n": n})
elif sys.argv[3] == "release":
    time.sleep(float(sys.argv[4]))
    dumps = lock_file.dumps
    lock_file.dumps = lambda value: (time.sleep(0.3), dumps(value))[1]
    files.release_lock("dp-1", "a")
else:
    time.sleep(float(sys.argv[4]))
    files.take_lock("dp-1", {"token": "b", "expires": "2999-01-01T00:00:00Z"})
"""


def _lock_workers(files, *jobs):
    """Runs the lock workers side by side, each a process of its own, until they end."""
    import dba_plugin
    root = os.path.dirname(os.path.dirname(os.path.abspath(dba_plugin.__file__)))
    workers = [subprocess.Popen([sys.executable, "-I", "-c", _LOCK_WORKER, root, files.records_path, *job],
                                stderr=subprocess.PIPE, text=True) for job in jobs]
    for worker in workers:
        _, errors = worker.communicate(timeout=60)
        assert worker.returncode == 0, errors


def _fresh_lock(files, token="a", expires="2000-01-01T00:00:00Z"):
    files.take_lock("dp-1", {"token": token, "expires": expires}, break_lock=True)


def test_a_renewal_in_another_process_never_writes_over_a_takeover(files):
    for _ in range(5):
        _fresh_lock(files)
        _lock_workers(files, ("renew", "100"), ("take", "0.1"))
        assert files.get_lock("dp-1")["token"] == "b", "the renewal of the lock taken over was written"


def test_a_release_in_another_process_never_removes_a_takeover(files):
    for _ in range(3):
        _fresh_lock(files)
        # the release reads the lock, then the takeover moves it, then the release writes
        _lock_workers(files, ("release", "0"), ("take", "0.15"))
        assert files.get_lock("dp-1")["token"] == "b", "the lock taken over was removed"


def test_a_lock_is_renewed_and_released_by_its_holder_only(files):
    _fresh_lock(files, expires="2999-01-01T00:00:00Z")
    files.update_lock("dp-1", "other", {"expires": "2000-01-01T00:00:00Z"})
    files.release_lock("dp-1", "other")
    assert files.get_lock("dp-1") == {"token": "a", "expires": "2999-01-01T00:00:00Z"}
    files.update_lock("dp-1", "a", {"task_id": "a-longer-task-id"})
    files.update_lock("dp-1", "a", {"task_id": None})
    assert files.get_lock("dp-1") == {"token": "a", "expires": "2999-01-01T00:00:00Z", "task_id": None}, \
        "a shorter lock is padded, not cut"
    files.release_lock("dp-1", "a")
    assert files.get_lock("dp-1") is None
    assert os.listdir(os.path.dirname(files._lock_path("dp-1"))) == ["dp-1.lock"], "left marked released"
    files.update_lock("dp-1", "a", {"task_id": "t"})
    files.release_lock("dp-1", "a")
    assert files.get_lock("dp-1") is None


def test_a_released_lock_is_no_lock(files):
    _fresh_lock(files, expires="2999-01-01T00:00:00Z")
    path = files._lock_path("dp-1")
    with open(path, "r+", encoding="utf-8") as f:
        lock = json.load(f)
        f.seek(0)
        f.write(json.dumps({**lock, "released": True, "expires": "2000-01-01T00:00:00Z"}))
    assert files.get_lock("dp-1") is None
    assert files.take_lock("dp-1", {"token": "b", "expires": "2999-01-01T00:00:00Z"}) is None, \
        "nothing was taken over"
    assert files.get_lock("dp-1")["token"] == "b"


def test_a_released_lock_is_free_when_the_clock_moved_back(files):
    _fresh_lock(files, expires="2999-01-01T00:00:00Z")
    files.release_lock("dp-1", "a")
    path = files._lock_path("dp-1")
    with open(path, "r+", encoding="utf-8") as f:
        lock = json.load(f)
        f.seek(0)
        f.write(json.dumps({**lock, "expires": "2999-01-01T00:00:00Z"}))  # released "in the future"
        f.truncate()
    assert files.get_lock("dp-1") is None
    assert files.take_lock("dp-1", {"token": "b", "expires": "2999-01-01T00:00:00Z"}) is None, \
        "a released lock is free whatever its expiry says"
    assert files.get_lock("dp-1")["token"] == "b"


def test_the_store_files_are_ignored_in_git_once(tmp_path):
    (tmp_path / ".gitignore").write_text("node_modules", encoding="utf-8")
    assert store_lib.ignore_in_git(str(tmp_path)) is None
    assert store_lib.ignore_in_git(str(tmp_path)) is None
    assert (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines() == [
        "node_modules", "*.topology.history.jsonl"]


# --- Policy ------------------------------------------------------------------------

def _request(action_class, caller=AN_AGENT, billed=False):
    return PolicyRequest(caller=caller, tool="dba.run_action", action="deploy", action_class=action_class,
                         labels={"dba_topology": "shop", "dba_target": "test"}, billed=billed)


def test_an_agent_may_not_provision_billed_objects_unless_allowed():
    with pytest.raises(policy_lib.BilledRefusal, match="objects the vendor bills"):
        policy_lib.enforce(DefaultPolicy(), _request("provision", billed=True))
    policy_lib.enforce(DefaultPolicy(allow_billed=True), _request("provision", billed=True))
    policy_lib.enforce(DefaultPolicy(), _request("provision"))
    policy_lib.enforce(DefaultPolicy(), _request("provision", Caller(), billed=True))


def test_an_agents_delete_is_put_to_the_user():
    asked = []
    policy_lib.enforce(DefaultPolicy(), _request("destroy"), lambda m: asked.append(m) or True)
    assert asked == ["An agent asks to delete `shop/test` and everything in it. Allow it?"]
    with pytest.raises(PolicyRefusal, match="did not confirm it"):
        policy_lib.enforce(DefaultPolicy(), _request("destroy"), lambda m: False)
    with pytest.raises(PolicyRefusal, match="cannot be asked here"):
        policy_lib.enforce(DefaultPolicy(), _request("destroy"))
    policy_lib.enforce(DefaultPolicy(), _request("destroy", Caller()))


# --- dba.get_topology and dba.edit_topology ----------------------------------------


def test_create_writes_a_new_file_in_a_folder(tmp_path, files):
    answer = deployments.edit_topology("create", str(tmp_path), name="shop", version="11.8", store=files)
    path = str(tmp_path / "shop.topology.json")
    assert answer["path"] == path and answer["written"] is True
    assert answer["changed_targets"] == ["local"]
    assert answer["targets"]["local"]["deployable"] is True
    assert answer["targets"]["local"]["deployed"] is False
    assert answer["validation"] == [], "a Galera set of three nodes is deployable"
    assert doc_lib.load(path)["design"]["sets"]["main"]["kind"] == "galera"
    assert "*.topology.history.jsonl" in (tmp_path / ".gitignore").read_text(encoding="utf-8")
    with pytest.raises(DbaError, match="exists already"):
        deployments.edit_topology("create", str(tmp_path), name="shop", version="11.8", store=files)


@pytest.mark.parametrize("arguments, message", [
    ({"name": "Shop", "version": "11.8"}, "`name` must be a topology name"),
    ({"name": "shop", "version": "11.8", "kind": "raft"}, "`kind` is one of"),
    ({"name": "shop", "version": "11.8", "nodes": 0}, "`nodes` must be a whole number"),
    ({"name": "shop", "version": "11"}, "The set `main` needs a server version"),
    ({"name": "shop", "version": "latest"}, "The set `main` needs a server version"),
    ({"name": "shop", "version": "9.9"}, "No MariaDB 9.9 server package is published for Linux nodes"),
])
def test_create_checks_its_arguments(tmp_path, arguments, message):
    with pytest.raises(DbaError, match=message):
        deployments.edit_topology("create", str(tmp_path), **arguments)


def test_create_takes_the_newest_published_series_by_default(tmp_path, files):
    answer = deployments.edit_topology("create", str(tmp_path), name="shop", store=files)
    newest = server_packages.newest_series()
    assert newest and answer["document"]["design"]["sets"]["main"]["version"] == newest
    assert answer["validation"] == []


def test_create_without_a_published_series_asks_for_one(tmp_path, files, monkeypatch):
    monkeypatch.setattr(server_packages, "newest_series", lambda: None)
    with pytest.raises(DbaError, match="Name the server series with `version`"):
        deployments.edit_topology("create", str(tmp_path), name="shop", store=files)


def test_create_takes_an_exact_published_version(tmp_path, files):
    release = deployments.published_server_versions()[0]
    answer = deployments.edit_topology("create", str(tmp_path), name="shop", version=release, store=files)
    assert answer["document"]["design"]["sets"]["main"]["version"] == release


def test_the_options_list_the_published_linux_releases(files):
    answer = deployments.get_topology(detail="options", store=files)
    versions = answer["package_sources"]["community"]["versions"]
    assert versions == deployments.published_server_versions(latest=True) and versions
    assert answer["package_sources"]["enterprise"]["versions"] == []


def test_a_version_nothing_is_published_for_is_an_error(project, files):
    current = deployments.get_topology(project, store=files)
    answer = deployments.edit_topology("edit", project, base_hash=current["hash"], store=files,
                                       edits=[{"op": "set_set", "set": "main", "version": "99.9"}])
    found = [f for f in answer["validation"] if f["code"] == "not_published"]
    assert [(f["path"], f["severity"]) for f in found] == [("/design/sets/main/version", "error")]
    assert not any(target["deployable"] for target in answer["targets"].values())


def test_an_unreadable_index_is_not_a_bad_version(project, files, monkeypatch):
    def unreadable():
        raise DbaError("The list of downloadable MariaDB server versions could not be read")

    monkeypatch.setattr(server_packages, "load_index", unreadable)
    answer = deployments.get_topology(project, store=files)
    assert "not_published" not in {f["code"] for f in answer["validation"]}


def test_create_names_the_file_after_the_topology(tmp_path):
    with pytest.raises(DbaError, match="is named shop.topology.json"):
        deployments.edit_topology("create", str(tmp_path / "other.topology.json"), name="shop", version="11.8")


def test_an_edit_is_made_against_the_hash(project, files):
    current = deployments.get_topology(project, store=files)
    with pytest.raises(DbaError, match="needs the `base_hash`"):
        deployments.edit_topology("edit", project, edits=[{"op": "set_group", "group": "db", "count": 5}])
    with pytest.raises(DbaError, match="changed since the version the change was made against"):
        deployments.edit_topology("edit", project, edits=[{"op": "set_group", "group": "db", "count": 5}],
                                  base_hash="0" * 16)
    trial = deployments.edit_topology("edit", project, edits=[{"op": "set_group", "group": "db", "count": 5}],
                                      base_hash=current["hash"], dry_run=True)
    assert trial["written"] is False and doc_lib.load(project) == current["document"]
    done = deployments.edit_topology("edit", project, edits=[{"op": "set_group", "group": "db", "count": 5}],
                                     base_hash=current["hash"])
    assert done["changed_targets"] == ["local", "test"]
    assert doc_lib.load(project)["design"]["groups"]["db"]["count"] == 5
    moved = deployments.edit_topology("edit", project, base_hash=done["hash"], edits=[
        {"op": "set_layout", "view": "logical", "figures": {"clients": {"left": 0, "top": 0}}}])
    assert moved["changed_targets"] == []


def test_set_keeps_the_deployment_records(project, files):
    current = deployments.get_topology(project, store=files)
    shared = {"test": {"deployment_id": "dp-00000001", "design_revision": "x", "project": "p", "vendor": "hetzner"}}
    document = copy.deepcopy(current["document"])
    document["deployments"] = shared
    answer = deployments.edit_topology("set", project, document=document, base_hash=current["hash"])
    written = doc_lib.load(project)["deployments"]
    assert list(written) == ["test"] and doc_lib.is_deployment_uuid(written["test"]["deployment_id"]), \
        "the file's own entry, holding the id the target gets in a file from before the ids"
    document["deployments"] = {}
    deployments.edit_topology("set", project, document=document, base_hash=answer["hash"])
    assert doc_lib.load(project)["deployments"] == written


def test_a_new_or_renamed_target_gets_its_own_deployment_id(project, files):
    current = deployments.get_topology(project, store=files)
    first = deployments.edit_topology("edit", project, base_hash=current["hash"], store=files, edits=[
        {"op": "add_target", "target": "prod", "vendor": "hetzner", "settings": {"project": "shop-prod"}}])
    ids = {name: entry["deployment_id"] for name, entry in first["document"]["deployments"].items()}
    assert sorted(ids) == ["prod", "test"] and len(set(ids.values())) == 2, \
        "each target on a shared vendor holds its own id; the container target `local` none"
    document = copy.deepcopy(first["document"])
    document["targets"]["copy"] = document["targets"]["prod"]
    document["deployments"]["copy"] = document["deployments"]["prod"]
    second = deployments.edit_topology("set", project, document=document, base_hash=first["hash"], store=files)
    copied = second["document"]["deployments"]
    assert copied["copy"]["deployment_id"] not in ids.values()
    assert copied["prod"] == first["document"]["deployments"]["prod"]
    third = deployments.edit_topology("edit", project, base_hash=second["hash"], store=files, edits=[
        {"op": "rename_target", "target": "copy", "new_name": "stage"}, {"op": "remove_target", "target": "prod"}])
    assert sorted(third["document"]["deployments"]) == ["stage", "test"]
    assert third["document"]["deployments"]["stage"]["deployment_id"] != copied["copy"]["deployment_id"]


def test_a_file_holding_one_deployment_id_twice_is_refused(project, files):
    document = doc_lib.load(project)
    document["targets"]["copy"] = document["targets"]["test"]
    entry = {"deployment_id": doc_lib.new_deployment_uuid()}
    document["deployments"] = {"test": entry, "copy": entry}
    doc_lib.save(project, document)
    answer = deployments.get_topology(project, store=files)
    assert answer["targets"]["test"]["deployable"] is False and answer["targets"]["copy"]["deployable"] is False
    assert {f["path"] for f in answer["validation"] if f["code"] == "deployment_id_twice"} == {
        "/deployments/copy/deployment_id", "/deployments/test/deployment_id"}


def test_a_file_is_named_as_a_topology_file(tmp_path):
    with pytest.raises(DbaError, match="ends in `.topology.json`"):
        deployments.get_topology(str(tmp_path / "shop.json"))
    assert deployments.get_topology(detail="options")["format"] == doc_lib.FORMAT


def test_a_deployed_target_is_reported_with_whether_it_is_in_sync(project, files):
    revision = doc_lib.design_revision(doc_lib.load(project), "test")
    files.put_record("dp-00000001", _record(project, revision=revision))
    targets = deployments.get_topology(project, store=files)["targets"]
    assert targets["test"] == {"deployable": False, "deployed": True, "deployment_id": "dp-00000001",
                               "design_revision": revision, "in_sync": True}
    assert targets["local"]["deployed"] is False


# --- dba.get_deployment ------------------------------------------------------------


def test_a_target_not_deployed(project, files):
    status = deployments.get_deployment(project, "local", store=files)
    assert status["state"] == "not_deployed" and status["name"] == "shop/local"
    assert status["vendor"] == "container" and status["deployment_id"] is None
    assert deployments.get_deployment(project, "local", detail="history", store=files) == {
        "deployment_id": None, "name": "shop/local", "records": [], "more": False}
    assert deployments.get_deployment(project, "local", detail="resources", store=files)["resources"] == {}


def test_a_managed_target_has_no_plan(project, files):
    document = doc_lib.load(project)
    document["targets"]["cloud"] = {"vendor": "mariadb_cloud", "service": "shop"}
    doc_lib.save(project, document)
    with pytest.raises(NotOffered, match="The plan of `shop/cloud` is not offered: this target does not support it: "
                                         "it is a service its vendor runs"):
        deployments.get_deployment(project, "cloud", detail="plan", store=files)


def test_listing_and_finding_by_id(project, files):
    assert deployments.get_deployment(store=files) == {"deployments": []}
    files.put_record("dp-00000001", _record(project))
    files.append_history("dp-00000001", {"action": "deploy", "status": "succeeded"})
    files.append_history("dp-00000001", {"action": "restart", "status": "succeeded"})
    assert [(d["deployment_id"], d["name"]) for d in deployments.get_deployment(store=files)["deployments"]] == [
        ("dp-00000001", "shop/test")]
    history = deployments.get_deployment(deployment_id="dp-00000001", detail="history", limit=1, store=files)
    assert history["name"] == "shop/test" and history["more"] is True
    assert [r["action"] for r in history["records"]] == ["restart"]
    with pytest.raises(DbaError, match="There is no deployment `dp-0000000f` on this machine"):
        deployments.get_deployment(deployment_id="dp-0000000f", store=files)
    with pytest.raises(NotOffered, match="Listing the deployments at a vendor"):
        deployments.get_deployment(vendor="hetzner", project="shop-test", store=files)


@pytest.mark.parametrize("arguments, message", [
    ({"detail": "everything"}, "`detail` is one of"),
    ({"target": "nope"}, "has no target `nope`"),
    ({"target": None}, "Name the target"),
    ({"detail": "history", "limit": 0}, "`limit` must be a whole number from 1 to 500"),
    ({"detail": "logs"}, "needs the `component` instance id"),
])
def test_get_deployment_checks_its_arguments(project, files, arguments, message):
    with pytest.raises(DbaError, match=message):
        deployments.get_deployment(project, **{"target": "local", **arguments}, store=files)


# --- dba.run_action ------------------------------------------------------------------


@pytest.fixture
def deployed(project, files):
    files.put_record("dp-00000001", _record(project))
    return project


@pytest.mark.parametrize("arguments, message", [
    ({"action": "explode"}, "`explode` is no action"),
    ({"action": "restart", "options": {"to": "x"}}, "takes the options `break_lock`, not `to`"),
    ({"action": "kill"}, "`kill` applies to a node or a component; name it"),
    ({"action": "switchover", "node": "shop-test-db-1"}, "applies to a set, not to a node"),
    ({"action": "restart", "node": "other-db-1"}, "are named `shop-test-<group>-<index>`"),
    ({"action": "restart", "component": "shop-test-db-1/redis"}, "`component` is a component instance id"),
    ({"action": "switchover", "set_name": "dr"}, "has no database set `dr`"),
    ({"action": "delete", "set_name": "main"}, "`delete` applies to the deployment, not to a set"),
    ({"action": "delete", "node": "shop-test-db-1"}, "`delete` applies to the deployment, not to a node"),
    ({"action": "delete", "options": {"break_lock": True}}, "takes the options .*, not `break_lock`"),
    ({"action": "delete", "options": {"delete_data": "yes"}}, "The option `delete_data` is true or false"),
    ({"action": "delete", "options": {"confirm_delete_data": "shop/test"}}, "goes with `delete_data`: true"),
    ({"action": "delete", "confirm": True}, "`confirm` is a text"),
])
def test_run_action_checks_its_arguments(deployed, files, arguments, message):
    with pytest.raises(DbaError, match=message):
        deployments.run_action(**{"topology_path": deployed, "target": "test", **arguments},
                               store=files)


def test_an_action_the_engine_lacks_for_the_sets_kind_is_not_offered_yet(deployed, files, monkeypatch):
    monkeypatch.delitem(galera_set.ACTIONS, "switchover")
    with pytest.raises(NotOffered, match="`switchover` is not offered for `shop/test`: it is not available in "
                                         "this version yet: the engine does not do it for `galera` sets yet"):
        deployments.run_action("switchover", deployed, "test", store=files)
    with pytest.raises(DbaError, match="`shop/local` is not deployed. Deploy it first"):
        deployments.run_action("restart", deployed, "local", store=files)
    with pytest.raises(DbaError, match="`deploy` works from the project file"):
        deployments.run_action("deploy", deployment_id="dp-00000001", store=files)


def test_every_object_a_shell_function_is_on_is_declared():
    """The shell reports an object it finds no declaration, and so no help, for."""
    folder = os.path.dirname(os.path.dirname(deployments.__file__))
    trees = {}
    for name in ("init.py", "functions.py"):
        with open(os.path.join(folder, name), encoding="utf-8") as f:
            trees[name] = ast.parse(f.read())

    def declared(node, prefix=""):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                yield prefix + child.name
                yield from declared(child, f"{prefix}{child.name}.")

    names = [decorator.args[0].value for function in trees["functions.py"].body
             if isinstance(function, ast.FunctionDef) for decorator in function.decorator_list
             if isinstance(decorator, ast.Call) and getattr(decorator.func, "id", None) == "plugin_function"]
    assert "dba.run.action" in names
    assert {name.rpartition(".")[0] for name in names} <= set(declared(trees["init.py"]))


def test_the_options_describe_the_delete():
    delete = options_lib.options()["actions"]["delete"]
    assert (delete["class"], delete["scopes"], delete["available"]) == ("destroy", ["deployment"], True)
    assert list(delete["options"]) == ["confirm_project", "delete_data", "confirm_delete_data"], "no break_lock"


def test_delete_needs_its_confirmations(deployed, files):
    with pytest.raises(DbaError, match="`shop/local` is not deployed; there is nothing to delete"):
        deployments.run_action("delete", deployed, "local", store=files)
    with pytest.raises(DbaError, match=r'pass `confirm`: "shop/test" and the option `confirm_project`: "shop-test"'):
        deployments.run_action("delete", deployed, "test", store=files)
    with pytest.raises(DbaError, match=r'`confirm_delete_data`: "shop/test".*data volumes included'):
        deployments.run_action("delete", deployed, "test", confirm="shop/test", store=files,
                               options={"confirm_project": "shop-test", "delete_data": True})


def test_an_agents_delete_is_asked_before_anything_else(deployed, files, monkeypatch):
    def opened(*args, **kwargs):
        raise DbaError("the vendor was opened")

    monkeypatch.setattr(deployments.operations, "open_vendor", opened)
    confirmed = {"confirm": "shop/test", "options": {"confirm_project": "shop-test"}, "caller": AN_AGENT, "store": files}
    with pytest.raises(PolicyRefusal, match="did not confirm it"):
        deployments.run_action("delete", deployed, "test", ask=lambda message: False, **confirmed)
    with pytest.raises(DbaError, match="the vendor was opened"):
        deployments.run_action("delete", deployed, "test", ask=lambda message: True, **confirmed)
    with pytest.raises(PolicyRefusal, match="cannot be asked here"):
        deployments.run_action("delete", deployed, "test", **confirmed)


def test_the_records_file_is_json(project, files):
    files.put_record("dp-00000001", _record(project))
    with open(files.records_path, encoding="utf-8") as f:
        assert json.load(f)["records"]["dp-00000001"]["target"] == "test"


def test_a_managed_target_runs_no_actions(project, files):
    document = doc_lib.load(project)
    document["targets"]["cloud"] = {"vendor": "mariadb_cloud", "service": "shop"}
    doc_lib.save(project, document)
    files.put_record("dp-00000002", {**_record(project, "cloud"), "vendor": "mariadb_cloud", "project": None})
    with pytest.raises(NotOffered, match="is a service its vendor runs"):
        deployments.run_action("restart", project, "cloud", store=files)


@pytest.mark.parametrize("change, message", [
    (lambda d: d["targets"].update(prod=d["targets"].pop("test")), "The target `test` is deployed"),
    (lambda d: d.update(name="store"), "The name of the topology cannot change"),
    (lambda d: d["design"]["sets"]["main"].update(kind="async"), "The `kind` of the set `main` cannot change"),
    (lambda d: d["targets"]["test"].update(location="nbg1"), "The `location` of the target `test`"),
])
def test_set_refuses_what_the_edits_refuse_while_deployed(deployed, files, change, message):
    current = deployments.get_topology(deployed, store=files)
    document = copy.deepcopy(current["document"])
    change(document)
    with pytest.raises(DbaError, match=message):
        deployments.edit_topology("set", deployed, document=document, base_hash=current["hash"], store=files)
    assert doc_lib.load(deployed) == current["document"]


def test_the_history_of_a_deployment_made_elsewhere_is_empty_here(project, files):
    document = doc_lib.load(project)
    document["deployments"] = {"test": {"deployment_id": "dp-0000000a", "design_revision": "x",
                                        "project": "shop-test", "vendor": "hetzner"}}
    doc_lib.save(project, document)
    assert deployments.get_deployment(project, "test", detail="history", store=files) == {
        "deployment_id": "dp-0000000a", "name": "shop/test", "records": [], "more": False}


def test_a_set_action_by_id_needs_no_set(deployed, files, monkeypatch):
    def reached(*args, **kwargs):
        raise DbaError("the vendor is asked")

    monkeypatch.setattr(deployments, "_open_vendor", reached)
    with pytest.raises(DbaError, match="the vendor is asked"):   # not: name the set
        deployments.run_action("switchover", deployment_id="dp-00000001", store=files)
