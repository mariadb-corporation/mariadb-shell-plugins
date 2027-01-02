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

"""The server's install step on a VM (dba_plugin/docs/topology-manager-analysis.md,
sections 6.5 and 7): the stages the engine runs over node access, each safe
to repeat - a stage finds its work done and skips it.

1. :func:`upload_package` - the server package :func:`~.server_packages.fetch_package`
   keeps on this machine, copied to :data:`PACKAGES_DIR` with progress, and
   checked on the node against this machine's SHA-256.
2. :func:`unpack_server` - unpacked to
   ``/opt/mariadb-dba/server/<version>-<first 12 of its SHA-256>``, so a
   package rebuilt for the same version never replaces a folder a running
   server uses; :func:`select_server` points ``current`` at one, which the
   unit runs.
3. :func:`install_os_packages` - what the Galera state transfer calls:
   ``socat``, ``iproute2`` (``ss``), ``rsync`` and ``openssl``, from Debian.
4. :func:`ensure_service_user` - the system user ``mysql`` the server runs as.
5. :func:`install_unit` - our own systemd unit for ``mariadbd`` (the
   packages ship none), reading :data:`CONFIG_PATH`, which the engine writes;
   the unit is :func:`service_unit`'s, the same the engine's
   :meth:`~.access.ssh.SshAccess.define_service` writes (:func:`define_service`).

:func:`ensure_server` is the engine's install step: it resolves a set's
version for the node's architecture, fetches the package on this machine
and runs stages 1 to 4; a node that runs another server keeps it until the
upgrade action. That action unpacks the new release beside the running one
while it runs (:func:`stage_release`), then points ``current`` at it while
the member's server is stopped (:func:`switch_release`); the old folder
stays.

The layout is the engine's (:mod:`.cluster.server`): the option file
:data:`CONFIG_PATH` is its ``/etc/my.cnf``, the socket's folder
``/run/mysqld``, and :func:`select_server` points its server home
``/opt/mariadb`` at ``current`` too, so that the engine's commands - such as
``mariadbd --wsrep-recover`` beside a stopped server - are the same on a VM
as in a container.

:func:`install_server` runs these stages in order. :func:`ensure_garbd` is
their counterpart for a Galera set's arbitrator, whose node has no server: its
package (:func:`.server_packages.component_package`), unpacked to
``/opt/mariadb-dba/garbd/<version>-<sha12>``. Long stages report to a task
(``stage_started``, ``progress``, ``stage_finished``) and stop when it is
canceled: the copy and the OS package install are canceled with it.
"""

# cSpell:ignore MariaDB mariadbd socat iproute openssl nologin useradd dpkg noninteractive

import os
import re
from typing import Optional

from dba_plugin.dba_core.lib import server_packages, vendor as vendor_lib
from dba_plugin.dba_core.lib.access.base import NodeAccess, NodeTimeout, NodeUnreachable, Result
from dba_plugin.dba_core.lib.access.ssh import WORK_DIR, unit_name
from dba_plugin.dba_core.lib.cluster import galera_arbiter, server as engine_server
from dba_plugin.dba_core.lib.container import images
from dba_plugin.dba_core.lib.debian import UPDATE_LISTS
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout
from dba_plugin.dba_core.lib.server_packages import file_sha256
from dba_plugin.dba_core.lib.topology import catalogue as cat

PACKAGES_DIR = f"{WORK_DIR}/packages"
PROGRAMS_ROOT = "/opt/mariadb-dba"
SERVER_ROOT = f"{PROGRAMS_ROOT}/server"
CURRENT_SERVER = f"{SERVER_ROOT}/current"
GARBD_ROOT = f"{PROGRAMS_ROOT}/garbd"
# The Workbench's server package, unpacked here while its own script installs it.
WORKBENCH_STAGING = f"{PROGRAMS_ROOT}/workbench-package"
_WORKBENCH_INSTALL = "install.sh"
CONFIG_PATH = engine_server.CONFIG_FILE
PACKAGE_MARKER = ".dba-package-sha256"
STATE_TRANSFER_PACKAGES = ("socat", "iproute2", "rsync", "openssl")
SERVICE_USER = "mysql"
# The server's programs the engine runs on a node by name, on the PATH.
PROGRAMS = ("mariadb", "mariadb-backup", "mbstream")
OS_PACKAGES_TIMEOUT = 1800

