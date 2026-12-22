"""epc task start and epc task view of a task whose section holds `- **Waits for**:`."""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from test_tasks import COMMIT
from test_tasks import DOWN
from test_tasks import ISSUE
from test_tasks import TaskStartCase
from test_tracking import LIB
from test_tracking import REPO
from test_tracking import git

from epicycle import tasks  # noqa: E402

THIRD = "## repo#12.3 Third\n\nThe third.\n"
FIX = "run `epc task edit repo#12.3 --file <section>` to re-plan the task"


def feature_body(
    waits: str | None,
    lines: str = "",
    base: str = "",
    second: str = "Planned",
    third: str = "Planned",
) -> str:
    tasks = (
        f"- [x] repo#12.1 First: {COMMIT}\n- [ ] repo#12.2 Second: {second}\n- [ ] repo#12.3 Third: {third}\n"
        + lines
    )
    section = THIRD if waits is None else THIRD + f"- **Waits for**: {waits}\n"
    return f"{base}## Tasks\n\n{tasks}\n{section}"


def other_issue(
    number: int, line: str, branch: str = "feat/w", state: str = "open", base: str = ""
) -> dict[str, str]:
    return dict(
        title=f"`{branch}`: another feature", body=f"{base}## Tasks\n\n{line}\n", state=state
    )


class TaskWaitsCase(TaskStartCase):
    def waiting(self, waits: str | None, lines: str = "", **statuses: str) -> Path:
        return self.started(feature_body(waits, lines, **statuses))

    def issue_of(self, number: int, line: str, **fields: str) -> None:
        self.host.issue(REPO, number, "alice", **other_issue(number, line, **fields))

    def third(self) -> Path:
        return self.checkout("repo#12.3")

    def starts(self, *args: str) -> None:
        self.epc("task", "start", "repo#12.3", *args)
        self.assertEqual(git("branch", "--show-current", cwd=self.third()), "task/feat/x/repo-12.3")
        self.assertIn(
            "- [ ] repo#12.3 Third: In progress (`task/feat/x/repo-12.3`)", self.body(ISSUE)
        )

    def refuses(self, said: str, *args: str) -> None:
        self.refused("start", "repo#12.3", *args, said=said)
        self.no_task()
        self.unwritten()

    def primary(self) -> Path:
        return self.ws / "main" / "repo"

    def worktree(self, branch: str, base: str) -> Path:
        self.epc("worktree", "add", branch, "--base", base)
        return self.ws / branch.replace("/", "-") / "repo"

    def landed_commit(self, checkout: Path, name: str) -> str:
        """Returns the commit's twelve-digit name."""
        return self.commit(checkout, f"feat: {name}", name=f"{name}.txt")[:12]


