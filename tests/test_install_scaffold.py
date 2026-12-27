"""epc install in a task worktree of a repo new to the kit, finished through epc task finish."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path

from hoststub import HOOKLESS
from test_epicycle import ROOT
from test_epicycle import block
from test_epicycle import git
from test_epicycle import release_epc
from test_epicycle import run
from test_epicycle import serve
from test_epicycle import served
from test_epicycle import tree

KIT_PATHS = ("bin", "lib", "blocks", "agents", "skills")
CORE = (ROOT / "blocks" / "core.md").read_text()


TMP: Path
KIT: Path
EPC: Path
RELEASES: dict[str, str]


def setUpModule() -> None:
    global TMP, KIT, EPC, RELEASES
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-install-scaffold."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    for name in KIT_PATHS:
        if (ROOT / name).is_dir():
            shutil.copytree(
                ROOT / name, KIT / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__")
            )
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: kit", cwd=KIT)
    git("tag", "-a", "v0.10.0", "-m", "Release", cwd=KIT)
    RELEASES = served(serve(KIT, TMP), TMP / "cache")
    EPC = release_epc(KIT)


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class InstallScaffoldTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.ws = self.dir / "ws"

    def epc(
        self, *args: object, cwd: str | Path, ok: bool = True
    ) -> subprocess.CompletedProcess[str]:
        result = run(EPC, *args, cwd=cwd, env=RELEASES, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def task(self, files: Mapping[str, str] | None = None, **entry: object) -> Path:
        source = self.dir / "plain-source"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        for path, text in {"README.md": "# plain\n", **(files or {})}.items():
            (source / path).write_text(text)
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = self.dir / "plain.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        self.epc("clone", remote, "--dir", "ws", cwd=self.dir)
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["plain"].update(entry)
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.epc("feature", "start", "feat/x", cwd=self.ws)
        self.epc("task", "start", "plain#1.1", "feat/x", cwd=self.ws)
        return self.ws / ".tasks" / "feat/x" / "plain-1.1" / "plain"

    def test_a_repo_takes_epicycle_json_agents_md_and_claude_md_through_epc_install_and_a_task_finish(
        self,
    ) -> None:
        checkout = self.task(check="true")
        result = self.epc("install", cwd=checkout)
        self.assertIn("epc: created epicycle.json\n", result.stdout)
        self.assertIn("epc: created AGENTS.md holding the core block\n", result.stdout)
        self.assertIn("epc: created CLAUDE.md importing AGENTS.md\n", result.stdout)
        git("add", "-A", cwd=checkout)
        git("commit", "-qm", "chore: take epicycle", cwd=checkout)
        self.epc("task", "finish", "plain#1.1", "-m", "chore: take epicycle", cwd=self.ws)
        feature = self.ws / "feat/x" / "plain"
        self.assertEqual(
            git("log", "-1", "--format=%B", cwd=feature), "chore: take epicycle\n\nTask: #1.1"
        )
        self.assertEqual(
            git("show", "--name-only", "--format=", "HEAD", cwd=feature).split(),
            ["AGENTS.md", "CLAUDE.md", "epicycle.json"],
        )
        self.assertEqual(
            json.loads((feature / "epicycle.json").read_text()),
            {"minimum_version": "v0.10.0", "check": "true"},
        )
        self.assertEqual(block((feature / "AGENTS.md").read_text(), "core"), "\n" + CORE + "\n")
        self.assertEqual((feature / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertFalse((self.ws / ".tasks" / "feat/x" / "plain-1.1").exists())

    def test_epc_install_in_a_feature_worktree_of_a_repo_without_epicycle_json_names_a_task_worktree(
        self,
    ) -> None:
        self.task(check="true")
        feature = self.ws / "feat/x" / "plain"
        refusal = (
            "epc install: plain holds no epicycle.json; run `epc task start <task>`, "
            "then `epc install` in the task worktree\n"
        )
        self.assertEqual(self.epc("install", cwd=feature, ok=False).stderr, refusal)
        self.assertEqual(git("status", "--porcelain", cwd=feature), "")

    def test_epc_install_carries_the_workspace_entrys_check_into_the_starter_epicycle_json(
        self,
    ) -> None:
        checkout = self.task(
            check={"feature": "make check", "pr": "make full"}, checkout={"setup": "true"}
        )
        result = self.epc("install", cwd=checkout)
        self.assertNotIn("warning", result.stderr)
        self.assertEqual(
            json.loads((checkout / "epicycle.json").read_text()),
            {
                "minimum_version": "v0.10.0",
                "check": {"feature": "make check", "pr": "make full"},
                "checkout": {"setup": "true"},
            },
        )

    def test_epc_install_in_a_repo_whose_workspace_entry_holds_no_check_writes_a_starter_without_one_and_warns(
        self,
    ) -> None:
        checkout = self.task()
        result = self.epc("install", cwd=checkout)
        self.assertEqual(
            json.loads((checkout / "epicycle.json").read_text()),
            {"minimum_version": "v0.10.0"},
        )
        self.assertRegex(
            result.stderr, r"epc: warning: plain has no check; .* in its epicycle\.json\n"
        )

    def test_epc_install_adds_the_agents_md_import_once_and_a_second_run_changes_no_file(
        self,
    ) -> None:
        text = "# Claude\n\nProject notes.\n"
        checkout = self.task(files={"CLAUDE.md": text}, check="true")
        result = self.epc("install", cwd=checkout)
        with self.subTest("the import follows the text"):
            self.assertIn("epc: added @AGENTS.md to CLAUDE.md\n", result.stdout)
            self.assertEqual((checkout / "CLAUDE.md").read_text(), f"{text}\n@AGENTS.md\n")
        before = tree(self.ws)
        result = self.epc("install", cwd=checkout)
        with self.subTest("a second run changes no file"):
            self.assertEqual(tree(self.ws), before)
            self.assertEqual(result.stdout, "epc: installed v0.10.0\n")

    def test_a_commit_a_push_and_a_task_finish_of_a_repo_that_needs_a_newer_epc_change_nothing_and_name_the_upgrade(
        self,
    ) -> None:
        checkout = self.task(check="true")
        config = {"minimum_version": "v0.11.0", "check": "true", "gates": "true"}
        (checkout / "epicycle.json").write_text(json.dumps(config))
        env = dict(RELEASES, PATH=os.pathsep.join((str(EPC.parent), RELEASES["PATH"])))
        git("add", "-A", cwd=checkout)

        def state() -> tuple[str, str, dict[str, tuple[bool, bool, bytes]]]:
            remote = git("for-each-ref", cwd=self.dir / "plain.git")
            refs = git("for-each-ref", cwd=checkout)
            return remote, refs, tree(self.ws / "feat/x") | tree(checkout)

        def refused(*command: object, cwd: Path) -> None:
            before = state()
            result = run(*command, cwd=cwd, env=env, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(state(), before)
            self.assertIn("v0.11.0", result.stderr)
            self.assertIn("`pipx upgrade epicycle`", result.stderr)
            self.assertNotIn("gates", result.stderr)

        with self.subTest("a commit"):
            refused("git", "commit", "-qm", "chore: take epicycle", cwd=checkout)
        git(*HOOKLESS, "commit", "-qm", "chore: take epicycle", cwd=checkout)
        with self.subTest("a push"):
            refused("git", "push", "origin", "HEAD:refs/heads/feat/y", cwd=checkout)
        with self.subTest("epc task finish"):
            refused(EPC, "task", "finish", "plain#1.1", "-m", "chore: take epicycle", cwd=self.ws)

    def test_epc_install_keeps_a_claude_md_importing_agents_md(self) -> None:
        text = "# Claude\n\n@AGENTS.md\n"
        checkout = self.task(files={"CLAUDE.md": text}, check="true")
        self.assertNotIn("CLAUDE.md", self.epc("install", cwd=checkout).stdout)
        self.assertEqual((checkout / "CLAUDE.md").read_text(), text)


if __name__ == "__main__":
    unittest.main()
