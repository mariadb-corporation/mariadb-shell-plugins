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

"""One MariaDB server on a node, as the engine sets it up
(topology-manager-analysis.md, sections 4.3, 6.3 and 7).

Where things are on every node - a container's or a VM's - so that the
engine never asks what kind of node it works on:

* the server package unpacked to :data:`SERVER_HOME` (the node image on
  containers, the install step on VMs);
* the data directory :data:`DATA_DIR` - the node's data volume - owned by
  :data:`SERVER_USER`;
* one option file, :data:`CONFIG_FILE`, which both ``mariadbd`` and the
  ``mariadb`` client read by default: the client finds the server's socket
  there, so the engine's SQL (:mod:`.node_sql`) needs no option of its own;
* ``mariadbd`` as the component's service, running as :data:`SERVER_USER`
  (:meth:`NodeAccess.define_service`), started by :data:`START_SCRIPT`,
  which recovers a crashed Galera member's position first.

Each function is one step a stage of the engine runs, safe to repeat: it
compares what is there with what it wants and does only what is missing,
answering whether it changed anything.
"""

# cSpell:ignore MariaDB mariadbd basedir datadir

import re
from typing import Callable, Optional

from dba_plugin.dba_core.lib.access.base import NodeUnreachable
from dba_plugin.dba_core.lib.cluster import node_sql
from dba_plugin.dba_core.lib.cluster.galera_config import parse_option_line
from dba_plugin.dba_core.lib.cluster.go_text import scan_lines
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.topology import catalogue as cat

SERVER_HOME = "/opt/mariadb"
DATA_DIR = "/var/lib/mysql"
CONFIG_FILE = "/etc/my.cnf"
SOCKET = "/run/mysqld/mysqld.sock"
PORT = 3306
SERVER_USER = "mysql"
MARIADBD = f"{SERVER_HOME}/bin/mariadbd"
INSTALL_DB = f"{SERVER_HOME}/scripts/mariadb-install-db"
# The binary and relay logs' base name, the same on every member, so that
# the logs keep their names whatever the node is called.
LOG_BASENAME = "mariadb"
# How long a started server may take to answer.
READY_SECONDS = 180
INSTALL_SECONDS = 600
_POLL_SECONDS = 1.0

# The options a running server takes with SET GLOBAL as an option file
# gives them, so that a deploy changing only these needs no restart
# (MariaDB 11.8: each is dynamic, with global scope;
# rpl_semi_sync_slave_enabled acts from the replica's next I/O thread
# start). Not server_id, log_bin, log_slave_updates or the wsrep options.
DYNAMIC_OPTIONS = frozenset({
    "read_only", "rpl_semi_sync_master_enabled", "rpl_semi_sync_slave_enabled", "rpl_semi_sync_master_wait_point",
    "rpl_semi_sync_master_timeout", "rpl_semi_sync_master_wait_no_slave", "sync_binlog", "gtid_strict_mode"})
# The option file groups mariadbd reads (and no client).
_SERVER_GROUPS = frozenset({"mariadb", "mariadbd", "mysqld", "server", "galera"})

_HEADER = "# Written by the dba plugin's topology engine; a deploy writes it again.\n"
_OPTION = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_SERVER_ID = re.compile(r"^\s*server[_-]id\s*=\s*(\d+)\s*$", re.MULTILINE)


def _value(name: str, value) -> str:
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    text = str(value)
    if any(c in text for c in "\r\n\0"):
        raise DbaError(f"The option `{name}` holds a line break, which an option file cannot.")
    return text


def options_section(options: dict) -> str:
    """A set's ``options`` as a ``[mariadb]`` section, sorted by name; empty
    without any.

    Raises:
        DbaError: A name is no option name, or a value cannot be written.
    """
    lines = []
    for name, value in sorted((options or {}).items()):
        if not isinstance(name, str) or not _OPTION.fullmatch(name):
            raise DbaError(f"`{name}` is no server option name.")
        lines.append(f"{name}={_value(name, value)}")
    return "[mariadb]\n" + "\n".join(lines) + "\n" if lines else ""


