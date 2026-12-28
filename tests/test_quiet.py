"""Which features of an epic are quiet, and where two workspaces of one agents' app name them."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))
from hoststub import NAME  # noqa: E402
from hoststub import orchestrator  # noqa: E402
from test_autopilot import T0  # noqa: E402
from test_autopilot import PilotCase  # noqa: E402
from test_autopilot import at  # noqa: E402
from test_send import add_upstream  # noqa: E402
from test_tracking import git  # noqa: E402

from epicycle import provider  # noqa: E402
from epicycle import quiet  # noqa: E402

REPO = "owner/repo"
OTHER, THIRD = "agents[bot]/22222222", "agents[bot]/33333333"
DAY = 24 * 60
OLD = at(-3 * DAY)
ASKS = "## Needs attention\n\n- [ ] **question.** Which one?"
DONE = "0123456789ab"


def item(
    number: int, body: str = "", state: str = "open", updated: str = OLD, kind: str = "issue"
) -> provider.Details:
    return provider.Details(
        REPO, number, kind, state, "alice", "", body, (), "", "", "", False, updated=updated
    )


def text(
    *statuses: str, waits: dict[int, str] | None = None, owner: str = OTHER, more: str = ""
) -> str:
    """The body of feature issue #12: a task line for each of statuses,
    and a section for each task of waits, {k: its Waits for}."""
    lines = [f"- [ ] `#12.{k}` Task: {status}" for k, status in enumerate(statuses, 1)]
    for k, named in (waits or {}).items():
        lines += ["", f"## `#12.{k}` Task", "", f"- **Waits for**: {named}"]
    return "\n".join([f"- Owner: `{owner}`", "", more, "", "## Tasks", "", *lines])


class JudgeTest(unittest.TestCase):
    def judge(
        self,
        body: str,
        *pulls: provider.Details,
        updated: str = OLD,
        beside: tuple[provider.Details, ...] = (),
        known: tuple[provider.Details, ...] = (),
        held: tuple[provider.Details, ...] = (),
        now: str = T0,
    ) -> tuple[bool, str | None]:
        """(whether #12 is quiet at now, the next time a feature falls quiet).
        beside: other features; known: items read already; held: the host's others."""
        self.read: list[int] = []
        feature = item(12, body, updated=updated)

        def read(key: tuple[str, int]) -> provider.Details | None:
            self.read.append(key[1])
            return next((found for found in held if found.key == key), None)

        found, later = quiet.judge(
            [quiet.Feature(feature, pulls), *(quiet.Feature(other, ()) for other in beside)],
            NAME,
            now,
            {entry.key: entry for entry in (feature, *pulls, *beside, *known)},
            read,
        )
        return 12 in [entry.issue.number for entry in found], later

    def test_a_feature_with_work_that_can_go_on_is_quiet_a_day_after_its_last_change(self) -> None:
        waited = item(13, "## Tasks\n\n- [ ] `#13.1` Task: Planned")
        draft = item(40, kind="pr", state="draft", updated=at(-2 * DAY))
        cases = (
            ("no started task", text("Planned"), ()),
            ("a started task", text("In progress"), (draft,)),
            (
                "a free task beside a waiting one",
                text("Planned", "Planned", waits={1: "#13.1"}),
                (),
            ),
            ("every task finished and a draft PR", text(DONE), (draft,)),
        )
        for name, body, pulls in cases:
            with self.subTest(name):
                self.assertEqual(self.judge(body, *pulls, known=(waited,)), (True, None))
        with self.subTest("the owner and the date of the last change"):
            feature = quiet.Feature(item(12, text("Planned")), (draft,))
            found, _ = quiet.judge([feature], NAME, T0, {}, lambda key: None)
            self.assertEqual([(held.owner, held.since) for held in found], [(OTHER, at(-2 * DAY))])

    def test_a_feature_that_waits_or_that_no_other_orchestrator_left_is_not_quiet(self) -> None:
        planned, finished = text("Planned"), text(DONE)
        issue = item(13, "## Tasks\n\n- [ ] `#13.1` Task: Planned")
        waits = "## Needs attention\n\n- Ready once #41 merges"
        pull = item(40, state="draft", kind="pr")
        cases = (
            ("an item in its issue", text("Planned", more=ASKS), ()),
            ("a ready PR", finished, (item(40, kind="pr"),)),
            ("finished tasks and no PR", finished, ()),
            ("a wait for an open feature", text("Planned", waits={1: "#13.1"}), ()),
            ("a blocked task", text("Blocked by #13"), ()),
            ("a blocked task with a note", text("Blocked by #13, the key"), ()),
            (
                "a task blocked by an item's page",
                text(f"Blocked by https://github.com/{REPO}/issues/13: the key"),
                (),
            ),
            (
                "a task behind the blocked one",
                text("Blocked by #13", "Planned", waits={2: "#12.1"}),
                (),
            ),
            ("a wait for an open PR", text(DONE, more=waits), (pull,)),
            ("its own", text("Planned", owner=NAME), ()),
            ("a login alone", text("Planned", owner="agents[bot]"), ()),
            ("no Owner line", planned.replace("Owner", "Other"), ()),
        )
        for name, body, pulls in cases:
            with self.subTest(name):
                known = issue, item(41, state="draft", kind="pr")
                self.assertEqual(self.judge(body, *pulls, known=known), (False, None))

    def test_the_day_starts_at_the_last_change_of_the_owners_features_or_the_end_of_a_wait(
        self,
    ) -> None:
        recent, falls = at(-60), at(DAY - 60)
        merged = item(13, "## Tasks\n\n- [ ] `#13.1` Task: Planned", "closed", recent)
        waits = text("Planned", waits={1: "#13.1"})
        beside = item(14, text("Planned", more=ASKS), updated=recent)
        answered = text("Planned", more=ASKS.replace("[ ]", "[x]"))
        pull = item(40, kind="pr", state="draft", updated=recent)
        follows = text(DONE, more="## Needs attention\n\n- Ready once #13 merges")
        draft = item(40, state="draft", kind="pr")
        cases: tuple[tuple[str, dict[str, Any], tuple[provider.Details, ...]], ...] = (
            ("the user's answer", {"body": answered, "updated": recent}, ()),
            ("its PR", {"body": text("Planned")}, (pull,)),
            ("another feature of its owner", {"body": text("Planned"), "beside": (beside,)}, ()),
            ("a merged feature a task waited for", {"body": waits, "known": (merged,)}, ()),
            ("a closed blocker", {"body": text("Blocked by #13"), "known": (merged,)}, ()),
            ("a merged PR its PR waited for", {"body": follows, "known": (merged,)}, (draft,)),
        )
        for name, given, pulls in cases:
            more = {key: held for key, held in given.items() if key != "body"}
            with self.subTest(name):
                self.assertEqual(self.judge(given["body"], *pulls, **more), (False, falls))
                self.assertEqual(self.judge(given["body"], *pulls, now=falls, **more), (True, None))

    def test_a_finished_feature_that_goes_upstream_is_quiet_without_an_open_pr_there(self) -> None:
        cases = (
            ("nobody handed it over", (True, None), True),
            ("closed", (True, item(5, kind="pr", state="closed")), True),
            ("open", (True, item(5, kind="pr")), False),
            ("a draft", (True, item(5, kind="pr", state="draft")), False),
            ("unread", (False, None), False),
        )
        for name, sent, found in cases:
            with self.subTest(name):
                feature = quiet.Feature(item(12, text(DONE)), (), mock.Mock(return_value=sent))
                held, _ = quiet.judge([feature], NAME, T0, {}, lambda key: None)
                self.assertEqual(bool(held), found)

    def test_a_wait_outside_the_items_read_is_read_only_for_a_feature_otherwise_quiet(self) -> None:
        blocked = text("Blocked by #50")
        opened, closed = item(50), item(50, state="closed", updated=at(-60))
        cases: tuple[tuple[str, dict[str, Any], tuple[bool, str | None], list[int]], ...] = (
            ("changed today", {"updated": at(-60), "held": (opened,)}, (False, at(DAY - 60)), []),
            ("open", {"held": (opened,)}, (False, None), [50]),
            ("closed", {"held": (closed,)}, (False, at(DAY - 60)), [50]),
            ("held by nothing", {}, (True, None), [50]),
        )
        for name, given, answer, read in cases:
            with self.subTest(name):
                self.assertEqual((self.judge(blocked, **given), self.read), (answer, read))
        feature = quiet.Feature(item(12, blocked), ())
        for name, error, raises in (
            ("refused", provider.HostError("denied", 403), False),
            ("a repo without a token", provider.HostError("no token", 200), False),
            ("a rate limit", provider.HostError("wait", 403, "rate limit"), True),
            ("a server error", provider.HostError("down", 502), True),
        ):
            with self.subTest(name):
                read = mock.Mock(side_effect=error)
                if raises:
                    with self.assertRaises(provider.HostError):
                        quiet.judge([feature], NAME, T0, {}, read)
                else:
                    self.assertEqual(quiet.judge([feature], NAME, T0, {}, read), ([], None))
        for named in ("none", "#0.1", "#50.1"):
            with self.subTest("no task the host holds", named=named):
                body = text("Planned", waits={1: named})
                self.assertTrue(self.judge(body, held=(opened,))[0])


class TwoWorkspacesTest(PilotCase):
    """The lead's workspace and a second one of its login, which owns the feature #12."""

    def setUp(self) -> None:
        super().setUp()
        self.lead = self.ws
        self.second = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(shutil.rmtree, self.second)
        shutil.copy(self.lead / "epicycle.json", self.second)
        git("clone", "-q", str(self.origin()), str(self.second / "main/repo"), cwd=self.second)
        orchestrator(self.second, "22222222")
        self.host.feature(REPO, 12, "feat/x", owner=OTHER)
        self.epic_led((REPO, 12))

    def run_in(self, ws: Path, *args: str) -> subprocess.CompletedProcess[str]:
        self.ws = ws
        try:
            return self.epc(*args)
        finally:
            self.ws = self.lead

    def quiet_lines(self) -> list[tuple[str, str, str]]:
        """(item, date, owner) of each quiet feature the epic lists."""
        body = self.host.issues[REPO][33]["body"]
        return re.findall(r"- (#\d+)\n.*?(\d{4}-\d\d-\d\d)\b.*?(\S+/[0-9a-f]{8})\b", body)

    def refresh(self) -> None:
        self.run_in(self.lead, "epic", "refresh", "33")

    def listed(self, day: str) -> list[tuple[str, str, str]]:
        return [("#12", day, OTHER)]

    def test_the_leads_epc_next_names_the_refresh_that_lists_a_quiet_feature_once(self) -> None:
        self.host.edit(REPO, 12, T0)
        self.host.now = at(DAY - 1)
        self.refresh()
        self.assertEqual((self.next(), self.quiet_lines()), ([], []))
        self.host.now = at(DAY)
        self.assertEqual(self.commands(), ["epc epic refresh 33"])
        self.refresh()
        self.assertEqual((self.next(), self.quiet_lines()), ([], self.listed("2026-03-01")))

    def test_the_epic_lists_a_finished_fork_feature_until_its_upstream_pr_opens(self) -> None:
        add_upstream(self)
        self.host.end_tasks(REPO, 12)
        self.host.edit(REPO, 12, T0)
        self.host.now = at(DAY)
        self.refresh()
        self.assertEqual(self.quiet_lines(), self.listed("2026-03-01"))
        self.host.pull("up/repo", 5, "alice", head="send/feat/x", head_repo=REPO)
        self.refresh()
        self.assertEqual(self.quiet_lines(), [])

    def test_an_upstream_pr_left_unread_stops_no_command_of_the_lead(self) -> None:
        add_upstream(self)
        self.host.end_tasks(REPO, 12)
        self.host.edit(REPO, 12, T0)
        for name, status, headers in (
            ("limited", 403, {"Retry-After": "3000"}),
            ("failed", 502, {}),
        ):
            with self.subTest(name):
                self.host.now = at(DAY)
                self.host.deny("/repos/up/repo/pulls", status, headers=headers)
                note = "repo: the upstream PR of feat/x went unread: "
                self.assertIn(
                    f"epc: {note}", self.run_in(self.lead, "epic", "refresh", "33").stderr
                )
                self.assertEqual(self.quiet_lines(), [])
                self.assertEqual(sum(note in line for line in self.printed_next()), 1)
                run = self.pilot(start=at(DAY))
                self.assertEqual((run.status, set(run.waits)), (None, {30}), run.err)

    def test_a_refresh_replaces_an_earlier_quiet_line_and_keeps_the_text_beside_it(self) -> None:
        self.host.edit(REPO, 12, T0)
        self.host.now = at(DAY)
        self.refresh()
        body = self.host.issues[REPO][33]["body"]
        self.host.edit(REPO, 33, body=body.replace("- #12\n", "Our own note.\n\n- #12\n"))
        self.host.edit(REPO, 12, at(2 * DAY))
        self.host.now = at(3 * DAY)
        self.refresh()
        self.assertEqual(self.quiet_lines(), self.listed("2026-03-03"))
        body = self.host.issues[REPO][33]["body"]
        self.assertEqual((body.count(OTHER), body.count("Our own note.")), (1, 1))

    def test_a_push_a_task_update_and_a_take_each_make_the_next_refresh_drop_the_line(self) -> None:
        self.host.pull(REPO, 40, "alice", head="feat/x", draft=True, body="- Closes #12")
        self.host.edit(REPO, 40, T0)
        body = self.host.issues[REPO][12]["body"]
        for name, write in (
            ("a push", lambda: self.host.push(REPO, 40, "c" * 40, "agents[bot]")),
            (
                "a task update",
                lambda: self.host.edit(REPO, 12, body=body.replace("Planned", "In progress", 1)),
            ),
            ("a take", lambda: self.host.edit(REPO, 12, body=body.replace(OTHER, NAME))),
        ):
            with self.subTest(name):
                for number in (12, 40):
                    self.host.edit(REPO, number, T0)
                    self.host.stamp(REPO, number, T0)
                self.host.now = at(2 * DAY)
                self.refresh()
                self.assertEqual(len(self.quiet_lines()), 1)
                write()
                self.refresh()
                self.assertEqual(self.quiet_lines(), [])

    def test_the_leads_autopilot_lists_a_feature_once_its_day_is_over_and_runs_on(self) -> None:
        self.refresh()
        self.host.edit(REPO, 12, at(3 - DAY))
        self.host.now = T0
        self.refresh()
        del self.host.writes[:]
        early = self.pilot(polls=2)
        self.assertEqual((early.status, early.ran()), (None, []))
        run = self.pilot(polls=5)
        self.assertEqual((run.status, run.ran()), (None, ["epc epic refresh 33"]))
        self.assertEqual(len(self.quiet_lines()), 1)

    def test_a_plan_of_an_epic_without_a_quiet_feature_reads_no_item_it_waits_for(self) -> None:
        self.host.issue(REPO, 50, "alice", title="Outside the epic")
        self.host.edit(REPO, 12, T0)
        self.host.now = at(60)
        self.refresh()

        def requests() -> list[str]:
            del self.host.requests[:]
            self.assertEqual(self.next(), [])
            return list(self.host.requests)

        free = requests()
        body = self.host.issues[REPO][12]["body"].replace("Planned", "Blocked by #50")
        self.host.edit(REPO, 12, T0, body=body)
        self.assertEqual(requests(), free)
        self.host.now = at(DAY)
        self.assertEqual(requests().count(f"/repos/{REPO}/issues/50"), 1)

    def test_a_wait_on_an_item_the_host_refuses_to_show_leaves_epc_next_working(self) -> None:
        self.host.issue("owner/lib", 50, "alice", title="Hidden")
        self.host.deny("/repos/owner/lib/issues/50", 403)
        body = self.host.issues[REPO][12]["body"]
        self.host.edit(REPO, 12, T0, body=body.replace("Planned", "Blocked by owner/lib#50"))
        self.host.now = at(DAY)
        self.refresh()
        del self.host.requests[:]
        self.assertEqual((self.next(), self.quiet_lines()), ([], []))
        self.assertIn("/repos/owner/lib/issues/50", self.host.requests)

    def test_a_failed_read_of_another_leads_epic_names_epc_sync_as_the_rerun(self) -> None:
        self.host.deny(f"/repos/{REPO}/issues/33/sub_issues", 502)
        self.ws = self.second
        run = self.epc("sync", ok=False)
        self.ws = self.lead
        self.assertEqual(run.returncode, 1)
        self.assertIn("run `epc sync` again", run.stderr)
        self.assertNotIn("epc epic refresh", run.stderr)

    def test_epc_sync_names_the_take_of_an_epic_whose_lead_lists_no_feature_quiet_for_two_days(
        self,
    ) -> None:
        def named() -> list[str]:
            lines = self.run_in(self.second, "sync").stdout.splitlines()
            return [line for line in lines if line.startswith(f"{REPO}#33: ")]

        body = self.host.issues[REPO][12]["body"]
        for owner in (NAME, THIRD):
            with self.subTest(owner=owner):
                self.host.edit(REPO, 12, T0, body=body.replace(OTHER, owner))
                self.host.edit(REPO, 33, T0)
                self.host.now = at(2 * DAY - 1)
                self.assertEqual(named(), [])
                self.host.now = at(2 * DAY)
                (line,) = named()
                for held in (NAME, "#12", "`epc epic refresh 33 --take`"):
                    self.assertIn(held, line)
        with self.subTest("the epic lists it"):
            self.refresh()
            self.assertEqual(len(self.quiet_lines()), 1)
            self.assertEqual(named(), [])
        with self.subTest("the lead wrote the epic since"):
            self.host.edit(REPO, 12, T0, body=body.replace(OTHER, NAME))
            self.assertEqual(named(), [])
        with self.subTest("its own"):
            self.host.edit(REPO, 12, T0, body=body)
            self.host.edit(REPO, 33, T0)
            self.assertEqual(named(), [])


if __name__ == "__main__":
    unittest.main()
