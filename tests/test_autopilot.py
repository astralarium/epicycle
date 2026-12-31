"""epc autopilot against a stub host and a throwaway workspace, its clock stepped by each wait."""

from __future__ import annotations

import contextlib
import datetime
import errno
import fcntl
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import unquote

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
EPC = ROOT / "bin" / "epc"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))
from hoststub import NAME  # noqa: E402
from hoststub import land  # noqa: E402
from hoststub import orchestrator  # noqa: E402
from test_bootstrap import INSTALLED  # noqa: E402
from test_epicycle import release_epc  # noqa: E402
from test_send import add_upstream  # noqa: E402
from test_steps import StepsCase  # noqa: E402
from test_tracking import ENV  # noqa: E402
from test_tracking import epc_env  # noqa: E402
from test_tracking import git  # noqa: E402

from epicycle import autopilot  # noqa: E402
from epicycle import config  # noqa: E402
from epicycle import items  # noqa: E402
from epicycle import launcher  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import review  # noqa: E402
from epicycle import steps  # noqa: E402
from epicycle import watch  # noqa: E402
from epicycle.config import ConfigError  # noqa: E402
from epicycle.git import Failure  # noqa: E402
from epicycle.git import has_ref  # noqa: E402

REPO = "owner/repo"
BOT = "agents[bot]"
T0 = "2026-03-01T12:00:00Z"
BEFORE = "2026-01-01T00:00:00Z"
DUE = steps.due


def at(minutes: float, start: str = T0) -> str:
    return (
        datetime.datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ")
        + datetime.timedelta(minutes=minutes)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


class Quiet(Exception):
    """The autopilot kept waiting through every poll the test allowed; holds its stdout so far."""


class Run:
    """What one autopilot run left: its status (None while it still waited), stdout's lines
    ahead of those of `epc next`, those (None where the run printed none), stderr and the object."""

    def __init__(
        self,
        status: int | None,
        out: str,
        err: str,
        pilot: autopilot.Autopilot | None,
        waits: list[float],
        last: str | None,
    ) -> None:
        self.waits = waits
        self.next = None if last is None else last.splitlines()
        self.status, self.lines, self.err, self.pilot = status, out.splitlines(), err, pilot

    def ran(self) -> list[str]:
        return [line.split("`")[1] for line in self.lines if line.startswith("ran `")]

    def failed(self) -> list[str]:
        return [line for line in self.lines if line.startswith("failed `")]


class PilotCase(StepsCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.now = BEFORE
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.host.git_remote(REPO, self.origin())

    def pushing(self) -> dict[str, str]:
        """The environment with which the app's pushes reach origin through the host stub."""
        return {
            **self.host.app_env(),
            "EPICYCLE_GITHUB_GIT": self.host.git_url,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{self.host.url}/.proxy",
            "GIT_CONFIG_VALUE_0": "",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }

    def next_env(self) -> dict[str, str]:
        return self.pushing()

    def epc(
        self, *args: str, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return super().epc(*args, ok=ok, env={**self.pushing(), **(env or {})})

    def make(
        self,
        branch: str,
        number: int,
        pull: int | None = None,
        draft: bool = True,
        repo: str = "repo",
        name: str | None = None,
        owner: str | None = NAME,
    ) -> tuple[Path, str]:
        return super().make(branch, number, pull, draft, repo, name, owner)

    def pilot(
        self,
        *moves: Callable[[], object],
        polls: int = 2,
        since: str | None = None,
        start: str = T0,
        cwd: str | Path | None = None,
        epc: list[str] | None = None,
        patched: Sequence[object] = (),
        keep: list[autopilot.Autopilot] | None = None,
        seen: bool = True,
    ) -> Run:
        """Runs the autopilot in the workspace, calling moves[i] during its i-th wait,
        then polls more waits.
        seen: whether a first run counts the steps due at its start as shown.
        since: the time the last run kept; start: the host's time as the run begins."""
        out, err, waits = io.StringIO(), io.StringIO(), []
        self.host.now = start
        if since:
            self.since_file().write_text(since)

        def sleep(seconds: float) -> None:
            if len(waits) >= len(moves) + polls:
                raise Quiet(out.getvalue())
            self.host.now = at(len(waits) + 0.5, start)
            if len(waits) < len(moves):
                moves[len(waits)]()
            waits.append(seconds)
            self.host.now = at(len(waits), start)

        made = keep if keep is not None else []
        ahead: list[str] = []
        print_next = steps.show

        def ending(*args: Any) -> list[steps.Step]:
            ahead.append(out.getvalue())
            return print_next(*args)

        held = os.getcwd()
        os.chdir(cwd or self.ws)
        try:
            with (
                mock.patch.dict(os.environ, epc_env({**ENV, **self.host.env(), **self.pushing()})),
                mock.patch("time.sleep", lambda seconds: None),
                mock.patch.object(steps, "show", ending),
            ):
                if seen and not self.shown_file().exists():
                    self.see()
                try:
                    status = autopilot.main(
                        str(cwd or self.ws),
                        out=out,
                        err=err,
                        sleep=sleep,
                        epc=epc,
                        built=made.append,
                    )
                except Quiet as quiet:
                    status, printed = None, quiet.args[0]
                else:
                    printed = out.getvalue()
        finally:
            os.chdir(held)
        own = ahead[0] if ahead else printed
        last = printed[len(own) :] if ahead else None
        return Run(status, own, err.getvalue(), made[0] if made else None, waits, last)

    def see(self) -> None:
        """Keeps the steps due now as those the last output showed."""
        with contextlib.suppress(Failure):
            found = DUE(config.load_workspace(self.ws))
            left = {autopilot.key_of(step) for step in found if step.for_orchestrator}
            self.shown_file().write_text("".join(f"{key}\n" for key in left))

    def shown_file(self) -> Path:
        return self.ws / ".epicycle" / "autopilot.shown"

    def since_file(self) -> Path:
        return self.ws / ".epicycle" / "autopilot.since"

    def kept(self) -> str:
        """The time the autopilot's file holds, "" without the file."""
        try:
            return self.since_file().read_text().strip()
        except FileNotFoundError:
            return ""

    def said(self, run: Run) -> list[str]:
        """The run's own lines beside those of the steps it ran."""
        return [line for line in run.lines if not line.startswith("ran `")]

    def contains(self, branch: str, sha: str, repo: str = "repo") -> bool:
        run = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, f"refs/heads/{branch}"],
            cwd=self.ws / "main" / repo,
            env=ENV,
        )
        return run.returncode == 0

    def await_file(self, path: Path) -> None:
        deadline = time.monotonic() + 30
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, f"{path} is missing")
            time.sleep(0.05)

    def stub_epc(self, body: str, name: str = "stub-epc") -> list[str]:
        """The step prefix of a script running body in place of epc."""
        script = self.ws / name
        script.write_text(f"#!/bin/sh\n{body}\n")
        script.chmod(0o755)
        return [str(script)]