def config_file(*, bind_address: Optional[str], member_config: str, options: Optional[dict] = None,
                tls_lines: Optional[list] = None) -> str:
    """The whole option file of a member: where the server and the client
    find each other, where the server lives and listens, its certificates,
    the member's part of its set (:mod:`.replication_config`,
    :mod:`.galera_config`) and the set's own ``options``.

    Args:
        bind_address (str): The node's private address; every address
            without one.
        member_config (str): The member's configuration, an option file.
        options (dict): The set's ``options``.
        tls_lines (list): The server's TLS options (:func:`.tls.server_lines`).
    """
    server = ["[mariadb]", f"basedir={SERVER_HOME}", f"datadir={DATA_DIR}", f"socket={SOCKET}", f"port={PORT}"]
    if bind_address:
        server.append(f"bind_address={bind_address}")
    server += tls_lines or []
    return (_HEADER + f"[client-server]\nsocket={SOCKET}\nport={PORT}\n\n" + "\n".join(server) + "\n\n"
            + member_config + ("\n" + options_section(options) if options else ""))


def server_id_of(content: Optional[str]) -> Optional[int]:
    """The ``server_id`` an option file gives; None without one."""
    found = _SERVER_ID.findall(content or "")
    return int(found[-1]) if found else None


def option_values(content: str) -> dict:
    """What an option file sets: the server's options (its groups,
    :data:`_SERVER_GROUPS`, in the order the server reads them) by name -
    lower case, ``-`` as ``_``, a bare flag ``ON`` - and every other line
    by ``(group, line)``.

    Raises:
        DbaError: A line is no option.
    """
    values, group = {}, None
    for line in scan_lines(content):
        line = line.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            group = line[1:-1].strip().lower()
        elif group in _SERVER_GROUPS and not line.startswith("!"):
            name, value = parse_option_line(line)[:2] if "=" in line else (line, "ON")
            values[name.lower().replace("-", "_")] = value
        else:
            values[(group, line)] = True
    return values


def online_options(current: Optional[str], wanted: str, boot_only=frozenset()) -> Optional[dict]:
    """The options a server started with the option file ``current`` is
    given at run time to run as ``wanted`` says: name to value, None for
    the option's default where ``wanted`` drops it; None where only a
    restart gets it there.

    Args:
        current (str): The option file the server read; None for none.
        wanted (str): The option file it is to run with.
        boot_only: Options that differ without anything to do: the
            server's start value, which the engine itself keeps at run time
            (``read_only``), or one used at the start only
            (``wsrep_cluster_address``).
    """
    if current is None:
        return None
    try:
        old, new = option_values(current), option_values(wanted)
    except DbaError:
        return None
    changed = {}
    for key in sorted(old.keys() | new.keys(), key=str):
        if old.get(key) == new.get(key) or key in boot_only:
            continue
        if key not in DYNAMIC_OPTIONS:
            return None
        changed[key] = new.get(key)
    return changed


def set_online(access, options: dict) -> bool:
    """Sets :func:`online_options` on the running server in one client
    call; numbers as numbers, every other value as text."""
    if not options:
        return False
    node_sql.set_globals(access, {name: value if value is None or not value.isdigit() else int(value)
                                  for name, value in options.items()})
    return True


# --- The steps ---------------------------------------------------------------------------


def read_file(access, path: str, component: Optional[str] = None) -> Optional[bytes]:
    """A file on the node, or in one of its components; None where there is
    none.

    Raises:
        NodeUnreachable: The node does not answer.
    """
    try:
        return access.get_file(path, component=component)
    except NodeUnreachable:
        raise
    except DbaError:
        return None


def read_config(access) -> Optional[str]:
    """The member's option file as it is on the node; None where there is
    none (or no component yet to hold it).

    Raises:
        NodeUnreachable: The node does not answer.
    """
    data = read_file(access, CONFIG_FILE, cat.MARIADB)
    return None if data is None else data.decode("utf-8", "replace")


# How the service starts ``mariadbd`` ("$@"), each time - the engine's start,
# and the restart after a crash, which systemd (``Restart=on-abnormal``) or
# Docker (``unless-stopped``) makes without the engine. A Galera member's
# state file whose sequence number is -1 - a server that did not stop
# cleanly - first has ``mariadbd --wsrep-recover`` find the last position
# in its data, which the server is then started at
# (``--wsrep-start-position``), so that it rejoins by an incremental state
# transfer, not a full one: what MariaDB's own ``galera_recovery`` does for
# its packages' unit. Where none is found, the server starts as it would
# have. One line, as a service unit takes it.
START_SCRIPT = " ".join((
    f"s={DATA_DIR}/grastate.dat; p=;",
    "if [ -f \"$s\" ] && grep -Eq '^seqno:[[:space:]]*-1[[:space:]]*$' \"$s\"; then",
    "p=$(\"$@\" --wsrep-recover --disable-log-error 2>&1",
    "| grep -oE 'Recovered position: *[0-9a-f-]{36}:[0-9]+' | tail -n 1 | grep -oE '[0-9a-f-]{36}:[0-9]+$');",
    "fi;",
    "exec \"$@\" ${p:+\"--wsrep-start-position=$p\"}",
))
SERVICE_COMMAND = ["/bin/sh", "-c", START_SCRIPT, "mariadbd", MARIADBD]
"""The server's service command: :data:`START_SCRIPT` running ``mariadbd``."""


