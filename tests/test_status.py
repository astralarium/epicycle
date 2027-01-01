"""`epc status`: the overview of what waits for a person and how far the work is."""

from __future__ import annotations

import json
import os
import shutil
import unittest
from unittest import mock

from cases import StepsCase
from hoststub import NAME
from hoststub import orchestrator
from kit import ENV
from kit import REPO
from kit import epc_env
from kit import git

from epicycle import autopilot
from epicycle import config
from epicycle import status
from epicycle import steps

COMMIT = "0" * 12
STOPPED = "Autopilot: not running here"


def tasks(number: int, *states: str) -> str:
    """The Tasks section of issue number, one line of each state."""
    lines = []
    for k, state in enumerate(states, 1):
        named = f"`#{number}.{k}` Task"
        if state.startswith("Cancelled"):
            lines.append(f"- ~~{named}~~: {state}")
        else:
            lines.append(f"- [{'x' if state == COMMIT else ' '}] {named}: {state}")
    return "\n".join(["## Tasks", "", *lines])


def attention(*lines: str) -> str:
    return "\n".join(["## Needs attention", "", *lines, "", ""])


class ProgressTest(unittest.TestCase):
    def test_progress_says_how_far_the_task_lines_are(self) -> None:
        cases = [
            ((), None),
            (("Planned", "Planned"), None),
            (("Planned", "Cancelled: dropped"), None),
            ((COMMIT, "Cancelled: dropped"), "all tasks finished, in final review"),
            (("Blocked by #30", "In progress"), "2 tasks open, in progress"),
            ((COMMIT, "Blocked by #30", "Planned"), "2 tasks open, waits for #30"),
            ((COMMIT, "Planned"), "1 task open"),
        ]
        for states, said in cases:
            with self.subTest(states):
                self.assertEqual(status.progress(tasks(5, *states)), said)

    def test_a_finished_feature_bound_upstream_names_no_final_review(self) -> None:
        self.assertEqual(status.progress(tasks(5, COMMIT), upstream=True), "all tasks finished")


class StatusCase(StepsCase):
    def issue(
        self,
        number: int,
        title: str,
        text: str = "",
        repo: str = REPO,
        assignees: tuple[str, ...] = (),
    ) -> None:
        self.host.issue(repo, number, "alice", title=title, body=text, assignees=assignees)

    def ready(self, number: int, pull: int, title: str, repo: str = REPO) -> str:
        """A feature whose tasks are finished, with its ready PR; returns the PR's head."""
        branch = f"feat/{number}"
        self.issue(number, f"`{branch}`: {title}", tasks(number, COMMIT), repo)
        sha = self.head_of_pull(repo, pull)
        self.host.pull(repo, pull, "alice", head=branch, sha=sha, body=f"- Closes #{number}")
        return sha

    def head_of_pull(self, repo: str, pull: int) -> str:
        """A commit of its own for PR pull, which repo's primary checkout holds."""
        primary = self.ws / "main" / repo.split("/")[1]
        tree = ("commit-tree", "HEAD^{tree}", "-p", "HEAD")
        return git(*tree, "-m", f"chore: head {pull}", cwd=primary)

    def overview(self) -> list[str]:
        env = epc_env({**ENV, **self.host.env()})
        with mock.patch.dict(os.environ, env, clear=True):
            return status.overview(steps.Reading(config.load_workspace(self.ws), "epc status"))


