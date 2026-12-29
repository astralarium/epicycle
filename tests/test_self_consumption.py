"""The kit consuming its own working tree: a throwaway repository, workspace and release."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_epicycle import ENV
from test_epicycle import ROOT
from test_epicycle import commit
from test_epicycle import git
from test_epicycle import guard_input
from test_epicycle import run
from test_epicycle import workspace
from test_epicycle import write_harness

sys.path.insert(0, str(ROOT / "lib"))

LAUNCHER = f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); from epicycle import launch; sys.exit(launch())"


def kit_files() -> list[str]:
    """Leaves out files the root .gitignore ignores (`.claude/settings.local.json`)."""
    listed = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", cwd=ROOT)
    return sorted(
        {p for p in listed.split("\0") if p and ((ROOT / p).exists() or (ROOT / p).is_symlink())}
    )


def copy_kit(target: Path) -> None:
    for rel in kit_files():
        source, path = ROOT / rel, target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            os.symlink(os.readlink(source), path)
        else:
            shutil.copy2(source, path)
    config = json.loads((target / "epicycle.json").read_text())
    config["check"] = "true"
    (target / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
    commit(target, "feat: kit")


# setUpModule's folder, and the folder in it holding the epc on PATH.
TMP: Path
BIN: Path


def setUpModule() -> None:
    global TMP, BIN
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-self.")).resolve()
    BIN = TMP / "bin"
    BIN.mkdir()
    (BIN / "epc").write_text(f'#!/bin/sh\nexec {sys.executable} -B -c "{LAUNCHER}" "$@"\n')
    (BIN / "epc").chmod(0o755)


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class KitCheckoutTest(unittest.TestCase):
    def test_the_kits_checkout_links_its_verify_skill_for_claude(self) -> None:
        self.assertEqual(os.readlink(ROOT / ".claude/skills/verify"), "../../docs/skills/verify")


class SelfConsumptionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.kit = workspace(self.dir / "ws", "kit")
        config = self.dir / "ws" / "epicycle.json"
        config.write_text(
            json.dumps({**json.loads(config.read_text()), "version": "main", "user": "alice"})
        )
        copy_kit(self.kit)
        self.env = dict(ENV, PATH=f"{BIN}{os.pathsep}{ENV['PATH']}")
        write_harness(self.dir / "ws", self.kit / "bin" / "epc", self.env)

    def epc(self, *args: object, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return run(self.kit / "bin" / "epc", *args, cwd=cwd or self.kit, env=self.env, check=False)

    def commit(self, message: str) -> subprocess.CompletedProcess[str]:
        return run(
            "git", "commit", "--allow-empty", "-m", message, cwd=self.kit, env=self.env, check=False
        )

    def stub_suite(self) -> None:
        path = self.kit / "tests" / "run-tests"
        path.write_text(f"#!/bin/sh\necho run-tests >> '{self.dir}/steps'\n")
        path.chmod(0o755)

    def steps_run(self) -> list[str]:
        return (
            sorted((self.dir / "steps").read_text().split())
            if (self.dir / "steps").exists()
            else []
        )

    def assert_ok(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_epc_doctor_passes_in_a_workspace_that_runs_main(self) -> None:
        git(
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/x",
            self.kit.parent.parent / "feat/x" / "kit",
            cwd=self.kit,
        )
        for cwd in (self.kit.parent.parent, self.kit, self.kit.parent.parent / "feat/x" / "kit"):
            with self.subTest(cwd=cwd):
                result = self.epc("doctor", cwd=cwd)
                self.assert_ok(result)
                self.assertEqual(
                    result.stdout,
                    f"epc doctor: ok: the kit's working tree at {self.kit.resolve()}\n",
                )

    def test_a_workspace_that_runs_main_takes_a_repo_of_any_minimum_version(
        self,
    ) -> None:
        ws = self.kit.parent.parent
        for name, command in (("added", ("repo", "add")), ("converted", ("convert", "--dir", ws))):
            with self.subTest(name):
                source = self.dir / name
                run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
                (source / "epicycle.json").write_text(
                    '{"minimum_version": "v99.0.0", "check": "true"}'
                )
                commit(source, "chore: start")
                git("remote", "add", "origin", f"https://example.invalid/{name}.git", cwd=source)
                self.assert_ok(self.epc(*command, source, cwd=ws if name == "added" else self.dir))
                self.assertIn(name, json.loads((ws / "epicycle.json").read_text())["repos"])

    def test_a_commit_of_one_markdown_file_under_the_kits_own_check_runs_the_lint_and_no_test_module(
        self,
    ) -> None:
        config = json.loads((self.kit / "epicycle.json").read_text())
        config["check"] = json.loads((ROOT / "epicycle.json").read_text())["check"]
        (self.kit / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        run("git", "switch", "-q", "-c", "feat/change", cwd=self.kit, env=self.env)
        self.stub_suite()
        lint = self.kit / "tests" / "lint"
        lint.write_text(f"#!/bin/sh\necho lint \"$@\" >> '{self.dir}/steps'\n")
        with open(self.kit / "AGENTS.md", "a") as agents:
            agents.write("\nA line more.\n")
        git("add", "AGENTS.md", cwd=self.kit)
        self.assert_ok(self.commit("docs: add a line"))
        self.assertEqual(self.steps_run(), ["AGENTS.md", "lint"])

    def test_the_package_tests_fail_naming_the_build_tools_in_a_python_without_them(
        self,
    ) -> None:
        bare = self.dir / "bare-python"
        run(sys.executable, "-m", "venv", "--without-pip", bare, cwd=self.dir)
        result = run(
            bare / "bin" / "python",
            self.kit / "tests" / "run-tests",
            "test_bootstrap.PackageTest",
            cwd=self.kit,
            env=dict(ENV, KIT_PACKAGE_TESTS="1"),
            check=False,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("needs the build tools in this Python", result.stdout)
        self.assertIn("build, setuptools>=77, setuptools-scm>=8", result.stdout)

    def behind_origin(
        self, path: str, old: str, new: str, repos: dict[str, str] | None = None
    ) -> Path:
        """Gives the kit an origin one commit ahead, replacing old with new in path,
        and lists repos, name -> origin, in the workspace; returns the workspace."""
        ws = self.kit.parent.parent
        origin, ahead = self.dir / "origin.git", self.dir / "ahead"
        run("git", "clone", "-q", "--bare", self.kit, origin, cwd=self.dir)
        git("remote", "add", "origin", origin, cwd=self.kit)
        git("fetch", "-q", "origin", cwd=self.kit)
        git("branch", "-q", "--set-upstream-to", "origin/main", cwd=self.kit)
        run("git", "clone", "-q", origin, ahead, cwd=self.dir)
        text = (ahead / path).read_text()
        self.assertEqual(text.count(old), 1, old)
        (ahead / path).write_text(text.replace(old, new))
        commit(ahead, "feat: change the kit")
        git("push", "-q", "origin", "main", cwd=ahead)
        config = json.loads((ws / "epicycle.json").read_text())
        for name, url in {"kit": str(origin), **(repos or {})}.items():
            config["repos"][name] = {"remotes": {"origin": url}}
        (ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        return ws

    def new_sync_code(self, repos: dict[str, str] | None = None) -> Path:
        """behind_origin, the commit ahead having sync print a line of its own."""
        def_line = "def unlisted_checkouts(ws: layout.Workspace) -> None:\n"
        added = f'{def_line}    print("epc: by the new code")\n'
        return self.behind_origin("lib/epicycle/sync.py", def_line, added, repos)

    def test_the_sync_that_fast_forwards_the_kit_finishes_on_the_code_it_brought(self) -> None:
        ws = self.new_sync_code()
        result = self.epc("sync", cwd=ws)
        self.assert_ok(result)
        self.assertLess(
            result.stdout.index(f"epc: fast-forwarded {self.kit} to origin/main"),
            result.stdout.index("epc: by the new code"),
        )

    def test_epc_sync_leaves_the_kit_it_runs_from_on_a_work_branch_tracking_the_default_branch(
        self,
    ) -> None:
        ws = self.new_sync_code()
        git("switch", "-q", "-c", "feat/x", "--track", "origin/main", cwd=self.kit)
        head = git("rev-parse", "HEAD", cwd=self.kit)
        self.assert_ok(self.epc("sync", cwd=ws))
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.kit), head)

    def test_a_sync_restarted_on_new_code_exits_1_naming_a_clones_failed_setup(self) -> None:
        app = self.dir / "app"
        run("git", "init", "-q", "-b", "main", app, cwd=self.dir)
        (app / "epicycle.json").write_text(json.dumps({"checkout": {"setup": "exit 7"}}) + "\n")
        commit(app, "chore: start")
        ws = self.new_sync_code({"app": str(app)})
        result = self.epc("sync", cwd=ws)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("epc: by the new code", result.stdout)
        self.assertIn("exit 7", result.stderr)

    def test_a_refused_fast_forward_of_the_kit_is_named_once_and_leaves_the_checkout(self) -> None:
        readme = (self.kit / "README.md").read_text()
        first = readme.splitlines(keepends=True)[0]
        ws = self.behind_origin("README.md", readme, readme.replace(first, "# Ahead\n", 1))
        (self.kit / "README.md").write_text("uncommitted\n")
        head = git("rev-parse", "HEAD", cwd=self.kit)
        result = self.epc("sync", cwd=ws)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        output = result.stdout + result.stderr
        self.assertEqual(output.count(f"cannot fast-forward {self.kit}"), 1, output)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.kit), head)
        self.assertEqual((self.kit / "README.md").read_text(), "uncommitted\n")

    def test_a_sync_whose_merge_leaves_head_in_place_does_not_start_again(self) -> None:
        ws = self.new_sync_code()
        git("config", "branch.main.mergeoptions", "--squash", cwd=self.kit)
        head = git("rev-parse", "HEAD", cwd=self.kit)
        # A sync that starts itself again without end fails here on the timeout.
        result = subprocess.run(
            [self.kit / "bin" / "epc", "sync"],
            cwd=ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotIn("epc: by the new code", result.stdout)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.kit), head)

    def test_a_commit_in_the_kit_runs_the_hooks_of_its_working_tree(self) -> None:
        run("git", "switch", "-q", "-c", "feat/change", cwd=self.kit, env=self.env)
        (self.kit / "lib" / "epicycle" / "check.py").write_text(
            "def run():\n    print('working tree pre-commit')\n    return 1\n"
        )
        result = self.commit("feat(hooks): change a hook")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("working tree pre-commit", result.stdout + result.stderr)

    def test_the_kits_guard_blocks_skipping_the_hooks(self) -> None:
        result = run(
            *(self.kit / "bin" / "epc", "guard"),
            cwd=self.kit,
            env=self.env,
            input=guard_input("git push --no-verify origin feat/change", self.kit),
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Blocked by epc guard", result.stderr)


if __name__ == "__main__":
    unittest.main()
