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

"""Tests for a Galera set on simulated nodes: the first deploy, rejoining
members, re-forming the quorum on survivors, the recovery after a full
stop, a rolling restart for a new configuration, the plan and the status.

:class:`SimNode` answers a node's access as a Galera member would: its
service, its option file, ``grastate.dat``, ``mariadbd --wsrep-recover``
and its server's SQL (a :class:`FakeServer`), all members sharing one
:class:`Cluster` that keeps who is in the primary component.
"""

# cSpell:ignore MariaDB mariadbd wsrep grastate seqno mariabackup gcache galera gcomm

import dataclasses
import itertools

import pytest

from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable, Result
from dba_plugin.dba_core.lib.access.fake import FakeNodes, fake_node
from dba_plugin.dba_core.lib.cluster import commands, engine, galera_arbiter, galera_set, galera_state, node_sql, server, tls
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import status
from dba_plugin.dba_core.tests.fixtures import add_garbd
from dba_plugin.dba_core.tests.fake_cloud import FakeTask
from dba_plugin.dba_core.tests.fake_server import NO_SERVER, FakeServer

SPEC = {"kind": "galera", "version": "11.8", "tls": "off", "options": {"innodb_buffer_pool_size": "64M"}}
SETS = {"main": SPEC}
NAMES = [f"shop-local-db-{i}" for i in (1, 2, 3)]
_UUIDS = (f"6b1f0c58-0000-4000-8000-{i:012d}" for i in itertools.count(1))


class Cluster:
    """Who is in the primary component, and its state."""

    def __init__(self):
        self.uuid = None
        self.seqno = 0
        self.primary = []
        self.users = {}   # accounts replicate to every member: (user, host) -> password hash
        self.provider_plugin = True   # Galera loaded as the wsrep_provider plugin (11.x)
        self.arbiters = 0   # running arbitrators: votes in the primary component that keep no data
        self.linger = 0   # status reads a killed member stays counted for, as evs.inactive_timeout keeps it
        self.lingering = []   # killed members the primary component still counts
        self.reads = 0

    def tick(self) -> None:
        """A status read: once the lingering members' time passes, the
        primary component drops them, and itself where no majority is left."""
        if not self.lingering:
            return
        self.reads -= 1
        if self.reads <= 0:
            if 2 * len(self.primary) <= len(self.primary) + len(self.lingering):
                self.primary = []
            self.lingering = []

    def commit(self, count: int = 1) -> None:
        """Writes that every member of the primary component applies."""
        self.seqno += count
        for node in self.primary:
            node.seqno = self.seqno

    def leave(self, node, clean: bool) -> None:
        before = list(self.primary)
        if node not in before:
            return
        rest = [n for n in before if n is not node]
        if not clean and self.linger:
            self.primary, self.reads = rest, self.linger
            self.lingering.append(node)
        elif clean or 2 * len(rest) > len(before):
            self.primary = rest
        else:  # no majority left: the others drop out of the primary component
            self.primary = []
        if clean and not rest:
            node.safe = True


class SimNode:
    """One member's node, answering its :class:`FakeAccess`."""

    def __init__(self, cluster: Cluster, access, container: bool = True):
        self.cluster = cluster
        self.access = access
        access.is_container = container
        self.name = access.node["name"]
        self.server = FakeServer(wsrep_on="1", read_only="1")
        self.server.on_set = self._on_set
        self.server.users = cluster.users
        self.service = "missing"
        self.config = None
        self.initialized = False
        self.grastate = None
        self.cache = False
        self.seqno = -1
        self.safe = False
        self.joins = []
        self.recovered = 0
        self.restart_mark = b""
        self.started_with = []   # the option file at each start
        self.data_uuid = None   # the cluster state its data is of, which --wsrep-recover tells
        for method in ("service", "define_service", "get_file", "put_file", "run", "run_offline", "logs"):
            access.stub(method, answer=getattr(self, f"_{method}"))

    # --- what the access answers

    def _service(self, call):
        action = call["action"]
        if action == "status":
            return self.service
        if action == "start":
            self.start()
        elif action == "stop":
            self.stop(clean=True)
        elif action == "kill":
            self.stop(clean=False)
        elif action == "restart":
            self.stop(clean=True)
            self.start()
        return action + "ed"

    def _define_service(self, call):
        if self.service == "missing":
            self.service = "stopped"
            return True
        return False

    def _get_file(self, call):
        if call["path"] == server.CONFIG_FILE and self.config is not None and self.service != "missing":
            return self.config
        if call["path"] == server.RESTART_PENDING and self.restart_mark is not None:
            return self.restart_mark
        raise DbaError(f"There is no file {call['path']}.")

    def _put_file(self, call):
        if call["path"] == server.CONFIG_FILE:
            self.config = call["data"].decode()
        elif call["path"] == server.RESTART_PENDING:
            self.restart_mark = call["data"]
        elif call["path"] == server.INIT_MARKER:
            assert self.initialized, "the marker on a data directory never set up"
        elif call["path"] == galera_set.GRASTATE:
            assert call["owner"] == "mysql:mysql" and call["mode"] == 0o660
            self.grastate = galera_state.parse_grastate(call["data"])
        else:
            raise AssertionError(f"unexpected file {call['path']}")

    def _run(self, call):
        argv = call["argv"]
        if argv == ["true"]:   # whether the node answers
            return Result(0)
        if argv == node_sql.LOCAL.argv():
            if self.service != "running":
                return Result(1, b"", NO_SERVER)
            self._status()
            return self.server.answer(call)
        if argv == ["cat", galera_set.GRASTATE]:
            return Result(0, self.grastate.to_file()) if self.grastate else Result(1, b"", b"No such file")
        if argv == ["test", "-e", galera_set.GALERA_CACHE]:
            return Result(0 if self.cache else 1)
        if argv == ["test", "-e", server.INIT_MARKER]:
            return Result(0 if self.initialized else 1)
        if argv[:4] == ["find", server.DATA_DIR, "-mindepth", "1"] and "-printf" in argv:
            return Result(0, b"")  # nothing but what deploy made: the simulation has no foreign data
        if argv[:2] == ["rm", "-f"]:
            if galera_set.GRASTATE in argv:
                self.grastate = None
            return Result(0)
        if argv[:4] == ["find", server.DATA_DIR, "-mindepth", "1"] and argv[-1] == "-delete":
            assert self.service != "running", "the data of a running server"
            self.grastate, self.cache, self.initialized, self.data_uuid, self.seqno = None, False, False, None, -1
            return Result(0)
        raise AssertionError(f"unexpected command {argv}")

    def _run_offline(self, call):
        assert self.service != "running", "a command on the data of a running server"
        argv = call["argv"]
        if argv[0] == server.INSTALL_DB:
            self.initialized = True
            return Result(0)
        if "--wsrep-recover" in argv:
            self.recovered += 1
            uuid = self.grastate.uuid if self.grastate else self.data_uuid or galera_state.ZERO_UUID
            return Result(0, b"", f"[Note] WSREP: Recovered position: {uuid}:{self.seqno}\n".encode())
        raise AssertionError(f"unexpected offline command {argv}")

    def _logs(self, call):
        return ""

    # --- what the server does

    def start(self) -> None:
        assert self.initialized
        self.started_with.append(self.config)
        bootstrap = "wsrep_new_cluster" in (self.config or "")
        if bootstrap:
            if self.grastate is not None and not self.grastate.safe_to_bootstrap:
                self.service = "failed"
                return
            if self.grastate is None or self.grastate.uuid == galera_state.ZERO_UUID:
                self.cluster.uuid, self.seqno = next(_UUIDS), 0
            else:
                self.cluster.uuid, self.seqno = self.grastate.uuid, self.grastate.seqno
            self.cluster.seqno = self.seqno
            self.cluster.primary = [self]
        else:
            if not self.cluster.primary or self.cluster.lingering:
                self.service = "failed"  # no primary component to join, or one that loses itself under the join
                return
            same = self.grastate is not None and self.grastate.uuid == self.cluster.uuid
            if same and max(self.grastate.seqno, self.seqno if self.grastate.seqno < 0 else -1) > self.cluster.seqno:
                self.service = "failed"   # "Local state seqno is greater than group seqno: states diverged"
                return
            self.joins.append("ist" if same and self.grastate.seqno >= 0 else "sst")
            self.seqno = self.cluster.seqno
            self.cluster.primary.append(self)
        self.cache, self.safe, self.data_uuid = True, False, self.cluster.uuid
        self.grastate = galera_state.GaleraState("2.1", self.cluster.uuid, -1, False)
        self.server.variables["read_only"] = "1"
        self.service = "running"

    def stop(self, clean: bool) -> None:
        if self.service != "running":
            return
        self.cluster.leave(self, clean)
        self.service = "stopped" if clean else "failed"
        self.grastate = galera_state.GaleraState("2.1", self.grastate.uuid, self.seqno if clean else -1, self.safe)

    def _on_set(self, name, value):
        if name == galera_set.PC_BOOTSTRAP and not self.cluster.provider_plugin:
            return galera_set.UNKNOWN_VARIABLE, f"Unknown system variable '{name}'"
        if name == "wsrep_provider_options" and self.cluster.provider_plugin:
            return 1210, "wsrep_provider_options cannot be changed while the wsrep-provider plugin is loaded"
        if (name, value.upper()) in ((galera_set.PC_BOOTSTRAP, "ON"), ("wsrep_provider_options", "PC.BOOTSTRAP=YES")):
            assert self not in self.cluster.primary
            self.cluster.primary = [self]
            self.cluster.seqno = self.seqno

    def _status(self):
        if self in self.cluster.primary:
            self.cluster.tick()
        primary = self in self.cluster.primary
        self.server.status = {
            "wsrep_cluster_status": "Primary" if primary else "non-Primary",
            "wsrep_local_state_comment": "Synced" if primary else "Initialized",
            "wsrep_cluster_state_uuid": self.cluster.uuid or galera_state.ZERO_UUID,
            "wsrep_last_committed": str(self.seqno), "wsrep_ready": "ON" if primary else "OFF",
            "wsrep_connected": "ON", "wsrep_cluster_size": str(len(self.cluster.primary) + len(self.cluster.lingering) + self.cluster.arbiters
                                      if primary else 1),
        }


def three(container: bool = True, labels=True, names=NAMES):
    nodes = FakeNodes([fake_node(name, group="db", index=i, set="main", private_address=f"10.89.0.{i + 1}")
                       for i, name in enumerate(names, 1)])
    for node in nodes.nodes:
        node["labels"] = {"dba_deployment": "dp-1"} if labels else {}
    cluster = Cluster()
    sims = {name: SimNode(cluster, nodes[name], container) for name in names}
    return nodes, cluster, sims


def deploy(nodes):
    return engine.deploy(FakeTask(), SETS, engine.Nodes(nodes.nodes, nodes.access))


def stages(outcome, status_=None) -> list:
    return [s["name"] for s in outcome.stages if status_ is None or s["status"] == status_]


def ran(outcome) -> list:
    return stages(outcome, "succeeded")


def stop_failed(*names) -> list:
    """The stages that stop failed members before a recovery."""
    return [f"Stop the server of {n}, which failed, so that it does not start again during the recovery"
            for n in names]


def deployed():
    nodes, cluster, sims = three()
    deploy(nodes)
    return nodes, cluster, sims


