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


"""The daily security updates of a deployment's VMs.

Each node installs Debian's security updates by itself, with Debian's own
``unattended-upgrades``, from the archive its ``apt`` uses (:mod:`.debian`).
A timer of ours starts it in place of Debian's, so that the nodes of a set
take turns: one goes first, and the others follow hours later, only while that
one's server answers.

Nothing here restarts MariaDB, which is no Debian package on a node, nor the
node: :func:`read` tells what runs on with files an update replaced. Other
services of a node restart where their package, or the run, does that.
"""

# cSpell:ignore MariaDB mariadbd garbd codename

from typing import Optional

from dba_plugin.dba_core.lib.cluster.server import CONFIG_FILE, PORT, SERVER_HOME
from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.node_script import PUT, filled, run_script
from dba_plugin.dba_core.lib.topology import catalogue as cat

PACKAGE = "unattended-upgrades"
OVERDUE_SECONDS = 3 * 24 * 3600
"""How long a node may go without an update run that succeeded before the status warns."""

_DIR = "/var/lib/mariadb-dba-os-updates"
_SCRIPT = "/usr/local/sbin/mariadb-dba-os-updates"
_SERVICE = "mariadb-dba-os-updates.service"
_TIMER = "mariadb-dba-os-updates.timer"
_SETTINGS = "/etc/apt/apt.conf.d/99-mariadb-dba-os-updates"
# When the first node of a set updates, and all the others: at night, apart from each other.
_FIRST = ("01:00", "30m")
_OTHERS = ("05:00", "2h")

# Services of ours an update never restarts, only names: a set's servers, and what may be at work on the deployment.
_LEFT_RUNNING = (*cat.SET_MEMBERS, "manager")

# Defines `stale`: names each service of ours that runs on with a file an update replaced.
_STALE = r"""stale() {
  for unit in $(systemctl list-units --type=service --state=active --plain --no-legend 'dba-*' | cut -d ' ' -f 1); do
    pid=$(systemctl show --property=MainPID --value "$unit")
    if [ "${pid:-0}" != 0 ] && grep -q ' /usr/.* (deleted)$' "/proc/$pid/maps" 2>/dev/null; then
      unit=${unit#dba-}
      echo "${unit%.service}"
    fi
  done
}
"""

# What a run does, as root: $1 and $2 the address and port that must answer first, or nothing. It notes how it ended
# in the file `state`: `result`, `updated` (the last run that succeeded) and `pending` (security updates left).
# `answers` logs in, if only to be refused: the client's own errors, 2000 to 2999, say that no server answered. A
# connection just opened and closed, or without TLS where the set requires that, counts against max_connect_errors:
# after 100 nights the server would refuse the node. The node's own server has the same TLS settings.
_RUN = r"""#!/bin/sh
# Written by the MariaDB Shell dba plugin: installs Debian's security updates.
set -u
export DEBIAN_FRONTEND=noninteractive LC_ALL=C
@STALE@state=@DIR@/state
updated=$(sed -n 's/^updated=//p' "$state")
since=$(sed -n 's/^since=//p' "$state")
note() {
  pending=$(apt-get -s dist-upgrade 2>/dev/null | grep '^Inst' | grep -c 'Debian-Security')
  printf 'result=%s\nupdated=%s\nsince=%s\npending=%s\n' "$1" "$updated" "$since" "$pending" > "$state.new"
  mv -f "$state.new" "$state"
}
answers() {
  tls=--skip-ssl
  if grep -q '^ssl_cert=' @CONFIG@ 2>/dev/null; then tls=--skip-ssl-verify-server-cert; fi
  said=$(timeout 20 @CLIENT@ --no-defaults "$tls" --connect-timeout=15 -u dba-ping -h "$1" -P "$2" \
    -e 'SELECT 1' 2>&1 </dev/null) || printf '%s' "$said" | grep -q '^ERROR [13-9][0-9]* '
}
if [ -n "${1:-}" ] && ! answers "$1" "$2"; then
  echo "the node updated first, $1, does not answer on port $2: nothing is installed"
  note held
  exit 0
fi
if apt-get -q -o APT::Update::Error-Mode=any -o DPkg::Lock::Timeout=600 update && unattended-upgrade -v; then
  updated=$(date +%s)
  note ok
else
  note failed
  exit 1
fi
# their packages know nothing of our services
stale | grep -vx @LEFT_RUNNING@ | while read -r service; do systemctl restart "dba-$service.service"; done
exit 0
"""