class RunTest(PilotCase):
    def test_epc_autopilot_runs_each_due_step_once_and_prints_one_line_for_each_step_it_ran(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.epic(("repo", 12))
        sha = self.advance(fetch=False)
        run = self.pilot()
        head = git("rev-parse", "feat/x", cwd=self.primary)
        with self.subTest("each due step, one line each"):
            self.assertEqual(
                run.ran(),
                ["epc sync", "epc feature merge --clean-only feat/x"],
            )
            self.assertEqual(self.said(run), [])
            self.assertTrue(self.contains("feat/x", sha))
            self.assertEqual(self.commands(), [])
        with self.subTest("a second run changes nothing"):
            second = self.pilot()
            self.assertEqual((second.ran(), self.said(second)), ([], []))
            self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)

    def test_epc_autopilot_takes_a_clean_base_move_and_no_ready_prs_head_into_the_owned_draft_pr_next_to_merge(
        self,
    ) -> None:
        _, ahead = self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/y", 14, pull=15)
        self.epic(("repo", 12), ("repo", 14))
        base = self.advance()
        run = self.pilot()
        self.assertEqual(run.ran(), ["epc feature merge --clean-only feat/y"])
        self.assertTrue(self.contains("feat/y", base))
        self.assertFalse(self.contains("feat/y", ahead))

    def test_epc_autopilot_takes_the_clean_moves_into_an_owned_feature_holding_no_pr_and_no_task_branch_and_none_once_the_feature_holds_a_task_branch(
        self,
    ) -> None:
        self.make("feat/x", 12)
        base = self.advance()
        run = self.pilot()
        self.assertEqual(run.ran(), ["epc feature merge --clean-only feat/x"])
        self.assertTrue(self.contains("feat/x", base))
        self.make("feat/y", 14)
        git("branch", "task/feat/y/repo-14.1", cwd=self.primary)
        moved = self.advance()
        run = self.pilot()
        self.assertNotIn("epc feature merge --clean-only feat/y", run.ran())
        self.assertFalse(self.contains("feat/y", moved))

    def test_epc_autopilot_runs_no_merge_beside_the_conflict_of_a_draft_pr_behind_another(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.make("feat/y", 14, pull=15)
        self.epic(("repo", 12), ("repo", 14))
        sha = self.advance(name="feat-y.txt")
        self.assertTrue(any(line.startswith("feat/y: conflicts") for line in self.next()))
        self.assertEqual(self.pilot().ran(), [])
        self.assertFalse(self.contains("feat/y", sha))
        self.assertFalse(self.contains("feat/x", sha))


class StartableTaskTest(PilotCase):
    def lines(self, *status: str) -> Callable[[], None]:
        """Gives feature 12 a task line of each status, and moves a branch."""
        listed = "\n".join(f"- [ ] `#12.{k}` T: {held}" for k, held in enumerate(status, 1))
        body = f"- Owner: `{NAME}`\n\n## Tasks\n\n{listed}"

        def move() -> None:
            self.host.edit(REPO, 12, body=body, editor=BOT)
            git("branch", "-f", f"moved-{len(status)}", "main", cwd=self.primary)

        return move

    def test_a_task_ends_the_autopilot_once_each_time_it_becomes_free(self) -> None:
        self.make("feat/x", 12)
        self.epic(("repo", 12))
        self.lines("Blocked by #9")()
        planned, blocked = self.lines("Blocked by #9", "Planned"), self.lines("Blocked by #9")
        run = self.pilot(planned)
        self.assertEqual((run.status, run.lines), (0, []))
        self.assertIn("repo#12.2: can start (epic #33)", run.next or [])
        self.assertEqual(self.pilot().status, None)
        run = self.pilot(blocked, planned, start=at(60))
        self.assertEqual((run.status, len(run.waits)), (0, 2))

    def test_the_end_of_a_wait_for_another_orchestrators_task_ends_the_autopilot_once(self) -> None:
        self.make("feat/x", 12)
        other = f"{BOT}/22222222"
        self.host.feature(REPO, 20, "feat/o", owner=other)
        self.lines("Planned")()
        body = self.host.issues[REPO][12]["body"]
        section = "\n\n## `#12.1` T\n\n- **Waits for**: #20.1"
        self.host.edit(REPO, 12, body=body + section, editor=BOT)

        def state(old: str, new: str, box: str = " ") -> None:
            text = self.host.issues[REPO][20]["body"].replace(
                f"- [ ] `#20.1` First: {old}", f"- [{box}] `#20.1` First: {new}"
            )
            self.host.edit(REPO, 20, body=text, editor=BOT)

        state("Planned", "In progress")
        self.assertEqual(self.starting(), [])
        run = self.pilot(lambda: state("In progress", "0" * 12, "x"))
        self.assertEqual((run.status, run.lines), (0, []), run.err)
        self.assertIn("repo#12.1: can start (no epic)", run.next or [])
        self.assertEqual(self.pilot().status, None)

    def test_epc_autopilot_runs_a_clean_merge_beside_a_task_that_can_start(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.epic(("repo", 12))
        self.lines("Planned")()

        run = self.pilot(self.advance)
        self.assertEqual((run.status, run.ran()), (None, ["epc feature merge --clean-only feat/x"]))
        self.assertEqual(self.starting(), ["repo#12.1: can start (epic #33)"])

    def test_epc_autopilot_ends_once_for_each_wait_of_a_task_that_never_ends(
        self,
    ) -> None:
        self.make("feat/x", 12)
        self.epic(("repo", 12))
        self.lines("Blocked by #9")()
        self.host.issue(REPO, 34, NAME)
        self.host.edit(REPO, 34, state="closed", state_reason="not_planned")

        def stuck(waits: str) -> None:
            self.lines("Planned")()
            body = self.host.issues[REPO][12]["body"]
            section = f"\n\n## `#12.1` T\n\n- **Waits for**: {waits}"
            self.host.edit(REPO, 12, body=body + section, editor=BOT)

        self.pilot()
        for waits, named in (("#33, #34", "#33"), ("#34", "#34")):
            stuck(waits)
            for status in (0, None):
                with self.subTest(waits, status=status):
                    self.assertEqual(self.pilot().status, status)
                    (line,) = self.next()
                    self.assertTrue(line.startswith(f"repo#12.1: waits for repo{named} "), line)

    def test_epc_autopilot_runs_a_clean_merge_beside_an_epic_that_is_over(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.host.feature(REPO, 14, "feat/y", owner=NAME)
        self.host.edit(REPO, 14, state="closed")
        self.epic(("repo", 14))

        run = self.pilot(self.advance)
        self.assertEqual((run.status, run.ran()), (None, ["epc feature merge --clean-only feat/x"]))
        self.assertTrue(any(line.startswith("owner/repo#33: ") for line in self.next()))


class UpstreamTest(PilotCase):
    def test_a_move_of_upstreams_default_branch_changes_the_tips_the_autopilot_polls(self) -> None:
        upstream = add_upstream(self)
        ws = config.load_workspace(self.ws)
        pilot = autopilot.Autopilot(ws, mock.Mock(), io.StringIO(), io.StringIO(), [])
        before = pilot.read_branch_tips()
        self.assertEqual(pilot.read_branch_tips(), before)
        sha = self.commit(self.primary, "feat: up")
        git("push", "-q", str(upstream), f"{sha}:main", cwd=self.primary)
        git("reset", "-q", "--hard", "origin/main", cwd=self.primary)
        moved = pilot.read_branch_tips()
        self.assertNotEqual(moved, before)
        git("branch", "-m", "main", "trunk", cwd=upstream)
        self.assertNotEqual(pilot.read_branch_tips(), moved)

    def test_epc_autopilot_goes_on_past_an_upstream_left_unread_and_says_so_once(self) -> None:
        add_upstream(self)
        self.make("feat/x", 12)
        git("remote", "set-url", "upstream", str(self.ws / "gone.git"), cwd=self.primary)
        run = self.pilot(self.advance, lambda: self.advance(fetch=False), self.advance)
        self.assertEqual((run.status, self.said(run)), (None, []))
        self.assertEqual(run.err.count("repo: cannot read upstream: "), 1, run.err)
        self.assertIn("failed `epc sync`", run.err)

    def test_epc_autopilot_reports_after_a_restart_what_upstream_held_while_it_went_unread(
        self,
    ) -> None:
        add_upstream(self)
        self.make("feat/x", 12)
        self.host.association("up/repo", "kim", "MEMBER")
        self.host.pull("up/repo", 5, "alice", head="send/feat/x", head_repo=REPO, created=BEFORE)
        self.host.deny("/repos/up/repo/pulls", 403)

        def comment() -> None:
            self.host.comment("up/repo", 5, "kim", "A question.", self.host.now)

        run = self.pilot(comment)
        self.assertEqual((run.status, self.said(run)), (None, []))
        self.assertGreater(self.kept().splitlines()[0], T0)
        self.host.deny("/repos/up/repo/pulls", None)
        run = self.pilot(start=at(60))
        self.assertEqual(self.said(run), ["up/repo#5 pr (upstream) open: comment by kim (team)"])
        self.assertEqual(self.said(self.pilot(start=at(120))), [])

    def asking(self) -> str:
        """The commit of feat/x, whose issue asks the user to send it."""
        add_upstream(self)
        _, sha = self.make("feat/x", 12)
        git("config", "branch.feat/x.epc-checked", sha, cwd=self.primary)
        self.host.review_record(REPO, 12, sha)
        self.host.end_tasks(REPO, 12)
        message = "## Upstream\n\n```\nAdd a feature.\n```\n\n## Tasks"
        text = self.host.issues[REPO][12]["body"]
        self.host.edit(REPO, 12, body=text.replace("## Tasks", message))
        self.epc("feature", "ready", "feat/x", "--repo", "repo")
        return sha

    def test_epc_autopilot_plans_again_once_an_upstream_pr_it_left_unread_can_be_read(
        self,
    ) -> None:
        sha = self.asking()
        self.host.pull(
            "up/repo", 5, "alice", head="send/feat/x", head_repo=REPO, created=BEFORE, sha=sha
        )
        path = "/repos/up/repo/pulls"
        # The watch reads it first, then the plan.
        self.host.deny(path, 403, after=1, headers={"Retry-After": "150"})
        run = self.pilot(lambda: self.host.deny(path, None), polls=4)
        self.assertEqual(run.ran(), ["epc feature ready feat/x"], run.err)

    def test_epc_autopilot_goes_on_at_its_pace_while_upstream_limits_the_read_of_a_sent_feature(
        self,
    ) -> None:
        self.asking()
        self.host.deny("/repos/up/repo/pulls", 403, headers={"Retry-After": "3000"})
        run = self.pilot(lambda: self.advance(fetch=False))
        self.assertEqual((run.status, run.ran()), (None, ["epc sync"]), run.err)
        self.assertEqual(set(run.waits), {30})
        self.assertIn("**Send.**", self.host.issues[REPO][12]["body"])

    def test_epc_autopilot_plans_as_often_for_a_401_of_the_upstream_as_for_a_403(self) -> None:
        self.asking()
        self.pilot()
        plans = {}
        for status, start in ((401, at(60)), (403, at(120))):
            self.host.deny("/repos/up/repo/pulls", status)
            with mock.patch.object(steps, "due", wraps=steps.due) as due:
                self.pilot(polls=12, start=start)
            plans[status] = due.call_count
        self.assertEqual(plans[401], plans[403])

    def test_epc_autopilot_takes_the_item_send_away_after_a_new_commit_until_it_is_reviewed(
        self,
    ) -> None:
        add_upstream(self)
        checkout, sha = self.make("feat/x", 12)

        def passed(sha: str) -> None:
            git("config", "branch.feat/x.epc-checked", sha, cwd=self.primary)
            self.host.review_record(REPO, 12, sha)

        def issue() -> dict[str, Any]:
            return self.host.issues[REPO][12]

        passed(sha)
        self.host.end_tasks(REPO, 12)
        message = "## Upstream\n\n```\nAdd a feature.\n```\n\n## Tasks"
        self.host.edit(REPO, 12, body=issue()["body"].replace("## Tasks", message))
        self.epc("feature", "ready", "feat/x", "--repo", "repo")
        self.assertIn(f"...{sha})", issue()["body"])
        self.assertTrue(issue()["assignees"])

        later = self.commit(checkout, "feat: more", name="more.txt")
        git("push", "-q", "origin", "feat/x", cwd=checkout)
        run = self.pilot()
        self.assertEqual((run.ran(), run.failed()), (["epc feature ready feat/x"], []))
        self.assertNotIn("**Send.**", issue()["body"])
        self.assertEqual(issue()["assignees"], [])

        passed(later)
        self.epc("feature", "ready", "feat/x", "--repo", "repo")
        self.assertIn(f"...{later})", issue()["body"])


class ExitTest(PilotCase):
    def test_epc_autopilot_exits_0_after_a_change_on_the_host_printing_the_watchs_line(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        run = self.pilot(lambda: self.host.edit(REPO, 13, assignees=["alice"]))
        self.assertEqual(
            (run.status, self.said(run)[0]), (0, "owner/repo#13 pr draft: assignees alice")
        )

    def test_epc_autopilot_waits_past_a_bare_approval_and_passed_checks_not_past_text_or_a_failure(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        sha = self.host.pulls[REPO][13]["head"]["sha"]

        def approve(body: str) -> None:
            self.host.review(REPO, 13, "alice", body, self.host.now, state="APPROVED")

        def check(**fields: Any) -> None:
            self.host.check_run(REPO, sha, "build", **fields)

        check(status="in_progress")
        run = self.pilot(lambda: approve(""), check)
        self.assertEqual((run.status, self.said(run)), (None, []))
        for hour, (change, line) in enumerate(
            (
                (lambda: approve("Rename this."), "review by alice (core)"),
                (lambda: check(conclusion="failure"), "checks failed (build failure)"),
            ),
            1,
        ):
            with self.subTest(line):
                check(status="in_progress")
                run = self.pilot(change, start=at(60 * hour))
                self.assertEqual((run.status, len(self.said(run))), (0, 1), run.lines)
                self.assertIn(line, self.said(run)[0])

    def test_epc_autopilot_unassigns_the_user_with_one_sync_after_a_box_is_ticked(self) -> None:
        text = "## Needs attention\n\n- [ ] Pick a name\n"
        self.host.issue(REPO, 5, "alice", assignees=["alice"], body=text)
        ticked = text.replace("[ ]", "[x]")
        run = self.pilot(lambda: self.host.edit(REPO, 5, body=ticked, editor="alice"))
        self.assertEqual(
            (run.status, run.lines[0]), (0, "owner/repo#5 issue open: checked Pick a name")
        )
        self.assertEqual((run.ran(), len(run.lines)), (["epc sync"], 2), run.lines)
        self.assertEqual(self.host.issues[REPO][5]["assignees"], [])

    def test_epc_autopilot_returns_a_ready_pr_whose_issue_closed_to_draft_once_and_leaves_the_fix(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.host.edit(REPO, 12, state="closed")
        run = self.pilot(polls=3)
        self.assertEqual(run.ran(), ["epc pr draft 13"])
        self.assertTrue(self.host.pulls[REPO][13]["draft"])
        (left,) = [line for line in self.next() if line.startswith("owner/repo#13: ")]
        self.assertIn("gh api -X PATCH repos/owner/repo/issues/12 -f state=open", left)

    def test_epc_autopilot_leaves_a_ready_pr_ready_whose_title_the_user_made_close_an_issue(
        self,
    ) -> None:
        checkout, _ = self.make("feat/x", 12)
        (checkout / "epicycle.json").write_text('{"check": "true"}')
        sha = self.commit(checkout, "chore: name the check")
        git("push", "-q", "origin", "feat/x", cwd=checkout)
        self.pr("feat/x", 12, 13, False, sha, owner=NAME)
        self.host.edit(REPO, 13, title="fixes #3")
        run = self.pilot()
        self.assertEqual(run.ran(), [])
        self.assertFalse(self.host.pulls[REPO][13]["draft"])
        self.host.edit(REPO, 13, draft=True)
        refused = self.epc("pr", "ready", "13", ok=False).stderr
        self.assertIn('"fixes #3"', refused)

    def test_epc_autopilot_goes_on_beside_a_branch_two_issues_name_drafting_its_ready_pr_once(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/y", 14, pull=15)
        self.host.issue(REPO, 20, "alice", title="`feat/x`: again")
        base = self.advance()
        run = self.pilot()
        self.assertEqual((run.status, run.ran(), run.waits), (0, ["epc pr draft 13"], []))
        run = self.pilot(polls=3)
        self.assertEqual((run.status, run.ran()), (None, ["epc feature merge --clean-only feat/y"]))
        self.assertTrue(self.contains("feat/y", base))
        (left,) = [line for line in self.next() if line.startswith("owner/repo#13: ")]
        self.assertIn("epc plan cancel <n> --reason <text>", left)
        self.assertIn("feat/x", self.epc("pr", "view", "13").stdout)

    def test_epc_autopilot_exits_0_after_another_orchestrator_takes_its_feature_printing_it_once(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        other = f"{BOT}/22222222"

        def take() -> None:
            body = self.host.issues[REPO][12]["body"].replace(NAME, other)
            self.host.edit(REPO, 12, body=body, editor=BOT)

        run = self.pilot(take)
        line = f"owner/repo#12 issue open: owner {other}"
        self.assertEqual((run.status, run.lines.count(line)), (0, 1), run.lines)

    def test_epc_autopilot_runs_the_sync_a_merge_calls_for_before_it_exits_with_the_merged_line(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)

        def merged() -> None:
            self.merged_origin()
            self.host.edit(REPO, 13, merged=True)

        run = self.pilot(merged)
        self.assertEqual(run.status, 0)
        self.assertEqual(self.said(run)[0], "owner/repo#13 pr merged: merged")
        self.assertEqual(run.ran(), ["epc sync"])
        self.assertFalse((self.ws / "feat/x").exists())

    def test_epc_autopilot_prints_a_change_the_host_made_while_a_merge_ran_runs_no_further_merge_and_exits(
        self,
    ) -> None:
        self.make("feat/y", 14, pull=15)
        self.make("feat/z", 16)
        self.advance()
        marker, release = self.ws / "stepped", self.ws / "released"
        wait = "n=0; while [ ! -e {} ] && [ $n -lt 600 ]; do sleep 0.05; n=$((n + 1)); done"
        epc = self.stub_epc(
            f'{sys.executable} -B {ROOT / "bin" / "epc"} "$@"\nstatus=$?\n'
            f"if [ ! -e {marker} ]; then : > {marker}; {wait.format(release)}; fi\n"
            "exit $status"
        )

        def edit() -> None:
            deadline = time.monotonic() + 30
            try:
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.host.now = at(0.2)
                self.host.edit(REPO, 15, assignees=["alice"])
                self.host.now = at(0.5)
            finally:
                release.write_text("")

        threading.Thread(target=edit, daemon=True).start()
        run = self.pilot(epc=epc)
        self.assertEqual((run.status, run.ran()), (0, ["epc feature merge --clean-only feat/y"]))
        self.assertEqual(
            [line for line in run.lines if line.startswith("owner/repo#15 ")],
            ["owner/repo#15 pr draft: assignees alice"],
        )

    def test_epc_autopilot_names_a_check_of_the_default_branch_that_fails_while_it_waits(
        self,
    ) -> None:
        self.host.repo(REPO)
        sha = self.default_head()
        self.host.check_run(REPO, sha, "build", status="in_progress")
        run = self.pilot(
            lambda: self.host.check_run(REPO, sha, "build", conclusion="failure", time=BEFORE)
        )
        self.assertEqual(run.status, 0, run.err)
        self.assertEqual(sum("build failure" in line for line in run.next or []), 1, run.next)

    def test_epc_autopilot_merges_beside_a_failed_default_branch_and_exits_once_its_rerun_fails(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.advance()
        self.host.repo(REPO)
        sha = self.default_head()

        def failed() -> None:
            self.host.check_run(REPO, sha, "build", conclusion="failure", time=BEFORE)

        failed()

        def rerun() -> None:
            self.host.check_run(REPO, sha, "build", status="in_progress")

        run = self.pilot(rerun, failed)
        self.assertEqual(run.ran(), ["epc feature merge --clean-only feat/x"])
        self.assertEqual(run.status, 0, run.err)
        self.assertEqual(sum("build failure" in line for line in run.next or []), 1, run.next)

    def test_epc_autopilot_ends_with_what_epc_next_prints_once_a_new_step_is_left(self) -> None:
        self.make("feat/x", 12, pull=13)
        run = self.pilot(lambda: self.advance(name="feat-x.txt", fetch=False))
        self.assertEqual((run.status, self.said(run)), (0, []))
        self.assertEqual(run.next, self.printed_next())
        (step,) = self.next()
        self.assertTrue(step.startswith("feat/x: conflicts"), step)
        quiet = self.pilot()
        self.assertEqual(quiet.status, None)

    def test_a_step_that_only_the_first_sync_brings_up_ends_the_run_and_not_the_next_one(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.advance(name="feat-x.txt", fetch=False)
        self.assertEqual(self.commands(), ["epc sync"])
        run = self.pilot()
        self.assertEqual((run.status, run.ran(), run.waits), (0, ["epc sync"], []))
        self.assertEqual(run.next, self.printed_next())
        self.assertEqual(self.commands(), ["epc feature merge feat/x"])
        again = self.pilot()
        self.assertEqual((again.status, again.lines), (None, []))

    def test_epc_autopilot_exits_once_the_orchestrators_own_conflicting_epc_feature_merge_leaves_a_merge_under_way(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.advance(name="feat-x.txt")
        run = self.pilot(lambda: self.epc("feature", "merge", "feat/x", ok=False))
        self.assertEqual(run.status, 0)
        wanted = [line for line in self.next() if line.startswith("feat/x: ")]
        self.assertEqual(len(wanted), 1)
        self.assertIn(wanted[0], run.next or [])
        self.assertIn("epc feature merge --continue feat/x", wanted[0])

    def test_epc_autopilot_prints_a_mismatch_its_epc_sync_names_once_and_exits(self) -> None:
        self.make("feat/x", 12, pull=13)

        def merged() -> None:
            self.host.edit(REPO, 13, merged=True)
            self.host.edit(REPO, 13, state="closed")
            self.advance(fetch=False)

        run = self.pilot(merged, polls=3)
        mismatch = [line for line in run.lines if line.startswith("owner/repo#12 ")]
        self.assertEqual(run.status, 0)
        self.assertEqual(len(mismatch), 1, run.lines)
        self.assertEqual(run.ran()[0], "epc sync")

    def test_epc_autopilot_exits_once_an_epic_is_over(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.epic(("repo", 12))

        def merged() -> None:
            self.merged_origin()
            self.host.edit(REPO, 13, merged=True)
            self.host.edit(REPO, 12, state="closed")

        run = self.pilot(merged)
        self.assertEqual(run.status, 0)
        said = [line for line in run.next or [] if line.startswith("owner/repo#33: ")]
        self.assertEqual(len(said), 1, run.next)

    def test_epc_autopilot_goes_on_past_the_recorded_review_of_an_epic_over_at_its_start(
        self,
    ) -> None:
        self.host.feature(REPO, 12, "feat/x", owner=NAME)
        self.host.edit(REPO, 12, state="closed")
        self.epic(("repo", 12))
        (before,) = self.next()
        record = (
            '<!-- epc-review {"review": "epic", "rounds": [{"ranges": [], "findings": []}]} -->'
        )

        def reviewed() -> None:
            self.host.comment(REPO, 33, BOT, record, at(1))
            self.host.edit(REPO, 33, time=at(1))

        run = self.pilot(reviewed, polls=3)
        self.assertNotEqual(self.next(), [before])
        self.assertEqual((run.status, run.lines), (None, []))

    def test_epc_autopilot_prints_each_change_on_the_host_after_since_once(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.host.edit(REPO, 13, assignees=["alice"], time=at(-10))
        self.host.event(REPO, 13, "assigned", at(-10), actor="alice", assignee="alice")
        run = self.pilot(since=at(-30))
        self.assertEqual(run.lines.count("owner/repo#13 pr draft: assignees alice"), 1, run.lines)
        self.assertEqual(run.status, 0)


class ShownTest(PilotCase):
    def test_a_step_that_came_up_between_two_runs_ends_the_second_at_once_and_not_the_third(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.host.repo(REPO)
        self.default_head()

        def conflict() -> None:
            self.advance(name="feat-x.txt")
            self.default_head()

        def failure() -> None:
            sha = git("rev-parse", "origin/main", cwd=self.primary)
            self.host.check_run(REPO, sha, "build", conclusion="failure", time=BEFORE)

        run = self.pilot(lambda: self.host.edit(REPO, 13, assignees=["alice"]))
        self.assertEqual(run.status, 0)
        for hour, (change, said) in enumerate(
            ((conflict, "feat/x: conflicts with main"), (failure, "build failure")), 1
        ):
            with self.subTest(said):
                change()
                run = self.pilot(start=at(60 * hour))
                self.assertEqual((run.status, run.waits, self.said(run)), (0, [], []))
                self.assertEqual(sum(said in line for line in run.next or []), 1, run.next)
                again = self.pilot(start=at(60 * hour + 30))
                self.assertEqual((again.status, again.lines), (None, []))

    def test_a_failure_in_the_first_steps_ends_the_run_and_not_the_next_one(self) -> None:
        self.advance(fetch=False)
        for minute, status in enumerate((0, None)):
            error = f"epc: rate limit reached until 2026-03-01T12:0{minute}:00Z"
            run = self.pilot(epc=self.stub_epc(f"echo '{error}' >&2; exit 1"))
            shown = [f"failed `epc sync`: {error}"] if status == 0 else []
            self.assertEqual((run.status, run.failed()), (status, shown))

    def test_a_first_run_and_one_with_a_damaged_file_end_at_once_with_every_step(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.advance(name="feat-x.txt")
        for held in (None, b"\xff"):
            with self.subTest(held):
                self.shown_file().unlink(missing_ok=True)
                if held is not None:
                    self.shown_file().write_bytes(held)
                run = self.pilot(seen=False)
                self.assertEqual((run.status, run.waits, run.lines), (0, [], []))
                self.assertEqual(run.next, self.printed_next())

    def test_a_run_whose_last_output_is_cut_off_leaves_the_file_and_the_next_shows_the_step(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.pilot()
        before = self.shown_file().read_text()

        def conflict() -> None:
            self.advance(name="feat-x.txt", fetch=False)

        def stopped() -> None:
            conflict()
            os.kill(os.getpid(), signal.SIGTERM)

        with self.subTest("a signal"):
            run = self.pilot(stopped)
            self.assertEqual((run.status, run.next), (0, None))
            self.assertEqual(self.shown_file().read_text(), before)
        with self.subTest("a closed output"):
            read, write = os.pipe()
            os.close(read)
            try:
                subprocess.run(
                    [sys.executable, "-B", str(EPC), "autopilot"],
                    cwd=self.ws,
                    env=epc_env({**ENV, **self.host.env(), **self.pushing()}),
                    stdout=write,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                )
            finally:
                os.close(write)
            self.assertEqual(self.shown_file().read_text(), before)
        run = self.pilot()
        self.assertEqual((run.status, run.waits), (0, []))
        self.assertTrue(any("feat/x: conflicts" in line for line in run.next or []), run.next)


class KeptTimeTest(PilotCase):
    def killed(self, start: str) -> None:
        """Kills an autopilot once it kept how far its first read reaches."""
        self.host.now, before = start, self.kept()
        proc = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "autopilot"],
            cwd=self.ws,
            env=epc_env({**ENV, **self.host.env(), **self.pushing()}),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 60
            while self.kept() == before:
                self.assertIsNone(proc.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
        finally:
            proc.kill()
            proc.wait()
        # A program it was starting holds the lock until its exec.
        deadline = time.monotonic() + 60
        while autopilot.running(self.ws):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)

    def test_a_comment_made_between_two_runs_is_printed_by_the_second_however_the_first_ended(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)

        def news(start: str) -> None:
            run = self.pilot(lambda: self.host.edit(REPO, 13, assignees=["alice"]), start=start)
            self.assertEqual(run.status, 0)

        def error(start: str) -> None:
            with mock.patch.object(watch.Watch, "poll", side_effect=watch.Failure("gone")):
                self.assertEqual(self.pilot(start=start).status, 1)

        for hour, ended in enumerate((news, error, self.killed)):
            with self.subTest(ended=ended.__name__):
                ended(at(60 * hour))
                self.host.comment(REPO, 13, "alice", "Look.", at(60 * hour + 10))
                run = self.pilot(start=at(60 * hour + 30))
                found = [line for line in run.lines if "comment by alice" in line]
                self.assertEqual((run.status, len(found)), (0, 1), run.lines)

    def test_a_line_that_fails_to_print_is_printed_by_the_next_run(self) -> None:
        self.make("feat/x", 12, pull=13)
        say, before = autopilot.Autopilot.say, []

        def closed(pilot: autopilot.Autopilot, text: str) -> None:
            if "comment by alice" in text:
                raise BrokenPipeError
            say(pilot, text)

        def comment() -> None:
            before.append(self.kept())
            self.host.comment(REPO, 13, "alice", "Look.", at(0.5))

        with (
            mock.patch.object(autopilot.Autopilot, "say", closed),
            self.assertRaises(BrokenPipeError),
        ):
            self.pilot(comment)
        self.assertEqual([self.kept()], before)
        run = self.pilot(start=at(30))
        self.assertTrue(any("comment by alice" in line for line in run.lines), run.lines)

    def test_a_lock_the_file_system_refuses_is_reported_and_not_taken_for_an_autopilot(
        self,
    ) -> None:
        with autopilot.alone(self.ws):
            pass
        refused = OSError(errno.ENOTSUP, "Operation not supported")
        with mock.patch("fcntl.flock", side_effect=refused):
            with self.assertRaisesRegex(Failure, "Operation not supported"):
                autopilot.running(self.ws)

    def test_epc_sync_and_epc_watch_leave_the_time_the_autopilot_kept(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.advance(fetch=False)
        self.host.now = T0
        self.host.edit(REPO, 13, assignees=["alice"], time=at(-10))
        self.host.event(REPO, 13, "assigned", at(-10), actor="alice", assignee="alice")
        self.since_file().write_text(f"{BEFORE}\n")
        self.epc("watch", "-R", REPO, "--since", at(-30))
        self.epc("sync")
        self.assertEqual(self.since_file().read_text(), f"{BEFORE}\n")

    def test_the_autopilot_reads_on_from_a_time_in_its_file_alone(self) -> None:
        for held, wanted in (
            (None, (None, {})),
            ("", (None, {})),
            ("soon\n", (None, {})),
            (f"{T0}\n", (T0, {})),
            (f"{T0}\nup/repo {BEFORE}\n", (T0, {"up/repo": BEFORE})),
            (f"{T0}\nup/lib\nup/app soon\nup/repo {BEFORE}\n", (T0, {"up/repo": BEFORE})),
        ):
            with self.subTest(held=held):
                if held is not None:
                    self.since_file().write_text(held)
                self.assertEqual(autopilot.kept_since(self.ws), wanted)


class LinesTest(PilotCase):
    MISMATCH = (
        "owner/repo#5: its base merged; run `gh api -X PATCH repos/owner/repo/pulls/5 -f base=main`"
    )

    def test_epc_autopilot_survives_a_step_line_it_cannot_split(self) -> None:
        self.advance(fetch=False)
        line = "owner/repo#5: its title's quote opens; run `epc issue view it's`"
        (self.ws / "line.txt").write_text(line + "\n")
        run = self.pilot(epc=self.stub_epc(f"cat {self.ws / 'line.txt'}"))
        self.assertIn(line, run.lines)
        self.assertEqual(run.ran(), ["epc sync"])

    def test_epc_autopilot_survives_a_steps_output_holding_bytes_that_are_not_utf_8(self) -> None:
        self.advance(fetch=False)
        run = self.pilot(epc=self.stub_epc("printf 'caf\\351 \\377\\n'; printf 'caf\\351\\n' >&2"))
        self.assertEqual((run.status, run.ran()), (None, ["epc sync"]))
        self.assertIn("caf", run.err)

    def test_a_line_of_a_sync_ends_the_autopilot_once_until_a_sync_lacks_it(self) -> None:
        self.advance(fetch=False)
        said = self.ws / "said"
        said.write_text(f"{self.MISMATCH}\n")
        epc = self.stub_epc(f"cat {said}")

        def moved(text: str) -> Callable[[], None]:
            def move() -> None:
                said.write_text(text)
                self.advance(fetch=False)

            return move

        run = self.pilot(epc=epc)
        self.assertEqual((run.status, run.lines.count(self.MISMATCH)), (0, 1))
        run = self.pilot(moved(f"{self.MISMATCH}\n"), epc=epc)
        self.assertEqual((run.status, run.ran(), self.said(run)), (None, ["epc sync"] * 2, []))
        run = self.pilot(moved(""), moved(f"{self.MISMATCH}\n"), epc=epc)
        self.assertEqual((run.status, len(run.waits)), (0, 2))

    def test_epc_autopilot_prints_a_failed_steps_stderr_before_its_failed_line(self) -> None:
        self.advance(fetch=False)
        epc = self.stub_epc(
            "echo 'FAIL tests/test_a.py: detail' >&2; echo 'epc sync: check.commit failed' >&2; exit 1"
        )
        run = self.pilot(epc=epc)
        self.assertEqual(run.failed(), ["failed `epc sync`: epc sync: check.commit failed"])
        self.assertIn("FAIL tests/test_a.py: detail", run.err)

    def test_after_an_upgrade_a_failed_steps_line_gives_the_steps_own_error(self) -> None:
        kit = release_epc(self.ws).parent.parent
        copy = self.ws / launcher.SYNCED
        copy.parent.mkdir(exist_ok=True)
        copy.write_text("v0.9.0\n")
        (self.ws / "bin").mkdir()
        command = shlex.join([sys.executable, "-B", *INSTALLED])
        self.stub_epc(f'PYTHONPATH={shlex.quote(str(kit / "lib"))} exec {command} "$@"', "bin/epc")

        def upgraded(env: Mapping[str, str]) -> dict[str, str]:
            return dict(env, PATH=f"{self.ws / 'bin'}{os.pathsep}{env['PATH']}")

        step = steps.Step(steps.SYNC, "repo", "due", ["worktree", "remove", "nothing"])
        with (
            mock.patch.object(launcher, "KIT", kit),
            mock.patch(f"{__name__}.epc_env", upgraded),
            mock.patch("epicycle.steps.due", return_value=[step]),
        ):
            run = self.pilot()
        (line,) = run.failed()
        self.assertRegex(line, "^failed `epc worktree remove nothing`: epc worktree remove: ")
        self.assertNotIn("`epc sync`", run.err)

    def test_epc_autopilot_prints_a_refusal_no_retry_clears_as_a_line_and_exits(self) -> None:
        refusal = steps.Failure("repo: the workspace refuses; run `epc sync`")
        with mock.patch("epicycle.steps.due", side_effect=refusal):
            run = self.pilot(polls=3)
        self.assertEqual((run.status, run.next), (0, None))
        self.assertIn(f"epc autopilot: {refusal}", run.lines)
        self.assertNotIn("retrying", run.err)

    def test_epc_autopilot_prints_no_failure_of_a_sync_its_next_plan_lacks(self) -> None:
        epc = self.stub_epc(
            f"git -C {self.primary} fetch -q origin\n"
            f"git -C {self.primary} merge -q --ff-only origin/main\n"
            "echo 'epc: lost the race' >&2; exit 1"
        )
        run = self.pilot(lambda: self.advance(fetch=False), epc=epc)
        self.assertNotIn("failed `epc sync`: epc: lost the race", run.lines)
        self.assertIn("failed `epc sync`: epc: lost the race", run.err.splitlines())
        self.assertEqual(run.status, None)

    def test_epc_autopilot_prints_the_failure_of_a_merge_its_next_plan_lacks(self) -> None:
        self.make("feat/x", 12, pull=13)
        sha = self.advance()
        epc = self.stub_epc(
            f'{sys.executable} -B {ROOT / "bin" / "epc"} "$@"\n'
            "echo 'epc: feat/x stays unpushed' >&2; exit 1"
        )
        run = self.pilot(epc=epc)
        self.assertTrue(self.contains("feat/x", sha), run.err)
        self.assertEqual(
            self.said(run),
            ["failed `epc feature merge --clean-only feat/x`: epc: feat/x stays unpushed"],
        )

    def test_epc_autopilot_runs_a_failed_step_due_for_another_reason_again_and_prints_no_failure(
        self,
    ) -> None:
        clone = self.ws / "clone"

        def moved() -> None:
            self.advance(fetch=False)
            git("clone", "-q", str(self.origin()), str(clone), cwd=self.ws)
            self.commit(clone, "chore: later", name="later.txt")

        failed = self.ws / "failed"
        epc = self.stub_epc(
            f"[ -e {failed} ] && exit 0\n: > {failed}\n"
            f"git -C {clone} push -q origin main\necho 'epc: lost the race' >&2; exit 1"
        )
        run = self.pilot(moved, epc=epc)
        self.assertEqual((run.status, run.failed()), (None, []), run.err)
        self.assertIn("epc: lost the race", run.err)
        self.assertEqual(run.ran(), ["epc sync"])


class FailureTest(PilotCase):
    def setUp(self) -> None:
        super().setUp()
        self.make("feat/x", 12, pull=13)
        self.flag = self.ws / "refuse"
        self.flag.write_text("")
        script = self.ws / "failing-epc"
        script.write_text(
            f'#!/bin/sh\nif [ -e {self.flag} ]; then echo "epc: the host refused" >&2; exit 1; fi\n'
        )
        script.chmod(0o755)
        self.epc_command = [str(script)]

    def test_epc_autopilot_prints_a_failed_step_once_with_its_command_and_error_and_exits_and_its_next_run_goes_on_beside_the_failure(
        self,
    ) -> None:
        run = self.pilot(lambda: self.advance(fetch=False), epc=self.epc_command, polls=3)
        self.assertEqual(run.status, 0)
        self.assertEqual(run.failed(), ["failed `epc sync`: epc: the host refused"])
        again = self.pilot(polls=3, epc=self.epc_command)
        self.assertEqual((again.status, again.failed()), (None, []))

    def test_epc_autopilot_runs_a_failed_step_again_once_what_held_for_it_changes(self) -> None:
        self.advance(fetch=False)

        def repaired() -> None:
            self.flag.unlink()
            self.advance(fetch=False)

        run = self.pilot(epc=self.epc_command)
        self.assertEqual(run.failed(), ["failed `epc sync`: epc: the host refused"])
        run = self.pilot(lambda: None, repaired, polls=2, epc=self.epc_command)
        self.assertEqual(run.failed(), [])
        self.assertEqual(run.ran(), ["epc sync"])
        self.assertEqual(run.status, None)

    def test_epc_autopilot_merges_beside_an_assignment_the_host_refuses_and_names_it_once(
        self,
    ) -> None:
        self.host.no_access.add("alice")
        self.host.issue(REPO, 5, "alice", body="## Needs attention\n\n- [ ] Pick a name\n")
        bases = [self.advance()]
        run = self.pilot()
        self.assertEqual((run.status, len(run.failed())), (0, 1), run.lines)
        self.assertIn(f"{REPO}#5", run.failed()[0])
        run = self.pilot(lambda: bases.append(self.advance(fetch=False)))
        self.assertEqual((run.status, run.failed()), (None, []))
        self.assertEqual(run.ran(), ["epc feature merge --clean-only feat/x"] * 2)
        self.assertTrue(all(self.contains("feat/x", base) for base in bases))

    def test_epc_autopilot_merges_into_one_feature_beside_the_failed_merge_into_another(
        self,
    ) -> None:
        self.make("feat/y", 14, pull=15)
        base = self.advance()
        epc = self.stub_epc(
            'case "$*" in *feat/x) echo "epc: refused" >&2; exit 1;; esac\n'
            f'exec {sys.executable} -B {ROOT / "bin" / "epc"} "$@"'
        )
        run = self.pilot(epc=epc)
        self.assertEqual(
            (run.status, run.failed()),
            (0, ["failed `epc feature merge --clean-only feat/x`: epc: refused"]),
        )
        run = self.pilot(epc=epc)
        self.assertEqual(run.failed(), [])
        self.assertEqual(run.ran(), ["epc feature merge --clean-only feat/y"])
        self.assertTrue(self.contains("feat/y", base))


class HoldTest(unittest.TestCase):
    def test_a_clean_merge_waits_for_the_orchestrators_draft_mark_continue_and_conflict(
        self,
    ) -> None:
        held = {steps.DRAFT, steps.MARK, steps.CONTINUE, steps.CONFLICT}
        ws = layout.Workspace(Path(), {})
        pilot = autopilot.Autopilot(ws, mock.Mock(), io.StringIO(), io.StringIO(), [])
        for kind in range(steps.SYNC, steps.START + 1):
            for owned in (True, False):
                for item in ("feat/x", "feat/y"):
                    with self.subTest(kind=kind, owned=owned, item=item):
                        step = steps.Step(kind, "feat/x", "due", [], owned)
                        clean = steps.Step(steps.CLEAN, item, "due", ["feature", "merge"])
                        waits = owned and kind in held
                        self.assertEqual(pilot.runnable([clean, step]) is not clean, waits)


class StateTest(PilotCase):
    def test_epc_autopilot_runs_no_step_from_a_plan_that_leaves_the_host_unread_notes_the_error_once_and_plans_again_at_the_next_poll(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.advance(fetch=False)
        self.host.end_tasks(REPO, 12)
        self.epic(("repo", 12))
        # The plan alone reads an epic's sub-issues.
        subs = f"/repos/{REPO}/issues/33/sub_issues"
        self.host.deny(subs, 500)
        run = self.pilot(lambda: None, lambda: self.host.deny(subs, None), polls=2)
        self.assertEqual(run.err.count("epc autopilot: retrying:"), 1, run.err)
        self.assertNotIn("run `epc next` again", run.err)
        self.assertEqual(run.ran(), ["epc sync", "epc feature merge --clean-only feat/x"])

    def test_epc_autopilot_ends_at_the_third_plan_in_a_row_that_leaves_origin_unread(self) -> None:
        self.make("feat/x", 12, pull=13)
        url = git("remote", "get-url", "origin", cwd=self.primary)

        def origin(to: str) -> Callable[[], object]:
            return lambda: git("remote", "set-url", "origin", to, cwd=self.primary)

        gone, back = origin(str(self.ws / "gone.git")), origin(url)
        with self.subTest("origin answers again before the third plan, twice"):
            run = self.pilot(gone, lambda: None, back, gone, lambda: None, back)
            self.assertEqual((run.status, self.said(run)), (None, []), run.err)
            self.assertIn("retrying: cannot read", run.err)
        with self.subTest("origin stays away"):
            run = self.pilot(gone, polls=5)
            self.assertEqual((run.status, run.waits), (0, [30] * 3), run.err)
            (line,) = self.said(run)
            self.assertTrue(line.startswith("epc autopilot: cannot read "), line)

    def test_epc_autopilot_plans_for_a_commit_on_a_feature_branch_and_a_new_task_not_for_its_commits(
        self,
    ) -> None:
        checkout, _ = self.make("feat/x", 12)
        self.epc("task", "start", "repo#12.1", "feat/x")
        tree = self.ws / ".tasks/feat/x/repo-12.1/repo"
        pilot = autopilot.Autopilot(
            config.load_workspace(self.ws), mock.Mock(), io.StringIO(), io.StringIO(), []
        )
        for name, change, moves in (
            ("a task's commit", lambda: self.commit(tree, "feat: a step"), False),
            ("a feature's commit", lambda: self.commit(checkout, "feat: a merge"), True),
            (
                "a new task branch",
                lambda: git("branch", "task/feat/x/repo-12.2", cwd=self.primary),
                True,
            ),
            (
                "a removed worktree",
                lambda: git("worktree", "remove", "--force", str(tree), cwd=self.primary),
                True,
            ),
        ):
            with self.subTest(name):
                pilot.branch_tips = pilot.read_branch_tips()
                change()
                self.assertEqual(pilot.branches_moved(), moves)

    def test_epc_autopilot_waits_out_a_limit_its_plan_meets_and_ends_on_a_403_without_one(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        pulls = f"/repos/{REPO}/pulls"

        def denied(headers: dict[str, str]) -> None:
            self.advance(fetch=False)
            self.host.deny(pulls, headers=headers)

        run = self.pilot(
            lambda: denied({"Retry-After": "120"}), lambda: self.host.deny(pulls, None)
        )
        self.assertEqual((run.status, run.waits[:2]), (None, [30, 120]), run.err)
        run = self.pilot(lambda: denied({}))
        self.assertEqual((run.status, run.waits), (0, [30]), run.err)

    def test_epc_autopilot_says_a_limit_once_for_its_plan_and_its_poll_naming_no_rerun(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        reset = datetime.datetime.strptime(at(20), "%Y-%m-%dT%H:%M:%S%z").timestamp()
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(reset))}
        self.epic(("repo", 12))
        # The plan alone reads an epic's sub-issues; the poll reads the issues.
        paths = [f"/repos/{REPO}/issues/33/sub_issues", f"/repos/{REPO}/issues"]

        def planned() -> None:
            self.advance(fetch=False)
            self.host.deny(paths[0], headers=headers)

        def polled() -> None:
            self.host.deny(paths[0], None)
            self.host.deny(paths[1], headers=headers)

        run = self.pilot(planned, polled, lambda: self.host.deny(paths[1], None))
        self.assertGreater(run.waits[1], 30, run.err)
        self.assertGreater(run.waits[2], 30, run.err)
        self.assertEqual(run.err.count("retrying:"), 1, run.err)
        self.assertNotIn("epc next", run.err)

    def test_epc_autopilot_prints_its_steps_lines_where_its_plan_meets_a_refused_token(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.advance(fetch=False)
        path = f"/repos/{REPO}/pulls"
        self.host.server.posts["/stub/deny"] = lambda data: (200, self.host.deny(path, 401) or {})
        lines = [
            "owner/repo#33 closed: every feature of it merged",
            "feat/x: differs; run `epc feature start feat/x`",
        ]
        printed = "".join(f"echo '{line}'\n" for line in lines)
        deny = (
            "import urllib.request as r; "
            "r.build_opener(r.ProxyHandler({})).open("
            f"{self.host.url + '/stub/deny'!r}, b'{{}}')"
        )
        epc = self.stub_epc(f"{printed}{shlex.join([sys.executable, '-c', deny])}; exit 1")
        run = self.pilot(epc=epc)
        self.assertEqual((run.status, run.waits), (0, []), run.err)
        self.assertLessEqual({*lines, "failed `epc sync`: exited 1"}, set(run.lines))
        self.assertTrue(any("gh auth login" in line or "app's ID" in line for line in run.lines))

    def test_epc_autopilot_exits_1_in_one_line_where_the_host_refuses_its_token(self) -> None:
        self.make("feat/x", 12, pull=13)
        self.host.deny(f"/repos/{REPO}/issues", 401, "Bad credentials")
        self.host.deny(f"/repos/{REPO}/pulls", 401, "Bad credentials")
        run = self.pilot()
        self.assertEqual((run.status, run.lines), (1, []))
        self.assertEqual(len(run.err.splitlines()), 1, run.err)
        self.assertTrue(run.err.startswith("epc autopilot: "), run.err)

    def test_epc_autopilot_plans_again_after_a_change_by_the_workspaces_own_bot_printing_no_watch_line_for_it(
        self,
    ) -> None:
        asks = "## Needs attention\n\n- [ ] **question.** Which one?"

        def own() -> None:
            self.host.issue(REPO, 14, BOT, body=f"- Owner: `{NAME}`\n\n{asks}")

        def another() -> None:
            self.host.issue(REPO, 16, BOT, body=asks)

        run = self.pilot(own, lambda: None, another, polls=2)
        self.assertEqual((run.status, run.ran()), (None, ["epc sync"] * 2))
        self.assertEqual(self.said(run), [])

    def test_epc_autopilot_plans_once_for_a_change_in_the_poll_that_first_lists_it(self) -> None:
        self.make("feat/x", 12, pull=13)
        planned, plan = [], autopilot.Autopilot.plan

        def counted(pilot: autopilot.Autopilot) -> object:
            planned.append(self.host.now)
            return plan(pilot)

        # Dated 10 seconds before the first poll, which the next poll lists again.
        with mock.patch.object(autopilot.Autopilot, "plan", counted):
            self.pilot(
                lambda: self.host.edit(REPO, 13, at(50 / 60), BOT, body="- Closes #12\n\nEdited.\n")
            )
            self.assertEqual(planned, [T0, at(1)])
            # With --since, the watch's first lists hold the change.
            planned.clear()
            self.host.edit(REPO, 13, at(-10 / 60), BOT, body="- Closes #12\n\nAgain.\n")
            self.pilot(since=at(-30))
        self.assertEqual(planned, [T0])

    def test_epc_autopilot_plans_again_once_a_branch_moved_on_origin_while_no_item_changed(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        sha = []
        run = self.pilot(lambda: sha.append(self.advance(fetch=False)), polls=2)
        self.assertEqual(run.ran(), ["epc sync", "epc feature merge --clean-only feat/x"])
        self.assertTrue(self.contains("feat/x", sha[0]))

    def test_a_second_epc_autopilot_in_a_workspace_refuses_in_one_line_naming_epc_watch_and_one_in_another_workspace_runs(
        self,
    ) -> None:
        self.since_file().write_text(f"{BEFORE}\n")
        other = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(other)])
        with autopilot.alone(self.ws):
            run = self.epc("autopilot", ok=False)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
            self.assertIn("epc watch", run.stderr)
            with autopilot.alone(other):
                pass
        self.assertEqual(self.kept(), BEFORE)

    def test_an_autopilot_starting_while_epc_next_probes_its_lock_runs(self) -> None:
        with autopilot.alone(self.ws):
            pass
        probe = open(self.ws / ".epicycle" / autopilot.LOCK)
        self.addCleanup(probe.close)
        fcntl.flock(probe, fcntl.LOCK_SH)
        with mock.patch("time.sleep", lambda seconds: probe.close()), autopilot.alone(self.ws):
            self.assertTrue(probe.closed)
            self.assertTrue(autopilot.running(self.ws))

    def test_epc_autopilot_keeps_running_after_a_sync_removes_the_folder_it_was_started_in(
        self,
    ) -> None:
        checkout, _ = self.make("feat/x", 12, pull=13)
        self.merged_origin()
        self.host.edit(REPO, 13, merged=True)
        self.host.edit(REPO, 12, state="closed")
        run = self.pilot(cwd=checkout, polls=2)
        self.assertEqual((run.status, run.ran()), (None, ["epc sync"]))
        self.assertFalse(checkout.exists())

    def test_epc_autopilot_interrupted_before_the_watch_began_names_the_command_to_run_again(
        self,
    ) -> None:
        def interrupt(*args: object) -> None:
            signal.raise_signal(signal.SIGINT)

        with mock.patch.object(watch.Watch, "snapshot", interrupt):
            run = self.pilot(since=BEFORE)
        self.assertEqual(run.status, 0)
        self.assertIn("`epc autopilot`", run.lines[-1])
        self.assertEqual(self.kept(), BEFORE)

    def test_epc_autopilot_passes_a_sigterm_that_arrives_as_the_step_starts_to_the_step(
        self,
    ) -> None:
        self.advance(fetch=False)
        started, stopped = self.ws / "started", self.ws / "stopped"
        script = self.ws / "slow-epc"
        script.write_text(
            f"#!/bin/sh\ntrap 'echo term > {stopped}; exit 0' TERM\necho up > {started}\n"
            "n=0; while [ $n -lt 600 ]; do sleep 0.1; n=$((n + 1)); done\n"
        )
        script.chmod(0o755)
        popen = subprocess.Popen

        def start_then_terminate(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
            proc = popen(*args, **kwargs)
            if args[0][0] != str(script):
                return proc
            self.await_file(started)
            os.kill(os.getpid(), signal.SIGTERM)
            return proc

        with mock.patch("subprocess.Popen", start_then_terminate):
            run = self.pilot(epc=[str(script)])
        self.assertEqual((run.status, run.next), (0, None))
        self.assertTrue(stopped.exists())

    def test_epc_autopilot_stopped_during_a_step_prints_the_steps_lines(self) -> None:
        self.advance(fetch=False)
        started = self.ws / "started"
        epc = self.stub_epc(
            f"trap 'exit 1' TERM HUP\necho '{LinesTest.MISMATCH}'\n: > {started}\n"
            "n=0; while [ $n -lt 600 ]; do sleep 0.1; n=$((n + 1)); done"
        )
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number.name):
                started.unlink(missing_ok=True)
                unstarted: list[AssertionError] = []

                def stop(number: int = number, unstarted: list[AssertionError] = unstarted) -> None:
                    try:
                        self.await_file(started)
                    except AssertionError as error:
                        unstarted.append(error)
                    os.kill(os.getpid(), number)

                # A signal that the autopilot leaves alone does not end the test run.
                self.addCleanup(signal.signal, number, signal.getsignal(number))
                signal.signal(number, lambda *_: None)
                threading.Thread(target=stop, daemon=True).start()
                run = self.pilot(epc=epc)
                self.assertEqual(unstarted, [])
                self.assertEqual((run.status, run.lines), (0, [LinesTest.MISMATCH]))

    def test_epc_autopilot_leaves_a_sighup_ignored_that_its_caller_ignored(self) -> None:
        self.addCleanup(signal.signal, signal.SIGHUP, signal.getsignal(signal.SIGHUP))
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        run = self.pilot(lambda: os.kill(os.getpid(), signal.SIGHUP))
        self.assertEqual((run.status, run.lines), (None, []))

    def test_epc_autopilot_stopped_twice_after_a_step_prints_the_steps_lines(
        self,
    ) -> None:
        self.advance(fetch=False)
        stepped, due = self.ws / "stepped", steps.due

        def interrupted(*args: Any) -> list[steps.Step]:
            if stepped.exists():
                os.kill(os.getpid(), signal.SIGTERM)
            return due(*args)

        print_held = autopilot.Autopilot.print_held

        def again(pilot: autopilot.Autopilot) -> None:
            if stepped.exists():
                os.kill(os.getpid(), signal.SIGINT)
            print_held(pilot)

        with (
            mock.patch("epicycle.steps.due", interrupted),
            mock.patch.object(autopilot.Autopilot, "print_held", again),
        ):
            run = self.pilot(epc=self.stub_epc(f"echo '{LinesTest.MISMATCH}'; : > {stepped}"))
        self.assertEqual((run.status, run.ran()), (0, ["epc sync"]))
        self.assertEqual(run.lines[1:], [LinesTest.MISMATCH])

    def test_epc_autopilot_stopped_as_it_prints_a_line_still_prints_the_line(self) -> None:
        self.advance(fetch=False)
        say, sent = autopilot.Autopilot.say, []

        def interrupted(pilot: autopilot.Autopilot, text: str) -> None:
            if text == LinesTest.MISMATCH and not sent:
                sent.append(text)
                os.kill(os.getpid(), signal.SIGTERM)
            say(pilot, text)

        with mock.patch.object(autopilot.Autopilot, "say", interrupted):
            run = self.pilot(epc=self.stub_epc(f"echo '{LinesTest.MISMATCH}'"))
        self.assertEqual((run.status, run.lines[1:]), (0, [LinesTest.MISMATCH]))

    def test_epc_autopilot_stopped_before_it_prints_a_change_keeps_a_time_before_the_change(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        poll = watch.Watch.poll

        def interrupted(watching: watch.Watch) -> list[str]:
            lines = poll(watching)
            if lines:
                os.kill(os.getpid(), signal.SIGTERM)
            return lines

        with mock.patch.object(watch.Watch, "poll", interrupted):
            run = self.pilot(lambda: self.host.edit(REPO, 13, assignees=["alice"]))
        self.assertEqual((run.status, self.said(run)), (0, []))
        self.assertLess(self.kept(), at(0.5))

    def test_epc_autopilot_ended_by_an_error_prints_the_steps_lines_and_its_failure(
        self,
    ) -> None:
        self.advance(fetch=False)
        broken = " ".join(
            shlex.quote(str(folder / "epicycle.json")) for folder in (self.ws, self.primary)
        )
        epc = self.stub_epc(
            f"echo '{LinesTest.MISMATCH}'\nfor f in {broken}; do echo no >$f; done\nexit 1"
        )
        kept = []
        with self.assertRaises(ConfigError):
            self.pilot(epc=epc, keep=kept)
        lines = kept[0].out.getvalue().splitlines()
        self.assertEqual(lines, [LinesTest.MISMATCH, "failed `epc sync`: exited 1"])

    def test_epc_autopilot_outside_a_workspace_refuses_in_one_line(self) -> None:
        empty = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(empty)])
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "autopilot"],
            cwd=empty,
            env=epc_env({**ENV, **self.host.env()}),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)


class TwoRepoTest(PilotCase):
    repos = ("repo", "lib")

    def test_epc_autopilot_watches_the_other_repos_while_one_answers_404_and_ends_with_the_error(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        self.make("feat/y", 14, pull=15, repo="lib")
        for listed in ("issues", "pulls"):
            self.host.deny(f"/repos/owner/lib/{listed}", 404)

        def assign() -> None:
            self.host.edit(REPO, 13, assignees=["alice"])
            self.host.event(REPO, 13, "assigned", actor="alice", assignee="alice")

        kept: list[autopilot.Autopilot] = []
        # The steps it prints last need every repo.
        with self.assertRaisesRegex(Failure, "run `epc next` again"):
            self.pilot(lambda: None, assign, keep=kept)
        out, err = kept[0].out, kept[0].err
        assert isinstance(out, io.StringIO) and isinstance(err, io.StringIO)
        self.assertEqual(out.getvalue(), "owner/repo#13 pr draft: assignees alice\n")
        self.assertEqual(err.getvalue().count("retrying:"), 1, err.getvalue())

    def test_a_repo_that_refuses_its_reads_is_named_with_its_fix_also_without_a_feature_in_it(
        self,
    ) -> None:
        self.make("feat/x", 12, pull=13)
        config_file = self.ws / "epicycle.json"
        wanted = ("cannot read lib: ", "owner/lib", "repos.lib.remotes.origin", str(config_file))
        # The plan ends the run at a 404, the watch's first read at a 403.
        for status, exits in ((404, 0), (403, 1)):
            with self.subTest(status):
                for path in ("", "/issues", "/pulls"):
                    self.host.deny(f"/repos/owner/lib{path}", status)
                run = self.pilot()
                self.assertEqual((run.status, run.waits), (exits, []), run.err)
                said = "\n".join(run.lines) if status == 404 else run.err
                line = said[said.index("epc autopilot: cannot read lib") :].splitlines()[0]
                refusal = self.epc("next", ok=False).stderr
                for part in wanted:
                    self.assertIn(part, line)
                    self.assertIn(part, refusal)
                self.assertNotIn("again", line + refusal)
        data = json.loads(config_file.read_text())
        del data["repos"]["lib"]
        config_file.write_text(json.dumps(data))
        self.epc("next")


class OneRepoTest(PilotCase):
    def test_epc_autopilot_names_the_fix_where_the_only_repo_refuses_its_reads(self) -> None:
        for path in ("", "/issues", "/pulls"):
            self.host.deny(f"/repos/{REPO}{path}", 404)
        run = self.pilot()
        self.assertEqual((run.status, run.waits), (1, []), run.err)
        self.assertIn("epc autopilot: cannot read repo: ", run.err)
        self.assertIn("repos.repo.remotes.origin", run.err)


class WaitingCase(PilotCase):
    def waiting(
        self, merged: bool = True, number: int = 15, message: str = "feat: b"
    ) -> tuple[Path, str]:
        """feat/a's ready PR 13 and feat/b's draft PR number, checked and reviewed,
        whose branch merged feat/a's head or, with merged False, started from feat/a's head;
        message is its own commit's.
        Returns (feat/b's worktree, its head)."""
        self.host.feature(REPO, 14, "feat/b", owner=NAME)
        _, first = self.make("feat/a", 12, pull=13, draft=False)
        self.epc("feature", "start", "feat/b", "--repo", "repo", "--peers", "none")
        checkout = self.ws / "feat/b" / "repo"
        if merged:
            self.commit(checkout, message, name="b.txt")
            git("merge", "-q", "--no-ff", "-m", "Merge", first, cwd=checkout)
        else:
            git("merge", "-q", "--ff-only", first, cwd=checkout)
            self.commit(checkout, message, name="b.txt")
        git("push", "-q", "-u", "origin", "feat/b", cwd=checkout)
        head = git("rev-parse", "HEAD", cwd=checkout)
        self.host.pull(
            REPO,
            number,
            "alice",
            head="feat/b",
            draft=True,
            sha=head,
            body="- Closes #14",
        )
        git("config", "branch.feat/b.epc-checked", head, cwd=self.primary)
        self.host.review_record(REPO, 14, head)
        return checkout, head

    def waiting_body(self) -> str:
        return self.host.answers["/repos/owner/repo/issues/14"]["body"]

    def draft(self, number: int = 15) -> bool:
        return self.host.pulls[REPO][number]["draft"]

    def land_first(self, method: str, then: str = "") -> None:
        """Merges feat/a into origin's main as PR 13, by method (hoststub.land),
        then pushes a commit of the shell command then."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", str(self.origin()), str(scratch), cwd=self.ws)
        landed = land(git, scratch, "origin/feat/a", method, "feat: a (#13)")
        git("push", "-q", "origin", "origin/feat/a:refs/pull/13/head", cwd=scratch)
        if then:
            subprocess.run(then, shell=True, cwd=scratch, check=True)
            git("add", "-A", cwd=scratch)
            git("commit", "-qm", "chore: move", cwd=scratch)
        git("push", "-q", "origin", "main", cwd=scratch)
        self.host.edit(REPO, 13, "2999-01-01T00:00:00Z", merged=True, merge_commit_sha=landed)

    def merge_first(self) -> None:
        self.land_first("merge")


class WaitingTest(WaitingCase):
    def test_epc_pr_ready_leaves_a_pr_holding_another_prs_commits_a_draft_naming_it_and_autopilot_marks_it_after_that_merge_its_base_set_again_first(
        self,
    ) -> None:
        _, head = self.waiting()
        # A PR by an author outside the core trust level holds nothing back.
        self.host.permission(REPO, "mallory", "read")
        self.host.pull(REPO, 11, "mallory", head="feat/b", sha=head)
        with self.subTest("the PR waits"):
            self.assertIn("owner/repo#13", self.epc("pr", "ready", "15").stdout)
            self.assertTrue(self.draft())
            self.assertIn("- Ready once #13 merges", self.waiting_body())
        with self.subTest("the PR it waits for does not"):
            self.host.pulls[REPO][13]["draft"] = True
            self.epc("pr", "ready", "13")
            self.assertFalse(self.draft(13))
        with self.subTest("no clean move changes the checked head while it waits"):
            self.advance()
            self.epc("sync")
            self.assertNotIn("epc feature merge --clean-only feat/b", self.commands(self.next()))
        run = self.pilot(self.merge_first)
        with self.subTest("marked ready after the merge"):
            self.assertEqual(run.ran()[-2:], ["epc sync", "epc pr ready 15"], run.err)
            self.assertFalse(self.draft())
            self.assertNotIn("Ready once", self.waiting_body())
            self.assertEqual(git("rev-parse", "feat/b", cwd=self.primary), head)
            self.assertIn(("/repos/owner/repo/pulls/15", {"base": "main"}), self.host.writes)

    def test_epc_autopilot_goes_on_where_a_waiting_line_names_a_missing_issue(self) -> None:
        self.waiting()
        text = self.waiting_body() + "\n\n## Needs attention\n\n- Ready once #999 merges"
        self.host.edit(REPO, 14, body=text)
        run = self.pilot()
        self.assertIsNone(run.status, run.lines)
        self.assertIn("issues/999", run.err)

    def test_epc_pr_ready_refused_a_write_keeps_the_waiting_line_and_epc_next_names_it_again(
        self,
    ) -> None:
        self.waiting()
        self.epc("pr", "ready", "15")
        self.merge_first()
        self.epc("sync")
        self.host.refuse("/graphql")
        self.assertEqual(self.epc("pr", "ready", "15", ok=False).returncode, 1)
        self.host.refuse("/graphql", None)
        self.assertTrue(self.draft())
        self.assertIn("- Ready once #13 merges", self.waiting_body())
        self.assertIn("epc pr ready 15", self.commands())

    def test_epc_pr_ready_after_the_awaited_merge_refuses_until_epc_sync_sets_the_base_again(
        self,
    ) -> None:
        self.waiting()
        self.merge_first()
        refused = self.epc("pr", "ready", "15", ok=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("`epc sync`", refused.stderr)
        self.assertTrue(self.draft())
        self.assertNotIn("Ready once", self.waiting_body())
        self.epc("sync")
        self.epc("pr", "ready", "15")
        self.assertFalse(self.draft())

    def test_epc_pr_ready_without_the_feature_worktree_names_its_add_before_epc_sync(
        self,
    ) -> None:
        self.waiting()
        self.merge_first()
        git("worktree", "remove", str(self.ws / "feat/b" / "repo"), cwd=self.primary)
        refused = self.epc("pr", "ready", "15", ok=False)
        self.assertRegex(refused.stderr, "`epc feature start feat/b`.*`epc sync`")
        self.epc("feature", "start", "feat/b", "--repo", "repo", "--peers", "none")
        self.epc("sync")
        self.epc("pr", "ready", "15")
        self.assertFalse(self.draft())

    def test_epc_next_leaves_a_head_the_primary_lacks_unfetched_and_its_prs_gates_to_the_sync(
        self,
    ) -> None:
        self.waiting()
        self.epc("pr", "ready", "15")
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", "-b", "feat/a", str(self.origin()), str(scratch), cwd=self.ws)
        pushed = self.commit(scratch, "feat: more", name="more.txt")
        git("push", "-q", "origin", "feat/a", cwd=scratch)
        self.host.pulls[REPO][13]["head"]["sha"] = pushed
        self.host.commit(REPO, pushed, BEFORE)
        commands = self.commands()
        self.assertIn("epc sync", commands)
        self.assertNotIn("epc pr draft 13", commands)
        self.assertNotIn("epc pr ready 15", commands)
        self.assertNotIn("epc pr draft 15", commands)
        self.assertFalse(has_ref(self.primary, f"{pushed}^{{commit}}"))

    def test_epc_next_names_the_sync_alone_for_a_ready_pr_whose_pushed_head_the_primary_lacks(
        self,
    ) -> None:
        self.make("feat/a", 12, pull=13, draft=False)
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", "-b", "feat/a", str(self.origin()), str(scratch), cwd=self.ws)
        pushed = self.commit(scratch, "feat: more", name="more.txt")
        git("push", "-q", "origin", "feat/a", cwd=scratch)
        self.host.pulls[REPO][13]["head"]["sha"] = pushed
        self.host.commit(REPO, pushed, BEFORE)
        self.assertEqual(self.commands(), ["epc sync"])

    def test_epc_next_names_a_view_for_a_waiting_pr_whose_merged_base_pr_left_it_stacked(
        self,
    ) -> None:
        self.waiting()
        head = self.host.base_head(REPO, "feat/a")
        self.host.pulls[REPO][15]["base"].update(ref="feat/a", sha=head)
        self.epc("pr", "ready", "15")
        # A commit past the merged PR keeps the branch a base.
        self.commit(self.ws / "feat/a" / "repo", "feat: more", name="more.txt")
        self.merge_first()
        self.epc("sync")
        commands = self.commands()
        self.assertIn("epc pr view 15", commands)
        self.assertNotIn("epc pr draft 15", commands)

    def test_epc_autopilot_marks_a_waiting_pr_once_it_holds_no_open_pr_whatever_number_its_line_names(
        self,
    ) -> None:
        self.waiting()
        self.make("feat/c", 16, pull=17)
        self.epc("pr", "ready", "15")
        self.host.edit(REPO, 14, body=self.waiting_body().replace("#13 merges", "#17 merges"))
        with self.subTest("it holds #13"):
            self.assertNotIn("epc pr ready 15", self.commands())
        run = self.pilot(self.merge_first)
        with self.subTest("#13 merged, #17 open"):
            self.assertIn("epc pr ready 15", run.ran(), run.err)
            self.assertFalse(self.draft())

    def test_epc_autopilot_ends_on_a_refused_base_write_naming_the_pr(self) -> None:
        self.waiting()
        self.epc("pr", "ready", "15")
        self.host.refuse("/repos/owner/repo/pulls/15", 403)

        def merged_and_fetched() -> None:
            self.merge_first()
            git("fetch", "-q", "origin", cwd=self.primary)
            git("merge", "-q", "--ff-only", "origin/main", cwd=self.primary)
            git("worktree", "remove", str(self.ws / "feat/a" / "repo"), cwd=self.primary)

        # With the merge fetched and no folder to remove, the stale base alone calls for the sync.
        run = self.pilot(merged_and_fetched)
        self.assertEqual(run.status, 0, run.err)
        (line,) = [line for line in run.lines if line.startswith("owner/repo#15: ")]
        self.assertIn("`gh api -X PATCH repos/owner/repo/pulls/15 -f base=main`", line)
        self.assertTrue(self.draft())
        self.assertNotIn("epc pr ready 15", self.commands())

    def test_of_two_diverged_prs_holding_each_others_commits_only_the_higher_numbered_one_waits(
        self,
    ) -> None:
        self.waiting(merged=False)
        first = self.ws / "feat/a" / "repo"
        moved = self.commit(first, "feat: more", name="more.txt")
        git("push", "-q", "origin", "feat/a", cwd=first)
        self.host.pulls[REPO][13]["head"]["sha"] = moved
        self.host.pulls[REPO][13]["draft"] = True
        self.host.commit(REPO, moved, BEFORE)
        git("config", "branch.feat/a.epc-checked", moved, cwd=self.primary)
        self.host.review_record(REPO, 12, moved)
        self.epc("pr", "ready", "15")
        self.epc("pr", "ready", "13")
        self.assertEqual((self.draft(13), self.draft()), (False, True))

    def test_a_lower_numbered_pr_descending_from_another_prs_head_waits_for_it(self) -> None:
        self.waiting(merged=False, number=9)
        self.host.pulls[REPO][13]["draft"] = True
        self.epc("pr", "ready", "9")
        self.epc("pr", "ready", "13")
        self.assertEqual((self.draft(13), self.draft(9)), (False, True))

    def test_epc_next_tells_the_orchestrator_of_a_waiting_pr_whose_awaited_pr_closed_unmerged(
        self,
    ) -> None:
        self.waiting()
        self.epc("pr", "ready", "15")
        self.host.edit(REPO, 13, state="closed")
        self.epc("sync")
        line = next(line for line in self.next() if line.endswith("run `epc pr view 15`"))
        self.assertIn("owner/repo#13", line)

    def test_a_step_that_a_due_fetch_hides_does_not_end_the_autopilot_again(self) -> None:
        self.waiting()
        self.epc("pr", "ready", "15")
        self.host.edit(REPO, 13, state="closed")
        self.pilot()
        for hour in (1, 2):
            self.advance(fetch=False)
            self.assertFalse(any("run `epc pr view 15`" in line for line in self.next()))
            run = self.pilot(start=at(60 * hour))
            self.assertEqual((run.status, run.ran()), (None, ["epc sync"]), run.next)
            self.assertTrue(any("run `epc pr view 15`" in line for line in self.next()))

    def test_a_waiting_pr_does_not_hold_back_the_clean_merges_of_the_drafts_behind_it(
        self,
    ) -> None:
        self.waiting()
        self.make("feat/c", 16, pull=17)
        self.epic(("repo", 12), ("repo", 14), ("repo", 16))
        self.epc("pr", "ready", "15")
        self.advance()
        self.epc("sync")
        self.assertIn("epc feature merge --clean-only feat/c", self.commands())

    def test_epc_pr_draft_of_a_waiting_pr_removes_its_waiting_line(self) -> None:
        self.waiting()
        self.epc("pr", "ready", "15")
        self.epc("pr", "draft", "15")
        self.assertNotIn("Ready once", self.waiting_body())
        self.merge_first()
        self.epc("sync")
        self.assertNotIn("epc pr ready 15", self.commands())

    def test_epc_autopilot_leaves_a_waiting_pr_a_draft_where_its_head_changed_a_gate_refuses_or_the_line_is_missing(
        self,
    ) -> None:
        checkout, head = self.waiting()
        self.epc("pr", "ready", "15")
        waiting = self.waiting_body()
        question = waiting.replace("- Ready once", "- [ ] **q.** Which?\n\n- Ready once")
        with self.subTest("a gate refuses before the merge"):
            self.host.edit(REPO, 14, body=question)
            self.assertIn("epc pr draft 15", self.commands())
            self.host.edit(REPO, 14, body=waiting)
            self.assertNotIn("epc pr draft 15", self.commands())
        self.merge_first()
        self.epc("sync")
        ready = "epc pr ready 15"
        self.assertIn(ready, self.commands())
        cases = (
            ("the line is missing", waiting.replace("- Ready once #13 merges", "")),
            ("a gate refuses", question),
        )
        for name, text in cases:
            with self.subTest(name):
                self.host.edit(REPO, 14, body=text)
                commands = self.commands()
                self.assertNotIn(ready, commands)
                self.assertEqual("epc pr draft 15" in commands, name == "a gate refuses")
        with self.subTest("the head changed"):
            self.host.edit(REPO, 14, body=waiting)
            moved = self.commit(checkout, "feat: more", name="more.txt")
            git("push", "-q", "origin", "feat/b", cwd=checkout)
            self.host.pulls[REPO][15]["head"]["sha"] = moved
            self.host.commit(REPO, moved, BEFORE)
            self.assertNotIn(ready, self.commands())


class HostChecksTest(WaitingCase):
    """feat/b's draft PR 15, reviewed, in a repo that names no check.feature and has a workflow."""

    def setUp(self) -> None:
        super().setUp()
        self.checkout, _ = self.make("feat/b", 14)
        (self.checkout / "epicycle.json").write_text('{"check": "true"}')
        workflow = self.checkout / ".github" / "workflows" / "ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("on: pull_request\n")
        git("add", ".github", cwd=self.checkout)
        self.sha = self.commit(self.checkout, "chore: name the check", name="b.txt")
        git("push", "-q", "origin", "feat/b", cwd=self.checkout)
        self.pr("feat/b", 14, 15, True, self.sha, owner=NAME)
        self.judged(self.sha, T0)

    def judged(self, sha: str, time: str) -> None:
        """Makes sha the PR's head, pushed at time, with a finished workflow and no check."""
        self.sha = sha
        self.host.commit(REPO, sha, time, workflows=["ci.yml"])
        self.host.pulls[REPO][15]["head"]["sha"] = sha
        self.host.review_record(REPO, 14, sha)
        status = self.host.answers[f"/repos/{REPO}/commits/{sha}/status"]
        self.host.answers[f"/repos/{REPO}/commits/feat%2Fb/status"] = status
        self.host.workflow_run(REPO, sha, 1, 7, 1, "pull_request", "feat/b")
        self.host.workflow_runs[-1].update(name="ci", status="completed", conclusion="success")

    def check_run(self, status: str, conclusion: str = "success") -> None:
        self.host.check_run(REPO, self.sha, "tests", status, conclusion, BEFORE, suite=1)

    def text(self) -> str:
        return self.host.issues[REPO][14]["body"]

    def test_epc_pr_ready_marks_a_draft_whose_check_runs_and_refuses_one_whose_check_failed(
        self,
    ) -> None:
        self.check_run("completed", "failure")
        refused = self.epc("pr", "ready", "15", ok=False)
        self.assertIn("tests failure", refused.stderr)
        self.assertTrue(self.draft())
        self.check_run("in_progress")
        self.epc("pr", "ready", "15")
        self.assertFalse(self.draft())
        self.assertNotIn("Ready once", self.text())

    def test_epc_pr_ready_refuses_a_head_without_a_check_after_ten_minutes_until_a_local_pass(
        self,
    ) -> None:
        self.host.now = at(11)
        refused = self.epc("pr", "ready", "15", ok=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("`epc feature check feat/b`", refused.stderr)
        self.assertTrue(self.draft())
        self.epc("feature", "check", "feat/b")
        self.epc("pr", "ready", "15")
        self.assertFalse(self.draft())

    def test_epc_autopilot_marks_a_draft_after_the_merge_it_waits_for_while_its_check_runs(
        self,
    ) -> None:
        git("push", "-q", "origin", "HEAD^:refs/heads/feat/a", cwd=self.checkout)
        first = git("rev-parse", "HEAD^", cwd=self.checkout)
        self.host.feature(REPO, 12, "feat/a", pull=13, draft=False, sha=first, owner=NAME)
        self.check_run("in_progress")
        self.epc("pr", "ready", "15")
        self.assertTrue(self.draft())
        self.assertIn("- Ready once #13 merges", self.text())
        self.merge_first()
        run = self.pilot()
        self.assertIn("epc pr ready 15", run.ran(), run.err)
        self.assertFalse(self.draft())
        self.assertNotIn("Ready once", self.text())

    def test_epc_autopilot_returns_a_ready_pr_to_draft_and_ends_once_its_check_fails(self) -> None:
        self.check_run("in_progress")
        self.epc("pr", "ready", "15")
        run = self.pilot(lambda: self.check_run("completed", "failure"))
        self.assertEqual((run.status, run.ran()), (0, ["epc pr draft 15"]), run.err)
        self.assertTrue(self.draft())

    def test_epc_autopilot_returns_a_ready_pr_to_draft_and_ends_once_no_check_started(self) -> None:
        # The ten minutes count from the PR's opening, later than the commit.
        self.judged(self.sha, at(-30))
        self.host.edit(REPO, 15, created_at=at(-7))
        self.epc("pr", "ready", "15")
        with mock.patch.object(steps, "due", wraps=steps.due) as due:
            run = self.pilot(polls=8)
        self.assertEqual((run.status, run.ran()), (0, ["epc pr draft 15"]), run.err)
        self.assertTrue(self.draft())
        (line,) = [line for line in run.lines if line.startswith("ran ")]
        self.assertIn("epc feature check feat/b", line)
        # The start, the end of the ten minutes, the end of the step and the steps printed last.
        self.assertEqual(due.call_count, 4)

    def workflow(self, suite: int, number: int, name: str, **state: object) -> None:
        """A run of the workflow numbered number on the PR's head, whose checks are in suite."""
        self.host.workflow_run(REPO, self.sha, suite, number, suite, "pull_request", "feat/b")
        self.host.workflow_runs[-1].update(name=name, **state)

    def test_epc_autopilot_returns_a_ready_pr_to_draft_once_a_workflow_run_without_a_check_fails(
        self,
    ) -> None:
        self.check_run("in_progress")
        self.workflow(2, 8, "slow", status="pending", conclusion=None)
        self.epc("pr", "ready", "15")
        run = self.pilot(
            lambda: self.check_run("completed"),
            lambda: None,
            lambda: None,
            lambda: self.host.workflow_runs[-1].update(status="completed", conclusion="cancelled"),
        )
        self.assertEqual((run.status, run.ran()), (0, ["epc pr draft 15"]), run.err)
        self.assertIn("slow cancelled", "\n".join(run.lines))
        self.assertTrue(self.draft())

    def test_epc_autopilot_keeps_a_pr_ready_whose_mark_started_a_run_that_cancelled_the_last(
        self,
    ) -> None:
        self.check_run("in_progress")
        self.epc("pr", "ready", "15")

        def restart() -> None:
            self.check_run("completed", "cancelled")
            self.host.workflow_runs[-1].update(conclusion="cancelled")
            self.workflow(2, 7, "ci", status="pending", conclusion=None)

        run = self.pilot(restart, polls=4)
        self.assertEqual((run.status, run.lines), (None, []), run.err)
        self.assertFalse(self.draft())

    def test_epc_autopilot_marks_a_waiting_draft_once_its_failed_check_passes_when_run_again(
        self,
    ) -> None:
        self.host.pull(REPO, 13, "alice", head="feat/a", merged=True)
        self.host.edit(REPO, 14, body=items.put_waiting(self.text(), [13]))
        self.check_run("completed", "failure")
        run = self.pilot(
            lambda: self.check_run("in_progress"), lambda: self.check_run("completed"), polls=4
        )
        self.assertEqual(run.ran(), ["epc pr ready 15"], run.err)
        self.assertFalse(self.draft())

    def test_the_refusal_of_a_draft_names_epc_feature_check_only_where_it_has_a_check_to_run(
        self,
    ) -> None:
        local, named = "`epc feature check feat/b`", "check.feature in epicycle.json"
        # (the head's epicycle.json, what the refusal names, what it does not)
        entry = "check.feature in the entry for repo in the workspace's epicycle.json"
        cases: tuple[tuple[dict[str, object] | None, str, str], ...] = (
            ({"check": "true"}, local, named),
            ({"check": {"commit": "true"}}, named, "epc feature check"),
            ({}, named, "epc feature check"),
            (None, entry, "epc feature check"),
        )
        for number, (held, has, lacks) in enumerate(cases):
            with self.subTest(held):
                path = self.checkout / "epicycle.json"
                if held is None:
                    path.unlink()
                    listed = self.ws / "epicycle.json"
                    data = json.loads(listed.read_text())
                    data["repos"]["repo"].pop("check", None)
                    listed.write_text(json.dumps(data))
                else:
                    path.write_text(json.dumps(held))
                sha = self.commit(self.checkout, "chore: set the check", name=f"{number}.txt")
                git("push", "-q", "origin", "feat/b", cwd=self.checkout)
                self.judged(sha, T0)
                self.host.now = at(11)
                gate = self.epc("pr", "ready", "15", ok=False).stderr
                self.assertIn(sha[:12], gate)
                self.assertIn(has, gate)
                self.assertNotIn(lacks, gate)

    def test_epc_pr_ready_names_workflow_runs_that_github_refuses_to_list(self) -> None:
        self.check_run("completed")
        self.host.deny(f"/repos/{REPO}/actions/runs", 403)
        refused = self.epc("pr", "ready", "15", ok=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("workflow runs", refused.stderr)
        self.assertIn("`epc feature check feat/b`", refused.stderr)

    def test_epc_pr_ready_names_the_push_of_a_checked_commit_that_origin_lacks(self) -> None:
        self.check_run("completed")
        self.commit(self.checkout, "feat: more", name="more.txt")
        self.epc("feature", "check", "feat/b")
        refused = self.epc("pr", "ready", "15", ok=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn(f"git -C {self.checkout} push origin feat/b", refused.stderr)

    def test_a_local_commit_that_origin_lacks_holds_a_draft_whatever_its_checks(self) -> None:
        self.check_run("in_progress")
        head = self.commit(self.checkout, "feat: more", name="more.txt")
        with self.subTest("a branch ahead of origin's"):
            refused = self.epc("pr", "ready", "15", ok=False)
            self.assertIn(head[:12], refused.stderr)
            self.assertIn(f"`git -C {self.checkout} push origin feat/b`", refused.stderr)
        with self.subTest("a diverged branch"):
            git("reset", "-q", "--hard", "HEAD~2", cwd=self.checkout)
            head = self.commit(self.checkout, "feat: other", name="other.txt")
            refused = self.epc("pr", "ready", "15", ok=False)
            self.assertIn(head[:12], refused.stderr)
            self.assertIn(
                f"`git -C {self.checkout} reset --keep origin/feat/b`",
                refused.stderr,
            )
            self.assertNotIn("push origin", refused.stderr)
            self.assertNotIn("epc feature check", refused.stderr)

    def test_a_branch_behind_origins_needs_epc_feature_check_only_without_a_passed_check(
        self,
    ) -> None:
        git("reset", "-q", "--hard", "HEAD^", cwd=self.checkout)
        forward = f"`git -C {self.checkout} merge --ff-only origin/feat/b`"
        self.host.now = at(11)
        refused = self.epc("pr", "ready", "15", ok=False)
        self.assertIn(forward, refused.stderr)
        self.assertEqual(refused.stderr.count("`epc feature check feat/b`"), 1, refused.stderr)
        self.check_run("completed")
        self.epc("pr", "ready", "15")
        self.assertFalse(self.draft())
        self.assertEqual(self.next(), [])

    def test_the_hosts_checks_count_without_a_check_feature_or_an_upstream_and_with_a_workflow(
        self,
    ) -> None:
        first = self.sha
        workflow, listed = "ci.yml", {"task": "true"}
        named = {**listed, "feature": "true"}
        # (the head's own check, its file in .github/workflows, the check of the workspace's entry,
        # whether the host's checks count)
        cases: dict[str, tuple[object, str, object, bool]] = {
            "a check.task": (listed, workflow, None, True),
            "a command": ("true", "ci.yaml", None, True),
            "no check": (None, workflow, None, True),
            "a check.feature": (named, workflow, None, False),
            "no workflow file": (listed, "", None, False),
            "another file": (listed, "README.md", None, False),
            "an entry": (None, workflow, listed, True),
            "an entry with a check.feature": (None, workflow, named, False),
            "an entry and no workflow file": (None, "", listed, False),
        }

        def counted() -> bool:
            env = epc_env({**ENV, **self.host.env()})
            with mock.patch.dict(os.environ, env, clear=True):
                reading = steps.Reading(config.load_workspace(self.ws), "epc next")
                session = reading.session(provider.PROVIDERS[0])
                return review.head_checks(session, session.details(REPO, 15), self.ws).counted

        folder = self.checkout / ".github" / "workflows"
        for name, (own, file, entry, counts) in cases.items():
            with self.subTest(name):
                git("rm", "-rq", "--ignore-unmatch", ".github", "epicycle.json", cwd=self.checkout)
                if own:
                    (self.checkout / "epicycle.json").write_text(json.dumps({"check": own}))
                if file:
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / file).write_text("on: push\n")
                git("add", "-A", cwd=self.checkout)
                self.judged(self.commit(self.checkout, "chore: set the checks", name=name), T0)
                held = json.loads((self.ws / "epicycle.json").read_text())
                held["repos"]["repo"].pop("check", None)
                held["repos"]["repo"].update({"check": entry} if entry else {})
                (self.ws / "epicycle.json").write_text(json.dumps(held))
                self.assertEqual(counted(), counts)
        with self.subTest("an upstream"):
            self.judged(first, T0)
            self.assertTrue(counted())
            add_upstream(self)
            self.assertFalse(counted())

    def test_a_finish_whose_check_is_that_of_the_pr_leaves_the_pr_to_githubs_checks(self) -> None:
        text = self.text().replace(
            f"- [x] `#14.1` First: {'0' * 12}", "- [ ] `#14.1` First: Planned"
        )
        self.host.edit(REPO, 14, body=text)
        self.epc("task", "start", "repo#14.1")
        task = self.ws / ".tasks/feat/b/repo-14.1/repo"
        self.commit(task, "feat: more", name="more.txt")
        self.epc("task", "finish", "repo#14.1", "-m", "feat: more")
        self.judged(git("rev-parse", "feat/b", cwd=self.primary), T0)
        self.host.now = at(11)
        refused = self.epc("pr", "ready", "15", ok=False)
        self.assertIn("`epc feature check feat/b`", refused.stderr)


class MergedParentTest(WaitingCase):
    """WaitingCase's two PRs, feat/a's merged."""

    def squash_first(self, then: str = "", method: str = "squash") -> None:
        """land_first, by a squash unless method names another."""
        self.land_first(method, then)
        # The host closes the issue the PR's description closes.
        self.host.edit(REPO, 12, state="closed")

    def pushed_b(self) -> None:
        """The host reads the head pushed to feat/b."""
        head = git("rev-parse", "feat/b", cwd=self.primary)
        self.host.commit(REPO, head, BEFORE)
        self.host.push(REPO, 15, head, BOT, T0)

    def checkout_b(self) -> Path:
        return self.ws / "feat/b" / "repo"

    def lines_of_15(self) -> list[str]:
        return [line for line in self.next() if "feat/b" in line or "#15" in line]

    def test_epc_autopilot_marks_a_waiting_pr_after_it_took_a_squashed_parent(self) -> None:
        self.waiting()
        self.epc("pr", "ready", "15")
        # An ordinary draft ahead in the merge order holds the taking of the base back no longer.
        self.make("feat/c", 16, pull=17)
        self.epic(("repo", 16), ("repo", 12), ("repo", 14))
        self.squash_first()
        run = self.pilot(self.pushed_b)
        self.assertIn("epc feature merge --clean-only feat/b", run.ran(), run.err)
        self.assertIn("epc pr ready 15", run.ran(), run.err)
        self.assertFalse(self.draft())
        self.assertEqual(
            git("diff", "--name-only", "origin/main...feat/b", cwd=self.primary), "b.txt"
        )

    def retarget(self) -> None:
        """The host sets PR 15's base to main, as where the merge deleted feat/a's branch."""
        self.host.pulls[REPO][15]["base"].update(ref="main", sha=self.host.base_head(REPO, "main"))

    def one_task(self) -> tuple[Path, str]:
        """waiting, feat/b started from feat/a's head, its PR on feat/a
        and its one commit the finish of a reviewed task, without a feature review."""
        checkout, head = self.waiting(merged=False, message="feat: b\n\nTask: #14.1")
        self.host.edit(
            REPO, 14, body=f"- Owner: `{NAME}`\n\n## Tasks\n\n- [x] `#14.1` Only: {head[:12]}\n"
        )
        change = review.commit_change(self.primary, head)
        self.host.review_record(REPO, 14, head, review="#14.1", change=change)
        first = git("rev-parse", "origin/feat/a", cwd=self.primary)
        self.host.pulls[REPO][15]["base"].update(ref="feat/a", sha=first)
        return checkout, head

    def test_epc_autopilot_marks_a_waiting_one_task_feature_after_its_parents_squash_merge(
        self,
    ) -> None:
        for name in ("origin to fetch", "origin fetched"):
            with self.subTest(name):
                self.setUp()
                self.one_task()
                self.epc("pr", "ready", "15")
                self.assertIn("- Ready once #13 merges", self.waiting_body())
                self.squash_first()
                if name == "origin fetched":
                    # The merged base alone calls for the sync.
                    self.forwarded()
                    git("worktree", "remove", str(self.ws / "feat/a" / "repo"), cwd=self.primary)
                    self.assertEqual(self.commands(), ["epc sync"])
                run = self.pilot(self.pushed_b)
                self.assertIn("epc pr ready 15", run.ran(), run.err)
                self.assertFalse(self.draft())
                self.assertEqual(self.host.pulls[REPO][15]["base"]["ref"], "main")

    def test_epc_next_names_the_sync_alone_for_a_ready_pr_whose_base_merged(self) -> None:
        self.one_task()
        self.host.pulls[REPO][15]["draft"] = False
        self.squash_first()
        self.forwarded()
        self.assertEqual(self.commands(), ["epc sync"])

    def test_epc_pr_ready_names_the_sync_for_a_base_merged_into_another_feature(self) -> None:
        self.one_task()
        # The host closes no issue for a merge into another branch than the default.
        self.host.edit(REPO, 13, merged=True)
        self.host.pulls[REPO][13]["base"]["ref"] = "feat/0"
        run = self.epc("pr", "ready", "15", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("its base feat/a merged; run `epc sync`", run.stderr)
        self.assertNotIn("finish a task", run.stderr)

    def test_epc_next_asks_for_no_pr_of_a_base_whose_pr_is_open_or_of_the_default_branch(
        self,
    ) -> None:
        self.one_task()

        def asked() -> list[str]:
            self.host.requests.clear()
            self.next()
            found = [unquote(path) for path in self.host.requests if "state=all" in path]
            return [name for name in ("feat/a", "main") if any(name in path for path in found)]

        self.assertEqual(asked(), [])
        self.squash_first()
        self.forwarded()
        self.assertEqual(asked(), ["feat/a"])

    def test_a_one_task_feature_on_a_squashed_parent_is_refused_for_a_commit_of_its_own_no_review_read(
        self,
    ) -> None:
        checkout, _ = self.one_task()
        self.squash_first()
        self.retarget()
        self.epc("sync")
        self.epc("feature", "merge", "--clean-only", "feat/b")
        later = self.commit(checkout, "feat: later", name="later.txt")
        self.epc("feature", "check", "feat/b")
        git("push", "-q", "origin", "feat/b", cwd=checkout)
        self.pushed_b()
        run = self.epc("pr", "ready", "15", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(later[:12], run.stderr)
        self.assertTrue(self.draft())

    def test_epc_autopilot_leaves_a_waiting_pr_a_draft_where_taking_its_base_changed_its_files(
        self,
    ) -> None:
        self.waiting()
        self.epc("pr", "ready", "15")
        self.squash_first("echo more >more.txt")
        run = self.pilot(self.pushed_b)
        self.assertIn("epc feature merge --clean-only feat/b", run.ran(), run.err)
        self.assertNotIn("epc pr ready 15", run.ran(), run.err)
        self.assertTrue(self.draft())

    def test_epc_pr_ready_refuses_a_child_lacking_its_parents_squash_commit_and_passes_its_merge(
        self,
    ) -> None:
        self.waiting()
        # An older PR that also started from the squashed one holds back neither.
        self.make("feat/d", 18, pull=9)
        other = self.ws / "feat/d" / "repo"
        git("reset", "-q", "--hard", "origin/feat/a", cwd=other)
        self.commit(other, "feat: d", name="d.txt")
        git("push", "-qf", "origin", "feat/d", cwd=other)
        head = git("rev-parse", "HEAD", cwd=other)
        self.host.pulls[REPO][9]["head"]["sha"] = head
        self.host.commit(REPO, head, BEFORE)
        self.squash_first("echo later >feat-a.txt")
        self.epc("sync")
        squash = self.host.pulls[REPO][13]["merge_commit_sha"]
        refused = self.epc("pr", "ready", "15", ok=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn(squash[:12], refused.stderr)
        self.assertIn("`epc feature merge feat/b`", refused.stderr)
        self.epc("feature", "merge", "feat/b")
        self.epc("feature", "check", "feat/b")
        self.pushed_b()
        self.epc("sync")
        self.epc("pr", "ready", "15")
        self.assertFalse(self.draft())

    def reused(self, then: str = "git revert --no-commit HEAD", method: str = "squash") -> None:
        """feat/a merged as PR 13, then its new draft PR 19 with a commit more."""
        checkout, _ = self.make("feat/a", 12, pull=13)
        self.squash_first(then, method)
        self.host.edit(REPO, 12, state="open")
        self.commit(checkout, "feat: a again", name="again.txt")
        git("push", "-q", "origin", "feat/a", cwd=checkout)
        head = git("rev-parse", "HEAD", cwd=checkout)
        self.host.commit(REPO, head, BEFORE)
        self.host.pull(REPO, 19, "alice", head="feat/a", draft=True, sha=head, body="- Closes #12")
        self.host.review_record(REPO, 12, head)
        self.forwarded()

    def forwarded(self) -> None:
        git("fetch", "-q", "origin", cwd=self.primary)
        git("merge", "-q", "--ff-only", "origin/main", cwd=self.primary)

    def on_reused(self) -> None:
        """Bases feat/c's PR 17 on feat/a."""
        tip = git("rev-parse", "origin/feat/a", cwd=self.primary)
        self.host.pulls[REPO][17]["base"] |= {"ref": "feat/a", "sha": tip}

    def marked(self, branch: str, number: int) -> None:
        """Takes main into the branch and marks its PR ready."""
        self.epc("feature", "merge", branch, "main")
        self.epc("feature", "check", branch)
        head = git("rev-parse", branch, cwd=self.primary)
        self.host.commit(REPO, head, BEFORE)
        self.host.push(REPO, number, head, BOT, T0)
        self.epc("sync")
        self.epc("pr", "ready", str(number))
        self.assertFalse(self.draft(number))

    def test_epc_pr_ready_refuses_a_pr_whose_head_or_base_is_a_merged_branch(self) -> None:
        for method, then in (
            ("squash", ""),
            ("squash", "git revert --no-commit HEAD"),
            ("merge", ""),
        ):
            with self.subTest(method, then=then):
                self.setUp()
                self.reused(then, method)
                self.make("feat/c", 16, pull=17)
                self.on_reused()
                for number, fix in (
                    (19, "`epc feature start <branch> --title <title>`"),
                    (17, "`gh api -X PATCH repos/owner/repo/pulls/17 -f base=main`"),
                ):
                    refused = self.epc("pr", "ready", str(number), ok=False)
                    self.assertEqual(refused.returncode, 1)
                    self.assertIn("owner/repo#13", refused.stderr)
                    self.assertIn(fix, refused.stderr)
                    self.assertTrue(self.draft(number))

    def test_a_squash_merged_branch_is_named_while_the_steps_of_other_features_go_on(self) -> None:
        self.reused()
        self.make("feat/c", 16, pull=17)
        tip = self.advance()
        lines = self.next()
        named = [line for line in lines if line.startswith("feat/a: ")]
        self.assertEqual(len(named), 1, lines)
        self.assertIn("owner/repo#13", named[0])
        self.assertIn("epc feature merge --clean-only feat/c", self.commands(lines))
        run = self.pilot()
        self.assertIsNone(run.status, run.lines)
        self.assertTrue(self.contains("feat/c", tip))

    def quiet_after_its_command(self, branch: str) -> None:
        """Runs the one command epc next prints for branch; the next run prints none."""

        def lines() -> list[str]:
            return [line for line in self.next() if line.startswith(f"{branch}: ")]

        (command,) = self.commands(lines())
        self.epc(*shlex.split(command)[1:])
        self.assertEqual(lines(), [])

    def test_a_feature_on_a_squash_merged_base_takes_main_once(self) -> None:
        for name in ("a PR", "no PR"):
            with self.subTest(name):
                self.setUp()
                self.make("feat/c", 16, pull=17 if name == "a PR" else None)
                git("config", "branch.feat/c.epicycleBase", "feat/a", cwd=self.primary)
                self.reused()
                if name == "a PR":
                    self.on_reused()
                self.quiet_after_its_command("feat/c")
                self.assertEqual(
                    git("rev-parse", "feat/c^2", cwd=self.primary),
                    git("rev-parse", "origin/main", cwd=self.primary),
                )

    def test_epc_next_names_no_merge_of_a_ready_prs_squash_merged_branch(self) -> None:
        self.reused()
        self.host.pulls[REPO][19]["draft"] = False
        git("worktree", "remove", "--force", str(self.ws / "feat/a" / "repo"), cwd=self.primary)
        self.make("feat/c", 16, pull=17, name="again.txt")
        self.assertEqual([line for line in self.next() if line.startswith("feat/c: ")], [])

    def test_a_stacked_pr_is_ready_by_the_printed_commands_after_its_parents_squash_merge(
        self,
    ) -> None:
        self.waiting(merged=False)
        first = self.ws / "feat/a" / "repo"
        self.host.pulls[REPO][15]["base"]["ref"] = "feat/a"
        # The child takes a later commit of its parent past its review.
        self.commit(first, "feat: a more", name="more.txt")
        git("push", "-q", "origin", "feat/a", cwd=first)
        self.host.pulls[REPO][13]["draft"] = True
        self.epc("feature", "merge", "feat/b")
        head = git("rev-parse", "feat/a", cwd=self.primary)
        self.host.pulls[REPO][15]["base"]["sha"] = head
        self.host.commit(REPO, head, BEFORE)
        self.host.push(REPO, 13, head, BOT, T0)
        self.squash_first()
        self.forwarded()
        self.pushed_b()
        refused = self.epc("pr", "ready", "15", ok=False).stderr
        self.assertIn("run `epc sync`", refused)
        self.epc("sync")
        refused = self.epc("pr", "ready", "15", ok=False).stderr
        self.assertIn("run `epc feature merge feat/b`", refused)
        self.assertNotIn("epc review record", refused)
        self.marked("feat/b", 15)

    def test_the_branch_of_a_reverts_revert_takes_main_and_is_marked_ready(self) -> None:
        self.make("feat/a", 12, pull=13)
        self.squash_first("git revert --no-commit HEAD")
        self.forwarded()
        checkout, _ = self.make("feat/again", 16, pull=17)
        git("revert", "--no-edit", "origin/main", cwd=checkout)
        git("push", "-q", "origin", "feat/again", cwd=checkout)
        self.host.review_record(REPO, 16, git("rev-parse", "HEAD", cwd=checkout))
        self.advance()
        self.marked("feat/again", 17)
        self.assertTrue((checkout / "feat-a.txt").is_file())

    def test_a_new_branch_named_like_a_merged_one_is_marked_ready(self) -> None:
        self.make("feat/a", 12, pull=13)
        self.squash_first()
        self.epc("sync")
        git("push", "-q", "origin", ":feat/a", cwd=self.primary)
        _, head = self.make("feat/a", 18, pull=19, name="new.txt")
        self.host.review_record(REPO, 18, head)
        self.advance()
        self.marked("feat/a", 19)

    def test_a_merge_of_main_made_before_a_parents_squash_merge_asks_for_no_review(self) -> None:
        self.waiting()
        self.advance()
        self.epc("feature", "merge", "feat/b")
        self.squash_first()
        self.marked("feat/b", 15)

    def test_epc_pr_ready_asks_for_a_review_of_a_merge_unlike_the_one_made_again(self) -> None:
        for name, then, merge in (
            ("other files", "", ["epc"]),
            ("a plain merge skipping the squashed parent", "git rm -q feat-a.txt", ["git"]),
        ):
            with self.subTest(name):
                self.setUp()
                self.waiting()
                self.squash_first(then)
                self.epc("sync")
                checkout = self.checkout_b()
                if merge == ["epc"]:
                    self.epc("feature", "merge", "feat/b")
                    (checkout / "extra.txt").write_text("extra\n")
                    git("add", "-A", cwd=checkout)
                    git("commit", "-q", "--amend", "--no-edit", cwd=checkout)
                else:
                    git("fetch", "-q", "origin", cwd=checkout)
                    git("merge", "-q", "--no-ff", "--no-edit", "origin/main", cwd=checkout)
                git("push", "-qf", "origin", "feat/b", cwd=checkout)
                self.pushed_b()
                self.epc("sync")
                head = git("rev-parse", "HEAD", cwd=checkout)
                refused = self.epc("pr", "ready", "15", ok=False)
                self.assertIn(f"{head[:12]} (a merge of main ", refused.stderr)


if __name__ == "__main__":
    unittest.main()