# Unpacks a package as root: $1 the package, $2 its folder (named by version
# and checksum), $3 its checksum, $4 the program it must hold, $5 the top
# folders dropped (the one it has, without it). Skipped where
# the folder holds that package already; a folder of that name holding
# anything else is left alone and refused (exit 3), since a server may run from it. Otherwise unpacked beside
# it (the build's top folder dropped, owned by root, no setuid or setgid
# bits), marked, and moved into place.
_UNPACK = r"""set -eu
package=$1 target=$2 sha=$3 program=$4 strip=${5:-1}
if [ "$(cat -- "$target/.dba-package-sha256" 2>/dev/null)" = "$sha" ]; then echo kept; exit 0; fi
if [ -e "$target" ]; then echo "$target holds another package" >&2; exit 3; fi
parent=$(dirname -- "$target")
mkdir -p -- "$parent"
tmp=$(mktemp -d -- "$parent/.unpack.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
tar -xf "$package" -C "$tmp" --strip-components="$strip" --no-same-owner
find "$tmp" -perm /6000 -exec chmod ug-s {} +
chmod 0755 "$tmp"
test -x "$tmp/$program"
printf '%s' "$sha" > "$tmp/.dba-package-sha256"
mv -T -- "$tmp" "$target"
echo unpacked
"""

# Points current at a package's folder, in one rename: $1 its root, $2 the
# folder's name; and $3, the home its program is run from, at current. Then
# links the programs named after them into /usr/local/bin.
_SELECT = r"""set -eu
home=$3
ln -sfnT -- "$2" "$1/.current.new"
mv -fT -- "$1/.current.new" "$1/current"
ln -sfnT -- "$1/current" "$3.new"
mv -fT -- "$3.new" "$3"
shift 3
for tool in "$@"; do
  link="/usr/local/bin/$tool"
  if [ ! -e "$link" ] && [ ! -L "$link" ]; then
    ln -sT -- "$home/bin/$tool" "$link"
  elif [ -L "$link" ]; then
    case "$(readlink -- "$link")" in "$home"/bin/*) ln -sfnT -- "$home/bin/$tool" "$link" ;; esac
  fi
done
"""

# Installs Debian packages as root, waiting for another apt to finish.
_APT = "set -eu\n" + UPDATE_LISTS + r"""apt-get -q -y -o DPkg::Lock::Timeout=600 install --no-install-recommends "$@"
"""

_SERVICE_USER = r"""set -eu
id -u "$1" >/dev/null 2>&1 || useradd --system --user-group --home-dir /nonexistent --no-create-home \
  --shell /usr/sbin/nologin "$1"
[ -n "$2" ] || exit 0
[ -d "$2" ] || install -d -o "$1" -g "$1" -m 0750 -- "$2"
[ "$(stat -c %U -- "$2")" = "$1" ] || chown -- "$1:$1" "$2"
"""


# What a component's unit adds to the common part, by component. The
# server's: long start and stop timeouts, since a Galera state transfer or a
# large buffer pool takes time, never killed on stop, the socket's folder,
# and the package's ``bin`` first on the PATH, for the state transfer scripts
# and ``mariadb-backup``.
RESTART_SEC = "5s"
"""How long systemd waits before it starts a crashed service again; a
``kill`` stops the unit well within it."""

