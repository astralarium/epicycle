"""The essentials for use: the README's sections, the command summaries of bare epc and the README, the
bin/epc header as each command's -h, and refusals of one line."""

import re
import subprocess
import sys
import unittest
from pathlib import Path

import test_epicycle
from test_epicycle import EPC, ROOT, KitTest

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config  # noqa: E402

# The header's length in lines as it stands; a change that grows the header fails here.
HEADER_LENGTH = 131
SECTIONS = ["Install", "Usage", "Commands"]
COMMANDS = ("setup", "init", "clone", "convert", "repo add", "sync", "install", "update", "doctor", "host setup", "worktree add",
            "worktree squash", "worktree merge", "worktree remove", "worktree list", "watch", "pr view", "issue view",
            "pr needs", "issue needs", "pr ready", "plan post", "epic refresh", "hook", "guard")
# The verbs a summary opens with, in the imperative.
VERBS = {"Add", "Apply", "Check", "Clone", "Convert", "Initialize", "Install", "Land", "List", "Mark", "Merge", "Post", "Raise",
         "Remove", "Run", "Set", "Start", "Sync", "Update", "View", "Wait"}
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
    """The docstring opening bin/epc."""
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


def config_fields():
    """Each field of a checkout's and a workspace's config, alone and as a dotted path."""
    fields = {*config.PIN, *config.WORKSPACE_FIELDS, *config.REPO_FIELDS}
    for group, keys in config.GROUPS.items():
        fields |= {group, *keys, *(f"{group}.{key}" for key in keys)}
    return fields


def names(text, word):
    """text names word as a whole token."""
    return re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(word), text) is not None


def field_table(opening):
    """The fields of the header's config table in the paragraph opening with opening, each nested
    field as a dotted path from the field above it."""
    paragraph, = [p for p in header().split("\n\n") if p.startswith(opening)]
    fields, parents = set(), {}
    for line in paragraph.splitlines()[1:]:
        indent = len(line) - len(line.lstrip())
        for field in WORD.findall(re.split(r" {2,}", line.strip())[0]):
            parents[indent] = field
            fields.add(".".join([*(parents[level] for level in sorted(parents) if level < indent), field]))
    return fields


class EssentialsTest(KitTest):
    def test_the_bin_epc_header_stays_at_or_below_its_recorded_length(self):
        self.assertLessEqual(len(header().strip().splitlines()), HEADER_LENGTH)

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
        workspace = {*config.WORKSPACE_FIELDS, *(f"repos.{field}" for field in config.REPO_FIELDS)}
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

    def test_epc_setup_h_states_the_jsons_keys_and_what_plan_apply_and_end_do_within_its_recorded_length(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "setup", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        for said in ("--plan prints each step --apply takes and the --apply command; both write nothing",
                     "--apply builds the workspace in dir (default: here), adds and moves what the answers name, commits "
                     "each adopted repo's adoption task, then prints the action items and the next step; a rerun "
                     "resumes",
                     "--end <repo> ends that repo's adoption",
                     '--plan and --apply read JSON on stdin: {"dir": <dir>, "move": {<entry>: <path>}, "repos": '
                     '{<name>: {"url": <url>, "adopt": false | <epicycle.json keys>, "skip_setup": true}}}'):
            with self.subTest(said=said):
                self.assertIn(said, text)
        self.assertLessEqual(len(header().strip().splitlines()), HEADER_LENGTH)

    def test_epc_h_names_the_status_writes_of_sync_pr_ready_and_epic_refresh_within_its_recorded_length(self):
        for words, said in (("sync", "reconcile feature issues, their statuses, PRs and epic lists, "
                                     "each epic's status, close and reopen"),
                            ("pr ready", "Mark the PR ready to merge, its issue In review"),
                            ("epic refresh", "and its status: In progress at a first task, Backlog features Todo; "
                                             "Done, closing it, once all merged")):
            with self.subTest(command=words):
                result = subprocess.run([sys.executable, "-B", str(EPC), *words.split(), "-h"], cwd=self.dir,
                                        env=self.env, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(said, " ".join(result.stdout.split()))
        self.assertLessEqual(len(header().strip().splitlines()), HEADER_LENGTH)

    def test_epc_host_setup_h_states_dry_run_and_yes_within_the_headers_recorded_length(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "host", "setup", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        for said in ("epc host setup [--dry-run | --yes]", "--dry-run prints each change",
                     "--yes makes them unasked"):
            with self.subTest(said=said):
                self.assertIn(said, text)
        self.assertLessEqual(len(header().strip().splitlines()), HEADER_LENGTH)

    def test_the_readme_holds_install_usage_and_commands(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?m)^## (.+)$", readme), SECTIONS)
        for text in ("pipx install epicycle", "Use `epc setup` to set up this folder", "epc <command> -h"):
            with self.subTest(text=text):
                self.assertIn(text, readme)

    def test_each_command_of_the_bin_epc_header_has_a_row_in_the_readmes_commands_table(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        table = readme[readme.index("## Commands"):]
        rows = {command(span) for line in table.splitlines() if line.startswith("| `epc ")
                for span in SPAN.findall(line.split("|")[1])}
        usages = {command(line) for line in header().splitlines() if line.startswith("epc ")}
        self.assertEqual(usages, set(COMMANDS))
        self.assertEqual(sorted(usages - rows), [])

    def test_the_readme_names_no_config_field(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        fields = config_fields()
        self.assertEqual([span for span in SPAN.findall(readme) if span in fields], [])
        for field in fields:
            with self.subTest(field=field):
                self.assertNotRegex(readme, r'"%s"\s*:' % re.escape(field))
        self.assertNotRegex(readme, r"\b(check|checkout)\.\w")


if __name__ == "__main__":
    unittest.main()
