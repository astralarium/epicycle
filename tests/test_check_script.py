"""./check on a copy of the script with stub steps."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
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

    def stub_blocks(self, code: int) -> None:
        (self.root / "lib" / "epicycle" / "check.py").write_text(
            f"import sys\nopen({str(self.root / 'ran')!r}, 'a').write('blocks\\n')\nsys.exit({code})\n"
        )

    def stub(self, name: str, code: int) -> None:
        path = self.root / "tests" / name
        path.write_text(
            f"#!/bin/sh\necho {name} ran | tee -a '{self.root}/ran'\n"
            f"printf '%s\\n' \"$@\" > '{self.root}/{name}.args'\n"
            f"echo \"${{KIT_PACKAGE_TESTS-unset}}\" > '{self.root}/{name}.package'\n"
            f'echo "${{EPICYCLE_CHECK_INDEX-unset}} ${{GIT_INDEX_FILE-unset}}" '
            f"> '{self.root}/{name}.index'\nexit {code}\n"
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def env(self) -> dict[str, str]:
        unset = ("TMPDIR", "EPICYCLE_CHECK_BASE", "EPICYCLE_CHECK_INDEX", "KIT_PACKAGE_TESTS")
        env = {k: v for k, v in os.environ.items() if k not in unset and not k.startswith("GIT_")}
        return dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def run_check(
        self, *args: str, **env: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        (self.root / "ran").unlink(missing_ok=True)
        (self.root / "lint.args").unlink(missing_ok=True)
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
        """A repository whose first commit holds only the committed paths."""
        self.git("init", "-q")
        for path in committed:
            self.write(path)
            self.git("add", path)
        self.git("commit", "-q", "--allow-empty", "-m", "base")

    def stage(self, *paths: str) -> None:
        for path in paths:
            self.write(path, "changed\n")
            self.git("add", path)

    def linted(self) -> list[str]:
        """The arguments the stub lint ran with; none where it did not run."""
        file = self.root / "lint.args"
        return sorted(file.read_text().split("\n")[:-1]) if file.exists() else []

    def test_changed_lints_the_staged_paths_without_a_deletion_and_an_unstaged_change(self) -> None:
        self.repo("gone.md", "edited.md")
        self.git("rm", "-q", "gone.md")
        self.write("edited.md", "changed\n")
        self.stage("a new.md")
        self.run_check("--changed")
        self.assertEqual(self.linted(), ["a new.md"])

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
        self.assertEqual(self.linted(), ["new.md"])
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
        self.assertEqual(self.linted(), [""])

    def test_changed_whose_lint_fails_exits_1_naming_the_lint(self) -> None:
        self.repo()
        self.stage("new.md")
        self.stub("lint", 1)
        result, _ = self.run_check("--changed")
        self.assertEqual(result.returncode, 1)
        self.assertIn("lint", result.stderr.splitlines()[-1])

    def test_changed_given_a_base_reads_the_paths_changed_from_that_commit(self) -> None:
        self.repo()
        self.stage("committed.md")
        self.git("commit", "-q", "-m", "second")
        self.stage("staged.md")
        self.run_check("--changed", "HEAD~1")
        self.assertEqual(self.linted(), ["committed.md", "staged.md"])

    def test_a_failed_step_ends_the_check_and_is_named_last(self) -> None:
        for name, steps in (
            ("script tests", ["blocks", "lint", "run-tests"]),
            ("lint", ["blocks", "lint"]),
            ("marked blocks", ["blocks"]),
        ):
            with self.subTest(name):
                if name == "marked blocks":
                    self.stub_blocks(1)
                else:
                    self.stub(steps[-1], 1)
                result, ran = self.run_check()
                self.assertEqual(result.returncode, 1)
                self.assertEqual([step for step in ran if step != "ran"], steps)
                self.assertIn(name, result.stderr.splitlines()[-1])

    def task_tests(self, *paths: str) -> list[str] | None:
        """The names the stub runner gets for a change to paths, none for the whole suite;
        None where it does not run."""
        self.git("reset", "-q", "--hard", self.base)
        for path in paths:
            self.write(path, "changed\n")
            self.git("add", path)
        (self.root / "run-tests.args").unlink(missing_ok=True)
        result, _ = self.run_check("--task", EPICYCLE_CHECK_BASE=self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.root / "run-tests.args"
        return sorted(args.read_text().split()) if args.exists() else None

    def test_task_runs_the_test_modules_of_the_change_and_all_for_a_shared_file(self) -> None:
        self.repo(
            ".github/release.py",
            ".github/workflows/release.yml",
            "README.md",
            "lib/epicycle/one.py",
            "lib/epicycle/untested.py",
            "tests/fixtures/file",
            "tests/hoststub.py",
            "tests/test_epicycle.py",
            "tests/test_one.py",
            "tests/test_release.py",
            "tests/test_two.py",
        )
        self.git("add", ".github", "check", "lib", "tests")
        self.git("commit", "-q", "-m", "steps")
        self.base = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=self.root,
            env=self.env(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        for paths, tests in (
            (("lib/epicycle/one.py", "tests/test_two.py"), ["test_one", "test_two"]),
            (("tests/test_new.py",), ["test_new"]),
            ((".github/release.py",), ["test_release"]),
            ((".github/workflows/release.yml",), ["test_release"]),
            (("README.md", "lib/epicycle/untested.py"), None),
            (("tests/test_one.py", "tests/test_epicycle.py"), []),
            (("tests/fixtures/file",), []),
            (("tests/hoststub.py",), []),
        ):
            with self.subTest(paths):
                self.assertEqual(self.task_tests(*paths), tests)
        (self.root / "run-tests.args").unlink()
        # The stub runner stays runnable with a line more.
        with open(self.root / "tests" / "run-tests", "a") as runner:
            runner.write("# changed\n")
        self.run_check("--task", EPICYCLE_CHECK_BASE=self.base)
        self.assertEqual((self.root / "run-tests.args").read_text(), "\n")

    def test_task_without_a_base_runs_the_whole_suite(self) -> None:
        result, ran = self.run_check("--task")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("run-tests", ran)
        self.assertEqual((self.root / "run-tests.args").read_text(), "\n")

    def test_all_steps_passing_exits_0(self) -> None:
        result, _ = self.run_check()
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("check failed", result.stderr)

    def test_h_prints_the_usage_and_runs_no_step(self) -> None:
        result, ran = self.run_check("-h")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ran, [])
        self.assertIn("./check [-h | --full | --task | --changed [<base>]]", result.stdout)
        self.assertNotIn("set -euo pipefail", result.stdout)

    def test_full_alone_sets_kit_package_tests_for_the_script_tests(self) -> None:
        for args, value in (((), "unset\n"), (("--full",), "1\n")):
            with self.subTest(args=args):
                result, _ = self.run_check(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.root / "run-tests.package").read_text(), value)


if __name__ == "__main__":
    unittest.main()
