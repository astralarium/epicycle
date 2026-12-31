"""tests/kit.py: how it loads."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest

from kit import ROOT


class LoadTest(unittest.TestCase):
    def test_a_module_started_without_the_runner_ends_with_one_line_that_names_it(self) -> None:
        env = {name: value for name, value in os.environ.items() if name != "KIT_TEST_RUN"}
        run = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "test_body"],
            cwd=ROOT / "tests",
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual((run.returncode, len(run.stderr.splitlines())), (1, 1), run.stderr)
        self.assertIn("tests/run-tests", run.stderr)
