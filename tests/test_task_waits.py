"""epc task start and epc task view of a task whose section holds `- **Waits for**:`."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from typing import cast

from test_tasks import COMMIT
from test_tasks import DOWN
from test_tasks import ISSUE
from test_tasks import TaskStartCase
from test_tracking import LIB
from test_tracking import REPO
from test_tracking import git

from epicycle import fields  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import tasks  # noqa: E402

THIRD = "## `#12.3` Third\n\nThe third.\n"
THIRD_TASK = layout.Task("repo#12.3")
FIX = "run `epc task edit repo#12.3 --file <section>` to re-plan the task"


def feature_body(
    waits: str | None,
    lines: str = "",
    base: str = "",
    second: str = "Planned",
    third: str = "Planned",
) -> str:
    tasks = (
        f"- [x] `#12.1` First: {COMMIT}\n- [ ] `#12.2` Second: {second}\n- [ ] `#12.3` Third: {third}\n"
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
        self.assertIn("- [ ] `#12.3` Third: In progress", self.body(ISSUE))

    def refuses(self, said: str, *args: str) -> None:
        self.refused("start", "repo#12.3", *args, said=said)
        self.no_task()
        self.unwritten()

    def primary(self) -> Path:
        return self.ws / "main" / "repo"

    def worktree(self, branch: str, base: str) -> Path:
        self.epc("feature", "start", branch, "--base", base)
        return self.ws / branch / "repo"

    def short_commit(self, checkout: Path, name: str) -> str:
        """Returns the commit's twelve-digit name."""
        return self.commit(checkout, f"feat: {name}", name=f"{name}.txt")[:12]


class WaitsTest(unittest.TestCase):
    def test_waits_for_reads_each_task_of_a_value_wrapped_over_two_lines(self) -> None:
        lines = ["## `#12.3` Third", "", "- **Waits for**: #12.1,", "  owner/lib#14.1"]
        self.assertEqual(tasks.waits_for(lines, THIRD_TASK), ["#12.1", "owner/lib#14.1"])

    def test_waits_for_leaves_a_line_of_a_fenced_block_unread(self) -> None:
        lines = ["## `#12.3` Third", "", "```", "- **Waits for**: #12.1", "```"]
        self.assertEqual(tasks.waits_for(lines, THIRD_TASK), [])

    def test_read_wait_names_the_line_holding_the_waited_name_outside_code(self) -> None:
        ws = cast("layout.Workspace", SimpleNamespace(repos={"repo": None}))
        issue = SimpleNamespace(
            body="## Tasks\n\n- [ ] #12.1 First: Planned\n", reference="owner/repo#12"
        )
        read = cast("Any", {("repo", 12): (None, issue, "")})
        with self.assertRaises(tasks.WaitError) as caught:
            tasks.read_wait(ws, THIRD_TASK, "#12.1", read)
        self.assertIn('"- [ ] `#12.1` First: Planned"', caught.exception.fix or "")

    def test_read_wait_refuses_an_entry_naming_no_task_of_the_issue(self) -> None:
        ws = cast("layout.Workspace", SimpleNamespace(repos={"repo": None}))
        issue = SimpleNamespace(
            body="## Tasks\n\n- [ ] `#12.1` First: Planned\n", reference="owner/repo#12"
        )
        read = cast("Any", {("repo", 12): (None, issue, "")})
        for named, said in (
            ("#12", fields.NAME_FORM),
            ("repo#12.1", fields.NAME_FORM),
            ("#12.9", "owner/repo#12 has no line for repo#12.9"),
        ):
            with self.subTest(named=named):
                with self.assertRaises(tasks.WaitError) as caught:
                    tasks.read_wait(ws, THIRD_TASK, named, read)
                self.assertIn(said, caught.exception.why)


