"""tests/run-tests on fixture suites from tests/fixtures/run-tests/."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
RUNNER = ROOT / "tests" / "run-tests"
FIXTURES = ROOT / "tests" / "fixtures" / "run-tests"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import lock  # noqa: E402

ENV = {
    k: v
    for k, v in os.environ.items()
    if not k.startswith("KIT_") and k not in ("FORCE_COLOR", "PYTHON_COLORS")
}

PLAIN = [f"test_big.Plain.test_{n:02}" for n in range(10)]
WITH_CLASS_SETUP = [f"test_big.WithClassSetup.test_{n:02}" for n in range(10)]
SMALL = ["test_small.Small.test_leaves_a_file", "test_small.Small.test_logs"]

# Two classes, two jobs: each logs its process id and its environment's cache variables.
CACHE_SUITE = f"""import json
import os
import unittest


def log():
    with open(os.environ["RUN_TESTS_LOG"], "a") as out:
        out.write(f"{{os.getpid()}} " + json.dumps({{name: os.environ.get(name) for name in
                                                   ("XDG_CACHE_HOME", "EPICYCLE_CACHE", "{lock.MARKER}")}}) + "\\n")


class One(unittest.TestCase):
    def test_logs(self):
        log()


class Two(unittest.TestCase):
    def test_logs(self):
        log()
"""

# Passes when neither gh nor a variable gives a token, outside an agent session,
# the index is out of reach, and git reads a config that parses.
LOGIN_SUITE = """import os
import subprocess
import unittest


class Login(unittest.TestCase):
    def test_finds_no_login(self):
        self.assertIsNone(os.environ.get("GH_TOKEN"))
        self.assertIsNone(os.environ.get("GH_REPO"))
        self.assertIsNone(os.environ.get("EPICYCLE_AGENT"))
        self.assertIsNone(os.environ.get("EPICYCLE_INSTALLED"))
        self.assertRegex(os.environ["EPICYCLE_INDEX"], "^file://.*/no-index$")
        self.assertNotEqual(subprocess.run(["gh", "auth", "token"], capture_output=True).returncode, 0)
        subprocess.run(["git", "config", "--list"], capture_output=True, check=True)
"""

# Logs its import.
IMPORT_SUITE = """import os
import unittest

with open(os.environ["RUN_TESTS_LOG"], "a") as out:
    out.write("0 imported\\n")


class Imported(unittest.TestCase):
    def test_passes(self):
        pass
"""

# Passes when one of the process's descriptors is open on the file named by RUN_TESTS_TURN.
TURN_SUITE = """import os
import unittest


class Turn(unittest.TestCase):
    def test_holds_the_turn_descriptor(self):
        target = os.stat(os.environ["RUN_TESTS_TURN"])
        held = []
        for name in os.listdir("/dev/fd" if os.path.isdir("/dev/fd") else "/proc/self/fd"):
            try:
                seen = os.fstat(int(name))
            except OSError:
                continue
            held.append((seen.st_dev, seen.st_ino) == (target.st_dev, target.st_ino))
        self.assertIn(True, held)
"""


# Starts the epc beside the suite.
# Logs that start's import trace and whether json, which the suite imports, has bytecode.
EPC_SUITE = """import json
import os
import subprocess
import sys
import unittest


class Epc(unittest.TestCase):
    def test_starts_epc(self):
        run = subprocess.run(
            [sys.executable, os.path.join(os.pardir, "bin", "epc"), "-h"],
            env=dict(os.environ, PYTHONVERBOSE="1"),
            capture_output=True,
            text=True,
            check=True,
        )
        with open(os.environ["RUN_TESTS_LOG"], "a") as out:
            json.dump([run.stderr, os.path.exists(json.__spec__.cached)], out)
"""


SLOW_SUITE = """import time
import unittest


class Slow(unittest.TestCase):
    def test_sleeps_a_while(self):
        time.sleep(0.06)

    def test_sleeps_a_little_longer(self):
        time.sleep(0.25)

    def test_sleeps_longest(self):
        time.sleep(0.6)

    def test_returns_at_once(self):
        pass
