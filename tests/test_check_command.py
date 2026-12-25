"""`epc check` runs the checkout's check.feature, or with --pr its check.pr."""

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
        return {kind: self.logged(kind) for kind in ("commit", "feature", "pr")}

    def test_epc_check_runs_check_feature_from_the_checkout_root_in_a_turn_and_exits_0_when_it_passes(
        self,
    ) -> None:
        path = self.standalone({"check": self.every_check()})
        result = self.epc_check(cwd=path)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertEqual(self.lines(), [f"feature {path.resolve()}"])
        self.in_turn()

    def test_epc_check_pr_runs_check_pr(self) -> None:
        path = self.standalone({"check": self.every_check()})
        self.epc_check("--pr", cwd=path)
        self.assertEqual(self.lines(), [f"pr {path.resolve()}"])
        self.in_turn()

    def test_epc_check_hands_its_check_the_kits_kind_and_base_over_its_callers(self) -> None:
        read = f'echo "$EPICYCLE_CHECK_KIND ${{EPICYCLE_CHECK_BASE-unset}}" >>{shlex.quote(str(self.log))}'
        path = self.standalone({"check": {"feature": read, "pr": read}})
        env = dict(self.env, EPICYCLE_CHECK_KIND="commit", EPICYCLE_CHECK_BASE="inherited")
        self.epc_check(cwd=path, env=env)
        self.epc_check("--pr", cwd=path, env=env)
        self.assertEqual(self.lines(), ["feature unset", "pr unset"])

    def test_epc_check_names_the_check_a_checkout_holding_check_commit_alone_lacks(self) -> None:
        path = self.standalone({"check": {"commit": "exit 3"}})
        for args, lacked in (((), "check.feature"), (("--pr",), "check.pr")):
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

    def test_epc_check_in_a_checkout_holding_no_check_warns_and_exits_0(self) -> None:
        checkout = self.task_checkout()
        self.hold()
        result = self.epc_check(cwd=checkout)
        self.assertEqual(
            result.stderr,
            "epc check: warning: plain holds no check; declare check.feature in the "
            "workspace's entry for plain\n",
        )

    def test_epc_check_outside_a_git_checkout_refuses_in_one_line(self) -> None:
        outside = self.dir / "nowhere"
        outside.mkdir()
        result = self.epc_check(cwd=outside, ok=False)
        self.assertEqual(
            result.stderr, "epc check: runs inside a git checkout; cd into a checkout\n"
        )

    def test_epc_check_in_a_checkout_outside_a_workspace_holding_no_epicycle_json_refuses_in_one_line(
        self,
    ) -> None:
        path = self.standalone()
        result = self.epc_check(cwd=path, ok=False)
        self.assertEqual(
            result.stderr,
            f"epc check: {path.resolve()} holds no epicycle.json, and no workspace lists "
            "this checkout; run `epc convert`\n",
        )

    def test_epc_check_asks_for_the_answer_in_a_worktree_outside_the_workspace(self) -> None:
        self.task_checkout(check=self.logged("entry"))
        stray = self.dir / "stray"
        git("worktree", "add", "-q", "-b", "stray", str(stray), cwd=self.ws / "main" / "plain")
        (stray / "epicycle.json").write_text(json.dumps({"check": self.logged("own")}))
        result = self.epc_check(cwd=stray, ok=False)
        self.assertIn("`epc repo manage plain`", result.stderr)
        self.assertFalse(self.log.exists())
        config = json.loads((self.ws / "epicycle.json").read_text())
        for managed, name in ((False, "entry"), (True, "own")):
            with self.subTest(managed=managed):
                config["repos"]["plain"]["managed"] = managed
                (self.ws / "epicycle.json").write_text(json.dumps(config))
                self.epc_check(cwd=stray)
                self.assertEqual(self.lines()[-1], f"{name} {stray.resolve()}")
        with self.subTest("a copy of the worktree, which git records elsewhere"):
            copy = self.dir / "copy"
            shutil.copytree(stray, copy)
            before = self.lines()
            self.assertIn("`git worktree repair`", self.epc_check(cwd=copy, ok=False).stderr)
            self.assertEqual(self.lines(), before)


if __name__ == "__main__":
    unittest.main()