# The engine's own folder on a node (TLS files, marks): a container node
# keeps it in its TLS volume, which its components' containers see too.
DBA_DIR = "/etc/mariadb-dba"
# A component's restart mark: "pending" while it runs on with an older
# option file, service, command or certificate (NodeAccess.define_service),
# written before what changes them, so that a deploy failing in between - or
# a restart refused for now - still restarts it. Each start or restart takes
# it off (:func:`after_start`). The path, and the container the file is
# read in (None: the node's): the server's beside its option file, garbd's
# in the engine's folder.
RESTART_MARKS = {cat.MARIADB: (f"{CONFIG_FILE}.restart", cat.MARIADB),
                 cat.GARBD: (f"{DBA_DIR}/garbd.restart", None)}
RESTART_PENDING = RESTART_MARKS[cat.MARIADB][0]


def restart_pending(access, component: str = cat.MARIADB) -> bool:
    """Whether the server - or ``component`` - is marked to restart."""
    path, holder = RESTART_MARKS[component]
    try:
        return bool(access.get_file(path, component=holder).strip())
    except NodeUnreachable:
        raise
    except DbaError:
        return False   # no mark


def mark_restart(access, pending: bool, component: str = cat.MARIADB) -> None:
    """Sets or clears the restart mark of the server - or ``component``."""
    path, holder = RESTART_MARKS[component]
    if pending and holder is None:
        access.run(["mkdir", "-p", DBA_DIR], as_root=True)
    access.put_file(path, b"pending\n" if pending else b"", mode=0o644, component=holder)


def define(access, component: str = cat.MARIADB, argv: Optional[list] = None, *,
           running: Optional[bool] = None) -> bool:
    """The service of the server - :data:`SERVICE_COMMAND` - or of
    ``component`` (``argv``), as :data:`SERVER_USER`. A running one goes on
    with the old service until it restarts, so it is marked to restart right
    away; ``running`` says whether it runs where that is known already."""
    if not access.define_service(component, argv or SERVICE_COMMAND, user=SERVER_USER):
        return False
    if running if running is not None else access.service(component, "status") == "running":
        mark_restart(access, True, component)
    return True


def configure(access, content: str) -> bool:
    """Writes the option file where it differs."""
    if read_config(access) == content:
        return False
    access.put_file(CONFIG_FILE, content.encode("utf-8"), mode=0o644, component=cat.MARIADB)
    return True


# Written into the data directory once mariadb-install-db succeeded (or a
# seed was restored there): a data directory without it was never finished.
INIT_MARKER = f"{DATA_DIR}/.dba-initialized"
# What mariadb-backup leaves beside a copy: without the marker, a seed that
# did not finish - a copy of another member, which the next seed makes again.
_BACKUP_FILES = re.compile(r"backup-my\.cnf|(mariadb_backup|xtrabackup)_\w+")
# What mariadb-install-db leaves in a data directory (and a bootstrap
# server beside it), at the top and in mysql/: a directory holding only
# these - and no marker - holds nothing of anyone's but an unfinished init.
_INSTALL_DB_TOP = re.compile(
    r"(mysql|performance_schema|sys|lost\+found|aria_log\.\d+|aria_log_control|ddl_recovery\.log|ib_buffer_pool|"
    r"ib_logfile\d+|ibdata\d+|ibtmp\d+|undo\d+|(mariadb|mysql)_upgrade_info|multi-master\.info|tc\.log|[^/]+\.pid|"
    rf"#binlog_cache_files|{LOG_BASENAME}-bin\.(\d+(\.idx)?|index|state))")
_INSTALL_DB_INNODB = {"mysql": frozenset({"innodb_index_stats.ibd", "innodb_table_stats.ibd",
                                          "transaction_registry.ibd", "gtid_slave_pos.ibd"}),
                      "sys": frozenset({"sys_config.ibd"}), "performance_schema": frozenset()}


def initialized(access) -> bool:
    """Whether the data directory was set up to the end: it holds the marker.
    Asked as root: only the server's user enters the data directory, and a
    VM's login user is not it."""
    return access.run(["test", "-e", INIT_MARKER], as_root=True).ok