_UNIT_EXTRAS = {
    "mariadb": """Environment=PATH={bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RuntimeDirectory=mysqld
RuntimeDirectoryPreserve=yes
LimitNOFILE=32768
LimitMEMLOCK=524288
TimeoutStartSec=900
TimeoutStopSec=900
SendSIGKILL=no
KillMode=process
UMask=007
PrivateTmp=false
""",
    # its port is below 1024 (cluster.monitoring.VM_GRAFANA_PORT)
    "monitoring_grafana": "AmbientCapabilities=CAP_NET_BIND_SERVICE\n",
    # manager_service.HOME, where it finds its SSH key, and the folder of manager_client.SOCKET
    "manager": """Environment=HOME=/var/lib/mariadb-dba-manager
RuntimeDirectory=mariadb-dba-manager
RuntimeDirectoryMode=0755
UMask=0077
""",
}
# An argument systemd takes as it is: no quotes, `%` specifiers or `$` variables.
_PLAIN_ARGUMENT = re.compile(r"[A-Za-z0-9_./=:@+,-]+")


def _exec_argument(argument: str) -> str:
    """One argument of ``ExecStart``, quoted for systemd where it needs it."""
    if any(c in argument for c in "\r\n\0"):
        raise DbaError(f"{argument!r} holds a line break, which a service unit cannot.")
    if _PLAIN_ARGUMENT.fullmatch(argument):
        return argument
    escaped = argument.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def service_unit(component: str, argv: list, user: Optional[str] = None) -> str:
    """The systemd unit of a component (:func:`~.access.ssh.unit_name`):
    its service runs ``argv`` as ``user`` (root without one), and systemd
    starts it again :data:`RESTART_SEC` after a crash (``Restart=on-abnormal``:
    a signal, a core dump or a timeout, not a clean exit or a stop; a
    monitoring program also after an error, such as an address that comes
    late at boot). A node
    command ``kill`` - a failure on purpose - stops the unit right after the
    kill, which cancels that pending restart (:meth:`.access.ssh.SshAccess.service`).
    It starts at boot (``WantedBy``) only while the unit is enabled, which
    :meth:`.access.base.NodeAccess.start_at_boot` does and a stop or kill undoes.
    ``Type=exec``: the package's ``mariadbd`` sends no systemd notification.

    Args:
        component (str): The component, such as ``mariadb``.
        argv (list): The command, its program by its absolute path.
        user (str): The user it runs as.

    Raises:
        DbaError: The program is not named by its absolute path, or an
            argument cannot be written into a unit.
    """
    if not argv or not str(argv[0]).startswith("/") or not _PLAIN_ARGUMENT.fullmatch(str(argv[0])):
        raise DbaError(f"A service runs a program named by its plain absolute path, not {argv[:1]!r}.")
    account = f"User={user}\nGroup={user}\n" if user else ""
    extras = _UNIT_EXTRAS.get(component, "").format(bin=os.path.dirname(engine_server.MARIADBD))
    command = " ".join(_exec_argument(str(argument)) for argument in argv)
    return f"""[Unit]
Description=The {component} of a MariaDB topology (dba)
After=network-online.target
Wants=network-online.target

[Service]
Type=exec
{account}ExecStart={command}
{extras}Restart={"on-abnormal" if component in cat.SET_MEMBERS else "on-failure"}
RestartSec={RESTART_SEC}

[Install]
WantedBy=multi-user.target
"""


def mariadbd_unit() -> str:
    """The server's unit as the engine defines it (:func:`.cluster.server.define`):
    ``mariadbd`` of the engine's server home - :data:`CURRENT_SERVER` once
    :func:`select_server` ran - as :data:`SERVICE_USER`, reading
    :data:`CONFIG_PATH`, the first option file it looks for, started by
    :data:`.cluster.server.START_SCRIPT`."""
    return service_unit("mariadb", engine_server.SERVICE_COMMAND, SERVICE_USER)


def _checked(result: Result, what: str) -> Result:
    if not result.ok:
        detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise DbaError(f"{what} failed (exit code {result.exit_code}): {detail}")
    return result


def _root(access: NodeAccess, argv: list, what: str, **kwargs) -> Result:
    return _checked(access.run(argv, as_root=True, **kwargs), what)


