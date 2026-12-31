"""`epc check` runs the checkout's check.task, or with --feature its check.feature."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import unittest
from collections.abc import Mapping
from pathlib import Path

import test_check_turns
from test_check_turns import TIMEOUT
from test_check_turns import WAITING
from test_check_turns import TurnCase
from test_check_turns import records
from test_epicycle import KIT_BIN
from test_epicycle import git


def setUpModule() -> None:
    test_check_turns.setUpModule()


def tearDownModule() -> None:
    test_check_turns.tearDownModule()


class CheckCommandTest(TurnCase):
    def epc_check(
        self, *args: str, cwd: Path, ok: bool = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """The result of `epc check` with args; its exit status is 0 where ok, else 1."""
        result = subprocess.run(
            [str(a) for a in self.epc_argv("check", *args)],
            cwd=cwd,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result

    def logged(self, name: str) -> str:
        return f'echo {name} "$(pwd -P)" >>{shlex.quote(str(self.log))} && {self.probe()}'

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines()

    def task_checkout(self, **entry: object) -> Path:
        checkout = self.plain_task(**entry)[2]
        self.log.unlink(missing_ok=True)
        return checkout

    def every_check(self) -> dict[str, str]:
        return {kind: self.logged(kind) for kind in ("commit", "task", "feature")}

    def test_epc_check_runs_check_task_from_the_checkout_root_in_a_turn_and_exits_0_when_it_passes(
        self,
    ) -> None:
        path = self.standalone({"check": self.every_check()})
        result = self.epc_check(cwd=path)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertEqual(self.lines(), [f"task {path.resolve()}"])
        self.in_turn()

    def test_epc_check_feature_runs_check_feature(self) -> None:
        path = self.standalone({"check": self.every_check()})
        self.epc_check("--feature", cwd=path)
        self.assertEqual(self.lines(), [f"feature {path.resolve()}"])
        self.in_turn()

    def test_epc_check_hands_its_check_the_kits_kind_and_base_over_its_callers(self) -> None:
        read = f'echo "$EPICYCLE_CHECK_KIND ${{EPICYCLE_CHECK_BASE-unset}}" >>{shlex.quote(str(self.log))}'
        path = self.standalone({"check": {"task": read, "feature": read}})
        env = dict(self.env, EPICYCLE_CHECK_KIND="commit", EPICYCLE_CHECK_BASE="inherited")
        self.epc_check(cwd=path, env=env)
        self.epc_check("--feature", cwd=path, env=env)
        self.assertEqual(self.lines(), ["task unset", "feature unset"])

    def test_epc_check_names_the_check_a_checkout_holding_check_commit_alone_lacks(self) -> None:
        path = self.standalone({"check": {"commit": "exit 3"}})
        for args, lacked in (((), "check.task"), (("--feature",), "check.feature")):
            with self.subTest(args=args):
                result = self.epc_check(*args, cwd=path)
                self.assertIn(lacked, result.stdout)
                self.assertEqual(result.stderr, "")

    def test_epc_check_from_a_subdirectory_runs_the_check_from_the_checkout_root(self) -> None:
        checkout = self.standalone({"check": self.logged("commit")})
        below = checkout / "below" / "deeper"
        below.mkdir(parents=True)
        self.epc_check(cwd=below)
        self.assertEqual(self.lines(), [f"commit {checkout.resolve()}"])
        self.in_turn()

    def test_epc_check_in_a_checkout_without_its_own_epicycle_json_runs_the_check_of_the_workspaces_entry_for_its_repo(
        self,
    ) -> None:
        checkout = self.task_checkout(check=self.logged("entry"))
        self.assertFalse((checkout / "epicycle.json").exists())
        self.epc_check(cwd=checkout)
        self.assertEqual(self.lines(), [f"entry {checkout.resolve()}"])
        self.in_turn()

    def test_epc_check_in_a_standalone_checkout_holding_its_own_epicycle_json_runs_its_check_in_a_turn(
        self,
    ) -> None:
        path = self.standalone({"check": self.logged("own")})
        self.epc_check(cwd=path)
        self.assertEqual(self.lines(), [f"own {path.resolve()}"])
        self.in_turn()

    def test_epc_check_shows_the_launchers_waiting_line_and_waits_while_another_turn_is_held(
        self,
    ) -> None:
        checkout = self.standalone({"check": self.probe()})
        status, out, err = self.waits(self.epc_argv("check"), checkout)
        self.assertEqual(status, 0, out + err)
        self.in_turn()

    def test_epc_check_run_inside_a_turn_runs_its_check_inside_that_turn(self) -> None:
        checkout = self.standalone({"check": self.probe()})
        marker = self.dir / "marker"
        argv = [
            KIT_BIN / "epc",
            "lock",
            "--",
            "sh",
            "-c",
            'printf %s "$EPICYCLE_TURN" >"$1"; shift; exec "$@"',
            "sh",
            marker,
            *self.epc_argv("check"),
        ]
        result = subprocess.run(
            [str(a) for a in argv],
            cwd=checkout,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(WAITING, result.stderr)
        (found,) = records(self.record)
        self.assertTrue(found["held"])
        self.assertEqual(found["marker"], marker.read_text())

    def test_epc_check_exits_1_with_one_line_naming_the_failed_check_and_its_exit_status(
        self,
    ) -> None:
        checkout = self.standalone({"check": "exit 3"})
        result = self.epc_check(cwd=checkout, ok=False)
        self.assertEqual(result.stderr, "epc check: the check `exit 3` failed (exit 3)\n")
        self.free()

    def test_epc_check_exits_1_on_a_refusal_by_the_lock_with_the_launchers_line_and_one_naming_the_lock(
        self,
    ) -> None:
        checkout = self.standalone({"check": self.probe()})
        blocked = self.dir / "blocked"
        blocked.write_text("a file\n")
        result = self.epc_check(
            cwd=checkout, ok=False, env=dict(self.env, EPICYCLE_CACHE=str(blocked / "cache"))
        )
        line = f"epc: cannot write {blocked / 'cache'}"
        self.assertTrue(
            result.stderr.startswith(
                f"epc check: epc lock refused the check `{self.probe()}`: {line}"
            ),
            result.stderr,
        )
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertEqual(result.stderr.count(line), 1, result.stderr)
        self.assertNotIn("failed (exit", result.stderr)
        self.assertEqual(records(self.record), [])

    def test_epc_check_of_a_check_exiting_75_reports_a_failed_check(self) -> None:
        checkout = self.standalone({"check": "exit 75"})
        result = self.epc_check(cwd=checkout, ok=False)
        self.assertEqual(result.stderr, "epc check: the check `exit 75` failed (exit 1)\n")

    def test_epc_check_whose_reader_goes_away_ends_with_its_checks_status_and_frees_the_turn(
        self,
    ) -> None:
        checkout = self.standalone()
        for check, status in (("true", 0), ("exit 3", 1)):
            with self.subTest(check=check):
                flood = f"yes | head -c 300000 >&2; {check}"
                (checkout / "epicycle.json").write_text(json.dumps({"check": flood}))
                process = self.unread(self.epc_argv("check"), checkout, "y")
                self.assertEqual(process.wait(timeout=TIMEOUT), status)
                self.free()

    def test_a_check_and_a_checkout_setup_that_read_stdin_find_it_empty(self) -> None:
        arm, done = self.dir / "arm", self.dir / "setup-done"
        setup = (
            f"if [ -e {shlex.quote(str(arm))} ]; then cat >/dev/null; "
            f"touch {shlex.quote(str(done))}; fi"
        )
        checkout = self.task_checkout(check="cat >/dev/null; echo done", checkout={"setup": setup})
        arm.touch()
        for argv, cwd in (
            (self.epc_argv("check"), checkout),
            (self.epc_argv("feature", "start", "feat/y"), self.ws),
        ):
            with self.subTest(argv=argv[3:]):
                self.assertEqual(self.piped(argv, cwd).wait(timeout=TIMEOUT), 0)
        self.assertTrue(done.exists())

    def test_epc_check_in_a_checkout_holding_no_check_warns_and_exits_0(self) -> None:
        checkout = self.task_checkout()
        self.hold()
        result = self.epc_check(cwd=checkout)
        self.assertRegex(
            result.stderr,
            r"\Aepc check: warning: plain has no check; .* the workspace's entry for plain\b.*\n\Z",
        )

    def test_epc_check_outside_a_git_checkout_refuses_in_one_line(self) -> None:
        outside = self.dir / "nowhere"
        outside.mkdir()
        result = self.epc_check(cwd=outside, ok=False)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("git checkout", result.stderr)

    def test_epc_check_in_a_checkout_outside_a_workspace_holding_no_epicycle_json_refuses_in_one_line(
        self,
    ) -> None:
        path = self.standalone()
        result = self.epc_check(cwd=path, ok=False)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(f"{path.resolve()} has no epicycle.json", result.stderr)
        self.assertIn("run `epc convert`", result.stderr)

    def test_epc_check_in_a_worktree_outside_the_workspace_runs_as_in_one_inside(self) -> None:
        self.task_checkout(check=self.logged("entry"))
        stray = self.dir / "stray"
        git("worktree", "add", "-q", "-b", "stray", str(stray), cwd=self.ws / "main" / "plain")
        self.epc_check(cwd=stray)
        (stray / "epicycle.json").write_text(json.dumps({"check": self.logged("own")}))
        self.epc_check(cwd=stray)
        ran = [f"{name} {stray.resolve()}" for name in ("entry", "own")]
        self.assertEqual(self.lines(), ran)
        with self.subTest("a copy of the worktree, which git records elsewhere"):
            copy = self.dir / "copy"
            shutil.copytree(stray, copy)
            self.assertIn("`git worktree repair`", self.epc_check(cwd=copy, ok=False).stderr)
            self.assertEqual(self.lines(), ran)


if __name__ == "__main__":
    unittest.main()
