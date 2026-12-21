"""epc autopilot against a stub host and a throwaway workspace, its clock stepped by each wait."""

import datetime
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))
from test_steps import StepsCase  # noqa: E402
from test_tracking import ENV  # noqa: E402
from test_tracking import epc_env  # noqa: E402
from test_tracking import git  # noqa: E402
from epicycle import autopilot  # noqa: E402
from epicycle import watch  # noqa: E402

REPO = "owner/repo"
BOT = "agents[bot]"
T0 = "2026-03-01T12:00:00Z"
BEFORE = "2026-01-01T00:00:00Z"


def at(minutes, start=T0):
    return (datetime.datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ") + datetime.timedelta(minutes=minutes)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class Quiet(Exception):
    """The autopilot kept waiting through every poll the test allowed."""


class Run:
    """What one autopilot run left: its status (None while it still waited), stdout's lines, stderr and the object."""

    def __init__(self, status, out, err, pilot):
        self.status, self.lines, self.err, self.pilot = status, out.splitlines(), err, pilot

    def ran(self):
        return [line.split("`")[1] for line in self.lines if line.startswith("ran `")]

    def failed(self):
        return [line for line in self.lines if line.startswith("failed `")]


class PilotCase(StepsCase):
    def setUp(self):
        super().setUp()
        self.host.now = BEFORE
        self.host.app(installed=True)
        self.host.git_remote(REPO, self.origin())

    def pushing(self):
        """The environment with which the app's pushes reach origin through the host stub."""
        return {**self.host.app_env(), "EPICYCLE_GITHUB_GIT": self.host.git_url, "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"http.{self.host.url}/.proxy", "GIT_CONFIG_VALUE_0": "",
                "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}

    def epc(self, *args, ok=True, env=None):
        return super().epc(*args, ok=ok, env={**self.pushing(), **(env or {})})

    def make(self, branch, number, pull=None, draft=True, repo="repo", name=None, owner=BOT):
        return super().make(branch, number, pull, draft, repo, name, owner)

    def pilot(self, *moves, polls=2, since=None, cwd=None, epc=None, patched=(), keep=None):
        """Runs the autopilot in the workspace, calling moves[i] during its i-th wait, then polls more waits."""
        out, err, waits = io.StringIO(), io.StringIO(), []
        self.host.now = T0

        def sleep(seconds):
            if len(waits) >= len(moves) + polls:
                raise Quiet
            self.host.now = at(len(waits) + 0.5)
            if len(waits) < len(moves):
                moves[len(waits)]()
            waits.append(seconds)
            self.host.now = at(len(waits))

        made = []
        held = os.getcwd()
        os.chdir(cwd or self.ws)
        try:
            with mock.patch.dict(os.environ, epc_env({**ENV, **self.host.env(), **self.pushing()})), \
                    mock.patch("time.sleep", lambda seconds: None):
                try:
                    status = autopilot.main(since and watch.stamp(since), str(cwd or self.ws), out=out, err=err,
                                            sleep=sleep, clock=lambda: 0.0, epc=epc, built=made.append)
                except Quiet:
                    status = None
        finally:
            os.chdir(held)
        if keep is not None:
            keep.append(made[0] if made else None)
        return Run(status, out.getvalue(), err.getvalue(), made[0] if made else None)

    def contains(self, branch, sha, repo="repo"):
        run = subprocess.run(["git", "merge-base", "--is-ancestor", sha, f"refs/heads/{branch}"],
                             cwd=self.ws / "main" / repo, env=ENV)
        return run.returncode == 0

    def failing_check(self, command="false"):
        path = self.ws / "epicycle.json"
        config = json.loads(path.read_text())
        config["repos"]["repo"]["check"] = command
        path.write_text(json.dumps(config))


class RunTest(PilotCase):
    def test_epc_autopilot_runs_each_due_step_that_needs_no_judgement_one_at_a_time_and_prints_one_line_for_each_step_it_ran(self):
        self.make("feat/x", 12, pull=13)
        self.host.epic(REPO, 33, (REPO, 12))
        self.advance(fetch=False)
        run = self.pilot()
        self.assertEqual(run.ran(), ["epc sync", "epc epic refresh 33", "epc worktree merge --clean-only feat/x"])
        self.assertEqual([line for line in run.lines if not line.startswith("ran `")], [])
        self.assertEqual(self.next(), [])

    def test_epc_autopilot_plans_again_after_each_step_after_the_sync_that_fetches_a_moved_base_it_runs_the_clean_merge_that_base_calls_for_in_the_pr_next_to_merge(self):
        checkout, _ = self.make("feat/x", 12, pull=13)
        sha = self.advance(fetch=False)
        run = self.pilot()
        self.assertEqual(run.ran(), ["epc sync", "epc worktree merge --clean-only feat/x"])
        self.assertTrue(self.contains("feat/x", sha))

    def test_epc_autopilot_takes_a_clean_base_move_and_the_head_of_a_ready_pr_ahead_into_the_owned_draft_pr_next_to_merge_one_merge_at_a_time(self):
        _, ahead = self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/y", 14, pull=15)
        self.epic(("repo", 12), ("repo", 14))
        base = self.advance()
        self.assertEqual(len(self.merges()), 2)
        run = self.pilot()
        self.assertEqual(run.ran(), ["epc worktree merge --clean-only feat/y",
                                     "epc worktree merge --clean-only feat/y feat/x"])
        self.assertTrue(self.contains("feat/y", base) and self.contains("feat/y", ahead))

    def test_epc_autopilot_takes_the_clean_moves_into_an_owned_feature_holding_no_pr_and_no_task_branch_and_none_once_the_feature_holds_a_task_branch(self):
        self.make("feat/x", 12)
        base = self.advance()
        run = self.pilot()
        self.assertEqual(run.ran(), ["epc worktree merge --clean-only feat/x"])
        self.assertTrue(self.contains("feat/x", base))
        self.make("feat/y", 14)
        git("branch", "task/feat/y/repo-14.1", cwd=self.primary)
        moved = self.advance()
        run = self.pilot()
        self.assertNotIn("epc worktree merge --clean-only feat/y", run.ran())
        self.assertFalse(self.contains("feat/y", moved))

    def test_epc_autopilot_merges_nothing_into_an_owned_draft_pr_behind_another_draft_and_prints_its_conflict_with_its_base_as_epc_next_does(self):
        self.make("feat/x", 12, pull=13)
        self.make("feat/y", 14, pull=15)
        self.epic(("repo", 12), ("repo", 14))
        sha = self.advance(name="feat-y.txt")
        run = self.pilot()
        wanted = [line for line in self.next() if line.startswith("feat/y: ")]
        self.assertEqual(len(wanted), 1)
        self.assertIn(wanted[0], run.lines)
        self.assertEqual(run.ran(), [])
        self.assertFalse(self.contains("feat/y", sha))

    def test_epc_autopilot_runs_no_step_that_needs_judgement_and_prints_it_as_epc_next_does(self):
        self.make("feat/x", 12, pull=13)
        before = git("rev-parse", "feat/x", cwd=self.primary)
        self.advance(name="feat-x.txt")
        run = self.pilot()
        self.assertEqual(run.lines, self.next())
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), before)

    def test_epc_autopilot_runs_no_merge_while_it_holds_a_line_for_the_orchestrator(self):
        self.make("feat/x", 12, pull=13)
        self.make("feat/y", 14, pull=15)
        self.epic(("repo", 12), ("repo", 14))
        sha = self.advance(name="feat-y.txt")
        run = self.pilot()
        self.assertEqual(len([line for line in run.lines if line.startswith("feat/y: ")]), 1)
        self.assertEqual(run.ran(), [])
        self.assertFalse(self.contains("feat/x", sha))


