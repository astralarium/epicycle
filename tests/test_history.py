"""The history of merged PRs: what of a branch reached its base."""

from __future__ import annotations

import itertools
import os
import subprocess
import time
from pathlib import Path
from unittest import mock

from cases import MergedCase
from cases import ReworkCase
from hoststub import METHODS
from kit import git
from kit import run

from epicycle import config
from epicycle import history
from epicycle import provider


class MergedHistoryTest(MergedCase):
    def ended(self, clone: Path) -> str:
        """Why history.finished says that the branch of clone ended at its head, else ""."""
        tip, name = self.head("HEAD", clone), git("branch", "--show-current", cwd=clone)
        git("fetch", "-q", "--prune", "origin", cwd=self.main)
        git("fetch", "-q", str(clone), tip, cwd=self.main)
        with mock.patch.dict(os.environ, self.env, clear=True):
            provider.MERGED.clear()
            return history.finished(config.load_workspace(self.ws), "app", name, tip) or ""

    def test_the_default_branch_is_ended_by_no_pr_and_no_history_is_read_for_it(self) -> None:
        git("fetch", "-q", "origin", cwd=self.main)
        ref = "refs/remotes/origin/main"
        with mock.patch.dict(os.environ, self.env, clear=True):
            ws = config.load_workspace(self.ws)
            for tip in (self.head(ref, self.main), ref):
                with (
                    self.subTest(tip),
                    mock.patch.object(history, "oldest_own") as oldest,
                    mock.patch.object(history, "commit_times") as times,
                ):
                    self.assertIsNone(history.ending_pull(ws, "app", "feat/x", tip))
                    oldest.assert_not_called()
                    times.assert_not_called()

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
        late = dict(self.env, GIT_COMMITTER_DATE=f"@{at + 5 * history.DAY} +0000")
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

    def test_a_command_sees_a_squash_merge_fetched_after_its_first_read(self) -> None:
        parent = self.branch("feat/parent")
        self.line(parent, "one", "parent")
        self.pushed(parent)
        git("fetch", "-q", "origin", cwd=self.main)
        with mock.patch.dict(os.environ, self.env, clear=True):
            ws = config.load_workspace(self.ws)
            sides = ("origin/feat/parent", "origin/main")
            self.assertEqual(history.grafts(ws, "app", *sides), [])
            squash = self.land(7, parent)
            self.assertEqual(history.grafts(ws, "app", *sides), [])
            git("fetch", "-q", "origin", cwd=self.main)
            found = history.grafts(ws, "app", *sides)
        self.assertEqual([entry.commit for entry in found], [squash])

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
            squashes = history.grafts(ws, "app", "feat/x", "origin/main")
            with history.replacing(self.main, squashes):
                pass
        self.assertEqual(
            git("for-each-ref", "--format=%(refname)", "refs/epicycle", cwd=self.main), held
        )


class SendsTest(ReworkCase):
    def test_a_send_whose_commit_the_branch_lacks_is_no_send_of_it(self) -> None:
        other = git("commit-tree", "-m", "feat: other", "upstream/main^{tree}", cwd=self.primary)
        sides = (self.primary, other, self.first, "upstream/main")
        self.assertEqual(history.sends(*sides), [])
        self.assertEqual(history.unmerged_sends(*sides), [self.first])