def _waited(waitable, task, cancel) -> dict:
    """Waits for a transfer or command, canceling it with the task."""
    if task is None:
        return waitable.wait()
    task.set_canceller(cancel)
    try:
        state = waitable.wait()
    finally:
        task.set_canceller(None)
    task.check_cancelled()
    return state


def _stage(task, stage: str, started: bool) -> None:
    if task is not None:
        (task.stage_started if started else task.stage_finished)(stage)


def remote_sha256(access: NodeAccess, path: str) -> Optional[str]:
    """The SHA-256 of a file on the node; None without one."""
    result = access.run(["sha256sum", "--", path], as_root=True)
    return result.stdout.split()[0].decode() if result.ok and result.stdout.split() else None


def upload_package(access: NodeAccess, local_path: str, *, task=None, sha256: Optional[str] = None) -> str:
    """Copies a package to the node, unless it is there already: from its
    management node's repository where it has one (``access.repository``),
    else from this machine.

    Args:
        access (NodeAccess): The node.
        local_path (str): The package on this machine.
        task: Told the stage and the bytes copied; its cancel stops the copy.
        sha256 (str): The package's checksum; read from the file without one.

    Returns:
        The package's path on the node.

    Raises:
        DbaError: The copy on the node does not match.
    """
    sha256 = sha256 or file_sha256(local_path)
    remote = f"{PACKAGES_DIR}/{os.path.basename(local_path)}"
    if remote_sha256(access, remote) == sha256:
        return remote
    if access.repository is None or not access.repository.deliver(access, local_path, remote, sha256, task=task):
        copy_package(access, local_path, remote, sha256, task=task)
    return remote


def copy_package(access: NodeAccess, local_path: str, remote: str, sha256: str, *, task=None) -> None:
    """Copies a package of this machine to a file on the node and checks it there.

    Raises:
        DbaError: The copy does not match; it is removed.
    """
    stage = f"Copying {os.path.basename(local_path)}"
    _stage(task, stage, True)
    _root(access, ["install", "-d", "-m", "0755", os.path.dirname(remote)], "Creating the packages folder")
    progress = None if task is None else (lambda done, total: task.progress(done, total, stage))
    transfer = access.put_local_file(local_path, remote, mode=0o644, owner="root", on_progress=progress)
    state = _waited(transfer, task, transfer.cancel)
    if state["state"] != "done":
        raise DbaError(f"The copy of {local_path} to `{access.node.get('name')}` was {state['state']}.")
    if remote_sha256(access, remote) != sha256:
        access.run(["rm", "-f", "--", remote], as_root=True)
        raise DbaError(f"The copy of {local_path} on `{access.node.get('name')}` does not match its checksum: "
                       "it was removed.")
    _stage(task, stage, False)


def server_dir(version: str, sha256: str, root: str = SERVER_ROOT) -> str:
    """Where a package is unpacked: named by its version and the first 12
    hex digits of its SHA-256.

    Args:
        version (str): The version.
        sha256 (str): The package's SHA-256, in hex.
        root (str): The folder of its product, the server's without one.
    """
    if not isinstance(version, str) or not version or "/" in version or version.startswith("."):
        raise DbaError(f"{version!r} is no version.")
    if not isinstance(sha256, str) or len(sha256) < 12 or any(c not in "0123456789abcdef" for c in sha256.lower()):
        raise DbaError(f"{sha256!r} is no SHA-256 of a package.")
    return f"{root}/{version}-{sha256.lower()[:12]}"


def _task_log(task):
    """What passes lines worth reporting on to a task, where there is one."""
    return task.message if task is not None else lambda line: None


def unpack_server(access: NodeAccess, package: str, version: str, sha256: str, *, root: str = SERVER_ROOT,
                  program: str = "bin/mariadbd", what: str = "MariaDB") -> str:
    """Unpacks a package copied to the node into its own folder
    (:func:`server_dir`), unless that holds it already.

    Args:
        access (NodeAccess): The node.
        package (str): The package's path on the node.
        version (str): Its version.
        sha256 (str): The package's SHA-256.
        root (str): The folder of its product.
        program (str): The program the package must hold.
        what (str): The product, for messages.

    Returns:
        The folder.
    """
    target = server_dir(version, sha256, root)
    _root(access, ["sh", "-c", _UNPACK, "sh", package, target, sha256, program], f"Unpacking {what} {version}",
          timeout=600)
    return target


