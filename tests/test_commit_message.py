"""The rules of a commit message (lib/epicycle/commit_message.py)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import commit_message  # noqa: E402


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

    def test_a_change_is_breaking_by_the_mark_of_its_header_alone(self) -> None:
        for header, breaking in (
            ("feat!: a", True),
            ("fix(app)!: a (#7)", True),
            ("feat: a", False),
            ("feat: a! b", False),
            ('Revert "feat!: a"', False),
            ("", False),
        ):
            with self.subTest(header):
                self.assertEqual(commit_message.marks_breaking(header), breaking)
        self.assert_accepts("feat(app)!: change the format\n")

    def test_refuses_a_header_outside_the_format(self) -> None:
        self.assert_refuses("add a thing\n", "header must be `type(scope): summary`")

    def test_accepts_the_header_of_a_revert(self) -> None:
        self.assert_accepts('Revert "feat(app): add a thing"\n')


if __name__ == "__main__":
    unittest.main()
