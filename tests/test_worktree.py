"""epc worktree add and remove (bin/epc, lib/epicycle/worktree.py): feature and task worktrees at
the layout's paths.

The fixture kit is the one tests/test_clone.py builds. Each test builds a workspace with epc clone
from a project's bare remote, adding others with epc repo add; each project's setup and teardown
log their directory. The shims the clone writes call epc, a wrapper on PATH running this kit's bin/epc.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from test_clone import SETUP, release_kit
from test_epicycle import ENV, EPC, git, run

TEARDOWN = 'echo "teardown $(pwd -P)" >>"$KIT_TEST_LOG"'


def setUpModule():
    global TMP, KIT_REMOTE, ARCHIVES, COMMITS, BIN
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-worktree-test.")).resolve()
    KIT_REMOTE, ARCHIVES, COMMITS = release_kit(TMP)
    BIN = TMP / "bin"
    BIN.mkdir()
    (BIN / "epc").write_text(f'#!/bin/sh\nexec {sys.executable} -B {EPC} "$@"\n')
    (BIN / "epc").chmod(0o755)


def tearDownModule():
    shutil.rmtree(TMP)


class WorktreeTestCase(unittest.TestCase):
    """Builds workspaces from bare remotes and runs epc in them."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.log = self.dir / "setup.log"
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"), EPICYCLE_REMOTE=str(KIT_REMOTE),
                        EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz", KIT_TEST_LOG=str(self.log),
                        PATH=f"{BIN}{os.pathsep}{ENV['PATH']}")
        self.outside = self.dir / "outside"
        self.outside.mkdir()
        self.ws = self.outside / "ws"

    def remote(self, name, own_config=True, setup=SETUP, teardown=TEARDOWN):
        """A bare remote of a project name on main; own_config, holding an epicycle.json pinning
        v0.9.0 whose setup and teardown are setup and teardown."""
        source = self.dir / f"{name}-source"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        if own_config:
            (source / "epicycle.json").write_text(json.dumps(
                {"version": "v0.9.0", "commit": COMMITS["v0.9.0"], "check": "true",
                 "checkout": {"setup": setup, "teardown": teardown}}))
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

    def refused(self, *args, cwd, action="add"):
        result = self.epc("worktree", action, *args, cwd=cwd, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def head(self, ref, cwd):
        return git("rev-parse", ref, cwd=cwd)

    def branch_config(self, key, cwd):
        return run("git", "config", "--get", key, cwd=cwd, env=self.env, check=False).stdout.strip()

    def push_commit(self, name, branch="main"):
        """Adds a commit to branch of name's remote, through a scratch clone."""
        scratch = self.dir / f"{name}-scratch"
        run("git", "clone", "-q", self.dir / f"{name}.git", scratch, cwd=self.dir)
        git("checkout", "-q", "-B", branch, cwd=scratch)
        (scratch / "more.txt").write_text("more\n")
        git("add", "-A", cwd=scratch)
        git("commit", "-qm", "feat: more", cwd=scratch)
        git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=scratch)
        return self.head("HEAD", scratch)

    def commit(self, checkout, name="work.txt"):
        """Commits a new file name in checkout, its hooks aside."""
        (checkout / name).write_text(f"{name}\n")
        git("add", "-A", cwd=checkout)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", f"feat: add {name}", cwd=checkout)


