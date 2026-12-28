"""The kit consuming its own working tree: a throwaway repository, workspace and release."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_epicycle import ENV
from test_epicycle import FIXTURES
from test_epicycle import ROOT
from test_epicycle import commit
from test_epicycle import git
from test_epicycle import merge_update
from test_epicycle import run
from test_epicycle import serve
from test_epicycle import served
from test_epicycle import update_worktree
from test_epicycle import workspace

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402

LAUNCHER = f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); from epicycle.launcher import main; sys.exit(main())"
VERIFY_SKILL = ".claude/skills/verify/SKILL.md"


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


def changed(text: str, heading: str = "") -> str:
    """The file content with its first level-2 heading opening with heading changed."""
    return re.sub(rf"(?m)^## (?={heading})", "## Changed ", text, count=1)


def line_of(path: Path, block: str) -> str:
    lines = path.read_text().splitlines()
    return str(lines.index(f"<!-- epicycle:{block} -->") + 1)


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
    def test_the_kits_checkout_links_its_verify_skill_for_claude_and_for_codex(self) -> None:
        self.assertEqual(os.readlink(ROOT / ".claude/skills/verify"), "../../docs/skills/verify")
        self.assertEqual(os.readlink(ROOT / ".agents/skills/verify"), "../../docs/skills/verify")


class SelfConsumptionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.kit = workspace(self.dir / "ws", "kit", "main")
        config = self.dir / "ws" / "epicycle.json"
        config.write_text(json.dumps({**json.loads(config.read_text()), "user": "alice"}))
        copy_kit(self.kit)
        self.env = dict(ENV, PATH=f"{BIN}{os.pathsep}{ENV['PATH']}")
        self.assert_ok(self.epc("install", cwd=self.kit.parent.parent))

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

    def test_epc_doctor_passes_in_a_workspace_pinned_to_main(self) -> None:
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
                self.assertEqual(result.stdout, "epc doctor: ok: the kit's working tree\n")

    def test_a_workspace_pinned_to_main_takes_a_repo_that_pins_a_newer_release_than_the_installed(
        self,
    ) -> None:
        ws = self.kit.parent.parent
        self.env["EPICYCLE_INSTALLED"] = "v0.10.0"
        for name, command in (("added", ("repo", "add")), ("converted", ("convert", "--dir", ws))):
            with self.subTest(name):
                source = self.dir / name
                run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
                (source / "epicycle.json").write_text('{"version": "v0.11.0", "check": "true"}')
                commit(source, "chore: start")
                git("remote", "add", "origin", f"https://example.invalid/{name}.git", cwd=source)
                self.assert_ok(self.epc(*command, source, cwd=ws if name == "added" else self.dir))
                self.assertIn(name, json.loads((ws / "epicycle.json").read_text())["repos"])

    def test_epc_doctor_compares_the_kits_blocks_with_its_working_tree(self) -> None:
        core = self.kit / "blocks" / "core.md"
        core.write_text(changed(core.read_text()))
        result = self.epc("doctor")
        self.assertEqual(result.returncode, 1)
        self.assertIn("AGENTS.md", result.stderr)
        self.assertIn("block core differs from the kit's working tree", result.stderr)

    def test_the_kits_check_names_each_marked_block_that_differs_from_its_working_trees_blocks_and_a_commit_in_the_kits_checkout_runs_check_commit_alone(
        self,
    ) -> None:
        for name in ("core", "verify"):
            block = self.kit / "blocks" / f"{name}.md"
            block.write_text(changed(block.read_text()))
        config = json.loads((self.kit / "epicycle.json").read_text())
        config["check"] = {"commit": 'pwd -P >"$(git rev-parse --absolute-git-dir)/check.log"'}
        (self.kit / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        run("git", "switch", "-q", "-c", "feat/change", cwd=self.kit, env=self.env)
        self.stub_suite()
        # The lint would download its Python grammar into the copied kit.
        env = dict(ENV, KIT_LINT="skip")
        check = run(self.kit / "check", cwd=self.kit, env=env, check=False)
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
        self.assertEqual(self.steps_run(), [])
        self.assertEqual(check.stderr.splitlines()[-1], "check failed: marked blocks")
        problems = [line for line in check.stderr.splitlines() if line.startswith("verification: ")]
        named = [
            f"verification: {rel}:{line_of(self.kit / rel, name)}: block {name} differs from the kit's "
            "blocks/ at word "
            for rel, name in (("AGENTS.md", "core"), (VERIFY_SKILL, "verify"))
        ]
        self.assertEqual(len(problems), len(named), check.stderr)
        for problem, start, name in zip(problems, named, ("core", "verify")):
            self.assertTrue(problem.startswith(start), problem)
            self.assertIn(f"blocks/{name}.md", problem)
        commit = self.commit("feat(blocks): reword the core block")
        self.assertEqual(commit.returncode, 0, commit.stderr)
        self.assertNotIn("pre-commit:", commit.stderr)
        self.assertEqual((self.kit / ".git" / "check.log").read_text(), f"{self.kit.resolve()}\n")

    def test_a_commit_of_one_markdown_file_under_the_kits_own_check_runs_the_verification_and_the_lint_and_no_test_module(
        self,
    ) -> None:
        config = json.loads((self.kit / "epicycle.json").read_text())
        config["check"] = json.loads((ROOT / "epicycle.json").read_text())["check"]
        (self.kit / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        run("git", "switch", "-q", "-c", "feat/change", cwd=self.kit, env=self.env)
        self.stub_suite()
        lint = self.kit / "tests" / "lint"
        lint.write_text(f"#!/bin/sh\necho lint \"$@\" >> '{self.dir}/steps'\n")
        # A changed block: the verification has a problem to report.
        agents = self.kit / "AGENTS.md"
        text = agents.read_text()
        agents.write_text(changed(text, "Notes"))
        git("add", "AGENTS.md", cwd=self.kit)
        result = self.commit("docs: change a heading")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("verification: AGENTS.md:", result.stderr)
        self.assertIn("check failed: marked blocks", result.stderr)
        self.assertEqual(self.steps_run(), [])
        agents.write_text(f"{text}\nA line outside the blocks.\n")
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

    def test_epc_doctor_refuses_a_pinned_version_in_the_kits_config(self) -> None:
        config = json.loads((self.kit / "epicycle.json").read_text())
        config.update(version="v0.1.0")
        (self.kit / "epicycle.json").write_text(json.dumps(config))
        result = self.epc("doctor")
        self.assertEqual(result.returncode, 1)
        self.assertIn("version stays unset in the kit", result.stderr)

    def test_epc_install_and_update_refuse_in_the_kit_and_change_nothing(self) -> None:
        for args in (("install", "v0.1.0"), ("update",)):
            with self.subTest(command=args[0]):
                result = self.epc(*args)
                self.assertEqual(result.returncode, 1)
                self.assertIn("this checkout is the kit", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=self.kit), "")

    def test_epc_doctor_reports_a_broken_verify_skill_link_in_the_kit(self) -> None:
        os.rename(self.kit / "docs" / "skills" / "verify", self.kit / "docs" / "skills" / "checks")
        result = self.epc("doctor")
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "link .claude/skills/verify is broken; it points at ../../docs/skills/verify",
            result.stderr,
        )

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
        result = self.epc(
            "guard", "--cwd", self.kit, "--", "git push --no-verify origin feat/change"
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Blocked by epc guard", result.stderr)

    def consumer(self, verify: bool = True) -> Path:
        git("tag", "-a", "v0.1.0", "-m", "First release", cwd=self.kit)
        self.serve("v0.1.0")
        consumer = workspace(self.dir / "consumer-ws", "consumer", "v0.1.0")
        shutil.copytree(FIXTURES / "core-block" / "titled", consumer, dirs_exist_ok=True)
        if verify:
            skill = consumer / "docs" / "skills" / "verify" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(
                "# Verify\n\n<!-- epicycle:verify -->\n<!-- epicycle:verify -->\n\n## Ladder\n"
            )
            (consumer / ".claude" / "skills").mkdir(parents=True)
            os.symlink("../../docs/skills/verify", consumer / ".claude" / "skills" / "verify")
        config = {"version": "", "check": "true"}
        (consumer / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        commit(consumer, "chore: start")
        self.assert_ok(self.epc("install", "v0.1.0", cwd=consumer))
        commit(consumer, "chore: take epicycle")
        self.assert_ok(self.epc("install", cwd=consumer.parent.parent))
        return consumer

    def serve(self, version: str) -> None:
        folder = self.dir / f"served-{version}"
        folder.mkdir()
        self.env = dict(served(serve(self.kit, folder), self.dir / "cache"), PATH=self.env["PATH"])

    def release(self, version: str, old: str, new: str) -> None:
        run("git", "switch", "-q", "-c", f"feat/{version}", cwd=self.kit, env=self.env)
        installer = self.kit / "lib" / "epicycle" / "install.py"
        text = installer.read_text()
        self.assertEqual(text.count(old), 1, old)
        installer.write_text(text.replace(old, new))
        commit(self.kit, f"feat(epicycle): the installer of {version}")
        git("tag", "-a", version, "-m", f"- the installer of {version}", cwd=self.kit)
        self.serve(version)

    def installed_epc(self, consumer: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return run("epc", *args, cwd=consumer, env=self.env, check=False)

    def test_update_hands_the_checkout_to_the_new_versions_installer(self) -> None:
        consumer = self.consumer()
        self.release(
            "v0.2.0",
            'f"epc: updated {before}',
            'f"epc: updated by the v0.2.0 installer {before}',
        )
        updated = update_worktree(consumer)
        result = self.installed_epc(updated, "update", "v0.2.0")
        self.assert_ok(result)
        self.assertIn("epc: updated by the v0.2.0 installer v0.1.0", result.stdout)
        self.assertEqual(result.stdout.count("- the installer of v0.2.0\n"), 1)
        self.assertEqual(json.loads((updated / "epicycle.json").read_text())["version"], "v0.2.0")
        self.assertTrue((consumer.parent.parent / ".epicycle" / "v0.2.0" / "bin" / "epc").is_file())

    def test_a_repo_that_pins_a_release_nobody_has_takes_a_worktree_and_an_update(self) -> None:
        consumer = self.consumer()
        config = consumer / "epicycle.json"
        config.write_text(json.dumps({**json.loads(config.read_text()), "version": "v7.7.7"}))
        commit(consumer, "chore: pin a release")
        origin = self.dir / "consumer.git"
        run("git", "clone", "-q", "--bare", consumer, origin, cwd=self.dir)
        git("remote", "add", "origin", origin, cwd=consumer)
        git("fetch", "-q", "origin", cwd=consumer)
        ws = consumer.parent.parent
        self.assert_ok(self.installed_epc(ws, "feature", "start", "chore/update"))
        self.assert_ok(self.installed_epc(ws, "task", "start", "consumer#1.1", "chore/update"))
        updated = ws / ".tasks" / "chore/update" / "consumer-1.1" / "consumer"
        self.assert_ok(self.installed_epc(updated, "update", "v0.1.0"))
        self.assertEqual(json.loads((updated / "epicycle.json").read_text())["version"], "v0.1.0")
        run("git", "commit", "-qam", "chore: update epicycle", cwd=updated, env=self.env)

    def test_update_at_the_workspace_root_hands_the_harness_to_the_new_versions_installer(
        self,
    ) -> None:
        consumer = self.consumer()
        self.release(
            "v0.2.0",
            "return workspace.write_harness(place.workspace.root)",
            'return print("epc: the harness by the v0.2.0 installer") or '
            "workspace.write_harness(place.workspace.root)",
        )
        result = self.installed_epc(consumer.parent.parent, "update", "v0.2.0")
        self.assert_ok(result)
        self.assertIn("epc: the harness by the v0.2.0 installer\n", result.stdout)
        self.assertLess(
            result.stdout.index("epc: the workspace moved from v0.1.0 to v0.2.0"),
            result.stdout.index("epc: the harness by the v0.2.0 installer"),
        )
        self.assertTrue(result.stdout.endswith("- the installer of v0.2.0\n"), result.stdout)
        self.assertEqual(
            json.loads((consumer.parent.parent / "epicycle.json").read_text())["version"], "v0.2.0"
        )
        self.assertEqual(
            os.readlink(consumer.parent.parent / ".claude" / "agents" / "reviewer.md"),
            "../../.epicycle/v0.2.0/agents/reviewer.md",
        )

    def test_update_to_a_release_adding_a_required_field_succeeds_once_the_consumer_adds_it(
        self,
    ) -> None:
        consumer = self.consumer()
        self.release(
            "v0.2.0",
            "    return problems + kit_config.problems(config)\n",
            '    problems += [] if "extra" in config else ["extra is required"]\n'
            '    return problems + kit_config.problems({k: v for k, v in config.items() if k != "extra"})\n',
        )
        consumer = update_worktree(consumer)
        refused = self.installed_epc(consumer, "update", "v0.2.0")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("epicycle.json: extra is required", refused.stderr)
        self.assertEqual(json.loads((consumer / "epicycle.json").read_text())["version"], "v0.1.0")
        config = json.loads((consumer / "epicycle.json").read_text())
        (consumer / "epicycle.json").write_text(
            json.dumps(dict(config, extra=True), indent=2) + "\n"
        )
        self.assert_ok(self.installed_epc(consumer, "update", "v0.2.0"))
        self.assertEqual(json.loads((consumer / "epicycle.json").read_text())["version"], "v0.2.0")

    def test_epc_doctor_examines_a_repo_pinned_at_another_release_than_the_workspace_by_that_releases_doctor(
        self,
    ) -> None:
        consumer = self.consumer()
        self.release(
            "v0.2.0",
            "    return problems + kit_config.problems(config)\n",
            '    problems += [] if "extra" in config else ["extra is required"]\n'
            '    return problems + kit_config.problems({k: v for k, v in config.items() if k != "extra"})\n',
        )
        updated = update_worktree(consumer)
        config = json.loads((updated / "epicycle.json").read_text())
        (updated / "epicycle.json").write_text(
            json.dumps(dict(config, extra=True), indent=2) + "\n"
        )
        self.assert_ok(self.installed_epc(updated, "update", "v0.2.0"))
        merge_update(consumer)
        self.assertEqual(
            json.loads((consumer.parent.parent / "epicycle.json").read_text())["version"], "v0.1.0"
        )
        doctor = self.installed_epc(consumer, "doctor")
        self.assert_ok(doctor)
        self.assertIn(
            "epc doctor: note: main/consumer: pins v0.2.0, and the workspace v0.1.0",
            doctor.stdout,
        )
        config = json.loads((consumer / "epicycle.json").read_text())
        del config["extra"]
        (consumer / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        doctor = self.installed_epc(consumer, "doctor")
        self.assertEqual(doctor.returncode, 1, doctor.stdout + doctor.stderr)
        self.assertEqual(
            doctor.stderr,
            "epc doctor: failed: main/consumer: epicycle.json: extra is required\n",
        )

    def test_a_repo_in_a_workspace_pinned_to_main_takes_the_kit_primarys_blocks_commits_and_passes_doctor(
        self,
    ) -> None:
        ws = self.dir / "both"
        (ws / "main").mkdir(parents=True)
        repos = {
            name: {"remotes": {"origin": f"https://example.invalid/{name}.git"}}
            for name in ("kit", "app")
        }
        (ws / "epicycle.json").write_text(
            json.dumps({"repos": repos, "version": "main"}, indent=2) + "\n"
        )
        kit, app = ws / "main" / "kit", ws / "main" / "app"
        for repo in (kit, app):
            run("git", "init", "-q", "-b", "main", repo, cwd=ws)
            hooks.write_entries(repo)
        copy_kit(kit)
        shutil.copytree(FIXTURES / "core-block" / "titled", app, dirs_exist_ok=True)
        (app / "epicycle.json").write_text(json.dumps({"check": "true"}) + "\n")
        commit(app, "chore: start")
        for rel in ("blocks/core.md", "AGENTS.md"):
            (kit / rel).write_text(changed((kit / rel).read_text(), "Notes"))

        result = self.installed_epc(app, "install")
        self.assert_ok(result)
        self.assertIn("filled the blocks from the kit's working tree", result.stdout)
        self.assertEqual(json.loads((app / "epicycle.json").read_text()), {"check": "true"})
        self.assertIn("## Changed ", (app / "AGENTS.md").read_text())
        run("git", "add", "-A", cwd=app)
        self.assert_ok(
            run("git", "commit", "-qm", "chore: take epicycle", cwd=app, env=self.env, check=False)
        )
        self.assert_ok(self.installed_epc(ws, "install"))
        doctor = self.installed_epc(app, "doctor")
        self.assert_ok(doctor)
        self.assertIn("epc doctor: ok: the kit's working tree", doctor.stdout)
        refused = self.installed_epc(app, "install", "v0.1.0")
        self.assertEqual(refused.returncode, 1)
        self.assertIn(
            "pins main, which runs the kit's primary checkout for every command", refused.stderr
        )

    def test_epc_doctor_passes_in_a_consumer_without_a_verify_skill(self) -> None:
        consumer = self.consumer(verify=False)
        self.assertFalse((consumer / ".claude" / "skills" / "verify").exists())
        self.assert_ok(self.epc("doctor", cwd=consumer))

    def test_a_consumer_of_the_kits_release_passes_doctor_until_its_verify_skill_breaks(
        self,
    ) -> None:
        consumer = self.consumer()
        skill = consumer / "docs" / "skills" / "verify" / "SKILL.md"
        written = skill.read_text()
        with self.subTest("the installed release passes doctor"):
            self.assert_ok(self.epc("doctor", cwd=consumer))
            self.assertEqual(
                sorted(p.name for p in (consumer / ".claude" / "skills").iterdir()), ["verify"]
            )
            self.assertTrue(skill.is_file())

        with self.subTest("a block differing from the kit's is named"):
            skill.write_text(
                written.replace(
                    "<!-- epicycle:verify -->\n", "<!-- epicycle:verify -->\nA stale line.\n", 1
                )
            )
            stale = self.epc("doctor", cwd=consumer)
            self.assertEqual(stale.returncode, 1)
            self.assertIn("block verify differs from kit v0.1.0", stale.stderr)

        with self.subTest("a skill without the block is named"):
            skill.write_text("# Verify\n\n## Ladder\n")
            unmarked = self.epc("doctor", cwd=consumer)
            self.assertEqual(unmarked.returncode, 1)
            self.assertIn(".claude/skills/verify/SKILL.md holds no verify block", unmarked.stderr)

        skill.write_text(written)
        os.rename(consumer / "docs" / "skills" / "verify", consumer / "docs" / "skills" / "checks")
        with self.subTest("a link to a missing folder is named"):
            folder = self.epc("doctor", cwd=consumer)
            self.assertEqual(folder.returncode, 1)
            self.assertIn(
                "link .claude/skills/verify is broken; it points at ../../docs/skills/verify",
                folder.stderr,
            )

        with self.subTest("a link to a missing file is named"):
            link = consumer / ".claude" / "skills" / "verify"
            link.unlink()
            link.mkdir()
            os.symlink("../../../docs/skills/verify/SKILL.md", link / "SKILL.md")
            file = self.epc("doctor", cwd=consumer)
            self.assertEqual(file.returncode, 1)
            self.assertIn("link .claude/skills/verify/SKILL.md is broken", file.stderr)

    def test_doctor_compares_a_git_ignored_verify_skill_with_the_kits_verify_block(self) -> None:
        consumer = self.consumer(verify=False)
        (consumer / ".gitignore").write_text(".claude/skills/verify/\n")
        skill = consumer / ".claude" / "skills" / "verify" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        verify = (self.kit / "blocks" / "verify.md").read_text()
        skill.write_text(
            f"# Verify\n\n<!-- epicycle:verify -->\n{verify}<!-- epicycle:verify -->\n"
        )
        self.assert_ok(self.epc("install", cwd=consumer.parent.parent))
        self.assert_ok(self.epc("doctor", cwd=consumer))

        skill.write_text(
            f"# Verify\n\n<!-- epicycle:verify -->\n{verify}A stale line.\n<!-- epicycle:verify -->\n"
        )
        stale = self.epc("doctor", cwd=consumer)
        self.assertEqual(stale.returncode, 1)
        self.assertIn(
            ".claude/skills/verify/SKILL.md:3: block verify differs from kit v0.1.0", stale.stderr
        )


if __name__ == "__main__":
    unittest.main()