def read(nodes) -> dict:
    readings = engine.read(SETS, engine.Nodes(nodes.nodes, nodes.access))
    return status.build(deployment_id="dp-1", name="shop/local", vendor="container", vendor_name="Containers",
                        deployed_revision="r", file_revision="r", read_at="now", operation=None,
                        nodes=nodes.nodes, sets=SETS, readings=readings)


# --- The configuration ---------------------------------------------------------------


def test_a_members_option_file_on_a_container():
    nodes, _, _ = three()
    content = galera_set.member_config("main", SPEC, nodes.nodes[1], 11, nodes.nodes, True)
    for line in ("bind_address=0.0.0.0", "wsrep_on=ON", 'wsrep_cluster_address="gcomm://10.89.0.2,10.89.0.3,10.89.0.4"',
                 "wsrep_cluster_name=main-dp-1", 'wsrep_node_address="10.89.0.3"', 'wsrep_node_name="shop-local-db-2"',
                 "wsrep_provider=/opt/mariadb/lib/libgalera_smm.so", 'wsrep_sst_method="mariabackup"',
                 'wsrep_sst_receive_address="10.89.0.3:4444"', "server_id=11", "read_only=ON",
                 "innodb_buffer_pool_size=64M", "binlog_format=row", "innodb_autoinc_lock_mode=2"):
        assert f"\n{line}\n" in content, line
    assert "gcache.size=32M" in content and "gmcast.listen_addr=tcp://0.0.0.0:4567" in content
    assert "bind_address=*" not in content and "wsrep_sst_auth" not in content, "the SST reads as mysql over the socket"
    assert server.server_id_of(content) == 11


def test_a_member_on_a_vm_listens_on_its_private_address_with_galeras_gcache():
    nodes, _, _ = three(container=False, labels=False)
    content = galera_set.member_config("main", SPEC, nodes.nodes[0], 10, nodes.nodes, False)
    assert "\nbind_address=10.89.0.2\n" in content and "gcache" not in content
    assert "\nwsrep_cluster_name=main\n" in content


def test_a_member_without_a_private_address_is_refused():
    nodes, _, _ = three()
    nodes.nodes[2]["private_address"] = None
    with pytest.raises(DbaError, match="shop-local-db-3` has no private address"):
        galera_set.member_config("main", SPEC, nodes.nodes[0], 10, nodes.nodes, True)


# --- The first deploy and deploying again ----------------------------------------------


def test_a_new_set_is_bootstrapped_from_its_first_member_and_the_others_join_in_order():
    nodes, cluster, sims = three()
    outcome = deploy(nodes)
    nodes.assert_done()
    assert outcome.server_ids == {"main": {NAMES[0]: 10, NAMES[1]: 11, NAMES[2]: 12}}
    assert ran(outcome) == [
        *[f"Define the server of {n}" for n in NAMES],
        *[step for n in NAMES for step in (f"Write the configuration of {n}", f"Initialize the data directory of {n}")],
        f"Bootstrap the new cluster `main` on {NAMES[0]}",
        "Set up the state transfer account of `main`",
        f"Start {NAMES[1]} and wait until it is synced", f"Start {NAMES[2]} and wait until it is synced",
        "Keep one writer in `main`"]
    assert cluster.primary == [sims[n] for n in NAMES]
    assert [sims[n].joins for n in NAMES] == [[], ["sst"], ["sst"]]
    assert all("wsrep_new_cluster" not in sims[n].config for n in NAMES), "bootstrap is off again"
    assert set(cluster.users) == {("mysql", "localhost")}
    assert [sims[n].server.variables["read_only"] for n in NAMES] == ["0", "1", "1"]
    assert all(sims[n].recovered == 0 for n in NAMES), "a new set needs no recovery"
    assert outcome.not_applied == []


def test_deploying_again_finds_everything_done():
    nodes, _, _ = deployed()
    outcome = deploy(nodes)
    assert ran(outcome) == []


def test_the_status_of_a_set_in_sync():
    nodes, cluster, _ = deployed()
    built = read(nodes)
    main = built["sets"]["main"]
    assert (built["state"], main["state"], main["tolerates"], main["writer"]) == ("ok", "ok", 1, NAMES[0])
    assert [(m["role"], m["state"], m["view"]) for m in main["members"]] == [
        ("writer", "online", "primary"), ("reader", "online", "primary"), ("reader", "online", "primary")]
    assert main["members"][0]["position"] == f"{cluster.uuid}:0"


@pytest.mark.parametrize("setting, dynamic", [("on", "true"), ("required", "false")])
def test_a_member_with_tls_uses_the_node_certificate_for_clients_galera_and_the_state_transfer(setting, dynamic):
    nodes, _, _ = three()
    content = galera_set.member_config("main", {**SPEC, "tls": setting}, nodes.nodes[0], 10, nodes.nodes, True)
    for option in ("socket.ssl=true", f"socket.ssl_ca={tls.CA_FILE}", f"socket.ssl_cert={tls.CERT_FILE}",
                   f"socket.ssl_key={tls.KEY_FILE}", f"socket.dynamic={dynamic}"):
        assert option in content, option
    assert f"[sst]\nencrypt=3\ntca={tls.CA_FILE}\ntcert={tls.CERT_FILE}\ntkey={tls.KEY_FILE}\n" in content
    assert f"\nssl_ca={tls.CA_FILE}\nssl_cert={tls.CERT_FILE}\nssl_key={tls.KEY_FILE}\n" in content
    assert ("require_secure_transport=ON" in content) is (setting == "required")
    off = galera_set.member_config("main", SPEC, nodes.nodes[0], 10, nodes.nodes, True)
    assert "socket.ssl=false" in off and "ssl_cert" not in off and "[sst]" not in off


# --- A member down -----------------------------------------------------------------------


def test_a_killed_member_reads_partial_and_rejoins_incrementally():
    nodes, cluster, sims = deployed()
    cluster.commit(5)
    sims[NAMES[1]].access.service("mariadb", "kill")
    cluster.commit(2)
    built = read(nodes)
    assert (built["state"], built["sets"]["main"]["state"], built["sets"]["main"]["tolerates"]) == (
        "degraded", "no_tolerance", 0)
    assert [m["state"] for m in built["sets"]["main"]["members"]] == ["online", "offline", "online"]
    outcome = deploy(nodes)
    assert ran(outcome) == [f"Start {NAMES[1]} and wait until it is synced"]
    assert sims[NAMES[1]].recovered == 1 and sims[NAMES[1]].joins == ["sst", "ist"], (
        "its position was recovered into grastate.dat, so it joined incrementally")
    assert read(nodes)["state"] == "ok"


def test_a_member_outside_the_primary_component_is_restarted():
    nodes, cluster, sims = deployed()
    cluster.primary.remove(sims[NAMES[2]])
    outcome = deploy(nodes)
    assert ran(outcome) == [f"Restart {NAMES[2]}, which runs outside the primary component"]
    assert sims[NAMES[2]] in cluster.primary


def test_a_killed_writer_leaves_the_set_without_writer_until_deploy_names_one():
    nodes, cluster, sims = deployed()
    sims[NAMES[0]].access.service("mariadb", "kill")
    outcome = deploy(nodes)
    assert ran(outcome) == [f"Start {NAMES[0]} and wait until it is synced", "Keep one writer in `main`"]
    assert [sims[n].server.variables["read_only"] for n in NAMES] == ["0", "1", "1"]


# --- Quorum and recovery -----------------------------------------------------------------


def test_a_survivor_without_quorum_re_forms_it_and_the_others_join():
    nodes, cluster, sims = deployed()
    cluster.commit(3)
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    built = read(nodes)
    assert built["state"] == "down" and built["sets"]["main"]["state"] == "no_quorum"
    assert built["sets"]["main"]["members"][0]["view"] == "non_primary"
    outcome = deploy(nodes)
    assert ran(outcome) == [
        *stop_failed(*NAMES[1:]), f"Re-form the quorum of `main` on {NAMES[0]}",
        f"Start {NAMES[1]} and wait until it is synced", f"Start {NAMES[2]} and wait until it is synced"]
    assert sims[NAMES[1]].joins[-1] == "ist" and sims[NAMES[2]].joins[-1] == "ist"
    assert read(nodes)["state"] == "ok" and cluster.seqno == 3


def dropped_by(name: str) -> str:
    return f"Wait until {name} drops the stopped members of `main` from its primary component"


def test_deploy_right_after_a_kill_waits_until_the_survivor_drops_the_killed_members_then_re_forms_the_quorum():
    nodes, cluster, sims = deployed()
    cluster.commit(3)
    cluster.linger = 3
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    assert sims[NAMES[0]] in cluster.primary, "the survivor still says it is primary"
    outcome = deploy(nodes)
    assert ran(outcome) == [
        dropped_by(NAMES[0]), *stop_failed(*NAMES[1:]), f"Re-form the quorum of `main` on {NAMES[0]}",
        f"Start {NAMES[1]} and wait until it is synced", f"Start {NAMES[2]} and wait until it is synced"]
    assert read(nodes)["state"] == "ok" and cluster.seqno == 3


def test_deploy_right_after_one_kill_waits_until_the_majority_drops_it_then_it_rejoins():
    nodes, cluster, sims = deployed()
    cluster.linger = 3
    sims[NAMES[2]].access.service("mariadb", "kill")
    outcome = deploy(nodes)
    assert ran(outcome) == [dropped_by(NAMES[0]), f"Start {NAMES[2]} and wait until it is synced"]
    assert read(nodes)["state"] == "ok"


def test_a_view_that_still_counts_a_member_the_engine_cannot_reach_is_waited_for_then_deploy_goes_on(monkeypatch):
    monkeypatch.setattr(galera_set, "STALE_VIEW_SECONDS", 0)
    nodes, cluster, sims = deployed()
    cut_off(sims[NAMES[2]])
    cluster.primary.append(sims[NAMES[2]])   # still in the primary component, only the engine cannot reach it
    sims[NAMES[1]].access.service("mariadb", "stop")
    outcome = deploy(nodes)
    assert ran(outcome) == [dropped_by(NAMES[0]), f"Start {NAMES[1]} and wait until it is synced"]
    assert [e["name"] for e in outcome.not_applied] == [f"{NAMES[2]}/mariadb"]


def test_a_stopped_member_the_running_arbitrator_accounts_for_is_not_waited_for():
    nodes, cluster, sims = deployed()
    sims[NAMES[2]].access.service("mariadb", "stop")
    outcome = deploy(nodes)
    assert dropped_by(NAMES[0]) not in stages(outcome)


def test_a_server_without_the_provider_plugin_re_forms_the_quorum_by_the_provider_options():
    nodes, cluster, sims = deployed()
    cluster.provider_plugin = False
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    outcome = deploy(nodes)
    assert ran(outcome)[2] == f"Re-form the quorum of `main` on {NAMES[0]}"
    assert read(nodes)["state"] == "ok"


def test_survivors_are_not_trusted_when_a_stopped_member_is_further_on():
    nodes, cluster, sims = deployed()
    survivor, ahead, other = (sims[n] for n in NAMES)
    cluster.primary.remove(survivor)          # partitioned away first
    cluster.commit(4)                         # the other two go on
    ahead.access.service("mariadb", "stop")   # then both stop
    other.access.service("mariadb", "kill")
    outcome = deploy(nodes)
    assert f"Re-form the quorum of `main` on {NAMES[0]}" not in stages(outcome)
    assert ran(outcome)[:3] == [
        *stop_failed(NAMES[2]),
        f"Stop the server of {NAMES[0]}, since a stopped member is further on: the set is recovered from it",
        "Recover the last positions of `main`"]
    assert ran(outcome)[3] in (f"Bootstrap `main` from node {n} at {cluster.uuid}:4" for n in NAMES[1:])
    assert cluster.seqno == 4 and all(sims[n].seqno == 4 for n in NAMES), "no write was lost"


