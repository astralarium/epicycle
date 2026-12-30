"""Which features are quiet, and where epc next and the autopilot name them."""

from __future__ import annotations

import sys
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))
from hoststub import NAME  # noqa: E402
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
        REPO, number, kind, state, "alice", "", body, (), "", "", False, updated=updated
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


class QuietFeaturesTest(unittest.TestCase):
    def test_no_feature_is_quiet_without_the_agents_app(self) -> None:
        feature = replace(item(12, text("Planned")), title="`feat/x`: a feature")
        session = mock.Mock(
            now=at(DAY), trusted=lambda repo, author: True, identified=lambda: False
        )
        found, later = quiet.quiet_features(session, [feature], lambda repo: [], [])
        self.assertEqual((found, later), ([], None))


class QuietStepTest(PilotCase):
    """A workspace beside the feature #12 of another orchestrator, which is in no epic."""

    def setUp(self) -> None:
        super().setUp()
        self.host.feature(REPO, 12, "feat/x", owner=OTHER)
        self.host.edit(REPO, 12, T0)

    def test_epc_next_names_a_quiet_feature_outside_an_epic_with_its_take(self) -> None:
        self.host.now = at(DAY - 1)
        self.assertEqual(self.next(), [])
        self.host.now = at(DAY)
        (line,) = self.next()
        self.assertTrue(line.startswith(f"{REPO}#12: "), line)
        for held in (OTHER, "2026-03-01", "if the user asks, run `epc feature take feat/x`"):
            self.assertIn(held, line)

    def test_epc_next_names_a_finished_fork_feature_until_its_upstream_pr_opens(self) -> None:
        add_upstream(self)
        git("fetch", "-q", "upstream", cwd=self.ws / "main" / "repo")
        self.host.end_tasks(REPO, 12)
        self.host.edit(REPO, 12, T0)
        self.host.now = at(DAY)
        (line,) = self.next()
        self.assertTrue(line.startswith(f"{REPO}#12: "), line)
        self.assertIn("`epc feature take feat/x`", line)
        self.host.pull("up/repo", 5, "alice", head="send/feat/x", head_repo=REPO)
        self.assertEqual(self.next(), [])

    def test_an_upstream_pr_left_unread_stops_neither_epc_next_nor_the_autopilot(self) -> None:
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
                note = "repo: cannot read the upstream PR of feat/x: "
                lines = self.printed_next()
                self.assertEqual(sum(note in line for line in lines), 1)
                self.assertFalse([line for line in lines if line.startswith(f"{REPO}#12: ")])
                run = self.pilot(start=at(DAY))
                self.assertEqual((run.status, set(run.waits)), (None, {30}), run.err)

    def test_epc_autopilot_exits_once_a_features_day_is_over(self) -> None:
        self.host.edit(REPO, 12, at(3 - DAY))
        early = self.pilot(polls=2)
        self.assertEqual((early.status, early.lines), (None, []))
        run = self.pilot(polls=5)
        self.assertEqual((run.status, run.ran()), (0, []))
        self.assertTrue((run.next or [""])[0].startswith(f"{REPO}#12: "), run.next)

    def test_epc_next_reads_an_item_a_feature_waits_for_only_once_its_day_is_over(self) -> None:
        self.host.issue(REPO, 50, "alice", title="A blocker")
        self.host.edit(REPO, 50, state="closed")
        body = self.host.issues[REPO][12]["body"].replace("Planned", "Blocked by #50")
        self.host.edit(REPO, 12, T0, body=body)
        for minutes, reads in ((60, 0), (DAY, 1)):
            with self.subTest(minutes=minutes):
                self.host.now = at(minutes)
                del self.host.requests[:]
                self.next()
                self.assertEqual(self.host.requests.count(f"/repos/{REPO}/issues/50"), reads)

    def test_a_wait_on_an_item_the_host_refuses_to_show_leaves_epc_next_working(self) -> None:
        self.host.issue("owner/lib", 50, "alice", title="Hidden")
        self.host.deny("/repos/owner/lib/issues/50", 403)
        body = self.host.issues[REPO][12]["body"]
        self.host.edit(REPO, 12, T0, body=body.replace("Planned", "Blocked by owner/lib#50"))
        self.host.now = at(DAY)
        del self.host.requests[:]
        self.assertEqual(self.next(), [])
        self.assertIn("/repos/owner/lib/issues/50", self.host.requests)


if __name__ == "__main__":
    unittest.main()
