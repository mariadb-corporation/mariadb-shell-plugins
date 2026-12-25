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
   packages ship none), reading :data:`CONFIG_PATH`, which the engine writes.

The layout is the engine's (:mod:`.cluster.server`): the option file
:data:`CONFIG_PATH` is its ``/etc/my.cnf``, the socket's folder
``/run/mysqld``, and :func:`select_server` points its server home
``/opt/mariadb`` at ``current`` too, so that the engine's commands - such as
``mariadbd --wsrep-recover`` beside a stopped server - are the same on a VM
as in a container.

:func:`install_server` runs them in order. Long stages report to a task
(``stage_started``, ``progress``, ``stage_finished``) and stop when it is
cancelled: the copy and the OS package install are cancelled with it.
"""

# cSpell:ignore MariaDB mariadbd socat iproute openssl nologin useradd dpkg noninteractive

import os
from typing import Optional

from dba_plugin.dba_core.lib.access.base import NodeAccess, Result
from dba_plugin.dba_core.lib.access.ssh import WORK_DIR, unit_name
from dba_plugin.dba_core.lib.cluster import server as engine_server
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.server_packages import file_sha256

PACKAGES_DIR = f"{WORK_DIR}/packages"
SERVER_ROOT = "/opt/mariadb-dba/server"
CURRENT_SERVER = f"{SERVER_ROOT}/current"
CONFIG_PATH = engine_server.CONFIG_FILE
PACKAGE_MARKER = ".dba-package-sha256"
STATE_TRANSFER_PACKAGES = ("socat", "iproute2", "rsync", "openssl")
SERVICE_USER = "mysql"
OS_PACKAGES_TIMEOUT = 1800

# Unpacks a package as root: $1 the package, $2 its folder (named by version
# and checksum), $3 its checksum. Skipped where the folder holds that package
# already; a folder of that name holding anything else is left alone and
# refused (exit 3), since a server may run from it. Otherwise unpacked beside
# it (the build's top folder dropped, owned by root, no setuid or setgid
# bits), marked, and moved into place.
_UNPACK = r"""set -eu
package=$1 target=$2 sha=$3
if [ "$(cat -- "$target/.dba-package-sha256" 2>/dev/null)" = "$sha" ]; then echo kept; exit 0; fi
if [ -e "$target" ]; then echo "$target holds another package" >&2; exit 3; fi
parent=$(dirname -- "$target")
mkdir -p -- "$parent"
tmp=$(mktemp -d -- "$parent/.unpack.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
tar -xf "$package" -C "$tmp" --strip-components=1 --no-same-owner
find "$tmp" -perm /6000 -exec chmod ug-s {} +
chmod 0755 "$tmp"
test -x "$tmp/bin/mariadbd"
printf '%s' "$sha" > "$tmp/.dba-package-sha256"
mv -T -- "$tmp" "$target"
echo unpacked
"""

# Points current at a server folder, in one rename: $1 the server root, $2 the
# folder's name; and $3, the engine's server home, at current.
_SELECT = r"""set -eu
ln -sfnT -- "$2" "$1/.current.new"
mv -fT -- "$1/.current.new" "$1/current"
ln -sfnT -- "$1/current" "$3.new"
mv -fT -- "$3.new" "$3"
"""

# Installs Debian packages as root, waiting for another apt to finish.
_APT = r"""set -eu
apt-get -q -o DPkg::Lock::Timeout=600 update
apt-get -q -y -o DPkg::Lock::Timeout=600 install --no-install-recommends "$@"
"""

_SERVICE_USER = r"""set -eu
id -u "$1" >/dev/null 2>&1 || useradd --system --user-group --home-dir /nonexistent --no-create-home \
  --shell /usr/sbin/nologin "$1"
"""


def mariadbd_unit(server_dir: str = CURRENT_SERVER, config_path: str = CONFIG_PATH, user: str = SERVICE_USER) -> str:
    """The systemd unit of ``mariadbd``: the server in ``server_dir`` with its
    one configuration file. Long start and stop timeouts, since a Galera
    state transfer or a large buffer pool takes time, never killed on stop,
    and never restarted by systemd: the engine repairs a member (a deploy
    starts what is down; no automatic failover), and a node command
    ``kill`` - a failure on purpose - stays killed. The package's ``bin`` comes first on
    the PATH, for the state transfer scripts and ``mariadb-backup``."""
    return f"""[Unit]
Description=MariaDB server (dba)
After=network-online.target
Wants=network-online.target

[Service]
Type=exec
User={user}
Group={user}
ExecStart={server_dir}/bin/mariadbd --defaults-file={config_path}
Environment=PATH={server_dir}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RuntimeDirectory=mysqld
RuntimeDirectoryPreserve=yes
LimitNOFILE=32768
LimitMEMLOCK=524288
TimeoutStartSec=900
TimeoutStopSec=900
SendSIGKILL=no
KillMode=process
Restart=no
UMask=007
PrivateTmp=false

[Install]
WantedBy=multi-user.target
"""


def _checked(result: Result, what: str) -> Result:
    if not result.ok:
        detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise DbaError(f"{what} failed (exit code {result.exit_code}): {detail}")
    return result


def _root(access: NodeAccess, argv: list, what: str, **kwargs) -> Result:
    return _checked(access.run(argv, as_root=True, **kwargs), what)


def _waited(waitable, task, cancel) -> dict:
    """Waits for a transfer or command, cancelling it with the task."""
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


def _remote_sha256(access: NodeAccess, path: str) -> Optional[str]:
    result = access.run(["sha256sum", "--", path], as_root=True)
    return result.stdout.split()[0].decode() if result.ok and result.stdout.split() else None


def upload_package(access: NodeAccess, local_path: str, *, task=None, sha256: Optional[str] = None) -> str:
    """Copies a server package to the node, unless it is there already.

    Args:
        access (NodeAccess): The node.
        local_path (str): The package, as ``fetch_package`` keeps it.
        task: Told the stage and the bytes copied; its cancel stops the copy.
        sha256 (str): The package's checksum; read from the file without one.

    Returns:
        The package's path on the node.

    Raises:
        DbaError: The copy on the node does not match.
    """
    sha256 = sha256 or file_sha256(local_path)
    remote = f"{PACKAGES_DIR}/{os.path.basename(local_path)}"
    if _remote_sha256(access, remote) == sha256:
        return remote
    stage = f"Copying {os.path.basename(local_path)}"
    _stage(task, stage, True)
    _root(access, ["install", "-d", "-m", "0755", PACKAGES_DIR], "Creating the packages folder")
    progress = None if task is None else (lambda done, total: task.progress(done, total, stage))
    transfer = access.put_local_file(local_path, remote, mode=0o644, owner="root", on_progress=progress)
    state = _waited(transfer, task, transfer.cancel)
    if state["state"] != "done":
        raise DbaError(f"The copy of {local_path} to `{access.node.get('name')}` was {state['state']}.")
    if _remote_sha256(access, remote) != sha256:
        access.run(["rm", "-f", "--", remote], as_root=True)
        raise DbaError(f"The copy of {local_path} on `{access.node.get('name')}` does not match its checksum: "
                       "it was removed.")
    _stage(task, stage, False)
    return remote


def server_dir(version: str, sha256: str) -> str:
    """Where a package is unpacked: named by its version and the first 12
    hex digits of its SHA-256.

    Args:
        version (str): The server version.
        sha256 (str): The package's SHA-256, in hex.
    """
    if not isinstance(version, str) or not version or "/" in version or version.startswith("."):
        raise DbaError(f"{version!r} is no server version.")
    if not isinstance(sha256, str) or len(sha256) < 12 or any(c not in "0123456789abcdef" for c in sha256.lower()):
        raise DbaError(f"{sha256!r} is no SHA-256 of a package.")
    return f"{SERVER_ROOT}/{version}-{sha256.lower()[:12]}"


def unpack_server(access: NodeAccess, package: str, version: str, sha256: str) -> str:
    """Unpacks a package copied to the node into its own folder
    (:func:`server_dir`), unless that holds it already.

    Args:
        access (NodeAccess): The node.
        package (str): The package's path on the node.
        version (str): The server version.
        sha256 (str): The package's SHA-256.

    Returns:
        The folder.
    """
    target = server_dir(version, sha256)
    _root(access, ["sh", "-c", _UNPACK, "sh", package, target, sha256], f"Unpacking MariaDB {version}",
          timeout=600)
    return target


def select_server(access: NodeAccess, folder: str) -> None:
    """Points :data:`CURRENT_SERVER`, which the unit runs, at a server
    folder :func:`unpack_server` made.

    Args:
        access (NodeAccess): The node.
        folder (str): The folder.
    """
    parent, name = os.path.split(folder)
    if parent != SERVER_ROOT or not name or name.startswith(".") or name == "current":
        raise DbaError(f"{folder!r} is no server folder.")
    _root(access, ["sh", "-c", _SELECT, "sh", SERVER_ROOT, name, engine_server.SERVER_HOME],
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
    stage = "Installing " + ", ".join(packages)
    _stage(task, stage, True)
    tail = []

    def keep(stream, data):
        tail.extend(data.decode("utf-8", "replace").splitlines())
        del tail[:-20]

    command = access.start(["sh", "-c", _APT, "sh", *packages], env={"DEBIAN_FRONTEND": "noninteractive"},
                           as_root=True, on_output=keep)
    state = _waited(command, task, command.cancel)
    if state["exit_code"] != 0:
        raise DbaError(f"{stage} failed on `{access.node.get('name')}`: " + " / ".join(tail[-5:]))
    _stage(task, stage, False)
    return True


def ensure_service_user(access: NodeAccess, user: str = SERVICE_USER) -> None:
    """Creates the system user the server runs as, where there is none."""
    _root(access, ["sh", "-c", _SERVICE_USER, "sh", user], f"Creating the user {user}")


def install_unit(access: NodeAccess, component: str = "mariadb", content: Optional[str] = None) -> bool:
    """Writes a component's systemd unit, :func:`mariadbd_unit` by default,
    and has systemd read it, unless it is there as it is.

    Returns:
        Whether it was written.
    """
    path = f"/etc/systemd/system/{unit_name(component)}"
    data = (content or mariadbd_unit()).encode()
    current = access.run(["cat", "--", path], as_root=True)
    if current.ok and current.stdout == data:
        return False
    access.put_file(path, data, mode=0o644, owner="root:root")
    _root(access, ["systemctl", "daemon-reload"], "Reloading systemd")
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
