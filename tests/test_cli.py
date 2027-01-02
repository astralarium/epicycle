"""The parser of bin/epc: the paths that print help and the text each command must carry."""

from __future__ import annotations

import argparse
import ast
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cases import HostCase
from cases import WorktreeTestCase
from hoststub import HOOKLESS
from hoststub import Handler
from kit import ENV
from kit import EPC
from kit import REPO
from kit import ROOT
from kit import git

from epicycle import agent
from epicycle import cli
from epicycle import provider
from epicycle import style
from epicycle import watch


def every_parser(parser: cli.Parser) -> list[cli.Parser]:
    """The parser, its groups and its commands."""
    found = [parser]
    for child in (parser.children or {}).values():
        found += every_parser(child)
    return found


def epc(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(EPC), *args],
        cwd=ROOT,
        env=ENV,
        capture_output=True,
        text=True,
        timeout=60,
    )


class PythonFloorTest(unittest.TestCase):
    def test_bin_epc_and_the_module_it_checks_the_python_with_parse_on_python_3_9(self) -> None:
        for path in (EPC, ROOT / "lib" / "epicycle" / "__init__.py"):
            with self.subTest(path=path.name):
                ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 9))

    def test_each_command_of_epc_on_a_python_below_3_11_is_refused_in_one_line_and_guard_blocks(
        self,
    ) -> None:
        stubbed = (
            "import runpy, sys; sys.version_info = (3, 9, 6, 'final', 0); "
            "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
        )
        for args, status in (
            ((), 1),
            (("-h",), 1),
            (("doctor",), 1),
            (("hook", "pre-commit"), 1),
            (("guard",), 2),
            (("lock", "--", "true"), 75),
        ):
            with self.subTest(args=args):
                run = subprocess.run(
                    [sys.executable, "-B", "-c", stubbed, str(EPC), *args],
                    cwd=ROOT,
                    env=ENV,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual((run.returncode, run.stdout), (status, ""), run.stderr)
                self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
                self.assertIn("3.11", run.stderr)
                self.assertIn("3.9.6", run.stderr)


class GoneReaderTest(WorktreeTestCase):
    def test_epc_feature_start_makes_each_worktree_after_its_reader_has_gone(self) -> None:
        ws = self.workspace("r1", "r2", "r3")
        argv = [sys.executable, "-B", str(EPC), "feature", "start", "feat/z"]
        with subprocess.Popen(
            [*argv, "--repo", "r1,r2,r3"], cwd=ws, env=self.env, stdout=subprocess.PIPE
        ) as process:
            assert process.stdout is not None
            self.assertTrue(process.stdout.readline())
            process.stdout.close()
            self.assertEqual(process.wait(timeout=60), 0)
        for repo in ("r1", "r2", "r3"):
            self.assertTrue((ws / "feat" / "z" / repo / ".git").exists(), repo)

    def test_epc_feature_start_makes_each_worktree_after_its_terminal_has_closed(self) -> None:
        ws = self.workspace("r1", "r2")
        terminal, output = os.openpty()
        os.close(terminal)
        self.addCleanup(os.close, output)
        run = subprocess.run(
            [sys.executable, "-B", str(EPC), "feature", "start", "feat/z", "--repo", "r1,r2"],
            cwd=ws,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0)
        for repo in ("r1", "r2"):
            self.assertTrue((ws / "feat" / "z" / repo / ".git").exists(), repo)


class OutputTest(unittest.TestCase):
    def test_help_into_a_closed_reader_exits_0_and_says_nothing_on_stderr(self) -> None:
        read, write = os.pipe()
        os.close(read)
        self.addCleanup(os.close, write)
        run = subprocess.run(
            [sys.executable, "-B", str(EPC), "-h"],
            cwd=ROOT,
            env=ENV,
            stdout=write,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        self.assertEqual((run.returncode, run.stderr), (0, b""))

    def test_help_prints_where_the_encoding_lacks_a_character(self) -> None:
        run = subprocess.run(
            [sys.executable, "-B", str(EPC), "-h"],
            cwd=ROOT,
            env={**ENV, "PYTHONIOENCODING": "ascii"},
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)


class HelpTest(unittest.TestCase):
    def test_each_commands_help_formats_at_a_terminal_20_columns_wide_and_at_one_200_wide(
        self,
    ) -> None:
        self.addCleanup(os.environ.pop, "COLUMNS", None)
        for width in ("20", "200"):
            os.environ["COLUMNS"] = width
            for parser in every_parser(cli.parser()):
                with self.subTest(command=parser.prog, width=width):
                    self.assertTrue(parser.format_help())
                    for action in parser._actions:
                        self.assertNotRegex(" ".join(action.metavar or ""), r"[()]")

    def test_epc_h_and_epc_help_exit_0_and_print_a_row_per_command(self) -> None:
        rows = cli.rows(cli.parser())
        for option in ("-h", "--help"):
            with self.subTest(option=option):
                run = epc(option)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn(rows, run.stdout)
                self.assertIn("epc --version", run.stdout)

    def test_h_and_help_of_a_command_and_a_group_exit_0_printing_a_usage_line(
        self,
    ) -> None:
        for words in (["task", "finish"], ["task"], ["guard"], ["hook"], ["lock"]):
            for option in ("-h", "--help"):
                with self.subTest(command=words, option=option):
                    run = epc(*words, option)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertTrue(
                        run.stdout.startswith(f"usage: epc {' '.join(words)} "), run.stdout
                    )

    def test_a_help_row_wraps_at_100_columns_keeping_each_backticked_span_on_one_line(self) -> None:
        text = cli.row("  NAME  ", "word " * 17 + "x `epc agent env` and more words after it")
        self.assertTrue(all(len(line) <= 100 for line in text.splitlines()), text)
        self.assertTrue(any("`epc agent env`" in line for line in text.splitlines()), text)
        self.assertNotIn("\0", text)

    def test_a_command_defined_with_a_blank_summary_or_description_fails_the_parsers_build(
        self,
    ) -> None:
        commands = argparse.ArgumentParser(prog="epc").add_subparsers(parser_class=cli.Parser)
        for summary, description in (("", "Does it."), ("Does it", " \n")):
            with self.subTest(summary=summary, description=description):
                with self.assertRaises(ValueError):
                    cli.add_command(commands, "it", summary, description, run=lambda args: 0)

    def test_a_command_defined_without_a_function_fails_the_parsers_build(self) -> None:
        commands = argparse.ArgumentParser(prog="epc").add_subparsers(parser_class=cli.Parser)
        with self.assertRaises(TypeError):
            cli.add_command(commands, "it", "Does it", "Does it.")  # ty: ignore[missing-argument]

    def test_an_argument_defined_with_a_blank_help_fails_the_parsers_build(self) -> None:
        commands = argparse.ArgumentParser(prog="epc").add_subparsers(parser_class=cli.Parser)
        command = cli.add_command(commands, "it", "Does it", "Does it.", run=lambda args: 0)
        group = command.exclusive()
        for blank in ("", "  \n"):
            with self.subTest(help=blank):
                with self.assertRaises(ValueError):
                    command.argument("--a", help=blank)
                with self.assertRaises(ValueError):
                    group.argument("--b", help=blank)


class UsageErrorTest(unittest.TestCase):
    def test_a_usage_error_is_one_line_naming_the_command_the_help_or_the_list(self) -> None:
        for args, label, values in (
            (
                ("task", "view", "1.1", "--bogus"),
                "epc task view",
                ("--bogus", "`epc task view -h`"),
            ),
            (("task", "view", "1.1", "spare"), "epc task view", ("spare", "`epc task view -h`")),
            (("task", "--bogus", "view", "1.1"), "epc task", ("--bogus", "`epc task -h`")),
            (("doctor", "--bogus"), "epc doctor", ("--bogus", "`epc doctor -h`")),
            (("help",), "epc", ("`help`", "`epc`")),
            (("task", "nope"), "epc task", ("`nope`", "`epc task -h`")),
            (("task", "cancel", "1.1", "--reas", "x"), "epc task cancel", ("--reas",)),
            (("--bogus",), "epc", ("--bogus", "`epc -h`")),
            (("task", "finish", "-m", "-n is the dry run"), "epc task finish", ("<task>",)),
            (("task finish", "-h"), "epc", ("`epc task finish`",)),
        ):
            with self.subTest(args=args):
                run = epc(*args)
                self.assertEqual((run.returncode, run.stdout), (2, ""), run.stderr)
                self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
                self.assertTrue(run.stderr.startswith(f"{label}: "), run.stderr)
                self.assertNotIn("failed:", run.stderr)
                for value in values:
                    self.assertIn(value, run.stderr)


class ItemForBranchTest(WorktreeTestCase):
    def test_a_command_of_a_branch_refuses_an_issue_but_takes_a_branch_named_like_one(self) -> None:
        ws = self.workspace("app")
        git("branch", "34", cwd=ws / "main" / "app")
        url = "https://github.com/owner/app"
        for action, *args in (
            ("check", "12"),
            ("check", "#12"),
            ("check", "app#12"),
            ("check", "owner/app#12"),
            ("check", f"{url}/issues/12"),
            ("check", f"{url}/pull/12"),
            ("merge", "12"),
        ):
            with self.subTest(action=action, args=args):
                said = self.refused(*args, cwd=ws, action=action)
                self.assertIn(args[0], said)
                self.assertNotIn("epc feature start", said)
        for name in ("12", "app#12"):
            with self.subTest(command="epc worktree remove", name=name):
                said = self.refused(name, cwd=ws, action="remove")
                self.assertIn(f"{name} names an issue or a PR", said)
        for args, value in (
            (("feat/c#-support",), "`epc feature start feat/c#-support`"),
            (("34",), str(ws / "34" / "app")),
            (("12", "--repo", "nope"), "nope"),
        ):
            with self.subTest(args=args):
                self.assertIn(value, self.refused(*args, cwd=ws, action="check"))


class OptionPrefixTest(WorktreeTestCase):
    def test_a_prefix_of_abort_is_a_usage_error_and_keeps_the_merge(self) -> None:
        ws, feature = self.feature()
        (feature / "README.md").write_text("feature\n")
        git(*HOOKLESS, "commit", "-qam", "feat: change the readme", cwd=feature)
        self.push_commit("app", path="README.md")
        self.refused("feat/x", cwd=ws, action="merge")
        merge = ws / ".tasks" / "feat/x" / "merge" / "app"
        self.assertTrue(merge.is_dir())
        run = self.epc("feature", "merge", "--ab", "feat/x", cwd=ws, check=False)
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("`epc feature merge -h`", run.stderr)
        self.assertTrue(merge.is_dir())


# What the arguments of the writing commands take besides text for the host, by metavar.
NO_TEXT = set(
    "<issue> <pr> <epic> <task> <branch> <issue>|<branch> <issue>|<pr> <issue>|<epic>|<task> "
    "<branch>|<task> <base> <ref> <sha> <version> <time> <n> <comment-id> <login> <owner>/<repo> "
    "<dir> <path> [<name>=]<path> [<name>=]<url> <name>,…|none".split()
)
# Names of a repo, a remote, an app and an item listed already, and the message of a commit,
# which its push scans.
NAMED = {"--repo", "--remote", "name of agent setup", "--done", "--message"}


class ListOptionsTest(unittest.TestCase):
    def test_a_list_refuses_an_option_whose_filter_it_would_drop(self) -> None:
        # (the command's words past list, what the refusal names)
        for args, named in (
            (("pr", "--draft", "--state", "all"), "--draft"),
            (("pr", "--state", "open", "--state", "all"), "--state"),
            (("issue", "--author", "a", "--author", "b"), "--author"),
            (("issue", "--search", " "), "--search"),
            (("issue", "--limit", "0"), "--limit"),
            (("issue", "--state", "merged"), "--state"),
            (("issue", "--author", "@me"), "'@me'"),
            (("pr", "--author", "app/helper"), "'app/helper'"),
            (("issue", "--assignee", "@me"), "'@me'"),
            (("pr", "--head", "owner:feat/x"), "'owner:feat/x'"),
            (("pr", "--base", "owner:main"), "'owner:main'"),
        ):
            with self.subTest(args=args):
                run = epc(args[0], "list", *args[1:])
                self.assertNotEqual(run.returncode, 0, run.stdout)
                self.assertIn(named, run.stderr)

    def test_a_list_takes_the_login_of_a_person_or_an_app_and_a_branch_with_a_slash(
        self,
    ) -> None:
        args = ("pr", "list", "--author", "helper[bot]", "--assignee", "a_b-1", "--head", "feat/x")
        read = cli.parser().parse_args([*args, "--base", "main"])
        self.assertEqual(
            (read.author, read.assignee, read.head, read.base),
            ("helper[bot]", "a_b-1", "feat/x", "main"),
        )


class GivenTextTest(unittest.TestCase):
    def test_each_argument_of_a_writing_command_that_holds_text_for_the_host_is_marked(
        self,
    ) -> None:
        for words, _, parser in cli.commands(cli.parser()):
            if not parser.get_default("writes") or words[0] in ("lock", "hook", "guard"):
                continue
            for action in parser._actions:
                name = (action.option_strings or [f"{action.dest} of {' '.join(words)}"])[-1]
                if action.nargs != 0 and action.metavar not in NO_TEXT and name not in NAMED:
                    with self.subTest(command=words, argument=name):
                        self.assertIn(action.dest, parser.get_default("given"))


class NextStepTest(unittest.TestCase):
    def test_a_command_prints_its_next_step_last_only_where_it_exits_0(self) -> None:
        denied = provider.Refused("denied")
        for name, step, status, refused, printed in (
            ("done", "run `epc next`", 0, [], "work\nnext: run `epc next`\n"),
            ("done without a step", None, 0, [], "work\n"),
            ("failed", "run `epc next`", 1, [], "work\n"),
            ("a refused write", "run `epc next`", 0, [denied], "work\n"),
        ):

            def dispatch(*_: object, step: str | None = step, status: int = status) -> int:
                print("work")
                if step:
                    style.next_step(step)
                return status

            out = io.StringIO()
            with (
                self.subTest(name),
                mock.patch.object(cli, "dispatch", dispatch),
                mock.patch.object(agent, "REFUSED", refused),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(cli.main(["next"]), int(bool(status or refused)))
                self.assertEqual(out.getvalue(), printed)


class HostFailureTest(unittest.TestCase):
    def test_a_command_that_meets_a_host_failure_exits_1_in_one_line(self) -> None:
        for error in (provider.HostError("GET /repos: 500", 500), watch.Failure("no repo left")):
            err = io.StringIO()
            args = argparse.Namespace(writes=False, given={}, run=mock.Mock(side_effect=error))
            with self.subTest(type(error).__name__), contextlib.redirect_stderr(err):
                self.assertEqual(cli.dispatch(args, "pr view"), 1)
                self.assertEqual(err.getvalue(), f"epc pr view: {error}\n")


class ApiTest(HostCase):
    RUNS = "/repos/owner/repo/actions/runs"

    def api(self, *args: str) -> str:
        return self.epc("api", *args).stdout

    def paged_object(self) -> None:
        """Serves RUNS as two pages of an object with one list."""
        runs, port = self.RUNS, self.host.server.server_port

        class Paged(Handler):
            def do_GET(self) -> None:
                path, _, query = self.path.partition("?")
                if path != runs:
                    super().do_GET()
                elif query == "page=2":
                    self.answer(200, {"total_count": 3, "workflow_runs": [3]})
                else:
                    link = (
                        f'<http://127.0.0.1:{port}/repositories/1/actions/runs?page=2>; rel="next"'
                    )
                    page = {"total_count": 3, "workflow_runs": [1, 2]}
                    self.answer(200, page, {"Link": link})

        self.host.server.RequestHandlerClass = Paged

    def test_the_answer_prints_as_github_sent_it_and_pages_joins_the_pages_of_its_list(
        self,
    ) -> None:
        releases = f"/repos/{REPO}/releases"
        self.host.server.answers[releases] = [1, 2, 3]
        self.assertEqual(self.api(f"{releases}?per_page=2"), "[1, 2]\n")
        self.assertEqual(json.loads(self.api(releases[1:] + "?per_page=2", "--pages")), [1, 2, 3])
        self.paged_object()
        self.assertEqual(
            json.loads(self.api(self.RUNS[1:], "--pages")),
            {"total_count": 3, "workflow_runs": [1, 2, 3]},
        )
        # The host sends both as JSON escapes; UTF-8 has no form for a lone surrogate.
        self.host.server.answers[releases] = ["café", "\ud800"]
        self.assertEqual(self.api(releases, "--pages"), '["café", "\\ud800"]\n')
        self.host.server.texts["/repos/owner/repo/log"] = "\x1b[31mred\x1b[0m line\n"
        self.assertEqual(self.api("repos/owner/repo/log"), "red line\n")

    def test_what_a_url_cannot_hold_is_sent_encoded_and_the_rest_as_typed(self) -> None:
        self.host.server.answers["/search/issues"] = []
        for path, sent in (
            ("search/issues?q=repo:o/r in:comments", "q=repo:o/r%20in:comments"),
            ("search/issues?q=café", "q=caf%C3%A9"),
            ("search/issues?q=a%20b+%C3%A9&labels[]=x,y;z!", "q=a%20b+%C3%A9&labels[]=x,y;z!"),
            ('search/issues?q="100%"', "q=%22100%25%22"),
            ("search/issues?q=C# #7", "q=C%23%20%237"),
        ):
            with self.subTest(path):
                self.host.requests.clear()
                self.api(path)
                self.assertEqual(self.host.requests, [f"/search/issues?{sent}"])

    def test_pages_refuses_an_answer_without_one_list_and_a_refusal_gives_githubs_reason(
        self,
    ) -> None:
        self.host.server.answers["/repos/owner/repo/compare"] = {"commits": [], "files": []}
        self.host.server.texts["/repos/owner/repo/log"] = "a line\n"
        for path in ("repos/owner/repo", "repos/owner/repo/compare", "repos/owner/repo/log"):
            with self.subTest(path):
                self.assertIn(path, self.refused("api", path, "--pages"))
        self.host.deny("/repos/owner/repo/releases", 403, "Blocked for a reason")
        self.assertIn("Blocked for a reason", self.refused("api", "repos/owner/repo/releases"))

    def test_a_url_graphql_and_a_line_break_are_refused_and_nothing_is_sent(self) -> None:
        host = self.host.url.partition("//")[2]
        # Each form alone, and with text that is sent encoded.
        for path in (
            f"{self.host.url}/repos/{REPO}",
            f"{self.host.url}/repos/{REPO}/é a",
            f"//{host}/repos/{REPO}",
            f"//{host}/é a",
            "graphql",
            "/graphql?query=x",
            "graphql?query={ viewer }",
            "/GraphQL/?q=é",
            f"repos/{REPO}\nreleases",
            f"repos/{REPO}/é a\r",
            f"repos/{REPO}\u2028releases",
            "repos/owner/rep%6f/releases",
            "repos/owner",
        ):
            with self.subTest(path):
                self.refused("api", path)
        self.assertEqual(self.host.authorizations, [])


class RepoFolderTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.outside = Path(folder.name).resolve()
        self.ws = self.outside / "ws"
        (self.ws / "main" / "app" / ".git").mkdir(parents=True)
        origins = {"app": "https://github.com/example/app.git", "lab": "https://example.com/x/lab"}
        (self.ws / "epicycle.json").write_text(
            json.dumps({"repos": {n: {"remotes": {"origin": url}} for n, url in origins.items()}})
        )

    def test_an_item_of_a_repo_folder_reads_as_owner_and_repo_and_other_text_stays(self) -> None:
        url = "https://github.com/example/app/issues/7"
        kept = ("owner/app#7", "#7", "7", url, "feat/x", "app#7.1")
        with contextlib.chdir(self.ws):
            for text, read in (("app#7", "example/app#7"), *((text, text) for text in kept)):
                with self.subTest(text):
                    self.assertEqual(cli.item_name(text), read)

    def test_repo_takes_a_folder_name_and_refuses_one_the_workspace_does_not_have(self) -> None:
        with contextlib.chdir(self.ws):
            self.assertEqual(cli.repo_name("app"), "example/app")
            self.assertEqual(cli.repo_name("owner/app"), "owner/app")
            for name, said in (("web", ("web", "app, lab")), ("lab", ("lab", "GitHub"))):
                with self.subTest(name), self.assertRaises(argparse.ArgumentTypeError) as refused:
                    cli.repo_name(name)
                for value in (*said, "<owner>/<repo>"):
                    self.assertIn(value, str(refused.exception))

    def test_a_folder_item_of_a_faulty_workspace_entry_names_the_field(self) -> None:
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": {"app": {}}}))
        run = subprocess.run(
            [sys.executable, "-B", str(EPC), "issue", "view", "app#7"],
            cwd=self.ws,
            env=ENV,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual((run.returncode, run.stderr.count("\n")), (1, 1), run.stderr)
        self.assertIn("repos.app.remotes", run.stderr)

    def test_outside_a_workspace_a_folder_item_is_refused_naming_the_full_form(self) -> None:
        err = io.StringIO()
        with contextlib.chdir(self.outside), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit):
                cli.main(["issue", "view", "app#7"])
        self.assertIn("<owner>/<repo>#7", err.getvalue())


class SinceTimeTest(unittest.TestCase):
    def test_a_time_with_an_offset_reads_as_utc(self) -> None:
        self.assertEqual(cli.since_time("2026-01-01T12:00:00+02:00"), "2026-01-01T10:00:00Z")
