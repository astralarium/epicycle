"""The rules of a commit message (lib/epicycle/commit_message.py)."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import commit_message  # noqa: E402

# The footers of a `!` commit's closing paragraph,
# as commit_message.check and lib/epicycle/release.py read them:
# (case, closing paragraph, footer texts, the refusal or None).
NEEDS_FOOTER = "`!` needs a `BREAKING CHANGE:` footer"
HOLDS_TRAILER = (
    "the `BREAKING CHANGE:` footer holds the trailer `{}`; "
    "put other trailers in a paragraph of their own"
)
FOOTER_CASES = (
    ("text on the token's line", "BREAKING CHANGE: rename the field", ["rename the field"], None),
    ("text on the next line", "BREAKING CHANGE:\n  rename the field", ["rename the field"], None),
    ("the hyphenated token", "BREAKING-CHANGE: rename the field", ["rename the field"], None),
    (
        "a continuation line",
        "BREAKING CHANGE: rename the field\nin AGENTS.md",
        ["rename the field in AGENTS.md"],
        None,
    ),
    (
        "two footers",
        "BREAKING CHANGE: rename the field\nBREAKING CHANGE: drop a key",
        ["rename the field", "drop a key"],
        None,
    ),
    (
        "a trailer in its own paragraph",
        "BREAKING CHANGE: rename the field\n\nRefs: #1",
        ["rename the field"],
        None,
    ),
    (
        "a trailer in the footer's paragraph",
        "BREAKING-CHANGE: rename the field\nTask: 4",
        None,
        HOLDS_TRAILER.format("Task: 4"),
    ),
    (
        "a continuation line shaped like a trailer",
        "BREAKING CHANGE: rename the field\nConsumers: edit AGENTS.md",
        None,
        HOLDS_TRAILER.format("Consumers: edit AGENTS.md"),
    ),
    ("the token in a bullet", "- BREAKING CHANGE: rename the field", None, NEEDS_FOOTER),
    ("text after a blank line", "BREAKING CHANGE:\n\nrename the field", None, NEEDS_FOOTER),
)


def bang_message(paragraph: str) -> str:
    return f"feat(app)!: change the format\n\nWhat changed.\n\n{paragraph}\n"


class CommitMessageTest(unittest.TestCase):
    def assert_accepts(self, *messages: str) -> None:
        for message in messages:
            self.assertEqual(commit_message.check(message), [], repr(message))

    def assert_refuses(self, message: str, *reasons: str) -> None:
        found = commit_message.check(message)
        self.assertEqual(len(found), len(reasons), found)
        for line, reason in zip(found, reasons):
            self.assertIn(reason, line)

    def test_accepts_any_scope_several_scopes_and_none(self) -> None:
        self.assert_accepts(
            "feat(app): add a thing\n",
            "fix(tools): mend a tool\n",
            "docs(app,tools): describe both\n",
            "chore: tidy up\n",
        )

    def test_accepts_a_scope_with_the_characters_package_names_use(self) -> None:
        self.assert_accepts(
            "chore(My_pkg.v2-x): tidy up\n",
            "fix(other_pkg.js,My_pkg.v2-x): mend both\n",
            "feat(@acme/ui): add button\n",
            "feat(apps/web): add page\n",
        )

    def test_refuses_a_scope_outside_the_scope_characters_naming_each(self) -> None:
        self.assert_refuses("feat(app,org+pkg): add a thing\n", "scope `org+pkg` is not a scope")
        self.assert_refuses("feat(app,): add a thing\n", "scope `` is not a scope")

    def test_names_a_bad_scope_beside_the_headers_other_errors(self) -> None:
        self.assert_refuses(
            "feat(ok,a b): Upper.\n",
            "scope `a b` is not a scope",
            "summary starts with an uppercase letter",
            "summary ends with a period",
        )

    def test_refuses_an_unknown_type(self) -> None:
        self.assert_refuses("feature(app): add a thing\n", "type `feature` is not one of")

    def test_refuses_a_header_over_72_characters(self) -> None:
        header = "feat(app): " + "a" * 62
        self.assert_accepts(header[:-1] + "\n")
        self.assert_refuses(header + "\n", "header is 73 characters; the limit is 72")

    def test_refuses_an_uppercase_summary(self) -> None:
        self.assert_refuses("feat(app): Add a thing\n", "summary starts with an uppercase letter")

    def test_refuses_a_period_ended_summary(self) -> None:
        self.assert_refuses("feat(app): add a thing.\n", "summary ends with a period")

    def test_refuses_a_non_blank_second_line(self) -> None:
        self.assert_refuses(
            "feat(app): add a thing\nbody right away\n", "second line must be blank"
        )

    def test_refuses_a_bang_without_a_breaking_change_footer(self) -> None:
        self.assert_refuses(
            "feat(app)!: change the format\n\nWhat changed.\n",
            "`!` needs a `BREAKING CHANGE:` footer",
        )
        self.assert_accepts(
            "feat(app)!: change the format\n\nWhat changed.\n\nBREAKING CHANGE: rename the field.\n"
        )

    def test_accepts_a_bang_with_a_breaking_change_footer_holding_text_and_no_trailer(self) -> None:
        for case, paragraph, _, refusal in FOOTER_CASES:
            with self.subTest(case=case):
                if refusal:
                    self.assert_refuses(bang_message(paragraph), refusal)
                else:
                    self.assert_accepts(bang_message(paragraph))

    def test_refuses_a_footer_that_git_appends_a_trailer_to(self) -> None:
        message = bang_message("BREAKING-CHANGE: rename the field")
        appended = subprocess.run(
            ["git", "interpret-trailers", "--trailer", "Task: 4"],
            input=message,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertIn("BREAKING-CHANGE: rename the field\nTask: 4\n", appended)
        self.assert_refuses(appended, HOLDS_TRAILER.format("Task: 4"))

    def test_refuses_a_footer_holding_a_trailer_without_a_bang(self) -> None:
        self.assert_refuses(
            "feat(app): add a thing\n\nBREAKING CHANGE: rename the field\nTask: 4\n",
            HOLDS_TRAILER.format("Task: 4"),
        )

    def test_a_change_is_breaking_by_its_mark_or_a_footer_with_or_without_text(self) -> None:
        for message, expected in (
            ("feat: a", (False, [])),
            ("feat!: a", (True, [])),
            ("feat: a\n\nBREAKING CHANGE: b", (True, ["b"])),
            ("feat: a\n\nBREAKING CHANGE:\n\nb", (True, [])),
            ("feat: a\n\nBREAKING CHANGE:\n## b", (True, [])),
            ("feat: a\n\n- BREAKING CHANGE: b", (False, [])),
            ("", (False, [])),
        ):
            with self.subTest(message):
                lines = commit_message.message_lines(message)
                self.assertEqual(commit_message.breaking(lines), expected)

    def test_refuses_a_header_outside_the_format(self) -> None:
        self.assert_refuses("add a thing\n", "header must be `type(scope): summary`")

    def test_accepts_the_header_of_a_revert(self) -> None:
        self.assert_accepts('Revert "feat(app): add a thing"\n')


if __name__ == "__main__":
    unittest.main()