def test_a_set_stopped_cleanly_is_bootstrapped_from_its_last_position():
    nodes, cluster, sims = deployed()
    cluster.commit(7)
    for name in (NAMES[0], NAMES[2], NAMES[1]):
        sims[name].access.service("mariadb", "stop")
    assert sims[NAMES[1]].grastate.safe_to_bootstrap
    assert read(nodes)["sets"]["main"]["state"] == "unavailable"
    outcome = deploy(nodes)
    # all at 7, so the later member, as upstream chooses; it is marked safe to bootstrap
    assert ran(outcome) == [
        f"Bootstrap `main` from node {NAMES[2]} at {cluster.uuid}:7",
        f"Start {NAMES[0]} and wait until it is synced", f"Start {NAMES[1]} and wait until it is synced",
        "Keep one writer in `main`"]
    assert all(sims[n].recovered == 0 for n in NAMES), "the state files told enough"
    assert sims[NAMES[0]].joins[-1] == "ist" and cluster.seqno == 7
    assert "wsrep_new_cluster" not in sims[NAMES[2]].config
    assert read(nodes)["state"] == "ok"


def test_a_set_that_crashed_is_recovered_from_its_most_advanced_member():
    nodes, cluster, sims = deployed()
    cluster.commit(2)
    sims[NAMES[0]].access.service("mariadb", "kill")
    cluster.commit(3)
    sims[NAMES[2]].access.service("mariadb", "kill")  # NAMES[1] loses quorum alone
    sims[NAMES[1]].access.service("mariadb", "kill")
    outcome = deploy(nodes)
    assert ran(outcome)[:5] == [*stop_failed(*NAMES), "Recover the last positions of `main`",
                                f"Bootstrap `main` from node {NAMES[2]} at {cluster.uuid}:5"]
    grastate = sims[NAMES[2]].grastate
    assert grastate.seqno == -1, "running again"
    assert cluster.seqno == 5 and read(nodes)["state"] == "ok"


def test_a_failed_bootstrap_leaves_no_bootstrap_in_the_option_file():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.service("mariadb", "stop")
    source = sims[NAMES[2]]
    real_start = source.start

    def failing():
        real_start()
        source.service = "failed"
    source.start = failing
    with pytest.raises(DbaError, match="is not ready: its server is failed"):
        deploy(nodes)
    assert "wsrep_new_cluster" not in source.config
    assert not source.access.starts_at_boot("mariadb")


def test_a_bootstrapped_member_starts_at_boot_only_once_the_bootstrap_is_out_of_its_option_file():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.service("mariadb", "stop")
    source, real_put, seen = sims[NAMES[2]], sims[NAMES[2]]._put_file, []

    def put(call):
        if call["path"] == server.CONFIG_FILE:   # what a boot would read until this write
            seen.append(("wsrep_new_cluster" in source.config, source.access.starts_at_boot("mariadb")))
        return real_put(call)
    source.access.stub("put_file", answer=put)
    deploy(nodes)
    assert seen == [(False, False), (True, False)]
    assert all(sims[n].access.starts_at_boot("mariadb") for n in NAMES)


def test_a_start_after_a_cut_off_bootstrap_leaves_no_bootstrap_for_a_boot():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].stop(clean=True)   # ended by itself: still enabled
    source = sims[NAMES[2]]
    source.config = galera_set.bootstrap_config(source.config)
    real_put, at_boot = source._put_file, []

    def put(call):
        if call["path"] == server.CONFIG_FILE and b"wsrep_new_cluster" in call["data"]:
            at_boot.append(source.access.starts_at_boot("mariadb"))
        return real_put(call)
    source.access.stub("put_file", answer=put)
    commands.run_sets(engine.Stages(FakeTask()), "start", ["main"], SETS, engine_nodes(nodes))
    assert at_boot == [False], "disabled before the bootstrap is written"
    assert all("wsrep_new_cluster" not in sims[n].config for n in NAMES)
    assert all(sims[n].access.starts_at_boot("mariadb") for n in NAMES)


def test_a_node_start_puts_back_the_option_file_a_cut_off_bootstrap_left():
    nodes, cluster, sims = deployed()
    source = sims[NAMES[0]]
    source.config = galera_set.bootstrap_config(source.config)
    source.access.not_at_boot.add("mariadb")
    commands.run(engine.Stages(FakeTask()), "start", source.access.node, "mariadb", engine_nodes(nodes), SETS)
    assert "wsrep_new_cluster" not in source.config and source.access.starts_at_boot("mariadb")


def test_a_set_whose_members_all_rebooted_is_recovered_by_a_start():
    nodes, cluster, sims = deployed()
    cluster.commit(3)
    for name in NAMES:   # each stops cleanly with its node; none finds a cluster at its boot
        sims[name].stop(clean=True)
    for name in NAMES:
        sims[name].start()
    assert [sims[n].service for n in NAMES] == ["failed"] * 3
    assert all(sims[n].access.starts_at_boot("mariadb") for n in NAMES)
    commands.run_sets(engine.Stages(FakeTask()), "start", ["main"], SETS, engine_nodes(nodes))
    assert read(nodes)["state"] == "ok"
    assert all(sims[n].access.starts_at_boot("mariadb") for n in NAMES), "the recovery's stops are undone"


def test_running_members_set_up_before_servers_started_at_boot_do_after_a_deploy_without_a_restart():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.not_at_boot.add("mariadb")
    assert {c["reason"] for c in engine.plan(SETS, engine_nodes(nodes), [])[0]} == {engine.NOT_AT_BOOT}
    starts = [len(sims[n].started_with) for n in NAMES]
    assert ran(deploy(nodes)) == [f"Have the server of {n} start with its node" for n in NAMES]
    assert [len(sims[n].started_with) for n in NAMES] == starts
    assert engine.plan(SETS, engine_nodes(nodes), [])[0] == []


def test_members_of_different_cluster_states_are_left_to_a_person():
    nodes, cluster, sims = deployed()
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    sims[NAMES[1]].grastate = galera_state.GaleraState("2.1", next(_UUIDS), 9, False)
    with pytest.raises(DbaError, match="stopped in another cluster state"):
        deploy(nodes)


def test_a_member_whose_state_is_unknown_stops_a_recovery():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.service("mariadb", "kill")
    sims[NAMES[2]].service = "unknown"
    with pytest.raises(DbaError, match="the state of shop-local-db-3 cannot be read"):
        deploy(nodes)


# --- A new configuration -----------------------------------------------------------------


def test_a_new_configuration_restarts_the_members_one_by_one_the_writer_last():
    nodes, cluster, sims = deployed()
    new = {"main": {**SPEC, "options": {"innodb_buffer_pool_size": "128M"}}}
    cluster.commit(2)
    outcome = engine.deploy(FakeTask(), new, engine.Nodes(nodes.nodes, nodes.access))
    assert ran(outcome)[-4:] == [
        f"Restart {NAMES[1]} with its new configuration", f"Restart {NAMES[2]} with its new configuration",
        f"Move the writes of `main` from {NAMES[0]} to {NAMES[1]}", f"Restart {NAMES[0]} with its new configuration"]
    assert [sims[n].server.variables["read_only"] for n in NAMES] == ["1", "0", "1"], "the set took writes all along"
    assert all(sims[n].restart_mark == b"" for n in NAMES)
    assert all("128M" in sims[n].config for n in NAMES) and len(cluster.primary) == 3
    assert [sims[n].joins[-1] for n in NAMES] == ["ist"] * 3 and cluster.seqno == 2


def test_a_new_configuration_is_not_restarted_into_a_lost_majority(monkeypatch):
    nodes, cluster, sims = deployed()
    new = {"main": {**SPEC, "options": {"innodb_buffer_pool_size": "128M"}}}
    real = galera_set.rejoin

    def rejoin(access, task):   # a member drops out while the rolling restart runs
        result = real(access, task)
        sims[NAMES[2]].access.service("mariadb", "kill")
        return result

    monkeypatch.setattr(galera_set, "rejoin", rejoin)
    with pytest.raises(DbaError, match=f"To restart `{NAMES[0]}` would leave the primary component of `main` with 1 "
                                       "of 3 votes"):
        engine.deploy(FakeTask(), new, engine.Nodes(nodes.nodes, nodes.access))
    assert sims[NAMES[0]].server.variables["read_only"] == "0" and sims[NAMES[0]].restart_mark == b"pending\n", (
        "the writes stay, and the next deploy restarts it")


def test_a_running_member_whose_service_changed_is_restarted_into_it():
    nodes, cluster, sims = deployed()
    sim = sims[NAMES[1]]
    sim.access.stub("define_service", answer=lambda call: True)   # e.g. a new image
    outcome = deploy(nodes)
    assert ran(outcome) == [f"Define the server of {NAMES[1]}", f"Restart {NAMES[1]} with its new configuration"]
    assert sim.restart_mark == b"" and sim.joins[-1] == "ist"


def test_options_a_running_member_takes_at_run_time_are_set_without_a_restart():
    nodes, cluster, sims = deployed()
    new = {"main": {**SPEC, "options": {**SPEC.get("options", {}), "sync_binlog": 1}}}
    plan = engine.plan(new, engine.Nodes(nodes.nodes, nodes.access), [])[0]
    assert {c["reason"] for c in plan} == {
        "Its configuration differs from what the file asks for in settings the server takes at run time: deploy "
        "sets them on the running server and writes the file, without a restart."}
    outcome = engine.deploy(FakeTask(), new, engine.Nodes(nodes.nodes, nodes.access))
    assert not [s for s in ran(outcome) if s.startswith("Restart")]
    assert [s for s in ran(outcome) if s.startswith("Set the changed")] == [
        f"Set the changed options on the running server of {n}" for n in NAMES]
    assert all(sims[n].server.variables["sync_binlog"] == "1" and "\nsync_binlog=1\n" in sims[n].config
               for n in NAMES)
    assert all(sims[n].restart_mark in (b"", None) for n in NAMES) and len(cluster.primary) == 3


def test_a_new_member_list_alone_is_written_without_a_restart():
    nodes, cluster, sims = deployed()
    old = sims[NAMES[0]].config
    sims[NAMES[0]].config = old.replace("gcomm://10.89.0.2,10.89.0.3,10.89.0.4", "gcomm://10.89.0.2")
    plan = engine.plan(SETS, engine.Nodes(nodes.nodes, nodes.access), [])[0]
    assert [c["reason"] for c in plan] == [
        "Its configuration differs from what the file asks for in settings read at a start only, such as the "
        "members to join: deploy writes the file, without a restart."]
    outcome = deploy(nodes)
    assert ran(outcome) == [f"Write the configuration of {NAMES[0]}"]
    assert sims[NAMES[0]].config == old and sims[NAMES[0]].restart_mark in (b"", None)


