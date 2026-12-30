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

"""Checks the spelling of the documentation: typos, and American English.

The docstrings of the plugins become the shell's API Reference and the
descriptions of the MCP tools, so they follow the documentation's style guide,
which asks for American English. This runs codespell, with its typo
dictionary and its British-to-American one, on

- every docstring of the plugins' Python files, tests left out, and
- the Markdown files of the repository.

Comments and code are not checked. Neither is text in a code span (`...` or
``...``): it names something, such as a dictionary key or a status value,
that is spelled as the code spells it.

Usage: scripts/check_spelling.py [--codespell PATH] [FILE ...]
With no FILE, every tracked Python and Markdown file is checked. Exits 1 when
a word is flagged.
"""

import argparse
import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Real terms that codespell takes for typos.
IGNORE_WORDS = ["ist", "toi"]  # Galera: incremental state transfer, total order isolation

# Code spans, which name things spelled as the code spells them.
IGNORE_REGEX = r"``[^`\n]*``|`[^`\n]*`"

SKIP_DIRS = ("graphify-out/", ".claude/", "external/", "node_modules/",
             "htmlcov/")


def is_test(path):
    parts = path.split("/")
    return ("tests" in parts or "test" in parts
            or os.path.basename(path).startswith("test_"))


def tracked_files():
    out = subprocess.run(["git", "ls-files", "*.py", "*.md"], cwd=REPO,
                         check=True, capture_output=True, text=True).stdout
    return [f for f in out.splitlines()
            if not any(d in f for d in SKIP_DIRS)]


def docstrings(source):
    """(first line, text) of every docstring of a Python source."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                yield body[0].value.lineno, body[0].value.value


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--codespell", default=shutil.which("codespell"),
                        help="the codespell executable")
    parser.add_argument("files", nargs="*")
    args = parser.parse_args()
    if not args.codespell:
        sys.exit("codespell not found: pip install codespell")

    files = args.files or tracked_files()
    markdown = [f for f in files if f.endswith(".md")]
    python = [f for f in files if f.endswith(".py") and not is_test(f)]

    # Each docstring goes to a file of its own, padded with blank lines so
    # codespell's line numbers are the source's; the report maps it back.
    with tempfile.TemporaryDirectory() as tmp:
        sources = {}
        for path in python:
            with open(os.path.join(REPO, path), encoding="utf-8") as f:
                text = f.read()
            try:
                found = list(docstrings(text))
            except SyntaxError as e:
                sys.exit(f"{path}: {e}")
            if not found:
                continue
            lines = [""] * text.count("\n")
            for lineno, doc in found:
                for i, line in enumerate(doc.split("\n")):
                    if lineno - 1 + i < len(lines):
                        lines[lineno - 1 + i] = line
            out = os.path.join(tmp, f"{len(sources)}.txt")
            with open(out, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            sources[out] = path

        cmd = [args.codespell, "--builtin", "clear,rare,en-GB_to_en-US",
               "--ignore-regex", IGNORE_REGEX]
        if IGNORE_WORDS:
            cmd += ["--ignore-words-list", ",".join(IGNORE_WORDS)]
        result = subprocess.run(
            cmd + list(sources) + [os.path.join(REPO, f) for f in markdown],
            capture_output=True, text=True)
        report = result.stdout + result.stderr
        for tmpfile, path in sources.items():
            report = report.replace(tmpfile, path)
        report = report.replace(REPO + os.sep, "")
    if report.strip():
        print(report.rstrip())
        print("\nUse American English and fix the typos above; see "
              "scripts/check_spelling.py.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
