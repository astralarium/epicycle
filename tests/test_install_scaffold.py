"""epc install in a task worktree of a repo new to the kit (bin/epc): the starter epicycle.json,
the conventions block in AGENTS.md, the AGENTS.md import in CLAUDE.md and the hook shims, landed
through epc worktree squash.

The kit is the working tree's bin/, lib/, hooks/, blocks/, agents/ and skills/ committed to a
throwaway repository, tagged v0.1.0 and served by a local bare remote and file:// archives. Each
test clones a workspace from a project's bare remote holding no epicycle.json.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from test_epicycle import EPC, ROOT, block, git, run, serve, served, tree

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402

KIT_PATHS = ("bin", "lib", "hooks", "blocks", "agents", "skills")
CONVENTIONS = (ROOT / "blocks" / "conventions.md").read_text()


def setUpModule():
    global TMP, KIT, RELEASES, COMMIT
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-install-scaffold."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    for name in KIT_PATHS:
        if (ROOT / name).is_dir():
            shutil.copytree(ROOT / name, KIT / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: kit", cwd=KIT)
    git("tag", "-a", "v0.1.0", "-m", "Release", cwd=KIT)
    COMMIT = git("rev-parse", "HEAD", cwd=KIT)
    RELEASES = served(*serve(KIT, TMP), TMP / "cache")


def tearDownModule():
    shutil.rmtree(TMP)


class InstallScaffoldTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.ws = self.dir / "ws"

    def epc(self, *args, cwd, ok=True):
        result = run(EPC, *args, cwd=cwd, env=RELEASES, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def task(self, files=None, **entry):
        """The task worktree 1 of feat/x in a workspace cloned from plain, a project holding files,
        path -> text, and no epicycle.json, its workspace entry holding entry."""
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
        self.epc("worktree", "add", "feat/x", cwd=self.ws)
        self.epc("worktree", "add", "--task", "plain#1.1", "feat/x", cwd=self.ws)
        return self.ws / ".tasks" / "feat-x" / "plain-1.1" / "plain"

    def test_a_repo_without_epicycle_json_lands_a_task_holding_its_epicycle_json_agents_md_block_and_claude_md_through_epc_worktree_add_epc_install_and_epc_worktree_squash(self):
        checkout = self.task(check="true")
        result = self.epc("install", cwd=checkout)
        self.assertIn("epc: created epicycle.json\n", result.stdout)
        self.assertIn("epc: created AGENTS.md holding the conventions block\n", result.stdout)
        self.assertIn("epc: created CLAUDE.md importing AGENTS.md\n", result.stdout)
        shims = self.ws / "main" / "plain" / ".git" / "hooks"
        for name in hooks.NAMES:
            self.assertEqual((shims / name).read_text(), hooks.shim(name))
        git("add", "-A", cwd=checkout)
        git("commit", "-qm", "chore: take epicycle", cwd=checkout)
        self.epc("worktree", "squash", "plain#1.1", "feat/x", "-m", "chore: take epicycle", cwd=self.ws)
        feature = self.ws / "feat-x" / "plain"
        self.assertEqual(git("log", "-1", "--format=%B", cwd=feature), "chore: take epicycle\n\nTask: plain#1.1")
        self.assertEqual(git("show", "--name-only", "--format=", "HEAD", cwd=feature).split(),
                         ["AGENTS.md", "CLAUDE.md", "epicycle.json"])
        self.assertEqual(json.loads((feature / "epicycle.json").read_text()),
                         {"version": "v0.1.0", "commit": COMMIT, "check": "true"})
        self.assertEqual(block((feature / "AGENTS.md").read_text(), "conventions"), CONVENTIONS)
        self.assertEqual((feature / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertFalse((self.ws / ".tasks" / "feat-x" / "plain-1.1").exists())

    def test_epc_install_in_a_primary_checkout_without_epicycle_json_refuses_naming_a_task_worktree(self):
        self.task(check="true")
        primary = self.ws / "main" / "plain"
        result = self.epc("install", cwd=primary, ok=False)
        self.assertEqual(result.stderr, "epc install: plain holds no epicycle.json; run epc install in a task "
                                        "worktree: epc worktree add --task <task> <feature branch>\n")
        self.assertFalse((primary / "epicycle.json").exists())

    def test_epc_install_in_a_feature_worktree_without_epicycle_json_refuses_and_names_epc_worktree_add_task(self):
        self.task(check="true")
        feature = self.ws / "feat-x" / "plain"
        result = self.epc("install", cwd=feature, ok=False)
        self.assertEqual(result.stderr, "epc install: plain holds no epicycle.json; run epc install in a task "
                                        "worktree: epc worktree add --task <task> <feature branch>\n")
        self.assertEqual(git("status", "--porcelain", cwd=feature), "")

    def test_epc_install_carries_the_workspace_entrys_check_into_the_starter_epicycle_json(self):
        checkout = self.task(check={"commit": "make check", "merge": "make full"}, checkout={"setup": "true"})
        result = self.epc("install", cwd=checkout)
        self.assertNotIn("warning", result.stderr)
        self.assertEqual(json.loads((checkout / "epicycle.json").read_text()),
                         {"version": "v0.1.0", "commit": COMMIT,
                          "check": {"commit": "make check", "merge": "make full"}, "checkout": {"setup": "true"}})

    def test_epc_install_in_a_repo_whose_workspace_entry_holds_no_check_writes_a_starter_without_one_and_warns(self):
        checkout = self.task()
        result = self.epc("install", cwd=checkout)
        self.assertEqual(json.loads((checkout / "epicycle.json").read_text()), {"version": "v0.1.0", "commit": COMMIT})
        self.assertIn("epc: warning: plain holds no check; declare check.commit in its epicycle.json\n", result.stderr)

    def test_epc_install_adds_the_agents_md_import_to_an_existing_claude_md_and_keeps_its_text(self):
        text = "# Claude\n\nProject notes.\n"
        checkout = self.task(files={"CLAUDE.md": text}, check="true")
        result = self.epc("install", cwd=checkout)
        self.assertIn("epc: added @AGENTS.md to CLAUDE.md\n", result.stdout)
        self.assertEqual((checkout / "CLAUDE.md").read_text(), f"{text}\n@AGENTS.md\n")

    def test_epc_install_keeps_a_claude_md_importing_agents_md(self):
        text = "# Claude\n\n@AGENTS.md\n"
        checkout = self.task(files={"CLAUDE.md": text}, check="true")
        self.assertNotIn("CLAUDE.md", self.epc("install", cwd=checkout).stdout)
        self.assertEqual((checkout / "CLAUDE.md").read_text(), text)

    def test_a_second_epc_install_changes_no_file(self):
        checkout = self.task(files={"CLAUDE.md": "# Claude\n"}, check="true")
        self.epc("install", cwd=checkout)
        before = tree(self.ws)
        result = self.epc("install", cwd=checkout)
        self.assertEqual(tree(self.ws), before)
        self.assertEqual(result.stdout, f"epc: installed v0.1.0 ({COMMIT[:12]})\n")


if __name__ == "__main__":
    unittest.main()
