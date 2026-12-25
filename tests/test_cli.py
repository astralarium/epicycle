"""The parser of bin/epc: the paths that print help and the text each command must carry."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EPC = ROOT / "bin" / "epc"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import cli  # noqa: E402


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
        capture_output=True,
        text=True,
        timeout=60,
    )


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
                        metavar = action.metavar or ""
                        assert isinstance(metavar, str)
                        self.assertNotRegex(metavar, r"[()]")

    def test_epc_h_and_epc_help_exit_0_and_print_a_row_per_command(self) -> None:
        rows = cli.rows(cli.parser())
        for option in ("-h", "--help"):
            with self.subTest(option=option):
                run = epc(option)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn(rows, run.stdout)
                self.assertIn("epc --version", run.stdout)

    def test_h_and_help_of_a_command_a_group_guard_and_hook_exit_0_printing_a_usage_line(
        self,
    ) -> None:
        for words in (["task", "finish"], ["task"], ["guard"], ["hook"]):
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
                    cli.add_command(commands, "it", summary, description)

    def test_an_argument_defined_with_a_blank_help_fails_the_parsers_build(self) -> None:
        commands = argparse.ArgumentParser(prog="epc").add_subparsers(parser_class=cli.Parser)
        command = cli.add_command(commands, "it", "Does it", "Does it.")
        group = command.exclusive()
        for blank in ("", "  \n"):
            with self.subTest(help=blank):
                with self.assertRaises(ValueError):
                    command.argument("--a", help=blank)
                with self.assertRaises(ValueError):
                    group.argument("--b", help=blank)


class SinceTimeTest(unittest.TestCase):
    def test_a_time_with_an_offset_reads_as_utc(self) -> None:
        self.assertEqual(cli.since_time("2026-01-01T12:00:00+02:00"), "2026-01-01T10:00:00Z")


if __name__ == "__main__":
    unittest.main()
