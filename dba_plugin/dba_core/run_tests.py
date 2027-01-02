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

# Runs the tests of the dba plugin: dba_core and every vendor plugin of the
# dba_plugin plugin group.
#
# MARIADB_SHELL=<path to the mariadb-shell binary>, else the one on the PATH.
# MARIADB_SHELL_USER_CONFIG_HOME=<shell user config home>, else a temporary
# one. Either way the run keeps its secrets there, with the shell's plaintext
# credential helper, never in the OS secret store - the tests store and
# delete API keys.
#
# --go also runs the operator port's differential test against upstream's Go
# code (tests/unit/test_cluster_differential.py).
#
# --live also runs the tests against the vendors' real APIs, for each vendor
# whose DBA_TEST_<VENDOR>_API_KEY environment variable is set.
#
# --containers also runs the tests against this machine's container engine,
# found as the Docker CLI finds it. They create containers, volumes, a network
# and the node image - fetching a server package - all labelled dba_test,
# and remove them again; the base image a build pulls is left.
#
# --ssh also runs the node access tests against sshd containers on this
# machine's container engine (docker CLI): an image, two containers and a
# network, all labelled dba_test_ssh and removed again; they fetch a server
# package. --proxmox runs them on a container created at the Proxmox VE
# cluster of the stored proxmox key, and deletes it again; where this
# machine reaches the cluster's hosts but not its guests (a VPN routing only
# known hosts), DBA_TEST_PROXMOX_JUMP=root@<a host> (key:
# DBA_TEST_PROXMOX_JUMP_KEY, default ~/.ssh/id_rsa) goes through a host.
#
# MariaDB Cloud's live and deploy tests can take their keys from the user's
# own secret store instead, as `mcp setup` stores them: the key and
# organization of the dba project dba-test-serverless for the serverless
# service (and the live reads), of dba-test-dedicated for the others (see
# MARIADB_CLOUD_TEST_PROJECTS). Only those kinds' variables are filled, never
# DBA_TEST_MARIADB_CLOUD_API_KEY: a dedicated test must not fall back on the
# serverless project's key and organization. They are read here, before the tests' shell
# gets its own secret store, and handed to it in the environment; a kind's
# API key variable already set wins, together with its organization variable.
# A kind filled from the store gets the stored organization or none, whatever
# its organization variable held, and wins over DBA_TEST_MARIADB_CLOUD_API_KEY.

# cSpell:ignore mysqlsh mariadb userhome

import atexit
import argparse
import json
import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path


# The dba projects of the user's MCP keys MariaDB Cloud's tests run with, by
# the kind of service whose DBA_TEST_MARIADB_CLOUD_<KIND>_API_KEY and
# _ORGANIZATION variables each fills; the serverless one also the live reads.
MARIADB_CLOUD_TEST_PROJECTS = {
    "dba-test-serverless": "SERVERLESS",
    "dba-test-dedicated": "DEDICATED",
}


def _read_secret(name: str):
    """A secret of the user's own store, or None without it or outside the shell."""
    try:
        from mysqlsh.globals import shell

        return shell.read_secret(name) or None
    except Exception:  # noqa: BLE001 - not stored, or not run by the shell
        return None


def _stored_test_keys(env: dict) -> None:
    """Fills MariaDB Cloud's test key variables from the user's stored MCP keys.

    A kind whose key variable is already set is left as it is, its
    organization variable too. Never prints a key.
    """
    for project, kind in MARIADB_CLOUD_TEST_PROJECTS.items():
        key_variable = f"DBA_TEST_MARIADB_CLOUD_{kind}_API_KEY"
        if env.get(key_variable):
            continue
        key = _read_secret(f"MCP:DBA_API_KEY:mariadb_cloud:{project}")
        if not key:
            continue
        organization = _read_secret(f"MCP:DBA_ORGANIZATION:mariadb_cloud:{project}")
        organization_variable = f"DBA_TEST_MARIADB_CLOUD_{kind}_ORGANIZATION"
        env[key_variable] = key
        env.pop(organization_variable, None)
        if organization:
            env[organization_variable] = organization
        print(f"{key_variable}: the stored key of project {project}"
              + (f", organization {organization}" if organization else ""))