def mark_initialized(access) -> bool:
    """Writes the marker into a data directory set up to the end."""
    access.put_file(INIT_MARKER, b"initialized by the dba plugin's topology engine\n", mode=0o644,
                    owner=SERVER_USER)
    return True


def empty_data_dir(access) -> bool:
    """Empties the data directory, its marker first.

    Raises:
        DbaError: It could not be emptied.
    """
    for argv in (["rm", "-f", INIT_MARKER], ["find", DATA_DIR, "-mindepth", "1", "-not", "-name", "lost+found",
                                             "-delete"]):
        result = access.run(argv, as_root=True)
        if not result.ok:
            raise DbaError(f"The data directory of `{access.node['name']}` could not be emptied: "
                           + tail(result.stderr or result.stdout))
    return True


def _left_by_install_db(entries: list) -> Optional[str]:
    """None where a data directory's entries (paths relative to it, two
    levels deep) are only what mariadb-install-db makes; else the first
    that is not."""
    if any(_BACKUP_FILES.fullmatch(e) for e in entries):
        return None  # an unfinished seed
    for entry in entries:
        top, _, below = entry.partition("/")
        if not _INSTALL_DB_TOP.fullmatch(top):
            return entry
        if below.endswith(".ibd") and below not in _INSTALL_DB_INNODB.get(top, ()):
            return entry
    return None


def _bare_definitions(entries: list) -> list:
    """The ``.frm`` files in mysql/ and sys/ with no data file of their own
    beside them: views - or tables whose rows are kept in the system
    tablespace (``ibdata1``), which a listing does not show."""
    stems = {}
    for entry in entries:
        top, _, below = entry.partition("/")
        if top in ("mysql", "sys") and "." in below:
            stem, _, ext = below.rpartition(".")
            stems.setdefault(f"{top}/{stem}", set()).add(ext)
    # mariadb-install-db's own InnoDB tables leave a bare .frm where it was
    # stopped before their .ibd: what an unfinished init leaves
    own = {f"{top}/{table.removesuffix('.ibd')}" for top, tables in _INSTALL_DB_INNODB.items() for table in tables}
    return sorted(f"{stem}.frm" for stem, exts in stems.items() if exts == {"frm"} and stem not in own)


def _tables_in_system_tablespace(access, entries: list) -> Optional[str]:
    """The first ``.frm`` of ``entries`` that defines a table kept in the
    system tablespace - one mariadb-install-db never makes - rather than a
    view; None where there is none.

    Raises:
        DbaError: The definitions cannot be read.
    """
    bare = _bare_definitions(entries)
    if not bare:
        return None
    # a view's definition starts with TYPE=VIEW; -L lists the files that do not
    result = access.run(["grep", "-L", "-e", "^TYPE=VIEW", "--", *(f"{DATA_DIR}/{f}" for f in bare)], as_root=True)
    if result.stderr.strip():
        raise DbaError(f"The data directory of `{access.node['name']}` cannot be read: " + tail(result.stderr))
    tables = result.stdout.decode("utf-8", "replace").split()
    return tables[0].removeprefix(f"{DATA_DIR}/") if tables else None


def initialize(access) -> bool:
    """Creates the system tables in the data directory, with ``root``
    logging in over the Unix socket only: the engine's account, which no
    password opens; then writes the marker.

    A data directory without the marker:

    * empty: initialized;
    * with a server running on it: it was initialized before the marker
      existed, so it gets the marker;
    * holding only what an unfinished ``mariadb-install-db`` leaves, or an
      unfinished seed (a copy of another member, with mariadb-backup's
      files): wiped and initialized again;
    * holding anything else - also a table in mysql/ or sys/ whose rows
      are kept in ``ibdata1`` - refused, so that no data is ever lost.

    Raises:
        DbaError: The data directory holds data the engine did not set up,
            or mariadb-install-db failed.
    """
    if initialized(access):
        return False
    node = access.node["name"]
    if access.service(cat.MARIADB, "status") == "running":
        node_sql.query(access, "SELECT 1 AS ready", timeout=30)  # a server answers on it: it was set up
        return mark_initialized(access)
    listed = access.run(["find", DATA_DIR, "-mindepth", "1", "-maxdepth", "2", "-printf", "%P\\n"], as_root=True)
    if not listed.ok:
        raise DbaError(f"The data directory of `{node}` cannot be read: " + tail(listed.stderr))
    entries = [e for e in listed.stdout.decode("utf-8", "replace").splitlines() if e and e != "lost+found"]
    if entries:
        foreign = _left_by_install_db(entries)
        if foreign is None and not any(_BACKUP_FILES.fullmatch(e) for e in entries):
            foreign = _tables_in_system_tablespace(access, entries)
        if foreign is not None:
            raise DbaError(
                f"The data directory {DATA_DIR} of `{node}` holds `{foreign}`, which no setup by the engine left, "
                f"and lacks the marker {INIT_MARKER} of a finished one: deploy does not touch it. Delete the "
                "deployment with its data to start afresh, or keep the data and look at it first.")
        empty_data_dir(access)
    result = access.run_offline(cat.MARIADB, [INSTALL_DB, f"--user={SERVER_USER}",
                                              "--auth-root-authentication-method=socket", "--skip-test-db"],
                                as_root=True, timeout=INSTALL_SECONDS)
    if not result.ok:
        raise DbaError(f"The data directory of `{node}` could not be initialized: "
                       + tail(result.stderr or result.stdout))
    return mark_initialized(access)


