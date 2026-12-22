# ty: ignore
# ruff: noqa: ANN001, ANN202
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
        checkout = self.consumer(install=False)
        self.edit_config(checkout, bogus=1, check=5)
        refusals = {
            ("install", "v0.9.0"): (checkout, "install", 2),
            ("install",): (self.dir, "install", 1),
            ("worktree", "list"): (self.dir, "worktree list", 1),
            ("hook", "bogus"): (checkout, "hook", 1),
            ("clone",): (self.dir, "clone", 1),
            ("worktree",): (self.dir, "worktree", 1),
            ("check",): (self.dir, "check", 1),
        }
        for args, (cwd, label, lines) in refusals.items():
            with self.subTest(args=args):
                result = self.epc(cwd, *args, ok=False)
                printed = result.stderr.splitlines()
                self.assertEqual(len(printed), lines, result.stderr)
                for line in printed:
                    self.assertRegex(line, r"^epc %s: \S" % re.escape(label))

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

    def test_epc_host_setup_is_refused_as_an_unknown_command(self) -> None:
        def refusal(word):
            return subprocess.run(
                [sys.executable, "-B", str(EPC), word, "setup"],
                cwd=self.dir,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=60,
            )

        host, bogus = refusal("host"), refusal("bogus")
        self.assertEqual((host.returncode, host.stdout), (2, ""))
        self.assertIn("invalid choice: 'host'", host.stderr)
        self.assertEqual(len(host.stderr.splitlines()), 1, host.stderr)
        self.assertEqual(host.stderr, bogus.stderr.replace("'bogus'", "'host'"))


if __name__ == "__main__":
    unittest.main()