def _stored_proxmox_key(env: dict) -> None:
    """Fills DBA_TEST_PROXMOX_API_KEY and DBA_TEST_PROXMOX_ENDPOINT (its
    endpoint, JSON) from the user's stored MCP key of the proxmox project
    default, the limited token tests run with, unless they are set. Never
    prints the key."""
    if env.get("DBA_TEST_PROXMOX_API_KEY"):
        return
    key = _read_secret("MCP:DBA_API_KEY:proxmox:default")
    endpoint = _read_secret("MCP:DBA_ENDPOINT:proxmox:default")
    if key and endpoint:
        env["DBA_TEST_PROXMOX_API_KEY"] = key
        env["DBA_TEST_PROXMOX_ENDPOINT"] = endpoint
        print("DBA_TEST_PROXMOX_API_KEY: the stored key of project default")


def _stored_hetzner_key(env: dict) -> None:
    """Fills DBA_TEST_HETZNER_API_KEY from the user's stored MCP key of the
    hetzner project default, unless it is set. Never prints the key."""
    if env.get("DBA_TEST_HETZNER_API_KEY"):
        return
    key = _read_secret("MCP:DBA_API_KEY:hetzner:default")
    if key:
        env["DBA_TEST_HETZNER_API_KEY"] = key
        print("DBA_TEST_HETZNER_API_KEY: the stored key of project default")


def _create_symlink(target: Path, link_name: Path) -> None:
    if link_name.exists() or link_name.is_symlink():
        link_name.unlink()
    if os.name == "nt":
        subprocess.run(f'mklink /J "{link_name}" "{target}"', shell=True, check=True)
    else:
        os.symlink(target, link_name)


def _isolate_secret_store(user_home: Path, shell: str) -> None:
    """Keeps the run's secrets in its own config home, where the shell has
    the plaintext helper (see mcp_plugin/run_tests.py)."""
    helper = Path(shell).resolve().parent / (
        "mariadb-secret-store-plaintext.exe" if os.name == "nt"
        else "mariadb-secret-store-plaintext"
    )
    if not helper.exists():
        print(f"No {helper.name} next to the shell: the run uses the shell's "
              "default secret store.")
        return

    options_path = user_home / "options.json"
    options = {}
    if options_path.exists():
        with open(options_path, encoding="utf-8") as options_file:
            options = json.load(options_file)
    options["credentialStore.helper"] = "plaintext"
    with open(options_path, "w", encoding="utf-8") as options_file:
        json.dump(options, options_file, indent=4)


def _quote(value) -> str:
    """Quote one argument for the platform's command shell.

    The commands run with shell=True: through /bin/sh on POSIX, through
    cmd.exe on Windows, which does not strip POSIX single quotes.
    """
    value = str(value)
    return subprocess.list2cmdline([value]) if os.name == "nt" else shlex.quote(value)