# Only security updates, never a reboot, and not at the times of Debian's own timers.
_APT = r"""// Written by the MariaDB Shell dba plugin: @SCRIPT@ runs unattended-upgrade.
#clear Unattended-Upgrade::Origins-Pattern;
Unattended-Upgrade::Origins-Pattern { "origin=Debian,codename=${distro_codename}-security,label=Debian-Security"; };
Unattended-Upgrade::Automatic-Reboot "false";
APT::Periodic::Update-Package-Lists "0";
APT::Periodic::Unattended-Upgrade "0";
"""

_UNIT = r"""[Unit]
Description=Debian's security updates on a node of a MariaDB topology (dba)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/sh @SCRIPT@ @AFTER@
TimeoutStartSec=2h
"""

# A night the node was off is not made up for at its next boot: after an outage a whole set would update at once.
_TIMES = r"""[Unit]
Description=When a node of a MariaDB topology updates itself (dba)

[Timer]
OnCalendar=*-*-* @TIME@
RandomizedDelaySec=@SPREAD@
FixedRandomDelay=true

[Install]
WantedBy=timers.target
"""


def _file(path: str, text: str) -> str:
    return f"put {path} <<'DBA_END'\n{text}DBA_END\n"


# Notes since when the node is to update itself, so that one where the rest fails is overdue some day, and ends the
# script where the package is missing, noting that it was not there before.
_PACKAGE_THERE = f"""[ -e {_DIR}/state ] || {{
  printf 'result=waiting\\nsince=%s\\n' "$(date +%s)" > {_DIR}/state
  changed=1
}}
dpkg-query -W -f '${{db:Status-Abbrev}}' {PACKAGE} 2>/dev/null | grep -q '^ii' || {{
  touch {_DIR}/installed
  echo changed
  exit 0
}}
"""

# Starts the timer where anything is new, as root.
_START = f"""if [ -n "$changed" ] || ! systemctl is-active -q {_TIMER}; then
  systemctl daemon-reload
  systemctl enable -q {_TIMER}
  systemctl restart {_TIMER}
  echo changed
fi
"""

# Takes it off a node again, as root, with the package where it was not there before.
_REMOVE = f"""set -eu
[ -e {_DIR} ] || exit 0
systemctl disable -q --now {_TIMER} 2>/dev/null || true
rm -f {_SCRIPT} {_SETTINGS} /etc/systemd/system/{_SERVICE} /etc/systemd/system/{_TIMER}
systemctl daemon-reload
if [ -e {_DIR}/installed ]; then
  DEBIAN_FRONTEND=noninteractive apt-get -q -y -o DPkg::Lock::Timeout=600 purge {PACKAGE} >/dev/null
fi
systemctl reset-failed -q {_SERVICE} 2>/dev/null || true
rm -rf {_DIR}
echo changed
"""

# How the last run ended, and what is due for its updates to be used, as root.
_READ = f"""set -u
[ -e {_DIR}/state ] || {{ echo off; exit 0; }}
{_STALE}cat {_DIR}/state
echo "now=$(date +%s)"
if [ -e /run/reboot-required ]; then echo reboot=yes; fi
echo "restart=$(stale | xargs)"
"""

# How a last run ended, for a finding.
_ENDED = {"ok": "was the last one that succeeded", "waiting": "is still to come, or a deploy could not set it up",
          "failed": f"failed (see `journalctl -u {_SERVICE}` on it)",
          "held": "waited for the set's first node, whose server did not answer"}


def first_of(members: list) -> Optional[dict]:
    """The member of a set that updates first, every night the same: the last
    one. None where the others have nobody to wait for: in a set of one, or
    where it has no private address, which its server listens on."""
    return members[-1] if len(members) > 1 and members[-1].get("private_address") else None