class TaskStartWaitsTest(TaskWaitsCase):
    def test_epc_task_start_refuses_a_task_waiting_on_an_unfinished_task(self) -> None:
        second = "In progress"
        self.waiting("#12.2", second=second)
        self.issue_of(14, "- [ ] `#14.1` Other: Planned")
        with self.subTest("a task of its own feature"):
            self.refuses(
                f"repo#12.3 waits for repo#12.2 ({second}); run `epc task start repo#12.3` again once "
                "it finishes"
            )
        with self.subTest("a box ticked without a commit"):
            body = feature_body("#12.2", second=second)
            self.host.edit(REPO, 12, body=body.replace("- [ ] `#12.2`", "- [x] `#12.2`"))
            self.refuses(
                f"repo#12.3 waits for repo#12.2 ({second}); run `epc task start repo#12.3` again once "
                "it finishes"
            )
        with self.subTest("a collapsed section"):
            body = feature_body(None, second=second)
            collapsed = fields.collapsed("`#12.3` Third", ["- **Waits for**: #12.2"])
            self.host.edit(REPO, 12, body=body.replace(THIRD, "\n".join(collapsed)))
            self.refuses(
                f"repo#12.3 waits for repo#12.2 ({second}); run `epc task start repo#12.3` again once "
                "it finishes"
            )
        with self.subTest("a task of another feature"):
            self.host.edit(REPO, 12, body=feature_body("#12.1, #14.1"))
            self.refuses(
                "repo#12.3 waits for repo#14.1 (Planned); run `epc task start repo#12.3` again once "
                "it finishes"
            )
        with self.subTest("two unfinished tasks"):
            self.host.edit(REPO, 12, body=feature_body("#12.2, #14.1", second=second))
            self.refuses(
                f"repo#12.3 waits for repo#12.2 ({second}), repo#14.1 (Planned); run "
                "`epc task start repo#12.3` again once they finish"
            )
        with self.subTest("a cancelled task"):
            lines = "- ~~`#12.4` Fourth~~: Cancelled: covered\n"
            self.host.edit(REPO, 12, body=feature_body("#12.4", lines=lines))
            self.refuses(f"repo#12.3 waits for repo#12.4 (Cancelled: covered); {FIX}")
        for line in (f"- [x] `#16.1` Done: {COMMIT}", "- [ ] `#16.1` Open: Planned"):
            with self.subTest("a task of a cancelled feature", line=line):
                self.issue_of(16, line, state="closed")
                self.host.edit(REPO, 16, state_reason="not_planned")
                self.host.edit(REPO, 12, body=feature_body("#16.1"))
                self.refuses(
                    "repo#12.3 waits for repo#16.1 (Cancelled: its feature owner/repo#16 was "
                    f"cancelled); {FIX}"
                )

        with self.subTest("an unfinished task of a closed feature"):
            self.issue_of(16, "- [ ] `#16.1` Open: In progress", state="closed")
            self.host.edit(REPO, 16, state_reason="completed")
            self.refuses(
                "repo#12.3 waits for repo#16.1 (Cancelled: its feature owner/repo#16 closed "
                f"with the task unfinished); {FIX}"
            )

    def test_epc_task_start_starts_a_task_once_each_task_its_waits_for_names_has_a_checked_line(
        self,
    ) -> None:
        self.waiting("#12.1, #14.1")
        self.issue_of(14, f"- [x] `#14.1` Other: {COMMIT}")
        self.starts()

    def test_epc_task_start_waits_for_another_repos_task_named_by_owner_and_repo_until_it_finishes(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(body=feature_body("owner/lib#1.1"), number=12)
        self.host.issue(LIB, 1, "alice", **other_issue(1, "- [ ] `#1.1` Other: Planned"))
        self.epc("feature", "start", "feat/x", "--repo", "repo")
        self.refuses(
            "repo#12.3 waits for lib#1.1 (Planned); run `epc task start repo#12.3` again once it finishes"
        )
        self.host.edit(LIB, 1, body=f"## Tasks\n\n- [x] `#1.1` Other: {COMMIT}\n")
        self.starts()

    def test_epc_task_start_refuses_a_waits_for_on_an_origin_no_repo_has_naming_epc_repo_add(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(body=feature_body("elsewhere/lib#1.1"), number=12)
        self.host.issue(LIB, 1, "alice", **other_issue(1, f"- [x] `#1.1` Other: {COMMIT}"))
        self.epc("feature", "start", "feat/x", "--repo", "repo")
        self.refuses(
            "the Waits for of repo#12.3 names elsewhere/lib#1.1: the workspace has no repo whose "
            "origin is elsewhere/lib; run `epc repo add <url>`"
        )

    def test_epc_task_start_refuses_a_waits_for_naming_the_task_itself_naming_epc_task_edit(
        self,
    ) -> None:
        self.waiting("#12.3")
        self.refuses(f"the Waits for of repo#12.3 names repo#12.3: the task itself; {FIX}")

    def test_epc_task_start_refuses_a_waits_for_of_none_naming_epc_task_edit(self) -> None:
        self.waiting("none")
        self.refuses(
            f"the Waits for of repo#12.3 names none: not a task id of the form {fields.NAME_FORM} or {fields.OWNED_FORM}; {FIX}"
        )

    def test_epc_task_start_refuses_a_task_waiting_on_a_task_its_bases_branch_holds_and_its_feature_branch_lacks_naming_epc_feature_merge(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(body=feature_body("#17.1", base="- Base: #17\n\n"), number=12)
        self.issue_of(17, "- [ ] `#17.1` Base work: Planned")
        base = self.worktree("feat/w", "main")
        self.worktree("feat/x", "feat/w")
        commit = self.short_commit(base, "base work")
        self.host.edit(REPO, 17, body=f"## Tasks\n\n- [x] `#17.1` Base work: {commit}\n")
        self.refuses(
            "feat/x does not have the work of repo#17.1, which repo#12.3 waits for and feat/w has; run "
            "`epc feature merge feat/x feat/w`"
        )
        git("merge", "-q", "--no-edit", "feat/w", cwd=self.ws / "feat/x" / "repo")
        self.starts()

    def test_epc_task_start_refuses_a_task_waiting_on_a_task_a_branch_below_its_base_holds_and_its_feature_branch_lacks_naming_epc_feature_merge(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(body=feature_body("#16.1", base="- Base: #17\n\n"), number=12)
        self.issue_of(17, "- [ ] `#17.1` Middle: Planned", base="- Base: #16\n\n")
        self.host.issue(
            REPO, 16, "alice", **other_issue(16, "- [ ] `#16.1` Lowest work: Planned", "feat/v")
        )
        lowest = self.worktree("feat/v", "main")
        self.worktree("feat/w", "feat/v")
        self.worktree("feat/x", "feat/w")
        commit = self.short_commit(lowest, "lowest work")
        self.host.edit(REPO, 16, body=f"## Tasks\n\n- [x] `#16.1` Lowest work: {commit}\n")
        self.refuses(
            "feat/x does not have the work of repo#16.1, which repo#12.3 waits for and feat/v has; run "
            "`epc feature merge feat/w feat/v`, then `epc feature merge feat/x feat/w`"
        )

    def test_epc_task_start_of_a_task_whose_base_merged_names_the_merge_of_the_repos_base_branch_into_its_feature_branch(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(body=feature_body("#17.1", base="- Base: #17\n\n"), number=12)
        self.issue_of(17, "- [ ] `#17.1` Base work: Planned")
        base = self.worktree("feat/w", "main")
        self.worktree("feat/x", "feat/w")
        commit = self.short_commit(base, "base work")
        git("merge", "-q", "--no-edit", "feat/w", cwd=self.ws / "feat/x" / "repo")
        source = self.ws / ".remotes" / "repo-source"
        squash = self.commit(source, "feat: base work", name="squash.txt")
        git("push", "-q", str(self.ws / ".remotes" / "repo.git"), "main", cwd=source)
        self.host.edit(
            REPO, 17, body=f"## Tasks\n\n- [x] `#17.1` Base work: {commit}\n", state="closed"
        )
        self.host.pull(
            REPO, 18, "alice", head="feat/w", merged=True, body="- Closes #17", merge_commit=squash
        )
        self.refuses(
            "feat/x does not have the work of repo#17.1, which repo#12.3 waits for and main has; run "
            "`epc feature merge feat/x main`"
        )

    def squashed(self, held: bool) -> None:
        self.waiting("#14.1")
        source, remote = (
            self.ws / ".remotes" / "repo-source",
            str(self.ws / ".remotes" / "repo.git"),
        )
        squash = self.commit(source, "feat: other work", name="squash.txt")
        git("push", "-q", remote, "main", cwd=source)
        if held:
            git("fetch", "-q", "origin", cwd=self.primary())
            git("merge", "-q", "--no-edit", "origin/main", cwd=self.ws / "feat/x" / "repo")
        commit = self.short_commit(source, "later work")
        git("push", "-q", remote, "main", cwd=source)
        self.issue_of(14, f"- [x] `#14.1` Other: {commit}", state="closed")
        self.host.pull(
            REPO, 15, "alice", head="feat/w", merged=True, body="- Closes #14", merge_commit=squash
        )

    def test_epc_task_start_refuses_a_task_waiting_on_a_task_of_a_feature_merged_by_a_squash_commit_that_the_repos_base_branch_holds_and_its_feature_branch_lacks_naming_epc_feature_merge(
        self,
    ) -> None:
        self.squashed(held=False)
        self.refuses(
            "feat/x does not have the work of repo#14.1, which repo#12.3 waits for and main has; run "
            "`epc feature merge feat/x main`"
        )

    def test_epc_task_start_starts_a_task_waiting_on_a_task_of_a_merged_feature_whose_merge_commit_its_feature_branch_holds(
        self,
    ) -> None:
        self.squashed(held=True)
        self.starts()

    def test_epc_task_start_refuses_where_the_fetch_of_origin_fails_naming_the_rerun(self) -> None:
        self.waiting("#14.1")
        self.issue_of(14, f"- [x] `#14.1` Other: {COMMIT}")
        os.rename(self.ws / ".remotes" / "repo.git", self.ws / ".remotes" / "gone.git")
        run = self.epc("task", "start", "repo#12.3", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertRegex(
            run.stderr,
            r"^epc task start: git fetch -q --prune origin: .*Could not read from remote.*; run "
            r"`epc task start repo#12\.3` again once origin is reachable\n$",
        )
        self.no_task()
        self.unwritten()

    def test_epc_task_start_of_a_task_waiting_on_finished_tasks_of_its_feature_alone_fetches_nothing(
        self,
    ) -> None:
        self.waiting("#12.1")
        os.rename(self.ws / ".remotes" / "repo.git", self.ws / ".remotes" / "gone.git")
        self.starts()

    def test_epc_task_start_refuses_where_an_awaited_tasks_issue_goes_unread_naming_the_rerun(
        self,
    ) -> None:
        self.waiting("#14.1")
        self.issue_of(14, f"- [x] `#14.1` Other: {COMMIT}")
        self.host.deny(f"/repos/{REPO}/issues/14", 503, "unavailable")
        run = self.epc("task", "start", "repo#12.3", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertRegex(
            run.stderr,
            r"^epc task start: repo#12\.3 waits for repo#14\.1: cannot read owner/repo#14: "
            r".*; run `epc task start repo#12\.3` again\n$",
        )
        self.no_task()
        self.unwritten()

    def test_epc_task_start_with_a_given_branch_its_own_issue_unread_starts_and_warns_that_its_waits_went_unchecked(
        self,
    ) -> None:
        self.waiting("#14.1")
        self.issue_of(14, "- [ ] `#14.1` Other: Planned")
        run = self.epc("task", "start", "repo#12.3", "feat/x", env=DOWN)
        self.assertIn(
            "repo#12.3 goes on feat/x unchecked, its Waits for included; run "
            "`epc task start repo#12.3 feat/x` again\n",
            run.stdout,
        )
        self.assertEqual(git("branch", "--show-current", cwd=self.third()), "task/feat/x/repo-12.3")

    def test_epc_task_start_of_a_task_in_progress_leaves_its_waits_unread(self) -> None:
        self.waiting("#14.1", third="In progress")
        self.issue_of(14, "- [ ] `#14.1` Other: Planned")
        self.host.deny(f"/repos/{REPO}/issues/14", 503, "unavailable")
        self.epc("task", "start", "repo#12.3")
        self.assertEqual(git("branch", "--show-current", cwd=self.third()), "task/feat/x/repo-12.3")
        self.assertNotIn(f"/repos/{REPO}/issues/14", self.host.requests)


class TaskViewWaitsTest(TaskWaitsCase):
    def test_epc_task_view_prints_each_awaited_task_with_its_status(self) -> None:
        self.waiting(
            "#12.1, #14.1, #12.4, #12.9",
            lines="- ~~`#12.4` Fourth~~: Cancelled: covered\n",
        )
        self.issue_of(14, "- [ ] `#14.1` Other: Blocked by #30")
        lines = self.epc("task", "view", "repo#12.3").stdout.splitlines()
        self.assertEqual(
            lines[:4],
            [
                "- [ ] `#12.3` Third: Planned",
                "feature: owner/repo#12, feat/x",
                "base: main",
                f"waits for: repo#12.1 (finished as {COMMIT}), repo#14.1 (Blocked by #30), repo#12.4 (Cancelled: covered), "
                "repo#12.9 (owner/repo#12 has no line for repo#12.9)",
            ],
        )


if __name__ == "__main__":
    unittest.main()
