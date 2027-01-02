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

"""Tests for the upgrade action (:mod:`...lib.cluster.upgrade`): the release
the file asks for against what the members run, and the rolling upgrade of
async, Galera and single-member sets on a container target, through the
topology tools against the engine of :mod:`..fake_docker` and the servers of
:mod:`..fake_server`."""

# cSpell:ignore mysqlsh MariaDB

from types import SimpleNamespace

import pytest

from dba_plugin.dba_core.lib import deployments, policy as policy_lib, server_packages
from dba_plugin.dba_core.lib.cluster import async_set as async_set_lib, management, server
from dba_plugin.dba_core.lib.cluster import upgrade as upgrade_lib, workbench
from dba_plugin.dba_core.lib.container import images
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import document as doc_lib
from dba_plugin.dba_core.tests.fake_docker import docker, packages  # noqa: F401 - the fixtures
from dba_plugin.dba_core.tests.fake_server import serve
from dba_plugin.dba_core.tests.fixtures import task_ended
from dba_plugin.dba_core.tests.unit.test_container_async import failed, run
from dba_plugin.dba_core.tests.unit.test_container_deployments import (  # noqa: F401 - the fixtures
    engine, files, node_containers)

DB = [f"shop-local-db-{i}" for i in (1, 2, 3)]


# --- The release ---------------------------------------------------------------------------


PUBLISHED = ["11.8.9", "11.8.10", "11.8.11", "12.3.4"]


def assess(version, installed, option=None, published=PUBLISHED):
    return upgrade_lib.assess("main", {"version": version}, installed, published, option)


def test_a_series_goes_to_its_newest_release_and_the_option_picks_an_older_one():
    found = assess("11.8", {"a": "11.8.9", "b": "11.8.10"})
    assert (found.release, found.refusal) == ("11.8.11", None)
    assert assess("11.8", {"a": "11.8.9"}, option="11.8.10").release == "11.8.10"
    assert assess("11.8", {"a": "11.8.9"}, option="v11.8.10").release == "11.8.10", "as versions are written"


def test_a_pinned_release_is_the_release():
    assert assess("11.8.10", {"a": "11.8.9"}).release == "11.8.10"
    assert assess("11.8.10", {"a": "11.8.9"}, option="11.8.10").release == "11.8.10"
    refused = assess("11.8.10", {"a": "11.8.9"}, option="11.8.11").refusal
    assert "pins `main` to MariaDB 11.8.10" in refused and "edit the set's `version` in the file first" in refused


@pytest.mark.parametrize("version, installed, option, refusal", [
    ("11.8", {"a": "11.8.9"}, "12.3.4", "11.8 for `main`, and 12.3.4 is of another series"),
    ("11.8", {"a": "11.8.9"}, "11.8", "names a release of 11.8, such as \"11.8.1\", not a series"),
    ("11.8", {"a": "11.8.9"}, 11, "`version` is a release"),
    ("11.8", {"a": "11.8.9"}, "11.8.12", "MariaDB 11.8.12 is not published for Linux on both architectures"),
    ("13.2", {"a": "11.8.9"}, None, "No MariaDB 13.2 release is published"),
    ("12.3", {"a": "11.8.9"}, None, "`a` of `main` runs MariaDB 11.8.9, and the file asks for 12.3. This version "
                                    "upgrades a set within its series only"),
    ("11.8.9", {"a": "11.8.10"}, None, "`a` of `main` runs a newer release than MariaDB 11.8.9: a server is never "
                                       "downgraded"),
    ("11.8", {"a": "11.8.9", "b": None}, None, "`b` of `main` does not answer or runs no server"),
])
def test_what_an_upgrade_refuses(version, installed, option, refusal):
    found = assess(version, installed, option)
    assert found.release is None and refusal in found.refusal


def test_members_running_the_release_are_up_to_date():
    found = assess("11.8", {"a": "11.8.11", "b": "11.8.11"})
    assert found.up_to_date
    assert found.refusal == "Every member of `main` runs MariaDB 11.8.11 already."


# --- On containers -------------------------------------------------------------------------