class TaskStartWaitsTest(TaskWaitsCase):
    def test_epc_task_start_refuses_a_planned_task_whose_waits_for_names_a_task_of_its_feature_yet_to_land_naming_that_task_and_its_status_and_adds_no_worktree(
        self,
    ) -> None:
        self.waiting("repo#12.2", second="In progress (`task/feat/x/repo-12.2`)")
        self.refuses(
            "repo#12.3 waits for repo#12.2 (In progress (`task/feat/x/repo-12.2`)); run `epc task start "
            "repo#12.3` once they land"
        )

    def test_epc_task_start_refuses_a_task_whose_waits_for_names_a_task_of_another_feature_yet_to_land(
        self,
    ) -> None:
        self.waiting("repo#12.1, repo#14.1")
        self.issue_of(14, "- [ ] repo#14.1 Other: Planned")
        self.refuses(
            "repo#12.3 waits for repo#14.1 (Planned); run `epc task start repo#12.3` once they land"
        )

    def test_epc_task_start_starts_a_task_once_each_task_its_waits_for_names_has_a_checked_line(
        self,
    ) -> None:
        self.waiting("repo#12.1, repo#14.1")
        self.issue_of(14, f"- [x] repo#14.1 Other: {COMMIT}")
        self.starts()

    def test_epc_task_start_reads_an_awaited_task_of_a_merged_features_closed_issue_as_landed(
        self,
    ) -> None:
        self.waiting("repo#14.1")
        self.issue_of(14, f"- [x] repo#14.1 Other: {COMMIT}", state="closed")
        self.host.pull(REPO, 15, "alice", head="feat/w", merged=True, body="- Closes #14")
        self.starts()

    def test_epc_task_start_starts_a_task_whose_waits_for_names_a_landed_task_of_a_feature_in_another_repo(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(body=feature_body("lib#1.1"), number=12)
        self.host.issue(LIB, 1, "alice", **other_issue(1, f"- [x] lib#1.1 Other: {COMMIT}"))
        self.epc("worktree", "add", "feat/x", "--repo", "repo")
        self.starts()

    def test_epc_task_start_reads_a_waits_for_of_none_as_no_waits(self) -> None:
        self.waiting("None")
        self.starts()

    def test_waits_for_reads_a_value_of_none_or_nothing_in_any_case_as_no_waits_and_keeps_a_named_task(
        self,
    ) -> None:
        for value in ("none", "None", "NOTHING", "nothing", "None.", "nothing."):
            with self.subTest(value=value):
                lines = ["## repo#12.3 Third", "", f"- **Waits for**: {value}"]
                self.assertEqual(tasks.waits_for(lines, "repo#12.3"), [])
        lines = ["## repo#12.3 Third", "", "- **Waits for**: repo#12.1, none"]
        self.assertEqual(tasks.waits_for(lines, "repo#12.3"), ["repo#12.1"])

    def test_epc_task_start_reads_each_task_of_a_waits_for_wrapped_over_two_lines(self) -> None:
        self.waiting("repo#12.1,\n  repo#14.1")
        self.issue_of(14, "- [ ] repo#14.1 Other: Planned")
        self.refuses(
            "repo#12.3 waits for repo#14.1 (Planned); run `epc task start repo#12.3` once they land"
        )

    def test_epc_task_start_refuses_a_task_whose_waits_for_names_a_cancelled_task_naming_epc_task_edit(
        self,
    ) -> None:
        self.waiting("repo#12.4", lines="- ~~repo#12.4 Fourth~~: Cancelled: covered\n")
        self.refuses(f"repo#12.3 waits for repo#12.4 (Cancelled: covered); {FIX}")

    def test_epc_task_start_refuses_a_waits_for_naming_a_malformed_id_naming_epc_task_edit(
        self,
    ) -> None:
        self.waiting("repo#12")
        self.refuses(
            f"the Waits for of repo#12.3 names repo#12: no task id of the form <repo>#<n>.<k>; {FIX}"
        )

    def test_epc_task_start_refuses_a_waits_for_naming_the_task_itself_naming_epc_task_edit(
        self,
    ) -> None:
        self.waiting("repo#12.3")
        self.refuses(f"the Waits for of repo#12.3 names repo#12.3: the task itself; {FIX}")

    def test_epc_task_start_refuses_a_waits_for_naming_a_task_its_issue_holds_no_line_for_naming_epc_task_edit(
        self,
    ) -> None:
        self.waiting("repo#12.9")
        self.refuses(
            f"the Waits for of repo#12.3 names repo#12.9: owner/repo#12 holds no line for repo#12.9; {FIX}"
        )

    def test_epc_task_start_refuses_a_waits_for_naming_a_siblings_task_by_its_branch_naming_epc_task_edit(
        self,
    ) -> None:
        self.waiting("`feat/w` task 2")
        self.refuses(
            f"the Waits for of repo#12.3 names `feat/w` task 2: a sibling's task by its branch; write its "
            f"task id; {FIX}"
        )

    def test_epc_task_start_refuses_a_task_waiting_on_a_task_its_bases_branch_holds_and_its_feature_branch_lacks_naming_epc_worktree_merge(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(body=feature_body("repo#17.1", base="- Base: #17\n\n"), number=12)
        self.issue_of(17, "- [ ] repo#17.1 Base work: Planned")
        base = self.worktree("feat/w", "main")
        self.worktree("feat/x", "feat/w")
        landed = self.landed_commit(base, "base work")
        self.host.edit(REPO, 17, body=f"## Tasks\n\n- [x] repo#17.1 Base work: {landed}\n")
        self.refuses(
            "feat/x lacks the work of repo#17.1, which repo#12.3 waits for and feat/w holds; run "
            "`epc worktree merge feat/x feat/w`"
        )
        git("merge", "-q", "--no-edit", "feat/w", cwd=self.ws / "feat-x" / "repo")
        self.starts()

    def test_epc_task_start_refuses_a_task_waiting_on_a_task_a_branch_below_its_base_holds_and_its_feature_branch_lacks_naming_epc_worktree_merge(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(body=feature_body("repo#16.1", base="- Base: #17\n\n"), number=12)
        self.issue_of(17, "- [ ] repo#17.1 Middle: Planned", base="- Base: #16\n\n")
        self.host.issue(
            REPO, 16, "alice", **other_issue(16, "- [ ] repo#16.1 Lowest work: Planned", "feat/v")
        )
        lowest = self.worktree("feat/v", "main")
        self.worktree("feat/w", "feat/v")
        self.worktree("feat/x", "feat/w")
        landed = self.landed_commit(lowest, "lowest work")
        self.host.edit(REPO, 16, body=f"## Tasks\n\n- [x] repo#16.1 Lowest work: {landed}\n")
        self.refuses(
            "feat/x lacks the work of repo#16.1, which repo#12.3 waits for and feat/v holds; run "
            "`epc worktree merge feat/w feat/v`, then `epc worktree merge feat/x feat/w`"
        )

    def test_epc_task_start_of_a_task_whose_base_merged_names_the_merge_of_the_repos_base_branch_into_its_feature_branch(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(body=feature_body("repo#17.1", base="- Base: #17\n\n"), number=12)
        self.issue_of(17, "- [ ] repo#17.1 Base work: Planned")
        base = self.worktree("feat/w", "main")
        self.worktree("feat/x", "feat/w")
        landed = self.landed_commit(base, "base work")
        git("merge", "-q", "--no-edit", "feat/w", cwd=self.ws / "feat-x" / "repo")
        source = self.ws / ".remotes" / "repo-source"
        squash = self.commit(source, "feat: base work", name="squash.txt")
        git("push", "-q", str(self.ws / ".remotes" / "repo.git"), "main", cwd=source)
        self.host.edit(
            REPO, 17, body=f"## Tasks\n\n- [x] repo#17.1 Base work: {landed}\n", state="closed"
        )
        self.host.pull(
            REPO, 18, "alice", head="feat/w", merged=True, body="- Closes #17", merge_commit=squash
        )
        self.refuses(
            "feat/x lacks the work of repo#17.1, which repo#12.3 waits for and main holds; run "
            "`epc worktree merge feat/x main`"
        )

    def squashed(self, held: bool) -> None:
        self.waiting("repo#14.1")
        source, remote = (
            self.ws / ".remotes" / "repo-source",
            str(self.ws / ".remotes" / "repo.git"),
        )
        squash = self.commit(source, "feat: other work", name="squash.txt")
        git("push", "-q", remote, "main", cwd=source)
        if held:
            git("fetch", "-q", "origin", cwd=self.primary())
            git("merge", "-q", "--no-edit", "origin/main", cwd=self.ws / "feat-x" / "repo")
        landed = self.landed_commit(source, "later work")
        git("push", "-q", remote, "main", cwd=source)
        self.issue_of(14, f"- [x] repo#14.1 Other: {landed}", state="closed")
        self.host.pull(
            REPO, 15, "alice", head="feat/w", merged=True, body="- Closes #14", merge_commit=squash
        )

    def test_epc_task_start_refuses_a_task_waiting_on_a_task_of_a_feature_merged_by_a_squash_commit_that_the_repos_base_branch_holds_and_its_feature_branch_lacks_naming_epc_worktree_merge(
        self,
    ) -> None:
        self.squashed(held=False)
        self.refuses(
            "feat/x lacks the work of repo#14.1, which repo#12.3 waits for and main holds; run "
            "`epc worktree merge feat/x main`"
        )

    def test_epc_task_start_starts_a_task_waiting_on_a_task_of_a_merged_feature_whose_merge_commit_its_feature_branch_holds(
        self,
    ) -> None:
        self.squashed(held=True)
        self.starts()

    def test_epc_task_start_refuses_where_the_fetch_of_origin_fails_naming_the_rerun(self) -> None:
        self.waiting("repo#14.1")
        self.issue_of(14, f"- [x] repo#14.1 Other: {COMMIT}")
        os.rename(self.ws / ".remotes" / "repo.git", self.ws / ".remotes" / "gone.git")
        run = self.epc("task", "start", "repo#12.3", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertRegex(
            run.stderr,
            r"^epc task start: git fetch -q --prune origin: .*; run "
            r"`epc task start repo#12\.3` again once origin answers\n$",
        )
        self.no_task()
        self.unwritten()

    def test_epc_task_start_of_a_task_waiting_on_landed_tasks_of_its_own_feature_alone_fetches_nothing(
        self,
    ) -> None:
        self.waiting("repo#12.1")
        os.rename(self.ws / ".remotes" / "repo.git", self.ws / ".remotes" / "gone.git")
        self.starts()

    def test_epc_task_start_refuses_where_an_awaited_tasks_issue_goes_unread_naming_the_rerun(
        self,
    ) -> None:
        self.waiting("repo#14.1")
        self.issue_of(14, f"- [x] repo#14.1 Other: {COMMIT}")
        self.host.deny(f"/repos/{REPO}/issues/14", 503, "unavailable")
        run = self.epc("task", "start", "repo#12.3", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertRegex(
            run.stderr,
            r"^epc task start: repo#12\.3 waits for repo#14\.1: owner/repo#14 went unread: "
            r".*; run `epc task start repo#12\.3` again once the host answers\n$",
        )
        self.no_task()
        self.unwritten()

    def test_epc_task_start_with_a_given_branch_its_own_issue_unread_starts_and_warns_that_its_waits_went_unchecked(
        self,
    ) -> None:
        self.waiting("repo#14.1")
        self.issue_of(14, "- [ ] repo#14.1 Other: Planned")
        run = self.epc("task", "start", "repo#12.3", "feat/x", env=DOWN)
        self.assertIn(
            ", and with it the Waits for of repo#12.3; repo#12.3 goes on feat/x unchecked: run "
            "`epc task start repo#12.3 feat/x` again once the host answers\n",
            run.stdout,
        )
        self.assertEqual(git("branch", "--show-current", cwd=self.third()), "task/feat/x/repo-12.3")

    def test_epc_task_start_of_a_task_in_progress_leaves_its_waits_unread(self) -> None:
        self.waiting("repo#14.1", third="In progress (`task/feat/x/repo-12.3`)")
        self.issue_of(14, "- [ ] repo#14.1 Other: Planned")
        self.host.deny(f"/repos/{REPO}/issues/14", 503, "unavailable")
        self.epc("task", "start", "repo#12.3")
        self.assertEqual(git("branch", "--show-current", cwd=self.third()), "task/feat/x/repo-12.3")
        self.assertNotIn(f"/repos/{REPO}/issues/14", self.host.requests)

    def test_epc_task_start_of_a_task_without_waits_for_starts(self) -> None:
        self.waiting(None)
        self.starts()


class TaskViewWaitsTest(TaskWaitsCase):
    def test_epc_task_view_prints_each_awaited_task_with_its_status(self) -> None:
        self.waiting(
            "repo#12.1, repo#14.1, repo#12.4, repo#12.9",
            lines="- ~~repo#12.4 Fourth~~: Cancelled: covered\n",
        )
        self.issue_of(14, "- [ ] repo#14.1 Other: Blocked by #30")
        lines = self.epc("task", "view", "repo#12.3").stdout.splitlines()
        self.assertEqual(
            lines[:4],
            [
                "- [ ] repo#12.3 Third: Planned",
                "feature: owner/repo#12, feat/x",
                "base: main",
                f"waits for: repo#12.1 (landed as {COMMIT}), repo#14.1 (Blocked by #30), repo#12.4 (Cancelled: covered), "
                "repo#12.9 (owner/repo#12 holds no line for repo#12.9)",
            ],
        )

    def test_epc_task_view_of_a_task_without_waits_for_prints_no_waits_line(self) -> None:
        self.waiting(None)
        lines = self.epc("task", "view", "repo#12.3").stdout.splitlines()
        self.assertFalse(any(line.startswith("waits for:") for line in lines))


if __name__ == "__main__":
    unittest.main()
