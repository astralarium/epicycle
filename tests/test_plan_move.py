"""epc plan move and epc plan cancel against a stub GitHub API on 127.0.0.1."""

from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from collections.abc import Callable
from collections.abc import Mapping
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from hoststub import NAME  # noqa: E402
from hoststub import orchestrator  # noqa: E402
from test_epic import main_here  # noqa: E402
from test_epicycle import ROOT  # noqa: E402
from test_tracking import ENV  # noqa: E402
from test_tracking import REPO  # noqa: E402
from test_tracking import HostCase  # noqa: E402
from test_tracking import epc_env  # noqa: E402
from test_tracking import git  # noqa: E402

TASKS = "## Tasks\n\n- [ ] `#{n}.1` First: Planned\n"


class PlanMoveCase(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.issue(REPO, 33, "alice", title="The epic", body="## Aim\n\nOne.")
        self.host.issue(REPO, 34, "alice", title="The next epic", body="## Aim\n\nTwo.")
        bases = {11: "`main`", 12: "#11", 13: "`main`"}
        for number, branch in ((11, "feat/w"), (12, "feat/x"), (13, "feat/y")):
            self.feature(
                number,
                branch,
                f"- Epic: #33\n- Base: {bases[number]}\n\n{TASKS.format(n=number)}",
            )
        self.feature(14, "feat/z", f"- Epic: #34\n- Base: `main`\n\n{TASKS.format(n=14)}")
        self.feature(20, "feat/b", f"- Base: `feat/elsewhere`\n\n{TASKS.format(n=20)}", "Backlog")
        self.host.sub_issues(REPO, 33, (REPO, 11), (REPO, 12), (REPO, 13))
        self.host.sub_issues(REPO, 34, (REPO, 14))

    def feature(self, number: int, branch: str, body: str, status: str = "Todo") -> None:
        self.host.issue(
            REPO,
            number,
            "alice",
            title=f"`{branch}`: feature {number}",
            body=body,
        )
        self.host.set_status(REPO, number, status)

    def hosted(self) -> None:
        (self.ws / "epicycle.json").write_text(
            json.dumps(
                {"repos": {"repo": {"remotes": {"origin": f"https://github.com/{REPO}.git"}}}}
            )
        )

    def fill(self, epic: int = 34) -> None:
        """Adds closed features to the epic until it holds 100 sub-issues."""
        held = self.host.subs[(REPO, epic)]
        done = [(REPO, number) for number in range(100, 200 - len(held))]
        for _, number in done:
            self.host.issue(REPO, number, "alice", title=f"done {number}", state="closed")
        self.host.sub_issues(REPO, epic, *held, *done)

    def entry(self, number: int) -> dict[str, Any]:
        return self.host.issues[REPO][number]

    def subs(self, epic: int = 33) -> list[int]:
        return [number for _, number in self.host.subs[(REPO, epic)]]

    def refused(self, *args: str, said: str) -> subprocess.CompletedProcess[str]:
        run = self.epc("plan", *args, ok=False)
        self.assertEqual(
            (run.returncode, run.stderr), (1, f"epc plan {args[0]}: {said}\n"), run.stdout
        )
        return run

    def epic_writes(self) -> list[str]:
        return [path for path, _ in self.host.writes if path.startswith(f"/repos/{REPO}/issues/")]


class InProcessCase(PlanMoveCase):
    """Runs each epc plan command in this process."""

    # True in the test of bin/epc's exit status and error line.
    spawned = False

    def epc(
        self, *args: str, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        if args[0] != "plan" or self.spawned:
            return super().epc(*args, ok=ok, env=env)
        run = main_here(args, epc_env({**ENV, **self.host.env(), **(env or {})}), self.ws)
        if ok:
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run


class PlanMoveTest(InProcessCase):
    def setUp(self) -> None:
        super().setUp()
        self.hosted()

    def test_epc_plan_move_20_epic_33_makes_it_33s_last_sub_issue_with_epic_33_base_the_repos_base_branch_and_status_todo(
        self,
    ) -> None:
        run = self.epc("plan", "move", "20", "--epic", "33")
        self.assertEqual(self.subs(), [11, 12, 13, 20])
        self.assertEqual(
            self.entry(20)["body"], f"- Epic: #33\n- Base: `main`\n\n{TASKS.format(n=20)}"
        )
        self.assertEqual(self.host.status_name(REPO, 20), "Todo")
        self.assertTrue(run.stdout.endswith(f"{REPO}#20 moved to {REPO}#33\n"), run.stdout)

    def test_epc_plan_move_20_epic_33_before_13_makes_it_33s_sub_issue_ahead_of_13(self) -> None:
        self.epc("plan", "move", "20", "--epic", "33", "--before", "13")
        self.assertEqual(self.subs(), [11, 12, 20, 13])

    def test_epc_plan_move_12_epic_34_moves_a_sub_issue_of_33_into_34(self) -> None:
        self.epc("plan", "move", "12", "--epic", "34")
        self.assertEqual((self.subs(), self.subs(34)), ([11, 13], [14, 12]))
        self.assertEqual(
            self.entry(12)["body"], f"- Epic: #34\n- Base: `main`\n\n{TASKS.format(n=12)}"
        )

    def test_epc_plan_move_refuses_the_epic_that_a_task_of_the_feature_waits_for(self) -> None:
        body = self.entry(13)["body"]
        self.host.edit(REPO, 13, body=f"{body}\n## `#13.1` First\n\n- **Waits for**: #34\n")
        run = self.epc("plan", "move", "13", "--epic", "34", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"a task of {REPO}#13 waits for {REPO}#34", run.stderr)
        self.assertEqual(self.epic_writes(), [])

    def test_epc_plan_move_to_a_full_epic_is_refused_and_the_feature_stays_in_its_old_one(
        self,
    ) -> None:
        self.fill(34)
        writes = len(self.host.writes)
        run = self.epc("plan", "move", "12", "--epic", "34", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"{REPO}#34 has room for 0 more features", run.stderr)
        self.assertEqual(self.subs(), [11, 12, 13])
        self.assertEqual(self.host.writes[writes:], [])

    def test_epc_plan_move_of_a_feature_moved_by_hand_on_the_host_starts_from_its_parent(
        self,
    ) -> None:
        self.host.sub_issues(REPO, 33, (REPO, 11), (REPO, 13))
        self.host.sub_issues(REPO, 34, (REPO, 14), (REPO, 12))
        self.epc("plan", "move", "12", "--epic", "33")
        self.assertEqual((self.subs(33), self.subs(34)), ([11, 13, 12], [14]))
        self.assertEqual(
            self.entry(12)["body"], f"- Epic: #33\n- Base: `main`\n\n{TASKS.format(n=12)}"
        )

    def test_a_reorder_rerun_after_its_sub_issue_write_failed_keeps_the_base(self) -> None:
        path = f"/repos/{REPO}/issues/33/sub_issues/priority"
        self.host.refuse(path)
        self.epc("plan", "move", "12", "--epic", "33", ok=False)
        self.host.refuse(path, None)
        self.epc("plan", "move", "12", "--epic", "33")
        self.assertEqual(self.subs(), [11, 13, 12])
        self.assertIn("- Base: #11\n", self.entry(12)["body"])

    def test_epc_plan_move_within_its_own_epic_keeps_its_base_and_refuses_a_place_ahead_of_its_base(
        self,
    ) -> None:
        body = self.entry(12)["body"]
        self.epc("plan", "move", "12", "--epic", "33")
        self.assertEqual(self.subs(), [11, 13, 12])
        self.assertEqual(self.entry(12)["body"], body)
        writes = len(self.host.writes)
        self.refused(
            "move",
            "12",
            "--epic",
            "33",
            "--before",
            "11",
            said=f"--before {REPO}#11 places {REPO}#12 ahead of its Base {REPO}#11 among {REPO}#33's "
            f"sub-issues; name a sub-issue after {REPO}#11, or drop --before",
        )
        self.assertEqual(self.host.writes[writes:], [])

    def test_epc_plan_move_12_backlog_drops_its_sub_issue_and_epic_line_and_sets_backlog(
        self,
    ) -> None:
        run = self.epc("plan", "move", "12", "--backlog")
        self.assertEqual(self.subs(), [11, 13])
        self.assertEqual(self.entry(12)["body"], f"- Base: `main`\n\n{TASKS.format(n=12)}")
        self.assertEqual(self.host.status_name(REPO, 12), "Backlog")
        self.assertTrue(run.stdout.endswith(f"{REPO}#12 moved to the backlog\n"), run.stdout)

    def test_epc_plan_move_and_epc_plan_cancel_refuse_an_open_pr_and_a_feature_another_open_features_base_names_each_naming_the_item(
        self,
    ) -> None:
        self.host.pull(REPO, 40, "alice", head="feat/y", draft=True, title="feat: y")
        cases = (
            (
                ("move", "13", "--backlog"),
                f"{REPO}#40, the PR of feat/y, is open; run `gh api -X PATCH repos/{REPO}/pulls/40 -f state=closed` first",
            ),
            (
                ("cancel", "13", "--reason", "x"),
                f"{REPO}#40, the PR of feat/y, is open; run `gh api -X PATCH repos/{REPO}/pulls/40 -f state=closed` first",
            ),
            (
                ("move", "11", "--backlog"),
                f"the Base line of {REPO}#12 names {REPO}#11; unstack the feature first, "
                "so that its Base is main: run `epc plan move 12 --backlog`",
            ),
            (
                ("cancel", "11", "--reason", "x"),
                f"the Base line of {REPO}#12 names {REPO}#11; unstack the feature "
                "first, so that its Base is main: run `epc issue edit 12 --old <file> --new <file>`, "
                "or run `epc plan move 12 --backlog`, or run `epc plan cancel 12 --reason <text>`",
            ),
        )
        for args, said in cases:
            with self.subTest(args=args):
                self.refused(*args, said=said)
        self.assertEqual(self.epic_writes(), [])

    def test_epc_plan_move_refuses_a_feature_another_open_features_base_names_by_its_branch(
        self,
    ) -> None:
        self.host.edit(REPO, 13, body=f"- Epic: #33\n- Base: `feat/x`\n\n{TASKS.format(n=13)}")
        self.refused(
            "move",
            "12",
            "--backlog",
            said=f"the Base line of {REPO}#13 names {REPO}#12; unstack the feature first, "
            "so that its Base is main: run `epc plan move 13 --backlog`",
        )

    def test_epc_plan_move_of_a_feature_within_its_epic_to_a_place_ahead_of_the_feature_whose_base_names_it_reorders_the_epic(
        self,
    ) -> None:
        self.epc("plan", "move", "13", "--epic", "33", "--before", "11")
        body = self.entry(11)["body"]
        run = self.epc("plan", "move", "11", "--epic", "33", "--before", "13")
        self.assertEqual(self.subs(), [11, 13, 12])
        self.assertEqual(self.entry(11)["body"], body)
        self.assertTrue(run.stdout.endswith(f"{REPO}#11 moved to {REPO}#33\n"), run.stdout)

    def test_epc_plan_move_of_a_feature_within_its_epic_to_a_place_after_the_feature_whose_base_names_it_refuses_naming_the_move_that_keeps_the_order(
        self,
    ) -> None:
        keep = "; run `epc plan move 11 --epic 33 --before 12`"
        for args, placing in ((("--before", "13"), f"--before {REPO}#13"), ((), "a move to last")):
            with self.subTest(args=args):
                self.refused(
                    "move",
                    "11",
                    "--epic",
                    "33",
                    *args,
                    said=f"{placing} places {REPO}#11 after {REPO}#12, whose Base line names {REPO}#11, among "
                    f"{REPO}#33's sub-issues{keep}",
                )
        self.assertEqual(self.subs(), [11, 12, 13])
        self.assertEqual(self.epic_writes(), [])

    def test_epc_plan_move_of_a_feature_to_another_epic_refuses_naming_the_move_that_unstacks_the_feature_whose_base_names_it(
        self,
    ) -> None:
        self.refused(
            "move",
            "11",
            "--epic",
            "34",
            said=f"the Base line of {REPO}#12 names {REPO}#11; unstack the feature first, so that its Base is main: "
            "run `epc plan move 12 --epic 34`",
        )
        self.assertEqual(self.epic_writes(), [])
        self.epc("plan", "move", "12", "--epic", "34")
        self.assertEqual(
            self.entry(12)["body"], f"- Epic: #34\n- Base: `main`\n\n{TASKS.format(n=12)}"
        )
        self.epc("plan", "move", "11", "--epic", "34")
        self.assertEqual((self.subs(), self.subs(34)), ([13], [14, 12, 11]))

    def test_epc_plan_move_of_a_feature_into_the_epic_of_the_feature_whose_base_names_it_refuses_an_order_after_it_naming_the_move_that_keeps_it_ahead(
        self,
    ) -> None:
        body = f"- Epic: #33\n- Base: `feat/b`\n\n{TASKS.format(n=13)}"
        self.host.edit(REPO, 13, body=body)
        self.refused(
            "move",
            "20",
            "--epic",
            "33",
            said=f"a move to last places {REPO}#20 after {REPO}#13, whose Base line names {REPO}#20, among "
            f"{REPO}#33's sub-issues; run `epc plan move 20 --epic 33 --before 13`",
        )
        self.assertEqual(self.epic_writes(), [])
        self.epc("plan", "move", "20", "--epic", "33", "--before", "13")
        self.assertEqual(self.subs(), [11, 12, 20, 13])
        self.assertEqual(self.entry(13)["body"], body)

    def test_epc_plan_move_and_epc_plan_cancel_of_a_feature_two_features_base_lines_name_list_each_in_sub_issue_order(
        self,
    ) -> None:
        self.host.edit(REPO, 13, body=f"- Epic: #33\n- Base: `feat/w`\n\n{TASKS.format(n=13)}")
        self.refused(
            "move",
            "11",
            "--epic",
            "33",
            said=f"a move to last places {REPO}#11 after {REPO}#12, {REPO}#13, whose Base lines name {REPO}#11, "
            f"among {REPO}#33's sub-issues; run `epc plan move 11 --epic 33 --before 12`",
        )
        self.host.sub_issues(REPO, 33, (REPO, 13), (REPO, 11), (REPO, 12))
        self.refused(
            "move",
            "11",
            "--epic",
            "33",
            "--before",
            "12",
            said=f"--before {REPO}#12 places {REPO}#11 after {REPO}#13, whose Base line names {REPO}#11, among "
            f"{REPO}#33's sub-issues; run `epc plan move 11 --epic 33 --before 13`",
        )
        self.host.sub_issues(REPO, 33, (REPO, 11), (REPO, 12), (REPO, 13))
        self.refused(
            "cancel",
            "11",
            "--reason",
            "x",
            said=f"the Base lines of {REPO}#12, {REPO}#13 name {REPO}#11; unstack each feature first, so that their Bases "
            "are main: run `epc issue edit 12 --old <file> --new <file>`, then "
            "`epc issue edit 13 --old <file> --new <file>`, or run `epc plan move 12 --backlog`, then "
            "`epc plan move 13 --backlog`, or run `epc plan cancel 12 --reason <text>`, then "
            "`epc plan cancel 13 --reason <text>`",
        )
        self.assertEqual(self.epic_writes(), [])

    def test_epc_plan_move_of_a_feature_with_an_open_pr_within_its_epic_reorders_the_epic(
        self,
    ) -> None:
        self.host.pull(REPO, 40, "alice", head="feat/y", draft=True, title="feat: y")
        self.host.set_status(REPO, 13, "In review")
        body = self.entry(13)["body"]
        run = self.epc("plan", "move", "13", "--epic", "33", "--before", "11")
        self.assertEqual(self.subs(), [13, 11, 12])
        self.assertEqual(self.entry(13)["body"], body)
        self.assertEqual(self.host.status_name(REPO, 13), "In review")
        self.assertTrue(run.stdout.endswith(f"{REPO}#13 moved to {REPO}#33\n"), run.stdout)

    def test_epc_plan_move_of_a_feature_with_an_open_pr_whose_base_changes_or_to_the_backlog_refuses_naming_the_pr(
        self,
    ) -> None:
        self.host.pull(REPO, 40, "alice", head="feat/x", draft=True, title="feat: x")
        for args in (("--epic", "34"), ("--backlog",)):
            with self.subTest(args=args):
                self.refused(
                    "move",
                    "12",
                    *args,
                    said=f"{REPO}#40, the PR of feat/x, is open; run `gh api -X PATCH repos/{REPO}/pulls/40 -f state=closed` first",
                )
        self.assertEqual((self.subs(), self.subs(34)), ([11, 12, 13], [14]))
        self.assertEqual(self.epic_writes(), [])

    def test_epc_plan_move_within_its_epic_of_a_feature_whose_dependent_sits_in_another_epic_or_the_backlog_reorders_the_epic_both_bodies_unchanged(
        self,
    ) -> None:
        for dependent, lines, args, subs in (
            (14, "- Epic: #34\n- Base: #13", ("--before", "11"), [13, 11, 12]),
            (20, "- Base: `feat/y`", (), [11, 12, 13]),
        ):
            with self.subTest(dependent=dependent):
                held = self.entry(dependent)["body"]
                self.host.edit(REPO, dependent, body=f"{lines}\n\n{TASKS.format(n=dependent)}")
                bodies = {number: self.entry(number)["body"] for number in (13, dependent)}
                self.epc("plan", "move", "13", "--epic", "33", *args)
                self.assertEqual(self.subs(), subs)
                self.assertEqual({number: self.entry(number)["body"] for number in bodies}, bodies)
                self.host.edit(REPO, dependent, body=held)

    def test_epc_plan_move_placing_a_feature_after_a_dependent_that_sits_ahead_of_the_features_own_base_refuses_naming_the_dependents_move_to_last_and_that_move_succeeds(
        self,
    ) -> None:
        self.host.edit(REPO, 13, body=f"- Epic: #33\n- Base: #12\n\n{TASKS.format(n=13)}")
        self.host.sub_issues(REPO, 33, (REPO, 13), (REPO, 11), (REPO, 12))
        self.refused(
            "move",
            "12",
            "--epic",
            "33",
            said=f"a move to last places {REPO}#12 after {REPO}#13, whose Base line names {REPO}#12, among "
            f"{REPO}#33's sub-issues, {REPO}#13 ahead of {REPO}#12's Base {REPO}#11; run "
            "`epc plan move 13 --epic 33`",
        )
        self.assertEqual(self.epic_writes(), [])
        self.epc("plan", "move", "13", "--epic", "33")
        self.assertEqual(self.subs(), [11, 12, 13])

    def test_epc_plan_move_20_epic_33_rerun_after_its_sub_issue_write_failed_adds_the_sub_issue_and_status_and_keeps_the_base_it_wrote(
        self,
    ) -> None:
        path = f"/repos/{REPO}/issues/33/sub_issues"
        self.host.refuse(path)
        run = self.epc("plan", "move", "20", "--epic", "33", ok=False)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(f"epc plan move: {REPO}#20: its sub-issue failed: 500 ", run.stderr)
        self.assertTrue(
            run.stderr.endswith("; run `epc plan move 20 --epic 33` again\n"), run.stderr
        )
        self.assertEqual(self.entry(20)["body"], f"- Base: `main`\n\n{TASKS.format(n=20)}")
        self.assertEqual(
            (self.subs(), self.host.status_name(REPO, 20)),
            ([11, 12, 13], "Todo"),
        )
        self.host.refuse(path, None)
        self.epc("plan", "move", "20", "--epic", "33")
        self.assertEqual(
            (self.subs(), self.host.status_name(REPO, 20)),
            ([11, 12, 13, 20], "Todo"),
        )
        self.assertEqual(
            self.entry(20)["body"], f"- Epic: #33\n- Base: `main`\n\n{TASKS.format(n=20)}"
        )

    def test_epc_plan_move_of_a_started_feature_to_another_epic_sets_todo_where_its_base_changes_and_keeps_its_status_where_it_stays(
        self,
    ) -> None:
        for number in (12, 13):
            self.host.set_status(REPO, number, "In progress")
        self.epc("plan", "move", "12", "--epic", "34")
        self.assertEqual((self.subs(34), self.host.status_name(REPO, 12)), ([14, 12], "Todo"))
        path = f"/repos/{REPO}/issues/34/sub_issues"
        self.host.refuse(path)
        run = self.epc("plan", "move", "13", "--epic", "34", ok=False)
        self.assertIn(f"epc plan move: {REPO}#13: its sub-issue failed: 500 ", run.stderr)
        self.assertEqual(
            self.entry(13)["body"], f"- Epic: #33\n- Base: `main`\n\n{TASKS.format(n=13)}"
        )
        self.assertEqual((self.subs(), self.subs(34)), ([11, 13], [14, 12]))
        self.host.refuse(path, None)
        self.epc("plan", "move", "13", "--epic", "34")
        self.assertEqual((self.subs(), self.subs(34)), ([11], [14, 12, 13]))
        self.assertEqual(self.host.status_name(REPO, 13), "In progress")

    def test_a_move_between_epics_rerun_after_its_priority_write_failed_sets_todo(self) -> None:
        self.host.set_status(REPO, 12, "In progress")
        path = f"/repos/{REPO}/issues/34/sub_issues/priority"
        args = ("plan", "move", "12", "--epic", "34", "--before", "14")
        self.host.refuse(path)
        self.epc(*args, ok=False)
        self.host.refuse(path, None)
        self.epc(*args)
        self.assertEqual(
            (self.subs(34), self.host.status_name(REPO, 12)),
            ([12, 14], "Todo"),
        )

    def test_a_move_between_epics_with_any_one_write_failed_ends_after_its_rerun_as_an_unbroken_one(
        self,
    ) -> None:
        args = ("plan", "move", "--epic", "34", "--before", "14")

        def state(number: int) -> tuple[object, ...]:
            return (
                self.subs(),
                self.subs(34),
                self.entry(number)["body"],
                self.host.status_name(REPO, number),
                self.entry(33)["body"],
                self.entry(34)["body"],
            )

        # 12's Base #11 changes; 13's stays
        for number, status in ((12, "In progress"), (13, "Backlog")):
            command = (*args[:2], str(number), *args[2:])
            self.setUp()
            self.host.set_status(REPO, number, status)
            writes = len(self.host.writes)
            self.epc(*command)
            paths = [path for path, _ in self.host.writes[writes:]]
            unbroken = state(number)
            self.assertIn(f"/repos/{REPO}/issues/34/sub_issues", paths)
            for nth, path in enumerate(paths, 1):
                with self.subTest(number=number, nth=nth, path=path):
                    self.setUp()
                    self.host.set_status(REPO, number, status)
                    self.host.fail_write(nth)
                    self.epc(*command, ok=None)
                    if path == f"/repos/{REPO}/issues/34/sub_issues":
                        self.assertIn("- Epic: #33\n", self.entry(number)["body"])
                        self.assertEqual(self.subs(), [11, 12, 13])
                    self.epc(*command)
                    self.assertEqual(state(number), unbroken)

    def test_epc_plan_move_names_a_status_left_unwritten_and_its_rerun_exiting_0(self) -> None:
        self.host.set_status(REPO, 20, "Backlog", refused=True)
        run = self.epc("plan", "move", "20", "--epic", "33")
        self.assertIn(f"{REPO}#20: cannot set its status to Todo: 422 ", run.stdout)
        self.assertIn("; run `epc plan move 20 --epic 33` again\n", run.stdout)
        self.assertEqual(self.subs(), [11, 12, 13, 20])

    def test_epc_plan_move_refuses_an_empty_epic_or_before_in_one_line(self) -> None:
        for args, flag in (
            (("--epic", ""), "--epic"),
            (("--epic", "", "--before", "13"), "--epic"),
            (("--epic", "33", "--before", ""), "--before"),
        ):
            with self.subTest(args=args):
                run = self.epc("plan", "move", "20", *args, ok=False)
                self.assertEqual((run.returncode, len(run.stderr.splitlines())), (1, 1), run.stderr)
                self.assertIn(f"{flag} is empty", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_plan_move_refuses_before_with_backlog_a_before_outside_the_epic_and_a_closed_issue(
        self,
    ) -> None:
        self.host.edit(REPO, 13, state="closed")
        for args, said in (
            (
                ("20", "--backlog", "--before", "13"),
                "--before places features among an epic's "
                "sub-issues; drop --before, or name the epic in place "
                "of --backlog",
            ),
            (
                ("20", "--epic", "33", "--before", "14"),
                f"--before {REPO}#14 is not another sub-issue "
                f"of {REPO}#33; name one of {REPO}#11, {REPO}#12, "
                "or drop --before",
            ),
            (
                ("13", "--backlog"),
                f"{REPO}#13 is closed; a move takes an open feature issue: "
                f"run `gh api -X PATCH repos/{REPO}/issues/13 -f state=open`",
            ),
        ):
            with self.subTest(args=args):
                self.refused("move", *args, said=said)
        self.assertEqual(self.epic_writes(), [])

    def test_epc_plan_move_of_a_feature_another_bot_owns_prints_the_owner_refusal_alone(
        self,
    ) -> None:
        owned = f"- Base: `feat/elsewhere`\n- Owner: `other[bot]`\n\n{TASKS.format(n=20)}"
        self.host.edit(REPO, 20, body=owned)
        self.host.app(installed=True)
        run = self.epc("plan", "move", "20", "--epic", "33", ok=False, env=self.host.app_env())
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc plan move: feat/b is owned by other[bot]; leave "
                "the branch, or if the user asks, run `epc feature take feat/b`\n",
            ),
        )
        self.assertEqual(self.entry(20)["body"], owned)

    def test_epc_plan_move_of_the_orchestrators_own_feature_keeps_its_owner_line_into_an_epic_and_drops_it_in_the_backlog(
        self,
    ) -> None:
        self.host.app(installed=True)
        own = "agents[bot]/22222222"
        orchestrator(self.ws, "22222222")
        tasks = TASKS.format(n=20)
        self.host.edit(REPO, 20, body=f"- Base: `main`\n- Owner: `{own}`\n\n{tasks}")
        for args, subs, text in (
            (
                ("--epic", "33"),
                [11, 12, 13, 20],
                f"- Epic: #33\n- Base: `main`\n- Owner: `{own}`\n\n{tasks}",
            ),
            (("--backlog",), [11, 12, 13], f"- Base: `main`\n\n{tasks}"),
        ):
            with self.subTest(args=args):
                self.epc("plan", "move", "20", *args, env=self.host.app_env())
                self.assertEqual(self.subs(), subs)
                self.assertEqual(self.entry(20)["body"], text)

    def test_epc_plan_move_of_another_orchestrators_feature_reorders_its_epic_and_refuses_another_epic(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws, "22222222")
        owned = f"- Base: #11\n- Owner: `{NAME}`\n\n{TASKS.format(n=12)}"
        self.host.edit(REPO, 12, body=owned)
        self.host.set_status(REPO, 12, "Backlog")
        env = self.host.app_env()
        with self.subTest("another epic"):
            run = self.epc("plan", "move", "12", "--epic", "34", ok=False, env=env)
            self.assertEqual(run.returncode, 1)
            self.assertIn(f"owned by {NAME};", run.stderr)
            self.assertEqual(self.epic_writes(), [])
        with self.subTest("another place in its epic"):
            self.epc("plan", "move", "12", "--epic", "33", env=env)
            self.assertEqual(self.subs(), [11, 13, 12])
            self.assertEqual(self.epic_writes(), [f"/repos/{REPO}/issues/33/sub_issues/priority"])

    def test_epc_plan_move_into_a_closed_epic_is_refused_naming_its_reopening_and_writes_nothing(
        self,
    ) -> None:
        self.host.edit(REPO, 34, state="closed")
        run = self.epc("plan", "move", "12", "--epic", "34", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"`gh api -X PATCH repos/{REPO}/issues/34 -f state=open`", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_plan_move_and_epc_plan_cancel_refuse_an_issue_core_did_not_write_naming_its_author(
        self,
    ) -> None:
        self.host.issue(REPO, 21, "mallory", title="`feat/m`: mine", body="- Base: `main`")
        for args in (("move", "21", "--epic", "33"), ("cancel", "21", "--reason", "x")):
            with self.subTest(args=args):
                run = self.epc("plan", *args, ok=False)
                self.assertEqual(run.returncode, 1)
                self.assertIn("mallory", run.stderr)
        self.assertEqual(self.host.writes, [])


class PlanCancelTest(InProcessCase):
    def setUp(self) -> None:
        super().setUp()
        self.hosted()

    def test_epc_plan_cancel_of_a_transferred_issue_names_its_new_place_and_writes_nothing(
        self,
    ) -> None:
        # The new repo's number 13 is another open feature of the old one.
        self.host.issue("owner/new", 13, "alice", title="`feat/moved`: feature 30")
        self.host.deny(
            f"/repos/{REPO}/issues/30",
            301,
            "Moved Permanently",
            headers={"Location": "/repos/owner/new/issues/13"},
        )
        run = self.epc("plan", "cancel", "30", "--reason", "x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("owner/new#13", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_plan_cancel_of_a_bare_number_in_a_workspace_of_two_repos_names_the_full_form(
        self,
    ) -> None:
        repos = {
            name: {"remotes": {"origin": f"https://github.com/owner/{name}.git"}}
            for name in ("repo", "lib")
        }
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": repos}))
        run = self.epc("plan", "cancel", "13", "--reason", "x", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("<owner>/<repo>#<n>", run.stderr)
        self.assertEqual(self.epic_writes(), [])

    def test_epc_plan_cancel_of_a_bare_number_in_a_workspace_without_repos_says_that_it_has_none(
        self,
    ) -> None:
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": {}}))
        self.refused(
            "cancel",
            "13",
            "--reason",
            "x",
            said="the workspace has no repos; name the issue or PR as <owner>/<repo>#<n>",
        )

    def test_epc_plan_cancel_of_another_orchestrators_backlog_feature_refuses_writing_nothing(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws, "22222222")
        owned = f"- Base: `main`\n- Owner: `{NAME}`\n\n{TASKS.format(n=20)}"
        self.host.edit(REPO, 20, body=owned)
        # The refusal comes ahead of the one that has the caller close the PR.
        self.host.pull(REPO, 40, "alice", head="feat/b", draft=True)
        run = self.epc("plan", "cancel", "20", "--reason", "x", ok=False, env=self.host.app_env())
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"owned by {NAME};", run.stderr)
        self.assertEqual(self.epic_writes(), [])
        self.assertEqual((self.entry(20)["state"], self.entry(20)["body"]), ("open", owned))

    def test_epc_plan_cancel_comments_the_reason_and_closes_the_issue_in_its_epic_as_not_planned(
        self,
    ) -> None:
        body = self.entry(13)["body"]
        run = self.epc("plan", "cancel", "13", "--reason", "x")
        self.assertEqual(self.subs(), [11, 12, 13])
        self.assertEqual(self.entry(13)["body"], body)
        self.assertEqual(
            [comment["body"] for comment in self.host.answers[f"/repos/{REPO}/issues/13/comments"]],
            ["x"],
        )
        self.assertEqual(
            (self.entry(13)["state"], self.entry(13)["state_reason"]), ("closed", "not_planned")
        )
        self.assertEqual(self.host.status_name(REPO, 13), "Not planned")
        self.assertTrue(
            run.stdout.endswith(f"{REPO}#13: commented x\n{REPO}#13 closed as not planned\n"),
            run.stdout,
        )

    def test_epc_plan_cancel_rerun_on_an_open_issue_redoes_the_rest_and_closes_it(self) -> None:
        comments = f"/repos/{REPO}/issues/13/comments"
        self.host.refuse(comments)
        run = self.epc("plan", "cancel", "13", "--reason", "x", ok=False)
        self.assertRegex(
            run.stderr,
            r"^epc plan cancel: owner/repo#13: cannot post the reason as a comment: 500 .*; run `epc plan "
            r"cancel 13 --reason x` again\n$",
        )
        self.assertEqual((self.entry(13)["state"], self.subs()), ("open", [11, 12, 13]))
        self.host.refuse(comments, None)
        self.epc("plan", "cancel", "13", "--reason", "x")
        self.assertEqual(self.entry(13)["state"], "closed")
        self.assertEqual([comment["body"] for comment in self.host.answers[comments]], ["x"])
        run = self.epc("plan", "cancel", "13", "--reason", "x")
        self.assertEqual(run.stdout, f"{REPO}#13 is already closed\n")
        self.assertEqual([comment["body"] for comment in self.host.answers[comments]], ["x"])

    def test_epc_plan_cancel_comments_its_reason_where_only_an_author_outside_the_core_trust_level_wrote_it(
        self,
    ) -> None:
        self.host.permission(REPO, "mallory", "read")
        self.host.comment(REPO, 13, "mallory", "x", "2026-01-01T00:00:00Z")
        run = self.epc("plan", "cancel", "13", "--reason", "x")
        self.assertIn(f"{REPO}#13: commented x\n", run.stdout)
        self.assertEqual(
            [
                (comment["user"]["login"], comment["body"])
                for comment in self.host.answers[f"/repos/{REPO}/issues/13/comments"]
            ],
            [("mallory", "x"), ("alice", "x")],
        )

    def test_epc_plan_cancel_refuses_a_feature_whose_pr_merged_naming_the_command_that_closes_the_issue(
        self,
    ) -> None:
        self.host.pull(
            REPO, 40, "alice", head="feat/y", merged=True, title="feat: y", body="- Closes #13\n"
        )
        self.refused(
            "cancel",
            "13",
            "--reason",
            "x",
            said=f"{REPO}#40, the PR of feat/y, is merged; run `gh api -X PATCH repos/{REPO}/issues/13 -f state=closed`",
        )
        self.assertEqual((self.entry(13)["state"], self.subs()), ("open", [11, 12, 13]))
        self.assertEqual(self.host.answers[f"/repos/{REPO}/issues/13/comments"], [])
        run = self.epc("sync", ok=False)
        self.assertIn(
            f"{REPO}#13 is open and its PR merged; run `gh api -X PATCH repos/{REPO}/issues/13 -f state=closed`\n",
            run.stdout,
        )
        self.assertEqual(self.entry(13)["state"], "open")

    def test_epc_plan_cancel_of_a_feature_whose_pr_merged_holding_open_items_names_epc_issue_needs_done_then_its_close(
        self,
    ) -> None:
        self.feature(
            13,
            "feat/y",
            f"- Epic: #33\n\n## Needs attention\n\n- [ ] **check.** Try it.\n\n"
            f"{TASKS.format(n=13)}",
            "01 Kit",
        )
        self.host.pull(
            REPO, 40, "alice", head="feat/y", merged=True, title="feat: y", body="- Closes #13\n"
        )
        self.refused(
            "cancel",
            "13",
            "--reason",
            "x",
            said=f"{REPO}#40, the PR of feat/y, is merged; run "
            f"`epc issue needs 13 --done <name>`, then `gh api -X PATCH repos/{REPO}/issues/13 -f state=closed`",
        )
        self.assertEqual(self.entry(13)["state"], "open")

    def test_epc_plan_cancel_takes_a_feature_whose_merged_pr_belongs_to_another_issue(self) -> None:
        self.host.pull(
            REPO, 40, "alice", head="feat/y", merged=True, title="feat: y", body="- Closes #99\n"
        )
        self.host.pulls[REPO][40]["closed_at"] = "2025-12-31T00:00:00Z"
        self.epc("plan", "cancel", "13", "--reason", "x")
        self.assertEqual(self.entry(13)["state"], "closed")

    def test_epc_plan_cancel_refuses_an_empty_reason(self) -> None:
        self.spawned = True
        for reason in ("", "  ", "two\nlines"):
            with self.subTest(reason=reason):
                self.refused(
                    "cancel",
                    "13",
                    "--reason",
                    reason,
                    said=f"--reason takes one line, why the feature ends, not {reason!r}",
                )
        self.assertEqual(self.epic_writes(), [])


class PlanLocalTest(PlanMoveCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.epc("feature", "start", "feat/y")
        self.checkout = self.ws / "feat/y" / "repo"

    def test_epc_plan_move_of_a_started_feature_with_a_local_worktree_within_its_epic_keeps_its_status_in_progress(
        self,
    ) -> None:
        self.epc("task", "start", "repo#13.1")
        self.assertEqual(self.host.status_name(REPO, 13), "In progress")
        self.epc("plan", "move", "13", "--epic", "33", "--before", "11")
        self.assertEqual(self.subs(), [13, 11, 12])
        self.assertEqual(self.host.status_name(REPO, 13), "In progress")
        self.assertTrue(self.checkout.exists())

    def test_epc_plan_move_to_another_epic_of_a_feature_with_a_worktree_and_an_open_pr_on_the_default_branch_keeps_both_and_its_status(
        self,
    ) -> None:
        self.host.pull(REPO, 40, "alice", head="feat/y", draft=True, title="feat: y")
        self.host.set_status(REPO, 13, "In review")
        self.epc("plan", "move", "13", "--epic", "34")
        self.assertEqual((self.subs(), self.subs(34)), ([11, 12], [14, 13]))
        self.assertEqual(self.host.status_name(REPO, 13), "In review")
        self.assertIn("- Epic: #34\n- Base: `main`\n", self.entry(13)["body"])
        self.assertTrue((self.checkout / ".git").exists())

    def test_epc_feature_start_refuses_a_section_that_waits_for_the_epic_naming_its_file(
        self,
    ) -> None:
        path = self.ws / "s.md"
        path.write_text("The x.\n\n- **Waits for**: #34\n")
        writes = len(self.host.writes)
        args = ("--title", "A parser", "--epic", "34", "--file", str(path))
        run = self.epc("feature", "start", "feat/new", *args, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"--file {path} has the Waits for entry '#34'", run.stderr)
        self.assertEqual(self.host.writes[writes:], [])

    def test_epc_feature_start_with_a_full_epic_leaves_no_issue_and_no_worktree(self) -> None:
        self.fill(34)
        writes = len(self.host.writes)
        run = self.epc(
            "feature", "start", "feat/new", "--title", "A parser", "--epic", "34", ok=False
        )
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"{REPO}#34 has room for 0 more features", run.stderr)
        self.assertEqual(self.host.writes[writes:], [])
        self.assertFalse((self.ws / "feat/new").exists())

    def test_epc_plan_move_of_a_feature_with_a_local_worktree_and_a_dependent_refuses_the_dependent_first(
        self,
    ) -> None:
        self.host.edit(REPO, 12, body=f"- Epic: #33\n- Base: `feat/y`\n\n{TASKS.format(n=12)}")
        for args in (("--backlog",), ("--epic", "34")):
            with self.subTest(args=args):
                where = " ".join(args)
                self.refused(
                    "move",
                    "13",
                    *args,
                    said=f"the Base line of {REPO}#12 names {REPO}#13; unstack the feature first, so that its Base "
                    f"is main: run `epc plan move 12 {where}`",
                )
        self.assertEqual(self.subs(), [11, 12, 13])

    def test_epc_plan_move_of_a_feature_with_a_merge_under_way_names_epc_feature_merge_abort(
        self,
    ) -> None:
        self.commit(self.checkout, "feat: y")
        source = self.ws / ".remotes" / "repo-source"
        self.commit(source, "fix: main")
        git("push", "-q", str(self.ws / ".remotes" / "repo.git"), "main", cwd=source)
        self.assertEqual(self.epc("feature", "merge", "feat/y", ok=False).returncode, 1)
        merge = self.ws / ".tasks" / "feat/y" / "merge" / "repo"
        self.refused(
            "move",
            "13",
            "--backlog",
            said=f"{merge}, {self.checkout} have feat/y or its tasks; first run "
            "`epc feature merge --abort feat/y`, then `epc worktree remove feat/y`",
        )
        self.epc("feature", "merge", "--abort", "feat/y")
        self.refused(
            "move",
            "13",
            "--backlog",
            said=f"{self.checkout} has feat/y or its tasks; first run `epc worktree remove feat/y`",
        )
        self.assertEqual(self.subs(), [11, 12, 13])

    def test_epc_plan_move_refuses_a_task_worktree_naming_epc_worktree_remove_of_each_task_before_its_feature(
        self,
    ) -> None:
        self.epc("task", "start", "repo#13.1")
        task = self.ws / ".tasks" / "feat/y" / "repo-13.1" / "repo"
        self.refused(
            "move",
            "13",
            "--backlog",
            said=f"{task}, {self.checkout} have feat/y or its tasks; first run "
            "`epc worktree remove repo#13.1`, then `epc worktree remove feat/y`",
        )

    def test_epc_plan_cancel_of_a_feature_whose_pr_closed_unmerged_removes_its_worktree_and_branch_and_closes_the_issue(
        self,
    ) -> None:
        head = self.commit(self.checkout, "feat: y")
        self.host.pull(REPO, 40, "alice", head="feat/y", state="closed", title="feat: y", sha=head)
        run = self.epc("plan", "cancel", "13", "--reason", "x")
        self.assertFalse((self.ws / "feat/y").exists())
        self.assertEqual(
            git("branch", "--format=%(refname:short)", cwd=self.ws / "main" / "repo"), "main"
        )
        self.assertIn(f"epc: dropping feat/y of repo at {head}\n", run.stdout)
        self.assertEqual(self.entry(13)["state"], "closed")

    def test_epc_plan_cancel_refuses_a_feature_worktree_holding_uncommitted_changes_closing_nothing(
        self,
    ) -> None:
        (self.checkout / "draft.txt").write_text("draft\n")
        run = self.epc("plan", "cancel", "13", "--reason", "x", ok=False)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(f"{self.checkout} has uncommitted changes", run.stderr)
        self.assertEqual((self.entry(13)["state"], self.subs()), ("open", [11, 12, 13]))
        self.assertTrue((self.checkout / "draft.txt").exists())

    def started_without_folder(self, task: str) -> str:
        """A commit of task on its branch, its worktree removed; returns the commit."""
        self.epc("task", "start", task)
        folder = self.ws / ".tasks" / "feat/y" / task.replace("#", "-") / "repo"
        head = self.commit(folder, "wip", name=f"{task}.txt")
        git("worktree", "remove", str(folder), cwd=self.ws / "main" / "repo")
        return head

    def teardown(self, command: str) -> None:
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["checkout"] = {"teardown": command}
        (self.ws / "epicycle.json").write_text(json.dumps(data))

    def test_epc_plan_cancel_of_a_feature_with_tasks_removes_their_folders_and_branches(
        self,
    ) -> None:
        self.host.edit(
            REPO, 13, body="## Tasks\n\n- [ ] `#13.1` One: Planned\n- [ ] `#13.2` Two: Planned\n"
        )
        self.started_without_folder("repo#13.2")
        self.epc("task", "start", "repo#13.1")
        self.commit(self.ws / ".tasks" / "feat/y" / "repo-13.1" / "repo", "wip")
        self.epc("plan", "cancel", "13", "--reason", "x")
        self.assertFalse((self.ws / ".tasks" / "feat/y" / "repo-13.1").exists())
        self.assertFalse((self.ws / "feat/y").exists())
        self.assertEqual(
            git("branch", "--format=%(refname:short)", cwd=self.ws / "main" / "repo"), "main"
        )
        self.assertEqual(self.entry(13)["state"], "closed")

    def running(self, *args: str) -> tuple[subprocess.Popen[bytes], Path]:
        """(the command, started, its stderr file)."""
        said = self.ws / f"{args[1]}.err"
        with open(said, "w") as stderr:
            process = subprocess.Popen(
                [sys.executable, "-B", str(ROOT / "bin" / "epc"), *args],
                cwd=self.ws,
                env=epc_env({**ENV, **self.host.env()}),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
            )
        self.addCleanup(process.wait)
        return process, said

    def until(self, predicate: Callable[[], object]) -> None:
        deadline = time.monotonic() + 60
        while not predicate():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def held_cancel(
        self,
    ) -> tuple[subprocess.Popen[bytes], Path, Path, subprocess.Popen[bytes], Path]:
        """A cancel of #13 that waits for the continue of the feature's merge, held in its check:
        (the cancel, its stderr file, the file that releases the check,
        the continue, its stderr file)."""
        self.commit(self.checkout, "feat: y")
        source = self.ws / ".remotes" / "repo-source"
        self.commit(source, "fix: main")
        git("push", "-q", str(self.ws / ".remotes" / "repo.git"), "main", cwd=source)
        self.epc("feature", "merge", "feat/y", ok=False)
        merge = self.ws / ".tasks" / "feat/y" / "merge" / "repo"
        git("checkout", "-q", "--ours", ".", cwd=merge)
        git("add", "-A", cwd=merge)
        git("commit", "-q", "--no-edit", cwd=merge)
        started, release = self.ws / "started", self.ws / "release"
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["check"] = (
            f"touch {started}; while [ ! -e {release} ]; do [ -d {self.ws} ] || exit 1; "
            "sleep 0.02; done"
        )
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        proceed, proceed_said = self.running("feature", "merge", "--continue", "feat/y")
        self.addCleanup(release.touch)
        self.until(lambda: started.exists() or proceed.poll() is not None)
        cancel, said = self.running("plan", "cancel", "13", "--reason", "x")
        self.until(lambda: "waiting for" in said.read_text() or cancel.poll() is not None)
        self.assertIsNone(cancel.poll(), said.read_text())
        self.assertTrue(merge.is_dir())
        return cancel, said, release, proceed, proceed_said

    def test_epc_plan_cancel_waits_for_the_continue_of_the_features_merge(self) -> None:
        cancel, said, release, proceed, proceed_said = self.held_cancel()
        release.touch()
        self.assertEqual(proceed.wait(timeout=60), 0, proceed_said.read_text())
        self.assertEqual(cancel.wait(timeout=60), 0, said.read_text())
        self.assertFalse((self.ws / "feat/y").exists())
        self.assertEqual(self.entry(13)["state"], "closed")

    def test_epc_plan_cancel_refuses_a_pr_opened_while_it_waits_for_the_merge(self) -> None:
        cancel, said, release, proceed, proceed_said = self.held_cancel()
        self.host.pull(REPO, 40, "alice", head="feat/y", draft=True, title="feat: y")
        release.touch()
        self.assertEqual(proceed.wait(timeout=60), 0, proceed_said.read_text())
        self.assertEqual(cancel.wait(timeout=60), 1, said.read_text())
        self.assertIn(f"repos/{REPO}/pulls/40 -f state=closed", said.read_text())
        self.assertEqual(self.entry(13)["state"], "open")
        self.assertTrue((self.checkout / ".git").exists())

    def test_a_stopped_cancel_leaves_the_feature_owned_in_its_epic_and_its_rerun_completes(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        owned = f"- Epic: #33\n- Base: `main`\n- Owner: `{NAME}`\n\n{TASKS.format(n=13)}"
        self.host.edit(REPO, 13, body=owned)
        flag = self.ws / "teardown-fails"
        flag.write_text("")
        self.teardown(f'case "$PWD" in */.tasks/*) ;; *) test ! -e {flag} ;; esac')
        args = ("plan", "cancel", "13", "--reason", "x")
        run = self.epc(*args, ok=False, env=self.host.app_env())
        self.assertIn("plan cancel 13 --reason x`", run.stderr)
        held = (self.entry(13)["state"], self.entry(13)["body"], self.host.status_name(REPO, 13))
        self.assertEqual(held, ("open", owned, "Todo"))
        self.assertEqual(self.subs(), [11, 12, 13])
        orchestrator(self.ws, "22222222")
        offered = self.epc("next", env=self.host.app_env()).stdout
        # Another feature's task is offered; none of #13's is.
        self.assertIn("repo#12.1: can start", offered)
        self.assertNotIn("repo#13.1", offered)
        orchestrator(self.ws)
        flag.unlink()
        self.epc(*args, env=self.host.app_env())
        entry = self.entry(13)
        self.assertEqual(
            (entry["state"], entry["state_reason"], entry["body"]),
            ("closed", "not_planned", owned),
        )
        self.assertEqual(self.subs(), [11, 12, 13])
        self.assertFalse((self.ws / "feat/y").exists())
        comments = self.host.answers[f"/repos/{REPO}/issues/13/comments"]
        self.assertEqual([comment["body"] for comment in comments], ["x"])

    def test_epc_plan_cancel_keeps_a_task_branch_that_moved_during_its_teardowns(self) -> None:
        self.started_without_folder("repo#13.1")
        primary, branch = self.ws / "main" / "repo", "task/feat/y/repo-13.1"
        self.teardown(f"git branch -f {branch} main")
        run = self.epc("plan", "cancel", "13", "--reason", "x", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"{branch} stays in {primary}: it moved from ", run.stderr)
        self.assertEqual(
            git("rev-parse", branch, cwd=primary), git("rev-parse", "main", cwd=primary)
        )
        self.assertEqual(self.entry(13)["state"], "open")


if __name__ == "__main__":
    unittest.main()