def test_a_restart_an_earlier_deploy_left_is_planned_whatever_else_differs():
    nodes, _, sims = deployed()
    sims[NAMES[0]].config = sims[NAMES[0]].config.replace("gcomm://10.89.0.2,", "gcomm://")
    sims[NAMES[0]].restart_mark = b"pending\n"
    plan = engine.plan(SETS, engine.Nodes(nodes.nodes, nodes.access), [])[0]
    assert [c["reason"] for c in plan] == [
        "Its server runs an older configuration or service, which an earlier deploy wrote: deploy restarts the "
        "member, one at a time."]


# --- The plan -------------------------------------------------------------------------------


def test_the_plan_of_a_new_set_installs_every_member():
    nodes = FakeNodes([])
    changes, not_applied = engine.plan(SETS, engine.Nodes([], nodes.access), [
        {"name": n, "group": "db", "set": "main", "components": ["mariadb"]} for n in NAMES])
    assert [(c["op"], c["name"]) for c in changes] == [("install", f"{n}/mariadb") for n in NAMES]
    assert not_applied == []


def test_the_plan_of_a_set_in_sync_is_empty_and_says_what_deploy_repairs():
    nodes, cluster, sims = deployed()
    plan = lambda: engine.plan(SETS, engine.Nodes(nodes.nodes, nodes.access), [])[0]  # noqa: E731
    assert plan() == []
    sims[NAMES[1]].access.service("mariadb", "kill")
    assert [(c["name"], c["reason"]) for c in plan()] == [
        (f"{NAMES[1]}/mariadb", "Its server is failed: deploy starts it, and it joins the set.")]
    for name in (NAMES[0], NAMES[2]):
        sims[name].access.service("mariadb", "stop")
    assert {c["reason"] for c in plan()} == {
        "No member of the set runs: deploy bootstraps it - from the most advanced member where the set ran before, "
        "else from its first member."}


# --- What the review found ----------------------------------------------------------------


def test_a_bootstrap_whose_option_file_cannot_be_put_back_fails():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.service("mariadb", "stop")
    source = sims[NAMES[2]]
    real_put = source._put_file

    def put(call):
        if call["path"] == server.CONFIG_FILE and "wsrep_new_cluster" in (source.config or "") \
                and "wsrep_new_cluster" not in call["data"].decode():
            raise DbaError("the engine went away")
        return real_put(call)
    source.access.stub("put_file", answer=put)
    with pytest.raises(DbaError, match="the engine went away"):
        deploy(nodes)
    source.access.stub("put_file", answer=real_put)
    outcome = deploy(nodes)   # the next deploy writes the option file again
    assert "wsrep_new_cluster" not in source.config and read(nodes)["state"] == "ok"
    assert f"Write the configuration of {NAMES[2]}" in ran(outcome)


def test_a_member_that_starts_while_deploy_prepares_stops_the_bootstrap(monkeypatch):
    nodes, cluster, sims = deployed()
    cluster.commit(2)
    for name in NAMES:
        sims[name].access.service("mariadb", "kill")
    real = galera_set._recover_position

    def recover(access):
        found = real(access)
        late = sims[NAMES[1]]
        if access is late.access:   # its restart policy brought it back, and it formed a component
            late.service, cluster.primary = "running", [late]
        return found
    monkeypatch.setattr(galera_set, "_recover_position", recover)
    with pytest.raises(DbaError, match="changed while deploy prepared"):
        deploy(nodes)
    assert cluster.primary == [sims[NAMES[1]]], "nothing was bootstrapped next to it"


def test_a_new_configuration_left_by_a_failed_deploy_is_still_restarted():
    nodes, cluster, sims = deployed()
    new = {"main": {**SPEC, "options": {"innodb_buffer_pool_size": "128M"}}}
    sims[NAMES[2]].access.service("mariadb", "kill")
    broken = sims[NAMES[2]]
    real_start = broken.start

    def failing():
        broken.service = "failed"
    broken.start = failing
    with pytest.raises(DbaError):
        engine.deploy(FakeTask(), new, engine.Nodes(nodes.nodes, nodes.access))
    broken.start = real_start
    changes = engine.plan(new, engine.Nodes(nodes.nodes, nodes.access), [])[0]
    assert {c["name"] for c in changes if "older configuration" in c["reason"]} == {
        f"{n}/mariadb" for n in NAMES[:2]}
    outcome = engine.deploy(FakeTask(), new, engine.Nodes(nodes.nodes, nodes.access))
    assert [s for s in ran(outcome) if s.startswith(("Restart", "Move"))] == [
        f"Restart {NAMES[1]} with its new configuration", f"Move the writes of `main` from {NAMES[0]} to {NAMES[1]}",
        f"Restart {NAMES[0]} with its new configuration"]
    assert all(sims[n].restart_mark == b"" for n in NAMES)


def test_a_recovery_over_members_of_different_cluster_states_is_left_to_a_person():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.service("mariadb", "stop")
    sims[NAMES[1]].grastate = galera_state.GaleraState("2.1", next(_UUIDS), 9, False)
    with pytest.raises(DbaError, match="different cluster states"):
        deploy(nodes)
    assert not cluster.primary


def test_members_without_state_files_are_asked_before_a_new_cluster_overwrites_them():
    nodes, cluster, sims = deployed()
    cluster.commit(4)
    for name in NAMES:
        sims[name].access.service("mariadb", "stop")
        sims[name].grastate, sims[name].cache = None, False   # removed by hand
    uuid = cluster.uuid
    outcome = deploy(nodes)
    assert "Bootstrap the new cluster `main`" not in " ".join(ran(outcome))
    assert cluster.uuid == uuid and cluster.seqno == 4, "the data kept its cluster state"


def test_a_running_member_that_does_not_answer_stops_a_recovery():
    nodes, cluster, sims = deployed()
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    sims[NAMES[0]].server.up = False
    with pytest.raises(DbaError, match="shop-local-db-1 runs but does not answer yet"):
        deploy(nodes)
    assert sims[NAMES[0]].service == "running", "not stopped"


def test_the_plan_says_that_deploy_re_forms_a_lost_quorum():
    nodes, cluster, sims = deployed()
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    changes = engine.plan(SETS, engine.Nodes(nodes.nodes, nodes.access), [])[0]
    assert {c["reason"] for c in changes} == {
        "No member runs in a primary component: deploy re-forms the quorum on the most advanced member that runs, "
        "or recovers the set from a stopped member that is further on."}
    assert len(changes) == 3


def test_an_unreadable_state_file_is_an_error_not_a_new_member():
    nodes, cluster, sims = deployed()
    access = sims[NAMES[0]].access
    access.stub("run", answer=lambda call: Result(1, b"", b"cat: grastate.dat: Permission denied"))
    with pytest.raises(DbaError, match="cannot be read: cat: grastate.dat: Permission denied"):
        galera_set._grastate(access)


# --- Node commands ----------------------------------------------------------------------------


def engine_nodes(nodes):
    return engine.Nodes(nodes.nodes, nodes.access)


def node_of(nodes, name: str) -> dict:
    return next(n for n in nodes.nodes if n["name"] == name)


def test_a_stop_is_refused_where_the_primary_component_would_lose_its_majority():
    nodes, cluster, sims = deployed()
    on = engine_nodes(nodes)

    def check(action, name):
        return galera_set.check_node_command(action, "main", node_of(nodes, name), on)

    assert check("stop", NAMES[0]) is None and check("restart", NAMES[1]) is None
    sims[NAMES[0]].access.service("mariadb", "stop")
    assert check("stop", NAMES[1]) == (
        "To stop `shop-local-db-2` would leave the primary component of `main` with 1 of 3 votes, no majority: "
        "start or add a member first.")
    assert check("restart", NAMES[2]).startswith("To restart `shop-local-db-3`")
    assert check("kill", NAMES[1]) is None and check("start", NAMES[0]) is None
    assert check("stop", NAMES[0]) is None, "a stopped member takes nothing from the component"


def test_removing_a_member_stops_it_cleanly_and_keeps_three_votes():
    names = [*NAMES, "shop-local-db-4"]
    nodes, cluster, sims = three(names=names)
    deploy(nodes)
    on = engine_nodes(nodes)
    outcome_stages = engine.Stages(FakeTask())
    galera_set.remove_member(outcome_stages, "main", SPEC, node_of(nodes, names[3]), on)
    assert sims[names[3]].service == "stopped" and len(cluster.primary) == 3
    with pytest.raises(DbaError, match="leave `main` with 2 votes; a Galera set keeps at least three"):
        galera_set.remove_member(outcome_stages, "main", SPEC, node_of(nodes, NAMES[2]),
                                 engine.Nodes(nodes.nodes[:3], nodes.access))


def test_a_rebuilt_member_joins_by_a_full_transfer_from_its_donor():
    nodes, cluster, sims = deployed()
    cluster.commit(6)
    on = engine_nodes(nodes)
    stages_ = engine.Stages(FakeTask())
    galera_set.rebuild_member(stages_, "main", SPEC, node_of(nodes, NAMES[1]), on, NAMES[2])
    rebuilt = sims[NAMES[1]]
    assert rebuilt.joins[-1] == "sst" and rebuilt.seqno == 6
    assert 'wsrep_sst_donor="shop-local-db-3"' in rebuilt.started_with[-1]
    assert "wsrep_sst_donor" not in rebuilt.config, "the donor is for that start only"
    assert [s["name"] for s in stages_.records if s["status"] == "succeeded"] == [
        f"Stop the server of {NAMES[1]}", f"Remove the data of {NAMES[1]}",
        f"Initialize the data directory of {NAMES[1]}",
        f"Start {NAMES[1]} and wait until it is synced, by a full state transfer from {NAMES[2]}"]
    assert read(nodes)["state"] == "ok"


def test_a_rebuild_that_would_cost_the_quorum_or_has_no_online_donor_is_refused():
    nodes, cluster, sims = deployed()
    on = engine_nodes(nodes)
    sims[NAMES[2]].access.service("mariadb", "stop")
    with pytest.raises(DbaError, match="with 1 of 3 votes"):
        galera_set.rebuild_member(engine.Stages(FakeTask()), "main", SPEC, node_of(nodes, NAMES[1]), on, None)
    sims[NAMES[2]].access.service("mariadb", "start")
    with pytest.raises(DbaError, match="The donor `nobody` is not online"):
        galera_set.rebuild_member(engine.Stages(FakeTask()), "main", SPEC, node_of(nodes, NAMES[1]), on, "nobody")
    assert sims[NAMES[1]].service == "running", "nothing was touched"


# --- Start, stop and restart of the set -------------------------------------------------------


def set_command(nodes, action) -> tuple:
    """Runs a set command as the deployment does: the stages that did something, and the notes."""
    on = engine_nodes(nodes)
    commands.check_sets(action, ["main"], SETS, on)
    done = engine.Stages(FakeTask())
    notes = commands.run_sets(done, action, ["main"], SETS, on)
    return [s["name"] for s in done.records if s["status"] == "succeeded"], notes


