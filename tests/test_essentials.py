"""The command summaries, the bin/epc header as each command's -h, the README's commands table."""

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
from epicycle import config  # noqa: E402

COMMANDS = ("setup", "init", "clone", "convert", "repo add", "sync", "install", "update", "doctor", "worktree add",
            "worktree merge", "worktree check", "worktree remove", "worktree list", "task add", "task edit", "task block",
            "task unblock", "task start", "task finish", "task cancel", "task view", "watch", "pr view", "issue view",
            "pr needs", "issue needs", "issue decide", "pr ready", "pr body", "review record", "review view", "plan add",
            "plan move", "plan cancel", "epic refresh", "agent setup", "agent token", "agent env",
            "check", "lock", "hook", "guard")
# The verbs a summary opens with, in the imperative.
VERBS = {"Add", "Block", "Cancel", "Check", "Clone", "Convert", "Edit", "Initialize", "Install", "Land", "List", "Mark", "Merge",
         "Move", "Post", "Print", "Raise", "Record", "Remove", "Run", "Set", "Start", "Sync", "Unblock", "Update", "View", "Wait", "Write"}
# The options parsed outside the parser of bin/epc: the launcher's and the guard's.
OUTSIDE_OPTIONS = ("--kit", "--cwd")
# Variables epc reads that git defines; the header leaves them to git.
GIT_VARIABLES = {"GIT_CEILING_DIRECTORIES"}
SPAN = re.compile(r"`([^`]*)`")
OPTION = re.compile(r'add_argument\(("-[^"]*"(?:,\s*"-[^"]*")*)')
VARIABLE = re.compile(r'environ(?:\.get\(|\[)"([A-Z_]+)"')
WORD = re.compile(r"[a-z]+")


def setUpModule():
    test_epicycle.setUpModule()


def tearDownModule():
    test_epicycle.tearDownModule()


def header():
    text = EPC.read_text(encoding="utf-8")
    start = text.index('"""')
    return text[start + 3:text.index('"""', start + 3)]


def command(usage):
    """The command words of a usage line: `epc worktree add <branch>` -> `worktree add`."""
    words = []
    for token in usage.split()[1:]:
        if not WORD.fullmatch(token):
            break
        words.append(token)
    return " ".join(words)


