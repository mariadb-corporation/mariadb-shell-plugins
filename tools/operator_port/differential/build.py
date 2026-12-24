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

# Builds the upstream side of dba_plugin's differential test of the operator
# port (main.go) against a mariadb-operator checkout, which is never changed:
# the module is copied to a build folder, its go.mod gets a replace directive
# pointing at the checkout, and the overlay/*.go.txt files are added to the
# operator's packages with `go build -overlay` (they reach unexported
# functions).
#
# Usage:
#   tools/operator_port/differential/build.py [--operator DIR] [--out FILE] [--go GO]
#
# --operator  the checkout; MARIADB_OPERATOR_DIR, else ../mariadb-operator
#             next to this repository.
# --out       the binary; differential in the build folder without it.
# --go        the go command; GO, else go on the PATH, else /usr/local/go/bin/go.
#
# Prints the binary's path. Needs Go and the network for the operator's
# dependencies (the Go module cache keeps them).

# cSpell:ignore mariadb gofile

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODULE = "github.com/mariadb-operator/mariadb-operator/v26"
# overlay file -> the operator package it joins
OVERLAY = {
    "galera_config.go.txt": "pkg/galera/config",
    "controller_replication.go.txt": "pkg/controller/replication",
    "controller_galera.go.txt": "pkg/controller/galera",
}


def default_operator() -> Path:
    return Path(os.environ.get("MARIADB_OPERATOR_DIR") or HERE.parents[3] / "mariadb-operator")


def go_command():
    """The go command, or None without one."""
    found = os.environ.get("GO") or shutil.which("go")
    if not found and Path("/usr/local/go/bin/go").exists():
        found = "/usr/local/go/bin/go"
    return found


def build(operator: Path, out: Path = None, go: str = None) -> Path:
    """Builds the program and answers its path; without ``out`` it stays in
    its build folder, which is otherwise removed.

    Raises:
        RuntimeError: The checkout is not the operator, or a go step failed.
    """
    go = go or go_command()
    operator = Path(operator).resolve()
    if not go:
        raise RuntimeError("No go command: set GO or put go on the PATH.")
    if not (operator / "go.mod").is_file() or MODULE not in (operator / "go.mod").read_text(encoding="utf-8"):
        raise RuntimeError(f"{operator} is no mariadb-operator checkout ({MODULE}).")
    folder = Path(tempfile.mkdtemp(prefix="operator-differential-"))
    for name in ("go.mod", "main.go"):
        shutil.copy(HERE / name, folder / name)
    overlay = {"Replace": {str(operator / package / "zz_differential.go"): str(HERE / "overlay" / name)
                           for name, package in OVERLAY.items()}}
    (folder / "overlay.json").write_text(json.dumps(overlay), encoding="utf-8")
    keep = out is None
    out = folder / "differential" if keep else Path(out).resolve()
    env = dict(os.environ, GOFLAGS="-mod=mod", GOWORK="off", CGO_ENABLED="0")
    try:
        for step in ([go, "mod", "edit", f"-replace={MODULE}={operator}"],
                     [go, "mod", "tidy"],
                     [go, "build", f"-overlay={folder / 'overlay.json'}", "-o", str(out), "."]):
            result = subprocess.run(step, cwd=folder, env=env, capture_output=True, text=True)
            if result.returncode != 0:
                raise RuntimeError(f"{' '.join(step[:3])} failed:\n{result.stdout}{result.stderr}")
    finally:
        if not keep:
            shutil.rmtree(folder, ignore_errors=True)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Builds the upstream side of the operator port's differential test.")
    parser.add_argument("--operator", type=Path, default=default_operator(), help="the mariadb-operator checkout")
    parser.add_argument("--out", type=Path, help="the binary to write")
    parser.add_argument("--go", help="the go command")
    args = parser.parse_args()
    try:
        print(build(args.operator, args.out, args.go))
    except RuntimeError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
