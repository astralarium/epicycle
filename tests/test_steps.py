"""epc next, work.work and the steps the workspace's state calls for."""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

from cases import CHECKED
from cases import StepsCase
from cases import add_upstream
from cases import starts
from cases import step_lines
from hoststub import NAME
from hoststub import land
from hoststub import orchestrator
from kit import ENV
from kit import ROOT
from kit import epc_env
from kit import git

from epicycle import autopilot
from epicycle import cli
from epicycle import config
from epicycle import fields
from epicycle import git as kit_git
from epicycle import history
from epicycle import provider
from epicycle import review
from epicycle import steps
from epicycle import sync
from epicycle import tracking
from epicycle import work
from epicycle.git import Failure
from epicycle.git import stale_base

if TYPE_CHECKING:
    from collections.abc import Callable


class SyncStepTest(StepsCase):
    def test_epc_next_prints_nothing_and_exits_0_in_a_workspace_level_with_origin_whose_prs_call_for_no_step(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.assertEqual(step_lines(self.epc("next").stdout.splitlines()), [])

    def test_epc_next_states_last_that_no_autopilot_runs_and_not_while_one_does(self) -> None:
        self.advance(fetch=False)
        lock = self.ws / ".epicycle" / autopilot.LOCK
        lines = self.epc("next").stdout.splitlines()
        self.assertEqual((len(lines), lines[-1]), (2, steps.NO_AUTOPILOT), lines)
        self.assertTrue(lines[-1].endswith("run `epc autopilot`"), lines)
        self.assertFalse(lock.exists())
        with autopilot.alone(self.ws):
            self.assertNotIn(steps.NO_AUTOPILOT, self.epc("next").stdout.splitlines())
        self.assertEqual(self.epc("next").stdout.splitlines()[-1], steps.NO_AUTOPILOT)
        with self.subTest("no repo with a host"):
            config_file = self.ws / "epicycle.json"
            config_file.write_text(config_file.read_text().replace("github.com", "example.invalid"))
            self.assertNotIn(steps.NO_AUTOPILOT, self.epc("next").stdout.splitlines())

    def test_epc_next_names_epc_sync_where_origins_default_branch_holds_a_commit_the_primary_lacks(
        self,
    ) -> None:
        sha = self.advance(fetch=False)
        lines = self.next()
        self.assertEqual(self.commands(lines), ["epc sync"])
        self.assertIn(sha[:12], lines[0])

    def test_epc_next_names_epc_sync_where_origins_branch_of_a_local_features_base_holds_a_commit_the_primary_lacks(
        self,
    ) -> None:
        self.make("feat/x", 12)
        self.host.feature("owner/repo", 14, "feat/y")
        self.epc("feature", "start", "feat/y", "--base", "feat/x", "--peers", "none")
        self.advance("feat/x", fetch=False)
        self.assertEqual(self.commands(), ["epc sync"])

    def test_epc_next_names_epc_sync_for_a_ready_prs_branch_beside_an_owned_feature_and_no_merge_of_that_head_until_the_primary_holds_it(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/y", 14)
        self.epic(("repo", 12), ("repo", 14))
        new = self.advance("feat/x", name="feat-y.txt", fetch=False)
        self.pr("feat/x", 12, 13, False, new)
        self.assertIn("epc sync", self.commands())
        self.assertEqual(self.merges(), [])
        git("fetch", "-q", "origin", cwd=self.primary)
        self.assertEqual(self.merges(), ["epc feature merge feat/y feat/x"])

    def test_epc_next_names_epc_sync_where_a_primary_can_fast_forward_to_its_upstream(self) -> None:
        self.advance(forward=False)
        self.assertEqual(self.commands(), ["epc sync"])

    def test_epc_next_names_a_merged_features_epc_sync_once_naming_it(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.merged_origin()
        git("fetch", "-q", "origin", cwd=self.primary)
        git("merge", "-q", "--ff-only", "origin/main", cwd=self.primary)
        lines = self.next()
        with self.subTest("the sync comes first"):
            self.assertEqual(self.commands(lines)[0], "epc sync")
        with self.subTest("the feature is named once"):
            self.assertEqual(lines[0].count("feat/x"), 1, lines)

    def test_epc_next_names_no_epc_sync_for_a_merged_feature_epc_sync_keeps(self) -> None:
        checkout, _ = self.make("feat/x", 12, pull=13)
        self.merged_origin()
        git("fetch", "-q", "origin", cwd=self.primary)
        git("merge", "-q", "--ff-only", "origin/main", cwd=self.primary)
        (checkout / "scratch.txt").write_text("uncommitted\n")
        self.assertEqual(self.next(), [])

    CANCEL = "epc task cancel repo#12.1 --reason <text>"

    def left(self, owner: str | None = None, commits: bool = True) -> tuple[Path, str]:
        """(the worktree of a task that the merge of its feature's PR left behind, its commit).
        Without commits it holds an uncommitted file."""
        _, sha = self.make("feat/x", 12, pull=13, owner=owner)
        self.start_task(12, "feat/x")
        checkout = self.ws / ".tasks" / "feat/x" / "repo-12.1" / "repo"
        if commits:
            commit = self.commit(checkout, "feat: left", name="left.txt")
        else:
            (checkout / "left.txt").write_text("left\n")
            commit = git("rev-parse", "HEAD", cwd=checkout)
        self.merged_origin()
        git("fetch", "-q", "origin", cwd=self.primary)
        git("merge", "-q", "--ff-only", "origin/main", cwd=self.primary)
        self.host.pull("owner/repo", 13, "alice", head="feat/x", merged=True, sha=sha)
        self.host.edit("owner/repo", 12, state="closed")
        return checkout, commit[:12]

    def kept(self, env: dict[str, str] | None = None) -> str:
        """Why epc sync keeps the folder of feat/x."""
        (line,) = [
            line
            for line in self.epc("sync", env=env).stdout.splitlines()
            if line.startswith("epc: kept ") and "feat/x: " in line
        ]
        return line

    def test_a_task_a_merge_left_behind_names_its_commit_and_then_a_cancel_that_ends_it(
        self,
    ) -> None:
        checkout, commit = self.left()
        (step,) = self.next()
        self.assertTrue(step.startswith("repo#12.1: "), step)
        for line in (self.kept(), step):
            with self.subTest(line):
                for value in (commit, "owner/repo#13"):
                    self.assertIn(value, line)
                self.assertEqual(re.findall("`(.*?)`", line), [self.CANCEL])
        self.assertNotIn("state=open", self.epc("sync").stdout)
        for state in ("closed", "open"):
            self.host.edit("owner/repo", 12, state=state)
            for args in (
                ("task", "finish", "repo#12.1"),
                ("task", "finish", "repo#12.1", "-m", "feat: left"),
                ("task", "start", "repo#12.1"),
                ("worktree", "remove", "repo#12.1"),
            ):
                with self.subTest(args, state=state):
                    run = self.epc(*args, ok=False)
                    self.assertEqual(run.returncode, 1, run.stdout)
                    for value in (commit, "owner/repo#13"):
                        self.assertIn(value, run.stderr)
                    self.assertEqual(re.findall("`(.*?)`", run.stderr), [self.CANCEL])
        section = "## `#12.1` First\n\n- **Waits for**: #12.2"
        for line in (
            "- [ ] `#12.1` First: Blocked by #40",
            "- ~~`#12.1` First~~: Cancelled: no",
            "- [ ] `#12.1` First: Planned",
        ):
            text = f"## Tasks\n\n{line}\n- [ ] `#12.2` Second: Planned\n\n{section}"
            self.host.edit("owner/repo", 12, body=text)
            for args in (("start", "repo#12.1"), ("finish", "repo#12.1", "-m", "feat: left")):
                with self.subTest("the merge comes before the line", line=line, args=args):
                    said = self.epc("task", *args, ok=False).stderr
                    self.assertEqual(re.findall("`(.*?)`", said), [self.CANCEL])
        self.host.edit("owner/repo", 12, state="closed")
        run = self.epc("task", "cancel", "repo#12.1", "--reason", "dropped")
        self.assertIn(commit, run.stdout)
        self.assertFalse(checkout.exists())
        self.assertEqual(git("branch", "--list", "task/*", cwd=self.primary), "")
        self.assertEqual(self.commands(), ["epc sync"])
        self.epc("sync")
        self.assertFalse((self.ws / "feat/x").exists())
        self.assertEqual(self.next(), [])

    def test_a_cancel_after_the_merge_only_removes_the_task_here_though_the_pr_holds_its_commit(
        self,
    ) -> None:
        checkout, _ = self.left()
        feature = self.ws / "feat/x" / "repo"
        sha = self.commit(feature, "feat: left\n\nTask: #12.1", name="landed.txt")
        git("push", "-q", "origin", "feat/x", cwd=feature)
        git("reset", "-q", "--hard", "HEAD^", cwd=feature)
        self.host.pulls["owner/repo"][13]["head"]["sha"] = sha
        issue = self.host.issues["owner/repo"][12]
        before = issue["body"]
        self.epc("task", "cancel", "repo#12.1", "--reason", "dropped")
        self.assertFalse(checkout.exists())
        self.merged_origin(squash=True)
        git("push", "-q", str(self.origin()), ":feat/x", cwd=feature)
        finished = f"git revert {sha[:12]}"

        def refuses(said: str, state: str = "open") -> None:
            self.host.edit("owner/repo", 12, state=state)
            run = self.epc("task", "cancel", "repo#12.1", "--reason", "dropped", ok=False)
            self.assertEqual(run.returncode, 1, run.stdout)
            self.assertIn(said, run.stderr)
            self.assertNotIn("state=open", run.stderr)

        refuses("owner/repo#13", state="closed")
        refuses(finished)
        self.epc("sync")
        self.assertEqual(git("branch", "--list", "feat/x", cwd=self.primary), "")
        git("reflog", "expire", "--expire=now", "--all", cwd=self.primary)
        git("gc", "-q", "--prune=now", cwd=self.primary)
        with self.subTest("origin lacks the PR's head"):
            refuses("run `epc task cancel repo#12.1 --reason dropped` again")
        git("update-ref", "refs/pull/13/head", sha, cwd=self.origin())
        with self.subTest("the primary lacks the PR's head"):
            refuses(finished)
        self.assertEqual(issue["body"], before)

    def test_a_task_left_behind_is_named_whatever_else_keeps_its_folder(self) -> None:
        checkout, commit = self.left()
        (checkout / "more.txt").write_text("more\n")
        (step,) = self.next()
        removed = self.epc("worktree", "remove", "repo#12.1", ok=False).stderr
        for said in (step, self.kept(), removed):
            with self.subTest(said):
                self.assertIn(commit, said)
                self.assertIn(str(checkout), said)
                self.assertEqual(re.findall("`(.*?)`", said), [self.CANCEL])
        git("switch", "-q", "-c", "other", cwd=checkout)
        for said in (self.kept(), self.epc("worktree", "remove", "repo#12.1", ok=False).stderr):
            with self.subTest("another branch", said=said):
                self.assertEqual(said.count(commit), 1)
                self.assertEqual(re.findall("`(.*?)`", said), [self.CANCEL])

    def test_work_after_a_tasks_commit_is_named_by_each_last_commit_of_it(self) -> None:
        checkout, commit = self.left()
        landed = "feat: first\n\nTask: #12.1"
        feature = self.ws / "feat/x" / "repo"
        landed = self.commit(feature, landed, name="landed.txt")
        git("push", "-q", "origin", "feat/x", cwd=feature)
        self.host.pulls["owner/repo"][13]["head"]["sha"] = landed
        self.merged_origin()
        body = f"## Tasks\n\n- [x] `#12.1` First: {landed[:12]}"
        self.host.edit("owner/repo", 12, body=body, state="open")
        git("checkout", "-q", "--detach", cwd=checkout)
        later = self.commit(checkout, "feat: later", name="later.txt")[:12]

        def said(*commits: str) -> None:
            (step,) = [step for step in self.next() if step.startswith("repo#12.1: ")]
            runs = [
                self.epc(*args, "repo#12.1", ok=False).stderr
                for args in (("task", "start"), ("task", "finish"), ("worktree", "remove"))
            ]
            for line in (step, self.kept(), *runs):
                with self.subTest(line):
                    way_out = line.partition(", merged without ")[2]
                    self.assertEqual(re.findall(r"\b[0-9a-f]{12}\b", way_out), [*commits])
                    self.assertEqual(re.findall("`(.*?)`", line), [self.CANCEL])

        said(later)
        git("checkout", "-q", "--detach", f"{commit}^", cwd=checkout)
        said(commit, self.commit(checkout, "feat: aside", name="aside.txt")[:12])

    def test_a_task_whose_commit_only_the_merge_holds_has_left_no_work(self) -> None:
        self.make("feat/x", 12)
        self.start_task(12, "feat/x")
        checkout, feature = self.ws / ".tasks/feat/x/repo-12.1/repo", self.ws / "feat/x/repo"
        self.commit(checkout, "feat: first", name="first.txt")
        lock = Path(git("rev-parse", "--absolute-git-dir", cwd=feature)) / "index.lock"
        lock.touch()
        self.epc("task", "finish", "repo#12.1", "-m", "feat: first", ok=False)
        lock.unlink()
        sha = git("rev-parse", "feat/x", cwd=self.origin())
        self.assertNotEqual(git("rev-parse", "HEAD", cwd=feature), sha)
        self.host.pull("owner/repo", 13, "alice", head="feat/x", merged=True, sha=sha)
        self.merged_origin()
        for state in ("open", "closed"):
            self.host.edit("owner/repo", 12, state=state)
            runs = [
                self.epc(*args, "repo#12.1", ok=False).stderr
                for args in (("task", "start"), ("task", "finish"), ("worktree", "remove"))
            ]
            for said in (self.kept(), *self.next(), *runs):
                with self.subTest(said, state=state):
                    self.assertNotIn("merged without", said)
                    self.assertEqual(re.findall("`(.*?)`", said), [self.CANCEL])
        self.epc("task", "cancel", "repo#12.1", "--reason", "merged")
        self.epc("sync")
        self.assertFalse((self.ws / "feat/x").exists())

    def test_a_commit_the_merge_of_its_feature_lacks_is_named_until_it_is_dropped(self) -> None:
        feature, sha = self.make("feat/x", 12)
        self.host.pull("owner/repo", 13, "alice", head="feat/x", merged=True, sha=sha)
        self.merged_origin()
        commit = self.commit(feature, "feat: first\n\nTask: #12.1", name="late.txt")[:12]
        self.epc("sync")
        for state in ("open", "closed"):
            self.host.edit("owner/repo", 12, state=state)
            (step,) = self.next()
            finish = self.epc("task", "finish", "repo#12.1", ok=False).stderr
            remove = self.epc("worktree", "remove", "feat/x", ok=False).stderr
            for said in (step, self.kept(), finish, remove):
                with self.subTest(said, state=state):
                    self.assertIn("owner/repo#13", said)
                    self.assertIn(commit, said)
                    (drop,) = re.findall("`(.*?)`", said)
            synced = self.epc("sync").stdout
            self.assertNotIn("state=open", synced)
            self.assertNotIn("epc task finish", synced)
        subprocess.run(shlex.split(drop), check=True, env=ENV)
        self.epc("sync")
        self.assertFalse((self.ws / "feat/x").exists())
        self.assertEqual(self.next(), [])

    def test_a_feature_squash_merged_into_its_base_goes_once_its_prs_head_holds_it(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                feature, sha = self.make("feat/x", 12, name=f"{late}.txt")
                self.host.pull(
                    "owner/repo", 13, "alice", base="feat/w", head="feat/x", merged=True, sha=sha
                )
                if late:
                    self.commit(feature, "feat: first\n\nTask: #12.1", name="late.txt")
                    (drop,) = re.findall("`(.*?)`", self.kept())
                    subprocess.run(shlex.split(drop), check=True, env=ENV)
                self.epc("sync")
                self.assertFalse((self.ws / "feat/x").exists())
                self.assertEqual(git("branch", "--list", "feat/x", cwd=self.primary), "")
                git("push", "-q", "origin", ":feat/x", cwd=self.primary)

    def test_no_printed_command_drops_the_work_of_a_feature_that_reuses_a_merged_ones_name(
        self,
    ) -> None:
        old = git("rev-parse", "main", cwd=self.primary)
        feature, _ = self.make("feat/x", 12)
        self.host.pull("owner/repo", 10, "alice", head="feat/x", merged=True, sha=old)
        self.host.pulls["owner/repo"][10]["closed_at"] = "2025-12-31T00:00:00Z"
        self.host.edit("owner/repo", 12, state="closed")
        for message in ("feat: no trailer", "feat: first\n\nTask: #12.1"):
            self.commit(feature, message, name=f"{len(message)}.txt")
            with self.subTest(message):
                remove = self.epc("worktree", "remove", "feat/x", ok=False).stderr
                said = "\n".join([*self.next(), remove, self.epc("sync", ok=False).stdout])
                self.assertIn("feat/x of repo has commits", said)
                self.assertNotRegex(said, "`[^`]*(reset|cancel|branch -D|worktree remove)")
        self.assertIn("issues/12 -f state=open", said)
        self.assertNotIn("owner/repo#10", said)

    def test_uncommitted_changes_a_merge_left_behind_need_one_cancel_and_no_open_issue(
        self,
    ) -> None:
        checkout, _ = self.left(commits=False)
        for state in ("open", "closed"):
            self.host.edit("owner/repo", 12, state=state)
            (step,) = self.next()
            synced = self.epc("sync").stdout
            self.assertNotIn("state=open", synced)
            finish = self.epc("task", "finish", "repo#12.1", ok=False).stderr
            for said in (step, self.kept(), finish):
                with self.subTest(said, state=state):
                    self.assertIn(str(checkout), said)
                    self.assertEqual(re.findall("`(.*?)`", said), [self.CANCEL])
            for args in (
                ("task", "add", "12", "--title", "More"),
                ("task", "add", "feat/x", "--title", "More"),
                ("feature", "start", "12"),
                *([("feature", "start", "feat/x")] if state == "closed" else []),
            ):
                with self.subTest(args, state=state):
                    run = self.epc(*args, ok=False)
                    self.assertEqual(run.returncode, 1, run.stdout)
                    self.assertIn("owner/repo#13", run.stderr)
                    self.assertEqual(
                        re.findall("`(.*?)`", run.stderr),
                        ["epc feature start <branch> --title <title>"],
                    )
        self.epc("task", "cancel", "repo#12.1", "--reason", "dropped")
        self.epc("sync")
        self.assertFalse((self.ws / "feat/x").exists())
        self.assertEqual(self.next(), [])

    def test_a_task_left_behind_in_another_orchestrators_feature_gets_no_step_and_no_fix(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.left(owner="agents[bot]/00000000")
        env = self.host.app_env()
        self.assertEqual(step_lines(self.epc("next", env=env).stdout.splitlines()), [])
        kept = self.kept(env)
        self.assertIn("repo#12.1", kept)
        self.assertNotIn("run `", kept)

    def test_unfinished_tasks_of_a_feature_with_an_open_pr_cost_epc_next_no_request(self) -> None:
        self.make("feat/x", 12, pull=13)
        before = len(self.host.requests)
        self.next()
        plain = len(self.host.requests) - before
        self.start_task(12, "feat/x")
        self.commit(self.ws / ".tasks" / "feat/x" / "repo-12.1" / "repo", "feat: work")
        before = len(self.host.requests)
        self.next()
        self.assertEqual([path for path in self.host.requests[before:] if "head=" in path], [])
        self.assertLessEqual(len(self.host.requests) - before, plain + 1)

    def test_epc_next_names_no_epc_sync_for_a_primary_diverged_from_its_upstream(self) -> None:
        self.commit(self.primary, "chore: local", name="local.txt")
        self.advance(forward=False)
        self.assertEqual(self.next(), [])


class SyncWorkTest(StepsCase):
    def test_epc_sync_passes_and_epc_next_names_no_sync_for_a_primary_ahead_of_its_upstream(
        self,
    ) -> None:
        self.commit(self.primary, "chore: local", name="local.txt")
        self.assertEqual(self.next(), [])
        with mock.patch.dict(os.environ, {**ENV, **self.host.env()}):
            sync.sync(self.ws)

    def test_epc_sync_fast_forwards_and_removes_what_sync_work_names(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.merged_origin()
        with mock.patch.dict(os.environ, {**ENV, **self.host.env()}):
            sync.sync(self.ws)
        self.assertEqual(
            git("rev-parse", "main", cwd=self.primary),
            git("rev-parse", "origin/main", cwd=self.primary),
        )
        self.assertFalse((self.ws / "feat/x").exists())


class StaleBaseTest(StepsCase):
    PULL = "/repos/owner/repo/pulls/13"

    def stale(self, owner: str | None = None) -> str:
        """An owned feature whose PR holds a commit that main took after the PR recorded its base.
        Returns the recorded base."""
        self.host.git_remote("owner/repo", self.origin())
        checkout, other = self.make("feat/x", 12, owner=owner)
        head = self.commit(checkout, "feat: own", name="own.txt")
        git("push", "-q", "origin", "feat/x", cwd=checkout)
        self.pr("feat/x", 12, 13, True, head, owner=owner)
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", str(self.origin()), str(scratch), cwd=self.ws)
        git("merge", "-q", "--no-ff", "-m", "Merge", other, cwd=scratch)
        git("push", "-q", "origin", "main", cwd=scratch)
        return self.host.answers[self.PULL]["base"]["sha"]

    def writes(self) -> list[tuple[str, object]]:
        return [write for write in self.host.writes if write[0] == self.PULL]

    def test_a_recorded_base_is_stale_only_once_commits_of_the_head_merged_since(self) -> None:
        recorded = self.stale()
        git("fetch", "-q", "origin", cwd=self.primary)
        head = git("rev-parse", "origin/feat/x", cwd=self.primary)
        merged = git("rev-parse", "origin/main", cwd=self.primary)
        own = git(
            "commit-tree", f"{recorded}^{{tree}}", "-p", recorded, "-m", "own", cwd=self.primary
        )
        cases = (
            ("another PR's commits merged", head, recorded, True),
            ("refreshed", head, merged, False),
            ("the base moved only", own, recorded, False),
            ("a recorded base the primary lacks", head, "b" * 40, False),
            ("a head the primary lacks", "c" * 40, recorded, False),
        )
        for name, tip, base_sha, stale in cases:
            with self.subTest(name):
                self.assertEqual(stale_base(self.primary, tip, "main", base_sha), stale)

    def test_epc_next_names_epc_sync_for_a_stale_pr_base(self) -> None:
        self.stale()
        git("fetch", "-q", "origin", cwd=self.primary)
        git("merge", "-q", "--ff-only", "origin/main", cwd=self.primary)
        lines = self.next()
        self.assertIn("epc sync", self.commands(lines))
        self.assertIn("owner/repo#13", lines[0])
        self.assertEqual(self.writes(), [])

    def test_epc_sync_sets_a_stale_pr_base_again_once(self) -> None:
        recorded = self.stale()
        self.assertIn("owner/repo#13", self.epc("sync").stdout)
        self.assertEqual(self.writes(), [(self.PULL, {"base": "main"})])
        self.assertNotEqual(self.host.answers[self.PULL]["base"]["sha"], recorded)
        self.epc("sync")
        self.assertEqual(len(self.writes()), 1)

    def test_epc_sync_leaves_the_stale_base_of_another_owners_pr(self) -> None:
        self.host.app(installed=True)
        self.stale(owner="other[bot]")
        self.epc("sync", env=self.host.app_env())
        self.assertEqual(self.writes(), [])

    def test_epc_sync_notes_a_refused_base_write_with_its_fix_and_exits_0(self) -> None:
        self.stale()
        fix = "`gh api -X PATCH repos/owner/repo/pulls/13 -f base=main`"
        with self.subTest("an agent session without the app"):
            self.host.stored = "token"
            env = {
                "EPICYCLE_AGENT": "1",
                "PATH": self.host.cli(Path(tempfile.mkdtemp(dir=self.ws))),
            }
            self.assertIn(fix, self.epc("sync", env=env).stdout)
        with self.subTest("the host refuses"):
            self.host.refuse(self.PULL, 403)
            self.assertIn(fix, self.epc("sync").stdout)

    def test_epc_sync_sets_a_stale_pr_base_beside_a_feature_two_issues_name(self) -> None:
        self.stale()
        self.make("fix/a", 20)
        self.host.feature("owner/repo", 21, "fix/a")
        run = self.epc("sync", ok=False)
        self.assertEqual(run.stderr.count("have fix/a in their titles"), 1, run.stderr)
        self.assertEqual(self.writes(), [(self.PULL, {"base": "main"})])


class RefusedRepoTest(StepsCase):
    def test_epc_next_names_the_fix_only_for_a_lasting_refusal_of_the_repo_itself(self) -> None:
        limit = {"Retry-After": "60"}
        # path, status, headers, whether the fix is named, whether the rerun is
        cases = (
            ("/repos/owner/repo", 404, {}, True, False),
            ("/repos/owner/repo", 403, {}, True, False),
            ("/repos/owner/repo", 403, limit, False, True),
            ("/repos/owner/repo", 500, {}, False, True),
            ("/repos/owner/repo/pulls", 404, {}, False, False),
        )
        self.make("feat/x", 12)
        for path, status, headers, named, rerun in cases:
            with self.subTest(path=path, status=status, headers=headers):
                self.host.deny(path, status, headers=headers)
                with self.assertRaises(Failure) as raised:
                    self.next()
                self.host.deny(path, None)
                said = str(raised.exception)
                self.assertEqual("repos.repo.remotes.origin" in said, named, said)
                self.assertEqual("run `epc next` again" in said, rerun, said)

    def test_epc_next_names_the_rerun_at_most_once_where_it_has_no_token(self) -> None:
        folder = Path(tempfile.mkdtemp(dir=self.ws))
        env = {"GH_TOKEN": "", "PATH": self.host.cli(folder)}
        self.host.stored = None
        # A lasting refusal names no rerun; a gh that fails otherwise names it once.
        for name, script, times in (("no login", None, 0), ("gh fails", "exit 1", 1)):
            with self.subTest(name):
                if script:
                    (folder / "gh").write_text(f"#!/bin/sh\n{script}\n")
                run = self.epc("next", env=env, ok=False)
                self.assertEqual(run.stderr.count("run `epc next` again"), times, run.stderr)

    def test_epc_next_names_no_repo_where_the_host_refuses_the_apps_token(self) -> None:
        self.host.app(installed=True)
        path = f"/app/installations/{self.host.installations['owner']['id']}/access_tokens"
        refusal = {"message": "This installation has been suspended"}
        self.host.server.posts[path] = lambda data: (403, refusal)
        with (
            mock.patch.object(self, "next_env", self.host.app_env),
            self.assertRaises(Failure) as raised,
        ):
            self.next()
        said = str(raised.exception)
        self.assertIn(refusal["message"], said)
        self.assertNotIn("repos.repo", said)


class OverTest(unittest.TestCase):
    def test_the_step_of_an_epic_that_is_over_names_what_is_left_up_to_its_close(self) -> None:
        def item(number: int, title: str = "", **fields: Any) -> provider.Details:
            entry = provider.Details(
                "owner/repo", number, "issue", "open", "alice", title, "", (), "", "", False
            )
            return replace(entry, **fields)

        def feature(number: int, day: int = 0, owner: str = NAME, **more: Any) -> provider.Details:
            ended = {"state": "closed", "closed": f"2026-01-{day:02}T00:00:00Z"} if day else {}
            body = f"- Owner: `{owner}`"
            return item(number, f"`feat/n{number}`: a feature", body=body, **ended, **more)

        asks = "## Needs attention\n\n- [{}] **release.** Cut v2?"
        record = '<!-- epc-review {"review": "epic", "rounds": [{"ranges": [], "findings": [], "size": "xl"}]} -->'
        reviewed = [{"id": 1, "body": record, "user": {"login": "alice"}}]
        unruled = record.replace('"findings": []', '"findings": [{"kind": "defect"}]')
        defective = [{"id": 1, "body": unruled, "user": {"login": "alice"}}]
        twice = [*defective, {**reviewed[0], "id": 2}]
        ruling = "`epc review record owner/repo#33 --round 1 --file <rulings>`"
        merged, dropped = feature(1, 2), feature(2, 3, dropped=True)
        others = feature(3, 4, "agents[bot]/22222222")
        question = item(9, "A question")
        look, own, close = (
            "`epc review view",
            "Needs attention",
            "`gh api -X PATCH repos/owner/repo/issues/33",
        )
        parts = (look, own, close, ruling)
        # The parts of the line; none without a line.
        cases = (
            ("one merged, the rest dropped", item(33), (merged, dropped), [], {look, close}),
            ("an open question", item(33), (merged, question), [], {look, "#9", close}),
            ("all dropped", item(33), (dropped,), [], set()),
            ("one open", item(33), (merged, feature(4)), [], set()),
            (
                "an outside author's open",
                item(33),
                (merged, replace(feature(4), author="bob")),
                [],
                set(),
            ),
            ("no feature", item(33), (question,), [], set()),
            ("another owns the last", item(33), (others, merged), [], set()),
            ("another owns an earlier", item(33), (others, feature(5, 5)), [], {look, close}),
            (
                "another owns the last completed, one dropped after it",
                item(33),
                (others, feature(5, 5, dropped=True)),
                [],
                set(),
            ),
            (
                "its own item is unchecked",
                item(33, body=asks.format(" ")),
                (merged,),
                [],
                {look, own, close},
            ),
            ("its own is checked", item(33, body=asks.format("x")), (merged,), [], {look, close}),
            ("reviewed", item(33), (merged, question), reviewed, {"#9", close}),
            ("an unruled defect", item(33), (merged, question), defective, {"#9", ruling}),
            ("two records", item(33), (merged,), twice, {"delete all but one"}),
        )
        with (
            mock.patch.object(tracking, "own_name", return_value=NAME),
            mock.patch.object(tracking, "goes_upstream", return_value=False),
        ):
            for name, issue, subs, comments, wanted in cases:
                with self.subTest(name):
                    session = mock.Mock(
                        host=provider.GitHub(),
                        trusted=lambda repo, author: author == "alice",
                        identified=lambda: True,
                        pages=mock.Mock(return_value=comments),
                    )
                    step = steps.over(steps.Epic(session, issue, list(subs), {}))
                    said = step.reason if step else ""
                    self.assertEqual(
                        {part for part in (*parts, "#9", "delete all but one") if part in said},
                        wanted,
                    )


class EpicStepTest(StepsCase):
    def test_epc_next_names_the_review_of_an_epic_that_is_over_and_the_questions_to_raise_or_close(
        self,
    ) -> None:
        self.host.feature("owner/repo", 12, "feat/x")
        self.host.edit("owner/repo", 12, state="closed")
        self.host.issue("owner/repo", 20, "alice", title="A step", body="After #12 merges: try it.")
        asks = "## Needs attention\n\n- [ ] **try.** It."
        self.host.issue(
            "owner/repo", 21, "alice", title="A question", body=asks, assignees=["alice"]
        )
        self.epic(("repo", 12), ("repo", 20), ("repo", 21))
        (line,) = self.next()
        self.assertTrue(line.startswith("owner/repo#33: "), line)
        for held in (
            "`epc review view owner/repo#33`",
            "#20",
            "`gh api -X PATCH repos/owner/repo/issues/33 -f state=closed`",
        ):
            self.assertIn(held, line)
        self.assertNotIn("#21", line)

    def test_epc_next_asks_for_no_review_of_an_epic_whose_features_all_went_upstream(
        self,
    ) -> None:
        add_upstream(self)
        self.host.feature("owner/repo", 12, "feat/x")
        self.host.edit("owner/repo", 12, state="closed")
        self.epic(("repo", 12))
        (line,) = [line for line in self.next() if line.startswith("owner/repo#33: ")]
        self.assertIn("`gh api -X PATCH repos/owner/repo/issues/33 -f state=closed`", line)
        self.assertNotIn("epc review view", line)

    def test_epc_next_asks_for_the_review_of_an_epic_with_one_feature_upstream_and_one_unread(
        self,
    ) -> None:
        add_upstream(self)
        self.host.feature("owner/repo", 12, "feat/x")
        self.host.edit("owner/repo", 12, state="closed")
        self.host.feature("owner/far", 5, "feat/far")
        self.host.edit("owner/far", 5, state="closed")
        self.host.epic("owner/repo", 33, ("owner/repo", 12), ("owner/far", 5))
        self.host.deny("/repos/owner/far/pulls")
        (line,) = [line for line in self.next() if line.startswith("owner/repo#33: ")]
        self.assertIn("`epc review view owner/repo#33`", line)

    def test_epc_next_reads_no_sub_issues_of_an_issue_whose_sub_issues_are_plain_and_open(
        self,
    ) -> None:
        def requests(*outside: str) -> int:
            del self.host.requests[:]
            self.assertEqual(self.starting(), ["repo#12.1: can start (epic #33)", *outside])
            return len(self.host.requests)

        self.host.feature("owner/repo", 12, "feat/x")
        self.epic(("repo", 12))
        before = requests()
        self.host.issue("owner/repo", 20, "alice", title="A step")
        self.host.epic("owner/repo", 34, ("owner/repo", 20))
        self.assertEqual(requests(), before)
        self.host.feature("owner/repo", 14, "feat/y")
        self.host.issue("owner/repo", 21, "mallory", title="It breaks")
        self.assertEqual(requests("repo#14.1: can start (no epic)"), before)
        # A finished wait costs the closed issue alone.
        self.host.feature("owner/repo", 16, "feat/z")
        self.host.end_tasks("owner/repo", 16)
        self.host.edit("owner/repo", 16, state="closed", state_reason="completed")
        body = self.host.issues["owner/repo"][14]["body"]
        section = "\n\n## `#14.1` First\n\n- **Waits for**: #16.1"
        self.host.edit("owner/repo", 14, body=body + section)
        self.assertEqual(requests("repo#14.1: can start (no epic)"), before + 1)

    def test_epc_next_names_a_task_beside_a_feature_of_an_unlisted_repo_whose_prs_go_unread(
        self,
    ) -> None:
        self.host.feature("owner/far", 5, "feat/far")
        self.host.feature("owner/repo", 12, "feat/x")
        self.host.epic("owner/repo", 33, ("owner/far", 5), ("owner/repo", 12))
        self.host.deny("/repos/owner/far/pulls")
        self.assertEqual(self.starting(), ["repo#12.1: can start (epic #33)"])


class OtherReleaseStepTest(StepsCase):
    def test_epc_next_names_a_record_of_another_release_and_goes_on(self) -> None:
        self.make("feat/x", 12)
        self.make("feat/y", 14)
        self.make("feat/z", 16, pull=17, draft=False)
        self.host.feature("owner/repo", 40, "feat/old")
        self.host.edit("owner/repo", 40, state="closed")
        self.epic(("repo", 40))
        for number in (12, 16, 33):
            self.host.comment(
                "owner/repo", number, "alice", "<!-- epc-review 2 -->", "2026-01-01T00:00:00Z"
            )
        lines = self.printed_next()
        for start, reference in (
            ("feat/x (repo#12): comment ", "owner/repo#12"),
            ("owner/repo#17: ", "owner/repo#16"),
            ("owner/repo#33: comment ", "owner/repo#33"),
        ):
            with self.subTest(reference):
                (line,) = [line for line in lines if line.startswith(start)]
                self.assertIn(f"of {reference} is a review record written by another release", line)
        self.assertTrue(any(line.startswith("feat/y (repo#14): ") for line in lines), lines)


class AppStepTest(StepsCase):
    repos = ("repo", "lib")

    def next_env(self) -> dict[str, str]:
        return self.host.app_env()

    def test_epc_next_leaves_the_ready_pr_of_another_orchestrators_closed_issue_alone(self) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.make("feat/x", 12, pull=13, draft=False, owner="agents[bot]/33333333")
        self.host.edit("owner/repo", 12, state="closed")
        self.assertEqual(self.next(), [])

    def test_epc_next_names_the_start_of_an_own_feature_without_a_folder_whatever_its_state(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.host.feature("owner/repo", 12, "feat/x", owner=NAME)

        text = self.host.issues["owner/repo"][12]["body"]

        def pull() -> None:
            self.host.pull("owner/repo", 13, "alice", head="feat/x", draft=False)

        def finish() -> None:
            nonlocal text
            self.host.end_tasks("owner/repo", 12)
            text = self.host.issues["owner/repo"][12]["body"]

        def upstream() -> None:
            del self.host.pulls["owner/repo"][13]
            add_upstream(self)
            git("fetch", "-q", "upstream", cwd=self.primary)
            git("push", "-q", "origin", "main:refs/heads/feat/x", cwd=self.primary)

        def ask() -> None:
            link = f"/compare/{'a' * 40}...{'b' * 40}"
            asks = f"## Needs attention\n\n- [ ] **Send.** Read [it]({link})\n\n"
            asked = text.replace("## Tasks", f"{asks}## Tasks")
            self.host.edit("owner/repo", 12, body=asked, assignees=[{"login": "alice"}])

        def send() -> None:
            self.host.edit("owner/repo", 12, body=text, assignees=[])
            git("push", "-q", "origin", "main:refs/heads/send/feat/x", cwd=self.primary)

        # Each state adds to the ones before it.
        states: tuple[tuple[str, Callable[[], object]], ...] = (
            ("tasks planned", lambda: None),
            ("tasks finished, no PR", finish),
            ("a ready PR", pull),
            ("no PR, in a fork", upstream),
            ("the user asked to send it", ask),
            ("sent", send),
        )
        for name, enter in states:
            with self.subTest(name):
                enter()
                self.assertEqual(self.commands(), ["epc feature start 'owner/repo#12'"])

    def test_epc_next_takes_an_issue_whose_title_names_no_branch_folder_for_no_feature(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.host.feature("owner/repo", 12, "feat/x", owner=NAME)
        self.host.feature("owner/repo", 14, "docs/", owner=NAME)
        self.host.issue("owner/repo", 30, "alice", title="`main/x`: tidy the guides")
        (line,) = self.next()
        self.assertIn("`epc plan move 'owner/repo#12' --backlog` gives it up", line)
        self.assertTrue(line.endswith("run `epc feature start 'owner/repo#12'`"), line)

    def test_epc_next_names_no_retitle_of_a_well_titled_issue_nor_of_anothers(self) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.make("feat/x", 12, owner=NAME)
        self.start_task(12, "feat/x")
        path = "/repos/owner/repo/issues"
        listing = self.host.answers[path]
        self.host.answers[path] = lambda params: [
            issue for issue in listing(params) if issue["number"] != 12
        ]
        self.assertEqual(self.next(), [])
        self.host.edit("owner/repo", 12, title="A feature")
        (line,) = self.next()
        self.assertIn("issues/12 -f title=", line)
        text = self.host.issues["owner/repo"][12]["body"]
        self.host.edit("owner/repo", 12, body=text.replace(NAME, "agents[bot]/33333333"))
        self.assertEqual(self.next(), [])

    def test_epc_next_names_the_two_issues_of_a_branch_without_a_pr_unless_one_is_anothers(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.make("feat/x", 12, owner=NAME)
        self.host.issue("owner/repo", 20, "alice", title="`feat/x`: again")
        self.advance()
        (line,) = self.next()
        self.assertTrue(line.startswith("feat/x: "), line)
        self.assertIn("epc plan cancel <n> --reason <text>", line)
        other = "- Owner: `agents[bot]/33333333`"
        self.host.edit("owner/repo", 20, body=other)
        self.assertEqual(self.next(), [])


class DraftStepTest(StepsCase):
    def test_epc_next_drafts_a_ready_pr_without_its_open_issue_then_names_the_fix(self) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        # A waiting line on the draft asks for no second step.
        self.host.pull("owner/repo", 40, "alice", head="feat/z", draft=True)
        waiting = "## Needs attention\n\n- Ready once #40 merges"
        self.host.edit("owner/repo", 12, body=waiting)
        for change, fix in (
            ({"state": "closed"}, "gh api -X PATCH repos/owner/repo/issues/12 -f state=open"),
            ({"state": "open", "title": "A parser"}, "epc feature start feat/x --title"),
        ):
            with self.subTest(change=change):
                self.host.edit("owner/repo", 12, **change)
                lines = self.next()
                self.assertEqual(self.commands(lines), ["epc pr draft 13"])
                self.host.edit("owner/repo", 13, draft=True)
                for line in (*lines, *self.next()):
                    self.assertIn("owner/repo#13: ", line)
                    self.assertEqual(line.count("owner/repo#13"), 1, line)
                    self.assertIn(fix, line)
                self.host.edit("owner/repo", 13, draft=False)

    def test_a_pr_whose_issue_was_closed_names_the_reopen_and_turns_ready_after_it(self) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.host.edit("owner/repo", 13, draft=True)
        self.host.edit("owner/repo", 12, state="closed")
        reopen = "gh api -X PATCH repos/owner/repo/issues/12 -f state=open"
        self.assertIn(f"`{reopen}`", self.epc("pr", "ready", "13", ok=False).stderr)
        self.assertIn(reopen, "\n".join(self.next()))
        self.assertIn(f"`{reopen}`", self.epc("sync").stdout)
        self.host.edit("owner/repo", 12, state="open")
        self.epc("pr", "ready", "13")
        self.assertFalse(self.host.pulls["owner/repo"][13]["draft"])

    def test_each_command_names_the_one_fix_of_a_branch_whose_tasks_issue_closed_or_lost_its_title(
        self,
    ) -> None:
        # The task stands in its folder, or a commit's trailer names it, its folder gone.
        for branch, number, pull, stands in (
            ("feat/x", 12, 13, True),
            ("feat/y", 14, None, True),
            ("feat/v", 16, 17, False),
            ("feat/w", 18, None, False),
        ):
            checkout, _ = self.make(branch, number, pull=pull)
            if stands:
                self.start_task(number, branch)
            else:
                self.commit(checkout, f"feat: a\n\nTask: #{number}.1", name="a.txt")
            title = self.host.issues["owner/repo"][number]["title"]
            for change, fix in (
                # Closed before its PR opened, which then belongs to no issue.
                (
                    {"state": "closed", "closed_at": "2025-12-31T00:00:00Z"},
                    f"gh api -X PATCH repos/owner/repo/issues/{number} -f state=open",
                ),
                (
                    {"title": "A parser"},
                    f"gh api -X PATCH repos/owner/repo/issues/{number} -f title='`{branch}`: <summary>'",
                ),
            ):
                self.host.edit("owner/repo", number, **change)
                known = set(self.host.issues["owner/repo"])
                for args in (
                    ("sync",),
                    ("feature", "start", branch),
                    ("feature", "start", branch, "--title", "again"),
                    ("feature", "take", branch, "--title", "again"),
                    ("task", "add", branch, "--title", "Next"),
                    *((("pr", "ready", str(pull)), ("next",)) if pull else ()),
                ):
                    with self.subTest(args, change=change):
                        run = self.epc(*args, ok=None)
                        self.assertIn(f"`{fix}`", run.stdout + run.stderr)
                        self.assertNotIn(f"{branch} --title", run.stdout + run.stderr)
                self.assertEqual(set(self.host.issues["owner/repo"]), known)
                if change.get("state") == "closed":
                    run = self.epc(
                        "task", "finish", f"repo#{number}.1", branch, "-m", "feat: a", ok=False
                    )
                    self.assertIn(f"`{fix}`", run.stderr)
                self.host.edit("owner/repo", number, state="open", title=title, closed_at=None)
            self.epc("feature", "start", branch)

    def test_epc_sync_lists_the_open_issues_of_a_repo_once(self) -> None:
        self.make("feat/x", 12, pull=13)
        del self.host.requests[:]
        self.epc("sync")
        listed = [path for path in self.host.requests if "/repo/issues?state=open" in path]
        self.assertEqual(len(listed), 1, listed)

    def test_epc_next_names_epc_sync_for_each_wrong_assignment_and_none_without_a_user(
        self,
    ) -> None:
        needs = "## Needs attention\n\n"
        self.host.issue("owner/repo", 5, "alice", body=f"{needs}- [ ] A")
        self.host.issue("owner/repo", 6, "alice", assignees=["alice"], body=f"{needs}- [x] A")
        self.host.issue("owner/repo", 7, "alice", assignees=["bob"], body=f"{needs}- [ ] A")
        (line,) = self.next()
        self.assertTrue(line.startswith("owner/repo#5, owner/repo#6: "), line)
        self.assertTrue(line.endswith("run `epc sync`"), line)
        path = self.ws / "epicycle.json"
        config = json.loads(path.read_text())
        del config["user"]
        path.write_text(json.dumps(config))
        self.assertEqual(self.next(), [])

    def test_epc_next_lists_the_open_issues_of_a_repo_once_whatever_its_prs(self) -> None:
        def lists() -> int:
            del self.host.requests[:]
            self.next()
            return sum("/repos/owner/repo/issues?state=open" in path for path in self.host.requests)

        for number, name in ((12, "x"), (14, "y"), (16, "z")):
            self.make(f"feat/{name}", number, pull=number + 1, draft=False)
        self.assertEqual(lists(), 1)
        self.host.edit("owner/repo", 12, state="closed")
        self.assertEqual(lists(), 1)

    def test_epc_plan_cancel_of_a_branchs_second_issue_leaves_the_firsts_work_and_pr(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.start_task(12, "feat/x")
        task = self.ws / ".tasks" / "feat/x" / "repo-12.1" / "repo"
        self.commit(task, "wip")
        self.host.issue("owner/repo", 20, "alice", title="`feat/x`: again")
        self.assertIn("epc plan cancel <n> --reason <text>", self.next()[0])
        refs = git("for-each-ref", cwd=self.primary)
        self.epc("plan", "cancel", "20", "--reason", "a duplicate")
        issues = self.host.issues["owner/repo"]
        states = [issues[number]["state"] for number in (12, 13, 20)]
        self.assertEqual(states, ["open", "open", "closed"])
        self.assertEqual(git("for-each-ref", cwd=self.primary), refs)
        self.assertTrue((task / ".git").exists() and (self.ws / "feat/x/repo/.git").exists())
        # A feature stacked on the issue itself still holds it open.
        self.host.issue("owner/repo", 21, "alice", title="`feat/x`: again")
        self.host.issue("owner/repo", 22, "alice", title="`feat/y`: b", body="- Base: #21")
        run = self.epc("plan", "cancel", "21", "--reason", "a duplicate", ok=False)
        self.assertIn("epc plan cancel 22", run.stderr)
        self.assertEqual(issues[21]["state"], "open")
        # One stacked on the branch by its name stays with the branch.
        self.host.edit("owner/repo", 22, body="- Base: `feat/x`")
        self.epc("plan", "cancel", "21", "--reason", "a duplicate")
        self.assertEqual([issues[number]["state"] for number in (12, 21)], ["open", "closed"])

    def test_epc_plan_cancel_of_two_issues_of_a_branch_refuses_the_one_whose_task_stands(
        self,
    ) -> None:
        def refused(fix: str) -> None:
            refs = git("for-each-ref", cwd=self.primary)
            run = self.epc("plan", "cancel", "12", "--reason", "a duplicate", ok=False)
            self.assertIn(f"`{fix} --reason <text>`", run.stderr)
            self.assertEqual(self.host.issues["owner/repo"][12]["state"], "open")
            self.assertEqual(git("for-each-ref", cwd=self.primary), refs)

        self.make("feat/x", 12, pull=13)
        self.start_task(12, "feat/x")
        self.host.edit("owner/repo", 12, state="closed")
        self.host.feature("owner/repo", 20, "feat/x")
        self.host.edit("owner/repo", 12, state="open")
        refused("epc plan cancel 20")
        self.host.edit("owner/repo", 12, state="closed")
        self.start_task(20, "feat/x")
        self.host.edit("owner/repo", 12, state="open")
        # Each holds a task: the cancel of its own tasks frees either.
        refused("epc task cancel repo#12.1")
        self.epc("task", "cancel", "repo#12.1", "--reason", "a duplicate")
        self.epc("plan", "cancel", "12", "--reason", "a duplicate")
        self.assertEqual(self.host.issues["owner/repo"][12]["state"], "closed")
        self.assertTrue((self.ws / ".tasks/feat/x/repo-20.1/repo/.git").exists())

    def test_epc_next_drafts_a_ready_pr_whose_issue_gains_an_unchecked_item(self) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        asked = "## Needs attention\n\n- [ ] **q.** Which?"
        self.host.edit("owner/repo", 12, body=asked, assignees=["alice"])
        lines = self.next()
        self.assertEqual(self.commands(lines), ["epc pr draft 13"])
        self.assertIn("**q.** Which?", lines[0])

    def test_epc_next_names_epc_pr_draft_for_an_owned_ready_pr_whose_feature_holds_a_task_worktree(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.assertEqual(self.next(), [])
        self.start_task(12, "feat/x")
        lines = self.next()
        self.assertEqual(self.commands(lines), ["epc pr draft 13"])
        self.assertIn("task repo#12.1", lines[0])

    def test_epc_next_names_epc_pr_draft_for_an_owned_ready_pr_epc_pr_ready_would_refuse_with_the_gates_reason(
        self,
    ) -> None:
        _, sha = self.make("feat/x", 12, pull=13, draft=False)
        self.host.check_run(
            "owner/repo", sha, "build", conclusion="failure", time="2026-01-01T00:00:00Z"
        )
        lines = self.next()
        self.assertEqual(self.commands(lines), ["epc pr draft 13"])
        self.assertIn("checks failed", lines[0])

    def test_epc_next_drafts_a_ready_pr_once_another_repos_awaited_feature_is_open_again(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.host.issue("owner/second", 5, "alice", title="`feat/two`: a feature", state="closed")
        text = self.host.issues["owner/repo"][12]["body"]
        section = "## `#12.1` First\n\n- **Waits for**: owner/second#5.1"
        self.host.edit("owner/repo", 12, body=f"{text}\n\n{section}")
        self.assertEqual(self.commands(), [])
        self.host.edit("owner/second", 5, state="open")
        lines = self.next()
        self.assertEqual(self.commands(lines), ["epc pr draft 13"])
        self.assertIn("owner/second#5", lines[0])
        self.epc("pr", "draft", "13")
        self.assertEqual(self.commands(), [])

    def test_epc_next_names_no_epc_pr_draft_for_a_pr_merged_since_the_list_of_open_prs(
        self,
    ) -> None:
        _, sha = self.make("feat/x", 12, pull=13, draft=False)
        self.host.check_run("owner/repo", sha, "build", conclusion="failure")
        merged = {"merged_at": "2026-01-02T00:00:00Z"}
        for path, change in (("issues/13", {"pull_request": merged}), ("pulls/13", merged)):
            held = self.host.answers[f"/repos/owner/repo/{path}"]
            self.host.answers[f"/repos/owner/repo/{path}"] = {**held, "state": "closed", **change}
        self.assertNotIn("epc pr draft 13", self.commands())

    def test_epc_next_names_epc_pr_draft_and_no_merge_for_a_ready_pr_whose_base_conflicts_with_it_then_the_merge_of_the_draft(
        self,
    ) -> None:
        _, sha = self.make("feat/x", 12, pull=13, draft=False)
        self.advance(name="feat-x.txt")
        lines = self.next()
        self.assertEqual(self.commands(lines), ["epc pr draft 13"])
        self.assertIn("feat-x.txt", lines[0])
        self.pr("feat/x", 12, 13, True, sha)
        lines = self.next()
        self.assertEqual(self.commands(lines), ["epc feature merge feat/x"])
        self.assertIn("feat-x.txt", lines[0])

    def test_epc_next_names_no_step_for_a_ready_pr_whose_gates_pass_with_no_task_worktree_whose_base_moved_and_merges_cleanly(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.advance()
        self.assertEqual(self.next(), [])


class ReadyConflictTest(StepsCase):
    def test_epc_pr_ready_refuses_a_pr_conflicting_with_another_ready_pr_naming_the_merge_to_run(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        _, sha = self.make("feat/y", 14, pull=15, name="feat-x.txt")
        git("config", f"branch.feat/y.{CHECKED}", sha, cwd=self.primary)
        self.host.review_record("owner/repo", 14, sha)
        refused = self.epc("pr", "ready", "15", ok=False)
        self.assertEqual(refused.returncode, 1)
        for value in ("owner/repo#13", "feat-x.txt", "`epc feature merge feat/y feat/x`"):
            self.assertIn(value, refused.stderr)
        self.assertTrue(self.host.pulls["owner/repo"][15]["draft"])
        # The PR marked first keeps its mark, and with it the user's approval.
        self.assertNotIn("epc pr draft 13", self.commands())

    def test_a_pr_conflicting_with_its_base_is_told_the_bases_merge_and_no_ready_prs_before_the_host_judges_it(
        self,
    ) -> None:
        self.make("feat/y", 14, pull=15, name="shared.txt")
        self.advance(name="shared.txt")
        self.make("feat/x", 12, pull=13, draft=False)
        self.host.judge("owner/repo", 15, None)
        lines = [line for line in self.next() if line.startswith("feat/y: ")]
        self.assertEqual(self.commands(lines), ["epc feature merge feat/y"])
        refused = self.epc("pr", "ready", "15", ok=False).stderr
        self.assertIn("`epc feature merge feat/y`", refused)
        self.assertNotIn("owner/repo#13", refused)


class DefaultBranchTest(StepsCase):
    def test_epc_next_names_a_failed_check_of_the_default_branch_and_nothing_while_one_is_pending_or_passed(
        self,
    ) -> None:
        self.host.repo("owner/repo")
        sha = self.default_head()
        with self.subTest("no check"):
            self.assertEqual(self.next(), [])
        self.host.check_run("owner/repo", sha, "build", conclusion="failure", time="2026-01-01")
        self.host.check_run("owner/repo", sha, "lint", status="in_progress")
        with self.subTest("one pending"):
            self.assertEqual(self.next(), [])
        self.host.check_run("owner/repo", sha, "lint", time="2026-01-01")
        with self.subTest("one failed"):
            (line,) = self.next()
            for value in ("owner/repo", "main", sha[:12], "build failure"):
                self.assertIn(value, line)
            self.assertNotIn("lint", line)
        self.host.check_run("owner/repo", sha, "build", time="2026-01-01")
        with self.subTest("passed"):
            self.assertEqual(self.next(), [])
        self.host.check_run("owner/repo", sha, "release", conclusion="cancelled", time="2026-01-02")
        with self.subTest("cancelled"):
            self.assertEqual(self.next(), [])
        self.host.check_run("owner/repo", sha, "build", conclusion="failure", time="2026-01-02")
        with self.subTest("failed beside cancelled"):
            (line,) = self.next()
            self.assertIn("build failure", line)
            self.assertNotIn("release", line)
        self.host.deny("/repos/owner/repo/commits/main/status")
        with self.subTest("checks the token may not read"):
            self.assertEqual(self.next(), [])

    def test_under_a_rate_limit_epc_next_reports_no_check_that_it_could_not_judge(self) -> None:
        _, sha = self.make("feat/x", 12, pull=13)
        self.host.end_tasks("owner/repo", 12)
        # A later run of the workflow passed, which only the list of workflow runs shows.
        for number, conclusion in enumerate(("failure", "success"), 1):
            self.host.check_run(
                "owner/repo", sha, "build", conclusion=conclusion, time="2026-01-01", suite=number
            )
            self.host.workflow_run("owner/repo", sha, number, 7, number, "pull_request", "feat/x")
        head = self.default_head()
        self.host.check_run("owner/repo", head, "lint", conclusion="failure", time="2026-01-01")
        self.host.deny("/repos/owner/repo/actions/runs", headers={"Retry-After": "60"})
        run = self.epc("next", ok=False)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertNotIn("build failure", run.stdout)
        self.assertIn(f"checks failed on main at {head[:12]}: lint failure", run.stdout)
        self.assertIn("rate limit reached", run.stderr)


class MergeStepTest(StepsCase):
    def test_epc_next_names_epc_feature_merge_with_the_paths_for_a_draft_pr_conflicting_with_its_base_whatever_its_place(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.make("feat/y", 14, pull=15, name="y.txt")
        self.epic(("repo", 12), ("repo", 14))
        self.advance(name="y.txt")
        lines = [line for line in self.next() if "feat/y" in line]
        self.assertEqual(self.commands(lines), ["epc feature merge feat/y"])
        self.assertIn("y.txt", lines[0])

    def test_epc_next_names_no_merge_for_a_draft_pr_behind_another_draft_of_its_repo(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.make("feat/y", 14, pull=15)
        self.epic(("repo", 12), ("repo", 14))
        self.advance()
        self.assertEqual(self.merges(), ["epc feature merge --clean-only feat/x"])

    def test_epc_next_names_no_merge_of_a_conflicting_ready_child_into_its_base(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.make("feat/c", 14, pull=15, draft=False, name="feat-x.txt")
        self.host.answers["/repos/owner/repo/pulls/15"]["base"]["ref"] = "feat/x"
        self.epic(("repo", 14), ("repo", 12))
        self.assertEqual(self.merges(), [])

    def test_epc_next_names_the_clean_merge_of_an_owned_draft_pr_outside_any_epic(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.advance()
        self.assertEqual(self.merges(), ["epc feature merge --clean-only feat/x"])

    def test_epc_next_names_a_ready_prs_head_where_it_conflicts_with_a_draft_and_none_that_merges_cleanly(
        self,
    ) -> None:
        self.make("feat/y", 14, pull=15, name="feat-x.txt")
        self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/w", 16, pull=17, draft=False)
        # Both ready PRs stand behind the draft in the merge order.
        self.epic(("repo", 14), ("repo", 12), ("repo", 16))
        lines = [line for line in self.next() if line.startswith("feat/y: ")]
        self.assertEqual(self.commands(lines), ["epc feature merge feat/y feat/x"])
        self.assertIn("feat-x.txt", lines[0])

    def test_epc_next_names_the_clean_merge_of_a_draft_pr_whose_feature_holds_a_task_worktree_on_its_task_branch(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.start_task(12, "feat/x")
        self.advance()
        self.assertEqual(self.merges(), ["epc feature merge --clean-only feat/x"])

    def test_epc_next_names_no_clean_merge_for_a_feature_holding_a_detached_task_worktree(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.start_task(12, "feat/x")
        git("switch", "-q", "--detach", cwd=self.ws / ".tasks" / "feat/x" / "repo-12.1" / "repo")
        self.advance()
        self.assertEqual(self.merges(), [])

    def test_epc_next_names_no_clean_merge_for_a_feature_worktree_holding_uncommitted_changes_or_off_its_branch(
        self,
    ) -> None:
        checkout, _ = self.make("feat/x", 12, pull=13)
        self.advance()
        (checkout / "scratch.txt").write_text("uncommitted\n")
        self.assertEqual(self.merges(), [])
        (checkout / "scratch.txt").unlink()
        git("switch", "-q", "--detach", cwd=checkout)
        self.assertEqual(self.merges(), [])
        git("switch", "-q", "feat/x", cwd=checkout)
        self.assertEqual(self.merges(), ["epc feature merge --clean-only feat/x"])


class SquashedParentStepTest(StepsCase):
    def squashed(self) -> Path:
        """feat/x's draft PR 13, holding the parent PR 11 that main squash-merged
        and then changed the line of. Returns feat/x's worktree."""
        self.host.git_remote("owner/repo", self.origin())
        checkout, _ = self.make("feat/x", 12, pull=13, name="lines.txt")
        parent = git("rev-parse", "HEAD", cwd=checkout)
        self.commit(checkout, "feat: child", name="child.txt")
        git("push", "-q", "origin", "feat/x", cwd=checkout)
        head = git("rev-parse", "HEAD", cwd=checkout)
        self.host.pulls["owner/repo"][13]["head"]["sha"] = head
        self.host.commit("owner/repo", head, "2026-01-01T00:00:00Z")
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", str(self.origin()), str(scratch), cwd=self.ws)
        squash = land(git, scratch, parent, "squash", "feat: parent (#11)")
        (scratch / "lines.txt").write_text("later\n")
        git("commit", "-qam", "chore: move", cwd=scratch)
        git("push", "-q", "origin", "main", cwd=scratch)
        git("fetch", "-q", "origin", cwd=self.primary)
        git("merge", "-q", "--ff-only", "origin/main", cwd=self.primary)
        self.host.pull(
            "owner/repo",
            11,
            "alice",
            head="feat/parent",
            merged=True,
            sha=parent,
            merge_commit=squash,
        )
        self.host.stamp("owner/repo", 11, "2999-01-01T00:00:00Z")
        return checkout

    def test_epc_next_names_the_merge_epc_feature_merge_makes_past_a_squashed_parent(self) -> None:
        checkout = self.squashed()
        with self.subTest("GitHub's recorded base, older than the squash, is stale"):
            self.assertIn("epc sync", self.commands())
        with self.subTest("a plain merge would conflict in the line main changed after"):
            self.assertEqual(self.merges(), ["epc feature merge --clean-only feat/x"])
        with self.subTest("the child changed it too"):
            self.commit(checkout, "feat: child", name="lines.txt")
            (line,) = [line for line in self.next() if line.startswith("feat/x: ")]
            self.assertEqual(self.commands([line]), ["epc feature merge feat/x"])
            self.assertIn("lines.txt", line)

    def test_epc_next_names_the_merge_of_main_that_a_squashed_pr_brought_commits_of(self) -> None:
        self.host.git_remote("owner/repo", self.origin())
        checkout, _ = self.make("feat/x", 12, pull=13)
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", str(self.origin()), str(scratch), cwd=self.ws)
        self.commit(scratch, "feat: main", name="main.txt")
        git("push", "-q", "origin", "main", cwd=scratch)
        git("checkout", "-q", "-b", "feat/z", cwd=scratch)
        self.commit(scratch, "feat: z", name="z.txt")
        git("push", "-q", "origin", "feat/z", cwd=scratch)
        sha = git("rev-parse", "HEAD", cwd=scratch)
        git("checkout", "-q", "feat/x", cwd=scratch)
        squash = land(git, scratch, sha, "squash", "feat: z (#11)")
        git("push", "-q", "origin", "feat/x", cwd=scratch)
        git("fetch", "-q", "origin", cwd=self.primary)
        git("merge", "-q", "--ff-only", "origin/main", cwd=self.primary)
        git("merge", "-q", "--ff-only", "origin/feat/x", cwd=checkout)
        self.host.pulls["owner/repo"][13]["head"]["sha"] = squash
        self.host.commit("owner/repo", squash, "2026-01-01T00:00:00Z")
        self.host.pull(
            "owner/repo",
            11,
            "alice",
            base="feat/x",
            head="feat/z",
            merged=True,
            sha=sha,
            merge_commit=squash,
        )
        self.host.stamp("owner/repo", 11, "2999-01-01T00:00:00Z")
        self.assertEqual(self.merges(), ["epc feature merge --clean-only feat/x"])

    def test_steps_due_raises_unread_where_a_squashed_parents_head_goes_unfetched(self) -> None:
        self.squashed()
        self.host.pulls["owner/repo"][11]["head"]["sha"] = "ab" * 20
        env = epc_env({**ENV, **self.host.env(), **self.next_env()})
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(steps.Unread, "cannot read origin of repo.*epc next"):
                steps.due(config.load_workspace(self.ws))
            # Each caller of the read gets the same failure, in one line.
            with self.assertRaisesRegex(history.Unread, r"\Acannot read origin of repo.*\Z"):
                history.grafts(
                    config.load_workspace(self.ws), "repo", "feat/x", "refs/remotes/origin/main"
                )


class PlanHoldsTest(StepsCase):
    def test_epc_next_names_epc_pr_draft_of_a_ready_pr_and_no_merge_of_its_head_or_in_its_repo(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/y", 14, pull=15, name="feat-x.txt")
        self.epic(("repo", 12), ("repo", 14))
        self.start_task(12, "feat/x")
        with self.subTest("no merge of the ready PR's head"):
            self.assertEqual(self.commands(), ["epc pr draft 13"])
        self.advance()
        with self.subTest("no clean move of a draft PR in the repo"):
            self.assertEqual(self.commands(), ["epc pr draft 13"])

    def test_epc_next_names_no_clean_move_of_a_feature_where_it_names_that_features_conflict(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/y", 14, pull=15, name="y.txt")
        self.epic(("repo", 12), ("repo", 14))
        self.advance(name="y.txt")
        self.assertEqual(self.merges(), ["epc feature merge feat/y"])

    def test_epc_next_names_one_merge_for_a_stacked_draft_whose_parents_pr_is_ready(self) -> None:
        _, xsha = self.make("feat/x", 12, pull=13, draft=False)
        self.host.feature("owner/repo", 14, "feat/y")
        self.epc("feature", "start", "feat/y", "--base", "feat/x", "--peers", "none")
        checkout = self.ws / "feat/y" / "repo"
        self.commit(checkout, "feat: y", name="y.txt")
        git("push", "-q", "-u", "origin", "feat/y", cwd=checkout)
        self.host.pull(
            "owner/repo",
            15,
            "alice",
            base="feat/x",
            head="feat/y",
            draft=True,
            sha=git("rev-parse", "HEAD", cwd=checkout),
            body="- Closes #14",
        )
        self.epic(("repo", 12), ("repo", 14))
        new = self.advance("feat/x", name="x2.txt")
        self.pr("feat/x", 12, 13, False, new)
        self.assertEqual(self.merges(), ["epc feature merge --clean-only feat/y"])

    def test_epc_next_names_no_merge_of_the_head_of_a_stacked_drafts_base_where_it_names_epc_pr_draft_of_the_base(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.host.feature("owner/repo", 14, "feat/y")
        self.epc("feature", "start", "feat/y", "--base", "feat/x", "--peers", "none")
        checkout = self.ws / "feat/y" / "repo"
        self.commit(checkout, "feat: y", name="y.txt")
        git("push", "-q", "-u", "origin", "feat/y", cwd=checkout)
        self.host.pull(
            "owner/repo",
            15,
            "alice",
            base="feat/x",
            head="feat/y",
            draft=True,
            sha=git("rev-parse", "HEAD", cwd=checkout),
            body="- Closes #14",
        )
        self.epic(("repo", 12), ("repo", 14))
        self.pr("feat/x", 12, 13, False, self.advance("feat/x", name="x2.txt"))
        self.start_task(12, "feat/x")
        self.assertEqual(self.commands(), ["epc pr draft 13"])

    def test_epc_next_run_twice_on_one_state_leaves_the_primarys_object_count_as_it_was(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.advance()
        self.next()
        before = git("count-objects", "-v", cwd=self.primary)
        self.next()
        self.assertEqual(git("count-objects", "-v", cwd=self.primary), before)


class StartStepTest(StepsCase):
    def test_epc_next_names_the_clean_merge_of_a_feature_at_its_start_whose_base_moved_whatever_drafts_stand_ahead(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.make("feat/y", 14)
        self.epic(("repo", 12), ("repo", 14))
        self.advance()
        self.assertEqual(
            self.merges(),
            ["epc feature merge --clean-only feat/x", "epc feature merge --clean-only feat/y"],
        )

    def test_epc_next_names_no_clean_merge_for_a_feature_without_a_pr_that_holds_a_task_branch(
        self,
    ) -> None:
        self.make("feat/y", 14)
        self.start_task(14, "feat/y")
        self.advance()
        self.assertEqual(self.merges(), [])

    def test_epc_next_names_the_merge_with_the_paths_of_a_feature_without_a_pr_conflicting_with_a_ready_head_task_branch_or_none(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/y", 14, name="feat-x.txt")
        self.epic(("repo", 12), ("repo", 14))
        self.assertEqual(self.merges(), ["epc feature merge feat/y feat/x"])
        self.start_task(14, "feat/y")
        self.assertEqual(self.merges(), ["epc feature merge feat/y feat/x"])


class UnderWayTest(StepsCase):
    def under_way(self) -> str:
        checkout, sha = self.make("feat/x", 12, pull=13)
        self.advance(name="feat-x.txt")
        self.epc("feature", "merge", "feat/x", ok=False)
        return sha

    def test_epc_next_names_epc_feature_merge_continue_and_no_other_merge_for_a_feature_holding_a_merge_under_way(
        self,
    ) -> None:
        self.under_way()
        self.assertEqual(self.merges(), ["epc feature merge --continue feat/x"])

    def test_epc_next_names_epc_pr_draft_and_no_continue_for_a_ready_pr_whose_feature_holds_a_merge_under_way(
        self,
    ) -> None:
        sha = self.under_way()
        self.pr("feat/x", 12, 13, False, sha)
        self.assertEqual(self.commands(), ["epc pr draft 13"])

    def stopping(self) -> str:
        """A command that stops until go, once stopped has read that it runs."""
        paths = [self.ws / name for name in ("stopped", "go")]
        for path in paths:
            os.mkfifo(path)
        self.stops, self.goes = (os.open(path, os.O_RDWR | os.O_NONBLOCK) for path in paths)
        self.addCleanup(os.close, self.stops)
        self.addCleanup(os.close, self.goes)
        return f"echo >{shlex.quote(str(paths[0]))}; read -r _ <{shlex.quote(str(paths[1]))}"

    def stopped(self) -> None:
        self.assertTrue(select.select([self.stops], [], [], 60)[0], "the merge did not stop")
        os.read(self.stops, 1)

    def go(self) -> None:
        os.write(self.goes, b"\n")

    def merging(self, **checkout: str) -> subprocess.Popen[str]:
        """A clean merge into feat/x; checkout: the commands of the merge's own worktree."""
        self.make("feat/x", 12, pull=13)
        self.advance()
        path = self.ws / "epicycle.json"
        data = json.loads(path.read_text())
        data["repos"]["repo"]["checkout"] = {
            name: f'case "$PWD" in */merge/*) {command};; esac'
            for name, command in checkout.items()
        }
        path.write_text(json.dumps(data))
        process = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "feature", "merge", "feat/x"],
            cwd=self.ws,
            env=epc_env({**ENV, **self.host.env()}),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            text=True,
        )
        self.addCleanup(process.wait)
        self.addCleanup(self.end_group, process.pid)
        return process

    @staticmethod
    def end_group(pid: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)

    def test_a_merge_in_its_setup_has_no_step_until_its_process_is_killed(self) -> None:
        merging = self.merging(setup=self.stopping())
        self.stopped()
        self.assertEqual(self.merges(), [])
        for option in ("--continue", "--abort"):
            with self.subTest(option):
                stderr = self.epc("feature", "merge", option, "feat/x", ok=False).stderr
                found = re.search(r"process (\d+) is adding \S+/feat/x/merge/repo;", stderr)
                assert found is not None, stderr
        # Its parent takes its exit status, so the process is gone once the parent ends.
        os.kill(int(found[1]), signal.SIGKILL)
        self.go()
        self.assertEqual(merging.wait(timeout=60), 1)
        (command,) = self.merges()
        self.assertEqual(command, "epc feature merge --abort feat/x")
        self.epc(*shlex.split(command)[1:])
        self.assertEqual(self.merges(), ["epc feature merge --clean-only feat/x"])

    def test_a_merge_that_ends_while_epc_next_reads_has_no_step(self) -> None:
        merging = self.merging(teardown=self.stopping())
        self.stopped()

        def ended(*_: object, **__: object) -> object:
            self.go()
            self.assertEqual(merging.wait(timeout=60), 0)
            return mock.DEFAULT

        with mock.patch.object(work, "work", wraps=work.work, side_effect=ended) as read:
            self.assertEqual(self.merges(), [])
        read.assert_called_once()

    def test_a_second_merge_during_a_push_says_that_the_first_is_running(self) -> None:
        stop = self.stopping()
        merging = self.merging()
        hook = self.origin() / "hooks" / "pre-receive"
        hook.write_text(f"#!/bin/sh\n{stop}\n")
        hook.chmod(0o755)
        self.stopped()
        stderr = self.epc("feature", "merge", "feat/x", ok=False).stderr
        self.assertIn("is running in", stderr)
        self.assertEqual(
            re.findall("`(.*?)`", stderr.splitlines()[-1]),
            ["epc feature merge feat/x --repo repo"],
        )
        self.go()
        self.assertEqual(merging.wait(timeout=60), 0)

    def test_a_merge_has_no_step_during_its_push_and_the_removal_of_its_folder(self) -> None:
        stop = self.stopping()
        merging = self.merging(teardown=stop)
        hook = self.origin() / "hooks" / "pre-receive"
        hook.write_text(f"#!/bin/sh\n{stop}\n")
        hook.chmod(0o755)
        for at in ("push", "teardown"):
            self.stopped()
            with self.subTest(at):
                self.assertEqual(self.merges(), [])
            self.go()
        self.assertEqual(merging.wait(timeout=60), 0)


class UpstreamStepTest(StepsCase):
    """feat/x of a repo with an upstream, its item Send in place once ready() ran."""

    def setUp(self) -> None:
        super().setUp()
        self.upstream = add_upstream(self)
        self.checkout, self.sha = self.make("feat/x", 12)

    def past_upstream(self, name: str) -> None:
        """Pushes a commit of the file name to upstream's default branch;
        the sync that epc next names fetches it."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", str(self.upstream), str(scratch), cwd=self.ws)
        self.commit(scratch, f"feat: add {name}", name=name)
        git("push", "-q", "origin", "main", cwd=scratch)
        self.assertEqual(self.commands(), ["epc sync"])
        self.epc("sync")

    def text(self) -> str:
        return self.host.issues["owner/repo"][12]["body"]

    def ready(self) -> None:
        git("config", f"branch.feat/x.{CHECKED}", self.sha, cwd=self.primary)
        self.host.review_record("owner/repo", 12, self.sha)
        self.host.end_tasks("owner/repo", 12)
        message = "## Upstream\n\n```\nAdd a feature.\n```\n\n## Tasks"
        self.host.edit("owner/repo", 12, body=self.text().replace("## Tasks", message))
        self.epc("feature", "ready", "feat/x", "--repo", "repo")

    def test_epc_next_names_the_merge_of_upstreams_default_branch_only_where_it_conflicts(
        self,
    ) -> None:
        self.advance()
        self.past_upstream("clean.txt")
        self.assertEqual(self.commands(), [])
        self.past_upstream("feat-x.txt")
        (line,) = self.next()
        self.assertIn("feat-x.txt", line)
        self.assertEqual(self.commands([line]), ["epc feature merge feat/x"])

    def test_epc_next_names_epc_feature_ready_once_a_gate_fails_for_a_feature_to_send(
        self,
    ) -> None:
        self.ready()
        self.assertEqual(self.commands(), [])
        self.host.edit("owner/repo", 12, body=self.text().replace("Add a feature.", ""))
        self.assertEqual(self.commands(), [])
        self.past_upstream("feat-x.txt")
        (line,) = self.next()
        self.assertIn("feat-x.txt", line)
        self.assertEqual(self.commands([line]), ["epc feature ready feat/x"])

    def test_epc_next_names_epc_feature_ready_once_the_upstream_pr_has_the_features_files(
        self,
    ) -> None:
        self.ready()
        clone = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", str(self.origin()), str(clone), cwd=self.ws)
        sent = git("commit-tree", f"{self.sha}^{{tree}}", "-m", "feat: x", cwd=clone)
        refs = (f"{sent}:refs/heads/send/feat/x", f"{self.sha}:refs/epicycle/sent/{sent}")
        git("push", "-q", "origin", *refs, cwd=clone)
        with self.subTest("another workspace sent it"):
            self.assertEqual(self.commands(), ["epc sync"])
            self.epc("sync")
            self.assertEqual(self.commands(), [])
        fork = "owner/repo"
        self.host.pull("up/repo", 5, "alice", head="send/feat/x", head_repo=fork, sha=sent)
        (line,) = self.next()
        self.assertIn("up/repo#5", line)
        self.assertEqual(self.commands([line]), ["epc feature ready feat/x"])
        with self.subTest("the host refuses the read"):
            self.host.deny("/repos/up/repo/pulls", 404)
            (line,) = self.next()
            self.assertTrue(line.startswith("repo: cannot read the upstream PR of feat/x"), line)

    def test_epc_next_leaves_a_feature_whose_upstream_pr_goes_unread_and_names_each_other_step(
        self,
    ) -> None:
        self.ready()
        self.make("feat/y", 14, name="feat-x.txt")
        self.past_upstream("feat-x.txt")
        self.assertEqual(self.commands(), ["epc feature ready feat/x", "epc feature merge feat/y"])
        limited = {"Retry-After": "3000"}
        for name, status, headers in (
            ("limited", 403, limited),
            ("failed", 502, {}),
            ("refused", 403, {}),
        ):
            with self.subTest(name), mock.patch("time.sleep"):
                self.host.deny("/repos/up/repo/pulls", status, headers=headers)
                self.host.requests.clear()
                first, *others = self.next()
                self.assertTrue(first.startswith("repo: cannot read the upstream PR of feat/x"))
                if status == 403:
                    reads = [path for path in self.host.requests if "/up/repo/pulls?" in path]
                    self.assertEqual(len(reads), 2, "one for each feature")
                others = [line for line in others if "cannot read the upstream PR of" not in line]
                self.assertEqual(self.commands(others), ["epc feature merge feat/y"])

    def test_epc_next_names_epc_sync_where_the_primarys_copy_of_upstreams_branch_is_behind(
        self,
    ) -> None:
        with self.subTest("origin holds the commit and the primary has it from there"):
            self.advance()
            git("fetch", "-q", str(self.origin()), "main:main", cwd=self.upstream)
            self.assertEqual(self.commands(), ["epc sync"])
        with self.subTest("the primary lacks the remote"):
            git("remote", "remove", "upstream", cwd=self.primary)
            self.assertEqual(self.commands(), ["epc sync"])

    def test_epc_next_judges_by_the_branch_upstreams_head_names_now(self) -> None:
        self.ready()
        git("branch", "-m", "main", "trunk", cwd=self.upstream)
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", str(self.upstream), str(scratch), cwd=self.ws)
        self.commit(scratch, "feat: conflict", name="feat-x.txt")
        # A branch of the earlier name stays, so no fetch prunes the primary's copy.
        git("push", "-q", "origin", "trunk", "trunk~1:refs/heads/main", cwd=scratch)
        self.assertEqual(self.commands(), ["epc sync"])
        self.epc("sync")
        (line,) = self.next()
        self.assertIn("upstream/trunk in feat-x.txt", line)
        self.assertEqual(self.commands([line]), ["epc feature ready feat/x"])

    def test_an_upstream_whose_head_names_no_branch_is_unread_and_epc_next_names_no_step(
        self,
    ) -> None:
        self.ready()
        git("tag", "v1", "main", cwd=self.upstream)
        git("branch", "-m", "main", "trunk", cwd=self.upstream)
        git("symbolic-ref", "HEAD", "refs/heads/gone", cwd=self.upstream)
        for copy in ("kept", "pruned by epc sync"):
            with self.subTest(copy):
                (line,) = self.next()
                self.assertTrue(line.startswith("repo: cannot read upstream: "), line)
            self.epc("sync", ok=None)

    def test_epc_next_names_epc_feature_ready_for_an_outdated_item_send_while_a_pr_is_open(
        self,
    ) -> None:
        self.ready()
        self.commit(self.checkout, "feat: more", name="more.txt")
        git("push", "-q", "origin", "feat/x", cwd=self.checkout)
        sha = git("rev-parse", "HEAD", cwd=self.checkout)
        self.host.pull("owner/repo", 13, "alice", head="feat/x", draft=True, sha=sha)
        (line,) = self.next()
        self.assertIn(f"and origin has {sha[:12]}", line)
        self.assertEqual(self.commands([line]), ["epc feature ready feat/x"])

    def test_epc_next_says_where_a_feature_stands_upstream(self) -> None:
        def said() -> str:
            (line,) = [line for line in self.printed_next() if "feat/x" in line]
            return line.rpartition("; ")[2]

        self.assertEqual(said(), "goes upstream")
        earlier = git("rev-parse", "feat/x~1", cwd=self.primary)
        for state, sha, words in (
            ("open", self.sha, "sent as up/repo#5, open"),
            ("open", earlier, "rework to send to up/repo#5"),
            ("closed", self.sha, "sent as up/repo#5, closed unmerged"),
        ):
            with self.subTest(words):
                fork = "owner/repo"
                self.host.pull(
                    *("up/repo", 5, "alice", "main", "send/feat/x", fork), state=state, sha=sha
                )
                self.host.requests.clear()
                self.assertEqual(said(), words)
                reads = [path for path in self.host.requests if "/up/repo/pulls?" in path]
                self.assertEqual(len(reads), 1, reads)
        self.host.pulls["up/repo"] = {}
        self.ready()
        self.assertEqual([line for line in self.printed_next() if "feat/x" in line], [])
        self.host.edit("owner/repo", 12, body=self.text() + "\n- [ ] `#12.9` Rework: Planned")
        line = next(line for line in self.printed_next() if line.startswith("feat/x "))
        self.assertIn("1 planned; ", line)
        self.assertTrue(line.endswith("; ready to send"), line)


class UnplacedEndedTest(StepsCase):
    def next_env(self) -> dict[str, str]:
        return self.host.app_env()

    def test_epc_next_names_the_end_of_an_unplaced_feature_whose_pr_ended(self) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        question = "## Needs attention\n\n- [ ] Pick a name"
        for number, branch, pull, merged in (
            (12, "feat/merged", 13, True),
            (14, "feat/asked", 15, True),
            (16, "feat/closed", 17, False),
        ):
            self.host.feature("owner/repo", number, branch, owner=NAME)
            self.host.pull(
                *("owner/repo", pull, "alice"),
                head=branch,
                merged=merged,
                state="closed",
                body=f"- Closes #{number}",
            )
        text = self.host.issues["owner/repo"][14]["body"]
        self.host.edit("owner/repo", 14, body=f"{text}\n\n{question}")
        lines = self.next()
        synced = self.epc("sync", env=self.next_env(), ok=None).stdout.splitlines()
        with self.subTest("merged"):
            (line,) = [line for line in lines if "owner/repo#12" in line]
            self.assertIn("-f state=closed", line)
            self.assertIn(line, synced)
        with self.subTest("merged, with an open question"):
            self.assertEqual(
                [line for line in lines if "owner/repo#14" in line and "`epc sync`" not in line], []
            )
        with self.subTest("closed unmerged"):
            (line,) = [line for line in lines if "owner/repo#17" in line]
            for command in (
                "-f state=open",
                "`epc plan move 16 --backlog`",
                "`epc plan cancel 16 --reason <text>`",
            ):
                self.assertIn(command, line)
            for absent in ("worktree", "epc feature start"):
                self.assertNotIn(absent, line)
        with self.subTest("no task of an ended feature can start"):
            self.assertEqual([line for line in self.printed_next() if "can start" in line], [])


class UnplacedUpstreamTest(StepsCase):
    """feat/x of a repo with an upstream, beside a second repo; neither has a worktree here."""

    repos = ("repo", "lib")

    def next_env(self) -> dict[str, str]:
        return self.host.app_env()

    def setUp(self) -> None:
        super().setUp()
        self.host.app(installed=True)
        orchestrator(self.ws)
        add_upstream(self)
        checkout, _ = self.make("feat/x", 12, owner=NAME)
        self.commit(checkout, "feat: more", name="more.txt")
        git("worktree", "remove", str(checkout), cwd=self.primary)
        self.host.feature("owner/lib", 14, "feat/y", owner=NAME)
        self.earlier = git("rev-parse", "feat/x~1", cwd=self.primary)

    def sent(self, merged: bool, head: str = "") -> None:
        self.host.pull(
            *("up/repo", 5, "alice"),
            head="send/feat/x",
            head_repo="owner/repo",
            sha=head or self.earlier,
            merged=merged,
            state="closed",
        )

    def about(self) -> list[str]:
        """The lines that name the feature of repo or its issue."""
        return [line for line in self.next() if "feat/x" in line or "owner/repo#12" in line]

    def test_the_new_branch_line_names_the_repo(self) -> None:
        self.sent(merged=True)
        (line,) = self.about()
        command = line.split("`")[1].replace("<branch>", "feat/z").replace("<title>", "More")
        self.assertIn("--repo repo ", command)
        self.epc(*shlex.split(command)[1:], "--peers", "none", env=self.next_env())

    def test_a_merged_upstream_pr_whose_head_goes_unfetched_names_no_new_branch(self) -> None:
        self.sent(merged=True, head="f" * 40)
        lines = self.next()
        synced = self.epc("sync", env=self.next_env(), ok=None)
        for said in ("\n".join(lines), synced.stdout + synced.stderr):
            self.assertIn("owner/repo#12: cannot read its PRs", said)
            self.assertNotIn("merged without", said)
            self.assertNotIn("new branch", said)

    def test_a_pr_of_the_fork_that_another_machine_merged_is_read_from_origin(self) -> None:
        origin = git("remote", "get-url", "origin", cwd=self.primary)
        other = self.ws.parent / "other"
        git("clone", "-q", "-b", "main", origin, str(other), cwd=self.ws)
        git("fetch", "-q", str(self.primary), "feat/x", cwd=other)
        git("checkout", "-q", "--detach", "FETCH_HEAD", cwd=other)
        self.commit(other, "feat: last", name="last.txt")
        git("push", "-q", "origin", "HEAD:refs/pull/13/head", cwd=other)
        head = git("rev-parse", "HEAD", cwd=other)
        self.host.pull(
            *("owner/repo", 13, "alice"),
            head="feat/x",
            sha=head,
            merged=True,
            state="closed",
            body="- Closes #12",
        )
        lines = self.next()
        self.assertEqual([line for line in lines if "cannot read" in line], [])
        self.assertTrue(any("issues/12 -f state=closed" in line for line in lines), lines)

    def test_epc_next_names_the_ways_on_for_a_closed_upstream_pr(self) -> None:
        self.sent(merged=False)
        (line,) = self.about()
        self.assertIn("ask the user to reopen up/repo#5", line)
        self.assertNotIn("epc feature start", line)
        drop = line.split("`")[1]
        self.assertIn("plan move", drop)
        self.epc(*shlex.split(drop)[1:], env=self.next_env())

    def test_epc_next_names_no_start_while_the_upstream_pr_is_unread(self) -> None:
        self.host.deny("/repos/up/repo/pulls", 502)
        (line,) = self.about()
        self.assertIn("cannot read the upstream PR of feat/x", line)
        self.assertNotIn("epc feature start", line)
        starts = "repo#12.1: can start"
        self.assertNotIn(starts, "\n".join(self.printed_next()))
        git("worktree", "add", "-q", str(self.ws / "feat/x/repo"), "feat/x", cwd=self.primary)
        self.assertNotIn(starts, "\n".join(self.printed_next()))
        self.host.server.denied.clear()
        self.assertIn(starts, "\n".join(self.printed_next()))

    def test_epc_next_goes_on_past_an_issue_whose_merged_pr_it_cannot_check(self) -> None:
        self.sent(merged=True)
        git("remote", "remove", "upstream", cwd=self.primary)
        lines = self.next()
        (line,) = [line for line in lines if line.startswith("owner/repo#12: ")]
        self.assertIn("has no remote upstream", line)
        self.assertIn("epc feature start 'owner/lib#14'", self.commands(lines))
        self.assertIn("epc sync", self.commands(lines))


class UnreadUpstreamTest(StepsCase):
    repos = ("repo", "lib")

    def test_epc_next_says_that_upstream_went_unread_and_names_each_other_step(self) -> None:
        add_upstream(self)
        self.make("feat/x", 12)
        self.make("feat/y", 14, repo="lib")
        self.advance(repo="lib")
        git("remote", "set-url", "upstream", str(self.ws / "gone.git"), cwd=self.primary)
        first, *others = self.next()
        self.assertTrue(first.startswith("repo: cannot read upstream: "), first)
        self.assertIn("gone.git", first)
        self.assertEqual(
            self.commands(others), ["epc feature merge --clean-only feat/y --repo lib"]
        )


class OwnerTest(StepsCase):
    def ready_with_task(self, owner: str) -> list[str]:
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.make("feat/x", 12, pull=13, draft=False, owner=owner)
        self.start_task(12, "feat/x")
        return self.commands(self.epc("next", env=self.host.app_env()).stdout.splitlines())

    def test_epc_next_names_epc_pr_draft_for_a_pr_whose_features_owner_line_names_the_workspace(
        self,
    ) -> None:
        self.assertEqual(self.ready_with_task(NAME), ["epc pr draft 13"])

    def test_epc_next_names_no_draft_and_no_merge_for_a_pr_whose_features_owner_line_names_another_bot(
        self,
    ) -> None:
        self.assertEqual(self.ready_with_task("other[bot]"), [])

    def test_epc_next_names_no_step_for_a_feature_another_orchestrator_of_the_login_owns(
        self,
    ) -> None:
        self.assertEqual(self.ready_with_task("agents[bot]/00000000"), [])

    def test_epc_next_names_epc_sync_for_no_unassigned_item_of_another_orchestrator(self) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        for number, owner in ((5, "other[bot]/00000000"), (6, NAME)):
            text = f"- Owner: `{owner}`\n\n## Needs attention\n\n- [ ] A"
            title = f"`feat/n{number}`: a feature"
            self.host.issue("owner/repo", number, "alice", title=title, body=text)
        lines = step_lines(self.epc("next", env=self.host.app_env()).stdout.splitlines())
        (line,) = (line for line in lines if line.endswith("run `epc sync`"))
        self.assertTrue(line.startswith("owner/repo#6: "), line)

    def test_epc_next_names_no_draft_for_a_feature_without_a_worktree_in_the_workspace(
        self,
    ) -> None:
        self.host.feature("owner/repo", 40, "feat/z", pull=41, draft=False, sha="a" * 40)
        self.assertEqual(self.next(), [])


class PlanTest(StepsCase):
    def scene(self) -> None:
        _, sha = self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/y", 14, pull=15, name="y.txt")
        self.host.epic("owner/repo", 33, ("owner/repo", 12), ("owner/repo", 14))
        self.start_task(12, "feat/x")
        self.advance(name="y.txt")
        self.advance(fetch=False)

    def test_epc_next_names_its_steps_in_order_as_commands_epc_parses_and_writes_nothing(
        self,
    ) -> None:
        self.scene()

        def state() -> list[str]:
            return [
                git("for-each-ref", cwd=self.primary),
                git("worktree", "list", cwd=self.primary),
                git("status", "--porcelain", cwd=self.ws / "feat/y" / "repo"),
                git("ls-files", "--stage", cwd=self.ws / "feat/y" / "repo"),
            ]

        before, writes = state(), list(self.host.writes)
        commands = self.commands()
        with self.subTest("epc sync first, then the drafts and the merges"):
            self.assertEqual(
                commands,
                ["epc sync", "epc pr draft 13", "epc feature merge feat/y"],
            )
        for command in commands:
            with self.subTest("the command parses", command=command):
                cli.parser().parse_args(shlex.split(command)[1:])
        with self.subTest("no ref, index, worktree or host item changes"):
            self.assertEqual((state(), self.host.writes), (before, writes))


class StartableTaskTest(StepsCase):
    def startable(self) -> list[str]:
        return [line.split(":")[0] for line in self.starting()]

    def plan(self, number: int, *lines: str, waits: str = "", needs: str = "") -> None:
        """The feature issue number with the task lines, its first task waiting for waits."""
        section = f"\n\n## `#{number}.1` First\n\n- **Waits for**: {waits}" if waits else ""
        items = f"\n\n## Needs attention\n\n- [ ] {needs}" if needs else ""
        listed = "\n".join(
            fields.TaskLine(f"#{number}.{k}", "T", line).text() for k, line in enumerate(lines, 1)
        )
        self.host.edit("owner/repo", number, body=f"## Tasks\n\n{listed}{section}{items}")

    def test_epc_next_names_a_features_first_task_that_can_start_also_beside_one_in_progress(
        self,
    ) -> None:
        self.make("feat/x", 12)
        self.host.feature("owner/repo", 14, "feat/y")
        self.epic(("repo", 14), ("repo", 12))
        with self.subTest("by the sub-issues' order, a feature without a worktree included"):
            self.assertEqual(self.startable(), ["repo#14.1", "repo#12.1"])
        with self.subTest("a wait on an issue left unread names no later task"):
            self.host.feature("owner/repo", 40, "feat/old")
            self.host.edit("owner/repo", 40, state="closed")
            self.plan(14, "Planned", waits="#40.1")
            self.host.deny("/repos/owner/repo/issues/40", status=500, message="boom")
            with self.assertRaisesRegex(
                steps.Unread, "cannot read owner/repo#40: .*run `epc next` again"
            ):
                self.next()
        with self.subTest("by the tasks' order, past one in progress"):
            self.plan(14, "In progress", "Planned", "Planned")
            self.assertEqual(self.startable(), ["repo#14.2", "repo#12.1"])

    def test_epc_next_names_a_task_waiting_for_an_epic_only_once_the_epic_is_closed(
        self,
    ) -> None:
        self.make("feat/x", 12)
        self.host.feature("owner/repo", 41, "feat/e")
        self.plan(41, "Blocked by #9")
        self.plan(12, "Planned", waits="#40")
        self.epic(("repo", 12))
        self.host.epic("owner/repo", 40, ("owner/repo", 41))
        self.assertEqual(self.startable(), [])
        self.host.feature("owner/repo", 42, "feat/f")
        self.plan(42, "Blocked by #9")
        self.host.sub_issues("owner/repo", 40, ("owner/repo", 41), ("owner/repo", 42))
        for number in (41, 42):
            self.host.edit("owner/repo", number, state="closed", state_reason="completed")
        with self.subTest("open, its features closed"):
            self.host.requests.clear()
            self.assertEqual(self.startable(), [])
            self.assertNotIn("/repos/owner/repo/issues/40", self.host.requests)
        self.host.edit("owner/repo", 40, state="closed", state_reason="completed")
        self.assertEqual(self.startable(), ["repo#12.1"])

    def test_epc_next_names_each_task_whose_wait_never_ends_beside_one_that_can_start(
        self,
    ) -> None:
        self.make("feat/x", 12)
        for number in (14, 16, 18, 20):
            self.host.feature("owner/repo", number, f"feat/n{number}")
        self.plan(12, "Planned", waits="#60")
        self.plan(14, "Planned", waits="#50.1")
        self.plan(16, "Planned", waits="#61.1")
        self.plan(18, "Planned")
        self.plan(20, "Planned", waits="#33")
        self.host.pull("owner/repo", 60, "alice", head="feat/p")
        self.host.feature("owner/repo", 50, "feat/e", author="eve")
        self.plan(50, "a1b2c3d4e5f6")
        self.host.feature("owner/repo", 61, "feat/f")
        self.host.edit("owner/repo", 61, state="closed", state_reason="duplicate")
        self.epic(*(("repo", number) for number in (12, 14, 16, 18, 20)))
        stuck = self.next()
        self.assertEqual(self.starting(), ["repo#18.1: can start (epic #33)"])
        named = {12: "repo#60", 14: "repo#50.1", 16: "repo#61.1", 20: "repo#33"}
        self.assertEqual(len(stuck), len(named), stuck)
        for line, (number, waited) in zip(stuck, named.items()):
            self.assertTrue(line.startswith(f"repo#{number}.1: waits for {waited} ("), line)
            self.assertIn(f"run `epc task edit repo#{number}.1 --file <section>`", line)

    def test_epc_next_passes_over_a_task_that_cannot_start(self) -> None:
        for number in (12, 14, 16, 18, 20):
            self.host.feature("owner/repo", number, f"feat/n{number}")
        self.host.feature("owner/repo", 22, "feat/n22", pull=23, sha="a" * 40)
        self.host.feature("owner/repo", 24, "feat/n24", pull=25, draft=False, sha="b" * 40)
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.plan(24, "Planned")
        self.plan(12, "Planned", "Blocked by #9", waits="#20.1")
        self.plan(14, "Planned", needs="**choose.** Which?")
        self.plan(16, "Planned")
        body = self.host.answers["/repos/owner/repo/issues/16"]["body"]
        self.host.edit("owner/repo", 16, body=f"- Owner: `agents[bot]/00000000`\n\n{body}")
        self.plan(22, "Planned", needs="**try.** It.")
        self.plan(18, "a1b2c3d4e5f6")
        self.plan(20, "Blocked by #9", "Planned")
        self.host.epic("owner/repo", 33, *(("owner/repo", n) for n in (24, 12, 14, 16, 22, 18, 20)))
        run = self.epc("next", env=self.host.app_env())
        self.assertIn("repo#20.2: can start (epic #33)", run.stdout.splitlines())
        with self.subTest("a finished wait lets its task start"):
            self.plan(20, "a1b2c3d4e5f6")
            run = self.epc("next", env=self.host.app_env())
            self.assertIn("repo#12.1: can start (epic #33)", run.stdout.splitlines())

    def test_epc_next_names_each_feature_by_the_epics_order_then_those_outside(
        self,
    ) -> None:
        for number in (12, 14, 16, 18, 20, 22):
            self.host.feature("owner/repo", number, f"feat/n{number}")
        self.host.epic("owner/repo", 34, ("owner/repo", 20), ("owner/repo", 12))
        self.host.epic("owner/repo", 33, ("owner/repo", 22))
        self.host.epic("owner/repo", 35, ("owner/repo", 14))
        self.host.edit("owner/repo", 35, state="closed", state_reason="completed")
        self.assertEqual(
            self.starting(),
            [
                "repo#22.1: can start (epic #33)",
                "repo#20.1: can start (epic #34)",
                "repo#12.1: can start (epic #34)",
                "repo#14.1: can start (no epic)",
                "repo#16.1: can start (no epic)",
                "repo#18.1: can start (no epic)",
            ],
        )

    def test_epc_next_names_ten_features_that_can_start_and_counts_the_rest(self) -> None:
        for number in range(12, 34, 2):
            self.host.feature("owner/repo", number, f"feat/n{number}")
        printed = self.printed_next()
        first = printed.index("repo#12.1: can start (no epic)")
        self.assertEqual(
            printed[first : first + 11],
            [
                *(f"repo#{number}.1: can start (no epic)" for number in range(12, 32, 2)),
                "1 more feature can start",
            ],
        )
        self.assertNotIn("repo#32.1: can start (no epic)", printed)

    def test_epc_next_passes_over_a_feature_outside_an_epic_whose_task_cannot_start(
        self,
    ) -> None:
        self.host.feature("owner/repo", 12, "feat/n12")
        self.host.feature("owner/repo", 14, "feat/n14", pull=15, draft=False, sha="a" * 40)
        self.host.feature("owner/repo", 16, "feat/n16", owner="agents[bot]/00000000")
        self.host.feature("owner/repo", 18, "feat/n18")
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.plan(12, "Planned", needs="**choose.** Which?")
        run = self.epc("next", env=self.host.app_env())
        self.assertEqual(
            [line for line in run.stdout.splitlines() if starts(line)],
            ["repo#18.1: can start (no epic)"],
        )


class UnplannedTest(StepsCase):
    def unplanned(self) -> str | None:
        with mock.patch.dict(os.environ, epc_env({**ENV, **self.host.env()}), clear=True):
            return steps.unplanned(steps.Reading(config.load_workspace(self.ws)))

    def test_the_line_names_the_open_issues_that_nobody_planned(self) -> None:
        self.assertIsNone(self.unplanned())
        items = "## Needs attention\n\n- [ ] **choose.** Which?"
        # number, author, the text of the issue, whether the line names it
        cases = [
            (20, "alice", "", True),
            (21, "mallory", "", True),
            (22, "mallory", items, True),
            (23, "alice", "", True),  # a sub-issue of the epic
            (24, "alice", items, False),
            (25, "alice", "After #12 merges: try it.", False),
            (26, "alice", "After owner/lib#12 merges: try it.", False),
            (27, "alice", "```\nAfter #12 merges:\n```", True),
        ]
        for number, author, text, _ in cases:
            self.host.issue("owner/repo", number, author, title="An issue", body=text)
        self.host.issue("owner/repo", 30, "alice", title="Steps")
        self.host.issue("owner/repo", 31, "alice", title="A step", state="closed")
        self.host.sub_issues("owner/repo", 30, ("owner/repo", 31))
        self.host.feature("owner/repo", 12, "feat/x")
        self.host.epic("owner/repo", 33, ("owner/repo", 12), ("owner/repo", 23))
        named = [f"#{number}" for number, _, _, listed in cases if listed]
        self.assertEqual(self.unplanned(), f"5 open issues are not planned: {', '.join(named)}")

    def test_the_line_names_the_ten_issues_created_last_and_counts_the_rest(self) -> None:
        for at in range(12):
            created = f"2026-01-{at + 1:02}T00:00:00Z"
            self.host.issue("owner/repo", 40 - at, "alice", title="An issue", created=created)
        named = ", ".join(f"#{number}" for number in range(38, 28, -1))
        self.assertEqual(self.unplanned(), f"12 open issues are not planned: {named} and 2 older")

    def test_epc_next_prints_the_line_after_the_features_in_progress(self) -> None:
        self.make("feat/x", 12)
        self.host.issue("owner/repo", 20, "alice", title="An issue")
        lines = self.printed_next()
        self.assertEqual(
            lines[-3:],
            [
                "feat/x (repo#12): 2 planned; no PR",
                "1 open issue is not planned: #20",
                steps.NO_AUTOPILOT,
            ],
        )


def round_of(sha: str, *defects: str | None, repo: str = "owner/repo") -> dict[str, Any]:
    """A review round that read sha, with a defect for each ruling of defects, None for unruled."""
    findings = [{"kind": "defect", **({"ruling": ruling} if ruling else {})} for ruling in defects]
    ranges = [{"repo": repo, "from": sha, "to": sha}]
    return {"size": "md", "ranges": ranges, "findings": findings}


def record_of(review: str, *rounds: dict[str, Any]) -> str:
    data = {"review": review, "rounds": list(rounds)}
    return f"<!-- epc-review {json.dumps(data)} -->"


class FeatureLineTest(StepsCase):
    def task_tree(self, k: int) -> Path:
        """A worktree of task 12.<k> on its task branch, at the head of feat/x."""
        tree = self.ws / ".tasks" / "feat/x" / f"repo-12.{k}" / "repo"
        branch = f"task/feat/x/repo-12.{k}"
        git("worktree", "add", "-q", "-b", branch, str(tree), "feat/x", cwd=self.primary)
        return tree

    def line(
        self, statuses: dict[int, str], *records: str, pull: str = "", head: str = ""
    ) -> str | None:
        """feature_line past the feature's name, its issue's tasks 12.<k> in statuses.
        pull: the state of its PR 13, at head into main; empty for no PR."""

        def item(number: int, kind: str, state: str, text: str = "") -> provider.Details:
            return provider.Details(
                "owner/repo", number, kind, state, "alice", "", text, (), "", "", False
            )

        lines = [
            fields.TaskLine(f"#12.{k}", "Run `epc sync`", status).text()
            for k, status in statuses.items()
        ]
        issue = item(12, "issue", "open", "\n".join(["## Tasks", "", *lines]))
        comments = [{"id": 1, "body": record, "user": {"login": "alice"}} for record in records]
        session = mock.Mock(
            host=provider.GitHub(),
            **{"trusted.return_value": True, "pages.return_value": comments},
        )
        ws = config.load_workspace(self.ws)
        root = self.ws / "feat/x" / "repo"
        feature = steps.Feature(ws, "repo", "owner/repo", "feat/x", root, session, [])
        held = replace(item(13, "pr", pull), head="feat/x", base="main", sha=head)
        feature.pull = held if pull else None
        with mock.patch("epicycle.history.merged_of", return_value=None):
            line = steps.feature_line(feature, issue)
        if line is None:
            return None
        named, _, states = line.partition(": ")
        self.assertEqual(named, "feat/x (repo#12)")
        return states

    def test_a_features_line_states_each_task_under_way_the_counts_of_the_others_and_its_review(
        self,
    ) -> None:
        git("worktree", "add", "-q", "-b", "feat/x", str(self.ws / "feat/x/repo"), cwd=self.primary)
        self.task_tree(1)
        worked = self.task_tree(2)
        read = self.commit(worked, "feat: one", name="one.txt")
        # A merge of the feature's two commits counts as one.
        for name in ("a.txt", "b.txt"):
            self.commit(self.ws / "feat/x" / "repo", "feat: other", name=name)
        git("merge", "-q", "--no-edit", "feat/x", cwd=worked)
        (worked / "draft.txt").write_text("draft\n")
        broken = self.task_tree(3)
        record = Path(git("rev-parse", "--absolute-git-dir", cwd=broken))
        (record / "index").write_text("broken")
        git("branch", "task/feat/x/repo-12.4", read, cwd=self.primary)
        feature = git("rev-parse", "feat/x~1", cwd=self.primary)
        done = self.commit(self.ws / "feat/x" / "repo", "feat: six\n\nTask: #12.6", name="six.txt")
        committed = f"committed as {done[:12]}, its line not written"
        started, finished = "In progress", "a1b2c3d4e5f6"
        round_1 = "#12.2 round 1"
        cases = (
            ("no commits", {1: started}, (), "#12.1 in progress, 0 commits, no review"),
            (
                "commits and no round",
                {2: started},
                (),
                "#12.2 in progress, 2 commits, uncommitted changes, no review",
            ),
            (
                "an unruled defect",
                {2: started},
                (record_of("#12.2", round_of(read, "refuted", None)),),
                f"{round_1}, finding 2 unruled, 1 commit since, uncommitted changes",
            ),
            (
                "a defect ruled fixed",
                {2: started},
                (record_of("#12.2", round_of(read, "fixed")),),
                f"{round_1}, finding 1 ruled fixed, 1 commit since, uncommitted changes",
            ),
            (
                "a passed round",
                {2: started},
                (record_of("#12.2", round_of(read, None), round_of(read)),),
                "#12.2 round 2 left no defect, 1 commit since, uncommitted changes",
            ),
            (
                "a round whose commit git lacks",
                {2: started},
                (record_of("#12.2", round_of("f" * 40)),),
                f"{round_1} left no defect, uncommitted changes",
            ),
            (
                "a round that read another repo",
                {2: started},
                (record_of("#12.2", round_of(read, repo="owner/lib")),),
                f"{round_1} left no defect, uncommitted changes",
            ),
            (
                "two records of one review",
                {1: started},
                (record_of("#12.1", round_of(read)),) * 2,
                "#12.1 2 records of rounds",
            ),
            (
                "a broken worktree",
                {3: started},
                (),
                "#12.3 in progress, cannot read the worktree, no review",
            ),
            (
                "a branch without a worktree",
                {4: started},
                (),
                "#12.4 in progress, 1 commit, no worktree here, no review",
            ),
            ("no branch", {5: started}, (), "#12.5 in progress, no worktree here, no review"),
            (
                "committed, its line not written",
                {6: started},
                (),
                f"#12.6 in progress, {committed}, no review",
            ),
            (
                "committed after a round",
                {6: started},
                (record_of("#12.6", round_of(done)),),
                f"#12.6 round 1 left no defect, {committed}",
            ),
            ("blocked", {1: "Blocked by #7"}, (), "#12.1 blocked by #7"),
            ("blocked elsewhere", {1: "Blocked by o/lib#7"}, (), "#12.1 blocked by o/lib#7"),
            (
                "planned ones",
                {1: "Planned", 2: finished, 5: "Planned"},
                (),
                "2 planned; 1 finished",
            ),
            ("all finished", {1: finished, 2: finished}, (), "2 finished; no feature review"),
            (
                "all finished with a feature review",
                {1: finished},
                (record_of("feature", round_of(feature, None)),),
                "1 finished; feature review round 1, finding 1 unruled, 2 commits since",
            ),
        )
        for name, statuses, records, states in cases:
            with self.subTest(name):
                self.assertEqual(self.line(statuses, *records), f"{states}; no PR")
        # The task's finish is the branch's one commit past main.
        git("reset", "-q", "--hard", "main", cwd=self.ws / "feat/x" / "repo")
        done = self.commit(self.ws / "feat/x" / "repo", "feat: six\n\nTask: #12.6", name="six.txt")
        ended = {6: done[:12], 2: "Cancelled: covered"}
        past = (
            f"commits past main: {done[:12]} (repo#12.6, changed since round 1 of its task review"
        )
        made = review.commit_change(self.primary, done)
        for name, held_change, state in (
            ("its reviewed change", {"change": made}, "no feature review"),
            (
                "a change that a ruling accepted",
                {"change": made, "read": "another", "size": "md"},
                f"{past} read it): run `epc review record owner/repo#12 --commit <sha> --md <file>`",
            ),
            (
                "another change",
                {"change": "another"},
                f"{past}): read the change, then rule on a finding again: run `epc review record repo#12.6 --round 1 --file <rulings>`",
            ),
        ):
            with self.subTest("the only task finished with " + name):
                held = record_of("#12.6", round_of(done, "refuted") | held_change)
                line = self.line({6: done[:12]}, held)
                self.assertEqual(line, f"1 finished; {state}; no PR")
        for name, statuses, pull, line in (
            (
                "a draft PR without an open task",
                ended,
                "draft",
                "1 finished; no feature review; draft PR #13",
            ),
            ("a ready PR with an open task", {1: "Planned"}, "open", "1 planned; ready PR #13"),
            ("a ready PR without an open task", ended, "open", None),
        ):
            with self.subTest(name):
                clean = record_of("#12.6", round_of(done) | {"change": made})
                got = self.line(statuses, clean, pull=pull, head=done)
                self.assertEqual(got, line)


class WorkInProgressTest(StepsCase):
    def next_env(self) -> dict[str, str]:
        return self.host.app_env()

    def test_epc_next_states_the_work_in_progress_after_its_steps_with_one_read_for_each_feature(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        _, x = self.make("feat/x", 12, pull=13, owner=NAME)
        self.make("feat/y", 14, owner=NAME)
        self.make("feat/ready", 16, pull=17, draft=False, owner=NAME)
        self.make("feat/other", 18, pull=19, owner="agents[bot]/00000000")
        self.host.end_tasks("owner/repo", 12)
        text = self.host.issues["owner/repo"][14]["body"]
        for old, new in (
            ("First: Planned", "First: In progress"),
            ("Second: Planned", "Second: Blocked by #7"),
        ):
            text = text.replace(old, new)
        self.host.edit("owner/repo", 14, body=text)
        record = record_of("#14.1", round_of(x, None))
        self.host.comment("owner/repo", 14, "alice", record, "2026-01-01T00:00:00Z")
        self.advance(fetch=False)
        lines = self.printed_next()

        def requests() -> int:
            del self.host.requests[:]
            self.printed_next()
            return sum("/comments" in str(request) for request in self.host.requests)

        with mock.patch.object(steps, "in_progress", return_value=[]):
            without = requests()
        self.assertEqual(requests() - without, 2)
        self.assertIn("run `epc sync`", lines[0])
        self.assertEqual(
            lines[lines.index(steps.IN_PROGRESS) + 1 :],
            [
                "feat/x (repo#12): 2 finished; no feature review; draft PR #13",
                "feat/y (repo#14): #14.1 round 1, finding 1 unruled, no worktree here; "
                "#14.2 blocked by #7; no PR",
                steps.NO_AUTOPILOT,
            ],
        )

    def test_epc_next_prints_its_steps_alone_and_exits_1_where_the_comments_go_unread(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.advance(fetch=False)
        self.host.deny("/repos/owner/repo/issues/12/comments", status=500, message="boom")
        run = self.epc("next", ok=False)
        lines = run.stdout.splitlines()
        self.assertEqual((run.returncode, self.commands(lines)), (1, ["epc sync"]))
        self.assertEqual(len(step_lines(lines)), 1, lines)
        self.assertIn("run `epc next` again", run.stderr)


class TransferredTest(StepsCase):
    """Issues that the host answers with an issue of another repo."""

    held = True

    def next_env(self) -> dict[str, str]:
        return self.host.app_env() if self.held else {}

    def transfer(self, number: int) -> None:
        del self.host.issues["owner/repo"][number]
        self.host.deny(
            f"/repos/owner/repo/issues/{number}",
            301,
            "Moved Permanently",
            headers={"Location": "/repos/owner/new/issues/13"},
        )

    def test_a_transferred_issue_is_named_and_stops_only_what_writes_to_its_feature(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        # Each has a task under way: feat/x with a draft PR on a merged base,
        # feat/r with a ready PR, and feat/w without a PR.
        self.make("feat/x", 12, pull=40, owner=NAME)
        self.make("feat/r", 22, pull=41, draft=False, owner=NAME)
        self.make("feat/w", 18, owner=NAME)
        branches = {"feat/x": 12, "feat/r": 22, "feat/w": 18}
        for branch, number in branches.items():
            self.start_task(number, branch)
        self.host.pull("owner/repo", 39, "alice", head="feat/a", merged=True)
        self.host.pulls["owner/repo"][40]["base"]["ref"] = "feat/a"
        for number in (14, 16):
            self.host.feature("owner/repo", number, f"feat/n{number}", owner=NAME)
        section = "\n\n## `#14.1` First\n\n- **Waits for**: #30"
        self.host.edit("owner/repo", 14, body=self.host.issues["owner/repo"][14]["body"] + section)
        self.epic(("repo", 14), ("repo", 16))
        self.host.issue("owner/repo", 30, "alice", title="`feat/e`: a feature")
        notes = self.ws / ".notes" / "repo-30"
        notes.mkdir(parents=True)
        self.host.issue("owner/new", 13, "alice", title="`feat/moved`: a feature")
        for number in (*branches.values(), 30):
            self.transfer(number)
        named = "owner/new#13"
        for held in (True, False):
            with self.subTest("epc next", held=held):
                self.held = held
                lines = self.next()
                self.assertEqual(
                    self.starting(),
                    ["repo#14.2: can start (epic #33)", "repo#16.1: can start (epic #33)"],
                )
                for start in ("repo#14.1:", *(f"{branch}:" for branch in branches)):
                    (line,) = [line for line in lines if line.startswith(start)]
                    self.assertIn(named, line)
        env = self.host.app_env()
        with self.subTest("the owner check"):
            del self.host.writes[:]
            run = self.epc("pr", "draft", "owner/repo#40", ok=False, env=env)
            self.assertEqual(run.returncode, 1, run.stdout)
            self.assertIn(named, run.stderr)
            self.assertEqual(self.host.writes, [])
        with self.subTest("epc sync"):
            run = self.epc("sync", ok=False, env=env)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            for branch in branches:
                self.assertRegex(run.stdout, rf"(?m){branch}/repo: .*{named}.*`gh api ")
            (line,) = [line for line in run.stdout.splitlines() if str(notes) in line]
            self.assertIn(named, line)
            self.assertTrue(notes.is_dir())
        with self.subTest("epc feature start"):
            run = self.epc("feature", "start", "owner/repo#30", ok=False, env=env)
            self.assertEqual(run.returncode, 1, run.stdout)
            self.assertIn(named, run.stderr)
            self.assertNotIn("has no issue", run.stderr)
        with self.subTest("a Base line"):
            self.make("feat/y", 20, owner=NAME)
            body = self.host.issues["owner/repo"][20]["body"]
            self.host.edit("owner/repo", 20, body=f"- Base: #30\n\n{body}")
            run = self.epc("sync", ok=False, env=env)
            (line,) = [line for line in run.stderr.splitlines() if "Base line" in line]
            self.assertIn(named, line)
            self.assertNotIn("does not exist", line)
        with self.subTest("epc task finish"):
            run = self.epc("task", "finish", "repo#18.1", "-m", "feat: w", ok=False, env=env)
            self.assertIn(named, run.stderr)
            self.assertEqual(re.findall("`(.*?)`", run.stderr), ["epc sync"])
        for args in (("start", "feat/w"), ("take", "feat/x")):
            with self.subTest("the commands named give the branch its issue", args=args):
                run = self.epc("feature", *args, ok=False, env=env)
                self.assertEqual(run.returncode, 1, run.stdout)
                found = re.search("`(gh api .*?<summary>')`, then `epc (.*?)`$", run.stderr)
                assert found is not None, run.stderr
                _, _, path, _, title = shlex.split(found[1])
                self.assertEqual(path, "repos/owner/repo/issues")
                self.host.create_issue("owner/repo", {"title": title.removeprefix("title=")})
                self.epc(*shlex.split(found[2]), env=env)
                run = self.epc("next", env=env)
                self.assertIn(f"{args[1]} (repo#", run.stdout.partition(steps.IN_PROGRESS)[2])


class UntitledStepTest(StepsCase):
    def test_epc_next_names_the_retitle_of_a_started_features_issue_that_lost_its_form(
        self,
    ) -> None:
        self.make("feat/x", 12)
        self.start_task(12, "feat/x")
        self.host.edit("owner/repo", 12, title="A feature")
        self.assertIn(
            "gh api -X PATCH repos/owner/repo/issues/12 -f title='`feat/x`: <summary>'",
            self.commands(),
        )


class RefusalTest(StepsCase):
    def test_epc_next_outside_a_workspace_refuses_in_one_line(self) -> None:
        outside = tempfile.mkdtemp()
        self.addCleanup(subprocess.run, ["rm", "-rf", outside])
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "next"],
            cwd=outside,
            env=epc_env({**ENV, **self.host.env()}),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.strip().splitlines()), 1, run.stderr)

    def test_epc_next_names_a_host_left_unread_in_one_line_and_exits_1(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.host.down()
        run = self.epc("next", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.strip().splitlines()), 1, run.stderr)
        self.assertIn("cannot read", run.stderr)

    def test_epc_next_names_a_host_left_unread_at_a_features_base_in_one_line_and_exits_1(
        self,
    ) -> None:
        self.make("feat/x", 12)
        error = provider.HostError("down", 500)
        with (
            mock.patch.dict(os.environ, {**ENV, **self.host.env()}),
            mock.patch.object(tracking, "feature_base", side_effect=error),
        ):
            with self.assertRaises(Failure) as raised:
                steps.main(self.ws, out=mock.Mock())
        self.assertIn("cannot read", str(raised.exception))
        self.assertEqual(len(str(raised.exception).splitlines()), 1)
        self.assertTrue(str(raised.exception).endswith("run `epc next` again"))

    def test_epc_next_names_a_host_that_fails_a_read_outside_the_lists_in_one_line_and_exits_1(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.epic(("repo", 12))
        self.host.deny("/repos/owner/repo", status=500, message="boom")
        run = self.epc("next", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.strip().splitlines()), 1, run.stderr)
        self.assertIn("run `epc next` again", run.stderr)

    def test_steps_due_raises_unread_for_a_host_left_unread(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.host.down()
        with mock.patch.dict(os.environ, {**ENV, **self.host.env()}):
            with self.assertRaises(steps.Unread):
                steps.due(config.load_workspace(self.ws))

    def test_epc_next_names_a_stalled_origin_as_an_origin_left_unread(self) -> None:
        stall = Path(tempfile.mkdtemp(dir=self.ws))
        helper = stall / "git-remote-stall"
        helper.write_text("#!/bin/sh\nsleep 30\n")
        helper.chmod(0o755)
        git("remote", "set-url", "origin", "stall::x", cwd=self.primary)
        with (
            mock.patch.dict(
                os.environ, {**ENV, **self.host.env(), "PATH": f"{stall}:{os.environ['PATH']}"}
            ),
            mock.patch.dict(kit_git.SECONDS, {"ls-remote": 1}),
        ):
            with self.assertRaises(Failure) as raised:
                steps.main(self.ws, out=mock.Mock())
        self.assertIn("cannot read repo: git ls-remote origin", str(raised.exception))

    def test_epc_next_names_an_origin_left_unread_in_one_line_and_exits_1(self) -> None:
        git("remote", "set-url", "origin", str(self.ws / "gone.git"), cwd=self.primary)
        run = self.epc("next", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("cannot read repo: git ls-remote origin", run.stderr)


class TwoReposTest(StepsCase):
    repos = ("repo", "lib")

    def test_epc_next_names_a_conflict_with_a_base_whose_name_another_repos_draft_step_holds(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.start_task(12, "feat/x")
        self.make("feat/x", 16, repo="lib")
        self.host.feature("owner/lib", 18, "feat/y")
        start = ("feature", "start", "feat/y", "--base", "feat/x", "--repo", "lib")
        self.epc(*start, "--peers", "none")
        checkout = self.ws / "feat/y" / "lib"
        self.commit(checkout, "feat: y", name="shared.txt")
        git("push", "-q", "-u", "origin", "feat/y", cwd=checkout)
        self.advance("feat/x", name="shared.txt", repo="lib")
        commands = self.commands()
        self.assertIn("epc pr draft 'owner/repo#13'", commands)
        self.assertIn("epc feature merge feat/y --repo lib", commands)

    def test_epc_next_names_the_clean_merge_of_the_first_draft_of_each_repo_of_an_epic_of_two_repos(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.make("feat/w", 16, pull=17)
        self.make("feat/y", 14, pull=15, repo="lib")
        self.make("feat/v", 18, pull=19, repo="lib")
        self.host.epic(
            "owner/repo",
            33,
            ("owner/repo", 12),
            ("owner/lib", 14),
            ("owner/repo", 16),
            ("owner/lib", 18),
        )
        self.advance()
        self.advance(repo="lib")
        self.assertEqual(
            self.merges(),
            [
                "epc feature merge --clean-only feat/x --repo repo",
                "epc feature merge --clean-only feat/y --repo lib",
            ],
        )

    def test_epc_next_names_the_tasks_of_an_epic_of_two_repos_in_the_epics_order_past_a_question(
        self,
    ) -> None:
        self.host.feature("owner/repo", 12, "feat/x")
        self.host.feature("owner/lib", 14, "feat/y")
        self.host.issue("owner/repo", 20, "alice", title="A question")
        repo, lib = "repo#12.1: can start (epic #33)", "lib#14.1: can start (epic owner/repo#33)"
        for subs, named in (((14, 12), [lib, repo]), ((12, 14), [repo, lib])):
            with self.subTest(subs):
                self.host.epic(
                    "owner/repo",
                    33,
                    ("owner/repo", 20),
                    *(("owner/lib" if n == 14 else "owner/repo", n) for n in subs),
                )
                self.assertEqual(self.starting(), named)

    def test_epc_next_takes_the_epics_by_the_workspaces_repos_then_by_number(self) -> None:
        for number, repo in ((12, "lib"), (14, "repo"), (16, "repo")):
            self.host.feature(f"owner/{repo}", number, "feat/x" if number < 16 else "feat/y")
        self.host.epic("owner/lib", 33, ("owner/lib", 12))
        self.host.epic("owner/repo", 35, ("owner/repo", 14))
        self.host.epic("owner/repo", 34, ("owner/repo", 16))
        self.assertEqual(
            self.starting(),
            [
                "repo#16.1: can start (epic #34)",
                "repo#14.1: can start (epic #35)",
                "lib#12.1: can start (epic #33)",
            ],
        )

    def test_epc_next_names_no_merge_of_the_head_of_a_ready_pr_of_another_repo(self) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/y", 14, pull=15, repo="lib")
        self.host.epic("owner/repo", 33, ("owner/repo", 12), ("owner/lib", 14))
        self.assertEqual(self.merges(), [])

    def test_the_line_on_issues_not_planned_names_each_by_its_repo_beside_others(self) -> None:
        self.host.issue("owner/lib", 20, "alice", title="An issue")
        self.assertIn("1 open issue is not planned: lib#20", self.printed_next())

    def test_epc_next_prints_its_steps_beside_a_worktree_in_a_folder_named_for_another_repo(
        self,
    ) -> None:
        misplaced = self.ws / "feat/z" / "repo"
        git("worktree", "add", "-q", "-b", "feat/z", str(misplaced), cwd=self.ws / "main" / "lib")
        self.advance(fetch=False)
        self.assertEqual(self.commands(), ["epc sync"])
