"""bin/check-commit-message, and the commit-msg hook running it."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
CHECKER = ROOT / "bin" / "check-commit-message"
HOOK = ROOT / "hooks" / "commit-msg"

# The cache folder ENV names, empty at first: git and epc take their turns there.
CACHE = tempfile.mkdtemp(prefix="epicycle-cache.")
atexit.register(shutil.rmtree, CACHE, True)
ENV = {
    k: v
    for k, v in os.environ.items()
    if not k.startswith(("GIT_", "EPICYCLE_", "KIT_")) and k != "CLAUDE_PROJECT_DIR"
}
ENV.update(GIT_CONFIG_GLOBAL=str(GITCONFIG), GIT_CONFIG_NOSYSTEM="1", XDG_CACHE_HOME=CACHE)

CONFIG = {"version": "", "commit": "", "check": "true"}

# The footers of a `!` commit's closing paragraph,
# as commit-msg and lib/epicycle/release.py read them:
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
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-commit-msg.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        subprocess.run(["git", "init", "-q", str(self.dir)], env=ENV, check=True)
        (self.dir / "epicycle.json").write_text(json.dumps(CONFIG))

    def checker(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(CHECKER), *args], cwd=self.dir, env=ENV, capture_output=True, text=True
        )

    def check(self, message: str) -> subprocess.CompletedProcess[str]:
        (self.dir / "message").write_text(message)
        return self.checker(str(self.dir / "message"))

    def assert_accepts(self, *messages: str) -> None:
        for message in messages:
            result = self.check(message)
            self.assertEqual(result.returncode, 0, f"{message!r}: {result.stderr}")

    def assert_refuses(self, message: str, reason: str) -> None:
        result = self.check(message)
        self.assertEqual(result.returncode, 1, f"{message!r} passed")
        self.assertIn(f"commit message: {reason}", result.stderr)

    def test_commit_msg_passes_a_scope_the_project_never_listed_and_refuses_a_scope_with_a_space(
        self,
    ) -> None:
        (self.dir / "message").write_text("feat(never-listed): add a thing\n")
        passed = subprocess.run(
            [str(HOOK), str(self.dir / "message")],
            cwd=self.dir,
            env=ENV,
            capture_output=True,
            text=True,
        )
        self.assertEqual(passed.returncode, 0, passed.stderr)
        (self.dir / "message").write_text("feat(my pkg): add a thing\n")
        refused = subprocess.run(
            [str(HOOK), str(self.dir / "message")],
            cwd=self.dir,
            env=ENV,
            capture_output=True,
            text=True,
        )
        self.assertEqual(refused.returncode, 1)
        self.assertIn(
            "commit message: scope `my pkg` is not a scope: a scope holds letters, digits",
            refused.stderr,
        )

    def test_the_commit_msg_hook_refuses_a_task_trailer_outside_the_form_naming_the_form(
        self,
    ) -> None:
        for value in ("54.1", "lib-54.1", "lib#54"):
            with self.subTest(value=value):
                (self.dir / "message").write_text(
                    f"feat(app): add a thing\n\nWhat changed.\n\nTask: {value}\n"
                )
                refused = subprocess.run(
                    [str(HOOK), str(self.dir / "message")],
                    cwd=self.dir,
                    env=ENV,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(refused.returncode, 1)
                self.assertEqual(
                    refused.stderr,
                    f"commit message: the `Task:` trailer `{value}` names no task; "
                    "write `Task: <repo>#<n>.<k>`\n",
                )
        self.assert_accepts(
            "feat(app): add a thing\n\nTask: lib#54.1\n",
            "feat(app): add a thing\n\nTask: my-lib#1.12\n",
        )

    def test_the_commit_msg_hook_accepts_a_patchs_task_trailer_lib_0_1(self) -> None:
        self.assert_accepts("fix(app): mend a thing\n\nTask: lib#0.1\n")

    def test_accepts_any_scope_several_scopes_and_none(self) -> None:
        self.assert_accepts(
            "feat(app): add a thing\n",
            "fix(tools): mend a tool\n",
            "docs(app,tools): describe both\n",
            "chore: tidy up\n",
        )

    def test_accepts_a_scope_with_the_characters_package_names_use(self) -> None:
        self.assert_accepts(
            "chore(My_pkg.v2-x): tidy up\n", "fix(other_pkg.js,My_pkg.v2-x): mend both\n"
        )

    def test_refuses_a_scope_outside_the_scope_characters_naming_each(self) -> None:
        self.assert_refuses("feat(app,@org/pkg): add a thing\n", "scope `@org/pkg` is not a scope")
        self.assert_refuses("feat(app,): add a thing\n", "scope `` is not a scope")

    def test_names_a_bad_scope_beside_the_headers_other_errors(self) -> None:
        result = self.check("feat(ok,a b): Upper.\n")
        self.assertEqual(result.returncode, 1)
        for reason in (
            "scope `a b` is not a scope",
            "summary starts with an uppercase letter",
            "summary ends with a period",
        ):
            self.assertIn(f"commit message: {reason}", result.stderr)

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
            env=ENV,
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

    def test_refuses_a_header_outside_the_format(self) -> None:
        self.assert_refuses("add a thing\n", "header must be `type(scope): summary`")

    def test_accepts_git_generated_headers(self) -> None:
        self.assert_accepts(
            "Merge branch 'feature/x' into epic/01-data\n",
            'Revert "feat(app): add a thing"\n',
            "fixup! feat(app): add a thing\n",
            "squash! feat(app): add a thing\n",
            "amend! feat(app): add a thing\n",
        )

    def test_reads_the_message_above_the_scissors_without_comment_lines(self) -> None:
        self.assert_accepts(
            "feat(app): add a thing\n# Please enter the commit message\n\n"
            "# ------------------------ >8 ------------------------\nDiff Text.\n"
        )

    def test_refuses_a_message_that_is_not_utf_8(self) -> None:
        (self.dir / "message").write_bytes(b"feat(app): add a \xff thing\n")
        result = self.checker(str(self.dir / "message"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("commit message: message is not valid UTF-8", result.stderr)

    def test_refuses_an_option_with_the_usage(self) -> None:
        result = self.checker("--scopes")
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage: check-commit-message <message file>", result.stderr)


if __name__ == "__main__":
    unittest.main()