@pytest.fixture
def releases(monkeypatch, packages):
    """What is published: 11.8.10 to start with; a test publishes more."""
    published = ["11.8.10"]
    monkeypatch.setattr(server_packages, "published_versions", lambda platforms, latest=False: (
        [server_packages.newest_of_series("11.8", published)] if latest else list(published)))
    return published


def _topology(tmp_path, kind, nodes):
    folder = tmp_path / "shop"
    folder.mkdir()
    path = str(folder / "shop.topology.json")
    document = doc_lib.new_document("shop", "11.8", kind=kind, nodes=nodes)
    doc_lib.save(path, document)
    return path


def server_images(docker, names) -> dict:
    found = node_containers(docker)
    return {name: images.release_of(found[f"{name}-mariadb"]["Config"]["Image"]) for name in names}


def version_notes(topology, files) -> list:
    plan = deployments.get_deployment(topology, "local", detail="plan", store=files)
    return [entry["message"] for entry in plan["not_applied"] if entry["what"] == "version"]


@pytest.fixture
def async_set(engine, releases, tmp_path, files):
    topology = _topology(tmp_path, "async", 3)
    servers = serve(engine)
    run("deploy", topology, files)
    return topology, servers


def test_an_async_set_upgrades_replicas_first_and_the_writer_last(engine, releases, async_set, files):
    topology, servers = async_set
    assert version_notes(topology, files) == []
    node_ids = {name: node_containers(engine)[name]["Id"] for name in DB}
    releases.append("11.8.11")
    assert version_notes(topology, files) == [
        f"MariaDB 11.8.11 is available; `{DB[0]}`, `{DB[1]}`, `{DB[2]}` of `main` runs 11.8.10. Apply it with the "
        "upgrade action."]
    assert set(server_images(engine, DB).values()) == {"11.8.10"}, "deploy keeps what runs"

    result = run("upgrade", topology, files)
    assert result["summary"] == (f"`main` runs MariaDB 11.8.11 on every member. The writer of `main` moved from "
                                 f"{DB[0]} to {DB[1]}. `shop/local` is ok.")
    assert server_images(engine, DB) == {name: "11.8.11" for name in DB}
    assert {name: node_containers(engine)[name]["Id"] for name in DB} == node_ids, "the node containers stay"
    assert all(servers[name].upgraded == "11.8.11-MariaDB" for name in DB)
    assert servers[DB[0]].replicating and servers[DB[0]].master["host"] == \
        node_containers(engine)[DB[1]]["NetworkSettings"]["Networks"]["shop-local"]["IPAddress"]
    stages = [s["name"] for s in result["stages"]]
    switched = [stages.index(f"Switch {name} to MariaDB 11.8.11") for name in DB]
    assert switched[1] < switched[2] < switched[0], "the replicas first, the old writer last"
    assert stages[0] == f"Prepare MariaDB 11.8.11 on {DB[0]}"
    assert result["sets"]["main"]["version"].startswith("11.8.11")
    assert version_notes(topology, files) == []

    redeployed = run("deploy", topology, files)
    assert server_images(engine, DB) == {name: "11.8.11" for name in DB}, "a deploy keeps the upgraded image"
    assert redeployed["state"] == "ok"
    with pytest.raises(DbaError, match="Every member of `main` runs MariaDB 11.8.11 already."):
        deployments.run_action("upgrade", topology, "local", store=files)


def test_a_node_added_after_an_upgrade_runs_what_the_others_run(engine, releases, async_set, files):
    topology, _ = async_set
    releases.append("11.8.11")
    run("upgrade", topology, files)
    releases.append("11.8.12")
    document = doc_lib.load(topology)
    document["design"]["groups"]["db"]["count"] = 4
    doc_lib.save(topology, document)
    run("deploy", topology, files)
    added = "shop-local-db-4"
    assert images.release_of(node_containers(engine)[added]["Config"]["Image"]) == "11.8.11"
    assert server_images(engine, [*DB, added]) == {name: "11.8.11" for name in [*DB, added]}


