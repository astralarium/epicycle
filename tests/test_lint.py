"""tests/lint: the checks of the kit's Python, Markdown, shell scripts and workflows."""

from __future__ import annotations

import ast
import configparser
import importlib.machinery
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from collections.abc import Mapping
from pathlib import Path

from test_epicycle import ROOT
from test_epicycle import git

LINT = ROOT / "tests" / "lint"
SKIPPED = os.environ.get("KIT_LINT") == "skip"
LONG = "word " * 30
IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false")
# The `lib/` modules run as commands: their docstrings hold a Usage and an Environment too.
COMMAND_MODULES = {"check.py", "launcher.py", "release.py"}


def load_lint() -> types.ModuleType:
    loader = importlib.machinery.SourceFileLoader("kit_lint", str(LINT))
    spec = importlib.util.spec_from_loader("kit_lint", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Project:
    """A throwaway git repository holding a copy of the lint and its configs."""

    def __init__(self, test: unittest.TestCase) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="lint-test-"))
        test.addCleanup(shutil.rmtree, self.root)
        git("init", "-q", cwd=self.root)
        for name in ("ruff.toml", "ty.toml", ".mdformat.toml", ".vale.ini", "tests/lint"):
            self.write(name, (ROOT / name).read_text())
        if (ROOT / ".vale").is_dir():
            shutil.copytree(ROOT / ".vale", self.root / ".vale")
        (self.root / "tests" / "lint").chmod(0o755)
        (self.root / "lib").mkdir()

    def write(self, name: str, text: str, track: bool = False) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if track:
            git("add", name, cwd=self.root)
        return path

    def commit(self, *names: str) -> str:
        """Commits the named files, the lint and its configs aside; the commit."""
        git("add", *names, cwd=self.root)
        git(*IDENTITY, "commit", "-q", "-m", "x", cwd=self.root)
        return git("rev-parse", "HEAD", cwd=self.root)

    def lint(
        self, *args: str, env: Mapping[str, str] | None = None, path: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        environment = {
            k: v for k, v in os.environ.items() if k not in ("KIT_LINT", "EPICYCLE_CHECK_BASE")
        }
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


class ValeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        """Installs Vale's grammar, so each throwaway project copies it and needs no network."""
        if shutil.which("vale"):
            subprocess.run(
                ["vale", "--no-global", "sync", "--if-needed"],
                cwd=ROOT,
                check=True,
                capture_output=True,
            )


@unittest.skipIf(SKIPPED, "KIT_LINT=skip")
class ToolTest(ValeTest):
    def setUp(self) -> None:
        self.project = Project(self)

    def fails_naming(self, result: subprocess.CompletedProcess[str], *names: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for name in names:
            self.assertIn(name, result.stdout + result.stderr)

    def passes(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_the_lint_fails_naming_the_file_and_line_of_a_statement_importing_two_names(
        self,
    ) -> None:
        path = self.project.write("a.py", "import os, sys\n\nprint(os, sys)\n")
        self.fails_naming(self.project.lint(str(path)), "a.py:1:")

    def test_the_lint_fails_naming_the_file_and_line_of_an_f_string_that_reuses_its_outer_quote(
        self,
    ) -> None:
        path = self.project.write("a.py", 'x = {"k": 1}\nprint(f"{x["k"]}")\n')
        self.fails_naming(self.project.lint(str(path)), "a.py:2:")

    def test_the_lint_fails_naming_a_docstring_line_and_a_comment_line_past_100_columns(
        self,
    ) -> None:
        doc = self.project.write(
            "a.py", f'def f():\n    """Short.\n\n    {LONG.strip()}\n    """\n'
        )
        comment = self.project.write("b.py", f"x = 1\n# {LONG.strip()}\n")
        self.fails_naming(self.project.lint(str(doc), str(comment)), "a.py:4:", "b.py:2:")

    def test_the_lint_passes_a_docstring_line_holding_one_long_word_and_a_comment_holding_one_url(
        self,
    ) -> None:
        word = "x" * 130
        doc = self.project.write(
            "a.py", f'def f() -> None:\n    """Short.\n\n    {word}\n    """\n'
        )
        comment = self.project.write("b.py", f"x = 1\n# https://example.com/{word}\n")
        self.passes(self.project.lint(str(doc), str(comment)))

    def test_the_lint_passes_a_test_name_and_a_string_past_100_columns_that_ruff_format_leaves(
        self,
    ) -> None:
        name = "test_" + "a_long_name_" * 12
        path = self.project.write(
            "a.py",
            f'class T:\n    def {name}(\n        self,\n    ) -> None:\n        pass\n\n\nX = "{"y" * 120}"\n',
        )
        self.passes(self.project.lint(str(path)))

    def test_the_lint_fails_naming_a_python_file_ruff_format_would_rewrite_and_tests_lint_fix(
        self,
    ) -> None:
        path = self.project.write("a.py", "x=1\n")
        self.fails_naming(self.project.lint(str(path)), "a.py", "tests/lint --fix")

    def test_the_lint_fails_naming_a_markdown_file_mdformat_would_rewrite_and_tests_lint_fix(
        self,
    ) -> None:
        path = self.project.write("a.md", "* item\n")
        self.fails_naming(self.project.lint(str(path)), "a.md", "tests/lint --fix")

    def test_tests_lint_fix_rewrites_a_file_each_formatter_would_rewrite_and_the_lint_then_passes(
        self,
    ) -> None:
        py = self.project.write("a.py", "x=1\n")
        md = self.project.write("a.md", "* item\n")
        self.passes(self.project.lint("--fix", str(py), str(md)))
        self.assertEqual(py.read_text(), "x = 1\n")
        self.assertEqual(md.read_text(), "- item\n")
        self.passes(self.project.lint(str(py), str(md)))

    def test_the_lint_reads_a_md_tmpl_file_for_a_models_name_alone(self) -> None:
        path = self.project.write(
            "skills/plan/templates/feature.md.tmpl",
            "* <the question>. We hold it.\n\n- one of:\n\n  - ends with\n",
            track=True,
        )
        self.passes(self.project.lint(str(path)))
        self.passes(self.project.lint())

    def test_the_lint_reads_each_tracked_python_source_outside_tests_fixtures_scripts_included(
        self,
    ) -> None:
        self.project.write("a.py", "x=1\n", track=True)
        self.project.write("bin/tool", "#!/usr/bin/env python3\ny=2\n", track=True)
        self.project.write("hook", "#!/bin/sh\necho 3\n", track=True)
        self.project.write("tests/fixtures/f.py", "w=4\n", track=True)
        self.project.write("untracked.py", "v=5\n")
        result = self.project.lint()
        self.fails_naming(result, "a.py", "bin/tool")
        output = result.stdout + result.stderr
        for name in ("hook", "f.py", "untracked.py"):
            self.assertNotIn(name, output)

    def test_given_paths_each_tool_reads_those_of_its_kind_alone(self) -> None:
        self.project.write("bad.py", "x=1\n", track=True)
        self.project.write("bad.md", "* One. Two.\n", track=True)
        self.project.write("bin/bad", "#!/bin/sh\necho $1\n", track=True)
        self.project.write(".github/workflows/bad.yml", "on: push\n", track=True)
        good = self.project.write("good.py", "x = 1\n", track=True)
        self.passes(self.project.lint(str(good)))

    def test_the_lint_fails_naming_a_shellcheck_finding_of_a_script_without_an_extension(
        self,
    ) -> None:
        self.project.write("bin/tool", "#!/usr/bin/env bash\necho $1\n", track=True)
        self.project.write("bin/other", "#!/bin/sh\necho $1\n", track=True)
        result = self.project.lint(env={"SHELLCHECK_OPTS": "--exclude=SC2086"})
        self.fails_naming(result, "bin/tool:2:", "bin/other:2:", "SC2086")

    def test_the_lint_fails_naming_an_actionlint_finding_of_a_workflow(self) -> None:
        self.project.write(
            ".github/workflows/a.yml",
            "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: echo ${{ nope }}\n      - run: echo $1\n",
            track=True,
        )
        # The second step's finding is ShellCheck's, which actionlint runs.
        self.fails_naming(self.project.lint(), "a.yml:6:", "a.yml:7:", "SC2086")

    def test_the_lint_skips_a_given_path_under_tests_fixtures(self) -> None:
        path = self.project.write("tests/fixtures/f.py", "x=1\n")
        self.passes(self.project.lint(str(path)))

    def test_the_lint_passes_a_compact_table_and_fails_naming_a_padded_one(self) -> None:
        compact = self.project.write("a.md", "| a | b |\n| -- | -- |\n| value | c |\n")
        self.passes(self.project.lint(str(compact)))
        padded = self.project.write("b.md", "| a     | b   |\n| ----- | --- |\n| value | c   |\n")
        self.fails_naming(self.project.lint(str(padded)), "b.md", "tests/lint --fix")

    def test_the_lint_fails_naming_a_vale_error_that_the_users_vale_config_leaves_out(
        self,
    ) -> None:
        md = self.project.write("a.md", "One. Two.\n")
        py = self.project.write("a.py", '"""One. Two."""\n')
        config = self.project.write("user/vale.ini", "[*]\n")
        result = self.project.lint(str(md), str(py), env={"VALE_CONFIG_PATH": str(config)})
        self.fails_naming(result, "a.md:1:", "a.py:1:")

    def test_the_lint_refuses_an_option_or_a_folder_with_its_usage_and_skips_a_missing_path(
        self,
    ) -> None:
        path = str(self.project.write("a.py", "x = 1\n"))
        for args in (("--check",), (path, "--fix"), (str(self.project.root / "lib"),)):
            with self.subTest(args=args):
                result = self.project.lint(*args)
                self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn("tests/lint [--fix] [<path>...]", result.stderr)
        link = self.project.root / "link"
        link.symlink_to("lib")
        self.passes(self.project.lint(path, str(link), str(self.project.root / "gone.py")))


@unittest.skipIf(SKIPPED, "KIT_LINT=skip")
class TypeTest(ValeTest):
    def setUp(self) -> None:
        self.project = Project(self)

    def fails_naming(self, result: subprocess.CompletedProcess[str], *names: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for name in names:
            self.assertIn(name, result.stdout)

    def passes(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_the_lint_fails_naming_the_file_and_line_of_a_call_whose_argument_has_the_wrong_type(
        self,
    ) -> None:
        path = self.project.write("a.py", 'def f(x: int) -> None:\n    pass\n\n\nf("a")\n')
        self.fails_naming(self.project.lint(str(path)), "a.py:5:")

    def test_the_lint_fails_naming_a_type_finding_in_a_script_without_an_extension(self) -> None:
        path = self.project.write("bin/tool", '#!/usr/bin/env python3\nx: int = "a"\n')
        self.fails_naming(self.project.lint(str(path)), "bin/tool:2:")

    def test_the_lint_given_one_path_names_a_call_in_another_tracked_file_that_the_change_breaks(
        self,
    ) -> None:
        changed = self.project.write("a.py", "def f(x: int) -> None:\n    pass\n", track=True)
        self.project.write("b.py", "from a import f\n\nf(1)\n", track=True)
        self.passes(self.project.lint(str(changed)))
        changed.write_text("def f(x: str) -> None:\n    pass\n")
        self.fails_naming(self.project.lint(str(changed)), "b.py:3:")

    def test_the_lint_fails_naming_the_file_and_line_of_a_parameter_and_of_a_return_unannotated(
        self,
    ) -> None:
        path = self.project.write(
            "a.py",
            "def f(x) -> None:\n    pass\n\n\ndef g(x: int):\n    return x\n",
        )
        self.fails_naming(self.project.lint(str(path)), "a.py:1:", "a.py:5:")

    def test_the_lint_fails_naming_a_bare_dict_annotation_and_a_parameter_annotated_any(
        self,
    ) -> None:
        bare = self.project.write("a.py", "def f(x: dict) -> None:\n    pass\n")
        loose = self.project.write(
            "b.py", "from typing import Any\n\n\ndef f(x: Any) -> None:\n    pass\n"
        )
        self.fails_naming(self.project.lint(str(bare), str(loose)), "a.py:1:", "b.py:4:")

    def test_the_lint_passes_keyword_arguments_annotated_any(self) -> None:
        path = self.project.write(
            "a.py", "from typing import Any\n\n\ndef f(**options: Any) -> None:\n    pass\n"
        )
        self.passes(self.project.lint(str(path)))

    def test_the_lint_fails_naming_a_blanket_ignore_comment_and_one_that_hides_no_finding(
        self,
    ) -> None:
        blanket = self.project.write("a.py", 'x: int = "a"  # ty: ignore\n')
        unused = self.project.write("b.py", "x = 1  # ty: ignore[invalid-assignment]\n")
        self.fails_naming(self.project.lint(str(blanket), str(unused)), "a.py:1:", "b.py:1:")

    def test_the_lint_fails_naming_a_type_finding_marked_type_ignore_on_its_line_or_file(
        self,
    ) -> None:
        line = self.project.write("a.py", 'x: int = "a"  # type: ignore\n')
        file = self.project.write("b.py", '# type: ignore\nx: int = "a"\n')
        self.fails_naming(self.project.lint(str(line), str(file)), "a.py:1:", "b.py:2:")

    def test_the_lint_fails_naming_a_read_through_os_environ_os_getenv_and_a_name_from_os(
        self,
    ) -> None:
        paths = [
            self.project.write("a.py", "import os\n\nprint(os.environ)\n"),
            self.project.write("b.py", 'import os\n\nprint(os.getenv("A"))\n'),
            self.project.write("c.py", "from os import environ\n\nprint(environ)\n"),
        ]
        result = self.project.lint(*map(str, paths))
        self.fails_naming(result, "a.py:3:", "b.py:3:", "c.py:1:")
        self.assertIn("lib/epicycle/environment.py", result.stdout)

    def test_the_lint_passes_os_environ_in_the_environment_module_and_under_tests(self) -> None:
        paths = [
            self.project.write(name, "import os\n\nprint(os.environ)\n")
            for name in ("lib/epicycle/environment.py", "tests/a.py")
        ]
        self.passes(self.project.lint(*map(str, paths)))

    def test_the_lint_fails_naming_a_type_finding_that_the_users_ty_config_turns_off(self) -> None:
        path = self.project.write("a.py", 'x: int = "a"\n')
        config = self.project.write("user/ty/ty.toml", '[rules]\nall = "ignore"\n')
        for name, value in (
            ("XDG_CONFIG_HOME", config.parent.parent),
            ("TY_CONFIG_FILE", config),
        ):
            with self.subTest(variable=name):
                result = self.project.lint(str(path), env={name: str(value)})
                self.fails_naming(result, "a.py:1:")

    def test_the_lint_skips_a_type_finding_under_tests_fixtures(self) -> None:
        self.project.write("tests/fixtures/f.py", 'x: int = "a"\n', track=True)
        self.project.write("a.py", "x = 1\n", track=True)
        self.passes(self.project.lint())


@unittest.skipIf(SKIPPED, "KIT_LINT=skip")
class ProseTest(ValeTest):
    def setUp(self) -> None:
        self.project = Project(self)

    def fails_naming(self, result: subprocess.CompletedProcess[str], *names: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for name in names:
            self.assertIn(name, result.stdout)

    def passes(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_the_lint_fails_naming_the_file_and_line_of_a_markdown_sentence_that_starts_mid_line(
        self,
    ) -> None:
        path = self.project.write("a.md", "# Title\n\nOne here. Two here.\nThree. `x` is four.\n")
        self.fails_naming(self.project.lint(str(path)), "a.md:3:", "a.md:4:")

    def test_the_lint_fails_naming_the_file_and_line_of_a_docstring_sentence_that_starts_mid_line(
        self,
    ) -> None:
        module = self.project.write("a.py", '"""Top.\nOne here. Two here.\n"""\n')
        script = self.project.write(
            "bin/epc", '#!/usr/bin/env python3\ndef f():\n    """One. Two."""\n'
        )
        self.fails_naming(self.project.lint(str(module), str(script)), "a.py:2:", "bin/epc:3:")

    def test_the_lint_passes_an_ordered_list_item_a_bold_run_in_head_and_eg_mid_line(self) -> None:
        md = self.project.write(
            "a.md",
            "1. First item.\n2. Second item.\n\n- **Head.** Text, e.g. `x` and e.g. Python.\n\n"
            "**Another head.** `x` follows.\n",
        )
        py = self.project.write(
            "a.py", '"""Top.\n\n1. First item, e.g. Python.\n**Head.** Text.\n"""\n'
        )
        self.passes(self.project.lint(str(md), str(py)))

    def test_the_lint_fails_naming_a_markdown_line_past_100_columns(self) -> None:
        path = self.project.write("a.md", f"# Title\n\n{LONG.strip()}\n")
        self.fails_naming(self.project.lint(str(path)), "a.md:3:")

    def test_the_lint_passes_a_table_row_and_a_fenced_line_past_100_columns(self) -> None:
        long = LONG.strip()
        path = self.project.write(
            "a.md",
            f"---\ndescription: {long}\n---\n\n| {long} |\n| -- |\n\n```\n{long}\n```\n",
        )
        self.passes(self.project.lint(str(path)))

    def test_the_lint_fails_naming_an_indented_front_matter_line(self) -> None:
        path = self.project.write("a.md", "---\nname: x\ndescription: a\n  b\n---\n\nText.\n")
        self.fails_naming(self.project.lint(str(path)), "a.md:4:")

    def test_the_lint_passes_a_clause_ending_on_it_and_prints_a_suggestion_where_the_line_changed_since_the_base(
        self,
    ) -> None:
        md = self.project.write("a.md", "# Title\n\nText.\n")
        py = self.project.write("a.py", "x = 1\n")
        base = self.project.commit("a.md", "a.py")
        md.write_text("# Title\n\nWe hold it.\n")
        py.write_text("x = 1\n# We keep it.\n")
        new = self.project.write("b.md", "We drop it.\n")
        result = self.project.lint(str(md), str(py), str(new), env={"EPICYCLE_CHECK_BASE": base})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in ("a.md:3:", "a.py:2:", "b.md:1:"):
            self.assertIn(name, result.stdout)

    def test_the_lint_prints_no_suggestion_on_a_line_unchanged_since_the_base(self) -> None:
        md = self.project.write("a.md", "We hold it.\n\nText.\n")
        base = self.project.commit("a.md")
        md.write_text("We hold it.\n\nOther text.\n")
        self.passes(self.project.lint(str(md), env={"EPICYCLE_CHECK_BASE": base}))

    def test_the_lint_takes_epicycle_check_base_where_set_else_the_merge_base_of_head_and_origin_main(
        self,
    ) -> None:
        md = self.project.write("a.md", "Text.\n")
        fork = self.project.commit("a.md")
        md.write_text("We hold it.\n")
        head = self.project.commit("a.md")
        # origin/main moves past the fork point and holds the same line.
        tree = git("rev-parse", "HEAD^{tree}", cwd=self.project.root)
        ahead = git(*IDENTITY, "commit-tree", tree, "-p", fork, "-m", "y", cwd=self.project.root)
        git("update-ref", "refs/remotes/origin/main", ahead, cwd=self.project.root)
        self.assertIn("a.md:1:", self.project.lint(str(md)).stdout)
        self.passes(self.project.lint(str(md), env={"EPICYCLE_CHECK_BASE": head}))

    def test_the_lint_fails_naming_a_models_name_in_a_skills_prose_a_code_span_and_a_template(
        self,
    ) -> None:
        skill = self.project.write(
            "skills/a/SKILL.md", "# Title\n\nAsk Opus.\n\nRun `gpt-9`.\n", track=True
        )
        template = self.project.write(
            "skills/a/templates/b.md.tmpl", "# <title>\n\n<a sonnet>\n", track=True
        )
        names = ("skills/a/SKILL.md:3:", "skills/a/SKILL.md:5:", "skills/a/templates/b.md.tmpl:3:")
        self.fails_naming(self.project.lint(str(skill), str(template)), *names)
        self.fails_naming(self.project.lint(), *names)

    def test_the_lint_passes_a_models_name_outside_the_kits_texts_in_python_and_in_a_fixture(
        self,
    ) -> None:
        self.project.write("notes.md", "Ask Opus.\n", track=True)
        self.project.write("skills/a/a.py", "# Ask Opus.\nx = 1\n", track=True)
        self.project.write("tests/fixtures/skills/a.md", "Ask Opus.\n", track=True)
        self.passes(self.project.lint())

    def test_the_lint_fails_naming_a_model_field_in_an_agent_files_front_matter(self) -> None:
        path = self.project.write("agents/a.md", "---\nname: a\nmodel: x\n---\n\nText.\n")
        self.fails_naming(self.project.lint(str(path)), "agents/a.md:3:")

    def test_the_lint_passes_and_prints_a_suggestion_on_a_changed_one_of_before_a_list_and_a_changed_list_item_ending_on_a_preposition(
        self,
    ) -> None:
        md = self.project.write("a.md", "# Title\n\nText.\n")
        base = self.project.commit("a.md")
        md.write_text("# Title\n\nPick one of:\n\n- this\n- the name that goes by\n")
        result = self.project.lint(str(md), env={"EPICYCLE_CHECK_BASE": base})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in ("a.md:3:", "a.md:6:"):
            self.assertIn(name, result.stdout)

    def test_the_lint_passes_an_error_under_its_inline_marker(self) -> None:
        path = self.project.write(
            "a.md",
            "<!-- vale Kit.SentenceStart = NO -->\n\nOne. Two.\n\n"
            "<!-- vale Kit.SentenceStart = YES -->\n",
        )
        self.passes(self.project.lint(str(path)))

    def test_the_lint_prints_one_line_per_file_vale_cannot_read_and_still_reports_the_others(
        self,
    ) -> None:
        md = self.project.write("a.md", "We hold it.\n\nText.\n")
        base = self.project.commit("a.md")
        bad = self.project.write("bad.md", "---\ndescription: Plan: tasks\n---\n")
        tab = self.project.write("tab.md", "---\nname: a\n\tb: c\n---\n")
        other = self.project.write("b.md", "One. Two.\n")
        result = self.project.lint(
            str(md), str(bad), str(tab), str(other), env={"EPICYCLE_CHECK_BASE": base}
        )
        self.fails_naming(result, "bad.md:1:", "tab.md:1:", "b.md:1:")
        # One line each, and no suggestion on a line unchanged since the base.
        self.assertEqual(len(result.stdout.splitlines()), 3, result.stdout)


def workflow_jobs() -> dict[str, str]:
    """{"<file>:<job>": the job's lines, comment lines aside} over the workflows."""
    jobs = {}
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        body = path.read_text(encoding="utf-8").split("\njobs:\n", 1)[1]
        body = re.sub(r"(?m)^ *#.*\n", "", body)
        parts = re.split(r"(?m)^  ([\w-]+):\n", body)
        for name, text in zip(parts[1::2], parts[2::2]):
            jobs[f"{path.name}:{name}"] = text
    return jobs


class WorkflowTest(unittest.TestCase):
    def test_the_workflows_lint_job_installs_the_tool_versions_tests_lint_pins(self) -> None:
        job = workflow_jobs()["check.yml:lint"]
        pins = dict(load_lint().PINS)
        vale = pins.pop("vale")
        installed = set(re.findall(r"([\w-]+)==([\d.]+)", job))
        self.assertEqual(installed, set(pins.items()))
        archives = re.findall(r"releases/download/v([\d.]+)/vale_([\d.]+)_", job)
        self.assertEqual(archives, [(vale, vale)])

    def test_the_workflows_lint_job_runs_tests_lint_and_sets_no_kit_lint(self) -> None:
        job = workflow_jobs()["check.yml:lint"]
        self.assertRegex(job, r"(?m)(run:|^) *tests/lint$")
        self.assertNotIn("KIT_LINT", job)

    def test_each_workflow_job_that_runs_check_the_lint_job_aside_sets_kit_lint_skip(self) -> None:
        running = {
            name: job
            for name, job in workflow_jobs().items()
            if re.search(r"\./check(?![\w.])", job) and name != "check.yml:lint"
        }
        self.assertTrue(running)
        for name, job in running.items():
            with self.subTest(job=name):
                self.assertRegex(job, r"KIT_LINT(: |=)skip\b")


class ScriptListTest(unittest.TestCase):
    def test_vale_reads_each_tracked_python_script_without_an_extension_as_python(self) -> None:
        lint = load_lint()
        config = configparser.ConfigParser(interpolation=None)
        config.optionxform = lambda optionstr: optionstr
        config.read_string("[core]\n" + (ROOT / ".vale.ini").read_text(encoding="utf-8"))
        scripts = [
            Path(p).relative_to(lint.ROOT).as_posix()
            for p in lint.sources([])[0]
            if not Path(p).suffix
        ]
        self.assertTrue(scripts)
        for name in scripts:
            with self.subTest(script=name):
                self.assertEqual(config["formats"].get(name), "py")


class DocstringTest(unittest.TestCase):
    def problem(self, name: str, text: str) -> str | None:
        """What the docstring of a `lib/` module breaks, else None."""
        doc = ast.get_docstring(ast.parse(text))
        if doc is None:
            return None
        first, *rest = doc.split("\n\n")
        if "\n" in first:
            return "runs past one line"
        if name not in COMMAND_MODULES:
            return "runs past one line" if rest else None
        if any(not p.startswith(("Usage:", "Environment:")) for p in rest):
            return "holds more than its Usage and Environment"
        return None

    def test_a_lib_module_whose_docstring_runs_past_one_line_fails_a_command_modules_usage_and_environment_aside(
        self,
    ) -> None:
        usage = '"""One line.\n\nUsage: x\n\nEnvironment: A, a folder.\n"""\n'
        self.assertTrue(self.problem("a.py", '"""One line.\n\nMore.\n"""\n'))
        self.assertTrue(self.problem("a.py", '"""One\nline.\n"""\n'))
        self.assertTrue(self.problem("check.py", '"""One line.\n\nMore.\n"""\n'))
        self.assertIsNone(self.problem("check.py", usage))
        modules = sorted((ROOT / "lib").rglob("*.py"))
        self.assertTrue(modules)
        for path in modules:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertIsNone(self.problem(path.name, path.read_text(encoding="utf-8")))


class ToolVersionTest(unittest.TestCase):
    """The version checks run fake tools, and no real one."""

    def setUp(self) -> None:
        self.project = Project(self)
        self.bin = Path(tempfile.mkdtemp(prefix="lint-bin-"))
        self.addCleanup(shutil.rmtree, self.bin)
        # The lint lists the tracked sources for ty, so the fake tools' folder holds git too.
        git_path = shutil.which("git")
        assert git_path is not None
        (self.bin / "git").symlink_to(git_path)
        self.lint_module = load_lint()
        self.pins = self.lint_module.PINS

    def fake(self, name: str, output: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\necho '{output}'\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def pinned(self, **versions: str) -> None:
        pins = dict(self.lint_module.tool_versions(), **versions)
        self.fake("shellcheck", f"version: {pins['shellcheck']}")
        self.fake("actionlint", pins["actionlint"])
        self.fake("ruff", f"ruff {pins['ruff']}")
        self.fake("ty", f"ty {pins['ty']}")
        self.fake(
            "mdformat",
            f"mdformat {pins['mdformat']} (mdformat-gfm {pins['mdformat-gfm']}, "
            f"mdformat_frontmatter {pins['mdformat-frontmatter']})",
        )
        self.fake("vale", f"vale version {pins['vale']}")

    def lint(self) -> subprocess.CompletedProcess[str]:
        target = self.project.write("a.py", "x = 1\n")
        return self.project.lint(str(target), path=str(self.bin))

    def one_line(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)

    def test_the_lint_fails_in_one_line_naming_the_install_command_where_ruff_ty_or_mdformat_is_missing(
        self,
    ) -> None:
        install = self.lint_module.INSTALL
        self.assertIn(f"ruff=={self.pins['ruff']}", install)
        self.pinned()
        (self.bin / "ruff").unlink()
        result = self.lint()
        self.one_line(result)
        self.assertIn(f"`{install}`", result.stderr)
        self.assertIn("<lint venv>/bin/pip install ", result.stderr)
        self.assertIn("DEVELOPMENT.md, Setup", result.stderr)
        self.pinned()
        (self.bin / "ty").unlink()
        result = self.lint()
        self.one_line(result)
        self.assertIn(f"`{install}`", result.stderr)
        self.assertIn(f"ty=={self.pins['ty']}", install)
        self.pinned()
        (self.bin / "mdformat").unlink()
        result = self.lint()
        self.one_line(result)
        self.assertIn(f"`{install}`", result.stderr)

    def test_the_lint_fails_in_one_line_naming_the_install_command_where_vale_is_missing(
        self,
    ) -> None:
        install = self.lint_module.VALE_INSTALL
        self.assertIn(f"@{self.pins['vale']}", install)
        self.pinned()
        (self.bin / "vale").unlink()
        result = self.lint()
        self.one_line(result)
        self.assertIn(f"`{install}`", result.stderr)
        self.assertNotIn(self.lint_module.INSTALL, result.stderr)

    def test_the_lint_fails_in_one_line_naming_the_pin_where_a_tool_is_at_another_version(
        self,
    ) -> None:
        for name, version in self.lint_module.tool_versions().items():
            with self.subTest(tool=name):
                self.pinned(**{name: "0.0.1"})
                result = self.lint()
                self.one_line(result)
                self.assertIn(f"{name} is 0.0.1, not {version}", result.stderr)

    def test_the_lint_installs_vales_grammar_for_python_alone_and_names_vale_sync_where_that_fails(
        self,
    ) -> None:
        self.pinned()
        for name, sync in (("ruff", ""), ("vale", "*sync*) echo noise; exit 2;;")):
            path = self.bin / name
            version = path.read_text().splitlines()[1]
            path.write_text(f'#!/bin/sh\ncase "$*" in\n--version) {version};;\n{sync}\nesac\n')
        md = self.project.write("a.md", "Text.\n")
        result = self.project.lint(str(md), path=str(self.bin))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        py = self.project.write("a.py", "x = 1\n")
        result = self.project.lint(str(py), path=str(self.bin))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1, result.stdout)
        self.assertIn("`vale --no-global sync`", result.stdout)
        self.assertNotIn("noise", result.stdout + result.stderr)

    def test_the_lint_fails_in_one_line_naming_a_tool_that_exits_nonzero_and_prints_nothing(
        self,
    ) -> None:
        files = [
            str(self.project.write("a.py", "x = 1\n")),
            str(self.project.write("a.md", "Text.\n")),
            str(self.project.write("a.sh", "true\n")),
            str(self.project.write(".github/workflows/a.yml", "on: push\n")),
        ]
        for tool, call, status in (
            ("ruff", "check ", 101),
            ("ruff", "format ", 101),
            ("ty", "check ", 101),
            ("mdformat", "--check ", 1),
            ("vale", "--no-global --output ", 1),
            ("shellcheck", "--norc ", 1),
            ("actionlint", "-pyflakes= ", 1),
        ):
            with self.subTest(tool=tool, call=call):
                self.pinned()
                for name in ("ruff", "ty", "mdformat", "vale", "shellcheck", "actionlint"):
                    path = self.bin / name
                    version = path.read_text().splitlines()[1]
                    failing = f'"{call}"*) exit {status};;' if name == tool else ""
                    path.write_text(
                        f'#!/bin/sh\ncase "$*" in\n--version | -version) {version};;\n{failing}\nesac\n'
                    )
                result = self.project.lint(*files, path=str(self.bin))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(len(result.stdout.splitlines()), 1, result.stdout)
                self.assertIn(f"`{tool} {call}".rstrip(), result.stdout)

    def test_with_kit_lint_skip_the_lint_passes_and_says_the_lint_was_skipped(self) -> None:
        target = self.project.write("a.py", "x=1\n")
        result = self.project.lint(str(target), env={"KIT_LINT": "skip"}, path=str(self.bin))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped", result.stdout)
        self.assertIn("KIT_LINT", result.stdout)

    def test_with_kit_lint_skip_the_lints_tests_that_run_a_tool_skip_naming_kit_lint(self) -> None:
        env = dict(os.environ, KIT_LINT="skip")
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "unittest",
                "-v",
                "test_lint.ToolTest",
                "test_lint.TypeTest",
                "test_lint.ProseTest",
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
    def test_the_lint_passes_the_kit(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(LINT)], cwd=ROOT, capture_output=True, text=True, timeout=300
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""), result.stdout)
        for line in result.stdout.splitlines():
            self.assertTrue(line.startswith("suggestion: "), line)


if __name__ == "__main__":
    unittest.main()
