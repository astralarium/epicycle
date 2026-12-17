"""tests/source_form.py: the form checks of Markdown and Python sources."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "source_form.py"
LONG = "word " * 21


class SourceFormTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def form(self, *paths):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *map(str, paths)],
                              capture_output=True, text=True)

    def passes(self, path):
        result = self.form(path)
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_source_form_names_a_python_import_statement_importing_two_names_with_its_path_and_line(self):
        path = self.write("a.py", "import os\nimport re, sys\n")
        result = self.form(path)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, f"{path}:2: import statement imports more than one name\n")

    def test_source_form_passes_an_import_of_two_names_held_in_a_string(self):
        self.passes(self.write("a.py", 'CODE = "import os, sys"\nTEXT = """\nfrom x import a, b\n"""\n'))

    def test_source_form_names_a_lib_module_whose_docstring_runs_past_one_line(self):
        path = self.write("lib/epicycle/a.py", '"""One line.\n\nMore detail.\n"""\n')
        result = self.form(path)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, f"{path}:1: module docstring runs past one line\n")

    def test_source_form_passes_a_command_modules_docstring_of_one_line_then_its_usage_and_environment(self):
        self.passes(self.write("lib/epicycle/check.py",
                               '"""One line.\n\nUsage: check [path]\n\nEnvironment: A, the folder.\n"""\n'))
        path = self.write("lib/epicycle/release.py", '"""One line.\n\nMore detail.\n"""\n')
        self.assertEqual(self.form(path).returncode, 1)

    def test_source_form_names_a_markdown_line_and_a_docstring_line_past_100_columns_with_path_and_line(self):
        md = self.write("a.md", f"# Title\n\n{LONG}\n")
        py = self.write("b.py", f'"""One line."""\n\n\ndef f():\n    """Short.\n    {LONG}\n    """\n')
        result = self.form(md, py)
        self.assertEqual(result.returncode, 1)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 2, result.stdout)
        self.assertTrue(lines[0].startswith(f"{md}:3: "), lines[0])
        self.assertTrue(lines[1].startswith(f"{py}:6: "), lines[1])

    def test_source_form_passes_front_matter_a_table_row_a_fenced_blocks_line_a_usage_line_opening_with_epc_a_line_holding_one_word_and_a_templates_line_past_100_columns(self):
        text = (f"---\ndescription: {LONG}\n---\n\n| {LONG} |\n\n```\n{LONG}\n```\n\n"
                f"  epc {LONG}\n\n{'x' * 120}\n")
        self.passes(self.write("a.md", text))
        self.passes(self.write("skills/deliver/templates/pr.md", f"{LONG}\n"))

    def test_source_form_names_a_front_matter_field_continued_on_an_indented_line(self):
        path = self.write("a.md", "---\nname: x\ndescription: a\n  b\n---\n\nText.\n")
        result = self.form(path)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, f"{path}:4: front matter field continued on an indented line\n")

    def test_source_form_exits_0_for_files_that_pass_and_1_for_one_that_fails(self):
        good = self.write("good.md", "# Title\n\nShort.\n")
        bad = self.write("bad.md", f"{LONG}\n")
        self.assertEqual(self.form(good).returncode, 0)
        self.assertEqual(self.form(good, bad).returncode, 1)

    def test_source_form_reads_nothing_under_tests_fixtures(self):
        self.passes(self.write("tests/fixtures/a.md", f"{LONG}\n"))


if __name__ == "__main__":
    unittest.main()
