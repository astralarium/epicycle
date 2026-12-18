"""Bare epc, epc -h, the refusals epc prints and the Python the kit runs under."""

import re
import shutil
import subprocess
import sys
import unittest

import test_epicycle
from test_epicycle import EPC
from test_epicycle import ROOT
from test_epicycle import KitTest

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import cli  # noqa: E402
from epicycle import config  # noqa: E402

# Variables epc reads that git defines; `epc -h` leaves them to git.
GIT_VARIABLES = {"GIT_CEILING_DIRECTORIES"}
VARIABLE = re.compile(r'environ(?:\.get\(|\[)"([A-Z_]+)"')
WORD = re.compile(r"[a-z]+")


def setUpModule():
    test_epicycle.setUpModule()


def tearDownModule():
    test_epicycle.tearDownModule()


def names(text, word):
    return re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(word), text) is not None


def help_text(parser):
    """The help of the parser and of each command under it."""
    return "\n".join([parser.format_help(), *(help_text(child) for child in (parser.children or {}).values())])


def field_table(text, opening):
    """Each nested field is a dotted path from the field above it."""
    paragraph, = [p for p in text.split("\n\n") if p.startswith(opening)]
    fields, parents = set(), {}
    for line in paragraph.splitlines()[1:]:
        indent = len(line) - len(line.lstrip())
        for field in WORD.findall(re.split(r" {2,}", line.strip())[0]):
            parents[indent] = field
            fields.add(".".join([*(parents[level] for level in sorted(parents) if level < indent), field]))
    return fields


class EssentialsTest(KitTest):
    def test_epc_h_names_each_config_field_of_a_checkout_and_of_the_workspace(self):
        checkout = {*config.PIN, *config.GROUPS, *(f"{group}.{key}" for group, keys in config.GROUPS.items()
                                                    for key in keys)}
        workspace = {*config.WORKSPACE_FIELDS, *(f"repos.{field}" for field in config.REPO_FIELDS),
                     f"repos.remotes.{config.UPSTREAM}"}
        text = cli.parser().format_help()
        self.assertEqual(field_table(text, "A checkout's `epicycle.json`"), checkout)
        self.assertEqual(field_table(text, "The workspace's `epicycle.json`"), workspace)

    def test_the_help_names_each_environment_variable_epc_reads(self):
        sources = [EPC, *sorted((ROOT / "lib" / "epicycle").glob("*.py"))]
        variables = {name for path in sources for name in VARIABLE.findall(path.read_text(encoding="utf-8"))}
        self.assertIn("GH_TOKEN", variables)
        text = help_text(cli.parser())
        for variable in sorted(variables - GIT_VARIABLES):
            with self.subTest(variable=variable):
                self.assertTrue(names(text, variable))

    def test_each_refusal_epc_prints_is_one_line(self):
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

    def test_epc_with_no_command_prints_a_row_per_command_with_its_summary_and_exits_0(self):
        result = subprocess.run([sys.executable, "-B", str(EPC)], cwd=self.dir, env=self.env, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.splitlines())
        for line in result.stdout.splitlines():
            with self.subTest(line=line):
                self.assertRegex(line, r"^epc [a-z]+( [a-z]+)? +\S")

    def test_epc_host_setup_is_refused_as_an_unknown_command(self):
        def refusal(word):
            return subprocess.run([sys.executable, "-B", str(EPC), word, "setup"], cwd=self.dir, env=self.env,
                                  capture_output=True, text=True, timeout=60)
        host, bogus = refusal("host"), refusal("bogus")
        self.assertEqual((host.returncode, host.stdout), (2, ""))
        self.assertIn("invalid choice: 'host'", host.stderr)
        self.assertEqual(len(host.stderr.splitlines()), 1, host.stderr)
        self.assertEqual(host.stderr, bogus.stderr.replace("'bogus'", "'host'"))


class OldestPythonTest(unittest.TestCase):

    def test_every_python_source_of_the_kit_parses_under_each_python_from_3_9_to_3_11_on_the_path(self):
        tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
        sources = [str(ROOT / name) for name in tracked if name.endswith(".py")
                   or (ROOT / name).is_file() and (ROOT / name).read_bytes().startswith(b"#!") and
                   b"python" in (ROOT / name).read_bytes().split(b"\n", 1)[0]]
        found = [python for python in (shutil.which(f"python3.{minor}") for minor in (9, 10, 11)) if python]
        if not found:
            self.skipTest("no Python from 3.9 to 3.11 on the PATH")
        parse = "import ast, sys\nfor path in sys.argv[1:]:\n    ast.parse(open(path, encoding='utf-8').read(), path)\n"
        for python in found:
            with self.subTest(python=python):
                run = subprocess.run([python, "-I", "-c", parse, *sources], capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)

if __name__ == "__main__":
    unittest.main()