class ExitTest(PilotCase):
    def test_epc_autopilot_exits_0_after_a_change_on_the_host_printing_the_watchs_line_then_since_and_the_time(self):
        self.make("feat/x", 12, pull=13)
        run = self.pilot(lambda: self.host.edit(REPO, 13, assignees=["alice"]))
        self.assertEqual((run.status, run.lines[0]), (0, "owner/repo#13 pr draft: assignees alice"))
        self.assertRegex(run.lines[-1], r"^since \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_epc_autopilot_runs_the_sync_a_merge_calls_for_before_it_exits_with_the_merged_line(self):
        self.make("feat/x", 12, pull=13)

        def merged():
            self.merged_origin()
            self.host.edit(REPO, 13, merged=True)

        run = self.pilot(merged)
        self.assertEqual(run.status, 0)
        self.assertEqual(run.lines[0], "owner/repo#13 pr merged: merged")
        self.assertEqual(run.ran(), ["epc sync"])
        self.assertFalse((self.ws / "feat-x").exists())
        self.assertTrue(run.lines[-1].startswith("since "))

    def test_epc_autopilot_prints_a_change_the_host_made_while_a_merge_ran_runs_no_further_merge_and_exits(self):
        self.make("feat/x", 12, pull=13, draft=False)
        self.make("feat/y", 14, pull=15)
        self.epic(("repo", 12), ("repo", 14))
        self.advance()
        original = autopilot.Autopilot.execute

        def execute(pilot, step):
            original(pilot, step)
            self.host.now = at(0.2)
            self.host.edit(REPO, 15, assignees=["alice"])
            self.host.now = at(0.4)

        with mock.patch.object(autopilot.Autopilot, "execute", execute):
            run = self.pilot()
        self.assertEqual((run.status, run.ran()), (0, ["epc worktree merge --clean-only feat/y"]))
        self.assertIn("owner/repo#15 pr draft: assignees alice", run.lines)

    def test_epc_autopilot_exits_once_a_step_is_left_that_its_first_pass_did_not_hold(self):
        self.make("feat/x", 12, pull=13)
        run = self.pilot(lambda: self.advance(name="feat-x.txt", fetch=False))
        self.assertEqual(run.status, 0)
        self.assertEqual(len([line for line in run.lines if line.startswith("feat/x: conflicts")]), 1, run.lines)
        self.assertTrue(run.lines[-1].startswith("since "))
        quiet = self.pilot()
        self.assertEqual(quiet.status, None)

    def test_epc_autopilot_exits_once_the_orchestrators_own_conflicting_epc_worktree_merge_leaves_a_merge_under_way(self):
        self.make("feat/x", 12, pull=13)
        self.advance(name="feat-x.txt")
        run = self.pilot(lambda: self.epc("worktree", "merge", "feat/x", ok=False))
        self.assertEqual(run.status, 0)
        self.assertIn("feat/x: a merge is under way; run `epc worktree merge --continue feat/x`", run.lines)

    def test_epc_autopilot_prints_the_steps_its_first_pass_leaves_once_and_keeps_running(self):
        self.make("feat/x", 12, pull=13)
        self.advance(name="feat-x.txt")
        run = self.pilot(polls=4)
        self.assertEqual(run.status, None)
        self.assertEqual(run.lines, self.next())

    def test_epc_autopilot_prints_a_mismatch_its_epc_sync_names_once_and_exits(self):
        self.make("feat/x", 12, pull=13)
        self.host.edit(REPO, 13, merged=True)
        self.host.edit(REPO, 13, state="closed")
        run = self.pilot(lambda: self.advance(fetch=False), polls=3)
        mismatch = [line for line in run.lines if line.startswith("owner/repo#")]
        self.assertEqual(run.status, 0)
        self.assertEqual(len(mismatch), 1, run.lines)
        self.assertEqual(run.ran()[0], "epc sync")

    def test_epc_autopilot_prints_no_line_of_its_epc_sync_naming_the_epc_epic_refresh_its_next_plan_runs_and_prints_the_line_for_an_epic_whose_other_lists_alone_differ(self):
        self.make("feat/x", 12, pull=13)
        self.host.epic(REPO, 33, (REPO, 12))
        self.advance(fetch=False)
        run = self.pilot()
        self.assertIn("epc epic refresh 33", run.ran())
        self.assertNotIn("its lists differ", "\n".join(run.lines))
        self.epc("epic", "refresh", f"{REPO}#33")
        text = self.host.answers[f"/repos/{REPO}/issues/33"]["body"]
        self.host.edit(REPO, 33, body=text.replace("1. #12", "1. #99"), time=BEFORE)
        self.assertEqual(self.commands(), [])
        self.advance(fetch=False)
        run = self.pilot()
        self.assertIn("owner/repo#33: its lists differ from the host's items; run `epc epic refresh owner/repo#33`",
                      run.lines)

    def test_epc_autopilot_prints_the_close_of_an_epic_its_epc_epic_refresh_makes_and_exits(self):
        self.make("feat/x", 12, pull=13)
        self.host.epic(REPO, 33, (REPO, 12))
        self.host.set_status(REPO, 33, "In progress")
        self.host.set_status(REPO, 12, "In progress")
        self.epc("epic", "refresh", f"{REPO}#33")

        def merged():
            self.merged_origin()
            self.host.edit(REPO, 13, merged=True)
            self.host.edit(REPO, 12, state="closed")
            self.host.set_status(REPO, 12, "Done")

        run = self.pilot(merged)
        self.assertEqual(run.status, 0)
        self.assertIn("owner/repo#33 closed: its features merged", run.lines)

    def test_epc_autopilot_prints_each_change_on_the_host_after_since_once(self):
        self.make("feat/x", 12, pull=13)
        self.host.edit(REPO, 13, assignees=["alice"], time=at(-10))
        self.host.event(REPO, 13, "assigned", at(-10), actor="alice", assignee="alice")
        run = self.pilot(since=at(-30))
        self.assertEqual(run.lines.count("owner/repo#13 pr draft: assignees alice"), 1, run.lines)
        self.assertEqual((run.status, run.lines[-1].startswith("since ")), (0, True))


class FailureTest(PilotCase):
    def setUp(self):
        super().setUp()
        self.make("feat/x", 12, pull=13)
        self.flag = self.ws / "refuse"
        self.flag.write_text("")
        script = self.ws / "failing-epc"
        script.write_text(f'#!/bin/sh\nif [ -e {self.flag} ]; then echo "epc: the host refused" >&2; exit 1; fi\n')
        script.chmod(0o755)
        self.epc_command = [str(script)]

    def test_epc_autopilot_prints_a_failed_step_once_with_its_command_and_error_exits_and_at_its_next_run_prints_the_same_failure_and_keeps_running(self):
        run = self.pilot(lambda: self.advance(fetch=False), epc=self.epc_command, polls=3)
        self.assertEqual(run.status, 0)
        self.assertEqual(run.failed(), ["failed `epc sync`: epc: the host refused"])
        again = self.pilot(polls=3, epc=self.epc_command)
        self.assertEqual((again.status, again.failed()), (None, run.failed()))

    def test_epc_autopilot_runs_a_failed_step_again_once_what_held_for_it_changes(self):
        self.advance(fetch=False)

        def repaired():
            self.flag.unlink()
            self.advance(fetch=False)

        run = self.pilot(lambda: None, repaired, polls=2, epc=self.epc_command)
        self.assertEqual(run.failed(), ["failed `epc sync`: epc: the host refused"])
        self.assertEqual(run.ran(), ["epc sync"])
        self.assertEqual(run.status, None)


class StateTest(PilotCase):
    def test_epc_autopilot_runs_no_step_from_a_plan_that_leaves_the_host_unread_notes_the_error_once_and_plans_again_at_the_next_poll(self):
        self.make("feat/x", 12, pull=13)
        self.advance(fetch=False)
        self.host.deny(f"/repos/{REPO}/pulls", 500)
        run = self.pilot(lambda: None, lambda: self.host.deny(f"/repos/{REPO}/pulls", None), polls=2)
        self.assertEqual(run.err.count("epc autopilot: retrying after"), 1, run.err)
        self.assertEqual(run.ran(), ["epc sync", "epc worktree merge --clean-only feat/x"])

    def test_epc_autopilot_exits_1_in_one_line_where_the_host_refuses_its_token(self):
        self.make("feat/x", 12, pull=13)
        self.host.deny(f"/repos/{REPO}/issues", 401, "Bad credentials")
        self.host.deny(f"/repos/{REPO}/pulls", 401, "Bad credentials")
        run = self.pilot()
        self.assertEqual((run.status, run.lines), (1, []))
        self.assertEqual(len(run.err.splitlines()), 1, run.err)
        self.assertTrue(run.err.startswith("epc autopilot: "), run.err)

    def test_epc_autopilot_plans_again_after_a_change_by_the_workspaces_own_bot_printing_no_watch_line_for_it(self):
        self.make("feat/x", 12, pull=13)
        self.host.epic(REPO, 33, (REPO, 12))
        self.epc("epic", "refresh", f"{REPO}#33")

        def own():
            self.host.feature(REPO, 14, "feat/y", pull=15, owner=BOT, author=BOT)
            self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 14))

        run = self.pilot(own, polls=2)
        self.assertEqual((run.status, run.ran()), (None, ["epc epic refresh 33"]))
        self.assertEqual([line for line in run.lines if not line.startswith("ran `")], [])

    def test_epc_autopilot_plans_again_once_a_branch_moved_on_origin_while_no_item_changed(self):
        self.make("feat/x", 12, pull=13)
        sha = []
        run = self.pilot(lambda: sha.append(self.advance(fetch=False)), polls=2)
        self.assertEqual(run.ran(), ["epc sync", "epc worktree merge --clean-only feat/x"])
        self.assertTrue(self.contains("feat/x", sha[0]))

    def test_epc_autopilot_run_twice_over_one_state_makes_each_change_once(self):
        self.make("feat/x", 12, pull=13)
        self.host.epic(REPO, 33, (REPO, 12))
        self.advance(fetch=False)
        first = self.pilot()
        head = git("rev-parse", "feat/x", cwd=self.primary)
        second = self.pilot()
        self.assertEqual(len(first.ran()), 3)
        self.assertEqual((second.ran(), second.lines), ([], []))
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)

    def test_a_second_epc_autopilot_in_a_workspace_refuses_in_one_line_naming_epc_watch_and_one_in_another_workspace_runs(self):
        other = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(other)])
        with autopilot.alone(self.ws):
            run = self.epc("autopilot", ok=False)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
            self.assertIn("epc watch", run.stderr)
            with autopilot.alone(other):
                pass

    def test_epc_autopilot_keeps_running_after_a_sync_removes_the_folder_it_was_started_in(self):
        checkout, _ = self.make("feat/x", 12, pull=13)
        self.merged_origin()
        run = self.pilot(cwd=checkout, polls=2)
        self.assertEqual((run.status, run.ran()), (None, ["epc sync"]))
        self.assertFalse(checkout.exists())

    def test_epc_autopilot_passes_sigterm_to_the_running_step_and_exits_0(self):
        self.advance(fetch=False)
        started, stopped = self.ws / "started", self.ws / "stopped"
        script = self.ws / "slow-epc"
        script.write_text(f"#!/bin/sh\ntrap 'echo term > {stopped}; exit 0' TERM\necho up > {started}\n"
                          "while :; do sleep 0.1; done\n")
        script.chmod(0o755)

        def terminate():
            while not started.exists():
                time.sleep(0.05)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=terminate, daemon=True).start()
        run = self.pilot(epc=[str(script)])
        self.assertEqual(run.status, 0)
        self.assertTrue(stopped.exists())

    def test_epc_autopilot_passes_a_sigterm_that_arrives_as_the_step_starts_to_the_step(self):
        self.advance(fetch=False)
        started, stopped = self.ws / "started", self.ws / "stopped"
        script = self.ws / "slow-epc"
        script.write_text(f"#!/bin/sh\ntrap 'echo term > {stopped}; exit 0' TERM\necho up > {started}\n"
                          "while :; do sleep 0.1; done\n")
        script.chmod(0o755)
        popen = subprocess.Popen

        def start_then_terminate(*args, **kwargs):
            proc = popen(*args, **kwargs)
            if args[0][0] != str(script):
                return proc
            while not started.exists():
                pass
            os.kill(os.getpid(), signal.SIGTERM)
            return proc

        with mock.patch("subprocess.Popen", start_then_terminate):
            run = self.pilot(epc=[str(script)])
        self.assertEqual(run.status, 0)
        self.assertTrue(stopped.exists())

    def test_a_sigterm_after_a_step_failed_to_start_stops_the_autopilot(self):
        self.advance(fetch=False)
        pilots, execute = [], autopilot.Autopilot.execute

        def recording(pilot, step):
            pilots.append(pilot)
            return execute(pilot, step)

        with mock.patch.object(autopilot.Autopilot, "execute", recording), self.assertRaises(OSError):
            self.pilot(epc=[str(self.ws / "missing-epc")])
        with self.assertRaises(autopilot.Stop):
            pilots[0].signalled(signal.SIGTERM, None)

    def test_epc_autopilot_outside_a_workspace_refuses_in_one_line(self):
        empty = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(empty)])
        run = subprocess.run([sys.executable, "-B", str(ROOT / "bin" / "epc"), "autopilot"], cwd=empty,
                             env=epc_env({**ENV, **self.host.env()}), capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)

    def test_many_polls_over_an_unchanging_state_leave_the_autopilots_held_state_the_same_size(self):
        self.make("feat/x", 12, pull=13)
        self.host.check_run(REPO, git("rev-parse", "HEAD", cwd=self.ws / "feat-x" / "repo"), "build", time=BEFORE)
        self.advance(name="feat-x.txt")

        def sizes(polls):
            kept = []
            run = self.pilot(polls=polls, keep=kept)
            pilot = kept[0]
            held = [pilot.printed, pilot.tried, pilot.carry, pilot.mark, pilot.watch.pushers, pilot.watch.bases,
                    pilot.watch.feature_issues, pilot.watch.histories]
            for target in pilot.watch.targets:
                held += [target.start, target.advanced, target.latest, target.checks, target.awaiting]
            return run.lines, [len(item) for item in held]

        short, long = sizes(2), sizes(30)
        self.assertEqual(short, long)
        self.assertGreater(len(short[0]), 0)


if __name__ == "__main__":
    unittest.main()
