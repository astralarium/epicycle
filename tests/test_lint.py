"""tests/lint: the ruff and mdformat checks of the kit's Python and Markdown."""

import importlib.machinery
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_epicycle import ROOT
from test_epicycle import git

LINT = ROOT / "tests" / "lint"
SKIPPED = os.environ.get("KIT_LINT") == "skip"
LONG = "word " * 30


def load_lint():
    loader = importlib.machinery.SourceFileLoader("kit_lint", str(LINT))
    spec = importlib.util.spec_from_loader("kit_lint", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Project:
    """A throwaway git repository holding a copy of the lint and its configs."""

    def __init__(self, test):
        self.root = Path(tempfile.mkdtemp(prefix="lint-test-"))
        test.addCleanup(shutil.rmtree, self.root)
        git("init", "-q", cwd=self.root)
        for name in ("ruff.toml", ".mdformat.toml", "tests/lint"):
            self.write(name, (ROOT / name).read_text())
        (self.root / "tests" / "lint").chmod(0o755)

    def write(self, name, text, track=False):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if track:
            git("add", name, cwd=self.root)
        return path

    def lint(self, *args, env=None, path=None):
        environment = {k: v for k, v in os.environ.items() if k != "KIT_LINT"}
        environment.update(env or {})
        if path is not None:
            environment["PATH"] = path
        return subprocess.run(
            [sys.executable, "-B", str(self.root / "tests" / "lint"), *args],
            cwd=self.root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )


@unittest.skipIf(SKIPPED, "KIT_LINT=skip")
class ToolTest(unittest.TestCase):
    def setUp(self):
        self.project = Project(self)

    def fails_naming(self, result, *names):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for name in names:
            self.assertIn(name, result.stdout + result.stderr)

    def passes(self, result):
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_the_lint_fails_naming_the_file_and_line_of_a_statement_importing_two_names(self):
        path = self.project.write("a.py", "import os, sys\n\nprint(os, sys)\n")
        self.fails_naming(self.project.lint(str(path)), "a.py:1:")

    def test_the_lint_fails_naming_the_file_and_line_of_an_f_string_that_reuses_its_outer_quote(
        self,
    ):
        path = self.project.write("a.py", 'x = {"k": 1}\nprint(f"{x["k"]}")\n')
        self.fails_naming(self.project.lint(str(path)), "a.py:2:")

    def test_the_lint_fails_naming_a_docstring_line_and_a_comment_line_past_100_columns(self):
        doc = self.project.write(
            "a.py", f'def f():\n    """Short.\n\n    {LONG.strip()}\n    """\n'
        )
        comment = self.project.write("b.py", f"x = 1\n# {LONG.strip()}\n")
        self.fails_naming(self.project.lint(str(doc), str(comment)), "a.py:4:", "b.py:2:")

    def test_the_lint_passes_a_docstring_line_holding_one_long_word_and_a_comment_holding_one_url(
        self,
    ):
        word = "x" * 130
        doc = self.project.write("a.py", f'def f():\n    """Short.\n\n    {word}\n    """\n')
        comment = self.project.write("b.py", f"x = 1\n# https://example.com/{word}\n")
        self.passes(self.project.lint(str(doc), str(comment)))

    def test_the_lint_passes_a_test_name_and_a_string_past_100_columns_that_ruff_format_leaves(
        self,
    ):
        name = "test_" + "a_long_name_" * 12
        path = self.project.write(
            "a.py",
            f'class T:\n    def {name}(\n        self,\n    ):\n        pass\n\n\nX = "{"y" * 120}"\n',
        )
        self.passes(self.project.lint(str(path)))

    def test_the_lint_fails_naming_a_python_file_ruff_format_would_rewrite_and_tests_lint_fix(self):
        path = self.project.write("a.py", "x=1\n")
        self.fails_naming(self.project.lint(str(path)), "a.py", "tests/lint --fix")

    def test_the_lint_fails_naming_a_markdown_file_mdformat_would_rewrite_and_tests_lint_fix(self):
        path = self.project.write("a.md", "* item\n")
        self.fails_naming(self.project.lint(str(path)), "a.md", "tests/lint --fix")

    def test_tests_lint_fix_rewrites_a_file_each_formatter_would_rewrite_and_the_lint_then_passes(
        self,
    ):
        py = self.project.write("a.py", "x=1\n")
        md = self.project.write("a.md", "* item\n")
        self.passes(self.project.lint("--fix", str(py), str(md)))
        self.assertEqual(py.read_text(), "x = 1\n")
        self.assertEqual(md.read_text(), "- item\n")
        self.passes(self.project.lint(str(py), str(md)))

    def test_the_lint_leaves_a_md_tmpl_file_unread(self):
        path = self.project.write(
            "skills/plan/templates/feature.md.tmpl", "* <the question>\n", track=True
        )
        self.passes(self.project.lint(str(path)))
        self.passes(self.project.lint())

    def test_the_lint_reads_each_tracked_python_source_outside_tests_fixtures_scripts_included(
        self,
    ):
        self.project.write("a.py", "x=1\n", track=True)
        self.project.write("bin/tool", "#!/usr/bin/env python3\ny=2\n", track=True)
        self.project.write("hook", "#!/bin/sh\nz=3\n", track=True)
        self.project.write("tests/fixtures/f.py", "w=4\n", track=True)
        self.project.write("untracked.py", "v=5\n")
        result = self.project.lint()
        self.fails_naming(result, "a.py", "bin/tool")
        output = result.stdout + result.stderr
        for name in ("hook", "f.py", "untracked.py"):
            self.assertNotIn(name, output)

    def test_the_lint_given_paths_reads_those_paths_alone(self):
        self.project.write("bad.py", "x=1\n", track=True)
        good = self.project.write("good.py", "x = 1\n", track=True)
        self.passes(self.project.lint(str(good)))

    def test_the_lint_skips_a_given_path_under_tests_fixtures(self):
        path = self.project.write("tests/fixtures/f.py", "x=1\n")
        self.passes(self.project.lint(str(path)))


class ToolVersionTest(unittest.TestCase):
    """The version checks run fake tools, and no real one."""

    def setUp(self):
        self.project = Project(self)
        self.bin = Path(tempfile.mkdtemp(prefix="lint-bin-"))
        self.addCleanup(shutil.rmtree, self.bin)
        self.lint_module = load_lint()
        self.pins = self.lint_module.PINS

    def fake(self, name, output):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\necho '{output}'\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def pinned(self, **versions):
        pins = dict(self.pins, **versions)
        self.fake("ruff", f"ruff {pins['ruff']}")
        self.fake(
            "mdformat",
            f"mdformat {pins['mdformat']} (mdformat-gfm {pins['mdformat-gfm']}, "
            f"mdformat_frontmatter {pins['mdformat-frontmatter']})",
        )

    def lint(self):
        target = self.project.write("a.py", "x = 1\n")
        return self.project.lint(str(target), path=str(self.bin))

    def one_line(self, result):
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)

    def test_the_lint_fails_in_one_line_naming_the_install_command_where_ruff_or_mdformat_is_missing(
        self,
    ):
        install = self.lint_module.INSTALL
        self.assertIn(f"ruff=={self.pins['ruff']}", install)
        self.pinned()
        (self.bin / "ruff").unlink()
        result = self.lint()
        self.one_line(result)
        self.assertIn(f"`{install}`", result.stderr)
        self.pinned()
        (self.bin / "mdformat").unlink()
        result = self.lint()
        self.one_line(result)
        self.assertIn(f"`{install}`", result.stderr)

    def test_the_lint_fails_in_one_line_naming_the_pin_where_ruff_mdformat_or_a_plugin_is_at_another_version(
        self,
    ):
        for name in self.pins:
            with self.subTest(tool=name):
                self.pinned(**{name: "0.0.1"})
                result = self.lint()
                self.one_line(result)
                self.assertIn(f"{name} is 0.0.1, not {self.pins[name]}", result.stderr)

    def test_with_kit_lint_skip_the_lint_passes_and_says_the_lint_was_skipped(self):
        target = self.project.write("a.py", "x=1\n")
        result = self.project.lint(str(target), env={"KIT_LINT": "skip"}, path=str(self.bin))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped", result.stdout)
        self.assertIn("KIT_LINT", result.stdout)

    def test_with_kit_lint_skip_the_lints_tests_that_run_a_tool_skip_naming_kit_lint(self):
        env = dict(os.environ, KIT_LINT="skip")
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "unittest",
                "-v",
                "test_lint.ToolTest",
                "test_lint.KitLintTest",
            ],
            cwd=ROOT / "tests",
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped 'KIT_LINT=skip'", result.stderr)
        self.assertNotIn("... ok", result.stderr)


@unittest.skipIf(SKIPPED, "KIT_LINT=skip")
class KitLintTest(unittest.TestCase):
    def test_the_lint_passes_the_kit(self):
        result = subprocess.run(
            [sys.executable, "-B", str(LINT)], cwd=ROOT, capture_output=True, text=True, timeout=300
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
