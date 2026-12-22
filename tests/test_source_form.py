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
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *map(str, paths)], capture_output=True, text=True
        )

    def passes(self, path):
        result = self.form(path)
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_source_form_names_a_python_import_statement_importing_two_names_with_its_path_and_line(
        self,
    ):
        path = self.write("a.py", "import os\nimport re, sys\n")
        result = self.form(path)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, f"{path}:2: import statement imports more than one name\n")

    def test_source_form_passes_an_import_of_two_names_held_in_a_string(self):
        self.passes(
            self.write("a.py", 'CODE = "import os, sys"\nTEXT = """\nfrom x import a, b\n"""\n')
        )

    def test_source_form_names_a_lib_module_whose_docstring_runs_past_one_line(self):
        path = self.write("lib/epicycle/a.py", '"""One line.\n\nMore detail.\n"""\n')
        result = self.form(path)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, f"{path}:1: module docstring runs past one line\n")

    def test_source_form_passes_a_command_modules_docstring_of_one_line_then_its_usage_and_environment(
        self,
    ):
        self.passes(
            self.write(
                "lib/epicycle/check.py",
                '"""One line.\n\nUsage: check [path]\n\nEnvironment: A, the folder.\n"""\n',
            )
        )
        path = self.write("lib/epicycle/release.py", '"""One line.\n\nMore detail.\n"""\n')
        self.assertEqual(self.form(path).returncode, 1)

    def test_source_form_names_a_markdown_line_and_a_docstring_line_past_100_columns_with_path_and_line(
        self,
    ):
        md = self.write("a.md", f"# Title\n\n{LONG}\n")
        py = self.write(
            "b.py", f'"""One line."""\n\n\ndef f():\n    """Short.\n    {LONG}\n    """\n'
        )
        result = self.form(md, py)
        self.assertEqual(result.returncode, 1)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 2, result.stdout)
        self.assertTrue(lines[0].startswith(f"{md}:3: "), lines[0])
        self.assertTrue(lines[1].startswith(f"{py}:6: "), lines[1])

    def test_source_form_passes_front_matter_a_table_row_a_fenced_blocks_line_a_usage_line_opening_with_epc_a_line_holding_one_word_and_a_templates_line_past_100_columns(
        self,
    ):
        text = (
            f"---\ndescription: {LONG}\n---\n\n| {LONG} |\n\n```\n{LONG}\n```\n\n"
            f"  epc {LONG}\n\n{'x' * 120}\n"
        )
        self.passes(self.write("a.md", text))
        self.passes(self.write("skills/deliver/templates/pr.md.tmpl", f"{LONG}\n"))

    def test_source_form_names_a_front_matter_field_continued_on_an_indented_line(self):
        path = self.write("a.md", "---\nname: x\ndescription: a\n  b\n---\n\nText.\n")
        result = self.form(path)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stdout, f"{path}:4: front matter field continued on an indented line\n"
        )

    def test_source_form_exits_0_for_files_that_pass_and_1_for_one_that_fails(self):
        good = self.write("good.md", "# Title\n\nShort.\n")
        bad = self.write("bad.md", f"{LONG}\n")
        self.assertEqual(self.form(good).returncode, 0)
        self.assertEqual(self.form(good, bad).returncode, 1)

    def test_source_form_reads_nothing_under_tests_fixtures(self):
        self.passes(self.write("tests/fixtures/a.md", f"{LONG}\n"))

    def git_repo(self, rel, text):
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.write(rel, text)
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)
        subprocess.run(git + ["commit", "-qm", "base"], cwd=self.root, check=True)

    def same_code(self, *paths, cwd=None):
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--same-code", "HEAD", *paths],
            cwd=cwd or self.root,
            capture_output=True,
            text=True,
        )

    def test_source_form_same_code_passes_a_file_whose_docstrings_and_comments_alone_changed_since_the_revision(
        self,
    ):
        self.git_repo(
            "a.py", '"""Top."""\n\n\ndef f(x):\n    """Does f."""\n    # note\n    return x + 1\n'
        )
        self.write("a.py", '"""Other."""\n\n\ndef f(x):\n    return x + 1  # sum\n')
        result = self.same_code("a.py")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_source_form_same_code_passes_an_import_statement_split_into_one_statement_per_name(
        self,
    ):
        self.git_repo("a.py", "import os, sys\nfrom re import match, sub\n")
        self.write("a.py", "import os\nimport sys\nfrom re import match\nfrom re import sub\n")
        result = self.same_code("a.py")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_source_form_same_code_passes_a_body_holding_pass_in_place_of_its_one_docstring(self):
        self.git_repo("a.py", 'class A:\n    """Only a doc."""\n\n\ndef f():\n    """Doc."""\n')
        self.write("a.py", "class A:\n    pass\n\n\ndef f():\n    pass\n")
        result = self.same_code("a.py")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_source_form_same_code_names_a_file_whose_code_changed_since_the_revision_with_its_path_and_line(
        self,
    ):
        self.git_repo("a.py", "x = 1\n\n\ndef f():\n    return 1\n")
        self.write("a.py", "x = 1\n\n\ndef f():\n    return 2\n")
        result = self.same_code("a.py")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "a.py:5: code differs from HEAD\n")

    def test_source_form_same_code_names_a_constant_changed_from_1_to_true(self):
        self.git_repo("a.py", "x = 1\n")
        self.write("a.py", "x = True\n")
        result = self.same_code("a.py")
        self.assertEqual(result.stdout, "a.py:1: code differs from HEAD\n")

    def test_source_form_same_code_names_a_constant_changed_from_0_0_to_false(self):
        self.git_repo("a.py", "x = 0.0\n")
        self.write("a.py", "x = False\n")
        result = self.same_code("a.py")
        self.assertEqual(result.stdout, "a.py:1: code differs from HEAD\n")

    def test_source_form_same_code_names_a_path_the_revision_lacks(self):
        self.git_repo("a.py", "x = 1\n")
        self.write("b.py", "y = 2\n")
        result = self.same_code("b.py")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "b.py:1: missing at HEAD\n")

    def test_source_form_same_code_exits_0_where_every_path_passes_and_1_where_one_fails(self):
        self.git_repo("a.py", "x = 1\n")
        self.write("b.py", "y = 2\n")
        self.assertEqual(self.same_code("a.py").returncode, 0)
        self.assertEqual(self.same_code("a.py", "b.py").returncode, 1)

    def test_source_form_same_code_reads_a_path_relative_to_the_working_folder(self):
        self.git_repo("sub/a.py", "x = 1\n")
        result = self.same_code("a.py", cwd=self.root / "sub")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_source_form_same_code_names_a_path_holding_no_python_at_the_revision(self):
        self.git_repo("hook", "#!/bin/sh\nexit 0\n")
        result = self.same_code("hook")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "hook:1: not Python at HEAD\n")


if __name__ == "__main__":
    unittest.main()
