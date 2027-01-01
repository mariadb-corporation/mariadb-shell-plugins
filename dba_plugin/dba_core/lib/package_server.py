# Copyright (c) 2027, MariaDB plc.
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


"""The package repository of a deployment, on its management node: where the
nodes of a private network get what is installed on them, as they reach no
other place (docs/package-repository.md, section 6).

nginx serves two things on the node's private address, to read only:

* ``/packages/`` - a repository in the layout of :mod:`.packages.layout`, in
  :data:`ROOT`. Only root writes to it: what it holds is run as root on the
  other nodes. A node is told a package's SHA-256 over its own session and
  refuses anything else (:func:`fetch`).
* ``/debian/`` and ``/debian-security/`` - Debian's archive, handed on from
  :data:`.debian.ARCHIVE` or the site's mirror and kept for a while. What comes through
  is signed by Debian, and ``apt`` on the node checks that.

Plain HTTP, as both are checked by other means and neither is a secret.
"""

# cSpell:ignore MariaDB nginx

import contextlib
import os
import threading
from typing import Callable, Optional

from dba_plugin.dba_core.lib import debian
from dba_plugin.dba_core.lib.access.base import NodeTimeout
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.node_script import PUT, private_ip, run_script
from dba_plugin.dba_core.lib.packages import layout

PORT = 8480
ROOT = layout.SHARED_FOLDER
_TIMEOUT = 1800
_CONFIG = "/etc/mariadb-dba/packages-nginx.conf"
# A service of its own: nginx.service is the Workbench's, and stops with it.
SERVICE = "packages"
_COMMAND = ["/usr/sbin/nginx", "-c", _CONFIG, "-g", "daemon off;"]

_SITE = """# Written by the MariaDB Shell dba plugin: the packages of this deployment's nodes.
user www-data;
worker_processes 1;
pid /run/mariadb-dba-packages.pid;
error_log stderr;
events {}
http {
  default_type application/octet-stream;
  sendfile on;
  access_log off;
  server_tokens off;
  proxy_cache_path /var/cache/mariadb-dba-debian levels=1:2 keys_zone=dba_debian:10m max_size=5g inactive=90d
                   use_temp_path=off;
  server {
    listen @ADDRESS@:@PORT@;
    if ($request_method !~ ^(GET|HEAD)$) { return 405; }
    resolver @RESOLVER@;
    set $debian @DEBIAN@;
    proxy_set_header Host @HOST@;
    proxy_ssl_server_name on;
    proxy_cache dba_debian;
    proxy_cache_key $uri;
    proxy_cache_lock on;
    proxy_cache_lock_timeout 10m;
    proxy_cache_lock_age 10m;
    proxy_cache_revalidate on;
    proxy_ignore_headers Cache-Control Expires;
    location /packages/ { alias @ROOT@/; }
    location ~ ^/debian(-security)?/dists/.*/by-hash/ { proxy_pass $debian; proxy_cache_valid 200 90d; }
    location ~ ^/debian(-security)?/dists/ { proxy_pass $debian; proxy_cache_valid 200 1m; }
    location ~ ^/debian(-security)?/pool/ { proxy_pass $debian; proxy_cache_valid 200 90d; }
    location / { return 404; }
  }
}
"""

# Sets up what the service needs, as root, with the site on stdin: $1 the repository's folder, $2 its marker, $3 the
# layout's version, $4 the site's file. nginx may start before the private address is there, so that it is allowed to
# listen on one that is not.
_SET_UP = "set -eu\n" + PUT + r"""
install -d -m 0755 "$1" /etc/sysctl.d "$(dirname -- "$4")"
[ -e "$1/$2" ] || printf '%s\n' "$3" > "$1/$2"
install -d -o www-data -g www-data -m 0700 /var/cache/mariadb-dba-debian
# every name server, as nginx goes on to the next; it takes no IPv6 address with a zone (fe80::1%eth0)
resolver=$(awk '/^nameserver/ && $2 !~ /%/ { printf "%s%s", sep, ($2 ~ /:/ ? "[" $2 "]" : $2); sep = " " }' /etc/resolv.conf)
site=$(sed "s|@RESOLVER@|${resolver:-127.0.0.1}|")
put "$4" <<EOF
$site
EOF
put /etc/sysctl.d/90-dba-packages.conf <<EOF
net.ipv4.ip_nonlocal_bind = 1
EOF
[ "$(cat /proc/sys/net/ipv4/ip_nonlocal_bind)" = 1 ] || echo 1 > /proc/sys/net/ipv4/ip_nonlocal_bind
nginx -t -q -c "$4"
# a site written by a run that ended before the restart: nginx wrote its pid file before it
[ ! "$4" -nt /run/mariadb-dba-packages.pid ] || changed=1
[ -z "$changed" ] || echo changed
"""

# Fetches a file, as root: $1 its URL, $2 where to, $3 its SHA-256. apt's own helper, which every Debian has,
# as a node has neither curl nor wget; it leaves nothing that does not match.
_FETCH = r"""set -eu
install -d -m 0755 "$(dirname -- "$2")"
trap 'rm -f -- "$2.part" "$2.part.FAILED"' EXIT
/usr/lib/apt/apt-helper -o Acquire::Retries=2 download-file "$1" "$2.part" "SHA256:$3" >/dev/null
chmod 0644 "$2.part"
mv -f -- "$2.part" "$2"
"""

# Puts a file of the repository where a package is unpacked from, as root, without a second copy: $1 the file, $2 where.
_LINK = r"""set -eu
install -d -m 0755 "$(dirname -- "$2")"
ln -f -- "$1" "$2"
"""