def start(access, component: str = cat.MARIADB, *, at_boot: bool = True) -> bool:
    """Starts the server - or ``component`` - where it does not run.

    Args:
        at_boot (bool): Whether it starts with its node from now on;
            without, the caller says so later (:meth:`NodeAccess.start_at_boot`).
    """
    if access.service(component, "status") == "running":
        return False
    access.service(component, "start", at_boot=at_boot)
    after_start(access, component)
    return True


def after_start(access, component: str) -> None:
    """A component that started reads its files and service: a restart
    marked for it is done."""
    if component in RESTART_MARKS and restart_pending(access, component):
        mark_restart(access, False, component)


def stop(access) -> bool:
    """Stops the server for good - also one its service keeps restarting -
    so that its data directory can be replaced. One that is down already is
    kept down when its node boots.

    Raises:
        DbaError: It does not stay stopped.
    """
    state = access.service(cat.MARIADB, "status")
    if state in ("stopped", "missing"):
        return access.stay_down_at_boot(cat.MARIADB)
    access.service(cat.MARIADB, "stop")
    state = access.service(cat.MARIADB, "status")
    if state not in ("stopped", "missing"):
        raise DbaError(f"The server of `{access.node['name']}` did not stop: it is {state}.")
    return True


def restart(access, component: str = cat.MARIADB) -> bool:
    """Restarts the server - or ``component`` - so that it reads its
    configuration again."""
    access.service(component, "restart")
    after_start(access, component)
    return True


def wait_ready(access, task, seconds: float = READY_SECONDS, *, until: Optional[Callable] = None,
               what: str = "answer") -> bool:
    """Waits until the server answers the engine's SQL - and, with
    ``until``, until that says so too.

    Args:
        access (NodeAccess): The node.
        task: The task, for sleeping.
        seconds (float): How long to wait.
        until: ``until(access)`` -> bool, asked once the server answers.
        what (str): What it waits for, for the message.

    Raises:
        DbaError: Its service stopped or failed, or it did not answer in
            time; the message ends with the last lines of its log.
    """
    waited = 0.0
    while True:
        try:
            node_sql.query(access, "SELECT 1 AS ready", timeout=30)
            if until is None or until(access):
                return False
            failure = "not yet"
        except (node_sql.SqlError, NodeUnreachable) as e:
            if isinstance(e, node_sql.SqlError) and not e.server_down:
                raise
            failure = e
        state = access.service(cat.MARIADB, "status")
        if state in ("stopped", "failed", "missing") or waited >= seconds:
            why = (f"its server is {state}" if state != "running" else
                   f"its server did not {what} within {int(seconds)} seconds ({failure})")
            raise DbaError(f"`{access.node['name']}` is not ready: {why}. {log_tail(access)}".strip())
        task.sleep(_POLL_SECONDS)
        waited += _POLL_SECONDS


def tail(output: bytes, lines: int = 5) -> str:
    """The last lines of a command's output, on one line."""
    text = (output or b"").decode("utf-8", "replace").strip().splitlines()
    return " / ".join(text[-lines:]) or "no output"


def log_tail(access, component: str = cat.MARIADB, lines: int = 8) -> str:
    """How a component's log ends, as a sentence; empty without one."""
    try:
        log = access.logs(component, lines=lines).strip()
    except DbaError:
        return ""
    return f"Its log ends: {' / '.join(log.splitlines()[-lines:])}" if log else ""
