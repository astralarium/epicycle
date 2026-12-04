"""epc repo add (bin/epc, lib/epicycle/workspace.py): a repo joining a workspace.

The fixture kit is the one tests/test_clone.py builds: a stub bin/epc tagged v0.9.0 and v0.10.0,
served by a local bare remote and by file:// archives. Each test builds a workspace with epc clone
from a project's bare remote, then adds another; each project's setup logs its directory.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from test_clone import SETUP, release_kit, snapshot
from test_convert import unrefreshed, without
from test_epicycle import ENV, EPC, ROOT, git, run

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402


# git options running none of the shims: the tests' PATH holds no epc.
HOOKLESS = ("-c", "core.hooksPath=/dev/null")


def setUpModule():
    global TMP, KIT_REMOTE, ARCHIVES, COMMITS
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-repo-add-test.")).resolve()
    KIT_REMOTE, ARCHIVES, COMMITS = release_kit(TMP)


def tearDownModule():
    shutil.rmtree(TMP)


class RepoAddTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.log = self.dir / "setup.log"
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"), EPICYCLE_REMOTE=str(KIT_REMOTE),
                        EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz", KIT_TEST_LOG=str(self.log))
        self.outside = self.dir / "outside"
        self.outside.mkdir()
        self.ws = self.outside / "ws"

    def remote(self, name, pinned=True, config=None):
        """A bare remote of a project name on main; pinned, holding an epicycle.json pinning v0.9.0;
        config, holding that epicycle.json in its place."""
        source = self.dir / f"{name}-source"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        if pinned or config is not None:
            (source / "epicycle.json").write_text(json.dumps(config if config is not None else
                {"version": "v0.9.0", "commit": COMMITS["v0.9.0"], "check": "true", "checkout": {"setup": SETUP}}))
        (source / "README.md").write_text(f"# {name}\n")
        (source / ".gitignore").write_text("*.log\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = self.dir / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        return remote

    def epc(self, *args, cwd, check=True):
        result = run(sys.executable, "-B", EPC, *args, cwd=cwd, env=self.env, check=False)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def workspace(self, *names):
        """A workspace cloned from the remote of names[0], with each other name added."""
        self.epc("clone", self.remote(names[0]), "ws", cwd=self.outside)
        for name in names[1:]:
            self.epc("repo", "add", self.remote(name), cwd=self.ws)
        return self.ws

    def refused(self, *args, cwd):
        result = self.epc("repo", "add", *args, cwd=cwd, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def config(self):
        return json.loads((self.ws / "epicycle.json").read_text())

    def with_worktrees(self, ws):
        """The feature worktree feat-x and the task worktree .tasks/feat-x/1 of the one-repo
        workspace ws, each holding uncommitted work."""
        main = ws / "main"
        feature, task = ws / "feat-x", ws / ".tasks" / "feat-x" / "1"
        git(*HOOKLESS, "worktree", "add", "-q", "-b", "feat/x", feature, cwd=main)
        git(*HOOKLESS, "worktree", "add", "-q", "-b", "task/feat/x/1", task, "feat/x", cwd=main)
        for checkout in (main, feature, task):
            (checkout / "README.md").write_text(f"# {checkout.name} staged\n")
            git("add", "README.md", cwd=checkout)
            (checkout / "untracked.txt").write_text(f"{checkout.name}\n")
            (checkout / "debug.log").write_text("ignored\n")
        (main / "README.md").write_text("# unstaged\n")
        git("stash", "push", "-q", "-m", "kept", "--", "README.md", cwd=main)
        return main, feature, task

    def test_epc_repo_add_to_a_one_repo_workspace_moves_the_primary_checkout_and_its_feature_and_task_worktrees_one_level_down_each_keeping_its_uncommitted_work(self):
        ws = self.workspace("app")
        checkouts = self.with_worktrees(ws)
        before = {checkout: (git("status", "--porcelain", "--ignored", cwd=checkout), snapshot(checkout))
                  for checkout in checkouts}
        out = self.epc("repo", "add", self.remote("lib"), cwd=ws / "feat-x").stdout
        for checkout in checkouts:
            with self.subTest(checkout=checkout.name):
                moved = checkout / "app"
                self.assertIn(f"epc: moved {checkout} to {moved}\n", out)
                status, tree = before[checkout]
                self.assertEqual(git("status", "--porcelain", "--ignored", cwd=moved), status)
                if checkout == checkouts[0]:
                    # repair rewrites the linked worktrees' admin files; git status, the index
                    self.assertEqual(unrefreshed(without(snapshot(moved), ".git/worktrees"), ".git"),
                                     unrefreshed(without(tree, ".git/worktrees"), ".git"))
                else:
                    self.assertEqual(without(snapshot(moved), ".git"), without(tree, ".git"))
                self.assertEqual(sorted(p.name for p in checkout.iterdir()),
                                 ["app", "lib"] if checkout == checkouts[0] else ["app"])
        self.assertEqual(git("stash", "list", "--format=%s", cwd=ws / "main" / "app"), "On main: kept")
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat-x" / "app"), "feat/x")
        self.assertEqual(git("branch", "--show-current", cwd=ws / ".tasks" / "feat-x" / "1" / "app"), "task/feat/x/1")

    def test_epc_repo_add_clones_the_new_repo_beside_the_first_and_lists_it_in_the_workspace_config(self):
        ws = self.workspace("app")
        app_remote = self.config()["repos"]["app"]["origin"]
        lib_remote = self.remote("lib")
        self.epc("repo", "add", lib_remote, cwd=ws)
        lib = ws / "main" / "lib"
        self.assertTrue((lib / ".git").is_dir())
        self.assertEqual((lib / "README.md").read_text(), "# lib\n")
        self.assertEqual(sorted(p.name for p in (ws / "main").iterdir()), ["app", "lib"])
        self.assertEqual(self.config(), {"repos": {"app": {"origin": app_remote}, "lib": {"origin": str(lib_remote)}},
                                         "version": "v0.9.0", "commit": COMMITS["v0.9.0"]})
        self.assertEqual(self.log.read_text().splitlines()[-2:],
                         [f"setup {ws / 'main' / 'app'}", f"setup {lib}"])
        self.assertNotIn(".epicycle-", " ".join(p.name for p in ws.iterdir()))
        self.assertEqual(self.epc("doctor", cwd=lib).returncode, 0)

    def test_epc_repo_add_writes_the_shims_in_a_new_repo_holding_epicycle_json(self):
        ws = self.workspace("app", "lib")
        self.epc("repo", "add", self.remote("plain", pinned=False), cwd=ws)
        for name, shims in (("lib", True), ("plain", False)):
            checkout = ws / "main" / name
            hooks_dir = checkout / ".git" / "hooks"
            for hook in hooks.NAMES:
                with self.subTest(repo=name, hook=hook):
                    if shims:
                        self.assertEqual((hooks_dir / hook).read_text(), hooks.shim(hook))
                        self.assertTrue(os.access(hooks_dir / hook, os.X_OK))
                    else:
                        self.assertFalse((hooks_dir / hook).exists())

    def test_epc_repo_add_to_a_several_repo_workspace_moves_no_checkout(self):
        ws = self.workspace("app", "lib")
        feature = ws / "feat-x" / "app"
        git(*HOOKLESS, "worktree", "add", "-q", "-b", "feat/x", feature, cwd=ws / "main" / "app")
        before = {path: snapshot(ws / path) for path in ("main/app", "main/lib", "feat-x")}
        out = self.epc("repo", "add", self.remote("docs"), cwd=ws / "main" / "lib").stdout
        self.assertNotIn("epc: moved", out)
        for path, tree in before.items():
            with self.subTest(path=path):
                self.assertEqual(snapshot(ws / path), tree)
        self.assertEqual(sorted(p.name for p in (ws / "main").iterdir()), ["app", "docs", "lib"])
        self.assertEqual(list(self.config()["repos"]), ["app", "lib", "docs"])

    def test_epc_repo_add_refuses_a_workspace_with_a_rebase_in_progress(self):
        ws = self.workspace("app")
        main, feature, _ = self.with_worktrees(ws)
        git(*HOOKLESS, "commit", "-qm", "feat: feature", cwd=feature)
        git(*HOOKLESS, "reset", "-q", "--hard", cwd=main)
        (main / "README.md").write_text("# main\n")
        git(*HOOKLESS, "commit", "-qam", "feat: main", cwd=main)
        self.assertEqual(run("git", *HOOKLESS, "rebase", "-q", "main", cwd=feature, check=False).returncode, 1)
        git_dir = git("rev-parse", "--absolute-git-dir", cwd=feature)
        rel = Path(git_dir).relative_to(self.outside).as_posix()
        before = unrefreshed(unrefreshed(snapshot(self.outside), "ws/main/.git"), rel)
        remote = self.remote("lib")
        self.assertEqual(self.refused(remote, cwd=ws),
                         f"epc repo add: {feature} is in the middle of a rebase; finish or abort it, then add the repo\n")
        self.assertEqual(unrefreshed(unrefreshed(snapshot(self.outside), "ws/main/.git"), rel), before)

    def test_epc_repo_add_refuses_a_locked_worktree_before_anything_moves(self):
        ws = self.workspace("app")
        feature = ws / "feat-x"
        git(*HOOKLESS, "worktree", "add", "-q", "--lock", "--reason", "on a drive", "-b", "feat/x", feature, cwd=ws / "main")
        before = snapshot(self.outside)
        remote = self.remote("lib")
        self.assertEqual(self.refused(remote, cwd=ws), f"epc repo add: the worktree {feature} is locked (on a drive); "
                                                       f"unlock it: git worktree unlock {feature}\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_of_a_url_git_cannot_clone_moves_no_checkout(self):
        ws = self.workspace("app")
        self.with_worktrees(ws)
        before = snapshot(self.outside)
        self.assertIn("git clone", self.refused(self.dir / "absent.git", cwd=ws))
        self.assertEqual(snapshot(self.outside), before)

    def test_git_worktree_list_resolves_every_moved_worktree_after_the_migration(self):
        ws = self.workspace("app")
        main, feature, task = self.with_worktrees(ws)
        inside = main / "trees" / "inner"
        git(*HOOKLESS, "worktree", "add", "-q", "-b", "feat/inner", inside, cwd=main)
        beside = self.outside / "elsewhere"
        git(*HOOKLESS, "worktree", "add", "-q", "-b", "feat/elsewhere", beside, cwd=main)
        out = self.epc("repo", "add", self.remote("lib"), cwd=ws).stdout
        primary = main / "app"
        moved = [feature / "app", task / "app", primary / "trees" / "inner"]
        self.assertIn(f"epc: the linked worktree {beside} stays where it is\n", out)
        self.assertIn(f"epc: the linked worktree {inside} moved with the checkout to {moved[2]}\n", out)
        listed = git(*HOOKLESS, "worktree", "list", "--porcelain", cwd=primary)
        self.assertEqual(sorted(line for line in listed.splitlines() if line.startswith("worktree ")),
                         sorted(f"worktree {path}" for path in (primary, beside, *moved)))
        self.assertNotIn("prunable", listed)
        for worktree in (beside, *moved):
            with self.subTest(worktree=str(worktree.relative_to(self.outside))):
                common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=worktree))
                self.assertEqual(common, primary / ".git")

    def test_epc_repo_add_refuses_a_moving_worktree_holding_submodules_before_anything_moves(self):
        ws = self.workspace("app")
        main, feature = ws / "main", ws / "feat-x"
        submodules = ("-c", "protocol.file.allow=always", *HOOKLESS)
        git(*submodules, "submodule", "add", "-q", self.remote("sub", pinned=False), "sub", cwd=main)
        git(*HOOKLESS, "commit", "-qm", "feat: sub", cwd=main)
        git(*HOOKLESS, "worktree", "add", "-q", "-b", "feat/x", feature, cwd=main)
        git(*submodules, "submodule", "update", "-q", "--init", cwd=feature)
        before = snapshot(self.outside)
        remote = self.remote("lib")
        self.assertEqual(self.refused(remote, cwd=ws),
                         f"epc repo add: the worktree {feature} holds submodules, which lose their git dirs in the "
                         f"move; deinit them: git -C {feature} submodule deinit --all, then add the repo\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_refuses_a_repo_whose_epicycle_json_the_kit_refuses_naming_it_before_anything_moves(self):
        ws = self.workspace("app")
        self.with_worktrees(ws)
        remote = self.remote("lib", config={"check": "true", "extra": 1})
        for several in (False, True):
            with self.subTest(several=several):
                if several:
                    self.epc("repo", "add", self.remote("docs"), cwd=ws)
                # the clone, made and removed, touches the folders' mtimes
                before = unrefreshed(unrefreshed(snapshot(self.outside), "ws"), "ws/main")
                stderr = self.refused(remote, cwd=ws)
                self.assertTrue(stderr.startswith(f"epc repo add: the repo lib from {remote} cannot join the "
                                                  "workspace: "), stderr)
                self.assertIn("'extra'", stderr)
                self.assertEqual(unrefreshed(unrefreshed(snapshot(self.outside), "ws"), "ws/main"), before)
                self.assertNotIn("lib", self.config()["repos"])

    def test_epc_repo_add_outside_a_workspace_refuses_naming_epc_clone(self):
        remote = self.remote("lib")
        self.assertEqual(self.refused(remote, cwd=self.outside),
                         f"epc repo add: runs inside a workspace; build one from the repo: epc clone {remote}\n")

    def test_a_second_repo_add_changes_no_file(self):
        ws = self.workspace("app")
        remote = self.remote("lib")
        self.epc("repo", "add", remote, cwd=ws)
        before = snapshot(self.outside)
        self.epc("repo", "add", remote, cwd=ws / "main" / "lib")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_of_a_name_the_workspace_holds_from_another_origin_refuses_naming_the_name_argument(self):
        ws = self.workspace("app")
        origin = self.config()["repos"]["app"]["origin"]
        other = self.dir / "other"
        shutil.copytree(self.remote("lib"), other / "app.git")
        before = snapshot(self.outside)
        self.assertEqual(self.refused(other / "app.git", cwd=ws),
                         f"epc repo add: the workspace holds app from {origin}, and {other / 'app.git'} is another "
                         f"origin; name the new repo: epc repo add {other / 'app.git'} <name>\n")
        self.assertEqual(snapshot(self.outside), before)
        self.epc("repo", "add", other / "app.git", "app2", cwd=ws)
        self.assertTrue((ws / "main" / "app2" / ".git").is_dir())


if __name__ == "__main__":
    unittest.main()