# Whether the node's own Debian release can be fetched, as root: $1 the URL it is served at. By its codename, as a
# site's mirror may lack the link `stable`; tried twice, as nginx may have been restarted a moment ago. No redirect is
# followed: the nodes behind this one do not reach where it leads.
_REACHED = r"""set -eu
. /etc/os-release
folder=$(mktemp -d)
trap 'rm -rf -- "$folder"' EXIT
for pause in 0 2; do
  sleep "$pause"
  ! /usr/lib/apt/apt-helper -o Acquire::Retries=0 -o Acquire::http::Timeout=10 \
    -o Acquire::http::AllowRedirect=false download-file \
    "$1/debian/dists/${VERSION_CODENAME:-stable}/InRelease" "$folder/file" >/dev/null 2>&1 || exit 0
done
exit 1
"""


def url(address: str) -> str:
    """Where the nodes reach the repository on the private ``address``."""
    return f"http://{address}:{PORT}"


class PackageServer:
    """The repository of a management node, as it and the nodes behind it
    use it: one for all of them, so that a package is copied there once.

    Args:
        name (str): The management node's name.
        address (str): Its private address.
        open_access: Opens node access to it, closed after each use.
    """

    def __init__(self, name: str, address: str, open_access: Callable):
        self.name = name
        self.url = url(address)
        self._open = open_access
        self._lock = threading.Lock()

    def deliver(self, access, local_path: str, target: str, sha256: str, *, task=None) -> bool:
        """Has a node get a package of this machine's repository from the
        management node's, copied there first where it is not yet; False
        where that cannot be, for it to be copied to the node itself.

        Args:
            access (NodeAccess): The node.
            local_path (str): The package, in the folders of a repository.
            target (str): The file on the node.
            sha256 (str): Its checksum.
            task: Told the bytes copied; its cancel stops the copy.
        """
        path = _repository_path(local_path)
        if path is None:
            return False
        if access.node["name"] == self.name:
            with self._lock:
                return self._hold(access, local_path, path, sha256, task) and access.run(
                    ["sh", "-c", _LINK, "sh", f"{ROOT}/{path}", target], as_root=True).ok
        if fetch(access, self.url, path, target, sha256):
            return True
        try:
            with self._lock, contextlib.closing(self._open()) as server:
                if not self._hold(server, local_path, path, sha256, task):
                    return False
        except DbaError:   # it does not answer, or its disk is full; a canceled task raises another error
            return False
        return fetch(access, self.url, path, target, sha256)

    @staticmethod
    def _hold(server, local_path: str, path: str, sha256: str, task) -> bool:
        """Copies a package to the management node unless it is there; False
        where that has no repository: one made before there was any gets it
        at the next deploy."""
        from dba_plugin.dba_core.lib import vm_install

        if not server.run(["test", "-f", f"{ROOT}/{layout.MARKER}"], as_root=True).ok:
            return False
        checksum_file = f"{ROOT}/{path}{layout.CHECKSUM_SUFFIX}"
        held = vm_install.remote_sha256(server, f"{ROOT}/{path}") == sha256
        if not held:
            vm_install.copy_package(server, local_path, f"{ROOT}/{path}", sha256, task=task)
        # a copy may have ended before its checksum was written
        if not held or not server.run(["test", "-f", checksum_file], as_root=True).ok:
            server.put_file(checksum_file, layout.checksum_text(sha256, os.path.basename(path)),
                            mode=0o644, owner="root:root")
        return True


def _repository_path(local_path: str) -> Optional[str]:
    """A package's path in the repository's layout, from the folders it is in; None for one in no such folders."""
    parts = os.path.abspath(local_path).split(os.sep)[-4:]
    try:
        return f"{layout.unit_path(*parts[:3])}/{layout.check_file_name(parts[3])}"
    except (DbaError, TypeError, IndexError):
        return None


def serve(access, address: str, archive: str, *, task=None) -> bool:
    """Has a node serve the repository on its private address, and hand on
    a Debian ``archive``; whether anything changed.

    Raises:
        DbaError: It has no such address, or a step failed.
    """
    from dba_plugin.dba_core.lib import vm_install

    address = private_ip(access, address)
    if vm_install.install_os_packages(access, ("nginx",), task=task):
        # Debian's own service has a welcome page answer on every address
        run_script(access, "systemctl disable -q --now nginx.service", what="Setting up nginx")
    site = _SITE
    for name, value in (("ADDRESS", address), ("PORT", str(PORT)), ("ROOT", ROOT), ("DEBIAN", archive),
                        ("HOST", archive.partition("://")[2])):
        site = site.replace(f"@{name}@", value)
    changed = run_script(access, _SET_UP, ROOT, layout.MARKER, layout.LAYOUT_VERSION, _CONFIG,
                         stdin=site.encode("utf-8"), what="Setting up the package repository")
    if access.define_service(SERVICE, _COMMAND) or changed or access.service(SERVICE, "status") != "running":
        access.service(SERVICE, "restart")
        return True
    return False


def reaches_debian(access, address: str) -> bool:
    """Whether the archive a node serves (:func:`serve`) answers, which it
    does where the node itself reaches the one it hands on."""
    try:
        return access.run(["sh", "-c", _REACHED, "sh", url(private_ip(access, address))], timeout=60, as_root=True).ok
    except NodeTimeout:
        return False


def fetch(access, source: str, path: str, target: str, sha256: str) -> bool:
    """Has a node fetch a package from a repository (:func:`url`) to a file
    of its own; False where it is not there, cannot be reached or is not
    the one of that checksum, for it to be copied another way."""
    try:
        return access.run(["sh", "-c", _FETCH, "sh", f"{source}/packages/{path}", target, sha256],
                          timeout=_TIMEOUT, as_root=True).ok
    except NodeTimeout:
        return False
