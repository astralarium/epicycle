"""epc task finish's commit and push, and epc feature merge and check."""

from __future__ import annotations

import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import test_worktree
from test_epicycle import ROOT
from test_epicycle import git
from test_epicycle import run
from test_tracking import HostCase
from test_worktree import WorktreeTestCase
from test_worktree import unannounced

sys.path.insert(0, str(ROOT / "lib"))
from hoststub import HOOKLESS  # noqa: E402
from hoststub import METHODS  # noqa: E402
from hoststub import HostStub  # noqa: E402
from hoststub import land  # noqa: E402

from epicycle import config  # noqa: E402
from epicycle import feature  # noqa: E402
from epicycle import items  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import lock  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import review  # noqa: E402
from epicycle import tracking  # noqa: E402
from epicycle import worktree  # noqa: E402
from epicycle.git import Failure  # noqa: E402


def setUpModule() -> None:
    test_worktree.setUpModule()


def tearDownModule() -> None:
    test_worktree.tearDownModule()


class FinishingTest(unittest.TestCase):
    def test_a_file_system_without_locks_is_named_by_the_folder_on_it(self) -> None:
        folder = Path(tempfile.mkdtemp(dir=test_worktree.TMP))
        refused = lock.Refusal("cannot lock")
        with (
            mock.patch.object(feature.layout, "path", return_value=folder),
            mock.patch.object(feature, "live_record", return_value=folder),
            mock.patch.object(lock, "try_lock", side_effect=refused),
            self.assertRaises(Failure) as caught,
            feature.finishing(layout.Workspace(folder, {}), "app", "feat/x", "app#1.1", "rerun"),
        ):
            pass
        self.assertIn(str(folder), str(caught.exception))
        self.assertNotIn("EPICYCLE_CACHE", str(caught.exception))