def readme_rows():
    """(commands, summary) of each row of the README's Commands table, the commands as one text."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    table = readme[readme.index("## Commands"):]
    return [(", ".join(SPAN.findall(cells[1])), cells[2].strip())
            for cells in (line.split("|") for line in table.splitlines() if line.startswith("| `epc "))]


def names(text, word):
    return re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(word), text) is not None


def field_table(opening):
    """Each nested field is a dotted path from the field above it."""
    paragraph, = [p for p in header().split("\n\n") if p.startswith(opening)]
    fields, parents = set(), {}
    for line in paragraph.splitlines()[1:]:
        indent = len(line) - len(line.lstrip())
        for field in WORD.findall(re.split(r" {2,}", line.strip())[0]):
            parents[indent] = field
            fields.add(".".join([*(parents[level] for level in sorted(parents) if level < indent), field]))
    return fields


class EssentialsTest(KitTest):
    def test_the_header_names_each_option_the_parser_takes(self):
        source = EPC.read_text(encoding="utf-8")
        spellings = [re.findall(r'"([^"]+)"', match) for match in OPTION.findall(source)]
        self.assertIn(["--dry-run"], spellings)
        for option in [*spellings, *([option] for option in OUTSIDE_OPTIONS)]:
            with self.subTest(option=option):
                self.assertTrue(any(names(header(), spelling) for spelling in option), option)

    def test_the_header_names_each_config_field_of_a_checkout_and_of_the_workspace(self):
        checkout = {*config.PIN, *config.GROUPS, *(f"{group}.{key}" for group, keys in config.GROUPS.items()
                                                    for key in keys)}
        workspace = {*config.WORKSPACE_FIELDS, *(f"repos.{field}" for field in config.REPO_FIELDS),
                     f"repos.remotes.{config.UPSTREAM}"}
        self.assertEqual(field_table("A checkout's `epicycle.json`"), checkout)
        self.assertEqual(field_table("The workspace's `epicycle.json`"), workspace)

    def test_the_header_names_each_environment_variable_epc_reads(self):
        sources = [EPC, *sorted((ROOT / "lib" / "epicycle").glob("*.py"))]
        variables = {name for path in sources for name in VARIABLE.findall(path.read_text(encoding="utf-8"))}
        self.assertIn("GH_TOKEN", variables)
        for variable in sorted(variables - GIT_VARIABLES):
            with self.subTest(variable=variable):
                self.assertTrue(names(header(), variable))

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

    def bare_epc(self):
        result = subprocess.run([sys.executable, "-B", str(EPC)], cwd=self.dir, env=self.env, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [tuple(re.split(r" {2,}", line)) for line in result.stdout.splitlines()]

    def test_epc_with_no_command_prints_a_line_per_command_with_its_summary_and_exits_0(self):
        lines = self.bare_epc()
        listed = {command(usage) for commands, _ in lines for usage in commands.split(", ")}
        self.assertLessEqual(set(COMMANDS), listed)
        for line in lines:
            with self.subTest(line=line):
                self.assertEqual(len(line), 2)
                self.assertRegex(line[0], r"^epc \w")
                self.assertTrue(line[1])

    def test_the_lines_bare_epc_prints_match_the_readmes_commands_table_row_for_row(self):
        self.assertEqual(self.bare_epc(), readme_rows())

    def test_each_summary_is_one_imperative_line(self):
        for commands, summary in self.bare_epc():
            with self.subTest(commands=commands):
                self.assertRegex(summary, r"^[A-Z][^\n.]*[^.\s]$")
                self.assertIn(summary.split()[0], VERBS)

    def test_the_epc_clone_summary_reads_clone_git_repos_into_a_new_workspace(self):
        summaries = {command(usage): summary for commands, summary in self.bare_epc() for usage in commands.split(", ")}
        self.assertEqual(summaries["clone"], "Clone git repos into a new workspace")

    def test_each_epc_commands_h_hook_and_guard_included_prints_its_summary_then_its_paragraph_of_the_header_and_exits_zero(
            self):
        paragraphs = header().strip().split("\n\n")
        summaries = {command(usage): summary for commands, summary in self.bare_epc() for usage in commands.split(", ")}
        for command_words in COMMANDS:
            usage = f"epc {command_words}"
            paragraph, = [p for p in paragraphs if any(line == usage or line.startswith(usage + " ")
                                                       for line in p.splitlines())]
            for option in ("-h", "--help"):
                with self.subTest(command=command_words, option=option):
                    result = subprocess.run([sys.executable, "-B", str(EPC), *command_words.split(), option],
                                            cwd=self.dir, env=self.env, capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, f"{summaries[command_words]}\n\n{paragraph}\n")

    def test_epc_host_setup_is_refused_as_an_unknown_command(self):
        def refusal(word):
            return subprocess.run([sys.executable, "-B", str(EPC), word, "setup"], cwd=self.dir, env=self.env,
                                  capture_output=True, text=True, timeout=60)
        host, bogus = refusal("host"), refusal("bogus")
        self.assertEqual((host.returncode, host.stdout), (2, ""))
        self.assertIn("invalid choice: 'host'", host.stderr)
        self.assertEqual(len(host.stderr.splitlines()), 1, host.stderr)
        self.assertEqual(host.stderr, bogus.stderr.replace("'bogus'", "'host'"))

    def agent_setup_help(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "agent", "setup", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_epc_agent_setup_h_prints_its_summary_first(self):
        self.assertEqual(self.agent_setup_help().split("\n\n")[0], "Set up the agents' app on GitHub")

    def agent_token_help(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "agent", "token", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_epc_agent_token_h_prints_its_summary_first(self):
        self.assertEqual(self.agent_token_help().split("\n\n")[0], "Print the token of the agents' app")

    def agent_env_help(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "agent", "env", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_epc_agent_env_h_prints_its_summary_first(self):
        self.assertEqual(self.agent_env_help().split("\n\n")[0], "Print the agent session's environment")

    def test_epc_repo_add_h_and_epc_clone_h_print_their_summary_first(self):
        for words, summary in ((("repo", "add"), "Add repos to the workspace"),
                               (("clone",), "Clone git repos into a new workspace")):
            with self.subTest(command=" ".join(words)):
                result = subprocess.run([sys.executable, "-B", str(EPC), *words, "-h"], cwd=self.dir, env=self.env,
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                paragraphs = result.stdout.split("\n\n")
                self.assertEqual(paragraphs[0], summary)
                self.assertIn("--fork", paragraphs[1])

    def test_each_command_of_the_bin_epc_header_has_a_row_in_the_readmes_commands_table(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        table = readme[readme.index("## Commands"):]
        rows = {command(span) for line in table.splitlines() if line.startswith("| `epc ")
                for span in SPAN.findall(line.split("|")[1])}
        usages = {command(line) for line in header().splitlines() if line.startswith("epc ")}
        self.assertEqual(usages, set(COMMANDS))
        self.assertEqual(sorted(usages - rows), [])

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