"""


def load(runner: Path) -> ModuleType:
    loader = importlib.machinery.SourceFileLoader("run_tests_module", str(runner))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class RunTestsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-run-tests.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.suite = self.dir / "suite"
        self.suite.mkdir()
        shutil.copy2(RUNNER, self.suite / "run-tests")
        (self.dir / "lib").symlink_to(ROOT / "lib")
        self.tmp = self.dir / "tmp"
        self.tmp.mkdir()
        self.log = self.dir / "log"
        self.log.touch()

    def command(
        self, fixture: str | None, *args: str, jobs: str = "4"
    ) -> tuple[list[str], dict[str, str]]:
        """Returns (the runner's command, its environment)."""
        for path in (FIXTURES / fixture).iterdir() if fixture else ():
            shutil.copy2(path, self.suite / path.name)
        env = dict(ENV, KIT_TEST_JOBS=jobs, TMPDIR=str(self.tmp), RUN_TESTS_LOG=str(self.log))
        return [sys.executable, str(self.suite / "run-tests"), *args], env

    def run_tests(
        self, fixture: str | None, *args: str, jobs: str = "4"
    ) -> subprocess.CompletedProcess[str]:
        command, env = self.command(fixture, *args, jobs=jobs)
        return subprocess.run(command, cwd=self.dir, env=env, capture_output=True, text=True)

    def logged(self) -> list[list[str]]:
        return [line.split(" ", 1) for line in self.log.read_text().splitlines()]

    def test_run_tests_runs_every_discovered_test_once(self) -> None:
        result = self.run_tests("passing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ran = Counter(label for _, label in self.logged() if not label.startswith("setup "))
        self.assertEqual(ran, Counter(PLAIN + WITH_CLASS_SETUP + SMALL))
        self.assertEqual(
            result.stdout.splitlines()[-1].split(" in ")[0], "ran 22 tests, 0 skipped,"
        )

    def test_run_tests_prints_one_line_per_module_and_exits_0_when_every_test_passes(self) -> None:
        result = self.run_tests("passing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 3, result.stdout)
        self.assertEqual(
            sorted(line.split()[:3] for line in lines[:2]),
            [["ok", "test_big", "20"], ["ok", "test_small", "2"]],
        )
        for line in lines[:2]:
            self.assertRegex(line, r" tests +0 skipped +\d+\.\d job s$")
        self.assertRegex(lines[-1], r"^ran 22 tests, 0 skipped, in \d+\.\d s: OK$")

    def test_run_tests_prints_a_failing_jobs_output_and_its_rerun_command_and_exits_1(self) -> None:
        result = self.run_tests("failing")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"(?m)^FAIL  test_failing +2 tests")
        self.assertIn("AssertionError: the failing fixture's message", result.stdout)
        rerun = [line for line in result.stdout.splitlines() if line.startswith("rerun: ")]
        self.assertEqual(
            rerun,
            [
                f"rerun: {shlex.quote(str(self.suite / 'run-tests'))} "
                "test_failing.Failing.test_fails test_failing.Failing.test_passes"
            ],
        )
        self.assertRegex(result.stdout.splitlines()[-1], r"^ran 2 tests, 0 skipped, in .*: FAILED$")

    def test_run_tests_fails_a_module_that_cannot_be_imported(self) -> None:
        result = self.run_tests("broken")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"(?m)^FAIL  test_broken ")
        self.assertIn("a_module_that_is_missing", result.stdout)
        self.assertIn(
            f"rerun: {shlex.quote(str(self.suite / 'run-tests'))} test_broken\n", result.stdout
        )

    def test_run_tests_fails_a_job_that_exits_before_its_tests_ran(self) -> None:
        result = self.run_tests("exits")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"(?m)^FAIL  test_exits ")
        self.assertIn("run-tests: the job ran 0 of 1 tests\nrerun: ", result.stdout)
        self.assertIn("run-tests: ran 0 tests of 1 discovered", result.stdout)
        self.assertRegex(result.stdout.splitlines()[-1], r"^ran 0 tests, 0 skipped, in .*: FAILED$")

    def test_a_job_past_its_limit_fails_and_names_the_line_its_test_stood_on(self) -> None:
        _, env = self.command("hangup")
        module = load(self.suite / "run-tests")
        job = module.Job("test_waits", ["test_waits.Waits.test_waits"], limit=3)
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            passed = module.run([("test_waits", [job])], 1, dict(env, XDG_CACHE_HOME=str(self.tmp)))
        self.assertFalse(passed)
        lines = (self.suite / "test_waits.py").read_text().splitlines()
        line = next(n for n, text in enumerate(lines, 1) if "time.sleep(60)" in text)
        self.assertRegex(printed.getvalue(), rf'test_waits\.py", line {line} in test_waits')
        self.assertIn("rerun: ", printed.getvalue())

    def test_run_tests_splits_a_class_above_the_job_size_into_jobs_that_each_run_the_modules_setup(
        self,
    ) -> None:
        result = self.run_tests("passing", "test_big.Plain")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        processes = {}
        for pid, label in self.logged():
            processes.setdefault(pid, []).append(label)
        self.assertEqual(sorted(len(labels) for labels in processes.values()), [3, 9])
        for labels in processes.values():
            self.assertEqual(labels[0], "setup test_big")
        self.assertEqual(
            sorted(label for labels in processes.values() for label in labels[1:]), PLAIN
        )

    def test_run_tests_keeps_a_class_with_a_class_setup_in_one_job(self) -> None:
        result = self.run_tests("passing", "test_big.WithClassSetup")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        logged = self.logged()
        self.assertEqual({pid for pid, _ in logged}, {logged[0][0]})
        self.assertEqual(
            [label for _, label in logged],
            ["setup test_big", "setup WithClassSetup", *WITH_CLASS_SETUP],
        )

    def test_run_tests_given_a_module_name_loads_and_runs_that_module_alone(self) -> None:
        (self.suite / "test_other.py").write_text(IMPORT_SUITE)
        result = self.run_tests("passing", "test_small")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sorted(label for _, label in self.logged()), SMALL)
        self.assertEqual(result.stdout.splitlines()[0].split()[:3], ["ok", "test_small", "2"])

    def test_run_tests_given_a_test_id_runs_that_test_alone(self) -> None:
        result = self.run_tests("passing", "test_small.Small.test_logs")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([label for _, label in self.logged()], ["test_small.Small.test_logs"])

    def test_run_tests_refuses_an_unknown_name_with_the_nearest_names(self) -> None:
        for name, nearest in (
            ("test_smal", "test_small"),
            ("test_small.Smal", "test_small.Small"),
            ("test_small.Small.test_log", "test_small.Small.test_logs"),
        ):
            with self.subTest(name):
                unknown = self.run_tests("passing", name)
                self.assertEqual(unknown.returncode, 1)
                [line] = unknown.stderr.splitlines()
                self.assertRegex(line, rf"{re.escape(name)}; .*{re.escape(nearest)}\b")

    def test_run_tests_asked_for_help_prints_its_usage_and_runs_nothing(self) -> None:
        for option in ("-h", "--help"):
            with self.subTest(option):
                result = self.run_tests("passing", option)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("module.Class.test", result.stdout)
                self.assertEqual(self.log.read_text(), "")

    def test_run_tests_refuses_a_kit_test_jobs_that_is_no_positive_number(self) -> None:
        for jobs in ("0", "-2", "many", "1.5", "\u00b2"):
            with self.subTest(jobs=jobs):
                result = self.run_tests("passing", jobs=jobs)
                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    f"run-tests: KIT_TEST_JOBS is '{jobs}'; it takes a positive number",
                    result.stderr,
                )
                self.assertEqual(self.log.read_text(), "")

    def test_run_tests_reports_the_skipped_tests_of_each_module_and_of_the_run(self) -> None:
        result = self.run_tests("skipping")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(
            sorted(line.split()[:5] for line in lines[:2]),
            [
                ["ok", "test_one_skip", "2", "tests", "1"],
                ["ok", "test_two_skips", "3", "tests", "2"],
            ],
        )
        self.assertRegex(lines[-1], r"^ran 5 tests, 3 skipped, in .*: OK$")

    def test_run_tests_gives_each_job_a_cache_folder_of_its_own_under_its_temporary_root_and_neither_epicycle_cache_nor_the_launchers_marker(
        self,
    ) -> None:
        (self.suite / "test_cache.py").write_text(CACHE_SUITE)
        caller = self.dir / "caller"
        command, env = self.command(None)
        env.update(
            XDG_CACHE_HOME=str(caller / "xdg"),
            EPICYCLE_CACHE=str(caller / "epicycle"),
            **{lock.MARKER: f"1:{caller / 'epicycle' / 'lock' / 'check'}"},
        )
        result = subprocess.run(command, cwd=self.dir, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        logged = [json.loads(variables) for _, variables in self.logged()]
        self.assertEqual(len(logged), 2)
        self.assertEqual(
            [(entry["EPICYCLE_CACHE"], entry[lock.MARKER]) for entry in logged], [(None, None)] * 2
        )
        caches = [Path(entry["XDG_CACHE_HOME"]) for entry in logged]
        self.assertNotEqual(caches[0], caches[1])
        for cache in caches:
            root = cache.parent.parent
            self.assertEqual((root.parent, cache.parent.name), (self.tmp, "cache"))
            self.assertTrue(root.name.startswith("epc-tests."), cache)

    def test_a_test_finds_no_login_no_git_config_no_agent_session_no_installed_release_and_no_index_of_the_machine(
        self,
    ) -> None:
        (self.suite / "test_login.py").write_text(LOGIN_SUITE)
        tools = self.dir / "tools"
        tools.mkdir()
        (tools / "gh").write_text("#!/bin/sh\necho token\n")
        (tools / "gh").chmod(0o755)
        (self.dir / ".gitconfig").write_text("[broken\n")
        command, env = self.command(None)
        for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
            env.pop(name, None)
        env.update(
            HOME=str(self.dir),
            GH_REPO="owner/repo",
            GH_TOKEN="token",
            EPICYCLE_AGENT="1",
            EPICYCLE_INSTALLED="v0.1.0",
            EPICYCLE_INDEX="https://index.invalid/",
            PATH=f"{tools}{os.pathsep}{env['PATH']}",
        )
        result = subprocess.run(command, cwd=self.dir, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_the_suites_jobs_hold_the_turns_descriptor_when_the_suite_runs_inside_a_take(
        self,
    ) -> None:
        (self.suite / "test_turn.py").write_text(TURN_SUITE)
        cache = self.dir / "cache"
        command, env = self.command(None)
        env.update(EPICYCLE_CACHE=str(cache), RUN_TESTS_TURN=str(cache / "lock" / "check"))
        env.pop(lock.MARKER, None)
        result = subprocess.run(
            [str(ROOT / "tests" / "bin" / "epc"), "lock", "--", *command],
            cwd=self.dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ran 1 tests", result.stdout)

    def test_run_tests_stops_every_job_on_a_hangup_where_its_own_caller_ignores_hangups(
        self,
    ) -> None:
        command, env = self.command("hangup")
        ignored = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGHUP, ignored)
        runner = subprocess.Popen(
            command,
            cwd=self.dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
        )
        self.addCleanup(runner.kill)
        deadline = time.monotonic() + 60
        while not self.log.read_text() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.log.read_text(), "the job never started")
        job = int(self.logged()[0][0])
        runner.send_signal(signal.SIGHUP)
        stdout, stderr = runner.communicate(timeout=60)
        self.assertEqual(runner.returncode, 130, stdout + stderr)
        self.assertIn("run-tests: interrupted", stderr)
        with self.assertRaises(ProcessLookupError):
            os.kill(job, 0)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def slowest(self, result: subprocess.CompletedProcess[str]) -> list[tuple[float, str]]:
        """Returns the (seconds, module) of each line the run printed for --durations."""
        return [
            (float(m.group(1)), m.group(2))
            for m in (
                re.match(r" *(\d+\.\d+) s  (\w+)  ", line) for line in result.stdout.splitlines()
            )
            if m
        ]

    @unittest.skipIf(sys.version_info < (3, 12), "unittest --durations needs Python 3.12")
    def test_run_tests_durations_prints_the_slowest_tests_with_their_seconds_and_modules(
        self,
    ) -> None:
        (self.suite / "test_slow.py").write_text(SLOW_SUITE)
        result = self.run_tests(None, "--durations", "3")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        shown = self.slowest(result)
        self.assertEqual(len(shown), 3, result.stdout)
        self.assertEqual(shown, sorted(shown, reverse=True))
        self.assertEqual({module for _, module in shown}, {"test_slow"})
        self.assertIn("test_slow.Slow.test_sleeps_longest", lines[1])
        self.assertRegex(lines[-1], r"^ran 4 tests, 0 skipped, in .*: OK$")
        self.assertEqual(len(lines), 5, result.stdout)

    @unittest.skipIf(sys.version_info < (3, 12), "unittest --durations needs Python 3.12")
    def test_run_tests_durations_0_prints_every_slow_test(self) -> None:
        (self.suite / "test_slow.py").write_text(SLOW_SUITE)
        result = self.run_tests(None, "--durations", "0", "test_slow")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        shown = {
            name: float(seconds)
            for seconds, name in re.findall(
                r"(?m)^ *(\d+\.\d+) s  test_slow  test_slow\.Slow\.(\w+)$", result.stdout
            )
        }
        for name in ("test_sleeps_a_while", "test_sleeps_a_little_longer", "test_sleeps_longest"):
            self.assertGreaterEqual(shown.get(name, 0), 0.05, result.stdout)

    def test_run_tests_without_durations_prints_no_tests_seconds(self) -> None:
        result = self.run_tests("passing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.slowest(result), [])
        self.assertNotIn("Slowest", result.stdout)

    def test_the_durations_version_check_refuses_python_3_11_in_one_line_naming_3_12_and_passes_3_12(
        self,
    ) -> None:
        module = load(RUNNER)
        refusal = module.durations_refusal((3, 11, 9))
        self.assertEqual(len(refusal.splitlines()), 1)
        self.assertIn("3.12", refusal)
        self.assertIsNone(module.durations_refusal((3, 12, 0)))

    def test_run_tests_durations_given_no_number_prints_its_usage_and_exits_2(self) -> None:
        for args in (("--durations",), ("--durations", "many"), ("--durations", "test_small")):
            with self.subTest(args=args):
                result = self.run_tests("passing", *args)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertRegex(result.stderr, r"^usage: tests/run-tests \[--durations <n>\]")
                self.assertEqual(self.log.read_text(), "")

    def test_run_tests_refuses_a_run_that_discovers_no_tests(self) -> None:
        result = self.run_tests("empty")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "run-tests: no tests discovered\n")
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_an_epc_that_a_test_starts_reads_the_runs_bytecode_and_the_checkout_gets_none(
        self,
    ) -> None:
        (self.dir / "lib").unlink()
        for name in ("bin", "lib"):
            ignore = shutil.ignore_patterns("__pycache__")
            shutil.copytree(ROOT / name, self.dir / name, ignore=ignore)
        # The run goes on past a module that does not compile.
        (self.dir / "lib" / "epicycle" / "unparsable.py").write_text("def (\n")
        (self.suite / "test_epc.py").write_text(EPC_SUITE)
        result = self.run_tests(None)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        trace, imported = json.loads(self.log.read_text())
        self.assertRegex(trace, rf"code object from '?{re.escape(str(self.tmp))}/.*/cli\.")
        self.assertTrue(imported)
        self.assertEqual(list(self.dir.rglob("__pycache__")), [])

    def test_run_tests_leaves_its_temporary_root_empty_of_files(self) -> None:
        result = self.run_tests("passing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(self.tmp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
