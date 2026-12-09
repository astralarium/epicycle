"""The essentials for use: the README's sections, the bin/epc header as each command's -h, and
refusals of one line."""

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
HEADER_LENGTH = 118
SECTIONS = ["Install", "Usage", "Commands"]
COMMANDS = ("init", "clone", "convert", "repo add", "sync", "install", "update", "doctor", "host setup", "worktree add",
            "worktree squash", "worktree merge", "worktree remove", "worktree list", "watch", "pr view", "issue view",
            "pr needs", "issue needs", "pr ready", "epic refresh", "hook", "guard")
SPAN = re.compile(r"`([^`]*)`")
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


def config_fields():
    """Each field of a checkout's and a workspace's config, alone and as a dotted path."""
    fields = {*config.PIN, *config.WORKSPACE_FIELDS, *config.REPO_FIELDS}
    for group, keys in config.GROUPS.items():
        fields |= {group, *keys, *(f"{group}.{key}" for key in keys)}
    return fields


class EssentialsTest(KitTest):
    def test_the_bin_epc_header_stays_at_or_below_its_length(self):
        self.assertLessEqual(len(header().strip().splitlines()), HEADER_LENGTH)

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

    def test_each_epc_command_hook_and_guard_included_prints_its_paragraph_of_the_header_for_h_and_exits_zero(self):
        paragraphs = header().strip().split("\n\n")
        for command in COMMANDS:
            usage = f"epc {command}"
            paragraph, = [p for p in paragraphs if any(line == usage or line.startswith(usage + " ")
                                                       for line in p.splitlines())]
            for option in ("-h", "--help"):
                with self.subTest(command=command, option=option):
                    result = subprocess.run([sys.executable, "-B", str(EPC), *command.split(), option], cwd=self.dir,
                                            env=self.env, capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, paragraph + "\n")

    def test_the_readme_holds_install_usage_and_commands(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?m)^## (.+)$", readme), SECTIONS)
        for text in ("pipx install epicycle", "Use `epc setup` to set up this repo", "epc <command> -h"):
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