class TaskFinishWorktreeTest(WorktreeTestCase):
    def finish(
        self, *args: str, cwd: Path | None = None, ok: bool = True
    ) -> subprocess.CompletedProcess[str]:
        result = self.epc("task", "finish", *args, cwd=cwd or self.ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result

    def message(self, rev: str, cwd: Path) -> str:
        return git("log", "-1", "--format=%B", rev, cwd=cwd)

    def lines_task(self, blank: int | None = None) -> tuple[Path, Path, Path]:
        ws, feature = self.feature()
        (feature / "lines.txt").write_text(
            "".join("\n" if n == blank else f"line {n}\n" for n in range(1, 11))
        )
        git("add", "-A", cwd=feature)
        git("commit", "-qm", "feat: add lines", cwd=feature)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        return ws, feature, ws / ".tasks" / "feat/x" / "app-1.1" / "app"

    def edit(self, checkout: Path, line: int, text: str, amend: bool = False) -> None:
        lines = (checkout / "lines.txt").read_text().splitlines()
        lines[line - 1] = text
        (checkout / "lines.txt").write_text("\n".join(lines) + "\n")
        git(
            "commit",
            "-qa",
            *(["--amend"] if amend else []),
            "-m",
            f"feat: set line {line}",
            cwd=checkout,
        )

    def unchanged(self, ws: Path, task: str, checkout: Path, head: str, stderr: str) -> None:
        self.assertEqual(self.head("feat/x", ws / "main" / "app"), head)
        self.assertEqual(
            git("branch", "--show-current", cwd=checkout), f"task/feat/x/{task.replace('#', '-')}"
        )
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")
        self.assertIn(
            f"merge feat/x into task/feat/x/{task.replace('#', '-')} in {checkout}", stderr
        )
        self.assertIn(f"run `epc task finish {task} feat/x -m <message>` again", stderr)

    def test_epc_task_finish_adds_a_task_as_one_pushed_commit_and_removes_the_task(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.commit(checkout, "more.txt")
        head = self.head("HEAD", feature)
        primary = ws / "main" / "app"
        self.assertEqual(self.branch_config("branch.feat/x.remote", primary), "")
        self.finish("app#1.1", "-m", "feat: land the work", cwd=checkout)
        with self.subTest("one commit on the feature branch with its Task trailer"):
            self.assertEqual(self.head("HEAD~", feature), head)
            self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
            self.assertEqual(
                git("diff", "--name-only", "HEAD~", "HEAD", cwd=feature).splitlines(),
                ["more.txt", "work.txt"],
            )
            self.assertEqual(git("status", "--porcelain", cwd=feature), "")
        with self.subTest("the branch is pushed and the task worktree and its branch are removed"):
            self.assertEqual(
                git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
            )
            self.assertEqual(self.log.read_text().splitlines(), [f"teardown {checkout}"])
            self.assertFalse((ws / ".tasks").exists())
            self.assertEqual(self.branches(ws), ["feat/x", "main"])
        with self.subTest("the feature branch's upstream is origin's branch"):
            self.assertEqual(self.branch_config("branch.feat/x.remote", primary), "origin")
            self.assertEqual(
                self.branch_config("branch.feat/x.merge", primary), "refs/heads/feat/x"
            )
            self.assertEqual(
                git("rev-parse", "--abbrev-ref", "feat/x@{upstream}", cwd=primary), "origin/feat/x"
            )
            self.assertEqual(self.head("origin/feat/x", primary), self.head("feat/x", primary))

    def refused_for_a_term(
        self, ws: Path, feature: Path, checkout: Path, name: str, waiting: bool = False
    ) -> None:
        """Refuses a term in a file, then in the message, following each fix to a finish."""
        self.private_terms(ws, "acme")
        self.commit(checkout, "Acme-client.txt")
        head, work = self.head("HEAD", feature), self.head("HEAD", checkout)

        def refused(message: str, place: str) -> None:
            stderr = self.finish(f"{name}#1.1", "feat/x", "-m", message, ok=False).stderr
            self.assertIn(place, stderr)
            self.assertIn("'acme'", stderr)
            self.assertIn(f"files in {checkout} and commit there, or out of the -m message", stderr)
            self.assertIn(f"epc task finish {name}#1.1", stderr)
            self.assertEqual(self.head("feat/x", ws / "main" / name), head)

        refused("feat: work", "the file name 'Acme-client.txt' in ")
        self.assertEqual(self.head("HEAD", checkout), work)
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")
        (checkout / "Acme-client.txt").unlink()
        self.commit(checkout, "client.txt")
        refused("feat: work for Acme", "the message of ")
        result = self.finish(f"{name}#1.1", "feat/x", "-m", "feat: work", ok=not waiting)
        self.assertNotIn("private term", result.stderr)
        self.assertNotEqual(self.head("feat/x", ws / "main" / name), head)

    def test_epc_task_finish_refuses_a_private_term_and_passes_once_each_fix_is_followed(
        self,
    ) -> None:
        self.held_then_refused(*self.task())

    def held_then_refused(
        self, ws: Path, feature: Path, checkout: Path, waiting: bool = False
    ) -> None:
        """Refuses a term the feature holds already, then, rewritten, the task's own."""
        self.private_terms(ws, "acme")
        self.commit(feature, "acme.txt")
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: work", ok=False).stderr
        self.assertIn("ask the user to rewrite that commit", stderr)
        self.assertNotIn(str(checkout), stderr)
        self.rewritten(feature)
        self.refused_for_a_term(ws, feature, checkout, "app", waiting)

    def test_epc_task_finish_refuses_a_private_term_in_a_repo_without_epicycle_json(
        self,
    ) -> None:
        ws, feature, checkout = self.plain_task()
        self.refused_for_a_term(ws, feature, checkout, "plain")
        with self.subTest("a finish run again pushes no term committed on the feature since"):
            self.commit(feature, "acme.txt")
            held = git("rev-parse", "feat/x", cwd=self.dir / "plain.git")
            stderr = self.finish("plain#1.1", "feat/x", ok=False).stderr
            self.assertIn("the file name 'acme.txt' in ", stderr)
            self.assertIn("ask the user to rewrite that commit", stderr)
            self.assertEqual(git("rev-parse", "feat/x", cwd=self.dir / "plain.git"), held)
            self.rewritten(feature)
            self.finish("plain#1.1", "feat/x")
            self.assertEqual(
                git("rev-parse", "feat/x", cwd=self.dir / "plain.git"), self.head("HEAD", feature)
            )

    def test_epc_task_finish_refuses_a_private_term_where_the_push_waits_for_a_writer(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.waiting_writer(ws)
        self.held_then_refused(ws, feature, checkout, waiting=True)

    def test_without_origin_epc_task_finish_passes_a_term_the_feature_holds_and_refuses_a_new_one(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        git("remote", "remove", "origin", cwd=ws / "main" / "app")
        self.commit(feature, "acme.txt")
        self.refused_for_a_term(ws, feature, checkout, "app")

    def kept(self, ws: Path, feature: Path, checkout: Path, head: str) -> None:
        self.assertEqual(self.head("feat/x", ws / "main" / "app"), head)
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1")
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")
        self.assertIn("task/feat/x/app-1.1", self.branches(ws))

    def test_epc_task_finish_fast_forwards_a_feature_branch_behind_origin_and_commits_onto_origins_head(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        moved = self.advance()
        out = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stdout
        self.assertIn(
            f"git -C {feature} merge -q --ff-only --no-overwrite-ignore refs/remotes/origin/feat/x",
            out,
        )
        self.assertEqual(self.head("HEAD~", feature), moved)
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )
        self.assertEqual(git("diff", "--name-only", "HEAD~", "HEAD", cwd=feature), "work.txt")

    def test_epc_task_finish_pushes_the_task_commit_before_the_local_feature_branch_moves(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        head, seen = self.head("HEAD", feature), self.dir / "seen"
        hook = self.dir / "app.git" / "hooks" / "pre-receive"
        hook.write_text(
            f'#!/bin/sh\nenv -i PATH="$PATH" git -C "{ws / "main" / "app"}" rev-parse refs/heads/feat/x '
            f'>"{seen}"\n'
        )
        hook.chmod(0o755)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(seen.read_text().strip(), head)
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )

    def test_epc_task_finish_rebuilds_once_onto_origins_head_where_origins_feature_branch_moves_during_the_build_the_kits_pre_push_hook_refusing_the_first_push(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        self.checking(checkout, self.mover(1))
        out = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stdout
        self.assertIn("epc: origin/feat/x moved: ", out)
        self.assertIn(
            "pre-push: refusing a non-fast-forward update of refs/heads/feat/x on origin", out
        )
        self.assertIn("; building the task again onto its new head\n", out)
        self.assertEqual(self.message("HEAD~", feature).strip(), "feat: move 0")
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_task_finish_fails_where_origins_feature_branch_moves_again_after_the_rebuild_keeping_the_task_worktree_its_branch_and_the_feature_branch(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        self.checking(checkout, self.mover(2))
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn("epc task finish: origin/feat/x moved again after the rebuild: ", stderr)
        self.assertIn("; feat/x stays at ", stderr)
        self.assertIn("run `epc task finish app#1.1 feat/x -m <message>` again", stderr)
        self.assertEqual(self.message("feat/x", feature).strip(), "feat: move 0")
        self.kept(ws, feature, checkout, self.head("feat/x", feature))
        self.assertEqual(
            git("log", "-1", "--format=%s", "feat/x", cwd=self.dir / "app.git"), "feat: move 1"
        )

    def test_epc_task_finish_keeps_the_task_worktree_its_branch_and_the_feature_branch_where_origin_refuses_the_push_naming_the_fix_in_one_line(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        head = self.head("HEAD", feature)
        self.deny_pushes(self.dir / "app.git")
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn("the remote refuses every push", stderr)
        self.assertIn(
            "feat/x and the task stay as they were: once origin takes the push, run "
            "`epc task finish app#1.1 feat/x -m <message>` again",
            stderr,
        )
        self.kept(ws, feature, checkout, head)

    def test_epc_task_finish_with_the_feature_branch_ahead_of_origins_names_the_fix_of_a_refused_push_without_a_rebuild(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        self.commit(feature, "local.txt")
        head = self.head("HEAD", feature)
        self.deny_pushes(self.dir / "app.git")
        result = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False)
        self.assertNotIn("building the task again", result.stdout)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(
            "feat/x and the task stay as they were: once origin takes the push, run "
            "`epc task finish app#1.1 feat/x -m <message>` again",
            result.stderr,
        )
        self.kept(ws, feature, checkout, head)

    def test_epc_task_finish_whose_feature_worktree_blocks_the_fast_forward_after_the_push_names_the_cause_and_finishes_on_its_rerun(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        once = self.dir / "once"
        self.checking(checkout, f"[ -e {once} ] || {{ touch {once}; echo x >{feature}/work.txt; }}")
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        commit = git("rev-parse", "feat/x", cwd=self.dir / "app.git")
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn(
            f"; origin/feat/x has the commit {commit[:12]}, but feat/x is still behind origin/feat/x: ask the "
            f"user to clear what blocks the fast-forward in {feature}, then run `epc task finish app#1.1 feat/x`\n",
            stderr,
        )
        self.assertNotIn("diverged", stderr)
        self.assertEqual(self.head("HEAD", feature), head)
        (feature / "work.txt").unlink()
        self.finish("app#1.1", "feat/x")
        self.assertEqual(self.head("HEAD", feature), commit)
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_epc_task_finish_stopping_past_its_push_keeps_the_worktree_at_the_commit_and_finishes_on_rerun(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        away = feature.parent / "app.away"
        hook = self.dir / "app.git" / "hooks" / "post-receive"
        hook.write_text(f'#!/bin/sh\nmv "{feature}" "{away}"\n')
        hook.chmod(0o755)
        result = self.epc(
            "task", "finish", "app#1.1", "feat/x", "-m", "feat: land the work", cwd=ws, check=False
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        commit = git("rev-parse", "feat/x", cwd=self.dir / "app.git")
        self.assertEqual(self.head("HEAD", checkout), commit)
        hook.unlink()
        away.rename(feature)
        self.finish("app#1.1", "feat/x")
        self.assertEqual(self.head("HEAD", feature), commit)
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_epc_task_finish_finds_its_commit_on_origin_by_its_change_with_the_worktree_back_on_its_branch(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        primary, head = ws / "main" / "app", self.head("HEAD", feature)
        away = feature.parent / "app.away"
        hook = self.dir / "app.git" / "hooks" / "post-receive"
        hook.write_text(f'#!/bin/sh\nmv "{feature}" "{away}"\n')
        hook.chmod(0o755)
        self.epc(
            "task", "finish", "app#1.1", "feat/x", "-m", "feat: land the work", cwd=ws, check=False
        )
        commit = git("rev-parse", "feat/x", cwd=self.dir / "app.git")
        hook.unlink()
        away.rename(feature)
        git("switch", "-q", "task/feat/x/app-1.1", cwd=checkout)
        git("update-ref", "-d", "refs/remotes/origin/feat/x", cwd=primary)
        self.assertEqual(self.head("feat/x", primary), head)
        out = self.finish("app#1.1", "feat/x").stdout
        self.assertIn(f"epc: task app#1.1 is on feat/x as {commit[:12]} already", out)
        self.assertEqual(self.head("HEAD", feature), commit)
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_epc_task_finish_leaves_another_workspaces_commit_of_its_task_on_origin_and_adds_its_own(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        clone = self.scratch()
        git("checkout", "-q", "feat/x", cwd=clone)
        (clone / "other.txt").write_text("other\n")
        git("add", "-A", cwd=clone)
        git(
            "commit",
            "-qm",
            "feat: land elsewhere",
            "-m",
            "Task: #1.1",
            cwd=clone,
        )
        git("push", "-q", "origin", "feat/x", cwd=clone)
        theirs = self.head("HEAD", clone)
        git("fetch", "-q", "origin", cwd=ws / "main" / "app")
        out = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stdout
        self.assertNotIn("already", out)
        self.assertEqual(self.head("HEAD~", feature), theirs)
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )

    def test_epc_task_finish_refuses_a_feature_branch_diverged_from_origins_naming_the_commits_origin_lacks_and_the_fix_and_keeps_the_task_worktree_and_its_branch(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        self.commit(feature, "local.txt")
        local = self.head("HEAD", feature)
        self.advance()
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        for value in (
            local[:12],
            f"`git -C {ws / 'main' / 'app'} branch feat/x-local feat/x`",
            f"`git -C {feature} reset --keep origin/feat/x`",
        ):
            self.assertIn(value, stderr)
        self.kept(ws, feature, checkout, local)

    def test_epc_task_finish_commits_in_a_repo_without_origin_and_pushes_nothing(self) -> None:
        ws, feature, checkout = self.task()
        git("remote", "remove", "origin", cwd=ws / "main" / "app")
        head = self.head("HEAD", feature)
        out = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stdout
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
        self.assertNotIn(" push ", out)
        self.assertEqual(git("branch", "--list", cwd=self.dir / "app.git"), "* main")
        self.assertFalse((ws / ".tasks").exists())

    def test_a_finish_in_a_session_without_the_app_pushes_a_repo_off_github_as_configured(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.env["EPICYCLE_AGENT"] = "1"
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )

    def commands(self, stderr: str, **values: str) -> list[str]:
        """The commands stderr names, each `<name>` as values gives it."""
        found = re.findall("`([^`]+)`", stderr)
        for name, value in values.items():
            found = [command.replace(f"<{name}>", value) for command in found]
        return found

    def test_work_made_after_the_tasks_commit_reaches_a_new_task_by_the_commands_named(
        self,
    ) -> None:
        commit = "git commit -q"
        add = "echo late >late.txt; git add late.txt; "
        late = f"{add}{commit} -m late"
        side = f"git switch -q -c side HEAD~; {late}; git switch -q -; git merge -q --no-edit side"
        for name, task, moves in (
            ("a commit", "app#1.1", late),
            ("an amended commit", "app#1.1", f"{add}{commit} --amend --no-edit"),
            ("a merge", "app#1.1", side),
            ("an undo", "app#1.1", f"git rm -q work.txt; {commit} -m late"),
            ("a conflict", "app#1.1", f"echo late >>work.txt; {commit} -am late"),
        ):
            with self.subTest(name):
                self.setUp()
                ws, feature, checkout = self.task(task)
                branch, later = f"task/feat/x/{task.replace('#', '-')}", self.dir / "later"
                self.checking(checkout, f"git update-ref refs/heads/{branch} $(cat {later})")
                built = self.head("HEAD", checkout)
                run("sh", "-ec", moves, cwd=checkout, env=self.env)
                moved = self.head("HEAD", checkout)
                later.write_text(moved)
                git("reset", "-q", "--hard", built, cwd=checkout)
                stderr = self.finish(task, "feat/x", "-m", "feat: land the work", ok=False).stderr
                self.assertEqual(self.head(branch, checkout), moved)
                self.assertEqual(self.finish(task, "feat/x", ok=False).stderr, stderr)
                *starts, show, merge, last = self.commands(stderr, branch="feat/y", k="2")
                for command in starts:
                    self.epc(*shlex.split(command)[1:], cwd=ws)
                new = ws / ".tasks/feat/x/app-1.2/app"
                shown = run("sh", "-c", show, cwd=new, env=self.env).stdout
                self.assertIn(
                    "work.txt" if name in ("an undo", "a conflict") else "late.txt", shown
                )
                merged = run("sh", "-c", merge, cwd=new, env=self.env, check=False)
                self.assertEqual(merged.returncode, int(name == "a conflict"), merged.stderr)
                if name == "a conflict":
                    (new / "work.txt").write_text("resolved\n")
                    git("commit", "-qam", "chore: take the late work", cwd=new)
                elif name != "an undo":
                    self.assertTrue((new / "late.txt").exists())
                self.epc(*shlex.split(last)[1:], cwd=ws)
                self.assertFalse(checkout.parent.exists())
                self.assertNotIn(branch, self.branches(ws))
                self.assertTrue(new.exists())

    def test_a_commit_made_during_the_removal_goes_only_once_another_branch_holds_it(self) -> None:
        ws, feature, checkout = self.task()
        self.env["KIT_TEST_TEARDOWN"] = "echo late >late.txt; git add late.txt; git commit -qm late"
        first = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        del self.env["KIT_TEST_TEARDOWN"]
        late = self.head("HEAD", checkout)
        rerun = shlex.split(self.commands(first)[-1])[1:]
        stderr = self.epc(*rerun, cwd=ws, check=False).stderr
        self.assertIn(late[:12], stderr)
        self.assertEqual(self.head("HEAD", checkout), late)
        removal = self.refused("app#1.1", cwd=ws, action="remove")
        self.assertEqual(self.commands(removal), self.commands(stderr))
        # The task branch takes the feature and the commit.
        git("switch", "-q", "task/feat/x/app-1.1", cwd=checkout)
        for command in (("merge", "-q", "feat/x"), ("cherry-pick", late)):
            git(*command, cwd=checkout)
        start, _, merge, last = self.commands(self.finish(*rerun[2:], ok=False).stderr, k="2")
        self.epc(*shlex.split(start)[1:], cwd=ws)
        run("sh", "-c", merge, cwd=ws / ".tasks/feat/x/app-1.2/app", env=self.env)
        self.finish("app#1.2", "feat/x", "-m", "feat: land the late work")
        self.commit(checkout, "later.txt")
        self.assertIn(
            self.head("HEAD", checkout)[:12], self.epc(*rerun, cwd=ws, check=False).stderr
        )
        git("reset", "-q", "--hard", "HEAD~", cwd=checkout)
        self.epc(*shlex.split(last)[1:], cwd=ws)
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual((feature / "late.txt").read_text(), "late\n")

    def test_a_task_commit_of_another_clone_leaves_the_work_a_failed_push_kept(self) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        tip = self.head("HEAD", checkout)
        hook = self.dir / "app.git" / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        args = ("app#1.1", "feat/x", "-m", "feat: land the work")
        self.finish(*args, ok=False)
        hook.unlink()
        clone = self.scratch()
        git("checkout", "-q", "feat/x", cwd=clone)
        (clone / "else.txt").write_text("else\n")
        git("add", "-A", cwd=clone)
        git("commit", "-qm", "feat: land elsewhere", "-m", "Task: #1.1", cwd=clone)
        git("push", "-q", "origin", "feat/x", cwd=clone)
        git("pull", "-q", "--ff-only", "origin", "feat/x", cwd=feature)
        for stderr in (
            self.finish(*args, ok=False).stderr,
            self.refused("app#1.1", cwd=ws, action="remove"),
        ):
            self.assertIn(f"git merge {tip[:12]}", stderr)
            self.assertEqual(self.head("task/feat/x/app-1.1", checkout), tip)
            self.assertTrue((checkout / "work.txt").exists())

    def stopped_at_teardown(self, task: str = "app#1.1", readme: str = "") -> tuple[Path, Path]:
        """(workspace, checkout) once the finish of task landed its commit and kept its worktree,
        on its branch.
        readme: what the task writes to README.md, where given."""
        ws, _, checkout = self.task(task)
        if readme:
            (checkout / "README.md").write_text(readme)
            self.late(checkout)
        self.env["KIT_TEST_TEARDOWN"] = "exit 1"
        self.finish(task, "feat/x", "-m", "feat: land the work", ok=False)
        del self.env["KIT_TEST_TEARDOWN"]
        git("switch", "-q", f"task/feat/x/{checkout.parent.name}", cwd=checkout)
        return ws, checkout

    def late(self, checkout: Path) -> str:
        git("add", "-A", cwd=checkout)
        git("commit", "-qm", "fix: late", cwd=checkout)
        return self.head("HEAD", checkout)

    def test_late_work_that_only_moves_or_indents_a_line_is_named_without_a_record(self) -> None:
        for name, before, after in (
            ("a dedent", "if a:\n    b()\n    c()\n", "if a:\n    b()\nc()\n"),
            ("a moved line", "added\n# app\n", "# app\nadded\n"),
        ):
            with self.subTest(name):
                self.setUp()
                ws, checkout = self.stopped_at_teardown(readme=before)
                record = f"branch.task/feat/x/app-1.1.{worktree.BUILT_KEY}"
                git("config", "--unset", record, cwd=checkout)
                (checkout / "README.md").write_text(after)
                late = self.late(checkout)
                for stderr in (
                    self.finish("app#1.1", "feat/x", ok=False).stderr,
                    self.refused("app#1.1", cwd=ws, action="remove"),
                ):
                    self.assertIn(f"git merge {late[:12]}", stderr)
                self.assertEqual(self.head("task/feat/x/app-1.1", checkout), late)
                git("reset", "-q", "--hard", "HEAD~", cwd=checkout)
                self.finish("app#1.1", "feat/x")
                self.assertFalse(checkout.parent.exists())

    def test_late_work_a_merge_driver_would_leave_out_is_named(self) -> None:
        ws, checkout = self.stopped_at_teardown()
        feature = ws / "feat/x" / "app"
        info = ws / "main" / "app" / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("README.md merge=union\n")
        (feature / "README.md").write_text("# changed\n")
        self.late(feature)
        (checkout / "README.md").write_text("")
        late = self.late(checkout)
        self.assertIn(f"git merge {late[:12]}", self.finish("app#1.1", "feat/x", ok=False).stderr)
        self.assertEqual(self.head("task/feat/x/app-1.1", checkout), late)

    def test_a_late_undo_on_a_task_branch_stays_through_epc_worktree_remove(self) -> None:
        ws, checkout = self.stopped_at_teardown()
        (checkout / "work.txt").unlink()
        late = self.late(checkout)
        git("checkout", "-q", "--detach", "feat/x", cwd=checkout)
        stderr = self.refused("app#1.1", cwd=ws, action="remove")
        self.assertIn(f"git merge {late[:12]}", stderr)
        self.assertEqual(self.head("task/feat/x/app-1.1", checkout), late)

    def test_epc_sync_keeps_a_late_undo_on_the_task_branch_of_a_merged_feature(self) -> None:
        ws, checkout = self.stopped_at_teardown()
        clone = self.scratch()
        git("merge", "-q", "--no-ff", "--no-edit", "origin/feat/x", cwd=clone)
        git("push", "-q", "origin", "main", cwd=clone)
        (checkout / "work.txt").unlink()
        late = self.late(checkout)
        git("checkout", "-q", "--detach", "feat/x", cwd=checkout)
        self.assertIn(f"git merge {late[:12]}", self.epc("sync", cwd=ws).stdout)
        self.assertEqual(self.head("task/feat/x/app-1.1", checkout), late)

    def test_an_undo_made_during_the_removal_stays_beside_an_open_task(self) -> None:
        for undone in ("work.txt", "other.txt"):
            with self.subTest(undone):
                self.setUp()
                ws, feature, checkout = self.task()
                self.epc("task", "start", "app#1.2", "feat/x", cwd=ws)
                # The feature gains a file that the task's branch lacks.
                self.commit(feature, "other.txt")
                undo = f"git rm -q {undone}; git commit -qm undo"
                self.env["KIT_TEST_TEARDOWN"] = undo
                self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False)
                del self.env["KIT_TEST_TEARDOWN"]
                late = self.head("HEAD", checkout)
                stderr = self.finish("app#1.1", "feat/x", ok=False).stderr
                self.assertIn(f"git merge {late[:12]}", stderr)
                self.assertEqual(self.head("HEAD", checkout), late)

    def test_epc_worktree_remove_keeps_a_task_whose_commit_origin_alone_holds(self) -> None:
        ws, feature, checkout = self.task()
        (self.dir / "mine.txt").write_text("mine\n")
        hook = self.dir / "app.git" / "hooks" / "post-receive"
        hook.write_text(f'#!/bin/sh\nmv "{self.dir / "mine.txt"}" "{feature / "work.txt"}"\n')
        hook.chmod(0o755)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False)
        hook.unlink()
        stderr = self.refused("app#1.1", cwd=ws, action="remove")
        self.assertTrue(checkout.is_dir())
        (feature / "work.txt").unlink()
        self.epc(*shlex.split(self.commands(stderr)[-1])[1:], cwd=ws)
        self.assertTrue((feature / "work.txt").exists())
        self.assertFalse(checkout.exists())

    def test_a_rerun_knows_the_pushed_commit_whose_files_the_commit_hook_changed(self) -> None:
        ws, feature, checkout = self.task()
        strip = (
            "sed 's/ *$//' code.py >code.tmp && mv code.tmp code.py && "
            'GIT_INDEX_FILE="$EPICYCLE_CHECK_INDEX" git add code.py'
        )
        self.checking(checkout, {"commit": strip, "task": "true"})
        (checkout / "code.py").write_text("x = 1   \n")
        (checkout / "local.log").write_text("task\n")
        git("add", "-f", "code.py", "local.log", cwd=checkout)
        git(*HOOKLESS, "commit", "-qm", "feat: add code", cwd=checkout)
        (feature / "local.log").write_text("mine\n")
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        (feature / "local.log").unlink()
        self.epc(*shlex.split(self.commands(stderr)[-1])[1:], cwd=ws)
        self.assertEqual((feature / "code.py").read_text(), "x = 1\n")
        self.assertFalse(checkout.parent.exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_a_fast_forward_keeps_an_ignored_file_of_the_feature_worktree(self) -> None:
        ws, feature, checkout = self.task()
        (checkout / "local.log").write_text("task\n")
        git("add", "-f", "local.log", cwd=checkout)
        git("commit", "-qm", "feat: add it", cwd=checkout)
        (feature / "local.log").write_text("mine\n")
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("local.log", stderr)
        self.assertEqual((feature / "local.log").read_text(), "mine\n")
        # A rerun and a merge move the feature to origin's head.
        for command in (("task", "finish", "app#1.1", "feat/x"), ("feature", "merge", "feat/x")):
            with self.subTest(command=command):
                self.assertIn("local.log", self.epc(*command, cwd=ws, check=False).stderr)
                self.assertEqual((feature / "local.log").read_text(), "mine\n")
        (feature / "local.log").unlink()
        self.epc(*shlex.split(self.commands(stderr)[-1])[1:], cwd=ws)
        self.assertEqual((feature / "local.log").read_text(), "task\n")
        self.assertFalse(checkout.exists())

    def test_a_fast_forward_an_ignored_file_blocks_moves_no_feature_without_origin(self) -> None:
        ws, feature, checkout = self.task()
        git("remote", "remove", "origin", cwd=ws / "main" / "app")
        (checkout / "local.log").write_text("task\n")
        git("add", "-f", "local.log", cwd=checkout)
        git("commit", "-qm", "feat: add it", cwd=checkout)
        (feature / "local.log").write_text("mine\n")
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("local.log", stderr)
        self.assertNotIn("moved", stderr)
        self.assertEqual((feature / "local.log").read_text(), "mine\n")
        self.kept(ws, feature, checkout, head)

    def test_a_merge_of_the_base_keeps_an_ignored_file_of_the_feature_worktree(self) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.push_commit("app", path="local.txt")
        (ws / "main" / "app" / ".git" / "info" / "exclude").write_text("local.txt\n")
        (feature / "local.txt").write_text("mine\n")
        stderr = self.refused("feat/x", cwd=ws, action="merge")
        self.assertIn("local.txt", stderr)
        self.assertEqual((feature / "local.txt").read_text(), "mine\n")

    def test_a_check_that_leaves_many_files_names_the_first_and_the_count(self) -> None:
        ws, feature, checkout = self.task()
        self.checking(checkout, "for n in $(seq 100 199); do echo >made$n.txt; done")
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("made100.txt", stderr)
        self.assertIn("92 more", stderr)
        self.assertNotIn("made199.txt", stderr)

    def test_epc_task_finish_removes_the_task_folders_locked_peers(self) -> None:
        self.workspace("app", "lib")
        ws, feature = self.feature("feat/x", "--repo", "app")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        peer = ws / ".tasks" / "feat/x" / "app-1.1" / "lib"
        self.assertTrue(peer.is_dir())
        self.commit(ws / ".tasks" / "feat/x" / "app-1.1" / "app")
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertFalse((ws / ".tasks").exists())
        self.assertNotIn(str(peer), git("worktree", "list", "--porcelain", cwd=ws / "main" / "lib"))

    @staticmethod
    def built(out: list[str]) -> str:
        """The commit the first switch a finish prints goes to."""
        return next(line for line in out if " switch " in line).split()[-1]

    def test_epc_task_finish_prints_each_git_command_that_changes_a_ref_the_index_or_a_worktree(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        tip = self.head("HEAD", checkout)
        out = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stdout.splitlines()
        primary, commit = ws / "main" / "app", self.head("HEAD", feature)
        built = self.built(out)
        self.assertEqual(
            [line for line in out if line.startswith("git ")],
            [
                f"git -C {checkout} switch -q --no-overwrite-ignore --no-recurse-submodules --detach {built}",
                f"git -C {checkout} reset -q --soft {self.head('HEAD~', feature)}",
                f"git -C {checkout} commit -q -m 'feat: land the work' -m 'Task: #1.1'",
                f"git -C {feature} push -q origin {commit}:refs/heads/feat/x",
                f"git -C {feature} merge -q --ff-only --no-overwrite-ignore {commit}",
                f"git -C {primary} worktree remove {checkout}",
                f"git -C {primary} update-ref -d refs/heads/task/feat/x/app-1.1 {tip}",
                f"git -C {primary} config --local --remove-section branch.task/feat/x/app-1.1",
            ],
        )
        (feature / "lines.txt").write_text("".join(f"line {n}\n" for n in range(1, 11)))
        git("add", "-A", cwd=feature)
        git("commit", "-qm", "feat: add lines", cwd=feature)
        self.epc("task", "start", "app#1.2", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.2" / "app"
        self.edit(checkout, 5, "task")
        self.edit(feature, 3, "rewritten", amend=True)
        tip = self.head("HEAD", checkout)
        out = self.finish("app#1.2", "feat/x", "-m", "feat: land more work").stdout.splitlines()
        commit, built = self.head("HEAD", feature), self.built(out)
        self.assertEqual(
            [line for line in out if line.startswith("git ")],
            [
                f"git -C {checkout} switch -q --no-overwrite-ignore --no-recurse-submodules --detach {built}",
                f"git -C {checkout} reset -q --soft {self.head('HEAD~', feature)}",
                f"git -C {checkout} commit -q -m 'feat: land more work' -m 'Task: #1.2'",
                f"git -C {feature} push -q origin {commit}:refs/heads/feat/x",
                f"git -C {feature} merge -q --ff-only --no-overwrite-ignore {commit}",
                f"git -C {primary} worktree remove {checkout}",
                f"git -C {primary} update-ref -d refs/heads/task/feat/x/app-1.2 {tip}",
                f"git -C {primary} config --local --remove-section branch.task/feat/x/app-1.2",
            ],
        )

    def test_epc_task_finish_reapplies_a_task_whose_diff_ends_on_a_blank_context_line(self) -> None:
        ws, feature, checkout = self.lines_task(blank=8)
        self.edit(checkout, 5, "task")
        self.edit(feature, 2, "rewritten", amend=True)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        lines = (feature / "lines.txt").read_text().splitlines()
        self.assertEqual((lines[1], lines[4], lines[7]), ("rewritten", "task", ""))
        self.assertFalse((ws / ".tasks").exists())

    def commit_bytes(self, checkout: Path, name: str, data: bytes, amend: bool = False) -> None:
        (checkout / name).write_bytes(data)
        git("add", "-A", cwd=checkout)
        git(
            "commit",
            "-q",
            *(["--amend"] if amend else []),
            "-m",
            f"feat: set {name}",
            cwd=checkout,
        )

    def test_epc_task_finish_reapplies_a_task_changing_a_file_of_crlf_line_ends(self) -> None:
        ws, feature = self.feature()
        lines = [f"line {n}".encode() for n in range(1, 11)]
        self.commit_bytes(feature, "crlf.txt", b"\r\n".join(lines) + b"\r\n")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.commit_bytes(
            checkout, "crlf.txt", b"\r\n".join(lines[:4] + [b"task"] + lines[5:]) + b"\r\n"
        )
        self.commit_bytes(
            feature,
            "crlf.txt",
            b"\r\n".join(lines[:1] + [b"rewritten"] + lines[2:]) + b"\r\n",
            amend=True,
        )
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(
            (feature / "crlf.txt").read_bytes(),
            b"\r\n".join(lines[:1] + [b"rewritten"] + lines[2:4] + [b"task"] + lines[5:]) + b"\r\n",
        )

    def test_epc_task_finish_commits_a_task_changing_a_file_outside_utf_8(self) -> None:
        ws, feature = self.feature()
        self.commit_bytes(feature, "latin.txt", b"caf\xe9\n")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.commit_bytes(checkout, "latin.txt", b"caf\xe9 cr\xe8me\n")
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual((feature / "latin.txt").read_bytes(), b"caf\xe9 cr\xe8me\n")

    def test_epc_task_finish_takes_a_message_of_any_style_and_adds_the_task_trailer(self) -> None:
        ws, feature, _ = self.task()
        self.finish("app#1.1", "feat/x", "-m", "Land the work.")
        self.assertEqual(self.message("HEAD", feature), "Land the work.\n\nTask: #1.1")

    def test_epc_task_finish_takes_closing_words_in_a_repo_without_its_own_epicycle_json(
        self,
    ) -> None:
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"].update(check="true")
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("feature", "start", "feat/x", cwd=self.ws)
        self.epc("task", "start", "plain#1.1", "feat/x", cwd=self.ws)
        self.commit(self.ws / ".tasks" / "feat/x" / "plain-1.1" / "plain")
        self.finish("plain#1.1", "feat/x", "-m", "Land the work, fixes #7.")
        self.assertEqual(
            self.message("HEAD", self.ws / "feat/x" / "plain"),
            "Land the work, fixes #7.\n\nTask: #1.1",
        )

    def test_epc_task_finish_runs_the_workspace_entrys_check_in_a_repo_without_epicycle_json_and_leaves_the_feature_branch_unchanged_when_it_fails(
        self,
    ) -> None:
        ws, feature, checkout = self.plain_task(check='pwd -P >>"$KIT_TEST_LOG"; exit 3')
        head = self.head("HEAD", feature)
        stderr = self.finish("plain#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn(
            'the check `pwd -P >>"$KIT_TEST_LOG"; exit 3` failed (exit 3); feat/x stays at', stderr
        )
        self.assertIn(
            f"fix the failure in {checkout}, then run `epc task finish plain#1.1 feat/x -m <message>` again",
            stderr,
        )
        self.assertNotIn("merge feat/x into", stderr)
        self.assertEqual(self.log.read_text().splitlines()[-1], str(checkout))
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/plain-1.1")
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")

    def test_epc_task_finish_whose_check_fails_behind_the_feature_branch_names_the_merge(
        self,
    ) -> None:
        ws, feature, checkout = self.plain_task(check="exit 3")
        self.commit(feature, "feature.txt")
        head = self.head("HEAD", feature)
        stderr = self.finish("plain#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn(f"merge feat/x into task/feat/x/plain-1.1 in {checkout}", stderr)
        self.assertIn(f" in {feature}", stderr)
        self.assertIn("run `epc task finish plain#1.1 feat/x -m <message>` again", stderr)
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/plain-1.1")

    def test_epc_task_finish_in_a_repo_without_a_check_warns_and_commits_the_task(self) -> None:
        ws, feature, checkout = self.plain_task()
        head = self.head("HEAD", feature)
        stderr = self.finish("plain#1.1", "feat/x", "-m", "feat: land the work").stderr
        self.assertRegex(
            stderr,
            "epc: warning: plain has no check; .*check.task to the workspace's entry for plain",
        )
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")

    def test_epc_task_finish_in_a_repo_whose_epicycle_json_holds_no_check_warns_and_commits_the_task(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        data = json.loads((checkout / "epicycle.json").read_text())
        del data["check"]
        (checkout / "epicycle.json").write_text(json.dumps(data))
        git("commit", "-qam", "feat: drop the check", cwd=checkout)
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stderr
        self.assertRegex(
            stderr, r"epc: warning: app has no check; .* check\.task to its epicycle\.json\n"
        )
        self.assertEqual(self.head("HEAD~", feature), head)

    def test_a_checkout_holding_check_commit_alone_finishes_with_no_warning_and_passes_the_feature_check(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.checking(checkout, {"commit": "true"})
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stderr
        self.assertNotIn("warning", stderr)
        out = self.epc("feature", "check", "feat/x", cwd=ws).stdout
        self.assertIn("check.feature", out)
        self.assertEqual(
            self.branch_config("branch.feat/x.epc-checked", ws / "main" / "app"),
            self.head("HEAD", feature),
        )

    def test_a_finish_where_check_feature_is_another_command_leaves_the_feature_check_to_run(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.checking(checkout, {"task": "true", "feature": 'echo feature >>"$KIT_TEST_LOG"'})
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(self.branch_config("branch.feat/x.epc-checked", ws / "main" / "app"), "")
        self.epc("feature", "check", "feat/x", cwd=ws)
        self.assertIn("feature", self.log.read_text().splitlines())

    def test_a_finish_records_its_pass_unless_the_hosts_checks_are_the_full_check(self) -> None:
        ws, feature, checkout = self.task()
        key, primary = "branch.feat/x.epc-checked", ws / "main" / "app"
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        recorded = self.head("HEAD", feature)
        self.assertEqual(self.branch_config(key, primary), recorded)
        self.epc("task", "start", "app#1.2", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.2" / "app"
        (checkout / ".github" / "workflows").mkdir(parents=True)
        self.commit(checkout, ".github/workflows/ci.yml")
        self.finish("app#1.2", "feat/x", "-m", "feat: add a workflow")
        self.assertEqual(self.branch_config(key, primary), recorded)
        self.epc("task", "start", "app#1.3", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.3" / "app"
        self.checking(checkout, {"task": "true", "feature": "true"})
        self.finish("app#1.3", "feat/x", "-m", "feat: name the full check")
        self.assertEqual(self.branch_config(key, primary), self.head("HEAD", feature))

    def test_a_finish_whose_commit_hook_stages_a_file_records_nothing(self) -> None:
        ws, feature, checkout = self.task()
        stage = 'echo gen >gen.txt && GIT_INDEX_FILE="$EPICYCLE_CHECK_INDEX" git add gen.txt'
        self.checking(checkout, {"commit": stage, "task": "true"})
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(git("show", "HEAD:gen.txt", cwd=feature), "gen")
        self.assertEqual(self.branch_config("branch.feat/x.epc-checked", ws / "main" / "app"), "")

    def test_a_finish_whose_check_the_workspace_entry_names_records_nothing(self) -> None:
        ws, _, _ = self.plain_task(check="true")
        self.finish("plain#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(self.branch_config("branch.feat/x.epc-checked", ws / "main" / "plain"), "")

    def test_a_finish_whose_check_fails_keeps_the_former_record(self) -> None:
        ws, _, checkout = self.task()
        self.checking(checkout, "false")
        git("config", "branch.feat/x.epc-checked", "1" * 40, cwd=ws / "main" / "app")
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False)
        self.assertEqual(
            self.branch_config("branch.feat/x.epc-checked", ws / "main" / "app"), "1" * 40
        )

    def test_epc_task_finish_into_a_detached_feature_worktree_names_git_switch(self) -> None:
        ws, feature, checkout = self.task()
        git("switch", "-q", "--detach", cwd=feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn(f"ask the user to run `git -C {feature} switch feat/x`", stderr)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1")

    def test_epc_task_finish_reapplies_a_task_onto_a_feature_branch_rebased_under_it(self) -> None:
        ws, feature, checkout = self.lines_task()
        self.edit(checkout, 5, "task")
        self.edit(feature, 3, "rewritten", amend=True)
        head = self.head("HEAD", feature)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(git("diff", "--name-only", "HEAD~", "HEAD", cwd=feature), "lines.txt")
        self.assertEqual(
            (feature / "lines.txt").read_text().splitlines()[2:5], ["rewritten", "line 4", "task"]
        )
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_task_finish_reapplies_a_task_holding_a_merge_of_its_feature_onto_the_feature_rewritten_under_it(
        self,
    ) -> None:
        ws, feature, checkout = self.lines_task()
        self.commit(checkout)
        self.commit(feature, "g.txt")
        git("merge", "-q", "--no-edit", "feat/x", cwd=checkout)
        self.commit(checkout, "w2.txt")
        self.edit(feature, 3, "rewritten", amend=True)
        head = self.head("HEAD", feature)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(
            git("diff", "--name-only", "HEAD~", "HEAD", cwd=feature).splitlines(),
            ["w2.txt", "work.txt"],
        )
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_task_finish_refuses_a_reapplied_task_whose_diff_differs_from_the_tasks(
        self,
    ) -> None:
        ws, feature, checkout = self.lines_task()
        self.edit(checkout, 5, "task")
        self.commit(checkout, "more.txt")
        self.edit(feature, 5, "task", amend=True)
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn(
            "the change task/feat/x/app-1.1 makes on feat/x differs from the task's own", stderr
        )
        self.unchanged(ws, "app#1.1", checkout, head, stderr)

    def test_epc_task_finish_refuses_a_task_whose_fork_point_is_lost_where_the_squash_differs_from_the_task(
        self,
    ) -> None:
        ws, feature, _ = self.lines_task()
        self.epc("worktree", "remove", "app#1.1", cwd=ws)
        self.commit(feature, "feature.txt")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.commit(checkout)
        self.edit(feature, 3, "rewritten", amend=True)
        git("reflog", "expire", "--expire=now", "--all", cwd=ws / "main" / "app")
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("differs from the task's own", stderr)
        self.unchanged(ws, "app#1.1", checkout, head, stderr)

    def test_epc_task_finish_refuses_an_empty_message_and_one_that_closes_an_issue_before_any_change(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        result = self.finish("app#1.1", "feat/x", "-m", " \n", ok=False)
        self.assertIn("run `epc task finish app#1.1 feat/x -m <message>`", result.stderr)
        for value in ("cannot read app#1:", "the finish of app#1.1 on feat/x goes on unchecked"):
            self.assertIn(value, result.stdout)
        head, work = self.head("HEAD", feature), self.head("HEAD", checkout)
        message = "feat: land the work\n\nThis fixes #7."
        self.assertIn(
            '"fixes #7"', self.finish("app#1.1", "feat/x", "-m", message, ok=False).stderr
        )
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(self.head("HEAD", checkout), work)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1")

    def test_epc_task_finish_leaves_the_feature_branch_unchanged_when_the_squash_conflicts(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.commit(checkout, "README.md")
        (feature / "README.md").write_text("feature\n")
        git(
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("README.md", stderr)
        self.unchanged(ws, "app#1.1", checkout, head, stderr)

    def test_work_done_during_the_check_of_a_finish_stands_in_the_task_worktree_and_refuses_it(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        head = self.head("HEAD", feature)
        commit = "git commit -qm 'feat: mine'"
        several = (
            "echo edited >>README.md; echo new >new.txt; "
            f"echo mine >mine.txt; git add mine.txt; {commit} mine.txt"
        )
        cases = (
            (f"{several}; exit 1", {"README.md", "new.txt", "mine.txt"}),
            (several, {"README.md", "new.txt", "mine.txt"}),
            ("echo again >>work.txt; git add work.txt", {"work.txt"}),
        )
        for check, paths in cases:
            with self.subTest(check):
                self.checking(checkout, check)
                task = self.head("HEAD", checkout)
                args = ("app#1.1", "feat/x", "-m", "feat: land the work")
                stderr = self.finish(*args, ok=False).stderr
                self.assertEqual(len(stderr.splitlines()), 1, stderr)
                for path in paths:
                    self.assertIn(path, stderr)
                self.assertEqual(self.head("task/feat/x/app-1.1", checkout), task)
                self.assertEqual(
                    git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1"
                )
                status = git("status", "--porcelain", cwd=checkout).splitlines()
                self.assertEqual({line.split()[-1] for line in status}, paths)
                if "mine.txt" in paths:
                    self.assertEqual((checkout / "README.md").read_text(), "# app\nedited\n")
                    self.assertEqual((checkout / "mine.txt").read_text(), "mine\n")
                    found = git("log", "-g", "--format=%H %s", "HEAD", cwd=checkout).splitlines()
                    mine = next(line.split()[0] for line in found if line.endswith("feat: mine"))
                    self.assertIn(mine[:12], stderr)
                self.assertEqual(self.head("HEAD", feature), head)
                self.assertEqual(self.head("feat/x", self.dir / "app.git"), head)
                git("reset", "-q", "--hard", cwd=checkout)
                git("clean", "-qfd", cwd=checkout)

    def test_a_finish_whose_switch_an_ignored_file_blocks_leaves_the_file_and_the_task_branch(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        (feature / "notes.log").write_text("the feature's\n")
        git("add", "-f", "notes.log", cwd=feature)
        git("commit", "-qm", "feat: notes", cwd=feature)
        (checkout / "notes.log").write_text("mine\n")
        head, task = self.head("HEAD", feature), self.head("HEAD", checkout)
        args = ("app#1.1", "feat/x", "-m", "feat: land the work")
        stderr = self.finish(*args, ok=False).stderr
        self.assertIn("notes.log", stderr)
        self.assertIn(f"move those files in {checkout}", stderr)
        self.assertEqual((checkout / "notes.log").read_text(), "mine\n")
        self.assertEqual(self.head("HEAD", checkout), task)
        self.kept(ws, feature, checkout, head)

    def test_the_commands_a_refused_return_prints_bring_the_work_to_the_task_branch(self) -> None:
        ws, feature, checkout = self.lines_task()
        self.commit(checkout)
        once = shlex.quote(str(self.dir / "once"))
        self.checking(checkout, f"mkdir {once} 2>/dev/null && echo mine >>lines.txt; true")
        # The file differs on the feature, so git refuses to carry its edit to the task branch.
        self.edit(feature, 2, "feature")
        args = ("app#1.1", "feat/x", "-m", "feat: land the work")
        refused = self.finish(*args, ok=False).stderr
        self.assertIn("lines.txt", refused)
        self.assertEqual((checkout / "lines.txt").read_text().splitlines()[-1], "mine")
        git("commit", "-qam", "feat: mine", cwd=checkout)
        mine = self.head("HEAD", checkout)
        stderr = self.finish(*args, ok=False).stderr
        commands = re.findall(r"`(git -C [^`]+)`", stderr)
        self.assertIn("cherry-pick", commands[-1])
        self.assertEqual(
            commands,
            [
                command.replace("<commit>", mine[:12])
                for command in re.findall(r"`(git -C [^`]+)`", refused)
            ],
        )
        for command in commands:
            run("sh", "-c", command, cwd=self.ws, env=self.env)
        self.finish(*args)
        lines = (feature / "lines.txt").read_text().splitlines()
        self.assertEqual((lines[1], lines[-1]), ("feature", "mine"))
        self.assertEqual((feature / "work.txt").read_text(), "work.txt\n")

    def test_a_return_an_ignored_file_blocks_prints_a_switch_that_keeps_the_file(self) -> None:
        ws, feature = self.feature()
        self.commit(feature, "out.txt")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.commit(checkout)
        self.checking(checkout, "echo mine >out.txt; exit 1")
        git("rm", "-q", "out.txt", cwd=feature)
        (feature / ".gitignore").write_text("*.log\nout.txt\n")
        git("commit", "-qam", "feat: ignore it", cwd=feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("out.txt", stderr)
        command = re.findall(r"`(git -C [^`]+)`", stderr)[0]
        refused = run("sh", "-c", command, cwd=self.ws, env=self.env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual((checkout / "out.txt").read_text(), "mine\n")
        (checkout / "out.txt").rename(self.dir / "out.txt")
        run("sh", "-c", command, cwd=self.ws, env=self.env)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1")

    def test_a_task_beside_a_submodule_its_feature_moved_lands_and_keeps_the_submodules_files(
        self,
    ) -> None:
        local = ("-c", "protocol.file.allow=always")
        library = self.dir / "library"
        run("git", "init", "-q", "-b", "main", library, cwd=self.dir)
        self.commit(library, "a.txt")
        old = self.head("HEAD", library)
        ws, feature = self.feature()
        git(*local, "submodule", "--quiet", "add", str(library), "sub", cwd=feature)
        git("commit", "-qm", "feat: add the submodule", cwd=feature)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        git(*local, "submodule", "--quiet", "update", "--init", cwd=checkout)
        self.commit(checkout)
        self.commit(feature / "sub", "b.txt")
        git("commit", "-qam", "feat: move the submodule", cwd=feature)
        new = self.head("HEAD", feature / "sub")
        args = ("app#1.1", "feat/x", "-m", "feat: land the work")
        with self.subTest("a gitlink staged during the check"):
            self.checking(checkout, f"git update-index --cacheinfo 160000,{'1' * 40},sub")
            self.assertIn("sub changed during the check", self.finish(*args, ok=False).stderr)
            git("update-index", "--cacheinfo", f"160000,{new},sub", cwd=checkout)
            git("switch", "-q", "task/feat/x/app-1.1", cwd=checkout)
        self.checking(checkout, "echo edited >>sub/a.txt")
        for key, value in (("submodule.recurse", "true"), ("push.recurseSubmodules", "no")):
            git("config", key, value, cwd=ws / "main" / "app")
        # The removal then keeps the worktree for the edit in its submodule.
        self.assertIn("uncommitted changes", self.finish(*args, ok=False).stderr)
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
        self.assertEqual(self.head("HEAD:sub", feature), new)
        self.assertEqual(self.head("HEAD", checkout / "sub"), old)
        self.assertEqual((checkout / "sub" / "a.txt").read_text(), "a.txt\nedited\n")

    def test_an_index_locked_after_the_check_fails_the_finish_with_gits_message(self) -> None:
        ws, feature, checkout = self.task()
        self.checking(checkout, 'touch "$(git rev-parse --git-path index.lock)"')
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("write-tree", stderr)
        self.assertIn("index.lock", stderr)
        self.assertEqual(self.head("HEAD", feature), head)

    def test_a_hook_that_changes_the_files_or_commits_during_the_finish_refuses_it(self) -> None:
        ws, feature, checkout = self.task()
        head = self.head("HEAD", feature)
        hooks_at = Path(git("rev-parse", "--git-path", "hooks", cwd=ws / "main" / "app"))
        hooks_at = ws / "main" / "app" / hooks_at
        once = f'mkdir "{self.dir / "once"}" 2>/dev/null || exit 0\n'
        commit = "git commit -qm 'feat: mine'"
        for name, script in (
            ("post-checkout", "echo loose >loose.txt\n"),
            ("post-commit", f"{once}echo loose >loose.txt; git add loose.txt; {commit}\n"),
        ):
            with self.subTest(name):
                hook = hooks_at / name
                hook.write_text(f"#!/bin/sh\n{script}")
                hook.chmod(0o755)
                args = ("app#1.1", "feat/x", "-m", "feat: land the work")
                result = self.finish(*args, ok=False)
                hook.unlink()
                self.assertIn("loose.txt", result.stderr)
                self.assertEqual("running the check" in result.stdout, name == "post-commit")
                self.assertEqual((checkout / "loose.txt").read_text(), "loose\n")
                self.assertEqual(
                    git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1"
                )
                self.assertEqual(self.head("HEAD", feature), head)
                self.assertEqual(git("branch", "--list", "feat/x", cwd=self.dir / "app.git"), "")
                git("rm", "-qf", "--cached", "--ignore-unmatch", "loose.txt", cwd=checkout)
                (checkout / "loose.txt").unlink()

    def test_a_refused_push_after_a_commit_hook_staged_a_file_leaves_the_task_worktree_clean(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        stage = 'echo gen >gen.txt && GIT_INDEX_FILE="$EPICYCLE_CHECK_INDEX" git add gen.txt'
        self.checking(checkout, {"commit": stage, "task": "true"})
        head = self.head("HEAD", feature)
        self.deny_pushes(self.dir / "app.git")
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False)
        self.kept(ws, feature, checkout, head)

    def test_a_file_staged_during_the_first_push_refuses_the_rebuild_and_is_not_pushed(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        bare = self.dir / "app.git"
        hook = bare / "hooks" / "pre-receive"
        hook.write_text(f"""#!/bin/sh
mkdir "{self.dir / "once"}" 2>/dev/null || exit 0
unset $(git rev-parse --local-env-vars) GIT_QUARANTINE_PATH
echo staged >"{checkout}/staged.txt" && git -C "{checkout}" add staged.txt
{shlex.quote(self.mover(1))}
exit 1
""")
        hook.chmod(0o755)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("origin/feat/x moved", stderr)
        self.assertIn("staged.txt", stderr)
        self.assertEqual(self.message("feat/x", bare).strip(), "feat: move 0")
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1")
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "A  staged.txt")

    def test_a_task_and_its_feature_appending_to_a_file_of_the_union_merge_both_land(self) -> None:
        ws, feature = self.feature()
        (feature / ".gitattributes").write_text("log.md merge=union\n")
        self.commit(feature, "log.md")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        for at, line in ((checkout, "task"), (feature, "feature")):
            (at / "log.md").write_text(f"log.md\n{line}\n")
            git("commit", "-qam", "docs: log", cwd=at)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(
            (feature / "log.md").read_text().splitlines(), ["log.md", "feature", "task"]
        )

    def test_a_finish_whose_push_passes_and_answers_nothing_finishes_the_task(self) -> None:
        ws, feature, checkout = self.task()
        hook = self.dir / "app.git" / "hooks" / "post-receive"
        hook.write_text("#!/bin/sh\nkill -9 $PPID\n")
        hook.chmod(0o755)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(self.head("feat/x", self.dir / "app.git"), self.head("HEAD", feature))
        self.assertFalse((ws / ".tasks").exists())


class MergeTest(WorktreeTestCase):
    def merge(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = self.epc("feature", "merge", *args, cwd=self.ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result

    def moved_main(self, path: str = "more.txt") -> tuple[Path, str, str]:
        """Returns (the feature worktree, its head, main's head)."""
        ws, feature = self.feature()
        self.commit(feature)
        return feature, self.head("HEAD", feature), self.push_commit("app", path=path)

    def conflicted(self, name: str = "app") -> tuple[Path, str, str, Path, str]:
        """Returns (the feature worktree, its head, main's head, the task worktree, the merge's
        stderr)."""
        if name == "app":
            _, feature = self.feature()
        else:
            self.epc("clone", self.remote(name, own_config=False), "--dir", "ws", cwd=self.outside)
            self.epc("feature", "start", "feat/x", cwd=self.ws)
            feature = self.ws / "feat/x" / name
        (feature / "README.md").write_text("feature\n")
        git(
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        head, main = self.head("HEAD", feature), self.push_commit(name, path="README.md")
        stderr = self.merge("feat/x", ok=False).stderr
        return feature, head, main, self.ws / ".tasks" / "feat/x" / "merge" / name, stderr

    def test_epc_sync_names_a_folder_holding_a_merge_under_way(self) -> None:
        self.conflicted()
        out = self.epc("sync", cwd=self.ws).stdout
        self.assertIn(f"epc: kept {self.ws / 'feat/x'}: ", out)

    def message_of(self, rev: str, cwd: Path) -> str:
        return git("log", "-1", "--format=%s", rev, cwd=cwd)

    def assert_merged(self, feature: Path, head: str, base: str, base_name: str = "main") -> None:
        self.assertEqual(
            git("rev-list", "--parents", "-n", "1", "HEAD", cwd=feature).split()[1:], [head, base]
        )
        self.assertEqual(
            git("log", "-1", "--format=%s", cwd=feature), f"Merge branch '{base_name}' into feat/x"
        )
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )
        self.assertEqual(git("status", "--porcelain", cwd=feature), "")
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertNotIn("task/feat/x/merge", self.branches(self.ws))

    def test_epc_feature_merge_merges_a_clean_base_and_removes_its_worktree_branch_and_empty_folders(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        out = self.merge("feat/x").stdout
        self.assert_merged(feature, head, main)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "app"
        self.assertIn(f"setup {checkout}", self.log.read_text().splitlines())
        self.assertIn(f"teardown {checkout}", self.log.read_text().splitlines())
        self.assertIn(
            f"git -C {checkout} -c merge.conflictStyle=zdiff3 merge -q --no-ff --no-commit", out
        )

    def test_epc_feature_merge_stops_on_a_conflict_naming_the_files_and_continue_takes_the_resolution(
        self,
    ) -> None:
        feature, head, main, checkout, stderr = self.conflicted()
        for value in (
            "README.md",
            str(checkout),
            "`epc feature merge --continue feat/x`",
            "`epc feature merge --abort feat/x`",
        ):
            self.assertIn(value, stderr)
        self.assertEqual(self.head("HEAD", feature), head)
        conflict = (checkout / "README.md").read_text().split("|||||||", 1)
        with self.subTest("the conflict shows the base's lines"):
            self.assertEqual(len(conflict), 2, conflict)
            base = git("show", f"{main}~:README.md", cwd=checkout)
            self.assertIn(base, conflict[1].split("=======")[0])
        self.assertIn(
            f"{checkout} has a merge under way; resolve the merge, then run `git -C {checkout} commit --no-edit`",
            self.merge("--continue", "feat/x", ok=False).stderr,
        )
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        self.merge("--continue", "feat/x")
        self.assert_merged(feature, head, main)
        self.assertEqual((feature / "README.md").read_text(), "both\n")
        self.assertEqual(
            self.branch_config("branch.feat/x.epc-checked", self.ws / "main" / "app"),
            self.head("HEAD", feature),
        )

    def test_a_file_edited_during_the_check_of_a_merge_refuses_the_merge_and_records_no_pass(
        self,
    ) -> None:
        feature, head, _, checkout, _ = self.conflicted()
        (checkout / "README.md").write_text("both\n")
        data = json.loads((checkout / "epicycle.json").read_text())
        data["check"] = "echo edited >>README.md"
        (checkout / "epicycle.json").write_text(json.dumps(data))
        git("add", "README.md", "epicycle.json", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        self.assertIn("README.md", self.merge("--continue", "feat/x", ok=False).stderr)
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(
            self.branch_config("branch.feat/x.epc-checked", self.ws / "main" / "app"), ""
        )
        self.assertEqual((checkout / "README.md").read_text(), "both\nedited\n")

    def refused_merge(
        self, feature: Path, head: str, checkout: Path, waiting: bool = False
    ) -> None:
        """Refuses a term in the merge, then follows the printed fix to the merge."""
        self.private_terms(self.ws, "acme")
        (checkout / "README.md").write_text("acme\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", "--author=Jo <jo@acme.example>", cwd=checkout)
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn("README.md:1 in ", stderr)
        self.assertIn("'acme'", stderr)
        self.assertIn("epc feature merge --continue feat/x", stderr)
        self.assertEqual(self.head("HEAD", feature), head)
        (checkout / "README.md").write_text("both\n")

        def follow(printed: str, message: str) -> None:
            fix = re.search(r"run `(git -C [^`]+)`", printed)
            assert fix is not None, printed
            command = fix[1].replace("<message>", shlex.quote(message))
            run("sh", "-c", command, cwd=self.ws, env=self.env)

        follow(stderr, "chore: merge for Acme")
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn("the message of ", stderr)
        follow(stderr, "chore: merge main")
        result = self.merge("--continue", "feat/x", ok=not waiting)
        self.assertNotIn("private term", result.stderr)
        self.assertNotEqual(self.head("HEAD", feature), head)

    def test_epc_feature_merge_refuses_a_private_term_in_a_repo_without_epicycle_json(
        self,
    ) -> None:
        feature, head, _, checkout, _ = self.conflicted("plain")
        self.refused_merge(feature, head, checkout)

    def test_epc_feature_merge_refuses_a_private_term_where_the_push_waits_for_a_writer(
        self,
    ) -> None:
        feature, head, _, checkout, _ = self.conflicted()
        self.waiting_writer(self.ws)
        self.refused_merge(feature, head, checkout, waiting=True)

    def test_epc_feature_merge_refuses_a_term_the_feature_holds_and_passes_once_the_fix_is_followed(
        self,
    ) -> None:
        ws, feature = self.feature()
        (feature / "README.md").write_text("feature\n")
        git("commit", "-qam", "feat: readme", cwd=feature)
        self.commit(feature, "acme.txt")
        self.push_commit("app", path="README.md")
        checkout = ws / ".tasks" / "feat/x" / "merge" / "app"

        def resolve() -> None:
            (checkout / "README.md").write_text("both\n")
            git("add", "README.md", cwd=checkout)
            git("commit", "-q", "--no-edit", cwd=checkout)

        self.merge("feat/x", ok=False)
        resolve()
        self.waiting_writer(ws)
        self.private_terms(ws, "acme")
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn("ask the user to rewrite that commit", stderr)
        self.rewritten(feature)
        head = self.head("HEAD", feature)
        abort, redo = re.findall(r"`epc feature merge ([^`]+)`", stderr)
        self.merge(*shlex.split(abort))
        self.merge(*shlex.split(redo), ok=False)
        resolve()
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertNotIn("private term", stderr)
        self.assertNotEqual(self.head("HEAD", feature), head)

    def test_without_origin_epc_feature_merge_passes_a_term_the_base_holds_and_refuses_a_new_one(
        self,
    ) -> None:
        ws, feature = self.feature()
        primary = ws / "main" / "app"
        git("remote", "remove", "origin", cwd=primary)
        (feature / "README.md").write_text("feature\n")
        git("commit", "-qam", "feat: readme", cwd=feature)
        (primary / "README.md").write_text("main\n")
        git("add", "-A", cwd=primary)
        self.commit(primary, "acme.txt")
        head = self.head("HEAD", feature)
        self.merge("feat/x", ok=False)
        self.refused_merge(feature, head, ws / ".tasks" / "feat/x" / "merge" / "app")

    def conflicting_feature(self) -> tuple[Path, Path]:
        ws, feature = self.feature()
        (feature / "README.md").write_text("feature\n")
        git(
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        self.push_commit("app", path="README.md")
        return ws, feature

    def state(self, feature: Path) -> tuple[str, str, str, str, str, bool]:
        primary = self.ws / "main" / "app"
        return (
            git("for-each-ref", "refs/heads", cwd=primary),
            git("status", "--porcelain", cwd=feature),
            git("ls-files", "-s", cwd=feature),
            git("worktree", "list", cwd=primary),
            git("for-each-ref", cwd=self.dir / "app.git"),
            (self.ws / ".tasks").exists(),
        )

    def test_epc_feature_merge_clean_only_merges_a_base_that_merges_cleanly_as_epc_feature_merge_does(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        self.merge("--clean-only", "feat/x")
        self.assert_merged(feature, head, main)

    def test_epc_feature_merge_clean_only_refuses_a_conflicting_base_changing_nothing(
        self,
    ) -> None:
        ws, feature = self.conflicting_feature()
        before = self.state(feature)
        for shown, args, named in (
            ("a branch, naming the paths and the merge in one line", ("feat/x",), "feat/x"),
            ("a branch and a base, naming the merge of both", ("feat/x", "main"), "feat/x main"),
        ):
            with self.subTest(shown):
                stderr = self.merge("--clean-only", *args, ok=False).stderr
                self.assertIn(
                    f"feat/x: conflicts with main in README.md; run `epc feature merge {named}`",
                    stderr,
                )
                self.assertEqual(stderr.count("\n"), 1, stderr)
                self.assertEqual(self.state(feature), before)
                self.assertFalse((ws / ".tasks").exists())

    def test_epc_feature_merge_clean_only_refusal_names_the_repo_in_a_workspace_of_several_repos(
        self,
    ) -> None:
        self.workspace("app", "lib")
        ws, feature = self.feature("feat/x", "--repo", "app")
        (feature / "README.md").write_text("feature\n")
        git(
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        self.push_commit("app", path="README.md")
        stderr = self.merge("--clean-only", "feat/x", "--repo", "app", ok=False).stderr
        self.assertIn("run `epc feature merge feat/x --repo app`", stderr)

    def test_a_feature_holding_its_base_refuses_a_merge_an_abort_and_a_task_named_merge(
        self,
    ) -> None:
        ws, feature = self.feature()
        before = self.state(feature)

        def kept() -> None:
            self.assertEqual(self.state(feature), before)
            self.assertFalse((ws / ".tasks").exists())
            self.assertTrue(feature.is_dir())

        for shown, args, said in (
            ("a merge", ("feat/x",), "feat/x of app already has main"),
            (
                "a clean-only merge",
                ("--clean-only", "feat/x"),
                "feat/x of app already has main",
            ),
        ):
            with self.subTest(shown):
                self.assertIn(said, self.merge(*args, ok=False).stderr)
                kept()
        with self.subTest("an abort with no merge under way"):
            stderr = self.merge("--abort", "feat/x", ok=False).stderr
            self.assertIn("no merge into feat/x is under way", stderr)
            kept()
        refusal = "merge is not a task; write <repo>#<n>.<k>\n"
        for action, args in (("start", ()), ("finish", ("-m", "feat: land"))):
            with self.subTest(f"epc task {action} of a task named merge"):
                self.assertEqual(
                    self.refused("merge", "feat/x", *args, cwd=ws, command="task", action=action),
                    f"epc task {action}: {refusal}",
                )
                kept()

    def test_epc_worktree_remove_of_a_feature_with_a_merge_under_way_names_epc_feature_merge_abort(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        stderr = self.refused("feat/x", cwd=self.ws, action="remove")
        for value in (
            f"merge under way at {checkout}",
            "`epc feature merge --continue feat/x`",
            "`epc feature merge --abort feat/x`",
        ):
            self.assertIn(value, stderr)
        self.assertNotIn("open tasks", stderr)
        self.assertTrue(checkout.is_dir())
        self.merge("--abort", "feat/x")
        self.assertNotIn("merge under way", self.refused("feat/x", cwd=self.ws, action="remove"))

    def test_epc_feature_merge_abort_of_a_locked_merge_worktree_names_its_unlock_in_one_line(
        self,
    ) -> None:
        *_, checkout, _ = self.conflicted()
        primary = self.ws / "main" / "app"
        git("worktree", "lock", "--reason", "on a usb disk\nof mine", checkout, cwd=primary)
        stderr = self.merge("--abort", "feat/x", ok=False).stderr.splitlines()[-1]
        self.assertIn(r"on a usb disk\nof mine", stderr)
        self.assertIn(f"`git -C {primary} worktree unlock {checkout}`", stderr)
        self.assertTrue(checkout.is_dir())
        self.assertIn("task/feat/x/merge", self.branches(self.ws))

    def test_epc_feature_merge_abort_feat_x_removes_the_merges_folder_and_branch_feat_x_unchanged(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        out = self.merge("--abort", "feat/x").stdout
        self.assertIn("epc: dropping task/feat/x/merge of app at ", out)
        self.assertIn("epc: dropped the merge into feat/x; feat/x stays as it is\n", out)
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertNotIn("task/feat/x/merge", self.branches(self.ws))
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(self.head("feat/x", self.ws / "main" / "app"), head)
        self.assertEqual(git("status", "--porcelain", cwd=feature), "")

    def test_epc_feature_merge_abort_drops_a_conflicted_merge_its_merge_head_included(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        merge_head = Path(
            git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD", cwd=checkout)
        )
        self.assertTrue(merge_head.exists())
        self.merge("--abort", "feat/x")
        self.assertFalse(merge_head.exists())
        self.assertEqual(list((self.ws / "main" / "app" / ".git").rglob("MERGE_HEAD")), [])
        self.assertNotIn(
            "merge", git("worktree", "list", "--porcelain", cwd=self.ws / "main" / "app")
        )
        self.merge_moved_main_again(feature, head)

    def merge_moved_main_again(self, feature: Path, head: str) -> None:
        self.merge("feat/x", ok=False)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "app"
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        self.merge("--continue", "feat/x")
        self.assertEqual(
            git("rev-list", "--parents", "-n", "1", "HEAD", cwd=feature).split()[1], head
        )

    def test_epc_feature_merge_continue_refuses_a_branch_holding_more_than_the_merge_commit(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        merged = self.head("HEAD", checkout)
        self.commit(checkout, "extra.txt")
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            f"task/feat/x/merge has 2 commits on feat/x, which takes only the merge commit; run "
            f"`git -C {checkout} reset --soft {merged[:12]}",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertTrue(checkout.is_dir())

    def test_epc_feature_merge_continue_refuses_a_branch_whose_commit_merges_no_base(self) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        git("merge", "--abort", cwd=checkout)
        self.commit(checkout, "extra.txt")
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            "task/feat/x/merge has no merge of main on the head of feat/x; run "
            "`epc feature merge --abort feat/x`, then `epc feature merge feat/x main`",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_feature_merge_merges_the_branch_the_features_pr_targets_by_default(self) -> None:
        ws, parent = self.feature("feat/parent")
        self.commit(parent, "parent.txt")
        git("push", "-q", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature()
        head = self.head("HEAD", feature)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = "https://github.com/example/app.git"
        (ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/app")
        host.pull("example/app", 7, "alice", head="feat/x", base="feat/parent", draft=True)
        self.env = dict(self.env, **host.env())
        self.merge("feat/x")
        self.assert_merged(
            feature, head, self.head("feat/parent", ws / "main" / "app"), "feat/parent"
        )

    def hosted(self, ws: Path) -> HostStub:
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = "https://github.com/example/app.git"
        (ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/app")
        self.env = dict(self.env, **host.env())
        return host

    def side_merge(self) -> tuple[Path, str, str, Path]:
        """Returns (the feature worktree, its head, side's head, the merge's task worktree),
        side's branch gone from origin after the merge began."""
        ws, feature = self.feature()
        (feature / "README.md").write_text("feature\n")
        git(
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        head, side = (
            self.head("HEAD", feature),
            self.push_commit("app", branch="side", path="README.md"),
        )
        self.merge("feat/x", "side", ok=False)
        git("push", "-q", "origin", ":side", cwd=self.dir / "app-scratch")
        git("update-ref", "-d", "refs/remotes/origin/side", cwd=ws / "main" / "app")
        return feature, head, side, ws / ".tasks" / "feat/x" / "merge" / "app"

    def commit_merge(self, checkout: Path) -> None:
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)

    def ready_pull(self) -> None:
        host = self.hosted(self.ws)
        host.permission("example/app", "alice", "write")
        host.pull("example/app", 7, "alice", head="feat/x")

    def test_epc_feature_merge_refuses_a_feature_whose_pr_is_ready_naming_epc_pr_draft(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        self.ready_pull()
        before = self.state(feature)
        for shown, args, rerun in (
            ("a merge", ("feat/x",), "feat/x"),
            ("a clean-only merge", ("--clean-only", "feat/x"), "feat/x --clean-only"),
        ):
            with self.subTest(shown):
                stderr = self.merge(*args, ok=False).stderr
                for value in (
                    "example/app#7",
                    "`epc pr draft 7`",
                    f"`epc feature merge {rerun} --repo app`",
                ):
                    self.assertIn(value, stderr)
                self.assertEqual(self.state(feature), before)
                self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_feature_merge_continue_refuses_a_feature_whose_pr_is_ready_and_keeps_the_merge(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        self.commit_merge(checkout)
        self.ready_pull()
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            "example/app#7 is ready; run `epc pr draft 7`, then `epc feature merge --continue feat/x` again",
            stderr,
        )
        self.assertTrue(checkout.is_dir())
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_feature_merge_of_a_feature_whose_prs_the_host_leaves_unread_warns_once_and_merges(
        self,
    ) -> None:
        ws, feature = self.feature()
        head, main = self.head("HEAD", feature), self.push_commit("app")
        host = self.hosted(self.ws)
        host.deny("/repos/example/app/pulls", 503, "unavailable")
        out = self.merge("feat/x").stdout
        self.assertEqual(out.count("cannot read the PR of feat/x"), 1, out)
        self.assert_merged(feature, head, main)

    def test_epc_feature_merge_pushes_no_finished_merge_to_the_branch_of_a_ready_pr(self) -> None:
        feature, head, main = self.moved_main()
        self.merge("feat/x")
        git("update-ref", "-d", "refs/heads/feat/x", cwd=self.dir / "app.git")
        git("fetch", "-q", "--prune", "origin", cwd=feature)
        self.ready_pull()
        stderr = self.merge("feat/x", ok=False).stderr
        self.assertIn("example/app#7 is ready; run `epc pr draft 7`", stderr)
        self.assertNotIn("feat/x", git("branch", "--list", "feat/x", cwd=self.dir / "app.git"))

    def test_epc_feature_merge_continue_merges_a_base_whose_branch_went(self) -> None:
        feature, head, side, checkout = self.side_merge()
        self.commit_merge(checkout)
        self.merge("--continue", "feat/x")
        self.assert_merged(feature, head, side, "side")

    def test_epc_feature_merge_continue_names_the_base_by_its_recorded_name(self) -> None:
        feature, head, side, checkout = self.side_merge()
        git("merge", "--abort", cwd=checkout)
        self.commit(checkout, "extra.txt")
        self.assertIn(
            "task/feat/x/merge has no merge of side on the head of feat/x; run ",
            self.merge("--continue", "feat/x", ok=False).stderr,
        )

    def test_epc_feature_merge_continue_refuses_a_merge_whose_second_parent_lies_outside_the_recorded_base_commit_naming_the_redo(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        scratch = self.dir / "app-scratch"
        self.commit(scratch, "later.txt")
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=scratch)
        later = self.head("HEAD", scratch)
        git("merge", "--abort", cwd=checkout)
        git("fetch", "-q", "origin", cwd=checkout)
        git("merge", "-q", "--no-ff", "-s", "ours", "-m", "feat: merge later", later, cwd=checkout)
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            "task/feat/x/merge has no merge of main on the head of feat/x; run "
            "`epc feature merge --abort feat/x`, then `epc feature merge feat/x main`",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)

    def stacked(self, merged_into: str = "feat/mid") -> tuple[Path, str, str, HostStub]:
        """Returns (the feature worktree, its head, merged_into's head, the host):
        feat/x holds the base feat/parent, whose feature merged into the open feature feat/mid."""
        ws, mid = self.feature("feat/mid")
        self.commit(mid, "mid.txt")
        git("push", "-q", "origin", "feat/mid", cwd=mid)
        ws, parent = self.feature("feat/parent", "--base", "feat/mid")
        self.commit(parent, "parent.txt")
        git("push", "-q", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature("feat/x", "--base", "feat/parent")
        head = self.head("HEAD", feature)
        self.commit(mid, "mid-more.txt")
        git("push", "-q", "origin", "feat/mid", cwd=mid)
        host = self.hosted(ws)
        host.issue("example/app", 18, "alice", title="`feat/mid`: a feature")
        host.issue(
            "example/app",
            17,
            "alice",
            title="`feat/parent`: a base",
            body="- Base: #18",
            state="closed",
        )
        host.issue("example/app", 19, "alice", title="`feat/x`: a feature", body="- Base: #17")
        host.pull("example/app", 40, "alice", head="feat/parent", base="feat/mid", merged=True)
        return feature, head, self.head("feat/mid", ws / "main" / "app"), host

    def test_epc_feature_merge_of_a_feature_whose_recorded_base_merged_takes_the_feature_holding_it(
        self,
    ) -> None:
        feature, head, mid, host = self.stacked()
        self.merge("feat/x")
        with self.subTest("it merges the other open feature's branch"):
            self.assert_merged(feature, head, mid, "feat/mid")
        with self.subTest("the recorded base and the issue's Base line stay"):
            self.assertEqual(
                git("config", "--get", "branch.feat/x.epicycleBase", cwd=self.ws / "main" / "app"),
                "feat/parent",
            )
            self.assertEqual(host.answers["/repos/example/app/issues/19"]["body"], "- Base: #17")

    def test_epc_feature_merge_takes_the_base_an_open_pr_targets_over_the_recorded_base(
        self,
    ) -> None:
        ws, parent = self.feature("feat/parent")
        self.commit(parent, "parent.txt")
        git("push", "-q", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature("feat/x", "--base", "feat/parent")
        head = self.head("HEAD", feature)
        main = self.push_commit("app")
        host = self.hosted(ws)
        host.pull("example/app", 7, "alice", head="feat/x", base="main", draft=True)
        self.merge("feat/x")
        self.assert_merged(feature, head, main)

    def test_epc_feature_merge_continue_merges_a_merged_base_whose_branch_epc_sync_removed(
        self,
    ) -> None:
        ws, parent = self.feature("feat/parent")
        self.commit(parent, "parent.txt")
        git("push", "-q", "-u", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature("feat/x", "--base", "feat/parent")
        (feature / "README.md").write_text("feature\n")
        git(
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        head = self.head("HEAD", feature)
        (parent / "README.md").write_text("parent\n")
        git("commit", "-qam", "feat: parent readme", cwd=parent)
        git("push", "-q", "-u", "origin", "feat/parent", cwd=parent)
        tip = self.head("HEAD", parent)
        self.merge("feat/x", ok=False)
        git(*HOOKLESS, "push", "-q", "origin", "feat/parent:main", cwd=parent)
        git(*HOOKLESS, "push", "-q", "origin", ":feat/parent", cwd=parent)
        self.epc("sync", cwd=ws)
        self.assertNotIn("feat/parent", self.branches(ws))
        self.commit_merge(ws / ".tasks" / "feat/x" / "merge" / "app")
        self.merge("--continue", "feat/x")
        self.assert_merged(feature, head, tip, "feat/parent")

    def merged_parent(self, gone: bool) -> None:
        ws, parent = self.feature("feat/parent")
        self.commit(parent, "parent.txt")
        git("push", "-q", "-u", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature("feat/x", "--base", "feat/parent")
        head = self.head("HEAD", feature)
        main = self.push_commit("app")
        if gone:
            primary = ws / "main" / "app"
            git("worktree", "remove", "--force", str(parent), cwd=primary)
            git("branch", "-q", "-D", "feat/parent", cwd=primary)
            git(
                *HOOKLESS,
                "push",
                "-q",
                "origin",
                ":feat/parent",
                cwd=primary,
            )
            git("update-ref", "-d", "refs/remotes/origin/feat/parent", cwd=primary)
        host = self.hosted(ws)
        host.issue("example/app", 17, "alice", title="`feat/parent`: a base", state="closed")
        host.pull("example/app", 40, "alice", head="feat/parent", body="- Closes #17", merged=True)
        self.merge("feat/x")
        self.assert_merged(feature, head, main)

    def test_epc_feature_merge_of_a_feature_whose_recorded_base_merged_takes_origins_default_branch_the_branch_kept(
        self,
    ) -> None:
        self.merged_parent(gone=False)

    def test_epc_feature_merge_of_a_feature_whose_recorded_base_merged_takes_origins_default_branch_the_branch_gone(
        self,
    ) -> None:
        self.merged_parent(gone=True)

    def test_epc_feature_merge_refuses_a_held_base_it_cannot_settle_naming_the_rerun_with_the_base_given(
        self,
    ) -> None:
        ws, parent = self.feature("feat/parent")
        git("push", "-q", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature("feat/x", "--base", "feat/parent")
        host = self.hosted(ws)
        host.deny("/repos/example/app/pulls", 500, "down")
        stderr = self.merge("feat/x", ok=False).stderr
        self.assertIn("run `epc feature merge feat/x feat/parent --repo app`", stderr)
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_feature_merge_continue_runs_the_check_and_refuses_a_failing_one_leaving_the_feature_unchanged(
        self,
    ) -> None:
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["check"] = "echo RANCHECK; exit 3"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("feature", "start", "feat/x", cwd=self.ws)
        feature = self.ws / "feat/x" / "plain"
        (feature / "README.md").write_text("feature\n")
        git(
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        head = self.head("HEAD", feature)
        self.push_commit("plain", path="README.md")
        self.merge("feat/x", ok=False)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "plain"
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        result = self.merge("--continue", "feat/x", ok=False)
        self.assertIn("RANCHECK", result.stdout)
        for value in (
            "`echo RANCHECK; exit 3`",
            "exit 3",
            f"`git -C {checkout} add -A && git -C {checkout} commit --amend --no-edit`",
            "`epc feature merge --continue feat/x`",
        ):
            self.assertIn(value, result.stderr)
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertTrue(checkout.is_dir())

    def test_epc_feature_merge_refuses_a_feature_worktree_holding_uncommitted_changes_before_cutting_its_task(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        (feature / "loose.txt").write_text("loose\n")
        self.assertIn(f"{feature} has uncommitted changes", self.merge("feat/x", ok=False).stderr)
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertNotIn("task/feat/x/merge", self.branches(self.ws))

    def test_epc_feature_merge_of_a_fresh_feature_on_a_base_whose_head_is_a_merge_names_nothing_to_merge_and_pushes_nothing(
        self,
    ) -> None:
        self.workspace("app")
        scratch = self.dir / "app-scratch"
        run("git", "clone", "-q", self.dir / "app.git", scratch, cwd=self.dir)
        git("checkout", "-q", "-b", "side", cwd=scratch)
        self.commit(scratch, "side.txt")
        git("checkout", "-q", "main", cwd=scratch)
        self.commit(scratch, "main.txt")
        git("merge", "-q", "--no-ff", "-m", "Merge branch 'side'", "side", cwd=scratch)
        git("push", "-q", "origin", "main", cwd=scratch)
        ws, feature = self.feature()
        self.assertEqual(
            len(git("rev-list", "--parents", "-n", "1", "HEAD", cwd=feature).split()), 3
        )
        self.assertIn(
            "feat/x of app already has main",
            self.merge("feat/x", ok=False).stderr,
        )
        self.assertEqual(
            run(
                "git",
                "rev-parse",
                "--verify",
                "-q",
                "refs/heads/feat/x",
                cwd=self.dir / "app.git",
                env=self.env,
                check=False,
            ).returncode,
            1,
        )

    def test_epc_feature_merge_fast_forwards_the_feature_branch_from_origin_before_it_merges_the_base(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.publish(feature)
        moved = self.advance()
        main = self.push_commit("app")
        self.merge("feat/x")
        self.assert_merged(feature, moved, main)

    def test_epc_feature_merge_refuses_a_feature_branch_diverged_from_origins_naming_the_commits_origin_lacks_and_the_fix(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.publish(feature)
        self.commit(feature, "local.txt")
        local = self.head("HEAD", feature)
        self.advance()
        self.push_commit("app")
        stderr = self.merge("feat/x", ok=False).stderr
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        for value in (
            local[:12],
            f"`git -C {ws / 'main' / 'app'} branch feat/x-local feat/x`",
            f"`git -C {feature} reset --keep origin/feat/x`",
        ):
            self.assertIn(value, stderr)
        self.assertEqual(self.head("HEAD", feature), local)
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_feature_merge_keeps_the_task_worktree_where_origins_feature_branch_moves_during_its_push_naming_the_merges_redo(
        self,
    ) -> None:
        ws, feature = self.feature()
        # check.commit runs at the merge's commit, after the fetch of origin and ahead of the push.
        self.checking(feature, {"commit": self.mover(1)})
        self.publish(feature)
        self.push_commit("app")
        stderr = self.merge("feat/x", ok=False).stderr
        checkout = ws / ".tasks" / "feat/x" / "merge" / "app"
        self.assertEqual(len(unannounced(stderr)), 1, stderr)
        self.assertIn("origin/feat/x moved: ", stderr)
        self.assertIn(
            f"; the merge stays in {checkout}: run `epc feature merge --abort feat/x`, then "
            "`epc feature merge feat/x main`",
            stderr,
        )
        self.assertTrue(checkout.is_dir())
        self.assertEqual(
            self.head("feat/x", ws / "main" / "app"),
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"),
        )
        self.assertEqual(self.message_of("feat/x", feature), "feat: move 0")

    def test_epc_feature_merge_keeps_the_task_worktree_and_the_feature_branch_where_origin_refuses_the_push_naming_the_fix_in_one_line(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        self.deny_pushes(self.dir / "app.git")
        stderr = self.merge("feat/x", ok=False).stderr
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "app"
        self.assertEqual(len(unannounced(stderr)), 1, stderr)
        self.assertIn("the remote refuses every push", stderr)
        self.assertIn(
            f"feat/x and the merge in {checkout} stay as they were: once origin takes the push, run `epc feature merge "
            "--continue feat/x` again",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(self.head("feat/x", self.ws / "main" / "app"), head)
        self.assertTrue(checkout.is_dir())

    def test_epc_feature_merge_with_the_feature_branch_ahead_of_origins_names_the_fix_of_a_refused_push_not_the_redo(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.publish(feature)
        self.commit(feature, "local.txt")
        head = self.head("HEAD", feature)
        self.push_commit("app")
        self.deny_pushes(self.dir / "app.git")
        stderr = self.merge("feat/x", ok=False).stderr
        self.assertEqual(len(unannounced(stderr)), 1, stderr)
        self.assertIn(
            "stay as they were: once origin takes the push, run `epc feature merge --continue "
            "feat/x` again",
            stderr,
        )
        self.assertNotIn("--abort", stderr)
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_feature_merge_whose_feature_worktree_blocks_the_fast_forward_after_the_push_names_the_cause_and_finishes_on_continue(
        self,
    ) -> None:
        ws, feature = self.feature()
        head, main = self.head("HEAD", feature), self.push_commit("app")
        hook = self.dir / "app.git" / "hooks" / "pre-receive"
        hook.write_text(f"#!/bin/sh\necho x >{feature}/more.txt\n")
        hook.chmod(0o755)
        stderr = self.merge("feat/x", ok=False).stderr
        commit = git("rev-parse", "feat/x", cwd=self.dir / "app.git")
        self.assertEqual(len(unannounced(stderr)), 1, stderr)
        self.assertIn(
            f"; origin/feat/x has the commit {commit[:12]}, but feat/x is still behind origin/feat/x: ask the "
            f"user to clear what blocks the fast-forward in {feature}, then run `epc feature merge --continue "
            "feat/x`\n",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)
        (feature / "more.txt").unlink()
        out = self.merge("--continue", "feat/x").stdout
        self.assertIn(f"epc: feat/x already has the merge of main as {commit[:12]}", out)
        self.assert_merged(feature, head, main)

    def test_epc_feature_merge_continue_after_merge_abort_names_the_redo_despite_an_earlier_merge(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        self.merge("feat/x")
        merged = self.head("HEAD", feature)
        clone = self.scratch()
        (clone / "work.txt").write_text("main side\n")
        git("add", "-A", cwd=clone)
        git("commit", "-qm", "feat: change the work", cwd=clone)
        git("push", "-q", "origin", "main", cwd=clone)
        self.assertIn("conflicts in work.txt", self.merge("feat/x", ok=False).stderr)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "app"
        git("merge", "--abort", cwd=checkout)
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            "task/feat/x/merge has no merge of main on the head of feat/x; run "
            "`epc feature merge --abort feat/x`, then `epc feature merge feat/x main`",
            stderr,
        )
        self.assertNotIn("already has", stderr)
        self.assertTrue(checkout.is_dir())
        self.assertEqual(self.head("HEAD", feature), merged)

    def test_epc_feature_merge_continue_refuses_a_merge_built_on_a_feature_head_origin_has_moved_past_naming_the_merges_redo(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        self.publish(feature)
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        moved = self.advance()
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            "task/feat/x/merge has no merge of main on the head of feat/x; run "
            "`epc feature merge --abort feat/x`, then `epc feature merge feat/x main`",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), moved)
        self.assertTrue(checkout.is_dir())


class MergedTest(WorktreeTestCase):
    """A base that merged a parent: the merged PRs of a host stub, origin a bare repo."""

    LINES = "one\ntwo\nthree\nfour\nfive\n"

    def setUp(self) -> None:
        super().setUp()
        self.workspace("app")
        self.main = self.ws / "main" / "app"
        self.bare = self.dir / "app.git"
        self.other = self.scratch()
        self.write(self.other, "lines.txt", self.LINES)
        git("push", "-q", "origin", "main", cwd=self.other)
        git("pull", "-q", "origin", "main", cwd=self.main)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = "https://github.com/example/app.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo("example/app")
        self.env = dict(self.env, **self.host.env())

    def write(self, checkout: Path, name: str, text: str) -> str:
        (checkout / name).write_text(text)
        git("add", "-A", cwd=checkout)
        git("commit", "-qm", f"feat: write {name}", cwd=checkout)
        return self.head("HEAD", checkout)

    def line(self, checkout: Path, old: str, new: str) -> str:
        text = (checkout / "lines.txt").read_text()
        return self.write(checkout, "lines.txt", text.replace(f"{old}\n", f"{new}\n"))

    def branch(self, name: str, start: str = "main") -> Path:
        """A clone holding the new branch name from origin's start, pushed."""
        clone = self.scratch()
        git("checkout", "-q", "-b", name, f"origin/{start}", cwd=clone)
        git("push", "-q", "origin", name, cwd=clone)
        return clone

    def pushed(self, clone: Path) -> None:
        git("push", "-q", "origin", "HEAD", cwd=clone)

    def taken(self, name: str) -> Path:
        """The feature worktree of the branch name, origin's where it holds one."""
        on_origin = git("branch", "--list", name, cwd=self.bare)
        return self.started(name, verb="take" if on_origin else "start")

    def started(self, name: str, *args: str, verb: str = "start") -> Path:
        """The feature worktree of a branch without a feature issue: a start's issue is dropped
        from the host."""
        held = set(self.host.issues.get("example/app", {}))
        self.epc("feature", verb, name, "--title", "a feature", *args, cwd=self.ws)
        for number in set(self.host.issues.get("example/app", {})) - held:
            del self.host.issues["example/app"][number]
            del self.host.answers[f"/repos/example/app/issues/{number}"]
        return self.ws / name / "app"

    def land(
        self,
        number: int,
        clone: Path,
        method: str = "squash",
        fork: bool = False,
        base: str = "main",
    ) -> str:
        """Merges the head of clone into base as PR number, by method (hoststub.land)."""
        head, name = self.head("HEAD", clone), git("branch", "--show-current", cwd=clone)
        git("push", "-q", "origin", f"HEAD:refs/pull/{number}/head", cwd=clone)
        lander = self.scratch()
        git("checkout", "-q", base, cwd=lander)
        git("fetch", "-q", "origin", f"refs/pull/{number}/head", cwd=lander)
        landed = land(git, lander, head, method, f"feat: land (#{number})")
        git("push", "-q", "origin", base, cwd=lander)
        self.merged_pull(number, name, head, landed, "bob/app" if fork else None, base)
        return landed

    def merged_pull(
        self,
        number: int,
        name: str,
        head: str,
        commit: str,
        head_repo: str | None = None,
        base: str = "main",
    ) -> None:
        self.host.pull(
            "example/app",
            number,
            "alice",
            base=base,
            head=name,
            head_repo=head_repo,
            merged=True,
            sha=head,
            merge_commit=commit,
        )
        self.host.stamp("example/app", number, "2999-01-01T00:00:00Z")

    def on_main(self, old: str, new: str) -> str:
        clone = self.scratch()
        self.line(clone, old, new)
        self.pushed(clone)
        return self.head("HEAD", clone)

    def merge(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = self.epc("feature", "merge", *args, cwd=self.ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        self.assertEqual(git("for-each-ref", "refs/epicycle", "refs/replace", cwd=self.main), "")
        return result

    def lines(self, checkout: Path) -> list[str]:
        return (checkout / "lines.txt").read_text().split()

    def changed(self, checkout: Path) -> list[str]:
        """The files the feature's PR shows."""
        git("fetch", "-q", "origin", cwd=checkout)
        return git("diff", "--name-only", "origin/main...HEAD", cwd=checkout).split()

    def stacked(self) -> tuple[Path, Path]:
        """Returns (the parent's clone, the child's worktree): the parent changes line one,
        the child holds that change and its own file."""
        parent = self.branch("feat/parent")
        self.line(parent, "one", "parent")
        self.pushed(parent)
        child = self.branch("feat/x", "feat/parent")
        self.write(child, "child.txt", "child\n")
        self.pushed(child)
        return parent, self.taken("feat/x")

    def test_a_child_takes_main_past_its_merged_parent_keeping_mains_later_change(self) -> None:
        for method in (*METHODS, "push"):
            with self.subTest(method):
                self.setUp()
                _, child = self.stacked()
                head = self.head("HEAD", child)
                # A commit of the PR that the child never fetched; main then undoes its line.
                fork = self.scratch()
                git("checkout", "-q", "feat/parent", cwd=fork)
                later = self.line(fork, "parent", "later")
                self.land(7, fork, method, fork=True)
                main = self.on_main("later", "one")
                self.merge("feat/x")
                self.assertEqual(git("cat-file", "-t", later, cwd=self.main), "commit")
                parents = git("rev-list", "--parents", "-n", "1", "HEAD", cwd=child).split()[1:]
                self.assertEqual(parents, [head, main])
                self.assertEqual(self.lines(child)[0], "one")
                self.assertEqual(self.changed(child), ["child.txt"])

    def lacked(self, number: int, name: str, base: str = "main") -> list[str]:
        """The commits that `epc pr ready` finds the open PR number of name to lack."""
        git("fetch", "-q", "--prune", "origin", cwd=self.main)
        head = self.head(f"origin/{name}", self.main)
        self.host.pull("example/app", number, "alice", base=base, head=name, sha=head, draft=True)
        with mock.patch.dict(os.environ, self.env, clear=True):
            provider.MERGED.clear()
            ws = config.load_workspace(self.ws)
            pull = self.host_session().pull("example/app", number)
            return worktree.lacked_grafts(ws, "app", pull)

    def test_a_child_takes_main_past_a_parent_that_merged_into_other_features(self) -> None:
        # own: each feature merged into has a commit of its own.
        for case, (methods, own) in enumerate(
            (
                (("squash", "squash"), False),
                (("squash", "merge"), True),
                (("rebase", "rebase"), True),
                (("squash", "push", "squash"), False),
            ),
            1,
        ):
            with self.subTest(methods, own=own):
                number, file, name = 100 * case, f"{case}.txt", f"feat/{case}"
                self.push_file(file)
                # The parent, then each feature that the one before it merges into.
                bases = [f"feat/base-{case}-{level}" for level in range(len(methods))]
                clones, start = [], "main"
                for base in reversed(bases):
                    clones.insert(0, self.branch(base, start))
                    if own:
                        self.write(clones[0], f"{base[5:]}.txt", "own\n")
                        self.pushed(clones[0])
                    start = base
                self.write(clones[0], file, "parent\n")
                self.pushed(clones[0])
                child = self.branch(name, bases[0])
                self.write(child, f"child-{case}.txt", "child\n")
                self.pushed(child)
                child = self.taken(name)
                for level, method in enumerate(methods):
                    self.assertEqual(self.lacked(number + 50, name), [])
                    base = (*bases, "main")[level + 1]
                    self.land(number + level, clones[level], method, base=base)
                    if base != "main":
                        git("pull", "-q", "--ff-only", "origin", base, cwd=clones[level + 1])
                git("push", "-q", "origin", *(f":{base}" for base in bases), cwd=clones[0])
                self.assertEqual(len(self.lacked(number + 50, name)), 1)
                undo = self.scratch()
                self.write(undo, file, f"{file}\n")
                self.pushed(undo)
                self.merge(name)
                self.assertEqual((child / file).read_text(), f"{file}\n")
                self.assertEqual(self.changed(child), [f"child-{case}.txt"])
                self.pushed(child)
                self.assertEqual(self.lacked(number + 50, name), [])

    def test_a_feature_without_commits_keeps_mains_later_change_past_a_pr_cut_from_a_newer_main(
        self,
    ) -> None:
        for method in METHODS:
            with self.subTest(method):
                self.setUp()
                self.branch("feat/epic")
                self.on_main("two", "newer")
                other = self.branch("feat/z")
                self.write(other, "z.txt", "z\n")
                self.pushed(other)
                self.land(7, other, method, base="feat/epic")
                epic = self.taken("feat/epic")
                self.on_main("newer", "two")
                self.merge("feat/epic", "main")
                self.assertEqual(self.lines(epic), self.LINES.split())
                self.assertEqual(self.changed(epic), ["z.txt"])

    def test_a_feature_keeps_mains_later_change_past_a_pr_that_held_one_merged_days_before(
        self,
    ) -> None:
        self.branch("feat/epic")
        parent = self.branch("feat/parent")
        self.line(parent, "one", "parent")
        old = int(time.time()) - 9 * worktree.DAY
        dated = dict(self.env, GIT_COMMITTER_DATE=f"@{old} +0000")
        run("git", "commit", "-q", "--amend", "--no-edit", cwd=parent, env=dated)
        self.pushed(parent)
        other = self.branch("feat/z", "feat/parent")
        self.write(other, "z.txt", "z\n")
        self.pushed(other)
        self.land(6, parent)
        stamp = time.strftime(provider.STAMP, time.gmtime(old + worktree.DAY))
        self.host.pulls["example/app"][6]["updated_at"] = stamp
        self.land(7, other, base="feat/epic")
        epic = self.taken("feat/epic")
        self.on_main("parent", "one")
        self.merge("feat/epic", "main")
        self.assertEqual(self.lines(epic)[0], "one")
        self.assertEqual(self.changed(epic), ["z.txt"])

    def test_a_stacked_feature_lacks_a_siblings_merge_only_where_it_holds_the_siblings_commits(
        self,
    ) -> None:
        for number, method in enumerate(METHODS, 1):
            with self.subTest(method):
                base, name = f"feat/epic-{number}", f"feat/{number}"
                epic = self.branch(base)
                self.write(epic, f"epic-{number}.txt", "epic\n")
                self.pushed(epic)
                sibling = self.branch(f"feat/sibling-{number}", base)
                self.write(sibling, f"sibling-{number}.txt", "sibling\n")
                self.pushed(sibling)
                for child, start in ((name, base), (f"{name}-child", f"feat/sibling-{number}")):
                    clone = self.branch(child, start)
                    self.write(clone, f"{child[5:]}.txt", "own\n")
                    self.pushed(clone)
                landed = self.land(number, sibling, method, base=base)
                self.assertEqual(self.lacked(number + 10, name, base), [])
                due = [] if method == "merge" else [landed]
                self.assertEqual(self.lacked(number + 20, f"{name}-child", base), due)

    def test_a_feature_lacks_a_merge_until_it_takes_main_itself(self) -> None:
        parent, child = self.stacked()
        landed = self.land(7, parent)
        other = self.branch("feat/z")
        self.write(other, "z.txt", "z\n")
        self.pushed(other)
        self.land(8, other, base="feat/x")
        undo = self.scratch()
        self.line(undo, "parent", "one")
        self.pushed(undo)
        self.assertEqual(self.lacked(20, "feat/x"), [landed])
        self.merge("feat/x")
        self.assertEqual(self.lines(child), self.LINES.split())
        self.assertEqual(self.lacked(21, "feat/x"), [])

    def test_a_feature_taking_main_keeps_what_a_squashed_pr_did_to_mains_change(self) -> None:
        for line in ("two", "z"):
            with self.subTest(line):
                self.setUp()
                self.pushed(self.branch("feat/epic"))
                main = self.scratch()
                self.line(main, "two", "main")
                self.pushed(main)
                other = self.branch("feat/z")
                self.line(other, "main", line)
                self.write(other, "z.txt", "z\n")
                self.pushed(other)
                self.land(8, other, base="feat/epic")
                epic = self.taken("feat/epic")
                self.merge("feat/epic", "main")
                self.assertEqual(self.lines(epic)[1], line)
                self.assertEqual(self.changed(epic), ["lines.txt", "z.txt"])
                merge = git("rev-list", "--parents", "-n", "1", "HEAD", cwd=epic).split()
                pull = mock.Mock(repo="example/app")
                with mock.patch.dict(os.environ, self.env, clear=True):
                    provider.MERGED.clear()
                    ws = config.load_workspace(self.ws)
                    self.assertTrue(review.replayed(ws, pull, self.main, merge[0], merge[1:]))

    def test_a_merge_knows_the_commits_of_two_merged_prs_with_one_merge_commit(self) -> None:
        for number, other in ((7, 8), (8, 7)):
            with self.subTest(number):
                self.setUp()
                parent = self.branch("feat/parent")
                first = self.line(parent, "one", "first")
                self.line(parent, "two", "second")
                self.pushed(parent)
                child = self.branch("feat/x", "feat/parent")
                self.write(child, "child.txt", "child\n")
                self.pushed(child)
                child = self.taken("feat/x")
                self.merged_pull(other, "feat/first", first, self.land(number, parent))
                undo = self.scratch()
                self.write(undo, "lines.txt", self.LINES)
                self.pushed(undo)
                self.merge("feat/x")
                self.assertEqual(self.lines(child), self.LINES.split())

    def test_a_child_takes_the_feature_its_parent_merged_into_keeping_that_ones_later_change(
        self,
    ) -> None:
        epic = self.branch("feat/epic")
        parent, child = self.stacked()
        self.land(7, parent, base="feat/epic")
        git("pull", "-q", "--ff-only", "origin", "feat/epic", cwd=epic)
        self.line(epic, "parent", "one")
        self.pushed(epic)
        self.merge("feat/x", "feat/epic")
        self.assertEqual(self.lines(child)[0], "one")

    def test_a_child_takes_main_past_a_rebased_parent_that_held_a_merge_of_main(self) -> None:
        parent = self.branch("feat/parent")
        self.line(parent, "one", "first")
        self.on_main("five", "main")
        git("pull", "-q", "--no-rebase", "--no-edit", "origin", "main", cwd=parent)
        self.line(parent, "first", "second")
        self.line(parent, "second", "parent")
        self.pushed(parent)
        child = self.branch("feat/x", "feat/parent")
        self.write(child, "child.txt", "child\n")
        self.pushed(child)
        child = self.taken("feat/x")
        before = self.head("origin/main", parent)
        landed = self.land(7, parent, "rebase")
        self.on_main("parent", "one")
        self.merge("feat/x")
        self.assertEqual(git("rev-list", "--count", f"{before}..{landed}", cwd=self.main), "3")
        self.assertEqual(self.lines(child), ["one", "two", "three", "four", "main"])
        self.assertEqual(self.changed(child), ["child.txt"])

    def revert(self, commit: str, name: str = "main") -> Path:
        """Reverts commit of main on the branch name, new but for main. Returns the clone."""
        clone = self.scratch() if name == "main" else self.branch(name)
        merge = git("rev-list", "--no-walk", "--merges", commit, cwd=clone)
        git("revert", "--no-edit", *(("-m", "1") if merge else ()), commit, cwd=clone)
        self.pushed(clone)
        return clone

    def test_a_reverted_branch_keeps_its_work_and_goes_into_no_other(self) -> None:
        other = self.taken("feat/x")
        head = self.head("HEAD", other)
        for number, (method, behind) in enumerate(itertools.product(METHODS, (False, True)), 7):
            with self.subTest(method, behind=behind):
                name = f"feat/{number}"
                clone = self.branch(name)
                self.write(clone, f"{number}.txt", "work\n")
                self.pushed(clone)
                own = self.taken(name)
                if behind:
                    # The host's Update branch, which the local branch never fetched.
                    self.push_file(f"main-{number}.txt")
                    git("pull", "-q", "--no-rebase", "--no-edit", "origin", "main", cwd=clone)
                    self.pushed(clone)
                self.revert(self.land(number, clone, method))
                git("push", "-q", "origin", f":{name}", cwd=clone)
                for args in ((name,), ("feat/x", name))[: 1 + behind]:
                    self.assertIn(f"example/app#{number}", self.merge(*args, ok=False).stderr)
                self.assertTrue((own / f"{number}.txt").is_file())
        self.assertEqual(self.head("HEAD", other), head)

    def ended(self, clone: Path) -> str:
        """Why worktree.finished says that the branch of clone ended at its head, else ""."""
        tip, name = self.head("HEAD", clone), git("branch", "--show-current", cwd=clone)
        git("fetch", "-q", "--prune", "origin", cwd=self.main)
        git("fetch", "-q", str(clone), tip, cwd=self.main)
        with mock.patch.dict(os.environ, self.env, clear=True):
            provider.MERGED.clear()
            return worktree.finished(config.load_workspace(self.ws), "app", name, tip) or ""

    def test_a_branch_ends_where_its_commits_are_dated_after_the_merge(self) -> None:
        for number, method in enumerate(METHODS, 7):
            with self.subTest(method):
                clone = self.branch(f"feat/{number}")
                self.write(clone, f"{number}.txt", "work\n")
                late = dict(self.env, GIT_COMMITTER_DATE=f"@{int(time.time()) + 3600} +0000")
                run("git", "commit", "-q", "--amend", "--no-edit", cwd=clone, env=late)
                self.pushed(clone)
                self.revert(self.land(number, clone, method))
                self.assertIn(f"example/app#{number},", self.ended(clone))

    def test_a_merged_pr_ends_its_branch_from_the_time_of_its_oldest_commit(self) -> None:
        clone = self.branch("feat/x")
        self.write(clone, "work.txt", "work\n")
        self.land(7, clone)
        at = int(time.time())
        stamp = time.strftime(provider.STAMP, time.gmtime(at))
        self.host.pulls["example/app"][7]["updated_at"] = stamp
        self.write(clone, "later.txt", "later\n")
        late = dict(self.env, GIT_COMMITTER_DATE=f"@{at + 5 * worktree.DAY} +0000")
        run("git", "commit", "-q", "--amend", "--no-edit", cwd=clone, env=late)
        self.assertIn("example/app#7,", self.ended(clone))

    def test_a_branch_merged_into_a_feature_ends_once_that_feature_merged(self) -> None:
        for number, (inner, outer) in enumerate(itertools.product(METHODS, METHODS), 10):
            with self.subTest(inner=inner, outer=outer):
                epic = self.branch(f"feat/epic-{number}")
                self.write(epic, f"epic-{number}.txt", "epic\n")
                self.pushed(epic)
                clone = self.branch(f"feat/{number}")
                self.write(clone, f"{number}.txt", "work\n")
                self.pushed(clone)
                self.land(number, clone, inner, base=f"feat/epic-{number}")
                self.assertEqual(self.ended(clone), "")
                git("pull", "-q", "--ff-only", "origin", f"feat/epic-{number}", cwd=epic)
                self.land(number + 20, epic, outer)
                git("push", "-q", "origin", f":feat/epic-{number}", f":feat/{number}", cwd=epic)
                self.assertIn(f"example/app#{number},", self.ended(clone))

    def test_a_branch_ends_where_it_took_its_merged_head_by_a_merge_of_its_own(self) -> None:
        for number, method in enumerate(METHODS, 7):
            with self.subTest(method):
                clone = self.branch(f"feat/{number}")
                self.write(clone, "local.txt", "local\n")
                other = self.scratch()
                git("checkout", "-q", f"feat/{number}", cwd=other)
                self.write(other, f"{number}.txt", "work\n")
                self.pushed(other)
                git("pull", "-q", "--no-rebase", "--no-edit", "origin", f"feat/{number}", cwd=clone)
                self.revert(self.land(number, other, method))
                self.assertIn(f"example/app#{number},", self.ended(clone))

    def test_a_new_branch_with_a_merged_name_goes_on_after_a_push_of_another_head(self) -> None:
        other = self.branch("feat/y")
        self.write(other, "y.txt", "y\n")
        self.push_file("main.txt")
        merged = self.branch("feat/x", "feat/y")
        git("reset", "-q", "--hard", "origin/main~1", cwd=merged)
        self.write(merged, "x.txt", "x\n")
        git("merge", "-q", "--no-edit", "origin/main", cwd=merged)
        self.land(6, merged, "merge")
        new = self.scratch()
        git("checkout", "-q", "-b", "feat/x", cwd=new)
        self.write(new, "new.txt", "new\n")
        git("fetch", "-q", "origin", cwd=other)
        git("merge", "-q", "--no-edit", "origin/main", cwd=other)
        self.land(7, other, "push")
        self.assertEqual(self.ended(new), "")

    def test_a_new_branch_goes_on_where_a_merged_one_of_its_name_held_mains_commits(self) -> None:
        for number, (inner, outer) in enumerate((("squash", "squash"), ("merge", "merge")), 10):
            with self.subTest(inner=inner, outer=outer):
                name, base = f"feat/{number}", f"feat/epic-{number}"
                epic = self.branch(base)
                self.push_file(f"main-{number}.txt")
                merged = self.branch(name)
                self.write(merged, f"{number}.txt", "work\n")
                self.land(number, merged, inner, base=base)
                git("pull", "-q", "--ff-only", "origin", base, cwd=epic)
                self.land(number + 20, epic, outer)
                git("push", "-q", "origin", f":{base}", f":{name}", cwd=epic)
                new = self.branch(name)
                self.write(new, f"new-{number}.txt", "new\n")
                self.assertEqual(self.ended(new), "")

    def test_epc_sync_removes_a_feature_whose_base_merged_and_keeps_later_work(self) -> None:
        done, kept = [], {}
        for number, method in enumerate(METHODS, 10):
            base = f"feat/epic-{number}"
            epic = self.branch(base)
            for later in (False, True):
                name, pull = f"feat/{method}-{later}", number + 10 * later
                checkout = self.taken(name)
                self.write(checkout, f"{name[5:]}.txt", "work\n")
                git("push", "-q", "-u", "origin", name, cwd=checkout)
                self.land(pull, checkout, method, base=base)
                if later:
                    self.write(checkout, "later.txt", "later\n")
                    kept[self.ws / name] = pull
                else:
                    done.append(checkout)
            git("pull", "-q", "--ff-only", "origin", base, cwd=epic)
            self.land(number + 20, epic, method)
            git("push", "-q", "origin", f":{base}", cwd=epic)
        run = self.epc("sync", cwd=self.ws, check=False)
        self.assertEqual([path for path in done if path.exists()], [], run.stdout + run.stderr)
        for folder, pull in kept.items():
            self.assertTrue(folder.exists())
            (line,) = [line for line in run.stdout.splitlines() if f"kept {folder}" in line]
            self.assertIn(f"example/app#{pull},", line)

    def push_file(self, name: str) -> None:
        clone = self.scratch()
        self.write(clone, name, f"{name}\n")
        self.pushed(clone)

    def test_a_squash_merged_branch_takes_no_merge_and_goes_into_none(self) -> None:
        parent, child = self.stacked()
        own = self.taken("feat/parent")
        # A commit past the merged PR leaves the branch finished.
        self.write(own, "later.txt", "later\n")
        head = self.head("HEAD", own)
        squash = self.land(7, parent)
        for name in ("squash-merged", "reverted, the feature holding the squash commit"):
            with self.subTest(name):
                if name != "squash-merged":
                    self.revert(squash)
                refused = self.merge("feat/parent", ok=False).stderr
                self.assertIn("example/app#7", refused)
                self.assertIn("`epc feature start <branch> --title <title>`", refused)
                self.assertEqual(self.head("HEAD", own), head)
                before = self.head("HEAD", child)
                refused = self.merge("feat/x", "feat/parent", ok=False).stderr
                self.assertIn("example/app#7", refused)
                self.assertEqual(self.head("HEAD", child), before)
                self.assertFalse((self.ws / ".tasks").exists())
                (fix,) = re.findall(r"`epc ([^`]*)`", refused)
                self.epc(*shlex.split(fix), cwd=self.ws)
                self.assertEqual(self.changed(child), ["child.txt"])
        with self.subTest("the feature holds the revert, so no merge is named"):
            refused = self.merge("feat/x", "feat/parent", ok=False).stderr
            self.assertIn("example/app#7", refused)
            self.assertNotIn("`", refused)

    def test_a_reverts_revert_keeps_the_work_past_main_and_gives_it_to_a_stacked_feature(
        self,
    ) -> None:
        parent, child = self.stacked()
        undone = self.head("HEAD", self.revert(self.land(7, parent)))
        self.merge("feat/x")
        self.assertEqual(self.lines(child)[0], "one")
        self.revert(undone, "feat/again")
        self.on_main("five", "main")
        again = self.taken("feat/again")
        self.merge("feat/again")
        self.assertEqual(self.lines(again), ["parent", "two", "three", "four", "main"])
        self.assertEqual(self.changed(again), ["lines.txt"])
        self.land(9, again)
        self.merge("feat/x")
        self.assertEqual(self.lines(child)[0], "parent")
        self.assertEqual(self.changed(child), ["child.txt"])

    def test_a_new_branch_named_like_a_merged_one_takes_main_past_its_parent(
        self,
    ) -> None:
        for method in ("squash", "merge"):
            with self.subTest(method):
                self.setUp()
                old = self.branch("feat/x")
                self.write(old, "old.txt", "old\n")
                self.land(6, old, method)
                git("branch", "-qD", "feat/x", cwd=self.bare)
                parent, child = self.stacked()
                self.land(7, parent, method)
                self.on_main("parent", "one")
                self.merge("feat/x")
                self.assertEqual(self.lines(child)[0], "one")
                self.assertEqual(self.changed(child), ["child.txt"])

    def test_a_forks_merged_pr_from_a_branch_of_the_same_name_finishes_no_branch(self) -> None:
        _, child = self.stacked()
        self.land(7, child, fork=True)
        self.write(child, "later.txt", "later\n")
        self.merge("feat/x")
        self.assertEqual(self.changed(child), ["later.txt"])
        own = self.branch("feat/y")
        self.write(own, "y.txt", "y\n")
        self.land(8, own)
        head = self.write(own, "more.txt", "more\n")
        self.pushed(own)
        git("fetch", "-q", "origin", cwd=self.main)
        self.host.pull("example/app", 9, "alice", head="feat/y", head_repo="bob/app", sha=head)
        with mock.patch.dict(os.environ, self.env, clear=True):
            session = self.host_session()
            issues = tracking.Issues(session, ["example/app"])
            gates, *_ = items.held(issues, session.pull("example/app", 9), self.ws)
        self.assertNotIn("example/app#8", " ".join(gates))

    def test_a_command_sees_a_squash_merge_fetched_after_its_first_read(self) -> None:
        parent = self.branch("feat/parent")
        self.line(parent, "one", "parent")
        self.pushed(parent)
        git("fetch", "-q", "origin", cwd=self.main)
        with mock.patch.dict(os.environ, self.env, clear=True):
            ws = config.load_workspace(self.ws)
            sides = ("origin/feat/parent", "origin/main")
            self.assertEqual(worktree.grafts(ws, "app", *sides), [])
            squash = self.land(7, parent)
            self.assertEqual(worktree.grafts(ws, "app", *sides), [])
            git("fetch", "-q", "origin", cwd=self.main)
            found = worktree.grafts(ws, "app", *sides)
        self.assertEqual([entry.commit for entry in found], [squash])

    def test_the_merge_keeps_mains_change_wherever_the_squash_commit_comes_from(self) -> None:
        parent = self.branch("feat/parent")
        self.line(parent, "one", "parent")
        self.pushed(parent)
        with self.subTest("a ready PR's head taken before its squash merge"):
            child = self.taken("feat/early")
            self.write(child, "early.txt", "early\n")
            git("merge", "-q", "--no-ff", "--no-edit", "origin/feat/parent", cwd=child)
            self.pushed(child)
            stacked = self.branch("feat/y", "feat/parent")
            self.write(stacked, "y.txt", "y\n")
            self.pushed(stacked)
            self.land(7, parent)
            self.on_main("parent", "one")
            self.merge("feat/early")
            self.assertEqual(self.lines(child)[0], "one")
        with self.subTest("another feature brings the squash commit"):
            through = self.branch("feat/through")
            self.pushed(through)
            child = self.taken("feat/y")
            self.merge("feat/y", "feat/through")
            self.assertEqual(self.lines(child)[0], "one")
        with self.subTest("the feature holds the squash commit, the base the parent's commits"):
            child = self.taken("feat/after")
            self.write(child, "after.txt", "after\n")
            sibling = self.branch("feat/z", "feat/parent")
            self.write(sibling, "z.txt", "z\n")
            self.pushed(sibling)
            self.merge("feat/after", "feat/z")
            self.assertEqual(self.lines(child)[0], "one")

    def test_two_features_that_took_main_merge_without_a_conflict(self) -> None:
        parent, child = self.stacked()
        sibling = self.branch("feat/s", "feat/parent")
        self.write(sibling, "s.txt", "s\n")
        self.pushed(sibling)
        self.land(7, parent)
        self.on_main("five", "main")
        self.taken("feat/s")
        self.merge("feat/x")
        self.merge("feat/s")
        self.line(child, "parent", "child")
        self.merge("feat/x", "feat/s")
        self.assertEqual(self.lines(child)[0], "child")
        self.assertTrue((child / "s.txt").is_file())

    def test_a_conflict_stops_the_merge_once_abort_drops_it_and_continue_finishes_it(self) -> None:
        parent, child = self.stacked()
        self.land(7, parent)
        self.on_main("parent", "main")
        self.line(child, "parent", "child")
        head = self.head("HEAD", child)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "app"
        self.assertIn("conflicts in lines.txt", self.merge("feat/x", ok=False).stderr)
        self.merge("--abort", "feat/x")
        self.assertEqual(self.head("HEAD", child), head)
        self.assertFalse(checkout.exists())
        self.merge("feat/x", ok=False)
        self.write(checkout, "lines.txt", self.LINES.replace("one", "both"))
        self.merge("--continue", "feat/x")
        self.assertEqual(self.lines(child)[0], "both")
        self.assertEqual(self.changed(child), ["child.txt", "lines.txt"])

    def test_a_merge_whose_base_holds_unread_merged_prs_refuses_leaving_the_feature(self) -> None:
        parent, child = self.stacked()
        self.land(7, parent)
        head = self.head("HEAD", child)
        self.host.deny("/repos/example/app/pulls", 503, "unavailable")
        stderr = self.merge("feat/x", ok=False).stderr
        self.assertIn("cannot read the merged PRs of app", stderr)
        self.assertIn("run `epc feature merge feat/x --repo app` again", stderr)
        self.assertEqual(self.head("HEAD", child), head)
        self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_sync_removes_a_merged_feature_and_keeps_one_holding_a_later_commit(self) -> None:
        done, kept = [], {}
        for number, method in enumerate(METHODS, 7):
            for later in (False, True):
                name = f"feat/{method}-{later}"
                checkout = self.taken(name)
                self.write(checkout, f"{name[5:]}.txt", "work\n")
                git("push", "-q", "-u", "origin", name, cwd=checkout)
                pull = number + 10 * later
                self.land(pull, checkout, method)
                if later:
                    self.write(checkout, "later.txt", "later\n")
                    git("push", "-q", "origin", name, cwd=checkout)
                    kept[name] = pull
                else:
                    done.append(checkout)
                # A new open PR changes neither answer.
                head = self.head("HEAD", checkout)
                self.host.pull("example/app", pull + 20, "alice", head=name, sha=head, draft=True)
        run = self.epc("sync", cwd=self.ws, check=False)
        self.assertEqual([path for path in done if path.exists()], [])
        self.assertEqual(self.branches(self.ws), sorted([*kept, "main"]))
        for name, pull in kept.items():
            folder = self.ws / name
            self.assertTrue(folder.exists())
            (line,) = [line for line in run.stdout.splitlines() if f"kept {folder}" in line]
            self.assertIn(f"example/app#{pull}", line)

    def test_epc_sync_and_worktree_remove_keep_a_branch_while_the_merged_prs_go_unread(
        self,
    ) -> None:
        done = self.taken("feat/done")
        self.write(done, "done.txt", "work\n")
        git("push", "-q", "-u", "origin", "feat/done", cwd=done)
        self.host.deny("/repos/example/app/pulls", 503, "unavailable")
        self.epc("sync", cwd=self.ws, check=False)
        stderr = self.refused("feat/done", cwd=self.ws, action="remove")
        self.assertIn("cannot read the merged PRs", stderr)
        self.assertIn("run `epc worktree remove feat/done` again", stderr)
        self.assertIn("feat/done", self.branches(self.ws))
        self.assertTrue(done.is_dir())

    def test_a_merge_refuses_where_git_reads_no_replacement(self) -> None:
        parent, child = self.stacked()
        self.land(7, parent)
        self.on_main("parent", "main")
        head = self.head("HEAD", child)
        git("config", "core.useReplaceRefs", "false", cwd=self.main)
        self.assertIn("core.useReplaceRefs", self.merge("feat/x", ok=False).stderr)
        self.assertEqual(self.head("HEAD", child), head)

    def test_a_feature_stacked_on_a_squash_merged_feature_finishes_its_own_work(self) -> None:
        parent = self.taken("fix/p")
        (parent / "p.txt").write_text("parent\n")
        git("add", "-A", cwd=parent)
        git("commit", "-qm", "fix: parent\n\nTask: #11.1", cwd=parent)
        git("push", "-q", "-u", "origin", "fix/p", cwd=parent)
        self.one_task_issue("fix/c")
        self.epc("feature", "start", "fix/c", "--base", "fix/p", cwd=self.ws)
        self.epc("task", "start", "app#12.1", cwd=self.ws)
        task = self.ws / ".tasks" / "fix/c" / "app-12.1" / "app"
        self.commit(task, "c.txt")
        self.land(7, parent)
        git("branch", "-qD", "fix/p", cwd=self.bare)
        self.epc("sync", cwd=self.ws, check=False)
        args = ["app#12.1", "-m", "fix: child"]
        run = self.epc("task", "finish", *args, cwd=self.ws, check=False)
        self.assertNotIn("already", run.stdout)
        self.assertEqual(
            git("show", "fix/c:c.txt", cwd=self.main), "c.txt", run.stdout + run.stderr
        )

    def test_epc_sync_names_no_parents_task_on_a_child(self) -> None:
        for number, branch in ((18, "feat/parent"), (19, "feat/x")):
            self.host.issue(
                "example/app",
                number,
                "alice",
                title=f"`{branch}`: a feature",
                body=f"## Tasks\n\n- [ ] `#{number}.1` One: Planned",
                state="closed" if number == 18 else "open",
            )
        parent = self.branch("feat/parent")
        self.line(parent, "one", "parent")
        git(
            "commit",
            "-q",
            "--amend",
            "-m",
            "feat: parent\n\nTask: #18.1",
            cwd=parent,
        )
        self.pushed(parent)
        child = self.branch("feat/x", "feat/parent")
        self.write(child, "child.txt", "child\n")
        self.pushed(child)
        self.taken("feat/x")
        self.land(7, parent)
        self.host.edit("example/app", 7, "2999-01-01T00:00:00Z", body="- Closes #18")
        run = self.epc("sync", cwd=self.ws, check=False)
        self.assertNotIn("Traceback", run.stderr)
        self.assertIn("feat/x", run.stdout)
        self.assertNotIn("app#18.1", run.stdout + run.stderr)

    def host_session(self) -> provider.Session:
        host = tracking.served(config.load_workspace(self.ws), "app")[0]
        assert host is not None
        return provider.session_of(host)

    def test_merged_pulls_reads_a_second_page_and_stops_at_since(self) -> None:
        stamps = ["2030-01-01T00:00:00Z"] * 99 + [
            f"{year}-01-01T00:00:00Z" for year in (2027, 2026, 2020)
        ]
        for number, stamp in enumerate(stamps, 1):
            self.host.pull("example/app", number, "alice", head=f"feat/{number}", merged=True)
            self.host.pulls["example/app"][number]["updated_at"] = stamp
        with mock.patch.dict(os.environ, self.env, clear=True):
            session = self.host_session()

            def numbers(tip: str, since: str) -> set[int]:
                return {pull.number for pull in session.merged_pulls("example/app", tip, since)}

            self.assertEqual(numbers("one", "2029-01-01T00:00:00Z"), set(range(1, 100)))
            self.assertEqual([at for at in self.host.server.requests if "page=2" in at], [])
            # A tip of its own, so that one call reads both pages.
            self.assertEqual(numbers("two", "2025-01-01T00:00:00Z"), set(range(1, 102)))

    def one_task_issue(self, branch: str) -> None:
        self.host.issue(
            "example/app",
            12,
            "alice",
            title=f"`{branch}`: a feature",
            body="## Tasks\n\n- [ ] `#12.1` One: Planned",
        )

    def test_a_draft_and_a_ready_sibling_clean_past_their_squashed_parent_raise_no_conflict(
        self,
    ) -> None:
        parent, child = self.stacked()
        sibling = self.branch("feat/s", "feat/parent")
        self.write(sibling, "s.txt", "s\n")
        self.pushed(sibling)
        self.land(7, parent)
        self.on_main("parent", "main")
        other = self.taken("feat/s")
        self.merge("feat/x")
        self.merge("feat/s")
        self.line(child, "main", "child")
        self.pushed(child)
        for number, checkout, draft in ((20, child, True), (21, other, False)):
            head = self.head("HEAD", checkout)
            self.host.pull(
                "example/app",
                number,
                "alice",
                head=f"feat/{checkout.parent.name}",
                sha=head,
                draft=draft,
            )
        with mock.patch.dict(os.environ, self.env, clear=True):
            session = self.host_session()
            pull = session.pull("example/app", 20)
            self.assertEqual(items.conflict_gates(session, pull, self.ws, False), [])

    def test_a_merge_takes_the_base_commit_it_counted_where_another_fetch_moves_the_ref(
        self,
    ) -> None:
        parent, child = self.stacked()
        self.land(7, parent)
        main = self.on_main("five", "main")
        other = self.scratch()
        later = self.line(other, "three", "later")
        git("push", "-q", "origin", "HEAD:refs/heads/later", cwd=other)
        shim = self.dir / "shim" / "git"
        shim.parent.mkdir()
        # Moves origin/main once the merge has counted its squashes, as another run's fetch would.
        shim.write_text(
            "#!/bin/sh\n"
            f"real={shutil.which('git')}\n"
            'case "$*" in *"worktree add"*merge*) '
            f'"$real" -C {shlex.quote(str(self.main))} update-ref refs/remotes/origin/main {later};; esac\n'
            'exec "$real" "$@"\n'
        )
        shim.chmod(0o755)
        self.env = dict(self.env, PATH=f"{shim.parent}:{self.env['PATH']}")
        self.merge("feat/x")
        self.assertEqual(self.head("origin/main", self.main), later)
        self.assertEqual(self.head("HEAD^2", child), main)

    def test_a_replacement_of_a_live_run_stays_while_another_runs(self) -> None:
        parent, _ = self.stacked()
        squash = self.land(7, parent)
        git("fetch", "-q", "origin", cwd=self.main)
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        held = f"refs/epicycle/grafts/{other.pid}-0/{squash}"
        git("update-ref", held, squash, cwd=self.main)
        with mock.patch.dict(os.environ, self.env, clear=True):
            ws = config.load_workspace(self.ws)
            squashes = worktree.grafts(ws, "app", "feat/x", "origin/main")
            with worktree.replacing(self.main, squashes):
                pass
        self.assertEqual(
            git("for-each-ref", "--format=%(refname)", "refs/epicycle", cwd=self.main), held
        )

    def test_a_merge_killed_after_its_replacements_are_written_finishes_when_run_again(
        self,
    ) -> None:
        parent, child = self.stacked()
        self.land(7, parent)
        self.on_main("parent", "main")
        shim = self.dir / "shim" / "git"
        shim.parent.mkdir()
        # Kills epc's process as git starts the merge under replacements.
        shim.write_text(
            "#!/bin/sh\n"
            'case "$GIT_REPLACE_REF_BASE $*" in "refs/epicycle/"*" merge -q "*) kill -9 $PPID; exit 1;; esac\n'
            f'exec {shutil.which("git")} "$@"\n'
        )
        shim.chmod(0o755)
        path, self.env = self.env, dict(self.env, PATH=f"{shim.parent}:{self.env['PATH']}")
        self.epc("feature", "merge", "feat/x", cwd=self.ws, check=False)
        self.assertNotEqual(git("for-each-ref", "refs/epicycle", cwd=self.main), "")
        self.env = path
        self.merge("feat/x")
        self.assertEqual(self.lines(child)[0], "main")


class FeatureCheckTest(WorktreeTestCase):
    KEY = "branch.feat/x.epc-checked"

    def checked(
        self, merge: str = 'echo "feature $(pwd -P)" >>"$KIT_TEST_LOG"'
    ) -> tuple[Path, Path]:
        """Returns (the feature worktree, the primary checkout)."""
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["check"] = {"task": "true", "feature": merge}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("feature", "start", "feat/x", cwd=self.ws)
        feature = self.ws / "feat/x" / "plain"
        self.commit(feature)
        self.log.unlink(missing_ok=True)
        return feature, self.ws / "main" / "plain"

    def test_epc_feature_check_feat_x_runs_check_feature_in_its_feature_worktree_and_records_the_head_in_branch_feat_x_epc_checked(
        self,
    ) -> None:
        feature, primary = self.checked()
        out = self.epc("feature", "check", "feat/x", cwd=self.ws).stdout
        head = self.head("HEAD", feature)
        self.assertEqual(self.log.read_text().splitlines(), [f"feature {feature}"])
        self.assertEqual(self.branch_config(self.KEY, primary), head)
        self.assertIn(f"epc: checked feat/x of plain at {head[:12]}\n", out)

    def test_epc_feature_check_runs_checkout_setup_first_and_a_failed_one_leaves_the_head_unchecked(
        self,
    ) -> None:
        feature, primary = self.checked()

        def entry(setup: str) -> None:
            data = json.loads((self.ws / "epicycle.json").read_text())
            data["repos"]["plain"]["check"] = {"feature": 'cmp lock "$KIT_TEST_LOG"'}
            data["repos"]["plain"]["checkout"] = {"setup": setup}
            (self.ws / "epicycle.json").write_text(json.dumps(data))

        entry('cp lock "$KIT_TEST_LOG"')
        self.commit(feature, "lock")
        self.epc("feature", "check", "feat/x", cwd=self.ws)
        checked = self.head("HEAD", feature)
        self.assertEqual(self.branch_config(self.KEY, primary), checked)

        entry("exit 3")
        self.commit(feature, "more.txt")
        stderr = self.refused("feat/x", cwd=self.ws, action="check")
        head = self.head("HEAD", feature)
        for value in (
            f"checkout.setup exited 3 in {feature}",
            f"{head[:12]} of feat/x in plain",
            "`epc feature check feat/x`",
        ):
            self.assertIn(value, stderr)
        self.assertEqual(self.branch_config(self.KEY, primary), checked)

    def test_a_setup_that_stages_a_write_of_a_tracked_file_leaves_the_head_unchecked(self) -> None:
        feature, primary = self.checked()
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["checkout"] = {"setup": "echo more >>work.txt && git add work.txt"}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        stderr = self.refused("feat/x", cwd=self.ws, action="check")
        self.assertIn("work.txt", stderr)
        self.assertIn("stays unchecked", stderr)
        self.assertEqual(self.branch_config(self.KEY, primary), "")

    def test_epc_feature_check_runs_no_setup_where_the_repo_names_no_feature_check(self) -> None:
        feature, primary = self.checked()
        data = json.loads((self.ws / "epicycle.json").read_text())
        del data["repos"]["plain"]["check"]
        data["repos"]["plain"]["checkout"] = {"setup": "exit 3"}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("feature", "check", "feat/x", cwd=self.ws)
        self.assertEqual(self.branch_config(self.KEY, primary), self.head("HEAD", feature))

    def test_epc_feature_check_records_no_head_that_githubs_checks_alone_can_pass(self) -> None:
        ws = self.workspace("app", "other")
        self.epc("feature", "start", "feat/x", "--repo", "app", "--repo", "other", cwd=ws)
        app, other = (ws / "feat/x" / name for name in ("app", "other"))
        (app / ".github" / "workflows").mkdir(parents=True)
        self.commit(app, ".github/workflows/ci.yml")
        self.checking(app, {"commit": "true"})
        stderr = self.refused("feat/x", "--repo", "app", cwd=ws, action="check")
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn("app", stderr)
        self.assertIn("GitHub", stderr)
        # The other repo's check still runs.
        self.epc("feature", "check", "feat/x", cwd=ws)
        self.assertEqual(self.branch_config(self.KEY, ws / "main/app"), "")
        self.assertEqual(self.branch_config(self.KEY, ws / "main/other"), self.head("HEAD", other))

    def test_a_clean_merge_that_changes_the_files_leaves_the_feature_check_to_run_again(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.checking(feature, 'echo ran >>"$KIT_TEST_LOG"')

        def runs() -> int:
            self.epc("feature", "check", "feat/x", cwd=ws)
            return self.log.read_text().splitlines().count("ran")

        self.assertEqual((runs(), runs()), (1, 1))
        self.push_commit("app")
        self.epc("feature", "merge", "feat/x", cwd=ws)
        self.assertEqual(runs(), 2)

    def test_epc_feature_check_runs_again_where_the_checkout_names_no_check_of_its_own(
        self,
    ) -> None:
        feature, _ = self.checked()

        def entry(check: object) -> None:
            data = json.loads((self.ws / "epicycle.json").read_text())
            data["repos"]["plain"].pop("check", None)
            data["repos"]["plain"].update({"check": check} if check else {})
            (self.ws / "epicycle.json").write_text(json.dumps(data))

        entry(None)
        for _ in range(2):
            run = self.epc("feature", "check", "feat/x", cwd=self.ws)
            self.assertIn("plain has no check", run.stderr)
        entry({"feature": "exit 3"})
        self.assertIn("exit 3", self.refused("feat/x", cwd=self.ws, action="check"))

    def test_epc_feature_check_in_a_feature_that_trails_the_adoption_names_the_merge_that_ends_it(
        self,
    ) -> None:
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        self.epc("feature", "start", "feat/x", cwd=self.ws)
        primary = self.ws / "main" / "plain"
        (primary / "epicycle.json").write_text(json.dumps({"check": "true"}))
        git("add", "epicycle.json", cwd=primary)
        git("commit", "-qm", "chore: adopt", cwd=primary)
        git(*HOOKLESS, "push", "-q", "origin", "HEAD:main", cwd=primary)
        run = self.epc("feature", "check", "feat/x", cwd=self.ws)
        self.assertIn("run `epc feature merge feat/x`", run.stderr)
        self.epc("feature", "merge", "feat/x", cwd=self.ws)
        run = self.epc("feature", "check", "feat/x", cwd=self.ws)
        self.assertNotIn("no epicycle.json", run.stderr)

    def test_epc_feature_check_records_nothing_where_check_feature_fails(self) -> None:
        feature, primary = self.checked(merge="exit 3")
        stderr = self.refused("feat/x", cwd=self.ws, action="check")
        head = self.head("HEAD", feature)
        for value in (
            "`exit 3` failed (exit 3)",
            f"{head[:12]} of feat/x in plain",
            "`epc feature check feat/x`",
        ):
            self.assertIn(value, stderr)
        self.assertEqual(self.branch_config(self.KEY, primary), "")

    def test_a_change_during_epc_feature_check_records_no_pass_and_names_the_path(self) -> None:
        edits = {
            "an edit": "echo edited >>work.txt",
            "a new file": "echo new >new.txt",
            "a staged edit": "echo edited >>work.txt && git add work.txt",
            "a commit": "git commit -q --allow-empty -m 'feat: more'",
        }
        feature, primary = self.checked()
        head, data = self.head("HEAD", feature), json.loads((self.ws / "epicycle.json").read_text())
        for name, edit in edits.items():
            with self.subTest(name):
                data["repos"]["plain"]["check"] = {"feature": edit}
                (self.ws / "epicycle.json").write_text(json.dumps(data))
                stderr = self.refused("feat/x", cwd=self.ws, action="check")
                self.assertEqual(self.branch_config(self.KEY, primary), "")
                changed = {"a new file": "new.txt", "a commit": self.head("HEAD", feature)[:12]}
                self.assertIn(changed.get(name, "work.txt"), stderr)
                self.assertIn("run `epc feature check feat/x` again", stderr)
                git("reset", "-q", "--hard", head, cwd=feature)
                git("clean", "-qfd", cwd=feature)

    def test_epc_feature_check_passes_a_config_error_through_unchanged(self) -> None:
        feature, primary = self.checked()
        (feature / "epicycle.json").write_text("[")
        git("add", "epicycle.json", cwd=feature)
        git(
            *HOOKLESS,
            "commit",
            "-qm",
            "chore: break the config",
            cwd=feature,
        )
        stderr = self.refused("feat/x", cwd=self.ws, action="check")
        self.assertTrue(
            stderr.startswith(f"epc feature check: cannot read the epicycle.json of {feature}: "),
            stderr,
        )
        self.assertNotIn("stays unchecked", stderr)
        self.assertEqual(self.branch_config(self.KEY, primary), "")

    def test_epc_feature_check_refuses_an_unreadable_config_before_any_check_runs(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app,lib", cwd=ws)
        ran = self.dir / "ran"
        for name, text in (
            ("app", json.dumps({"check": {"task": f"touch {ran}"}})),
            ("lib", "["),
        ):
            checkout = ws / "feat/x" / name
            (checkout / "epicycle.json").write_text(text)
            git(*HOOKLESS, "commit", "-qam", "chore: edit the config", cwd=checkout)
        stderr = self.refused("feat/x", "--repo", "app,lib", cwd=ws, action="check")
        self.assertIn(str(ws / "feat/x" / "lib"), stderr)
        self.assertFalse(ran.exists())

    def test_epc_feature_check_refuses_a_feature_worktree_off_a_clean_branch_recording_nothing(
        self,
    ) -> None:
        feature, primary = self.checked()

        def refused() -> str:
            return self.refused("feat/x", cwd=self.ws, action="check")

        def kept() -> None:
            self.assertFalse(self.log.exists())
            self.assertEqual(self.branch_config(self.KEY, primary), "")

        with self.subTest("uncommitted changes"):
            (feature / "loose.txt").write_text("loose\n")
            said = refused()
            self.assertIn(str(feature), said)
            self.assertIn("loose.txt", said)
            kept()
        (feature / "loose.txt").unlink()
        with self.subTest("a detached HEAD"):
            git("switch", "-q", "--detach", cwd=feature)
            self.assertIn(
                f"the feature worktree {feature} is detached; ask the user to run", refused()
            )
            kept()
        with self.subTest("another branch checked out"):
            git("switch", "-q", "-c", "other", cwd=feature)
            self.assertIn(
                f"{feature} has other checked out in place of feat/x; ask the user to run",
                refused(),
            )
            kept()


class RepoFolderItemTest(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace("app", "web")
        self.host.repo("owner/app")
        self.host.permission("owner/app", "alice", "write")
        self.host.issue("owner/app", 3, "alice", title="The epic", body="## Aim\n\nOne.")
        body = "- Base: `main`\n\n## Tasks\n\n- [ ] `#7.1` First: Planned\n"
        self.host.issue("owner/app", 7, "alice", title="`feat/x`: a feature", body=body)
        self.host.set_status("owner/app", 7, "Backlog")
        self.host.sub_issues("owner/app", 3)

    def test_epc_issue_view_and_pr_view_read_the_item_of_the_repo_folder(self) -> None:
        self.host.pull("owner/app", 9, "alice", head="feat/x", title="The change")
        self.assertIn("owner/app#7", self.epc("issue", "view", "app#7").stdout)
        self.assertIn("owner/app#9", self.epc("pr", "view", "9", "-R", "app").stdout)

    def test_epc_plan_move_of_folder_items_puts_the_feature_under_the_epic(self) -> None:
        self.epc("plan", "move", "app#7", "--epic", "app#3")
        self.assertEqual(self.host.subs[("owner/app", 3)], [("owner/app", 7)])

    def test_epc_feature_start_of_an_item_with_repo_naming_another_starts_nothing(self) -> None:
        refused = self.epc("feature", "start", "app#7", "--repo", "web", ok=False)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("owner/app#7 names an issue of app", refused.stderr)
        self.assertIn("leave `--repo` out, or name an issue of web", refused.stderr)
        self.assertFalse((self.ws / "feat/x").exists())


if __name__ == "__main__":
    unittest.main()
