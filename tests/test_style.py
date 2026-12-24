"""What epc shows a person at a terminal, and elsewhere (lib/epicycle/style.py)."""

from __future__ import annotations

import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_epicycle import ROOT

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import doctor  # noqa: E402
from epicycle import setup  # noqa: E402
from epicycle import style  # noqa: E402
from epicycle import watch  # noqa: E402


class Stream(io.TextIOWrapper):
    def __init__(self, terminal: bool, encoding: str = "utf-8") -> None:
        self.raw = io.BytesIO()
        super().__init__(self.raw, encoding=encoding)
        self.terminal = terminal

    def isatty(self) -> bool:
        return self.terminal

    def text(self) -> str:
        self.flush()
        return self.raw.getvalue().decode(self.encoding)


class StyleTest(unittest.TestCase):
    def setUp(self) -> None:
        patched = mock.patch.dict(os.environ, {"TERM": "xterm"})
        patched.start()
        self.addCleanup(patched.stop)
        for name in ("NO_COLOR", "EPICYCLE_AGENT"):
            os.environ.pop(name, None)

    def printed(
        self, call: object, *args: object, terminal: bool = True, encoding: str = "utf-8"
    ) -> tuple[str, str]:
        """(stdout, stderr) of call(*args), both a terminal or neither."""
        out, err = Stream(terminal, encoding), Stream(terminal, encoding)
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            assert callable(call)
            call(*args)
        return out.text(), err.text()

    def test_a_terminal_line_takes_its_kinds_mark_in_the_forms_its_encoding_holds(self) -> None:
        for kind, encoding, shown in (
            (style.FAILED, "utf-8", "\033[31m✗\033[0m it"),
            (style.NEEDS, "utf-8", "\033[33m!\033[0m it"),
            (style.OK, "utf-8", "\033[32m✓\033[0m it"),
            (style.FAILED, "ascii", "\033[31mx\033[0m it"),
            (style.OK, "ascii", "\033[32m+\033[0m it"),
            (None, "utf-8", "it"),
        ):
            with self.subTest(kind=kind, encoding=encoding):
                out, _ = self.printed(style.say, "it", kind, encoding=encoding)
                self.assertEqual(out, f"{shown}\n")

    def test_no_color_and_a_dumb_terminal_drop_every_escape_code(self) -> None:
        for name, value in (("NO_COLOR", "1"), ("TERM", "dumb")):
            with self.subTest(name), mock.patch.dict(os.environ, {name: value}):
                out, _ = self.printed(style.say, "  run `epc sync`", style.NEEDS)
                self.assertEqual(out, "  ! run `epc sync`\n")

    def test_a_terminal_gets_commands_bold_and_no_escape_code_of_the_texts(self) -> None:
        out, _ = self.printed(style.say, "\033[2Jtitle\033]0;x\007\x9b2J \r; run `epc sync`")
        self.assertEqual(out, "title2J ; run `\033[1mepc sync\033[0m`\n")

    def test_a_pipe_and_an_agent_session_get_the_text_unchanged(self) -> None:
        text = "title\033[2J run `epc sync`"
        for name, env, terminal in (
            ("a pipe", {}, False),
            ("an agent", {"EPICYCLE_AGENT": "1"}, True),
        ):
            with self.subTest(name), mock.patch.dict(os.environ, env):
                self.assertEqual(
                    self.printed(style.say, text, style.NEEDS, terminal=terminal),
                    (f"{text}\n", ""),
                )
                self.assertEqual(
                    self.printed(style.error, "epc sync", "one\ntwo", terminal=terminal),
                    ("", "epc sync: one\nepc sync: two\n"),
                )
                self.assertEqual(
                    self.printed(style.error, "epc doctor", "one\ntwo", terminal=terminal),
                    ("", "epc doctor: failed: one\nepc doctor: failed: two\n"),
                )

    def test_a_commands_error_line_at_a_terminal_is_marked_failed(self) -> None:
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            _, err = self.printed(style.error, "epc sync", "no")
        self.assertEqual(err, "✗ epc sync: no\n")

    def test_setup_marks_the_first_line_of_what_it_made_with_a_kind_and_leaves_a_heredoc_as_it_is(
        self,
    ) -> None:
        lines = [
            "found: here",
            setup.user_item("reopen"),
            style.Marked(style.NEEDS, "confirm, run:\nepc setup <<'EOF'\n{}\nEOF"),
            style.Marked(style.OK, "nothing to do"),
        ]
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            out, _ = self.printed(setup.show, lines)
        self.assertEqual(
            out.splitlines(),
            [
                "found: here",
                "  ! the user: reopen",
                "! confirm, run:",
                "epc setup <<'EOF'",
                "{}",
                "EOF",
                "✓ nothing to do",
            ],
        )

    def test_setup_marks_the_restart_it_asks_of_the_user(self) -> None:
        line = setup.resume_line({}, Path("ws"), Path("ws"), setup.Answers())
        self.assertEqual(getattr(line, "kind", None), style.NEEDS)

    def report(
        self, problems: list[str], notices: list[tuple[str, str]], terminal: bool = True
    ) -> tuple[str, str]:
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            return self.printed(doctor.report, problems, notices, "v1.0.0", terminal=terminal)

    def test_doctors_terminal_report_holds_failures_and_notes_by_repo_and_ends_on_what_needs_the_user(
        self,
    ) -> None:
        out, err = self.report(
            ["main/app: broken", "the harness: gone"],
            [
                (style.NOTE, "main/app: stale; run `epc sync`"),
                (style.NEEDS, "main/web: differs; run `epc doctor --fix`"),
                (style.NEEDS, "main/web: no check; run `epc agent setup`"),
            ],
        )
        self.assertEqual(err, "")
        self.assertEqual(
            out.splitlines(),
            [
                "main/app",
                "  ✗ broken",
                "  stale; run `epc sync`",
                "workspace",
                "  ✗ the harness: gone",
                "",
                "✗ 2 failed",
                "",
                "! main/web: differs; run `epc doctor --fix`",
                "! main/web: no check; run `epc agent setup`",
                "! 2 need you: run `epc doctor --fix`, then `epc agent setup`",
            ],
        )

    def test_doctors_terminal_report_counts_what_needs_the_user_from_two_on(self) -> None:
        out, _ = self.report([], [(style.NEEDS, "no app")])
        self.assertEqual(out.splitlines(), ["✓ v1.0.0 ok", "", "! no app"])

    def test_a_failure_of_several_lines_takes_one_mark_and_indents_the_rest(self) -> None:
        out, _ = self.report(["main/app: exited 1: Traceback\n  File a\n\nboom"], [])
        self.assertEqual(
            out.splitlines()[:4],
            ["main/app", "  ✗ exited 1: Traceback", "      File a", "    boom"],
        )

    def test_doctors_plain_lines_each_name_their_kind_hold_no_escape_code_and_count_no_failures(
        self,
    ) -> None:
        out, err = self.report(
            ["li\x1b[31mnt\rX\x9b2J\n\nmore"], [(style.NOTE, "a note")], terminal=False
        )
        self.assertEqual(out, "epc doctor: note: a note\n")
        self.assertEqual(err, "epc doctor: failed: lintX2J\nepc doctor: failed: more\n")

    def test_a_character_the_terminals_encoding_lacks_is_escaped(self) -> None:
        out, _ = self.printed(style.say, "link \u65e5", style.FAILED, encoding="latin-1")
        self.assertEqual(out, "\033[31mx\033[0m link \\u65e5\n")

    def test_epc_watchs_error_at_a_terminal_is_marked_and_holds_no_escape_code_of_the_hosts(
        self,
    ) -> None:
        err = Stream(True)
        refused = watch.Failure("no\x1b[2J")
        opened = mock.patch.object(watch.Waiter, "open", side_effect=refused)
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}), opened:
            self.assertEqual(watch.main(err=err), 1)
        self.assertEqual(err.text(), "✗ epc watch: no\n")

    def test_a_closed_stream_raises_nothing(self) -> None:
        with mock.patch("sys.stdout", None), mock.patch("sys.stderr", None):
            self.assertEqual(doctor.report(["broken"], [(style.NOTE, "a note")], "v1.0.0"), 1)


if __name__ == "__main__":
    unittest.main()