def test_a_set_stops_its_writer_last_and_starts_again_from_its_last_position():
    nodes, cluster, sims = deployed()
    cluster.commit(4)
    stopped, _ = set_command(nodes, "stop")
    assert stopped == [f"Stop mariadb on {n}" for n in (NAMES[1], NAMES[2], NAMES[0])]
    assert all(sims[n].service == "stopped" for n in NAMES) and sims[NAMES[0]].grastate.safe_to_bootstrap
    assert read(nodes)["sets"]["main"]["state"] == "unavailable"

    started, notes = set_command(nodes, "start")
    assert started == [
        f"Bootstrap `main` from node {NAMES[2]} at {cluster.uuid}:4",   # all at 4: the later member, as upstream
        f"Start {NAMES[0]} and wait until it is synced", f"Start {NAMES[1]} and wait until it is synced",
        "Keep one writer in `main`"] and notes == []
    assert cluster.seqno == 4 and [sims[n].joins[-1] for n in NAMES[:2]] == ["ist", "ist"]
    assert [sims[n].server.variables["read_only"] for n in NAMES] == ["0", "1", "1"]
    assert read(nodes)["state"] == "ok"
    again, _ = set_command(nodes, "start")
    assert again == [], "a set that runs is started"


def test_starting_a_set_without_quorum_re_forms_it_on_the_survivor():
    nodes, cluster, sims = deployed()
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    started, _ = set_command(nodes, "start")
    assert f"Re-form the quorum of `main` on {NAMES[0]}" in started and read(nodes)["state"] == "ok"


def test_starting_a_set_right_after_a_kill_waits_for_the_survivors_view_first():
    nodes, cluster, sims = deployed()
    cluster.linger = 3
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    started, _ = set_command(nodes, "start")
    assert started.index(dropped_by(NAMES[0])) < started.index(f"Re-form the quorum of `main` on {NAMES[0]}")
    assert read(nodes)["state"] == "ok"


def test_a_rolling_restart_restarts_the_readers_then_moves_the_writes_then_restarts_the_old_writer():
    nodes, cluster, sims = deployed()
    cluster.commit(3)
    sims[NAMES[1]].restart_mark = b"pending\n"   # an earlier deploy's file
    restarted, notes = set_command(nodes, "restart")
    assert restarted == [
        f"Restart {NAMES[1]} and wait until it is synced", f"Restart {NAMES[2]} and wait until it is synced",
        f"Move the writes of `main` from {NAMES[0]} to {NAMES[1]}", f"Restart {NAMES[0]} and wait until it is synced"]
    assert notes == [f"The writes of `main` moved from {NAMES[0]} to {NAMES[1]}."]
    assert [sims[n].server.variables["read_only"] for n in NAMES] == ["1", "0", "1"]
    assert [sims[n].joins[-1] for n in NAMES] == ["ist", "ist", "ist"] and cluster.seqno == 3
    assert sims[NAMES[1]].restart_mark == b"", "it read its new option file"
    assert read(nodes)["state"] == "ok"


def test_a_rolling_restart_starts_a_stopped_member_first_and_restarts_it_no_more():
    nodes, cluster, sims = deployed()
    sims[NAMES[2]].access.service("mariadb", "stop")
    restarted, _ = set_command(nodes, "restart")
    assert restarted == [
        f"Start {NAMES[2]} and wait until it is synced", f"Restart {NAMES[1]} and wait until it is synced",
        f"Move the writes of `main` from {NAMES[0]} to {NAMES[1]}", f"Restart {NAMES[0]} and wait until it is synced"]


def test_a_rolling_restart_needs_a_primary_component_and_keeps_its_majority(monkeypatch):
    nodes, cluster, sims = deployed()
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    with pytest.raises(DbaError, match="No member of `main` is in a primary component, and a rolling restart keeps "
                                       "one up: start the set, or deploy, to form it first."):
        set_command(nodes, "restart")

    nodes, cluster, sims = deployed()
    # a member that drops out while the restart runs: the next restart would leave no majority
    real = galera_set.rejoin

    def rejoin(access, task):
        result = real(access, task)
        sims[NAMES[2]].access.service("mariadb", "kill")
        return result

    monkeypatch.setattr(galera_set, "rejoin", rejoin)
    with pytest.raises(DbaError, match=f"To restart `{NAMES[0]}` would leave the primary component of `main` with 1 "
                                       "of 3 votes"):
        set_command(nodes, "restart")
    assert sims[NAMES[0]].server.variables["read_only"] == "0", "the writes stay where they are"


# --- The recover action -----------------------------------------------------------------------


def act(nodes, action, confirm=None, **options) -> tuple:
    """Runs an action as engine.act does: the stages that did something, and its summary."""
    outcome = engine.act(FakeTask(), action, "main", SPEC, engine_nodes(nodes), options=options, confirm=confirm)
    return ran(outcome), outcome.summary


def recover(nodes, confirm=None, **options) -> tuple:
    return act(nodes, "recover", confirm, **options)


def cut_off(sim) -> None:
    """Its node stops answering, its server as it was (gone with it, or running on unseen)."""
    sim.cluster.primary = [n for n in sim.cluster.primary if n is not sim]
    for method in ("service", "run", "get_file", "put_file", "define_service"):
        sim.access.stub(method, raises=NodeUnreachable(f"`{sim.name}` does not answer"))


def test_deploy_goes_on_without_a_member_that_does_not_answer_while_a_primary_component_runs():
    nodes, cluster, sims = deployed()
    cut_off(sims[NAMES[2]])
    outcome = deploy(nodes)
    assert outcome.not_applied == [{"what": "component", "name": f"{NAMES[2]}/mariadb", "message": (
        f"`{NAMES[2]}` does not answer: `main` was set up without it. A later deploy brings it in once it answers.")}]
    assert {sims[n] for n in NAMES[:2]} <= set(cluster.primary)


def test_a_crashed_set_starts_from_the_members_that_answer_where_they_hold_a_majority():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.service("mariadb", "kill")
    cut_off(sims[NAMES[2]])
    done, notes = set_command(nodes, "start")
    assert set(cluster.primary) == {sims[n] for n in NAMES[:2]}
    assert f"`main` was started while `{NAMES[2]}` does not answer." in str(notes)


def test_a_recovery_from_a_chosen_member_that_does_not_answer_is_refused():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.service("mariadb", "kill")
    cut_off(sims[NAMES[1]])
    with pytest.raises(DbaError, match=f"`{NAMES[1]}`, the member chosen to recover `main` from, does not answer"):
        recover(nodes, **{"from": NAMES[1]}, confirm=NAMES[1])
    assert all(sims[n].service == "failed" for n in (NAMES[0], NAMES[2])), "nothing was touched"


def test_a_repair_is_refused_where_a_member_that_answers_left_cleanly_since_one_left_out_may_have_gone_on():
    nodes, cluster, sims = deployed()
    for name in NAMES[:2]:
        sims[name].access.service("mariadb", "stop")
    cluster.commit(5)   # the last member, alone, still commits
    sims[NAMES[2]].access.service("mariadb", "kill")
    cut_off(sims[NAMES[2]])
    with pytest.raises(DbaError, match=f"`{NAMES[0]}`, `{NAMES[1]}` of `main` left the primary component cleanly"):
        set_command(nodes, "start")
    with pytest.raises(DbaError, match="left the primary component cleanly"):
        deploy(nodes)
    assert all(sims[n].service == "stopped" for n in NAMES[:2])


def test_a_repair_is_refused_where_the_members_that_answer_hold_no_majority():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.service("mariadb", "stop")
    cut_off(sims[NAMES[1]])
    cut_off(sims[NAMES[2]])
    with pytest.raises(DbaError, match=f"`{NAMES[1]}`, `{NAMES[2]}` do not answer, and no member of `main` "
                                       "that answers is in a primary component: the 1 that answer hold no majority of "
                                       "the set's 3 votes"):
        deploy(nodes)
    with pytest.raises(DbaError, match="hold no majority"):
        recover(nodes)


def test_recover_is_the_galera_sets_action():
    assert engine.actions("galera") == ["failover", "recover", "switchover"]


def test_recover_by_default_re_forms_the_quorum_on_the_survivor():
    nodes, cluster, sims = deployed()
    cluster.commit(3)
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    done, summary = recover(nodes)
    assert done == [*stop_failed(*NAMES[1:]), f"Re-form the quorum of `main` on {NAMES[0]}",
                    f"Start {NAMES[1]} and wait until it is synced", f"Start {NAMES[2]} and wait until it is synced"]
    assert summary == f"The quorum of `main` was re-formed on {NAMES[0]}."
    assert read(nodes)["state"] == "ok" and cluster.seqno == 3


def test_recover_by_default_bootstraps_a_stopped_set_from_its_most_advanced_member():
    nodes, cluster, sims = deployed()
    cluster.commit(2)
    sims[NAMES[0]].access.service("mariadb", "stop")
    cluster.commit(3)
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "stop")
    done, summary = recover(nodes)
    assert done[0] == f"Bootstrap `main` from node {NAMES[2]} at {cluster.uuid}:5"
    assert summary == f"`main` was bootstrapped from {NAMES[2]}." and cluster.seqno == 5
    assert [sims[n].server.variables["read_only"] for n in NAMES] == ["0", "1", "1"]


def test_recover_is_refused_while_a_primary_component_runs():
    nodes, cluster, sims = deployed()
    sims[NAMES[2]].access.service("mariadb", "stop")
    with pytest.raises(DbaError, match=r"`main` has a primary component \(shop-local-db-1, shop-local-db-2\): "
                                       "there is nothing to recover. Start the set, or deploy"):
        recover(nodes)


def test_recover_checks_its_options_before_it_touches_anything():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.service("mariadb", "stop")
    with pytest.raises(DbaError, match="`method` is one of `auto`, `quorum`, `full`; `fast` is none of them."):
        recover(nodes, method="fast")
    with pytest.raises(DbaError, match="`from` names `nobody`, which is no member of `main`. Its members: "):
        recover(nodes, **{"from": "nobody"}, confirm="nobody")
    with pytest.raises(DbaError, match=f'To do it, pass `confirm`: "{NAMES[1]}".'):
        recover(nodes, **{"from": NAMES[1]})
    assert all(sims[n].service == "stopped" for n in NAMES)


def test_the_quorum_method_needs_a_running_member_that_is_not_behind():
    nodes, cluster, sims = deployed()
    for name in NAMES:
        sims[name].access.service("mariadb", "stop")
    with pytest.raises(DbaError, match="No member of `main` runs, and the quorum is re-formed on a running member: "
                                       r"the method `full` \(or `auto`\) bootstraps"):
        recover(nodes, method="quorum")

    nodes, cluster, sims = deployed()
    survivor, ahead, other = (sims[n] for n in NAMES)
    cluster.primary.remove(survivor)
    cluster.commit(4)
    ahead.access.service("mariadb", "stop")
    other.access.service("mariadb", "kill")
    with pytest.raises(DbaError, match="A stopped member of `main` is further on than the members that run"):
        recover(nodes, method="quorum")
    assert survivor.service == "running", "the survivor was left as it was"


def test_the_full_method_stops_the_survivor_and_bootstraps_from_the_most_advanced_member():
    nodes, cluster, sims = deployed()
    cluster.commit(3)
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    done, summary = recover(nodes, method="full")
    assert done[:4] == [
        *stop_failed(*NAMES[1:]),
        f"Stop the server of {NAMES[0]}, so that the set is bootstrapped from its most advanced member",
        "Recover the last positions of `main`"]
    assert summary.startswith("`main` was bootstrapped from ") and cluster.seqno == 3
    assert read(nodes)["state"] == "ok"


