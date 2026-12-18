"""The environment table: each variable's read and the copy a child process takes."""

import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import cli  # noqa: E402
from epicycle import environment  # noqa: E402


class VariableTest(unittest.TestCase):
    def test_a_variable_unset_or_empty_reads_as_its_default_and_one_holding_no_default_as_the_empty_string(self):
        with mock.patch.dict(os.environ, {"EPICYCLE_REMOTE": "", "EPICYCLE_USER": ""}):
            os.environ.pop("EPICYCLE_GITHUB_API", None)
            os.environ.pop("EPICYCLE_AGENT", None)
            self.assertEqual(environment.REMOTE.read(), environment.REMOTE.default)
            self.assertEqual(environment.GITHUB_API.read(), "https://api.github.com")
            self.assertEqual(environment.USER.read(), "")
            self.assertEqual(environment.AGENT.read(), "")

    def test_a_read_takes_the_mapping_its_caller_passes_in_place_of_the_process_environment(self):
        with mock.patch.dict(os.environ, {"EPICYCLE_USER": "process"}):
            self.assertEqual(environment.USER.read({"EPICYCLE_USER": "given"}), "given")
            self.assertEqual(environment.USER.read({}), "")

    def test_a_read_takes_the_process_environment_as_it_stands_at_the_call(self):
        with mock.patch.dict(os.environ, {"EPICYCLE_USER": "first"}):
            self.assertEqual(environment.USER.read(), "first")
            os.environ["EPICYCLE_USER"] = "second"
            self.assertEqual(environment.USER.read(), "second")

    def test_the_copy_a_child_process_takes_holds_the_process_environment_less_the_names_given(self):
        with mock.patch.dict(os.environ, {"EPICYCLE_USER": "a", "EPICYCLE_AGENT": "1"}):
            taken = environment.copy(without=("EPICYCLE_USER",))
            self.assertNotIn("EPICYCLE_USER", taken)
            self.assertEqual(taken["EPICYCLE_AGENT"], "1")
            self.assertEqual(environment.copy(), dict(os.environ))
            self.assertIsNot(environment.copy(), os.environ)


class TableTest(unittest.TestCase):
    def test_epc_h_prints_each_listed_variable_with_its_help_and_leaves_git_and_the_shell_out(self):
        text = cli.Root.format_help(cli.parser())
        for variable in environment.VARIABLES:
            with self.subTest(variable=variable.name):
                found = re.search(rf"^  {variable.name} +(.+)$", text, re.M)
                if variable.listed:
                    self.assertIn(variable.help, found[1])
                else:
                    self.assertIsNone(found)

    def test_the_module_imports_os_alone(self):
        source = (ROOT / "lib" / "epicycle" / "environment.py").read_text()
        self.assertEqual(re.findall(r"^(?:import|from) (\S+)", source, re.M), ["__future__", "os"])

    def test_no_module_besides_the_table_touches_os_environ(self):
        paths = [ROOT / "bin" / "epc", *sorted((ROOT / "lib").rglob("*.py")), *sorted((ROOT / "hooks").glob("*")),
                 *sorted((ROOT / "packaging").glob("*.py"))]
        for path in paths:
            if path.is_file() and path.name != "environment.py":
                with self.subTest(path=path.name):
                    self.assertNotRegex(path.read_text(errors="replace"), r"os\.environ|os\.getenv")


if __name__ == "__main__":
    unittest.main()
