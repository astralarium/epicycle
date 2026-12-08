"""tests/run-tests on fixture suites from tests/fixtures/run-tests/, each copied beside a copy of the
runner in a temporary directory."""

import os
import shutil
import subprocess
import tempfile
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNNER = ROOT / "tests" / "run-tests"
FIXTURES = ROOT / "tests" / "fixtures" / "run-tests"

ENV = {k: v for k, v in os.environ.items() if not k.startswith("KIT_")}

PLAIN = [f"test_big.Plain.test_{n:02}" for n in range(10)]
WITH_CLASS_SETUP = [f"test_big.WithClassSetup.test_{n:02}" for n in range(10)]
SMALL = ["test_small.Small.test_leaves_a_file", "test_small.Small.test_logs"]


class RunTestsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-run-tests.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.suite = self.dir / "suite"
        self.suite.mkdir()
        shutil.copy2(RUNNER, self.suite / "run-tests")
        self.tmp = self.dir / "tmp"
        self.tmp.mkdir()
        self.log = self.dir / "log"
        self.log.touch()

    def run_tests(self, fixture, *args, jobs="4"):
        for path in (FIXTURES / fixture).iterdir():
            shutil.copy2(path, self.suite / path.name)
        env = dict(ENV, KIT_TEST_JOBS=jobs, TMPDIR=str(self.tmp), RUN_TESTS_LOG=str(self.log))
        return subprocess.run([str(self.suite / "run-tests"), *args], cwd=self.dir, env=env,
                              capture_output=True, text=True)

    def logged(self):
        return [line.split(" ", 1) for line in self.log.read_text().splitlines()]

    def test_run_tests_runs_every_discovered_test_once(self):
        result = self.run_tests("passing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ran = Counter(label for _, label in self.logged() if not label.startswith("setup "))
        self.assertEqual(ran, Counter(PLAIN + WITH_CLASS_SETUP + SMALL))
        self.assertEqual(result.stdout.splitlines()[-1].split(" in ")[0], "ran 22 tests")

    def test_run_tests_prints_one_line_per_module_and_exits_0_when_every_test_passes(self):
        result = self.run_tests("passing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 3, result.stdout)
        self.assertEqual(sorted(line.split()[:3] for line in lines[:2]),
                         [["ok", "test_big", "20"], ["ok", "test_small", "2"]])
        self.assertRegex(lines[-1], r"^ran 22 tests in \d+\.\d s: OK$")

    def test_run_tests_prints_a_failing_jobs_output_and_its_rerun_command_and_exits_1(self):
        result = self.run_tests("failing")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"(?m)^FAIL  test_failing +2 tests")
        self.assertIn("AssertionError: the failing fixture's message", result.stdout)
        rerun = [line for line in result.stdout.splitlines() if line.startswith("rerun: ")]
        self.assertEqual(rerun, [f"rerun: (cd {self.suite} && python3 -B -m unittest "
                                 "test_failing.Failing.test_fails test_failing.Failing.test_passes)"])
        self.assertRegex(result.stdout.splitlines()[-1], r"^ran 2 tests in .*: FAILED$")

    def test_run_tests_fails_a_module_that_cannot_be_imported(self):
        result = self.run_tests("broken")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"(?m)^FAIL  test_broken ")
        self.assertIn("a_module_that_is_missing", result.stdout)
        self.assertIn("python3 -B -m unittest test_broken)", result.stdout)

    def test_run_tests_fails_a_job_that_exits_before_its_tests_ran(self):
        result = self.run_tests("exits")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"(?m)^FAIL  test_exits ")
        self.assertIn("run-tests: the job ran 0 of 1 tests\nrerun: ", result.stdout)
        self.assertIn("run-tests: ran 0 tests of 1 discovered", result.stdout)
        self.assertRegex(result.stdout.splitlines()[-1], r"^ran 0 tests in .*: FAILED$")

    def test_run_tests_splits_a_class_above_the_job_size_into_jobs_that_each_run_the_modules_setup(self):
        result = self.run_tests("passing", "test_big.Plain")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        processes = {}
        for pid, label in self.logged():
            processes.setdefault(pid, []).append(label)
        self.assertEqual(sorted(len(labels) for labels in processes.values()), [3, 9])
        for labels in processes.values():
            self.assertEqual(labels[0], "setup test_big")
        self.assertEqual(sorted(label for labels in processes.values() for label in labels[1:]), PLAIN)

    def test_run_tests_keeps_a_class_with_a_class_setup_in_one_job(self):
        result = self.run_tests("passing", "test_big.WithClassSetup")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        logged = self.logged()
        self.assertEqual({pid for pid, _ in logged}, {logged[0][0]})
        self.assertEqual([label for _, label in logged],
                         ["setup test_big", "setup WithClassSetup", *WITH_CLASS_SETUP])

    def test_run_tests_given_a_module_name_runs_that_module_alone(self):
        result = self.run_tests("passing", "test_small")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sorted(label for _, label in self.logged()), SMALL)
        self.assertEqual(result.stdout.splitlines()[0].split()[:3], ["ok", "test_small", "2"])
        unknown = self.run_tests("passing", "test_missing")
        self.assertEqual(unknown.returncode, 1)
        self.assertIn("run-tests: no tests named test_missing", unknown.stderr)

    def test_run_tests_refuses_a_kit_test_jobs_that_is_no_positive_number(self):
        for jobs in ("0", "-2", "many", "1.5", "\u00b2"):
            with self.subTest(jobs=jobs):
                result = self.run_tests("passing", jobs=jobs)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"run-tests: KIT_TEST_JOBS is '{jobs}'; it takes a positive number", result.stderr)
                self.assertEqual(self.log.read_text(), "")

    def test_run_tests_leaves_its_temporary_root_empty_of_files(self):
        result = self.run_tests("passing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(self.tmp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