def _install_test_dependencies(shell: str, requirements: Path, target: Path, env: dict) -> int:
    """Installs the test dependencies into a folder of their own.

    The shell ships what its plugins need at run time (mcp, pydantic, ...);
    the tests only add their tools (pytest, pytest-cov, ...). Those are never
    installed into the shell's own site-packages: resolving their
    dependencies there lets pip replace a package the shell bundles, and one
    that no longer matches the rest breaks the shell (pydantic_core swapped
    under pydantic). They go into target instead, which the caller puts on
    PYTHONPATH for the test run.

    pip is held to the versions the shell has, and every package the shell
    already has is removed from target again, so the tests always run
    against the shell's own packages.

    Args:
        shell: The shell command to run pip with.
        requirements: The plugin's requirements.txt.
        target: The folder to install into; it is emptied first.
        env: The environment to run pip in.

    Returns:
        pip's exit code, 0 on success.
    """
    import csv
    import re

    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)

    listed = subprocess.run(
        f"{shell} --pym pip list --format=freeze",
        shell=True, env=env, capture_output=True, text=True, encoding="utf-8",
    )
    if listed.returncode != 0:
        print(listed.stdout + listed.stderr)
        print("Failed to list the packages of the shell's Python.")
        return listed.returncode
    installed = sorted(
        line.strip() for line in listed.stdout.splitlines()
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*==\S+", line.strip())
    )
    constraints = target.parent / f"{target.name}-constraints.txt"
    constraints.write_text("\n".join(installed) + "\n")

    command = (
        f"{shell} --pym pip install --disable-pip-version-check "
        f"--target {_quote(target)} -r {_quote(requirements)} "
        f"-c {_quote(constraints)}"
    )
    print(command)
    completed = subprocess.run(command, shell=True, env=env)
    if completed.returncode != 0:
        print("Failed to install the test dependencies.")
        return completed.returncode

    def key(name: str) -> str:
        return re.sub(r"[-_.]+", "_", name).lower()

    have = {key(line.split("==", 1)[0]): line.split("==", 1)[1] for line in installed}
    for info in sorted(target.glob("*.dist-info")):
        name, _, version = info.name[: -len(".dist-info")].rpartition("-")
        if have.get(key(name)) != version:
            continue
        record = info / "RECORD"
        rows = csv.reader(record.read_text().splitlines()) if record.is_file() else []
        for row in rows:
            path = (target / row[0]).resolve() if row else None
            if path is not None and path.is_relative_to(target.resolve()) and path.is_file():
                path.unlink()
        shutil.rmtree(info, ignore_errors=True)
    # The folders the removed files leave empty, deepest first
    for folder in sorted((p for p in target.rglob("*") if p.is_dir()), reverse=True):
        if folder.name == "__pycache__":
            shutil.rmtree(folder, ignore_errors=True)
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()
    remaining = sorted(info.name for info in target.glob("*.dist-info"))
    print("Test dependencies the shell does not have: " + (", ".join(remaining) or "none"))
    return 0


def _with_pythonpath(env: dict, folder: Path) -> None:
    """Puts folder in front of the PYTHONPATH of env."""
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{folder}{os.pathsep}{existing}" if existing else str(folder)