def select_server(access: NodeAccess, folder: str) -> None:
    """Points :data:`CURRENT_SERVER`, which the unit runs, at a server
    folder :func:`unpack_server` made, and links the server's programs
    into ``/usr/local/bin`` through it, on the PATH that ``sudo`` keeps,
    as the node image puts them on a container's PATH: those the engine
    runs (:data:`PROGRAMS`); a program or link of another origin there is
    left as it is.

    Args:
        access (NodeAccess): The node.
        folder (str): The folder.
    """
    parent, name = os.path.split(folder)
    if parent != SERVER_ROOT or not name or name.startswith(".") or name == "current":
        raise DbaError(f"{folder!r} is no server folder.")
    _root(access, ["sh", "-c", _SELECT, "sh", SERVER_ROOT, name, engine_server.SERVER_HOME, *PROGRAMS],
          f"Selecting the server {name}")


def install_os_packages(access: NodeAccess, packages=STATE_TRANSFER_PACKAGES, *, task=None) -> bool:
    """Installs Debian packages the node lacks.

    Returns:
        Whether any was installed.
    """
    packages = list(packages)
    query = access.run(["dpkg-query", "-W", "-f", "${db:Status-Abbrev}\\n", "--", *packages])
    statuses = query.stdout.splitlines()
    if query.ok and len(statuses) == len(packages) and all(status.startswith(b"ii") for status in statuses):
        return False
    _run_stage(access, ["sh", "-c", _APT, "sh", *packages], "Installing " + ", ".join(packages), task)
    return True


def _run_stage(access: NodeAccess, argv: list, stage: str, task) -> None:
    """Runs a command that installs Debian packages as root, as a stage of
    the task, whose cancel ends it.

    Raises:
        DbaError: It failed; the message has the end of its output.
    """
    _stage(task, stage, True)
    tail = []

    def keep(stream, data):
        tail.extend(data.decode("utf-8", "replace").splitlines())
        del tail[:-20]

    command = access.start(argv, env={"DEBIAN_FRONTEND": "noninteractive"},
                           as_root=True, on_output=keep)
    state = _waited(command, task, command.cancel)
    if state["exit_code"] != 0:
        raise DbaError(f"{stage} failed on `{access.node.get('name')}`: " + " / ".join(tail[-5:]))
    _stage(task, stage, False)


def ensure_service_user(access: NodeAccess, user: str = SERVICE_USER, *,
                        data_dir: Optional[str] = engine_server.DATA_DIR) -> None:
    """Creates the system user the server runs as, where there is none, and
    the data directory (none with ``data_dir`` None), owned by it (the engine
    initializes it); one there already is given to it, not what is in it. The
    user's home is none, so that no ``~/.my.cnf`` the server could be made to write is read as
    its options."""
    _root(access, ["sh", "-c", _SERVICE_USER, "sh", user, data_dir or ""], f"Creating the user {user}")


def _unit_path(component: str) -> str:
    return f"/etc/systemd/system/{unit_name(component)}"


def _unit_is(access: NodeAccess, component: str, content: str) -> bool:
    current = access.run(["cat", "--", _unit_path(component)], as_root=True)
    return current.ok and current.stdout == content.encode()


def install_unit(access: NodeAccess, component: str = "mariadb", content: Optional[str] = None) -> bool:
    """Writes a component's systemd unit, :func:`mariadbd_unit` by default,
    and has systemd read it, unless it is there as it is. A service that
    runs goes on as it was started; the unit is read at its next start.

    Returns:
        Whether it was written.
    """
    content = content or mariadbd_unit()
    if _unit_is(access, component, content):
        return False
    access.put_file(_unit_path(component), content.encode(), mode=0o644, owner="root:root")
    _root(access, ["systemctl", "daemon-reload"], "Reloading systemd")
    return True