def test_a_confirmed_from_bootstraps_from_that_member_over_another_cluster_state():
    nodes, cluster, sims = deployed()
    cluster.commit(5)
    for name in NAMES:
        sims[name].access.service("mariadb", "stop")
    stranger = galera_state.GaleraState("2.1", next(_UUIDS), 9, False)
    sims[NAMES[1]].grastate = stranger
    with pytest.raises(DbaError, match="different cluster states.*run the `recover` action with its name in `from`"):
        recover(nodes)
    old = cluster.uuid
    done, summary = recover(nodes, **{"from": NAMES[0]}, confirm=NAMES[0])
    assert done[0] == f"Bootstrap `main` from {NAMES[0]}, as chosen, at {old}:5"
    assert summary == f"`main` was bootstrapped from {NAMES[0]}."
    assert cluster.uuid == old and cluster.seqno == 5
    assert sims[NAMES[1]].joins[-1] == "sst", "the member of the other state took the chosen member's data"
    assert sims[NAMES[2]].joins[-1] == "ist", "the member at the chosen member's position kept its state"
    assert [sims[n].server.variables["read_only"] for n in NAMES] == ["0", "1", "1"], "the chosen member writes"
    assert read(nodes)["state"] == "ok"


def test_a_confirmed_from_keeps_the_state_of_members_behind_it_for_an_incremental_transfer():
    nodes, cluster, sims = deployed()
    chosen, ahead, behind = (sims[n] for n in NAMES)
    cluster.commit(2)
    behind.access.service("mariadb", "stop")   # at 2
    cluster.commit(3)
    chosen.access.service("mariadb", "stop")   # at 5
    cluster.commit(2)
    ahead.access.service("mariadb", "stop")   # at 7
    done, _ = recover(nodes, **{"from": NAMES[0]}, confirm=NAMES[0])
    why = f"so that it takes the data of {NAMES[0]} by a full state transfer"
    assert f"Remove the Galera state of {NAMES[1]}, {why}" in done
    assert f"Remove the Galera state of {NAMES[2]}, {why}" not in done
    assert (ahead.joins[-1], behind.joins[-1]) == ("sst", "ist")
    assert cluster.seqno == 5 and read(nodes)["state"] == "ok"


def test_a_confirmed_crashed_from_has_its_position_recovered_once():
    nodes, cluster, sims = deployed()
    cluster.commit(4)
    for name in reversed(NAMES):
        sims[name].access.service("mariadb", "kill")
    before = {n: sims[n].recovered for n in NAMES}
    done, _ = recover(nodes, **{"from": NAMES[0]}, confirm=NAMES[0])
    assert f"Bootstrap `main` from {NAMES[0]}, as chosen, at {cluster.uuid}:4" in done
    assert all(sims[n].recovered == before[n] + 1 for n in NAMES), "the kept members' positions were not recovered again"
    assert [sims[n].joins[-1] for n in NAMES[1:]] == ["ist", "ist"]


def test_a_confirmed_running_from_re_forms_the_quorum_on_it_even_behind_a_stopped_member():
    nodes, cluster, sims = deployed()
    survivor, ahead, other = (sims[n] for n in NAMES)
    cluster.primary.remove(survivor)
    cluster.commit(4)
    ahead.access.service("mariadb", "stop")
    other.access.service("mariadb", "kill")
    done, summary = recover(nodes, **{"from": NAMES[0]}, confirm=NAMES[0])
    why = f"so that it takes the data of {NAMES[0]} by a full state transfer"
    assert done[1:6] == [
        f"Re-form the quorum of `main` on {NAMES[0]}", f"Remove the Galera state of {NAMES[1]}, {why}",
        f"Remove the Galera state of {NAMES[2]}, {why}", f"Start {NAMES[1]} and wait until it is synced",
        f"Start {NAMES[2]} and wait until it is synced"]
    assert summary == f"The quorum of `main` was re-formed on {NAMES[0]}."
    assert cluster.seqno == 0 and read(nodes)["state"] == "ok", "what the others committed after it is gone"


def test_a_confirmed_running_from_with_the_full_method_is_bootstrapped():
    nodes, cluster, sims = deployed()
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    done, _ = recover(nodes, method="full", **{"from": NAMES[0]}, confirm=NAMES[0])
    assert done[2:4] == [f"Stop the server of {NAMES[0]}, so that the set is bootstrapped from {NAMES[0]}",
                         f"Bootstrap `main` from {NAMES[0]}, as chosen, at {cluster.uuid}:0"]
    assert read(nodes)["state"] == "ok"


def test_a_confirmed_stopped_from_cannot_re_form_the_quorum():
    nodes, cluster, sims = deployed()
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "kill")
    with pytest.raises(DbaError, match=f"`{NAMES[1]}` does not run, and the quorum is re-formed on a running member"):
        recover(nodes, method="quorum", **{"from": NAMES[1]}, confirm=NAMES[1])


def test_members_further_on_than_a_confirmed_from_take_its_data_by_a_full_transfer():
    nodes, cluster, sims = deployed()
    sims[NAMES[1]].access.service("mariadb", "stop")
    cluster.commit(2)   # db-1 and db-3 go on
    for name in (NAMES[2], NAMES[0]):
        sims[name].access.service("mariadb", "stop")
    done, summary = recover(nodes, **{"from": NAMES[1]}, confirm=NAMES[1])
    why = f"so that it takes the data of {NAMES[1]} by a full state transfer"
    assert done == [
        f"Bootstrap `main` from {NAMES[1]}, as chosen, at {cluster.uuid}:0",
        f"Remove the Galera state of {NAMES[0]}, {why}", f"Remove the Galera state of {NAMES[2]}, {why}",
        f"Start {NAMES[0]} and wait until it is synced", f"Start {NAMES[2]} and wait until it is synced",
        "Keep one writer in `main`"]
    assert [sims[n].joins[-1] for n in (NAMES[0], NAMES[2])] == ["sst", "sst"]
    assert cluster.seqno == 0 and [sims[n].server.variables["read_only"] for n in NAMES] == ["1", "0", "1"]
    assert read(nodes)["state"] == "ok"


# --- The arbitrator ---------------------------------------------------------------------------

ARBITER = "shop-local-arb-1"


MARK = server.RESTART_MARKS["garbd"][0]


class SimArbiter:
    """An arbitrator's node: its garbd service, a vote in the primary component while it runs."""

    def __init__(self, cluster: Cluster, access, installed: bool = True):
        self.cluster, self.access, self.installed = cluster, access, installed
        self.service, self.command, self.starts, self.marked = "missing", None, 0, False
        self.joins = True   # whether the primary component counts its vote once it runs
        access.is_container = True
        for method in ("service", "define_service", "run", "get_file", "put_file"):
            access.stub(method, answer=getattr(self, f"_{method}"))

    def _get_file(self, call):
        assert call["path"] == MARK, call["path"]
        if not self.marked:
            raise DbaError(f"There is no file {MARK}.")
        return b"pending\n"

    def _put_file(self, call):
        assert call["path"] == MARK, call["path"]
        self.marked = bool(call["data"].strip())

    def _run(self, call):
        if call["argv"] == ["mkdir", "-p", server.DBA_DIR]:
            return Result(0)
        if call["argv"] == ["uname", "-m"]:
            return Result(0, b"aarch64\n")
        assert call["argv"] == ["test", "-x", galera_arbiter.GARBD], call["argv"]
        return Result(0 if self.installed else 1)

    def _define_service(self, call):
        assert call["component"] == "garbd" and call["user"] == "mysql"
        changed = call["argv"] != self.command
        self.command = call["argv"]
        if self.service == "missing":
            self.service = "stopped"
        return changed

    def _service(self, call):
        assert call["component"] == "garbd"
        if call["action"] == "status":
            return self.service
        if call["action"] in ("start", "restart"):
            assert self.cluster.primary, "an arbitrator cannot form a primary component"
            self.cluster.arbiters += self.joins and self.service != "running"
            self.service, self.starts = "running", self.starts + 1
        elif call["action"] == "stop":
            self.cluster.arbiters -= self.service == "running"
            self.service = "stopped"
        return call["action"] + "ed"


def with_arbiter(installed: bool = True):
    nodes = FakeNodes([*[fake_node(name, group="db", index=i, set="main", private_address=f"10.89.0.{i + 1}")
                         for i, name in enumerate(NAMES[:2], 1)],
                       fake_node(ARBITER, group="arb", index=1, set="main", components=["garbd"],
                                 private_address="10.89.0.9")])
    for node in nodes.nodes:
        node["labels"] = {"dba_deployment": "dp-1"}
    cluster = Cluster()
    sims = {name: SimNode(cluster, nodes[name]) for name in NAMES[:2]}
    return nodes, cluster, sims, SimArbiter(cluster, nodes[ARBITER], installed)


def test_the_arbitrators_command_joins_the_members_under_the_sets_name():
    plain = galera_arbiter.command("main-dp-1", ["10.89.0.2", "10.89.0.3", "10.89.0.9"], ARBITER, "10.89.0.9", "off")
    assert plain == [galera_arbiter.GARBD, "--address", "gcomm://10.89.0.2,10.89.0.3,10.89.0.9", "--group",
                     "main-dp-1", "--name", ARBITER, "--options",
                     "gmcast.listen_addr=tcp://0.0.0.0:4567;socket.ssl=false"]
    secured = galera_arbiter.command("main-dp-1", ["10.89.0.2"], ARBITER, "10.89.0.9", "required")[-1]
    assert secured == (f"gmcast.listen_addr=tcp://0.0.0.0:4567;socket.dynamic=false;socket.ssl=true;"
                       f"socket.ssl_ca={tls.CA_FILE};socket.ssl_cert={tls.CERT_FILE};socket.ssl_key={tls.KEY_FILE}")


def test_a_set_with_an_arbitrator_counts_it_in_the_cluster_address_and_starts_it_before_the_rolling_restart():
    nodes, cluster, sims, arbiter = with_arbiter()
    outcome = deploy(nodes)
    assert all('wsrep_cluster_address="gcomm://10.89.0.2,10.89.0.3,10.89.0.9"' in sims[n].config for n in NAMES[:2])
    assert all("plugin_load_add=wsrep_info" in sims[n].config for n in NAMES[:2]), "the status sees it there"
    assert ran(outcome)[-4:] == [f"Define the arbitrator of {ARBITER}", f"Start the arbitrator of {ARBITER}",
                                 f"Wait until the set counts the vote of the arbitrator of {ARBITER}",
                                 "Keep one writer in `main`"]
    assert arbiter.command[1:] == ["--address", "gcomm://10.89.0.2,10.89.0.3,10.89.0.9", "--group", "main-dp-1",
                                   "--name", ARBITER, "--options",
                                   "gmcast.listen_addr=tcp://0.0.0.0:4567;socket.ssl=false"]
    assert outcome.not_applied == [] and arbiter.service == "running"
    assert ran(deploy(nodes)) == [], "deploying again finds it running"
    arbiter.service = "failed"
    plan = engine.plan(SETS, engine_nodes(nodes), [])[0]
    assert [(c["name"], c["reason"]) for c in plan] == [
        (f"{ARBITER}/garbd", "Its arbitrator is failed: deploy starts it.")]
    assert ran(deploy(nodes)) == [f"Start the arbitrator of {ARBITER}",
                                  f"Wait until the set counts the vote of the arbitrator of {ARBITER}"]
    nodes[ARBITER].not_at_boot.add("garbd")   # set up before arbitrators started at boot
    plan = engine.plan(SETS, engine_nodes(nodes), [])[0]
    assert [(c["name"], c["reason"]) for c in plan] == [(f"{ARBITER}/garbd", engine.NOT_AT_BOOT)]
    starts = arbiter.starts
    assert ran(deploy(nodes)) == [f"Have the arbitrator of {ARBITER} start with its node"]
    assert arbiter.starts == starts


