"""The essentials for use: the README's sections, the command summaries of bare epc and the README, the
bin/epc header as each command's -h, and refusals of one line."""

import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import test_epicycle
from test_epicycle import EPC, ROOT, KitTest

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config  # noqa: E402

SECTIONS = ["Install", "Usage", "Commands"]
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
    """The docstring opening bin/epc."""
    text = EPC.read_text(encoding="utf-8")
    start = text.index('"""')
    return text[start + 3:text.index('"""', start + 3)]


class ModelsHeaderTest(unittest.TestCase):
    def test_the_bin_epc_header_says_a_models_entry_is_the_name_the_harness_takes_at_launch(self):
        text = " ".join(header().split())
        self.assertIn("an entry is a name the harness takes at launch, an alias for Claude Code", text)
        self.assertIn("Codex loads the table once its harness runs `epc agent env`", text)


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

    def test_the_bin_epc_header_names_remotes_upstream(self):
        self.assertIn("repos.remotes.upstream", field_table("The workspace's `epicycle.json`"))
        row, = [line.strip() for line in header().splitlines() if line.strip().startswith("[upstream]")]
        self.assertIn("the repo origin forks", row)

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

    def test_epc_setup_h_states_the_jsons_keys_and_what_plan_apply_and_end_do(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "setup", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        for said in ("the questions, each with its default and JSON key",
                     "--plan prints --apply's steps and command. Plain setup and --plan write nothing and stop on a missing "
                     "prerequisite",
                     "--apply builds the workspace, adds and moves what the answers name, then names the session's "
                     "restart; in the workspace it opens each adopted repo's issue and commits its task, then prints its "
                     "action items and next step; a rerun resumes",
                     "--end <repo> ends that repo's adoption and closes its issue as not planned",
                     '--plan and --apply read JSON on stdin: {"dir": <dir>, "move": {<entry>: <path>}, "repos": '
                     '{<name>: {"url": <url>, "adopt": false | <epicycle.json keys>, "skip_setup": true}}}',
                     "defaults: dir here, adopt {} where the repo can, each entry stays"):
            with self.subTest(said=said):
                self.assertIn(said, text)

    def test_epc_h_names_the_status_writes_of_sync_pr_ready_and_epic_refresh(self):
        for words, said in (("sync", "remove merged feature folders and refresh their epics' lists and status, "
                                     "closing or reopening it. On the host it writes nothing else: it names each task "
                                     "line, PR, base, issue, assignment or epic's lists that differs, with its fix."),
                            ("pr ready", "Mark the PR ready to merge, its issue In review"),
                            ("epic refresh", "and its status: In progress at a first task, Backlog features Todo; "
                                             "Done, closing it, once all merged")):
            with self.subTest(command=words):
                result = subprocess.run([sys.executable, "-B", str(EPC), *words.split(), "-h"], cwd=self.dir,
                                        env=self.env, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(said, " ".join(result.stdout.split()))

    def test_epc_setup_h_names_skip_setups_effect_and_the_refusals_of_apply_and_end(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "setup", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        for said in ("skip_setup commits checkout.setup unrun",
                     "It stops in one line at a failing checkout setup or check commit, or origin's chore/epicycle from "
                     "a past adoption",
                     "it refuses empty stdin or stale answers, naming --plan, and, like --end, a missing Python 3.9+ "
                     "or gh login",
                     "Each mode stops at a repo holding several open adoption issues, one GitHub leaves unread, or one "
                     "it converts or adds by URL holding an open adoption issue.",
                     "it refuses a repo whose PR merged, and one holding no open adoption issue."):
            with self.subTest(said=said):
                self.assertIn(said, text)

    def test_epc_worktree_h_starts_a_new_branch_at_base_else_the_issues_base_line_else_origins_default_branch(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "worktree", "add", "-h"], cwd=self.dir,
                                env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        self.assertIn("A local branch is taken as it is; a new one, named `<type>/<slug>` with a commit type, starts "
                      "at --base (default: the feature issue's Base line, else origin's default branch).", text)
        self.assertIn("then checks its line, opens the feature's draft PR", " ".join(header().split()))

    def test_epc_worktree_add_h_names_take(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "worktree", "add", "-h"], cwd=self.dir,
                                env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        for said in ("[--take]", "--take takes over a branch origin holds and the workspace lacks",
                     "--take rewrites it."):
            with self.subTest(said=said):
                self.assertIn(said, text)

    def test_the_bin_epc_header_names_take_for_a_task(self):
        text = " ".join(header().split())
        for said in ("epc task start <task> [<feature branch>] [--take]",
                     "refuses a task In progress whose task branch the workspace lacks; --take starts it from the "
                     "branch's head, its line as it stands."):
            with self.subTest(said=said):
                self.assertIn(said, text)

    def test_the_bin_epc_header_states_that_a_landing_pushes_before_the_local_branch_moves(self):
        text = " ".join(header().split())
        self.assertIn("Finish fast-forwards the branch to origin's and lands the task as one checked commit of "
                      "<message> with `Task: <task>`: it pushes the commit to origin's branch before the local "
                      "branch moves", text)
        self.assertIn("It takes origin's branch, commits and pushes as finish does", text)

    def test_the_header_names_ask_done_name_answer_and_issue_decide(self):
        text = " ".join(header().split())
        for said in ("epc pr needs <item> (--ask <name> <text> [--assign] | --assign | --done <name> [<answer>] "
                     "[--topic <topic>])",
                     "epc issue needs <item> (--ask <name> <text> [--assign] | --assign | --done <name> [<answer>] "
                     "[--topic <topic>])",
                     "epc issue decide <item> <name> --file <file> [--topic <topic>]",
                     "--ask lists `- [ ] **<name>.** <text>` under Needs attention",
                     "an <answer> first writes the Decision <name>, on a feature PR's issue"):
            with self.subTest(said=said):
                self.assertIn(said, text)

    def test_the_bin_epc_header_names_assign_and_states_that_ask_leaves_the_assignment_and_that_epc_pr_ready_requests_the_users_review(
            self):
        text = " ".join(header().split())
        for said in ("--ask lists `- [ ] **<name>.** <text>` under Needs attention, each further line a sub-bullet, "
                     "and leaves the assignment; a ready PR returns to draft, assigned to the user.",
                     "--assign assigns the user where Needs attention holds an unchecked item.",
                     "and request the user's review where another opened it"):
            with self.subTest(said=said):
                self.assertIn(said, text)

    def test_the_bin_epc_header_names_the_six_rulings(self):
        self.assertIn("--round <n> --file <rulings> rules on it by lines `F<n> <ruling>[: <reason>]`, each ruling fixed, "
                      "disputed, stands, refuted, documented or answered;", " ".join(header().split()))

    def test_the_bin_epc_header_states_that_a_features_task_reviews_sit_in_one_comment_on_its_feature_issue(self):
        self.assertIn("a feature's task reviews all in one on its feature issue, each task's line `Review <n>`, a "
                      "task's record moving to a further one where it would pass the host's limit.",
                      " ".join(header().split()))

    def test_the_header_adds_a_feature_worktree_by_its_issue_and_writes_an_item_as_a_bare_n(self):
        text = " ".join(header().split())
        for said in ("epc worktree add (<item> | <branch>) [--base <ref>]",
                     "An <item>, an open feature issue, gives the branch its title names in its repo.",
                     "An <item> is <n>, <owner>/<repo>#<n> or its URL, on GitHub."):
            with self.subTest(said=said):
                self.assertIn(said, text)
        self.assertNotRegex(header(), r"(?<![\w/>])#<n>")

    def test_epc_doctor_h_states_fix_its_question_yes_and_the_refusal_in_an_agent_session(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "doctor", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        for said in ("epc doctor [--fix [--yes]]", "it writes nothing in the workspace or on the host.",
                     "--fix prints each change bringing the host settings to the kit's and asks before applying them",
                     "--yes applies them unasked", "The user runs --fix, which refuses in an agent session."):
            with self.subTest(said=said):
                self.assertIn(said, text)

    def test_the_bin_epc_header_names_no_host_setup_and_no_dry_run_of_it_and_has_fix_need_yes_without_a_terminal(self):
        text = " ".join(header().split())
        self.assertNotIn("host setup", text)
        self.assertEqual([command(p) for p in header().split("\n\n") if "--dry-run" in p], ["convert"])
        self.assertIn("without a terminal --fix needs --yes", text)

    def test_bare_epc_and_the_readmes_commands_hold_no_host_setup_row_and_the_doctor_row_reads_check_the_setup_fix_applies_the_host_settings(
            self):
        row = ("epc doctor", "Check the setup; --fix applies the host settings")
        for rows in (self.bare_epc(), readme_rows()):
            with self.subTest(rows=rows[0]):
                self.assertIn(row, rows)
                self.assertEqual([commands for commands, _ in rows if "host" in commands], [])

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

    def test_epc_agent_setup_h_prints_its_paragraph_of_the_header(self):
        paragraph, = [p for p in header().strip().split("\n\n") if p.startswith("epc agent setup ")]
        self.assertTrue(self.agent_setup_help().endswith(f"\n\n{paragraph}\n"))
        text = " ".join(paragraph.split())
        for said in ("epc agent setup [<name>]", "<user>-epicycle, or <user>-epicycle-<name>",
                     "agent.json names the app where none exists", "It opens the app's install page last",
                     "The user runs it; the guard blocks agents."):
            with self.subTest(said=said):
                self.assertIn(said, text)

    def test_the_readmes_commands_table_holds_the_epc_agent_setup_row_and_bare_epc_prints_its_summary(self):
        summary = "Set up the agents' app on GitHub"
        self.assertIn(("epc agent setup", summary), readme_rows())
        self.assertIn(("epc agent setup", summary), self.bare_epc())

    def test_epc_agent_setup_h_prints_its_summary_first(self):
        self.assertEqual(self.agent_setup_help().split("\n\n")[0], "Set up the agents' app on GitHub")

    def agent_token_help(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "agent", "token", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_epc_agent_token_h_prints_its_paragraph_of_the_header(self):
        paragraph, = [p for p in header().strip().split("\n\n") if p.startswith("epc agent token ")]
        self.assertTrue(self.agent_token_help().endswith(f"\n\n{paragraph}\n"))
        text = " ".join(paragraph.split())
        for said in ("epc agent token [-R <owner>/<repo>]", "(default: the checkout's origin, else its workspace "
                     "entry, else the workspace's first repo)", "reused until five minutes before its expiry",
                     "The app: EPICYCLE_APP and EPICYCLE_APP_KEY, its ID and key's text, else the workspace's agent, "
                     "else the user's agent.json."):
            with self.subTest(said=said):
                self.assertIn(said, text)
        self.assertIn('[agent]            {"app": <ID>, "key": <path>} over $XDG_CONFIG_HOME/epicycle/agent.json',
                      header())

    def test_the_readmes_commands_table_holds_the_epc_agent_token_row_and_bare_epc_prints_its_summary(self):
        summary = "Print the token of the agents' app"
        self.assertIn(("epc agent token", summary), readme_rows())
        self.assertIn(("epc agent token", summary), self.bare_epc())

    def test_epc_agent_token_h_prints_its_summary_first(self):
        self.assertEqual(self.agent_token_help().split("\n\n")[0], "Print the token of the agents' app")

    def agent_env_help(self):
        result = subprocess.run([sys.executable, "-B", str(EPC), "agent", "env", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_epc_agent_env_h_prints_its_paragraph_of_the_header(self):
        paragraph, = [p for p in header().strip().split("\n\n") if p.startswith("epc agent env\n")]
        self.assertTrue(self.agent_env_help().endswith(f"\n\n{paragraph}\n"))
        self.assertIn("EPICYCLE_AGENT and, in a workspace, PATH led by the gh shim's folder. The shim runs gh "
                      "with the app's token for the command's repo.", " ".join(paragraph.split()))

    def test_the_readmes_commands_table_holds_the_epc_agent_env_row_and_bare_epc_prints_its_summary(self):
        summary = "Print the agent session's environment"
        self.assertIn(("epc agent env", summary), readme_rows())
        self.assertIn(("epc agent env", summary), self.bare_epc())

    def test_bin_epc_lock_h_prints_its_summary_then_its_paragraph_of_the_header(self):
        paragraph, = [p for p in header().strip().split("\n\n") if p.startswith("epc lock ")]
        result = subprocess.run([sys.executable, "-B", str(EPC), "lock", "-h"], cwd=self.dir, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"Run a command in the machine's check turn\n\n{paragraph}\n")
        self.assertIn("epc hook pre-commit holds a turn where the checkout's epicycle.json holds check.commit",
                      " ".join(paragraph.split()))

    def test_the_readmes_commands_table_holds_the_epc_lock_row_and_bare_epc_prints_its_summary(self):
        summary = "Run a command in the machine's check turn"
        self.assertIn(("epc lock", summary), readme_rows())
        self.assertIn(("epc lock", summary), self.bare_epc())

    def test_epc_agent_env_h_prints_its_summary_first(self):
        self.assertEqual(self.agent_env_help().split("\n\n")[0], "Print the agent session's environment")

    def test_the_readmes_start_section_names_epc_repo_add_fork_and_epc_clone_fork(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        start = readme[readme.index("## Install"):readme.index("## Usage")]
        for command in ("epc repo add --fork", "epc clone --fork"):
            with self.subTest(command=command):
                self.assertIn(command, start)

    def test_the_readmes_commands_table_names_epc_repo_add_fork_and_epc_clone_fork(self):
        rows = dict(readme_rows())
        self.assertEqual(rows["epc clone [--fork] <url>…"], "Clone git repos into a new workspace")
        self.assertEqual(rows["epc repo add [--fork] <url>…"], "Add repos to the workspace")
        bare = dict(self.bare_epc())
        self.assertIn("epc clone [--fork] <url>…", bare)
        self.assertIn("epc repo add [--fork] <url>…", bare)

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

    def test_the_readmes_usage_gives_a_second_workspace_epc_agent_setup_name_and_a_cloud_environment_epicycle_app_and_epicycle_app_key(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        usage = " ".join(readme[readme.index("## Usage"):readme.index("## Commands")].split())
        self.assertIn("a second workspace: run `epc agent setup <name>`", usage)
        self.assertIn("a cloud environment: run `epc agent setup <name>` on your machine and give the environment "
                      "the secrets `EPICYCLE_APP`, the app's ID, and `EPICYCLE_APP_KEY`, its key's text.", usage)

    def test_agents_md_and_development_md_name_openssl_as_a_dependency_where_an_app_is_configured(self):
        agents = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
        development = " ".join((ROOT / "DEVELOPMENT.md").read_text(encoding="utf-8").split())
        self.assertIn("Commands need git, coreutils and python3's standard library, Python 3.9 and later; with the "
                      "agents' app configured, also `openssl`.", agents)
        self.assertIn("The kit runs on git 2.39 or later and Python 3.9 or later; with the agents' app configured, "
                      "also `openssl`", development)

    def test_the_bin_epc_header_has_doctor_write_nothing_in_the_workspace_or_on_the_host(self):
        paragraph, = [p for p in header().strip().split("\n\n") if p.startswith("epc doctor [--fix [--yes]]\n")]
        text = " ".join(paragraph.split())
        self.assertIn("a check lock that refuses; it writes nothing in the workspace or on the host.", text)

    def test_the_readme_states_the_lock_its_refusals_and_the_sandbox_entries(self):
        readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
        for said in ("Commits take the machine's check turn: a commit's check runs one at a time per user and machine",
                     "A lock that cannot be taken refuses the commit in one line naming the fix: allow writes to the "
                     "lock folder, or set `EPICYCLE_CACHE` to a local folder.",
                     "The lock folder is `lock/` of `$EPICYCLE_CACHE`, else of `${XDG_CACHE_HOME:-~/.cache}/epicycle`.",
                     "its `.claude/settings.json` holds the folder under `sandbox.filesystem.allowWrite`, and its "
                     "`.codex/config.toml` under `sandbox_workspace_write.writable_roots`.",
                     "`epc doctor` reports a missing entry and a lock that refuses."):
            with self.subTest(said=said):
                self.assertIn(said, readme)


class UnmanagedTermTest(unittest.TestCase):
    """The kit's name for a repo whose default branch holds no epicycle.json."""

    def test_no_file_of_bin_lib_skills_blocks_agents_tests_or_the_docs_names_a_guest(self):
        word = "gu" + "est"
        files = [path for folder in ("bin", "lib", "skills", "blocks", "agents", "tests", "docs")
                 for path in (ROOT / folder).rglob("*") if path.is_file() and "__pycache__" not in path.parts]
        files += sorted(ROOT.glob("*.md"))
        # This test's own name states the sentence it checks.
        named = [str(path.relative_to(ROOT)) for path in files
                 if word in str(path.relative_to(ROOT)).lower()
                 or word in path.read_text(encoding="utf-8", errors="replace").replace(self._testMethodName, "").lower()]
        self.assertEqual(named, [])



class OldestPythonTest(unittest.TestCase):
    """The kit's Python sources against each Python before 3.12 on the PATH."""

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