def define_service(access: NodeAccess, component: str, argv: list, user: Optional[str] = None) -> bool:
    """A component's service on a VM, as :meth:`NodeAccess.define_service`
    asks for it: its unit (:func:`service_unit`), written where it differs.

    Returns:
        Whether it was written.
    """
    return install_unit(access, component, service_unit(component, argv, user))


def service_defined(access: NodeAccess, component: str, argv: list, user: Optional[str] = None) -> bool:
    """Whether :func:`define_service` would write nothing."""
    return _unit_is(access, component, service_unit(component, argv, user))


def program_dir(product: str, version: str) -> str:
    """Where :func:`ensure_program` unpacks a publisher's package, by its
    product in the package repository."""
    return f"{PROGRAMS_ROOT}/{product}/{version}"


def ensure_program(access: NodeAccess, product: str, version: str, program: str, *, nested: bool = True,
                   task=None) -> bool:
    """Unpacks a publisher's package of exactly one version on the node,
    unless it is there: fetched on this machine where the package repository
    lacks it (:func:`.server_packages.published_package`), copied and
    unpacked; the copy does not stay.

    Args:
        access (NodeAccess): The node.
        product (str): The product, as the package repository names it.
        version (str): The version.
        program (str): The program it must hold, by its path in the folder.
        nested (bool): Whether the package has a top folder.
        task: Told the stages and the bytes copied; its cancel stops the copy.

    Returns:
        bool: Whether it was installed.
    """
    folder = program_dir(product, version)
    if access.run(["test", "-f", f"{folder}/{PACKAGE_MARKER}"]).ok:
        return False
    local, sha256 = server_packages.published_package(product, version, node_platform(access), log=_task_log(task))
    remote = upload_package(access, local, task=task, sha256=sha256)
    _root(access, ["sh", "-c", _UNPACK, "sh", remote, folder, sha256, program,
                   "1" if nested else "0"], f"Unpacking {product} {version}", timeout=600)
    _root(access, ["rm", "-f", "--", remote], f"Removing {remote}")
    return True


def install_server(access: NodeAccess, local_package: str, version: str, *, task=None) -> str:
    """The whole install step: every stage above, in order, each skipped
    where it is done.

    Returns:
        The server's folder.
    """
    sha256 = file_sha256(local_package)
    package = upload_package(access, local_package, task=task, sha256=sha256)
    folder = unpack_server(access, package, version, sha256)
    install_os_packages(access, task=task)
    ensure_service_user(access)
    select_server(access, folder)
    install_unit(access)
    return folder


def node_platform(access: NodeAccess) -> str:
    """The platform key of the server packages for the node's architecture.

    Raises:
        DbaError: No server packages are built for it.
    """
    answer = access.run(["uname", "-m"])
    machine = answer.stdout.decode("utf-8", "replace").strip()
    platform = images.PLATFORMS.get(vendor_lib.architecture(machine)) if answer.ok else None
    if platform is None:
        raise DbaError(f"`{access.node.get('name')}` runs on `{machine or 'an unknown machine'}`, and MariaDB server "
                       f"packages for Linux are built for {' and '.join(images.PLATFORMS)} only.")
    return platform


def selected_server(access: NodeAccess) -> Optional[str]:
    """The name of the server folder :data:`CURRENT_SERVER` points at; None
    where no server was selected yet."""
    answer = access.run(["readlink", "--", CURRENT_SERVER])
    name = answer.stdout.decode("utf-8", "replace").strip()
    return os.path.basename(name) if answer.ok and name else None


def release_of(folder: Optional[str]) -> Optional[str]:
    """The release a server folder's name (``<version>-<sha12>``) holds."""
    return folder.rsplit("-", 1)[0] if folder else None