def set_up(access, first: Optional[dict], *, task=None) -> bool:
    """Has a node install security updates daily; whether anything changed.

    Args:
        access (NodeAccess): The node.
        first (dict): The member of its set that updates first
            (:func:`first_of`), which may be this node; None without one.
        task: The task the work runs in.

    Raises:
        DbaError: A step failed.
    """
    from dba_plugin.dba_core.lib import vm_install

    goes_first = first is not None and first["name"] == access.node["name"]
    after = "" if first is None or goes_first else f"{first['private_address'].partition('/')[0]} {PORT}"
    time, spread = _FIRST if goes_first else _OTHERS
    left_running = " ".join(f"-e {service}" for service in _LEFT_RUNNING)
    # the settings come before the package, which would switch on Debian's own times
    script = (PUT + f"set -eu\ninstall -d -m 0755 {_DIR} /etc/apt/apt.conf.d\n"
              + _file(_SETTINGS, filled(_APT, SCRIPT=_SCRIPT)) + _PACKAGE_THERE
              + _file(_SCRIPT, filled(_RUN, DIR=_DIR, CLIENT=f"{SERVER_HOME}/bin/mariadb", CONFIG=CONFIG_FILE,
                                       STALE=_STALE, LEFT_RUNNING=left_running))
              + _file(f"/etc/systemd/system/{_SERVICE}", filled(_UNIT, SCRIPT=_SCRIPT, AFTER=after))
              + _file(f"/etc/systemd/system/{_TIMER}", filled(_TIMES, TIME=time, SPREAD=spread)) + _START)
    what = "Setting up the security updates"
    changed = run_script(access, script, what=what)
    if changed and vm_install.install_os_packages(access, (PACKAGE,), task=task):
        run_script(access, script, what=what)
    return changed


def remove(access) -> bool:
    """Ends a node's daily updates; whether it had them.

    Raises:
        DbaError: A step failed.
    """
    return run_script(access, _REMOVE, what="Ending the security updates", timeout=1200)


def read(access) -> Optional[dict]:
    """How a node's updates stand; None where it has none, or does not answer.

    Returns:
        dict: ``result`` of the last run - ``ok``, ``failed``, ``held`` (the
        set's first node did not answer) or ``waiting`` for the first one -
        ``updated_at``, when one last succeeded, in seconds since 1970;
        ``pending``, the security updates left; ``restart``, the components
        and services of ours that run on with replaced files; ``reboot``,
        whether the system asks for one; and ``overdue``, whether none
        succeeded for :data:`OVERDUE_SECONDS`.
    """
    try:
        answer = access.run(["sh", "-c", _READ], timeout=60, as_root=True)
    except DbaError:
        return None
    found = dict(line.split("=", 1) for line in answer.stdout.decode("utf-8", "replace").splitlines() if "=" in line)
    if not answer.ok or "result" not in found:
        return None

    def number(name):
        return int(found[name]) if found.get(name, "").isdigit() else None

    updated, since = number("updated"), number("since")
    return {"result": found["result"], "updated_at": updated, "pending": number("pending"),
            "restart": found.get("restart", "").split(), "reboot": "reboot" in found,
            "overdue": (number("now") or 0) - (updated or since or 0) > OVERDUE_SECONDS}


def installing(access) -> bool:
    """Whether a node's daily run is at work, which its reboot would cut off.

    Raises:
        DbaError: The node does not answer.
    """
    answer = access.run(["systemctl", "show", "--property=ActiveState", "--value", "--", _SERVICE], timeout=60,
                        as_root=True)
    return answer.stdout.decode("utf-8", "replace").strip() == "activating"


def finding(node: str, entry: dict) -> Optional[str]:
    """What is wrong with a node's updates, as :func:`read` answers them; None where nothing is."""
    if not entry["overdue"]:
        return None
    return (f"{node} has installed no security updates for days: its last run "
            f"{_ENDED.get(entry['result'], entry['result'])}.")
