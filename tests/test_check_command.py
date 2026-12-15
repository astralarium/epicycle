"""epc check (bin/epc): the checkout's check.commit, or with --merge its check.merge, run from its root in
the machine's check turn.

The fixture workspaces and turns are test_check_turns.py's: tests/bin/epc first on PATH, the test's cache
folder the lock's; PROBE records whether the lock is held and the turn's marker.
"""

import json
import re
import shlex
import subprocess
import sys
import unittest

import test_check_turns
from test_check_turns import TIMEOUT, WAITING, TurnCase, records
from test_epicycle import EPC, KIT_BIN, git, run
from test_essentials import header, readme_rows

SUMMARY = "Run the checkout's check in the check turn"


def setUpModule():
    test_check_turns.setUpModule()


def tearDownModule():
    test_check_turns.tearDownModule()


class CheckCommandTest(TurnCase):
    def epc_check(self, *args, cwd, ok=True, env=None):
        """epc check with args, run from cwd; the result, its exit status 0 where ok, else 1."""
        result = subprocess.run([str(a) for a in self.epc_argv("check", *args)], cwd=cwd, env=env or self.env,
                                capture_output=True, text=True, timeout=TIMEOUT)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result

    def logged(self, name):
        """A check command logging name and its directory to self.log, then running PROBE."""
        return f"echo {name} \"$(pwd -P)\" >>{shlex.quote(str(self.log))} && {self.probe()}"

    def lines(self):
        return self.log.read_text().splitlines()

    def task_checkout(self, **entry):
        """The task worktree of plain, a repo whose workspace entry holds entry; the setup log emptied."""
        checkout = self.plain_task(**entry)[2]
        self.log.unlink(missing_ok=True)
        return checkout

    def standalone(self, config=None):
        """A git checkout outside every workspace, holding config as its epicycle.json where given."""
        path = self.dir / "alone"
        run("git", "init", "-q", "-b", "main", path, cwd=self.dir)
        if config is not None:
            (path / "epicycle.json").write_text(json.dumps(config))
        (path / "README.md").write_text("# alone\n")
        git("add", "-A", cwd=path)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: start", cwd=path)
        return path

    def test_epc_check_runs_check_commit_from_the_checkout_root_in_a_turn_and_exits_0_when_it_passes(self):
        checkout = self.task_checkout(check={"commit": self.logged("commit"), "merge": self.logged("merge")})
        self.epc_check(cwd=checkout)
        self.assertEqual(self.lines(), [f"commit {checkout.resolve()}"])
        self.in_turn()

    def test_epc_check_merge_runs_check_merge(self):
        checkout = self.task_checkout(check={"commit": self.logged("commit"), "merge": self.logged("merge")})
        self.epc_check("--merge", cwd=checkout)
        self.assertEqual(self.lines(), [f"merge {checkout.resolve()}"])
        self.in_turn()

    def test_epc_check_merge_runs_check_commit_in_a_checkout_whose_config_holds_no_check_merge(self):
        checkout = self.task_checkout(check={"commit": self.logged("commit")})
        self.epc_check("--merge", cwd=checkout)
        self.assertEqual(self.lines(), [f"commit {checkout.resolve()}"])
        self.in_turn()

    def test_epc_check_from_a_subdirectory_runs_the_check_from_the_checkout_root(self):
        checkout = self.task_checkout(check=self.logged("commit"))
        below = checkout / "below" / "deeper"
        below.mkdir(parents=True)
        self.epc_check(cwd=below)
        self.assertEqual(self.lines(), [f"commit {checkout.resolve()}"])
        self.in_turn()

    def test_epc_check_in_a_checkout_without_its_own_epicycle_json_runs_the_check_of_the_workspaces_entry_for_its_repo(
            self):
        checkout = self.task_checkout(check=self.logged("entry"))
        self.assertFalse((checkout / "epicycle.json").exists())
        self.epc_check(cwd=checkout)
        self.assertEqual(self.lines(), [f"entry {checkout.resolve()}"])
        self.in_turn()

    def test_epc_check_in_a_standalone_checkout_holding_its_own_epicycle_json_runs_its_check_in_a_turn(self):
        path = self.standalone({"check": self.logged("own")})
        self.epc_check(cwd=path)
        self.assertEqual(self.lines(), [f"own {path.resolve()}"])
        self.in_turn()

    def test_epc_check_shows_the_launchers_waiting_line_and_waits_while_another_turn_is_held(self):
        checkout = self.task_checkout(check=self.probe())
        status, out, err = self.waits(self.epc_argv("check"), checkout)
        self.assertEqual(status, 0, out + err)
        self.in_turn()

    def test_epc_check_run_inside_a_turn_runs_its_check_inside_that_turn(self):
        checkout = self.task_checkout(check=self.probe())
        marker = self.dir / "marker"
        argv = [KIT_BIN / "epc", "lock", "--", "sh", "-c", 'printf %s "$EPICYCLE_TURN" >"$1"; shift; exec "$@"', "sh",
                marker, *self.epc_argv("check")]
        result = subprocess.run([str(a) for a in argv], cwd=checkout, env=self.env, capture_output=True, text=True,
                                timeout=TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(WAITING, result.stderr)
        found, = records(self.record)
        self.assertTrue(found["held"])
        self.assertEqual(found["marker"], marker.read_text())

    def test_epc_check_exits_1_with_one_line_naming_the_failed_check_and_its_exit_status(self):
        checkout = self.task_checkout(check="exit 3")
        result = self.epc_check(cwd=checkout, ok=False)
        self.assertEqual(result.stderr, "epc check: the check `exit 3` failed (exit 3)\n")
        self.free()

    def test_epc_check_exits_1_on_a_refusal_by_the_lock_with_the_launchers_line_and_one_naming_the_lock(self):
        checkout = self.task_checkout(check=self.probe())
        blocked = self.dir / "blocked"
        blocked.write_text("a file\n")
        result = self.epc_check(cwd=checkout, ok=False, env=dict(self.env, EPICYCLE_CACHE=str(blocked / "cache")))
        line = f"epc: cannot write {blocked / 'cache'}"
        self.assertTrue(result.stderr.startswith(f"epc check: epc lock refused the check `{self.probe()}`: {line}"),
                        result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertEqual(result.stderr.count(line), 1, result.stderr)
        self.assertNotIn("failed (exit", result.stderr)
        self.assertEqual(records(self.record), [])

    def test_epc_check_of_a_check_exiting_75_reports_a_failed_check(self):
        checkout = self.task_checkout(check="exit 75")
        result = self.epc_check(cwd=checkout, ok=False)
        self.assertEqual(result.stderr, "epc check: the check `exit 75` failed (exit 1)\n")

    def test_epc_check_in_a_checkout_holding_no_check_warns_and_exits_0(self):
        checkout = self.task_checkout()
        self.hold()
        result = self.epc_check(cwd=checkout)
        self.assertEqual(result.stderr, "epc check: warning: plain holds no check; declare check.commit in the "
                                        "workspace's entry for plain\n")

    def test_epc_check_outside_a_git_checkout_refuses_in_one_line(self):
        outside = self.dir / "nowhere"
        outside.mkdir()
        result = self.epc_check(cwd=outside, ok=False)
        self.assertEqual(result.stderr, "epc check: runs inside a git checkout; cd into one\n")

    def test_epc_check_in_a_checkout_outside_a_workspace_holding_no_epicycle_json_refuses_in_one_line(self):
        path = self.standalone()
        result = self.epc_check(cwd=path, ok=False)
        self.assertEqual(result.stderr, f"epc check: {path.resolve()} holds no epicycle.json, and no workspace lists "
                                        "it; make a workspace of it: epc convert\n")

    def test_epc_check_in_a_worktree_outside_its_workspace_holding_no_epicycle_json_names_its_move_into_it(self):
        self.task_checkout(check="true")
        stray = self.dir / "stray"
        git("worktree", "add", "-q", "-b", "stray", str(stray), cwd=self.ws / "main" / "plain")
        result = self.epc_check(cwd=stray, ok=False)
        self.assertEqual(result.stderr, f"epc check: {stray.resolve()} holds no epicycle.json, and no workspace holds "
                                        "it; move this worktree into its workspace: epc convert --worktrees "
                                        f"{self.ws.resolve()}\n")

    def test_epc_check_prints_no_rename_hint(self):
        checkout = self.task_checkout(check="true")
        result = self.epc_check(cwd=checkout)
        self.assertEqual((result.stdout, result.stderr), ("", ""))

    def test_epc_check_h_prints_its_summary_then_its_paragraph_of_the_header(self):
        paragraph, = [p for p in header().strip().split("\n\n") if p.startswith("epc check ")]
        result = subprocess.run([sys.executable, "-B", str(EPC), "check", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual((result.returncode, result.stdout), (0, f"{SUMMARY}\n\n{paragraph}\n"))

    def test_the_readmes_commands_table_holds_the_epc_check_row_and_bare_epc_prints_its_summary(self):
        self.assertIn(("epc check", SUMMARY), readme_rows())
        result = subprocess.run([sys.executable, "-B", str(EPC)], cwd=self.dir, env=self.env, capture_output=True,
                                text=True, timeout=TIMEOUT)
        self.assertIn(("epc check", SUMMARY), [tuple(re.split(r" {2,}", line)) for line in result.stdout.splitlines()])


if __name__ == "__main__":
    unittest.main()
