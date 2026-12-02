"""bin/check-commit-message in a checkout whose agent-kit.json lists scopes and names a scope
command."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECKER = ROOT / "bin" / "check-commit-message"

ENV = {k: v for k, v in os.environ.items()
       if not k.startswith(("GIT_", "AGENT_KIT_", "KIT_")) and k != "CLAUDE_PROJECT_DIR"}
ENV.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

CONFIG = {"version": "", "commit": "", "skills": [], "agents": [], "gate": {"command": "true"},
          "scopes": {"list": ["app", "docs"], "command": "printf 'tools\\ndocs\\n'"}, "lfs": False}

# The footers of a `!` commit's closing paragraph, as commit-msg and scripts/release read them:
# (case, closing paragraph, footer texts, the refusal or None).
NEEDS_FOOTER = "`!` needs a `BREAKING CHANGE:` footer"
HOLDS_TRAILER = ("the `BREAKING CHANGE:` footer holds the trailer `{}`; "
                 "put other trailers in a paragraph of their own")
FOOTER_CASES = (
    ("text on the token's line", "BREAKING CHANGE: rename the field", ["rename the field"], None),
    ("text on the next line", "BREAKING CHANGE:\n  rename the field", ["rename the field"], None),
    ("the hyphenated token", "BREAKING-CHANGE: rename the field", ["rename the field"], None),
    ("a continuation line", "BREAKING CHANGE: rename the field\nin AGENTS.md", ["rename the field in AGENTS.md"], None),
    ("two footers", "BREAKING CHANGE: rename the field\nBREAKING CHANGE: drop a key",
     ["rename the field", "drop a key"], None),
    ("a trailer in its own paragraph", "BREAKING CHANGE: rename the field\n\nRefs: #1", ["rename the field"], None),
    ("a trailer in the footer's paragraph", "BREAKING-CHANGE: rename the field\nTask: 4", None,
     HOLDS_TRAILER.format("Task: 4")),
    ("a continuation line shaped like a trailer", "BREAKING CHANGE: rename the field\nConsumers: edit AGENTS.md",
     None, HOLDS_TRAILER.format("Consumers: edit AGENTS.md")),
    ("the token in a bullet", "- BREAKING CHANGE: rename the field", None, NEEDS_FOOTER),
    ("text after a blank line", "BREAKING CHANGE:\n\nrename the field", None, NEEDS_FOOTER),
)


def bang_message(paragraph):
    return f"feat(app)!: change the format\n\nWhat changed.\n\n{paragraph}\n"


class CommitMessageTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="agent-kit-commit-msg.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        subprocess.run(["git", "init", "-q", str(self.dir)], env=ENV, check=True)
        self.configure(CONFIG)

    def configure(self, data):
        (self.dir / "agent-kit.json").write_text(json.dumps(data))

    def checker(self, *args):
        return subprocess.run([str(CHECKER), *args], cwd=self.dir, env=ENV, capture_output=True, text=True)

    def check(self, message):
        (self.dir / "message").write_text(message)
        return self.checker(str(self.dir / "message"))

    def assert_accepts(self, *messages):
        for message in messages:
            result = self.check(message)
            self.assertEqual(result.returncode, 0, f"{message!r}: {result.stderr}")

    def assert_refuses(self, message, reason):
        result = self.check(message)
        self.assertEqual(result.returncode, 1, f"{message!r} passed")
        self.assertIn(f"commit message: {reason}", result.stderr)

    def test_accepts_a_listed_scope_a_scope_the_scope_command_prints_several_scopes_and_none(self):
        self.assert_accepts("feat(app): add a thing\n", "fix(tools): mend a tool\n",
                            "docs(app,tools): describe both\n", "chore: tidy up\n")

    def test_accepts_a_scope_with_the_characters_package_names_use(self):
        self.configure(dict(CONFIG, scopes={"list": ["My_pkg.v2-x"], "command": "printf 'other_pkg.js\\n'"}))
        self.assert_accepts("chore(My_pkg.v2-x): tidy up\n", "fix(other_pkg.js,My_pkg.v2-x): mend both\n")

    def test_refuses_a_listed_scope_outside_the_scope_characters_naming_it(self):
        self.configure(dict(CONFIG, scopes={"list": ["app", "my pkg"]}))
        self.assert_refuses("feat(app): add a thing\n", "agent-kit.json: scopes.list: `my pkg` is not a scope")

    def test_refuses_a_scope_the_scope_command_prints_outside_the_scope_characters_naming_it(self):
        self.configure(dict(CONFIG, scopes={"list": ["app"], "command": "printf '@org/pkg\\n'"}))
        self.assert_refuses("feat(app): add a thing\n", "scopes.command `printf '@org/pkg\\n'` printed `@org/pkg` "
                                                         "is not a scope")

    def test_refuses_an_unknown_type(self):
        self.assert_refuses("feature(app): add a thing\n", "type `feature` is not one of")

    def test_refuses_an_unknown_scope(self):
        self.assert_refuses("feat(nowhere): add a thing\n", "scope `nowhere` is not one of: app, docs, tools")

    def test_refuses_a_header_over_72_characters(self):
        header = "feat(app): " + "a" * 62
        self.assert_accepts(header[:-1] + "\n")
        self.assert_refuses(header + "\n", "header is 73 characters; the limit is 72")

    def test_refuses_an_uppercase_summary(self):
        self.assert_refuses("feat(app): Add a thing\n", "summary starts with an uppercase letter")

    def test_refuses_a_period_ended_summary(self):
        self.assert_refuses("feat(app): add a thing.\n", "summary ends with a period")

    def test_refuses_a_non_blank_second_line(self):
        self.assert_refuses("feat(app): add a thing\nbody right away\n", "second line must be blank")

    def test_refuses_a_bang_without_a_breaking_change_footer(self):
        self.assert_refuses("feat(app)!: change the format\n\nWhat changed.\n", "`!` needs a `BREAKING CHANGE:` footer")
        self.assert_accepts("feat(app)!: change the format\n\nWhat changed.\n\nBREAKING CHANGE: rename the field.\n")

    def test_accepts_a_bang_with_a_breaking_change_footer_holding_text_and_no_trailer(self):
        for case, paragraph, _, refusal in FOOTER_CASES:
            with self.subTest(case=case):
                if refusal:
                    self.assert_refuses(bang_message(paragraph), refusal)
                else:
                    self.assert_accepts(bang_message(paragraph))

    def test_refuses_a_footer_that_git_appends_a_trailer_to(self):
        message = bang_message("BREAKING-CHANGE: rename the field")
        appended = subprocess.run(["git", "interpret-trailers", "--trailer", "Task: 4"], input=message, env=ENV,
                                  capture_output=True, text=True, check=True).stdout
        self.assertIn("BREAKING-CHANGE: rename the field\nTask: 4\n", appended)
        self.assert_refuses(appended, HOLDS_TRAILER.format("Task: 4"))

    def test_refuses_a_footer_holding_a_trailer_without_a_bang(self):
        self.assert_refuses("feat(app): add a thing\n\nBREAKING CHANGE: rename the field\nTask: 4\n",
                            HOLDS_TRAILER.format("Task: 4"))

    def test_refuses_a_header_outside_the_format(self):
        self.assert_refuses("add a thing\n", "header must be `type(scope): summary`")

    def test_accepts_git_generated_headers(self):
        self.assert_accepts("Merge branch 'feature/x' into epic/01-data\n", 'Revert "feat(app): add a thing"\n',
                            "fixup! feat(app): add a thing\n", "squash! feat(app): add a thing\n",
                            "amend! feat(app): add a thing\n")

    def test_reads_the_message_above_the_scissors_without_comment_lines(self):
        self.assert_accepts("feat(app): add a thing\n# Please enter the commit message\n\n"
                            "# ------------------------ >8 ------------------------\nDiff Text.\n")

    def test_refuses_a_message_that_is_not_utf_8(self):
        (self.dir / "message").write_bytes(b"feat(app): add a \xff thing\n")
        result = self.checker(str(self.dir / "message"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("commit message: message is not valid UTF-8", result.stderr)

    def test_refuses_a_config_without_a_required_field_naming_it_as_agent_kit_check_does(self):
        without_lfs = {k: v for k, v in CONFIG.items() if k != "lfs"}
        for data, named in ((dict(CONFIG, scopes={"command": "printf 'tools\\n'"}), "scopes.list is required"),
                            (dict(CONFIG, scopes={"list": "app"}), "scopes.list must be a list of non-empty strings"),
                            (without_lfs, "lfs is required")):
            with self.subTest(named=named):
                self.configure(data)
                result = self.checker("--scopes")
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"agent-kit.json: {named}", result.stderr)

    def test_scopes_prints_the_configured_list_plus_the_scope_command_output(self):
        result = self.checker("--scopes")
        self.assertEqual((result.returncode, result.stdout), (0, "app\ndocs\ntools\n"), result.stderr)

    def test_scopes_prints_the_list_alone_without_a_scope_command(self):
        self.configure(dict(CONFIG, scopes={"list": ["app"]}))
        self.assertEqual(self.checker("--scopes").stdout, "app\n")

    def test_refuses_a_scoped_message_when_the_scope_command_fails_naming_it(self):
        self.configure(dict(CONFIG, scopes={"list": ["app"], "command": "echo broken >&2; exit 3"}))
        self.assert_refuses("feat(app): add a thing\n", "scopes.command `echo broken >&2; exit 3` exited 3: broken")

    def test_runs_the_scope_command_at_the_checkout_root(self):
        self.configure(dict(CONFIG, scopes={"list": [], "command": "cat scopes.txt"}))
        (self.dir / "scopes.txt").write_text("rooted\n")
        (self.dir / "sub").mkdir()
        result = subprocess.run([str(CHECKER), "--scopes"], cwd=self.dir / "sub", env=ENV, capture_output=True, text=True)
        self.assertEqual(result.stdout, "rooted\n", result.stderr)

    def test_the_kits_git_section_lists_the_types_the_checker_enforces(self):
        agents = (ROOT / "AGENTS.md").read_text()
        line = next(line for line in agents.splitlines() if line.startswith("- Types:"))
        listed = re.findall(r"`([a-z]+)`", line)
        enforced = re.search(r"is not one of: (.*)", self.check("nope: x\n").stderr).group(1).split(", ")
        self.assertEqual(listed, enforced)


if __name__ == "__main__":
    unittest.main()