def installed_release(access: NodeAccess) -> Optional[str]:
    """The release the node's server runs from; None where none was
    selected yet."""
    return release_of(selected_server(access))


def set_release(version: str, accesses: list) -> str:
    """The one release a set's members install for its ``version``: an
    exact version as it is; for a series, the newest release a member runs
    already where it belongs to the series - so a member added later gets
    what the others run, not a newer release published meanwhile - else the
    series' newest release on the first answering member's architecture.

    Args:
        version (str): The set's ``version``.
        accesses (list): The set's members' node access; those that do not
            answer are passed over.

    Raises:
        DbaError: No member answers, or nothing of the series is published.
    """
    major, minor, patch = server_packages.parse_version(version)
    if patch is not None:
        return f"{major}.{minor}.{patch}"

    def read(access):
        try:
            return selected_server(access), node_platform(access)
        except (NodeUnreachable, NodeTimeout):
            return None

    found = [r for r in vendor_lib.parallel(*[lambda a=a: read(a) for a in accesses]) if r is not None]
    running = server_packages.newest_of_series(f"{major}.{minor}", [release_of(current) for current, _ in found])
    if running:
        return running
    if not found:
        raise DbaError(f"No member answers, so the release of MariaDB {version} to install cannot be chosen.")
    platform = found[0][1]
    return images.release(version, platform)


def ensure_server(access: NodeAccess, version: str, *, task=None) -> tuple:
    """The engine's install step on one node: the release a set's version
    stands for on the node's architecture (a series as its newest published
    release), fetched on this machine where it is not kept yet, copied to
    the node with progress, unpacked and selected; then the OS packages and
    the service user. The unit is the engine's to define
    (:func:`define_service`). Each stage is skipped where it is done.

    A node that runs another server already keeps it: changing the server
    of a running set is the upgrade action's, and the second value says so.

    Args:
        access (NodeAccess): The node.
        version (str): The release to install: :func:`set_release`'s.
        task: Told the stages and the bytes copied; its cancel stops the copy
            and the OS package install.

    Returns:
        tuple: Whether anything changed, and a ``not_applied`` message or None.
    """
    platform = node_platform(access)
    release = images.release(version, platform)
    _, package, folder = _release_folder(access, release, platform)
    current = selected_server(access)
    if current is not None and current != os.path.basename(folder):
        return False, (f"`{access.node.get('name')}` runs the server {current}, and the file asks for MariaDB "
                       f"{release} ({os.path.basename(folder)}): apply it with the upgrade action.")
    changed = False
    if current is None:
        _unpack(access, release, platform, package, task)
        select_server(access, folder)
        changed = True
    changed = install_os_packages(access, task=task) or changed
    ensure_service_user(access)
    return changed, None


def ensure_garbd(access: NodeAccess, *, task=None) -> bool:
    """The engine's install step on a node hosting a Galera set's
    arbitrator: what its certificate and its service need, and the newest
    ``garbd`` the package repository has for the node, copied, unpacked and
    selected. A node that has one keeps it, and one there is no package for
    stays without: the engine leaves its arbitrator out and says so.

    Args:
        access (NodeAccess): The node.
        task: Told the stages and the bytes copied; its cancel stops the copy.

    Returns:
        bool: Whether anything was installed.
    """
    changed = install_os_packages(access, ("openssl",), task=task)
    ensure_service_user(access, data_dir=None)
    if galera_arbiter.installed(access):
        return changed
    platform = node_platform(access)
    package = server_packages.component_package(cat.GARBD, platform)
    if package is None:
        return changed
    local = server_packages.component_package_file(cat.GARBD, package.version, platform, log=_task_log(task))
    remote = upload_package(access, local, task=task, sha256=package.sha256)
    folder = unpack_server(access, remote, package.version, package.sha256, root=GARBD_ROOT, program="bin/garbd",
                           what="garbd")
    _root(access, ["sh", "-c", _SELECT, "sh", GARBD_ROOT, os.path.basename(folder), galera_arbiter.GARBD_HOME],
          f"Selecting garbd {package.version}")
    return True


