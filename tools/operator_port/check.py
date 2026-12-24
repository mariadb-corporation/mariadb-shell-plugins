#!/usr/bin/env python3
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

# What changed in mariadb-operator since the commit dba_plugin's engine was
# translated from (dba_plugin/docs/topology-manager-analysis.md, section 3.3).
#
# Reads dba_plugin/dba_core/lib/cluster/operator/UPSTREAM (the pinned commit)
# and PORTMAP.json (which Python file comes from which Go files and
# functions), then prints, per Python file, the upstream changes to its Go
# files between the pin and the upstream branch: a summary by default, the
# whole diff with --diff. It also lists
#
# - files added to or removed from the watched upstream folders, so new
#   upstream logic is not missed;
# - functions of a mapped Go file that are new since the pin and neither
#   ported nor listed as not ported;
# - mapped functions that are gone upstream.
#
# A sync is then one pull request: port the reported changes, translate the
# changed tests, move the pin in UPSTREAM (and `date`/`describe`), and update
# PORTMAP.json and the `# operator:` markers. Then run the differential test
# against a checkout at the new pin (tools/operator_port/differential/README.md):
#   MARIADB_OPERATOR_DIR=<checkout> run_tests.py --go -k differential
# (in dba_plugin/dba_core); a new difference is a port bug to fix or a
# deliberate departure for its DEVIATIONS table.
#
# Usage:
#   tools/operator_port/check.py [--checkout DIR] [--from REF] [--to REF] [--diff] [--no-fetch]
#
# --checkout DIR  an existing clone of the operator to read (it is fetched,
#                 never checked out or changed otherwise); without it the
#                 repository is cloned, without file contents until they
#                 are read, into a temporary folder.
# --from REF      what to compare from; the pinned commit without it.
# --to REF        what to compare with; the upstream default branch's head
#                 without it.
# --no-fetch      read the checkout as it is.
#
# Exit code 0: nothing changed upstream; 1: changes to look at; 2: an error.
# Needs git on the PATH and nothing outside Python's standard library.

# cSpell:ignore mariadb PORTMAP

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OPERATOR = REPO / "dba_plugin" / "dba_core" / "lib" / "cluster" / "operator"
# A Go function or method: `func Name(` or `func (r *Type) Name(`, generics allowed.
_GO_FUNC = re.compile(r"^func\s+(?:\(\s*(?:\w+\s+)?\*?(\w+)(?:\[[^\]]*\])?\s*\)\s*)?(\w+)", re.MULTILINE)


def git(checkout: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def read_pin() -> dict:
    lines = (OPERATOR / "UPSTREAM").read_text(encoding="utf-8").splitlines()
    return dict(line.split(": ", 1) for line in lines if ": " in line)


def go_functions(checkout: Path, ref: str, path: str):
    """The functions of a Go file at a commit, `Type.Name` for methods; None
    where the file does not exist there."""
    result = subprocess.run(["git", "-C", str(checkout), "show", f"{ref}:{path}"], capture_output=True,
                            text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        return None
    return {f"{receiver}.{name}" if receiver else name for receiver, name in _GO_FUNC.findall(result.stdout)}


def files_in(checkout: Path, ref: str, folders) -> set:
    return set(git(checkout, "ls-tree", "-r", "--name-only", ref, "--", *folders).splitlines())


def prepare(args, pin: dict) -> Path:
    if args.checkout:
        checkout = Path(args.checkout).resolve()
        if not args.no_fetch:
            git(checkout, "fetch", "--quiet", "origin")
        return checkout
    folder = Path(tempfile.mkdtemp(prefix="operator-port-"))
    subprocess.run(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout", pin["repository"],
                    str(folder)], check=True)
    return folder


def main() -> int:
    parser = argparse.ArgumentParser(description="What changed upstream since the operator port's pin.")
    parser.add_argument("--checkout", help="an existing clone of mariadb-operator")
    parser.add_argument("--to", help="the upstream commit to compare with; the default branch's head")
    parser.add_argument("--from", dest="base", help="the commit to compare from; the pin without it")
    parser.add_argument("--diff", action="store_true", help="print the whole diff of each changed file")
    parser.add_argument("--no-fetch", action="store_true", help="do not fetch the checkout")
    args = parser.parse_args()

    pin = read_pin()
    port_map = json.loads((OPERATOR / "PORTMAP.json").read_text(encoding="utf-8"))
    checkout = prepare(args, pin)
    base = git(checkout, "rev-parse", args.base or pin["commit"]).strip()
    target = args.to or git(checkout, "rev-parse", "origin/HEAD", check=False).strip() or "HEAD"
    target = git(checkout, "rev-parse", target).strip()
    print(f"From: {base[:12]} (pinned: {pin['commit'][:12]}, {pin.get('describe', '')}); to: {target[:12]} "
          f"({git(checkout, 'describe', '--tags', target, check=False).strip()})")
    if target == base:
        print("Both are the same commit: nothing to do.")
        return 0

    changed = False
    not_ported = port_map.get("not_ported", {})
    for ported, sources in sorted(port_map["ports"].items()):
        lines = []
        for go_file, functions in sorted(sources.items()):
            stat = git(checkout, "diff", "--stat", base, target, "--", go_file).strip()
            before, after = go_functions(checkout, base, go_file), go_functions(checkout, target, go_file)
            if after is None:
                lines.append(f"  {go_file}: REMOVED upstream")
                continue
            known = set(functions) | set(not_ported.get(go_file, {}).get("functions", ()))
            new = sorted((after - (before or set())) - known)
            gone = sorted(set(functions) - after)
            if stat:
                lines.append(f"  {go_file}: {stat.splitlines()[-1].strip()}")
            if new:
                lines.append(f"    new functions, not mapped: {', '.join(new)}")
            if gone:
                lines.append(f"    mapped functions gone upstream: {', '.join(gone)}")
            if stat and args.diff:
                lines.append(git(checkout, "diff", base, target, "--", go_file))
        if lines:
            changed = True
            print(f"\n{ported}")
            print("\n".join(lines))

    folders = port_map.get("watch", [])
    before, after = files_in(checkout, base, folders), files_in(checkout, target, folders)
    for title, files in (("New upstream files", after - before), ("Removed upstream files", before - after)):
        if files:
            changed = True
            print(f"\n{title} in the watched folders:")
            print("\n".join(f"  {f}" for f in sorted(files)))

    if not changed:
        print("\nNothing the port maps or watches changed.")
    return 1 if changed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, subprocess.CalledProcessError, KeyError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)
