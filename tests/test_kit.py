"""tests/kit.py: how it loads, and the environment it gives a test's processes."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from kit import ENV
from kit import KIT_BIN
from kit import ROOT
from kit import epc_env
from kit import tmp

from epicycle import layout
from epicycle import lock


class LoadTest(unittest.TestCase):
    def test_a_module_started_without_the_runner_ends_with_one_line_that_names_it(self) -> None:
        env = {name: value for name, value in os.environ.items() if name != "KIT_TEST_RUN"}
        for cwd, module in ((ROOT / "tests", "test_body"), (ROOT, "tests.test_body")):
            with self.subTest(module):
                run = subprocess.run(
                    [sys.executable, "-B", "-m", "unittest", module],
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual((run.returncode, len(run.stderr.splitlines())), (1, 1), run.stderr)
                self.assertIn("tests/run-tests", run.stderr)


class EnvTest(unittest.TestCase):
    def test_each_folder_of_the_environment_and_the_locks_folder_lie_in_the_run(self) -> None:
        with mock.patch.dict(os.environ, ENV, clear=True):
            folders = {"lock": Path(layout.cache_folder()) / lock.FOLDER}
        for name in ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "CLAUDE_CONFIG_DIR"):
            folders[name] = Path(ENV[name])
        run = Path(os.environ["KIT_TEST_RUN"]).resolve()
        for name, folder in folders.items():
            with self.subTest(name):
                self.assertTrue(folder.resolve().is_relative_to(run), folder)
        self.assertNotIn(lock.MARKER, ENV)

    def test_the_random_name_of_a_temporary_folder_has_no_vowel_and_no_digit(self) -> None:
        for folder in (Path(os.environ["KIT_TEST_RUN"]), tmp()):
            with self.subTest(folder):
                self.assertRegex(folder.name.rpartition(".")[2], r"\A[b-df-hj-np-tv-z]{8}\Z")

    def test_the_checkouts_epc_comes_first_on_path_ahead_of_a_path_a_test_sets(self) -> None:
        self.assertEqual(ENV["PATH"].split(os.pathsep)[0], str(KIT_BIN))
        for path in ("/own/bin", f"{KIT_BIN}{os.pathsep}/own/bin"):
            self.assertEqual(
                epc_env({"PATH": path})["PATH"].split(os.pathsep), [str(KIT_BIN), "/own/bin"]
            )