class WorktreeAddTest(WorktreeTestCase):
    def test_epc_worktree_add_puts_a_feature_worktree_under_the_branch_folder_on_a_branch_created_from_origins_default_branch(self):
        ws = self.workspace("app")
        tip = self.push_commit("app")
        out = self.epc("worktree", "add", "feat/x", cwd=ws).stdout
        feature = ws / "feat-x" / "app"
        self.assertIn(f"epc: added {feature} on the new branch feat/x from main", out)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertEqual(self.branch_config("branch.feat/x.remote", feature), "")
        self.assertFalse((ws / "feat-x" / ".epicycle-add").exists())

    def test_epc_worktree_add_in_a_several_repo_workspace_puts_each_named_repos_worktree_under_the_branch_folder(self):
        ws = self.workspace("app", "lib", "docs")
        self.epc("worktree", "add", "feat/x", "--repo", "app", "--repo", "lib", cwd=ws)
        self.assertEqual(sorted(p.name for p in (ws / "feat-x").iterdir()), ["app", "lib"])
        for repo in ("app", "lib"):
            with self.subTest(repo=repo):
                self.assertEqual(git("branch", "--show-current", cwd=ws / "feat-x" / repo), "feat/x")

    def test_epc_worktree_add_refuses_a_new_branch_whose_name_the_remote_already_holds(self):
        ws = self.workspace("app")
        self.push_commit("app", "feat/x")
        stderr = self.refused("feat/x", cwd=ws)
        self.assertEqual(stderr, "epc worktree add: the origin of app holds a branch feat/x; "
                                 "name the feature another branch\n")
        self.assertFalse((ws / "feat-x").exists())
        self.assertEqual(git("branch", "--list", "feat/x", cwd=ws / "main" / "app"), "")

    def test_epc_worktree_add_takes_an_existing_local_branch_as_it_is(self):
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("branch", "feat/x", cwd=primary)
        tip = self.head("feat/x", primary)
        self.push_commit("app")
        out = self.epc("worktree", "add", "feat/x", cwd=ws).stdout
        feature = ws / "feat-x" / "app"
        self.assertIn(f"epc: added {feature} on feat/x", out)
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", primary), "")

    def test_epc_worktree_add_task_creates_the_task_branch_from_the_feature_head_under_tasks(self):
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        feature = ws / "feat-x" / "app"
        (feature / "work.txt").write_text("work\n")
        git("add", "-A", cwd=feature)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: work", cwd=feature)
        out = self.epc("worktree", "add", "--task", "5.1", "feat/x", cwd=feature).stdout
        task = ws / ".tasks" / "feat-x" / "5.1" / "app"
        self.assertIn(f"epc: added {task} on the new branch task/feat/x/5.1", out)
        self.assertEqual(git("branch", "--show-current", cwd=task), "task/feat/x/5.1")
        self.assertEqual(self.head("HEAD", task), self.head("HEAD", feature))
        self.assertTrue((ws / "main" / "app" / ".git" / "worktrees" / "feat-x-5.1").is_dir())

    def test_epc_worktree_add_writes_the_features_base_and_plan_doc_to_its_branch_config(self):
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        self.epc("worktree", "add", "feat/x", "--plan", "plans/01-x.md", cwd=ws)
        self.epc("worktree", "add", "feat/y", "--base", "feat/x", cwd=ws)
        self.epc("worktree", "add", "feat/z", "--base", "origin/main", cwd=ws)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", primary), "main")
        self.assertEqual(self.branch_config("branch.feat/x.epicyclePlan", primary), "plans/01-x.md")
        self.assertEqual(self.branch_config("branch.feat/y.epicycleBase", primary), "feat/x")
        self.assertEqual(self.branch_config("branch.feat/y.epicyclePlan", primary), "")
        self.assertEqual(self.branch_config("branch.feat/z.epicycleBase", primary), "main")
        self.assertFalse((primary / ".git" / "config.worktree").exists())
        self.assertEqual(self.branch_config("extensions.worktreeConfig", primary), "")

    def test_a_features_base_and_plan_survive_git_branch_m_and_go_with_git_branch_d(self):
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        self.epc("worktree", "add", "feat/x", "--plan", "plans/01-x.md", cwd=ws)
        git("branch", "-m", "feat/x", "feat/y", cwd=primary)
        self.assertEqual(self.branch_config("branch.feat/y.epicycleBase", primary), "main")
        self.assertEqual(self.branch_config("branch.feat/y.epicyclePlan", primary), "plans/01-x.md")
        git("worktree", "remove", ws / "feat-x" / "app", cwd=primary)
        git("branch", "-D", "feat/y", cwd=primary)
        listed = run("git", "config", "--get-regexp", r"^branch\.", cwd=primary, env=self.env, check=False).stdout
        self.assertNotIn("epicycle", listed)

    def test_epc_worktree_add_runs_setup_in_the_new_worktree_from_the_repos_own_config_or_the_workspaces_entry(self):
        ws = self.workspace("app")
        self.epc("repo", "add", self.remote("plain", own_config=False), cwd=ws)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["plain"].update(check="true", checkout={"setup": SETUP})
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.log.unlink()
        self.epc("worktree", "add", "feat/x", "--repo", "app", "--repo", "plain", cwd=ws)
        self.assertEqual(self.log.read_text().splitlines(),
                         [f"setup {ws / 'feat-x' / 'app'}", f"setup {ws / 'feat-x' / 'plain'}"])

    def test_epc_worktree_add_names_gits_worktree_after_the_branch_folder(self):
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        self.epc("worktree", "add", "feat/x", cwd=ws)
        admin = primary / ".git" / "worktrees" / "feat-x"
        self.assertTrue(admin.is_dir())
        self.assertEqual(Path((admin / "gitdir").read_text().strip()), ws / "feat-x" / "app" / ".git")
        self.assertEqual(sorted(p.name for p in (primary / ".git" / "worktrees").iterdir()), ["feat-x"])

    def test_a_failing_setup_leaves_the_worktree_in_place_and_exits_non_zero(self):
        self.epc("clone", self.remote("app", setup='test "$(basename "$(dirname "$PWD")")" = main'), "ws",
                 cwd=self.outside)
        stderr = self.refused("feat/x", cwd=self.ws)
        feature = self.ws / "feat-x" / "app"
        self.assertIn(f"checkout.setup exited 1 in {feature}", stderr)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")

    def test_epc_worktree_add_without_repo_takes_the_repo_holding_the_current_directory_and_refuses_at_the_root_of_a_workspace_of_several_repos(self):
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", cwd=ws / "main" / "lib")
        self.assertEqual(sorted(p.name for p in (ws / "feat-x").iterdir()), ["lib"])
        self.assertEqual(self.refused("feat/y", cwd=ws),
                         "epc worktree add: takes --repo <name> outside a checkout of a workspace of several "
                         "repos: app, lib\n")
        self.assertFalse((ws / "feat-y").exists())

    def test_epc_worktree_add_refuses_an_existing_branch_checked_out_in_another_worktree_before_adding_any(self):
        ws = self.workspace("app", "lib")
        lib = ws / "main" / "lib"
        git("branch", "feat/x", cwd=lib)
        git("-c", "core.hooksPath=/dev/null", "worktree", "add", "-q", ws / "feat-y" / "lib", "feat/x", cwd=lib)
        self.assertEqual(self.refused("feat/x", "--repo", "app", "--repo", "lib", cwd=ws),
                         f"epc worktree add: feat/x of lib is checked out in {ws / 'feat-y' / 'lib'}\n")
        self.assertFalse((ws / "feat-x").exists())

    def test_epc_worktree_add_of_an_existing_branch_writes_its_plan_and_a_base_it_lacks_and_refuses_another_base(self):
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("branch", "feat/x", cwd=primary)
        self.epc("worktree", "add", "feat/x", "--base", "main", "--plan", "plans/01-x.md", cwd=ws)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", primary), "main")
        self.assertEqual(self.branch_config("branch.feat/x.epicyclePlan", primary), "plans/01-x.md")
        git("branch", "feat/y", cwd=primary)
        git("config", "branch.feat/y.epicycleBase", "feat/x", cwd=primary)
        self.assertEqual(self.refused("feat/y", "--base", "main", cwd=ws),
                         "epc worktree add: feat/y of app holds the base feat/x; it keeps it\n")
        self.assertFalse((ws / "feat-y").exists())

    def test_a_later_epc_worktree_add_of_another_repo_takes_the_features_base_and_plan(self):
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", "--plan", "plans/01-x.md", cwd=ws)
        self.epc("worktree", "add", "feat/y", "--repo", "app", "--base", "feat/x", cwd=ws)
        self.epc("worktree", "add", "feat/y", "--repo", "lib", cwd=ws)
        self.epc("worktree", "add", "feat/x", "--repo", "lib", cwd=ws)
        lib = ws / "main" / "lib"
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", lib), "main")
        self.assertEqual(self.branch_config("branch.feat/x.epicyclePlan", lib), "plans/01-x.md")
        # lib held no feat/x when feat/y joined it: its base is the default branch.
        self.assertEqual(self.branch_config("branch.feat/y.epicycleBase", lib), "main")

    def test_epc_worktree_add_base_starts_from_origins_branch_of_that_name(self):
        ws = self.workspace("app")
        tip = self.push_commit("app")
        self.epc("worktree", "add", "feat/x", "--base", "main", cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat-x" / "app"), tip)
        self.assertNotEqual(self.head("main", ws / "main" / "app"), tip)

    def test_epc_worktree_add_takes_a_base_branch_only_origin_holds_given_or_held_by_another_repo(self):
        ws = self.workspace("app", "lib")
        tip = self.push_commit("lib", "feat/w")
        git("branch", "feat/w", cwd=ws / "main" / "app")
        self.epc("worktree", "add", "feat/y", "--repo", "app", "--base", "feat/w", cwd=ws)
        self.epc("worktree", "add", "feat/y", "--repo", "lib", cwd=ws)
        self.epc("worktree", "add", "feat/z", "--repo", "lib", "--base", "feat/w", cwd=ws)
        lib = ws / "main" / "lib"
        for branch in ("feat/y", "feat/z"):
            with self.subTest(branch=branch):
                self.assertEqual(self.branch_config(f"branch.{branch}.epicycleBase", lib), "feat/w")
                self.assertEqual(self.head(branch, lib), tip)

    def test_epc_worktree_add_starts_a_stacked_feature_from_its_local_parent_ahead_of_origin(self):
        ws = self.workspace("app")
        self.push_commit("app", "feat/w")
        primary = ws / "main" / "app"
        git("fetch", "-q", "origin", cwd=primary)
        git("branch", "feat/w", "origin/feat/w", cwd=primary)
        git("-c", "core.hooksPath=/dev/null", "worktree", "add", "-q", ws / "feat-w" / "app", "feat/w", cwd=primary)
        (ws / "feat-w" / "app" / "local.txt").write_text("local\n")
        git("add", "-A", cwd=ws / "feat-w" / "app")
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: local", cwd=ws / "feat-w" / "app")
        self.epc("worktree", "add", "feat/y", "--base", "feat/w", cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat-y" / "app"), self.head("feat/w", primary))

    def test_epc_worktree_add_refuses_a_worktree_name_git_already_holds(self):
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x-1", cwd=ws)
        self.epc("worktree", "add", "feat/x", cwd=ws)
        stderr = self.refused("--task", "1", "feat/x", cwd=ws / "feat-x" / "app")
        self.assertIn(f"git's worktree name feat-x-1 is taken in {ws / 'main' / 'app'} by {ws / 'feat-x-1' / 'app'}",
                      stderr)
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_worktree_add_outside_a_workspace_refuses_naming_epc_convert(self):
        self.assertEqual(self.refused("feat/x", cwd=self.outside),
                         "epc worktree add: runs inside a workspace; make one of this checkout: epc convert\n")


class WorktreeRemoveTest(WorktreeTestCase):
    def feature(self, branch="feat/x", *args):
        """A workspace of app holding the feature worktree of branch; the setup log emptied."""
        ws = self.ws if self.ws.exists() else self.workspace("app")
        self.epc("worktree", "add", branch, *args, cwd=ws)
        self.log.unlink()
        return ws, ws / branch.replace("/", "-") / "app"

    def task(self, task="1"):
        """A workspace of app holding feat/x and its task worktree task with a commit; the setup log
        emptied."""
        ws, feature = self.feature()
        self.epc("worktree", "add", "--task", task, "feat/x", cwd=ws)
        self.log.unlink()
        checkout = ws / ".tasks" / "feat-x" / task / "app"
        self.commit(checkout)
        return ws, feature, checkout

    def branches(self, ws):
        return git("branch", "--format=%(refname:short)", cwd=ws / "main" / "app").splitlines()

    def test_epc_worktree_remove_runs_teardown_then_removes_a_feature_worktree_and_its_merged_branch(self):
        ws, feature = self.feature()
        self.commit(feature)
        git("-c", "core.hooksPath=/dev/null", "push", "-q", "origin", "HEAD:main", cwd=feature)
        out = self.epc("worktree", "remove", "feat/x", cwd=ws).stdout
        self.assertIn(f"epc: removed {feature} and its branch feat/x", out)
        self.assertEqual(self.log.read_text().splitlines(), [f"teardown {feature}"])
        self.assertFalse((ws / "feat-x").exists())
        self.assertEqual(self.branches(ws), ["main"])
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=ws / "main" / "app").count("worktree "), 1)

    def test_epc_worktree_remove_removes_a_landed_task_worktree_its_task_branch_and_its_empty_parent_folders(self):
        ws, feature, task = self.task()
        git("switch", "-q", "--detach", "feat/x", cwd=task)
        git("merge", "-q", "--squash", "task/feat/x/1", cwd=task)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: land task 1", cwd=task)
        git("merge", "-q", "--ff-only", self.head("HEAD", task), cwd=feature)
        self.epc("worktree", "remove", "--task", "1", "feat/x", cwd=feature)
        self.assertEqual(self.log.read_text().splitlines(), [f"teardown {task}"])
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])
        self.assertTrue(feature.is_dir())

    def test_epc_worktree_remove_keeps_a_worktree_whose_teardown_fails(self):
        self.epc("clone", self.remote("app", teardown="exit 3"), "ws", cwd=self.outside)
        ws, feature = self.feature()
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn(f"checkout.teardown exited 3 in {feature}: exit 3; the worktree stays", stderr)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")

    def test_epc_worktree_remove_refuses_a_worktree_with_uncommitted_changes(self):
        ws, feature = self.feature()
        (feature / "draft.txt").write_text("draft\n")
        self.assertEqual(self.refused("feat/x", cwd=ws, action="remove"),
                         f"epc worktree remove: {feature} holds uncommitted changes; commit or discard them\n")
        self.assertTrue((feature / "draft.txt").exists())
        self.assertFalse(self.log.exists())

    def test_epc_worktree_remove_refuses_a_feature_branch_holding_unmerged_commits(self):
        ws, feature = self.feature()
        self.commit(feature)
        self.assertEqual(self.refused("feat/x", cwd=ws, action="remove"),
                         "epc worktree remove: feat/x of app holds commits outside origin/main; merge them first\n")
        self.assertEqual(self.branches(ws), ["feat/x", "main"])
        self.assertFalse(self.log.exists())

    def test_epc_worktree_remove_removes_a_feature_whose_commits_its_stacked_base_holds(self):
        ws, parent = self.feature()
        ws, child = self.feature("feat/y", "--base", "feat/x")
        self.commit(child)
        self.assertIn("origin/main and its base feat/x",
                      self.refused("feat/y", cwd=ws, action="remove"))
        git("merge", "-q", "--ff-only", "feat/y", cwd=parent)
        self.epc("worktree", "remove", "feat/y", cwd=ws)
        self.assertFalse((ws / "feat-y").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_epc_worktree_remove_leaves_no_epicycle_key_of_the_features_branch_in_git_config(self):
        ws, _ = self.feature("feat/x", "--plan", "plans/01-x.md")
        self.epc("worktree", "remove", "feat/x", cwd=ws)
        listed = run("git", "config", "--get-regexp", r"^branch\.", cwd=ws / "main" / "app", env=self.env,
                     check=False).stdout
        self.assertNotIn("epicycle", listed)

    def test_epc_worktree_remove_refuses_a_task_that_has_yet_to_land(self):
        ws, feature, task = self.task()
        self.assertEqual(self.refused("--task", "1", "feat/x", cwd=ws, action="remove"),
                         "epc worktree remove: task 1 of app has yet to land: its HEAD sits outside feat/x\n")
        self.assertTrue(task.is_dir())
        self.assertIn("task/feat/x/1", self.branches(ws))

    def test_epc_worktree_remove_refuses_a_feature_holding_task_worktrees_naming_each(self):
        ws, feature, task = self.task()
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertEqual(stderr, f"epc worktree remove: feat/x holds the task worktrees {task}; remove each first: "
                                 "epc worktree remove --task <task> feat/x\n")
        self.assertTrue(feature.is_dir())
        self.assertFalse(self.log.exists())

    def test_epc_worktree_remove_refuses_a_task_detached_at_its_feature_whose_branch_has_yet_to_land(self):
        ws, _, task = self.task()
        git("switch", "-q", "--detach", "feat/x", cwd=task)
        self.assertEqual(self.refused("--task", "1", "feat/x", cwd=ws, action="remove"),
                         "epc worktree remove: task 1 of app has yet to land: task/feat/x/1 holds changes outside "
                         "feat/x\n")
        self.assertTrue(task.is_dir())
        self.assertIn("task/feat/x/1", self.branches(ws))

    def test_epc_worktree_remove_refuses_a_feature_whose_task_folder_was_deleted_by_hand(self):
        ws, feature, task = self.task()
        shutil.rmtree(task.parent)
        self.assertEqual(self.refused("feat/x", cwd=ws, action="remove"),
                         f"epc worktree remove: feat/x holds the task worktrees {task}; remove each first: "
                         "epc worktree remove --task <task> feat/x\n")
        self.assertTrue(feature.is_dir())
        self.assertIn("task/feat/x/1", self.branches(ws))

    def test_epc_worktree_remove_refuses_a_locked_worktree_before_any_teardown(self):
        ws, feature = self.feature()
        git("worktree", "lock", feature, cwd=ws / "main" / "app")
        self.assertIn(f"git holds {feature} locked", self.refused("feat/x", cwd=ws, action="remove"))
        self.assertFalse(self.log.exists())

    def test_epc_worktree_remove_names_the_refusal_of_every_repo(self):
        self.workspace("app", "lib")
        ws, _ = self.feature("feat/x", "--repo", "app", "--repo", "lib")
        for repo in ("app", "lib"):
            (ws / "feat-x" / repo / "draft.txt").write_text("draft\n")
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        for repo in ("app", "lib"):
            with self.subTest(repo=repo):
                self.assertIn(f"{ws / 'feat-x' / repo} holds uncommitted changes", stderr)

    def test_epc_worktree_remove_outside_a_workspace_refuses_naming_epc_convert(self):
        self.assertEqual(self.refused("feat/x", cwd=self.outside, action="remove"),
                         "epc worktree remove: runs inside a workspace; make one of this checkout: epc convert\n")


if __name__ == "__main__":
    unittest.main()
