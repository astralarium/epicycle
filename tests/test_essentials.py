"""Bare epc, epc -h, the refusals epc prints and the Python the kit runs under."""

from __future__ import annotations

import re
import subprocess
import sys
import unittest

import test_epicycle
from test_epicycle import EPC
from test_epicycle import KitTest


def setUpModule() -> None:
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    test_epicycle.tearDownModule()


class EssentialsTest(KitTest):
    def test_each_refusal_epc_prints_is_one_line(self) -> None:
        checkout = self.consumer()
        refusals = {
            ("worktree", "list"): (self.dir, "worktree list"),
            ("hook",): (checkout, "hook"),
            ("clone",): (self.dir, "clone"),
            ("worktree",): (self.dir, "worktree"),
            ("check",): (self.dir, "check"),
        }
        for args, (cwd, label) in refusals.items():
            with self.subTest(args=args):
                result = self.epc(cwd, *args, ok=False)
                printed = result.stderr.splitlines()
                self.assertEqual(len(printed), 1, result.stderr)
                self.assertRegex(printed[0], r"^epc %s: \S" % re.escape(label))

    def test_epc_with_no_command_prints_a_row_per_command_with_its_summary_and_exits_0(
        self,
    ) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(EPC)],
            cwd=self.dir,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.splitlines())
        for line in result.stdout.splitlines():
            with self.subTest(line=line):
                self.assertRegex(line, r"^epc [a-z]+( [a-z]+)? +\S")

    def test_epc_refuses_an_unknown_command_in_one_line(self) -> None:
        run = subprocess.run(
            [sys.executable, "-B", str(EPC), "bogus", "setup"],
            cwd=self.dir,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual((run.returncode, run.stdout), (2, ""))
        self.assertIn("invalid choice: 'bogus'", run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)


if __name__ == "__main__":
    unittest.main()
