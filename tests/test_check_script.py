"""./check on a copy of the script with stub steps."""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

CHECK = Path(__file__).resolve().parent.parent / "check"


class CheckScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="check-script-"))
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copy(CHECK, self.root / "check")
        package = self.root / "lib" / "epicycle"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        self.stub_blocks(0)
        (self.root / "tests").mkdir()
        self.stub("lint", 0)
        self.stub("run-tests", 0)
        self.stub("test-distribution", 0)

    def stub_blocks(self, code: int) -> None:
        (self.root / "lib" / "epicycle" / "check.py").write_text(
            f"import sys\nopen('ran', 'a').write('blocks\\n')\nsys.exit({code})\n"
        )

    def stub(self, name: str, code: int, delay: float = 0) -> None:
        path = self.root / "tests" / name
        path.write_text(
            f"#!/bin/sh\nsleep {delay}\necho {name} ran | tee -a '{self.root}/ran'\nexit {code}\n"
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def run_check(self) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        env = {k: v for k, v in os.environ.items() if k != "TMPDIR"}
        result = subprocess.run(
            [str(self.root / "check")], capture_output=True, text=True, env=env, timeout=60
        )
        ran = (self.root / "ran").read_text().split() if (self.root / "ran").exists() else []
        return result, ran

    def test_a_failing_first_step_still_runs_the_later_steps_and_exits_1(self) -> None:
        self.stub_blocks(1)
        result, ran = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("run-tests", ran)
        self.assertIn("test-distribution", ran)

    def test_a_failing_test_suite_still_reports_the_distribution_tests_result(self) -> None:
        self.stub("run-tests", 1)
        self.stub("test-distribution", 1, delay=1)
        result, _ = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("test-distribution ran", result.stderr)
        self.assertIn("distribution test", result.stderr.splitlines()[-1])

    def test_the_last_line_names_each_failed_step(self) -> None:
        self.stub_blocks(1)
        self.stub("run-tests", 1)
        result, _ = self.run_check()
        last = result.stderr.splitlines()[-1]
        self.assertIn("marked blocks", last)
        self.assertIn("script tests", last)
        self.assertNotIn("distribution", last)

    def test_a_failing_lint_step_is_named_last_and_the_script_tests_still_run(self) -> None:
        self.stub("lint", 1)
        result, ran = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("lint", result.stderr.splitlines()[-1])
        self.assertIn("run-tests", ran)

    def test_all_steps_passing_exits_0(self) -> None:
        result, _ = self.run_check()
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("check failed", result.stderr)

    def test_sigterm_ends_the_run_with_143_and_stops_the_distribution_test_and_removes_its_temp_file(
        self,
    ) -> None:
        for name in ("run-tests", "test-distribution"):
            path = self.root / "tests" / name
            path.write_text(f"#!/bin/sh\necho $$ > '{self.root}/{name}.pid'\nexec sleep 60\n")
        tmp = self.root / "tmp"
        tmp.mkdir()
        proc = subprocess.Popen(
            [str(self.root / "check")],
            env=dict(os.environ, TMPDIR=str(tmp)),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        pids = {}

        def cleanup() -> None:
            proc.kill()
            proc.wait()
            for pid in pids.values():
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

        self.addCleanup(cleanup)
        deadline = time.time() + 30
        while len(pids) < 2 and time.time() < deadline:
            for name in ("run-tests", "test-distribution"):
                try:
                    pids[name] = int((self.root / f"{name}.pid").read_text())
                except (OSError, ValueError):
                    pass
            time.sleep(0.05)
        self.assertEqual(len(pids), 2)
        # bash runs a trap once its foreground step ends: end that step as Ctrl-C does
        proc.send_signal(signal.SIGTERM)
        os.kill(pids["run-tests"], signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=30), 143)
        with self.assertRaises(OSError):
            os.kill(pids["test-distribution"], 0)
        self.assertEqual(list(tmp.glob("epicycle-check.*")), [])


if __name__ == "__main__":
    unittest.main()