def test_an_upgrade_that_failed_halfway_goes_on_where_it_stopped(engine, releases, async_set, files, monkeypatch):
    topology, servers = async_set
    releases.append("11.8.11")
    real = upgrade_lib.system_tables

    def failing(access):
        if access.node["name"] == DB[2]:
            raise DbaError("injected failure")
        return real(access)

    monkeypatch.setattr(upgrade_lib, "system_tables", failing)
    assert "injected failure" in failed("upgrade", topology, files)
    assert server_images(engine, DB) == {DB[0]: "11.8.10", DB[1]: "11.8.11", DB[2]: "11.8.11"}
    monkeypatch.setattr(upgrade_lib, "system_tables", real)

    result = run("upgrade", topology, files)
    stages = [s["name"] for s in result["stages"]]
    assert f"Switch {DB[1]} to MariaDB 11.8.11" not in stages, "a member that runs it is passed over"
    assert f"Upgrade the system tables of {DB[2]}" not in stages, "nor one switched before"
    assert server_images(engine, DB) == {name: "11.8.11" for name in DB}


def test_a_member_switched_whose_server_did_not_come_back_is_started_again(engine, releases, async_set, files,
                                                                          monkeypatch):
    topology, servers = async_set
    releases.append("11.8.11")
    real = async_set_lib._start

    def failing(stages, nodes, name, writer=None):
        real(stages, nodes, name, writer)
        if name == DB[0]:   # its server did not stay up
            server.stop(nodes.access(name))
            raise DbaError("injected failure")

    monkeypatch.setattr(async_set_lib, "_start", failing)
    assert "injected failure" in failed("upgrade", topology, files)
    assert server_images(engine, DB) == {name: "11.8.11" for name in DB}, "every member switched"
    monkeypatch.setattr(async_set_lib, "_start", real)

    result = run("upgrade", topology, files)
    assert result["summary"] == "`main` runs MariaDB 11.8.11 on every member. `shop/local` is ok."
    stages = [s["name"] for s in result["stages"]]
    assert f"Start mariadb on {DB[0]}" in stages and f"Switch {DB[1]} to MariaDB 11.8.11" not in stages
    assert not any(s.startswith("Prepare") for s in stages), "nothing to make ready"
    assert servers[DB[0]].replicating


def test_a_node_image_rebuilt_for_the_release_is_applied_by_the_upgrade(engine, releases, async_set, files,
                                                                        monkeypatch):
    topology, _ = async_set
    before = {name: node_containers(engine)[f"{name}-mariadb"]["Config"]["Image"] for name in DB}
    monkeypatch.setattr(images, "DOCKERFILE", images.DOCKERFILE + "\n# rebuilt\n")
    assert version_notes(topology, files) == [
        f"`{DB[0]}`, `{DB[1]}`, `{DB[2]}` of `main` runs an older build of MariaDB 11.8.10. Apply it with the "
        "upgrade action."]

    result = run("upgrade", topology, files)
    after = {name: node_containers(engine)[f"{name}-mariadb"]["Config"]["Image"] for name in DB}
    assert len(set(after.values())) == 1 and not set(after.values()) & set(before.values())
    assert server_images(engine, DB) == {name: "11.8.10" for name in DB}
    assert result["summary"].startswith("`main` runs MariaDB 11.8.10 on every member.")
    assert version_notes(topology, files) == []


def test_what_the_file_does_not_ask_for_is_refused_before_anyone_is_asked(engine, releases, async_set, files):
    topology, _ = async_set
    releases.append("11.8.11")
    with pytest.raises(DbaError, match="is of another series"):
        deployments.run_action("upgrade", topology, "local", store=files, options={"version": "12.3.4"})
    with pytest.raises(DbaError, match="`upgrade` takes the options"):
        deployments.run_action("upgrade", topology, "local", store=files, options={"to": DB[1]})
    assert server_images(engine, DB) == {name: "11.8.10" for name in DB}