def test_tls_reaches_the_members_and_the_arbitrators_in_one_pass(monkeypatch):
    # one pass: the authorities are written everywhere before any certificate is issued, so that an
    # arbitrator trusts a new authority before the members' renewed certificates reach it
    nodes, cluster, sims, arbiter = with_arbiter()
    passes, reloaded = [], []
    monkeypatch.setattr(galera_set, "_reload", lambda access: reloaded.append(("reload", access.node["name"])))
    monkeypatch.setattr(galera_arbiter, "reload", lambda access: reloaded.append(("restart", access.node["name"])))

    def ensure(stages, nodes_, members, reload):
        passes.append([n["name"] for n in members])
        for node in members:
            reload(nodes_.access(node))
        return False

    monkeypatch.setattr(tls, "ensure", ensure)
    engine.deploy(FakeTask(), {"main": {**SPEC, "tls": "on"}}, engine.Nodes(nodes.nodes, nodes.access))
    assert passes[0] == [*NAMES[:2], ARBITER] and len(passes) == 1
    assert reloaded[:3] == [("reload", NAMES[0]), ("reload", NAMES[1]), ("restart", ARBITER)]


def test_an_arbitrator_that_does_not_join_is_reported_with_the_end_of_its_log():
    nodes, cluster, sims, arbiter = with_arbiter()
    arbiter.joins = False
    nodes[ARBITER].stub("logs", answer="connecting\nbad certificate\n")
    outcome = deploy(nodes)
    [entry] = [e for e in outcome.not_applied if e["name"] == f"{ARBITER}/garbd"]
    assert entry["message"] == (f"The arbitrator of `{ARBITER}` was started, but `main` does not count its vote. "
                                "Its log ends: connecting / bad certificate")


def test_a_changed_arbitrator_command_restarts_it():
    nodes, cluster, sims, arbiter = with_arbiter()
    deploy(nodes)
    arbiter.command = arbiter.command[:-1] + ["something else"]
    assert ran(deploy(nodes)) == [f"Define the arbitrator of {ARBITER}",
                                  f"Restart the arbitrator of {ARBITER} with its new command or certificate",
                                  f"Wait until the set counts the vote of the arbitrator of {ARBITER} again"]
    assert arbiter.starts == 2


def test_an_arbitrator_restart_waits_for_a_majority_without_its_vote_and_keeps_its_mark():
    nodes, cluster, sims, arbiter = with_arbiter()
    deploy(nodes)
    on = engine.Nodes(nodes.nodes, nodes.access)
    arbiters = on.members("main", "garbd")
    changed = {ARBITER: arbiter.command[:-1] + ["something else"]}
    stages_ = engine.Stages(FakeTask())
    not_applied = galera_arbiter.deploy(stages_, "main", arbiters, on, changed, lambda node: "no majority.")
    assert arbiter.marked and arbiter.starts == 1, "not restarted, still marked"
    assert not_applied == [{"what": "component", "name": f"{ARBITER}/garbd", "message": (
        f"The arbitrator of `{ARBITER}` goes on with its older command or certificate: no majority. A later deploy "
        "restarts it.")}]
    plan = engine.plan(SETS, engine_nodes(nodes), [])[0]
    assert (f"{ARBITER}/garbd", "Its arbitrator runs an older command or certificate: deploy restarts it while the "
            "set keeps a majority without its vote.") in [(c["name"], c["reason"]) for c in plan]
    # with every member up the set keeps 2 of 3 votes without it: the real refusal lets it restart
    def refusal():
        return galera_set._arbiter_restart_refusal("main", galera_set._votes("main", on.node(ARBITER), on))

    assert refusal() is None
    sims[NAMES[1]].service = "failed"
    cluster.primary.remove(sims[NAMES[1]])
    assert "with 1 of 3 votes, no majority" in refusal()


def test_a_marked_arbitrator_is_restarted_by_the_next_deploy_and_a_tls_reload_only_marks_it():
    nodes, cluster, sims, arbiter = with_arbiter()
    deploy(nodes)
    assert galera_arbiter.reload(nodes[ARBITER]) is True and arbiter.marked and arbiter.starts == 1
    assert ran(deploy(nodes)) == [f"Restart the arbitrator of {ARBITER} with its new command or certificate",
                                  f"Wait until the set counts the vote of the arbitrator of {ARBITER} again"]
    assert not arbiter.marked and arbiter.starts == 2
    arbiter.service = "stopped"
    assert galera_arbiter.reload(nodes[ARBITER]) is False and not arbiter.marked, "its next start takes the files"


def test_a_node_without_garbd_leaves_the_arbitrator_out(tmp_path):
    nodes, cluster, sims, arbiter = with_arbiter(installed=False)
    outcome = deploy(nodes)
    message = (f"`{ARBITER}` has no `garbd`, and the package repository has none for it, so the arbitrator of `main` "
               "does not run: the set counts on its database members' votes alone. Add the package with the action "
               "`add_packages`, then deploy again.")
    assert outcome.not_applied == [{"what": "component", "name": f"{ARBITER}/garbd", "message": message}]
    assert arbiter.service == "missing" and len(cluster.primary) == 2
    changes, not_applied = engine.plan(SETS, engine_nodes(nodes), [])
    assert changes == [] and not_applied == outcome.not_applied
    add_garbd(tmp_path)
    changes, not_applied = engine.plan(SETS, engine_nodes(nodes), [])
    assert [(c["op"], c["name"], c["reason"]) for c in changes] == [
        ("install", f"{ARBITER}/garbd", "Its arbitrator is not installed yet.")] and not_applied == []


def test_a_running_set_is_not_restarted_for_an_arbitrator_that_is_left_out(tmp_path):
    # with 2 of 3 votes a member's restart is refused, so an option only the arbitrator needs would fail the deploy
    nodes, cluster, sims, arbiter = with_arbiter(installed=False)
    deploy(nodes)
    for name in NAMES[:2]:   # as deployed before the members loaded wsrep_info
        sims[name].config = sims[name].config.replace("plugin_load_add=wsrep_info\n", "")
    outcome = deploy(nodes)
    assert [e["name"] for e in outcome.not_applied] == [f"{ARBITER}/garbd"] and ran(outcome) == []
    assert all("wsrep_info" not in sims[n].config for n in NAMES[:2])
    add_garbd(tmp_path)
    changes, _ = engine.plan(SETS, engine_nodes(nodes), [])
    assert sorted(c["name"] for c in changes) == [f"{ARBITER}/garbd", *(f"{n}/mariadb" for n in NAMES[:2])]
    arbiter.installed = True
    outcome = deploy(nodes)
    assert outcome.not_applied == [] and arbiter.service == "running"
    assert all("plugin_load_add=wsrep_info" in sims[n].config for n in NAMES[:2])
    assert {f"Restart {n} with its new configuration" for n in NAMES[:2]} <= set(ran(outcome))
    assert engine.plan(SETS, engine_nodes(nodes), [])[0] == []


def test_a_restart_refused_for_an_arbitrator_that_does_not_join_says_why_it_does_not():
    nodes, cluster, sims, arbiter = with_arbiter()
    deploy(nodes)
    arbiter.service, arbiter.joins, cluster.arbiters = "failed", False, 0
    nodes[ARBITER].stub("logs", answer="bad certificate\n")
    for name in NAMES[:2]:
        sims[name].config = sims[name].config.replace("plugin_load_add=wsrep_info\n", "")
    said = []
    task = FakeTask()
    task.message = said.append
    with pytest.raises(DbaError, match="no majority"):
        engine.deploy(task, SETS, engine_nodes(nodes))
    assert any("does not count its vote" in str(line) and "bad certificate" in str(line) for line in said), said


def test_a_new_arbitrator_is_planned():
    nodes, cluster, sims, arbiter = with_arbiter()
    planned = [{"name": n["name"], "group": n["group"], "set": "main", "components": n["components"]}
               for n in nodes.nodes]
    changes, _ = engine.plan(SETS, engine.Nodes([], nodes.access), planned)
    assert [(c["op"], c["name"]) for c in changes] == [
        ("install", f"{NAMES[0]}/mariadb"), ("install", f"{NAMES[1]}/mariadb"), ("install", f"{ARBITER}/garbd")]


# --- The switchover and failover actions --------------------------------------------------------


def takes_writes(sims) -> list:
    return [name for name in NAMES if sims[name].server.variables["read_only"] == "0"]


def record_read_only(sims, log: list) -> None:
    """Logs each change of ``read_only``, in the order the servers get them."""
    for name, sim in sims.items():
        real = sim.server.on_set

        def on_set(variable, value, name=name, real=real):
            if variable == "read_only":
                log.append((name, value.upper()))
            return real(variable, value)

        sim.server.on_set = on_set


def test_a_switchover_stops_the_old_writer_before_it_gives_another_member_the_writes():
    nodes, _, sims = deployed()
    log = []
    record_read_only(sims, log)
    assert act(nodes, "switchover") == ([f"Move the writes of `main` from {NAMES[0]} to {NAMES[1]}"],
                                        f"The writer of `main` moved from {NAMES[0]} to {NAMES[1]}.")
    assert log == [(NAMES[0], "ON"), (NAMES[1], "OFF")] and takes_writes(sims) == [NAMES[1]]
    act(nodes, "switchover", to=NAMES[2])
    assert takes_writes(sims) == [NAMES[2]] and read(nodes)["sets"]["main"]["writer"] == NAMES[2]
    assert ran(deploy(nodes)) == [], "a deploy keeps the writer where it is"


def test_a_switchover_waits_until_the_new_writer_applied_what_the_old_one_committed():
    nodes, cluster, sims = deployed()
    cluster.commit(5)
    behind, reads = sims[NAMES[1]], []
    behind.seqno -= 2
    real = behind._status

    def status_():
        if sims[NAMES[0]].server.variables["read_only"] == "1":
            reads.append(behind.server.variables["read_only"])
            behind.seqno = min(behind.seqno + 1, cluster.seqno)
        real()

    behind._status = status_
    act(nodes, "switchover")
    assert behind.seqno == cluster.seqno and len(reads) >= 2 and set(reads) == {"1"}
    assert takes_writes(sims) == [NAMES[1]]


def test_a_switchover_whose_new_writer_stays_behind_gives_the_old_one_the_writes_back(monkeypatch):
    nodes, cluster, sims = deployed()
    cluster.commit(5)
    sims[NAMES[1]].seqno -= 1
    log = []
    record_read_only(sims, log)
    monkeypatch.setattr(galera_set, "APPLY_SECONDS", 0.2)
    with pytest.raises(DbaError, match=rf"`{NAMES[1]}` did not apply the old writer's last transaction \(5\) within 0.2"):
        act(nodes, "switchover")
    assert takes_writes(sims) == [NAMES[0]] and log == [(NAMES[0], "ON"), (NAMES[0], "OFF")], (
        "the other never had the writes: undoing asks nothing of it")


