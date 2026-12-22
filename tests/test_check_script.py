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
            f"import sys\nopen({str(self.root / 'ran')!r}, 'a').write('blocks\\n')\nsys.exit({code})\n"
        )

    def stub(self, name: str, code: int, delay: float = 0) -> None:
        path = self.root / "tests" / name
        path.write_text(
            f"#!/bin/sh\nsleep {delay}\necho {name} ran | tee -a '{self.root}/ran'\n"
            f"printf '%s\\n' \"$@\" > '{self.root}/{name}.args'\n"
            f"echo \"$KIT_TEST_JOBS\" > '{self.root}/{name}.jobs'\n"
            f'echo "${{EPICYCLE_CHECK_INDEX-unset}} ${{GIT_INDEX_FILE-unset}}" '
            f"> '{self.root}/{name}.index'\nexit {code}\n"
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def env(self) -> dict[str, str]:
        unset = ("TMPDIR", "KIT_TEST_JOBS", "EPICYCLE_CHECK_INDEX")
        env = {k: v for k, v in os.environ.items() if k not in unset and not k.startswith("GIT_")}
        return dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def run_check(
        self, *args: str, **env: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        (self.root / "ran").unlink(missing_ok=True)
        for name in ("lint", "run-tests"):
            (self.root / f"{name}.args").unlink(missing_ok=True)
        result = subprocess.run(
            [str(self.root / "check"), *args],
            capture_output=True,
            text=True,
            env=dict(self.env(), **env),
            timeout=60,
        )
        ran = (self.root / "ran").read_text().split() if (self.root / "ran").exists() else []
        return result, ran

    def git(self, *args: str, **env: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
            cwd=self.root,
            env=dict(self.env(), **env),
            capture_output=True,
            check=True,
        )

    def write(self, path: str, text: str = "x\n") -> None:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def repo(self, *committed: str) -> None:
        """A repository whose first commit holds the committed paths alone."""
        self.git("init", "-q")
        for path in committed:
            self.write(path)
            self.git("add", path)
        self.git("commit", "-q", "--allow-empty", "-m", "base")

    def stage(self, *paths: str) -> None:
        for path in paths:
            self.write(path, "changed\n")
            self.git("add", path)

    def passed(self, name: str) -> list[str]:
        """The arguments the stub step ran with; none where it did not run."""
        file = self.root / f"{name}.args"
        return sorted(file.read_text().split("\n")[:-1]) if file.exists() else []

    def test_changed_lints_each_staged_path_and_runs_the_tables_test_modules(self) -> None:
        self.repo()
        self.write("tests/test_body.py")
        cases = (
            ("lib/epicycle/body.py", ["test_body"]),
            ("lib/epicycle/listing.py", ["test_worktree"]),
            ("tests/test_guard.py", ["test_guard"]),
            ("bin/check-commit-message", ["test_commit_message"]),
            ("docs/a guide.md", []),
        )
        for path, modules in cases:
            with self.subTest(path=path):
                self.stage(path)
                result, _ = self.run_check("--changed")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.passed("lint"), [path])
                self.assertEqual(self.passed("run-tests"), modules)
                if modules:
                    self.assertEqual((self.root / "run-tests.jobs").read_text(), "4\n")
                else:
                    self.assertIn(f"no test for {path}", result.stdout)
                self.git("rm", "-q", "-f", "--cached", path)

    def test_changed_leaves_out_a_staged_deletion_and_an_unstaged_change(self) -> None:
        self.repo("gone.md", "edited.md")
        self.git("rm", "-q", "gone.md")
        self.write("edited.md", "changed\n")
        self.stage("new.md")
        self.run_check("--changed")
        self.assertEqual(self.passed("lint"), ["new.md"])

    def test_changed_beside_unstaged_changes_names_those_files_and_passes(self) -> None:
        self.repo("edited later.md", "kept.md")
        self.write("edited later.md", "changed\n")
        self.stage("new.md")
        self.write("new.md", "changed again\n")
        result, _ = self.run_check("--changed")
        self.assertEqual(result.returncode, 0, result.stderr)
        [line] = [line for line in result.stdout.splitlines() if "edited later.md" in line]
        self.assertIn("new.md", line)
        self.assertNotIn("kept.md", line)

    def test_changed_given_an_index_reads_what_is_staged_there(self) -> None:
        self.repo("edited.md")
        index = str(self.root / "commit.index")
        shutil.copy(self.root / ".git" / "index", index)
        self.write("edited.md", "changed\n")
        self.git("add", "edited.md")
        self.write("new.md")
        self.git("add", "new.md", GIT_INDEX_FILE=index)
        result, _ = self.run_check("--changed", EPICYCLE_CHECK_INDEX=index)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.passed("lint"), ["new.md"])
        self.assertIn("edited.md", result.stdout)
        self.assertEqual((self.root / "lint.index").read_text(), "unset unset\n")
        self.git("read-tree", "HEAD", GIT_INDEX_FILE=index)
        result, ran = self.run_check("--changed", EPICYCLE_CHECK_INDEX=index)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ran, ["blocks"])

    def test_changed_with_nothing_staged_passes_only_on_a_clean_worktree(self) -> None:
        self.repo("edited.md")
        result, ran = self.run_check("--changed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ran, ["blocks"])
        self.write("edited.md", "changed\n")
        result, ran = self.run_check("--changed")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(ran, [])
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn("stage the files by path", result.stderr)

    def test_changed_with_deletions_alone_lints_the_whole_kit(self) -> None:
        self.repo("gone.md")
        self.git("rm", "-q", "gone.md")
        result, ran = self.run_check("--changed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("lint", ran)
        self.assertEqual(self.passed("lint"), [""])
        self.assertEqual(self.passed("run-tests"), [])

    def test_changed_whose_lint_fails_still_runs_the_tests_and_names_the_lint(self) -> None:
        self.repo()
        self.stage("tests/test_guard.py")
        self.stub("lint", 1)
        result, _ = self.run_check("--changed")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.passed("run-tests"), ["test_guard"])
        self.assertIn("lint", result.stderr.splitlines()[-1])

    def test_changed_given_a_base_reads_the_paths_changed_from_that_commit(self) -> None:
        self.repo()
        self.stage("committed.md")
        self.git("commit", "-q", "-m", "second")
        self.stage("staged.md")
        self.run_check("--changed", "HEAD~1")
        self.assertEqual(self.passed("lint"), ["committed.md", "staged.md"])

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