def _temporary_folder(prefix: str) -> Path:
    """A new folder in the temp directory, removed when the runner ends
    (after the shell log of a failed run is printed), however it ends."""
    folder = Path(tempfile.mkdtemp(prefix=prefix))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    return folder


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "-s", "--shell", type=Path,
        default=os.environ.get(
            "MARIADB_SHELL",
            shutil.which("mariadb-shell.exe") if os.name == "nt" else shutil.which("mariadb-shell"),
        ),
        help="Path to MariaDB Shell binary",
    )
    parser.add_argument(
        "-u", "--userhome", default=os.environ.get("MARIADB_SHELL_USER_CONFIG_HOME"),
        help="Shell user config home to use",
    )
    parser.add_argument("-k", "--only", default=None, help="Only run tests matching this pattern")
    parser.add_argument(
        "--vendors", default=None,
        help="Comma-separated vendor plugins to test, e.g. hetzner; all by default.",
    )
    parser.add_argument(
        "--live", action="store_true", default=False,
        help="Also run the tests against the vendors' real APIs.",
    )
    parser.add_argument(
        "--deploy-free", action="store_true", default=False,
        help="Also run the tests that deploy objects the vendors do not bill, and delete them again.",
    )
    parser.add_argument(
        "--deploy", action="store_true", default=False,
        help="Also run every test that deploys objects at the vendors, billed ones too, "
        "and deletes them again.",
    )
    parser.add_argument(
        "--containers", action="store_true", default=False,
        help="Also run the tests against this machine's container engine, and remove what they create.",
    )
    parser.add_argument(
        "--ssh", action="store_true", default=False,
        help="Also run the node access tests against sshd containers, and remove them again.",
    )
    parser.add_argument(
        "--proxmox", action="store_true", default=False,
        help="Also run the node access tests on a Proxmox VE container they create and delete.",
    )
    parser.add_argument(
        "--go", action="store_true", default=False,
        help="Also run the operator port's differential test against upstream's Go code "
        "(needs Go and a mariadb-operator checkout, see tests/unit/test_cluster_differential.py).",
    )
    args = parser.parse_args()

    assert args.shell, "Could not find the MariaDB Shell binary. Set MARIADB_SHELL or pass --shell."
    shell = str(args.shell)

    plugin_dir = Path(__file__).resolve().parent
    group_dir = plugin_dir.parent
    vendor_dirs = sorted(
        path for path in group_dir.glob("vendor_*") if (path / "init.py").exists()
    )
    if args.vendors is not None:
        wanted = {f"vendor_{name.strip()}" for name in args.vendors.split(",") if name.strip()}
        vendor_dirs = [path for path in vendor_dirs if path.name in wanted]

    # A config home the caller names (--userhome,
    # MARIADB_SHELL_USER_CONFIG_HOME) is kept; the runner's own is removed
    user_home = (
        Path(args.userhome) if args.userhome
        else _temporary_folder("dba_dot_mariadb_shell_") / "dot_mariadb_shell"
    )
    plugins_dir = user_home / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    _isolate_secret_store(user_home, shell)

    # The group is a real folder holding links to the members tested, so that
    # --vendors leaves the others out of the shell, and its package file.
    group_link = plugins_dir / group_dir.name
    if group_link.is_symlink():
        group_link.unlink()
    group_link.mkdir(exist_ok=True)
    shutil.copyfile(group_dir / "__init__.py", group_link / "__init__.py")
    for directory in [plugin_dir, *vendor_dirs]:
        _create_symlink(directory, group_link / directory.name)

    env = os.environ.copy()
    if args.live or args.deploy_free or args.deploy:
        _stored_test_keys(env)
    if args.proxmox:
        _stored_proxmox_key(env)
    if args.deploy:
        _stored_hetzner_key(env)
    env["MARIADB_SHELL_USER_CONFIG_HOME"] = user_home.as_posix()
    env["MARIADB_SHELL_TERM_COLOR_MODE"] = "nocolor"

    # The test tools go into a folder of their own, never into the shell's
    # site-packages: see _install_test_dependencies.
    test_deps = _temporary_folder("test_python_deps_") / "site"
    if _install_test_dependencies(_quote(shell), plugin_dir / "requirements.txt", test_deps, env) != 0:
        return 1
    _with_pythonpath(env, test_deps)

    # The plugins are tested through their symlinks, which is where the shell
    # loads them from - so the modules the tests import are the loaded ones.
    test_dirs = " ".join(
        _quote(group_link / directory.name) for directory in [plugin_dir, *vendor_dirs]
    )
    covered = " ".join(
        f"--cov={_quote(group_link / directory.name)}"
        for directory in [plugin_dir, *vendor_dirs]
    )
    pattern = f"-k {_quote(args.only)}" if args.only else ""
    opt_in = " ".join(
        flag
        for flag, given in (("--live", args.live), ("--deploy-free", args.deploy_free), ("--deploy", args.deploy),
                            ("--containers", args.containers),
                            ("--ssh", args.ssh), ("--proxmox", args.proxmox),
                            ("--go", args.go))
        if given
    )
    command = (
        f"{_quote(shell)} --pym pytest -c {_quote(plugin_dir / 'pytest-coverage.ini')} "
        f"-p dba_plugin.dba_core.tests.fixtures --rootdir={_quote(plugins_dir)} {covered} -vv {test_dirs} {pattern} {opt_in} "
        f"-W ignore::DeprecationWarning"
    )
    print(command)
    return subprocess.run(command, shell=True, env=env, cwd=plugin_dir).returncode


if __name__ == "__main__":
    raise SystemExit(main())