class StatusCommandTest(StatusCase):
    def test_epc_status_prints_each_part_then_the_epics_and_the_autopilot(self) -> None:
        self.ready(11, 12, "Show the invoice total")
        self.issue(18, "Choose a currency", attention("- [ ] One", "- [ ] Two"))
        waiting = attention("- Ready once #12 merges")
        self.issue(15, "`feat/export`: Export an invoice", waiting + tasks(15, COMMIT))
        merged = attention("- Ready once #9 merges")
        self.issue(32, "`feat/vat`: Show the VAT", merged + tasks(32, COMMIT))
        sha = self.head_of_pull(REPO, 33)
        self.host.pull(REPO, 33, "alice", body="- Closes #32", head="feat/vat", sha=sha, draft=True)
        self.host.check_run(REPO, sha, "test", "in_progress")
        self.issue(20, "`feat/import`: Import invoices", tasks(20, COMMIT, "In progress"))
        self.issue(22, "`feat/later`: Send reminders", tasks(22, "Planned"))
        self.issue(30, "Invoices")
        self.issue(9, "`feat/first`: Create invoices", tasks(9, COMMIT))
        self.host.sub_issues(REPO, 30, *((REPO, number) for number in (9, 11, 15, 20, 22)))
        self.host.edit(REPO, 9, state="closed", state_reason="completed")
        self.host.link()
        self.assertEqual(
            self.epc("status").stdout.splitlines(),
            [
                "Needs attention",
                "  #18  Choose a currency       2 open items",
                "",
                "Ready to merge",
                "  #12  Show the invoice total  no checks",
                "",
                "Ready next",
                "  #15  Export an invoice       done, after #12",
                "  #32  Show the VAT            done, to be marked ready",
                "",
                "In progress",
                "  #20  Import invoices         1 task open, in progress",
                "",
                "Epic: Invoices                 1 of 5 features merged",
                STOPPED,
            ],
        )

    def test_epc_status_with_the_host_down_prints_one_line_that_names_the_rerun(self) -> None:
        self.host.down()
        run = self.epc("status", ok=False)
        self.assertEqual((run.returncode, run.stdout), (1, ""), run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("run `epc status` again", run.stderr)

    def test_epc_status_outside_a_workspace_refuses_in_one_line(self) -> None:
        (self.ws / "epicycle.json").unlink()
        run = self.epc("status", ok=False)
        self.assertEqual((run.returncode, run.stdout), (1, ""), run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)


class OverviewTest(StatusCase):
    def test_nothing_to_show_says_that_nothing_needs_attention_and_the_autopilot(self) -> None:
        self.assertEqual(self.overview(), ["Nothing needs attention.", "", STOPPED])
        with autopilot.alone(self.ws):
            self.assertEqual(self.overview()[-1], "Autopilot: running")

    def test_a_ready_pr_is_in_progress_where_its_checks_failed_or_it_conflicts(self) -> None:
        sha = self.ready(11, 12, "Total")

        def shown(heading: str) -> str:
            lines = self.overview()
            return lines[lines.index(heading) + 1].rsplit("  ", 1)[1]

        self.assertEqual(shown("Ready to merge"), "no checks")
        for state, conclusion, heading, words in (
            ("in_progress", "", "Ready to merge", "checks running"),
            ("completed", "success", "Ready to merge", "checks green"),
            ("completed", "failure", "In progress", "checks failed"),
        ):
            self.host.check_run(REPO, sha, "test", state, conclusion)
            self.assertEqual(shown(heading), words)
        self.host.answers[f"/repos/{REPO}/commits/{sha}/check-runs"] = {"check_runs": []}
        self.host.commit(REPO, sha, "2026-01-01T00:00:00Z", workflows=["ci.yml"])
        self.host.judge(REPO, 12, False)
        self.assertEqual(shown("In progress"), "conflicts with its base")

    def test_a_waiting_draft_is_in_progress_where_its_checks_failed_or_it_conflicts(self) -> None:
        self.ready(11, 12, "Total")
        waiting = attention("- Ready once #12 merges")
        self.issue(24, "`feat/tax`: Add the tax", waiting + tasks(24, COMMIT))
        sha = self.head_of_pull(REPO, 25)
        self.host.pull(REPO, 25, "alice", body="- Closes #24", head="feat/tax", sha=sha, draft=True)
        self.host.link()
        for state, conclusion, mergeable, heading, words in (
            ("in_progress", "", True, "Ready next", "done, after #12"),
            ("completed", "failure", True, "In progress", "done, checks failed"),
            ("completed", "success", False, "In progress", "done, conflicts with its base"),
        ):
            with self.subTest(words):
                self.host.check_run(REPO, sha, "test", state, conclusion)
                self.host.judge(REPO, 25, mergeable)
                lines = self.overview()
                self.assertTrue(lines[lines.index(heading) + 1].endswith(words), lines)

    def test_a_finished_features_draft_with_a_failed_check_is_named_by_status_and_next(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        _, sha = self.make("feat/tax", 24, pull=25, owner=NAME)
        self.host.end_tasks(REPO, 24)
        self.host.check_run(REPO, sha, "tests", conclusion="failure")
        lines = self.overview()
        row = lines[lines.index("In progress") + 1]
        self.assertTrue(row.endswith("done, checks failed"), lines)
        out = self.epc("next", env=self.host.app_env()).stdout.splitlines()
        (line,) = [line for line in out if line.startswith("feat/tax (")]
        self.assertTrue(line.endswith("draft PR #25, checks failed: tests failure"), line)
        self.host.deny(f"/repos/{REPO}/commits/{sha}/check-runs", 403, "not allowed")
        lines = self.overview()
        self.assertIn("#24", "\n".join(lines))
        self.assertNotIn("checks", "\n".join(lines))
        out = self.epc("next", env=self.host.app_env()).stdout.splitlines()
        (line,) = [line for line in out if line.startswith("feat/tax (")]
        self.assertTrue(line.endswith("draft PR #25"), line)

    def test_a_conflicting_pr_with_green_checks_says_that_it_conflicts(self) -> None:
        sha = self.ready(11, 12, "Total")
        self.host.check_run(REPO, sha, "test", conclusion="success")
        self.host.judge(REPO, 12, False)
        self.assertEqual(
            self.overview(),
            [
                "Nothing needs attention.",
                "",
                "In progress",
                "  #12  Total  conflicts with its base",
                "",
                STOPPED,
            ],
        )

    def test_a_ready_pr_of_a_repo_without_its_primary_checkout_is_shown(self) -> None:
        self.ready(11, 12, "Total")
        shutil.rmtree(self.ws / "main" / "repo")
        lines = self.overview()
        self.assertIn("#12", lines[1])
        self.assertIn("no checks", lines[1])

    def test_an_issue_with_an_open_item_of_the_user_stands_in_place_of_its_ready_pr(self) -> None:
        self.ready(11, 12, "Total")
        self.host.edit(REPO, 11, body=attention("- [ ] Pick a color") + tasks(11, COMMIT))
        self.assertEqual(
            self.overview(), ["Needs attention", "  #11  Total  1 open item", "", STOPPED]
        )

    def test_an_open_item_is_shown_to_its_assignee_and_without_a_user_to_anyone(self) -> None:
        self.issue(18, "Mine", attention("- [ ] One"), assignees=("alice",))
        self.issue(19, "Theirs", attention("- [ ] One"), assignees=("bob",))

        def shown() -> list[str]:
            return [line.split()[1] for line in self.overview() if line.startswith("  ")]

        self.assertEqual(shown(), ["Mine"])
        held = json.loads((self.ws / "epicycle.json").read_text())
        del held["user"]
        (self.ws / "epicycle.json").write_text(json.dumps(held))
        self.assertEqual(shown(), ["Mine", "Theirs"])

    def test_an_issue_by_an_author_who_cannot_write_to_the_repo_is_left_out(self) -> None:
        self.host.issue(REPO, 18, "mallory", title="Ask", body=attention("- [ ] One"))
        self.assertEqual(self.overview()[0], "Nothing needs attention.")

    def test_a_pr_without_an_issue_and_another_orchestrators_feature_are_shown(self) -> None:
        sha = self.head_of_pull(REPO, 12)
        self.host.pull(REPO, 12, "alice", title="A lone change", sha=sha)
        self.issue(
            20, "`feat/x`: Theirs", "- Owner: `bob/1234`\n\n" + tasks(20, "In progress", "Planned")
        )
        lines = self.overview()
        self.assertEqual(lines[:2], ["Ready to merge", "  #12  A lone change  no checks"])
        self.assertEqual(lines[4].split(), ["#20", "Theirs", *"2 tasks open, in progress".split()])

    def test_a_title_over_44_characters_is_cut(self) -> None:
        self.issue(1, "\x1b[31m" + "a" * 44, attention("- [ ] One"))
        self.issue(2, "b" * 45, attention("- [ ] One"))
        lines = self.overview()
        self.assertEqual([lines[1].split()[1], lines[2].split()[1]], ["a" * 44, "b" * 41 + "..."])

    def test_an_epic_counts_no_question_and_no_feature_closed_as_not_planned(self) -> None:
        self.issue(30, "Epic of invoices")
        self.issue(31, "`feat/a`: A", tasks(31, "Planned"))
        self.issue(32, "`feat/b`: B")
        self.issue(33, "A question")
        self.host.sub_issues(REPO, 30, (REPO, 31), (REPO, 32), (REPO, 33))
        self.host.edit(REPO, 32, state="closed", state_reason="not_planned")
        self.host.link()
        self.assertEqual(
            self.overview()[2], "Epic of invoices  0 of 1 feature merged", self.overview()
        )

    def test_status_asks_nothing_that_epc_next_does_not(self) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        del self.host.requests[:]
        self.printed_next()
        planned = set(self.host.requests)
        del self.host.requests[:]
        self.overview()
        self.assertLessEqual(set(self.host.requests), planned)


class TwoRepoStatusTest(StatusCase):
    repos = ("repo", "lib")

    def test_each_number_opens_with_its_repos_folder(self) -> None:
        self.ready(11, 12, "Total", "owner/lib")
        waiting = attention("- Ready once #12 merges")
        self.issue(15, "`feat/export`: Export", waiting + tasks(15, COMMIT), "owner/lib")
        self.issue(18, "Ask", attention("- [ ] One"))
        lines = self.overview()
        self.assertEqual(
            [line.split()[0] for line in lines if line.startswith("  ")],
            ["repo#18", "lib#12", "lib#15"],
            lines,
        )
        self.assertTrue(lines[7].endswith("done, after lib#12"), lines)

    def test_a_repo_that_is_not_on_github_has_a_line_after_the_autopilot(self) -> None:
        held = json.loads((self.ws / "epicycle.json").read_text())
        held["repos"]["lib"]["remotes"]["origin"] = "https://gitlab.com/owner/lib.git"
        (self.ws / "epicycle.json").write_text(json.dumps(held))
        self.assertEqual(
            self.overview()[-2:], [STOPPED, "lib is not on GitHub, so it is not shown."]
        )

    def test_a_repo_that_github_does_not_find_has_a_line_and_the_others_are_shown(self) -> None:
        self.issue(18, "Ask", attention("- [ ] One"))
        for listed in ("issues", "pulls"):
            self.host.deny(f"/repos/owner/lib/{listed}", 404)
        lines = self.overview()
        self.assertIn("repo#18", lines[1])
        self.assertEqual(lines[-1], "GitHub does not find lib, so it is not shown.")