def install_workbench(access: NodeAccess, product: str, version: str, *, task=None, before=None) -> bool:
    """Installs the Workbench from its server package, with the package's own
    script, which takes nothing but Debian's packages from elsewhere. Nothing
    is configured.

    Args:
        access (NodeAccess): The node.
        product (str): Its product in the package repository.
        version (str): The version, one there is a package of for the node.
        task: Told the stages and the bytes copied; its cancel stops them.
        before: Called once the package is on the node, before it is installed; None for nothing.

    Returns:
        bool: True: a stage that changed the node.
    """
    local, sha256 = server_packages.published_package(product, version, node_platform(access), log=_task_log(task))
    remote = upload_package(access, local, task=task, sha256=sha256)
    folder = unpack_server(access, remote, version, sha256, root=WORKBENCH_STAGING, program=_WORKBENCH_INSTALL,
                           what="the Workbench")
    if before is not None:
        before()
    _run_stage(access, [f"{folder}/{_WORKBENCH_INSTALL}"], f"Installing the Workbench {version}", task)
    _root(access, ["rm", "-rf", "--", WORKBENCH_STAGING, remote], "Removing the Workbench's package")
    return True


def retire_garbd(access: NodeAccess) -> bool:
    """Stops the arbitrator a node ran before its group became one of
    database members, also for its next boot: it holds the port the member's
    Galera listens on. Whether there was anything to stop."""
    state = access.service(cat.GARBD, "status")
    if state == "missing":
        return False
    if state == "stopped":
        return access.stay_down_at_boot(cat.GARBD)
    access.service(cat.GARBD, "stop")
    return True


def _unpack(access: NodeAccess, release: str, platform: str, package: dict, task) -> None:
    """A release's package fetched on this machine where it is not kept
    yet, copied to the node and unpacked into its folder."""
    local = server_packages.fetch_package(release, platform, log=_task_log(task))
    remote = upload_package(access, local, task=task, sha256=package["sha256"])
    unpack_server(access, remote, package["version"], package["sha256"])


def _release_folder(access: NodeAccess, release: str, platform: Optional[str] = None) -> tuple:
    """The node's platform key, a release's package for it and its folder."""
    platform = platform or node_platform(access)
    package = server_packages.package_info(release, platform)
    return platform, package, server_dir(package["version"], package["sha256"])


def _unpacked(access: NodeAccess, folder: str, sha256: str) -> bool:
    answer = access.run(["cat", "--", f"{folder}/{PACKAGE_MARKER}"])
    return answer.ok and answer.stdout.decode("utf-8", "replace").strip() == sha256


def stage_release(access: NodeAccess, release: str, *, task=None) -> bool:
    """The upgrade action's first step on a member: a release unpacked into
    its own folder beside the server that runs, which goes on running.
    Skipped where the node runs it already or holds it unpacked.

    Args:
        access (NodeAccess): The node.
        release (str): The exact release.
        task: Told the stages and the bytes copied; its cancel stops the copy.

    Returns:
        bool: Whether anything was copied or unpacked.
    """
    platform, package, folder = _release_folder(access, release)
    if selected_server(access) == os.path.basename(folder) or _unpacked(access, folder, package["sha256"]):
        return False
    _unpack(access, release, platform, package, task)
    return True


def switch_release(access: NodeAccess, release: str) -> bool:
    """Points the member's server at a release :func:`stage_release`
    unpacked, while the server is stopped: its next start runs it. The
    folder of the release it ran stays.

    Returns:
        bool: Whether it ran another release.

    Raises:
        DbaError: The release is not unpacked on the node.
    """
    _, package, folder = _release_folder(access, release)
    if selected_server(access) == os.path.basename(folder):
        return False
    if not _unpacked(access, folder, package["sha256"]):
        raise DbaError(f"MariaDB {release} is not unpacked on `{access.node.get('name')}`: the upgrade copies it "
                       "there first.")
    select_server(access, folder)
    return True
