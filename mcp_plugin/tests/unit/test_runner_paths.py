# Copyright (c) 2026, MariaDB plc.
# SPDX-License-Identifier: GPL-2.0-only

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


@unittest.skipIf(os.name == "nt", "The fake shell uses a POSIX shebang")
class TestRunnerPaths(unittest.TestCase):
    def test_paths_with_spaces(self):
        with tempfile.TemporaryDirectory(prefix="runner paths ") as directory:
            root = Path(directory).resolve()
            plugin = root / "plugin source" / "mcp_plugin"
            plugin.mkdir(parents=True)
            runner = plugin / "run_tests.py"
            shutil.copy(Path(__file__).resolve().parents[2] / "run_tests.py", runner)
            shell = root / "shell binary"
            shell.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "with open(os.environ['RUNNER_CALLS'], 'a') as f:\n"
                "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "if '--py' in sys.argv: print('2.0.0')\n"
            )
            shell.chmod(0o755)
            calls = root / "calls.jsonl"
            env = dict(os.environ, RUNNER_CALLS=str(calls), TMPDIR=str(root))
            subprocess.run(
                [sys.executable, str(runner), "--shell", str(shell),
                 "--userhome", str(root / "user home")],
                env=env, check=True, capture_output=True, text=True,
            )
            arguments = [json.loads(line) for line in calls.read_text().splitlines()]
            self.assertIn(["--pym", "pip", "list", "--format=freeze"], arguments)
            pytest_args = next(args for args in arguments if args[:2] == ["--pym", "pytest"])
            self.assertIn(str(plugin / "pytest-coverage.ini"), pytest_args)
            self.assertIn(f"--cov={plugin}", pytest_args)
            self.assertIn(str(plugin), pytest_args)


if __name__ == "__main__":
    unittest.main()
