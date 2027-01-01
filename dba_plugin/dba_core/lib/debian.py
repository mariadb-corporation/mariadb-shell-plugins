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


"""Where a node's ``apt`` gets Debian's packages.

A VM uses the archive its management node hands on (:mod:`.package_server`),
the site's mirror (the target's ``debian_mirror``), or Debian's own. All of
them have the folders ``/debian`` and ``/debian-security``, and ``apt`` checks
Debian's signatures whichever it is.
"""

# cSpell:ignore MariaDB

from dba_plugin.dba_core.lib.node_script import run_script

ARCHIVE = "http://deb.debian.org"
"""Debian's own archive."""

MIRROR_PATTERN = r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?"
"""What a mirror looks like: an address without a path."""

# Reads the package lists, as root, in a script with `set -e`. A new cloud server does that by itself too: apt's own
# waiting (`DPkg::Lock::Timeout`) is not for that lock, so this waits for it, 10 minutes at most.
UPDATE_LISTS = r"""tries=0
until said=$(LC_ALL=C apt-get -q -o DPkg::Lock::Timeout=600 update 2>&1); do
  tries=$((tries + 1))
  case "$said" in *"Could not get lock"*) [ "$tries" -ge 120 ] || { sleep 5; continue; } ;; esac
  printf '%s\n' "$said" >&2
  exit 1
done
"""

# Points the node's apt sources at an archive, as root: $1 its URL. Only Debian's public archive is replaced - its
# security updates are also named without a folder - and the one this script put there before, which it notes: a mirror
# somebody set stays. Nothing to do for Debian's own where nothing was replaced.
USE_ARCHIVE = r"""set -eu
note=/etc/apt/mariadb-dba-archive
before=$(cat "$note" 2>/dev/null || true)
[ -n "$before" ] || [ "$1" != @ARCHIVE@ ] || exit 0
before=$(printf '%s' "${before:-@ARCHIVE@}" | sed 's/[.]/[.]/g')
for file in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; do
  [ -f "$file" ] || continue
  sed -E "s#https?://security[.]debian[.]org(/debian-security)?/?([[:space:]]|\$)#$1/debian-security\2#g
s#https?://(deb|ftp[a-z.]*)[.]debian[.]org(/debian(-security)?)#$1\2#g
s#$before(/debian(-security)?)#$1\1#g" "$file" > "$file.dba"
  if cmp -s "$file.dba" "$file"; then rm -f "$file.dba"; else
    chmod 0644 "$file.dba"; mv -f "$file.dba" "$file"; echo changed
  fi
done
printf '%s\n' "$1" > "$note"
""".replace("@ARCHIVE@", ARCHIVE)


def use_archive(access, source: str) -> bool:
    """Has a node's ``apt`` use an archive; whether that changed.

    Raises:
        DbaError: The node refused it.
    """
    return run_script(access, USE_ARCHIVE, source, what="Setting the Debian archive")
