"""The environment table: each variable's read and the copy a child process takes."""

from __future__ import annotations

import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import environment  # noqa: E402


class VariableTest(unittest.TestCase):
    def test_a_variable_unset_or_empty_reads_as_its_default_and_one_holding_no_default_as_the_empty_string(
        self,
    ) -> None:
        with mock.patch.dict(os.environ, {"EPICYCLE_GITHUB_GIT": "", "EPICYCLE_MODELS": ""}):
            os.environ.pop("EPICYCLE_GITHUB_API", None)
            os.environ.pop("EPICYCLE_AGENT", None)
            self.assertEqual(environment.GITHUB_GIT.read(), "https://github.com")
            self.assertEqual(environment.GITHUB_API.read(), "https://api.github.com")
            self.assertEqual(environment.MODELS.read(), "")
            self.assertEqual(environment.AGENT.read(), "")

    def test_a_read_takes_the_process_environment_as_it_stands_at_the_call(self) -> None:
        with mock.patch.dict(os.environ, {"EPICYCLE_MODELS": "first"}):
            self.assertEqual(environment.MODELS.read(), "first")
            os.environ["EPICYCLE_MODELS"] = "second"
            self.assertEqual(environment.MODELS.read(), "second")

    def test_the_copy_a_child_process_takes_holds_the_process_environment_less_the_names_given(
        self,
    ) -> None:
        with mock.patch.dict(os.environ, {"EPICYCLE_MODELS": "a", "EPICYCLE_AGENT": "1"}):
            taken = environment.copy(without=("EPICYCLE_MODELS",))
            self.assertNotIn("EPICYCLE_MODELS", taken)
            self.assertEqual(taken["EPICYCLE_AGENT"], "1")
            self.assertEqual(environment.copy(), dict(os.environ))
            self.assertIsNot(environment.copy(), os.environ)


class TableTest(unittest.TestCase):
    def test_the_module_imports_os_alone(self) -> None:
        source = (ROOT / "lib" / "epicycle" / "environment.py").read_text()
        self.assertEqual(re.findall(r"^(?:import|from) (\S+)", source, re.M), ["__future__", "os"])


if __name__ == "__main__":
    unittest.main()