def test_a_galera_set_upgrades_one_member_at_a_time_and_moves_the_writes(engine, releases, tmp_path, files):
    topology = _topology(tmp_path, "galera", 3)
    servers = serve(engine)
    run("deploy", topology, files)
    releases.append("11.8.11")
    result = run("upgrade", topology, files)
    assert server_images(engine, DB) == {name: "11.8.11" for name in DB}
    assert result["summary"] == (f"`main` runs MariaDB 11.8.11 on every member. The writes of `main` moved from "
                                 f"{DB[0]} to {DB[1]}. `shop/local` is ok.")
    assert all(servers[name].upgraded == "11.8.11-MariaDB" for name in DB)
    stages = [s["name"] for s in result["stages"]]
    assert f"Start {DB[0]} and wait until it is synced" in stages
    assert stages.index(f"Move the writes of `main` from {DB[0]} to {DB[1]}") < stages.index(
        f"Switch {DB[0]} to MariaDB 11.8.11")


def test_a_single_member_is_stopped_while_it_changes(engine, releases, tmp_path, files):
    topology = _topology(tmp_path, "async", 1)
    servers = serve(engine)
    run("deploy", topology, files)
    releases.append("11.8.11")
    result = run("upgrade", topology, files, set_name="main")
    solo = "shop-local-db-1"
    assert server_images(engine, [solo]) == {solo: "11.8.11"} and servers[solo].upgraded == "11.8.11-MariaDB"
    assert result["summary"] == "`main` runs MariaDB 11.8.11 on every member. `shop/local` is ok."


# --- The Workbench, in the same action -----------------------------------------------------


@pytest.fixture
def bench(monkeypatch):
    """A Workbench one of the nodes has, one version behind; ``did`` is what was done with it."""
    bench = SimpleNamespace(behind=True, did=[], asked=[])

    def assess(design, nodes, name=None):
        bench.asked.append(name)
        if not bench.behind:
            return [], ["The Workbench runs 27.1.0."]
        return [workbench.Upgrade(nodes.node(name or DB[0]), "27.1.0", workbench.Found(True))], []
    monkeypatch.setattr(workbench, "assess", assess)
    monkeypatch.setattr(workbench, "upgrade", lambda stages, nodes, wanted: bench.did.append(wanted.version))
    monkeypatch.setattr(management, "restart", lambda stages, nodes, node: bench.did.append("manager"))
    return bench


def test_the_deployment_and_the_component_take_the_workbench_along_and_a_set_does_not(engine, releases, async_set,
                                                                                       files, bench):
    topology, _ = async_set
    part = f"{DB[0]}/workbench"
    asked = []
    task = deployments.run_action("upgrade", topology, "local", component=part, store=files,
                                  ask=lambda question: asked.append(question) or True,
                                  policy=policy_lib.DefaultPolicy(), caller=policy_lib.Caller(policy_lib.AGENT))
    result = task_ended(task)["result"]
    assert result["summary"] == f"The Workbench on `{DB[0]}` runs 27.1.0. `shop/local` is ok."
    assert bench.did == ["27.1.0", "manager"], "the managers' service runs the new shell"
    assert all("ends what the Workbench's users run there" in question for question in asked)
    assert run("upgrade", topology, files)["summary"].startswith("The Workbench on"), "its sets need nothing"
    releases.append("11.8.11")
    bench.asked.clear()
    assert "Workbench" not in run("upgrade", topology, files, set_name="main")["summary"] and bench.asked == []
    bench.behind = False
    with pytest.raises(DbaError, match="runs MariaDB 11.8.11 already.*The Workbench runs 27.1.0"):
        deployments.run_action("upgrade", topology, "local", store=files)


def test_a_workbench_nobody_was_asked_about_is_left_alone(engine, releases, async_set, files, bench, monkeypatch):
    topology, _ = async_set
    releases.append("11.8.11")
    later = workbench.assess
    answers = iter([([], ["It does not answer."])])
    monkeypatch.setattr(workbench, "assess", lambda *args: next(answers, None) or later(*args))
    assert "Workbench" not in run("upgrade", topology, files)["summary"] and bench.did == []


def test_what_an_upgrade_of_a_component_refuses(engine, releases, async_set, files, bench):
    topology, _ = async_set
    for component, options, refusal in ((f"{DB[0]}/mariadb", None, "of a component is for `workbench`, not for `mariadb`"),
                                        (f"{DB[0]}/workbench", {"version": "27.1.0"}, "gets its newest version")):
        with pytest.raises(DbaError, match=refusal):
            deployments.run_action("upgrade", topology, "local", component=component, options=options, store=files)
    assert bench.did == []
