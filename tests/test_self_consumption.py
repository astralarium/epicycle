"""The kit consuming its own working tree: a throwaway repository, workspace and release."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kit import ENV
from kit import ROOT
from kit import commit
from kit import git
from kit import guard_input
from kit import run
from kit import workspace
from kit import write_harness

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
        config.write_text(json.dumps({**json.loads(config.read_text()), "user": "alice"}))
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

    def test_epc_doctor_passes_in_the_workspace_of_the_checkout_it_runs_from_and_from_its_worktree(
        self,
    ) -> None:
        ws = self.kit.parent.parent
        feature = ws / "feat/x" / "kit"
        git("worktree", "add", "-q", "-b", "feat/x", feature, cwd=self.kit)
        (feature / "skills/fresh").mkdir()
        (feature / "skills/fresh/SKILL.md").write_text("# Fresh\n")
        for kit, cwd in (
            (self.kit, ws),
            (self.kit, self.kit),
            (self.kit, feature),
            (feature, feature),
        ):
            with self.subTest(kit=kit, cwd=cwd):
                result = run(kit / "bin/epc", "doctor", cwd=cwd, env=self.env, check=False)
                self.assert_ok(result)
                self.assertEqual(
                    result.stdout, f"epc doctor: ok: the kit's working tree at {kit.resolve()}\n"
                )

    def test_an_epc_that_runs_from_a_checkout_takes_a_repo_of_any_minimum_version(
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

    def test_a_sync_that_waited_while_another_brought_new_code_finishes_on_that_code(self) -> None:
        ws = self.new_sync_code()
        with open(ws / ".epicycle/sync.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            waiting = subprocess.Popen(
                [self.kit / "bin" / "epc", "sync"],
                cwd=ws,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.addCleanup(waiting.communicate)
            self.addCleanup(waiting.kill)
            assert waiting.stderr is not None
            self.assertIn("waiting for another `epc sync`", waiting.stderr.readline())
            git("fetch", "-q", "origin", cwd=self.kit)
            git("merge", "-q", "--ff-only", "origin/main", cwd=self.kit)
        out, err = waiting.communicate(timeout=120)
        self.assertEqual(waiting.returncode, 0, out + err)
        self.assertIn("epc: by the new code", out)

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