def test_a_switchover_whose_new_writer_refuses_the_writes_gives_them_back():
    nodes, _, sims = deployed()
    real = sims[NAMES[1]].server.on_set
    sims[NAMES[1]].server.on_set = lambda name, value: (
        (1227, "Access denied") if (name, value.upper()) == ("read_only", "OFF") else real(name, value))
    with pytest.raises(DbaError, match="Access denied"):
        act(nodes, "switchover")
    assert takes_writes(sims) == [NAMES[0]]


def test_a_switchover_works_while_a_reader_is_down_but_not_to_it():
    nodes, _, sims = deployed()
    sims[NAMES[1]].access.service("mariadb", "stop")
    with pytest.raises(DbaError, match=f"`{NAMES[1]}` is not synced in the primary component of `main`, so it cannot "
                                       f"take the writes: choose `{NAMES[2]}`"):
        act(nodes, "switchover", to=NAMES[1])
    assert takes_writes(sims)[0] == NAMES[0]
    act(nodes, "switchover")
    assert sims[NAMES[2]].server.variables["read_only"] == "0" and sims[NAMES[0]].server.variables["read_only"] == "1"


def test_a_switchover_is_refused_without_a_writer_or_another_member_to_move_to():
    nodes, _, sims = deployed()
    with pytest.raises(DbaError, match=f"`{NAMES[0]}` is the writer of `main` already"):
        act(nodes, "switchover", to=NAMES[0])
    with pytest.raises(DbaError, match="`to` names `other`, which is no member of `main`"):
        act(nodes, "switchover", to="other")
    sims[NAMES[1]].server.variables["read_only"] = "0"
    for action in ("switchover", "failover"):
        with pytest.raises(DbaError, match=f"`{NAMES[0]}` and `{NAMES[1]}` of `main` all take writes"):
            act(nodes, action)
    for name in NAMES[:2]:
        sims[name].server.variables["read_only"] = "1"
    with pytest.raises(DbaError, match="No member of `main` takes writes.*failover action"):
        act(nodes, "switchover")
    sims[NAMES[0]].server.variables["read_only"] = "0"
    for name in NAMES[1:]:
        sims[name].access.service("mariadb", "stop")
    with pytest.raises(DbaError, match="No other member of `main` is synced"):
        act(nodes, "switchover")


def test_a_failover_gives_a_synced_member_the_writes_once_the_writer_was_killed():
    nodes, _, sims = deployed()
    with pytest.raises(DbaError, match=f"`{NAMES[0]}` is the writer of `main` and answers: .* switchover action"):
        act(nodes, "failover")
    sims[NAMES[0]].access.service("mariadb", "kill")
    main = read(nodes)["sets"]["main"]
    assert main["writer"] is None and main["summary"].endswith(
        "None takes writes now: give a synced member the writes with the failover action.")
    assert act(nodes, "failover") == ([f"Give {NAMES[1]} the writes"], f"{NAMES[1]} is the writer of `main`.")
    main = read(nodes)["sets"]["main"]
    assert main["writer"] == NAMES[1] and "None takes writes" not in main["summary"]
    assert ran(deploy(nodes)) == [f"Start {NAMES[0]} and wait until it is synced"]
    assert takes_writes(sims) == [NAMES[1]], "the old writer came back as a reader"


def test_a_failover_takes_the_member_named():
    nodes, _, sims = deployed()
    sims[NAMES[0]].access.service("mariadb", "kill")
    with pytest.raises(DbaError, match=f"`{NAMES[0]}` is not synced"):
        act(nodes, "failover", to=NAMES[0], confirm=NAMES[0])
    act(nodes, "failover", to=NAMES[2])
    assert sims[NAMES[2]].server.variables["read_only"] == "0" and sims[NAMES[1]].server.variables["read_only"] == "1"


def test_a_failover_waits_for_the_survivors_view_and_is_refused_where_they_lost_the_majority():
    nodes, cluster, sims = deployed()
    cluster.linger = 4
    sims[NAMES[0]].access.service("mariadb", "kill")
    done, _ = act(nodes, "failover")
    assert done == [dropped_by(NAMES[1]), f"Give {NAMES[1]} the writes"]

    nodes, cluster, sims = deployed()
    cluster.linger = 4
    for name in NAMES[:2]:
        sims[name].access.service("mariadb", "kill")
    with pytest.raises(DbaError, match="No member of `main` is synced in a primary component.*`recover`"):
        act(nodes, "failover")
    assert sims[NAMES[2]].server.variables["read_only"] == "1"


def test_a_failover_makes_a_writer_outside_the_primary_component_read_only_first():
    nodes, cluster, sims = deployed()
    cluster.primary.remove(sims[NAMES[0]])   # cut off from the others, but the engine reaches it
    log = []
    record_read_only(sims, log)
    done, _ = act(nodes, "failover")
    assert done == [f"Stop the writes on {NAMES[0]}, which runs outside the primary component",
                    f"Give {NAMES[1]} the writes"]
    assert log == [(NAMES[0], "ON"), (NAMES[1], "OFF")]


def test_a_failover_from_a_writer_whose_node_is_gone_says_that_it_may_come_back():
    nodes, _, sims = deployed()
    cut_off(sims[NAMES[0]])
    done, summary = act(nodes, "failover")
    assert done == [f"Give {NAMES[1]} the writes"]
    assert summary.startswith(f"{NAMES[1]} is the writer of `main`. `{NAMES[0]}` does not answer: a server that was "
                              "only cut off may take writes too")


def test_a_failover_from_a_writer_that_runs_on_unseen_needs_a_confirmation(monkeypatch):
    nodes, cluster, sims = deployed()
    monkeypatch.setattr(galera_set, "STALE_VIEW_SECONDS", 1)
    cut_off(sims[NAMES[0]])
    cluster.primary.insert(0, sims[NAMES[0]])   # only the engine does not reach it
    for wrong in ({}, {"to": NAMES[1]}, {"to": NAMES[1], "confirm": NAMES[2]}):
        with pytest.raises(DbaError, match=f"`{NAMES[0]}` does not answer, but the primary component of `main` still "
                                           "counts a member that was not read"):
            act(nodes, "failover", **wrong)
    assert sims[NAMES[1]].server.variables["read_only"] == "1"
    act(nodes, "failover", to=NAMES[1], confirm=NAMES[1])
    assert sims[NAMES[1]].server.variables["read_only"] == "0"


def test_a_failover_does_not_count_an_arbitrator_that_only_runs_as_a_vote(monkeypatch):
    nodes, cluster, sims, _ = with_arbiter()
    deploy(nodes)
    monkeypatch.setattr(galera_set, "STALE_VIEW_SECONDS", 1)
    real, named = node_sql.wsrep_status, []
    monkeypatch.setattr(node_sql, "wsrep_status", lambda access, **kwargs: dataclasses.replace(
        real(access, **kwargs), membership=[{"NAME": n} for n in named]))
    cut_off(sims[NAMES[0]])
    cluster.primary, cluster.arbiters = [sims[NAMES[0]], sims[NAMES[1]]], 0   # the arbitrator runs, but is cut off
    named[:] = NAMES[:2]
    with pytest.raises(DbaError, match="still counts a member that was not read"):
        act(nodes, "failover")
    cluster.primary, cluster.arbiters = [sims[NAMES[1]]], 1   # the writer is gone, the arbitrator's vote is there
    named[:] = [NAMES[1], ARBITER]
    act(nodes, "failover")
    assert sims[NAMES[1]].server.variables["read_only"] == "0"


def test_a_failover_needs_a_confirmation_where_the_writers_state_cannot_be_read():
    nodes, _, sims = deployed()
    sims[NAMES[0]].service = "unknown"   # in the primary component still
    with pytest.raises(DbaError, match=f"`{NAMES[0]}` does not answer, but the primary component"):
        act(nodes, "failover")
    assert sims[NAMES[1]].server.variables["read_only"] == "1"


def hang(sim) -> None:
    """Its server runs and takes connections, but answers none; the others dropped it."""
    sim.cluster.primary.remove(sim)

    def run(call):
        raise NodeTimeout("The command did not end in time.")

    sim.access.stub("run", answer=run)


def test_a_failover_from_a_writer_whose_server_hangs():
    nodes, _, sims = deployed()
    hang(sims[NAMES[0]])
    assert act(nodes, "failover")[0] == [f"Give {NAMES[1]} the writes"]


def test_a_failover_waits_for_the_view_beside_a_server_that_does_not_answer():
    names = [f"shop-local-db-{i}" for i in range(1, 6)]
    nodes, cluster, sims = three(names=names)
    deploy(nodes)
    cluster.linger = 4
    sims[names[4]].access.service("mariadb", "kill")
    hang(sims[names[0]])
    cluster.lingering.append(sims[names[0]])
    assert act(nodes, "failover")[0] == [dropped_by(names[1]), f"Give {names[1]} the writes"]


def test_a_switchover_to_a_member_that_left_the_primary_component_is_undone(monkeypatch):
    nodes, cluster, sims = deployed()
    monkeypatch.setattr(galera_set, "APPLY_SECONDS", 0.2)
    real = node_sql.stop_writes

    def stop_writes(access, **kwargs):
        cluster.primary.remove(sims[NAMES[1]])
        return real(access, **kwargs)

    monkeypatch.setattr(node_sql, "stop_writes", stop_writes)
    with pytest.raises(DbaError, match=f"`{NAMES[1]}` is no longer synced in the primary component"):
        act(nodes, "switchover")
    assert takes_writes(sims) == [NAMES[0]]


def test_a_rolling_restart_moves_the_writes_of_a_writer_that_did_not_answer_the_survey(monkeypatch):
    nodes, _, sims = deployed()
    real = galera_set._survey

    def survey(*args, **kwargs):
        found = real(*args, **kwargs)
        found[0].wsrep = None
        return found

    monkeypatch.setattr(galera_set, "_survey", survey)
    stages_ = engine.Stages(FakeTask())
    galera_set.restart_set(stages_, "main", SPEC, engine_nodes(nodes))
    assert f"Move the writes of `main` from {NAMES[0]} to {NAMES[1]}" in [r["name"] for r in stages_.records]
    assert takes_writes(sims) == [NAMES[1]]


def test_a_set_of_one_member_has_no_other_to_move_its_writer_to():
    nodes, _, _ = three(names=NAMES[:1])
    deploy(nodes)
    for action in ("switchover", "failover"):
        with pytest.raises(DbaError, match="has 1 member: there is no other member"):
            act(nodes, action)


def test_starting_or_recovering_the_set_starts_its_arbitrator_again():
    nodes, cluster, sims, arbiter = with_arbiter()
    deploy(nodes)
    arbiter.service = "failed"   # it lost the primary component
    set_command(nodes, "stop")
    started, _ = set_command(nodes, "start")
    assert started[-1] == f"Start the arbitrator of {ARBITER}" and arbiter.service == "running"
    arbiter.service = "failed"
    for name in NAMES[:2]:
        sims[name].access.service("mariadb", "stop")
    done, _ = recover(nodes)
    assert done[-1] == f"Start the arbitrator of {ARBITER}"


def test_a_recovery_succeeds_while_the_arbitrators_node_does_not_answer():
    nodes, cluster, sims, arbiter = with_arbiter()
    deploy(nodes)
    for name in NAMES[:2]:
        sims[name].access.service("mariadb", "stop")
    arbiter.access.stub("service", raises=NodeUnreachable(f"`{ARBITER}` does not answer"))
    done, summary = recover(nodes)
    assert summary.startswith("`main` was bootstrapped from ") and f"Start the arbitrator of {ARBITER}" not in done
