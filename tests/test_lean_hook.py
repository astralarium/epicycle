"""Marked-block verification by `python3 -m epicycle.check`, and the conventions block's commit
rules.

The verification runs on a throwaway checkout, a `.git` folder alone, whose `AGENTS.md` and verify
skill hold the kit's blocks, edited.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONVENTIONS = ROOT / "blocks" / "conventions.md"
VERIFY_SKILL = ".claude/skills/verify/SKILL.md"

ENV = {k: v for k, v in os.environ.items()
       if not k.startswith(("GIT_", "EPICYCLE_", "KIT_")) and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")}


def marked(name, text):
    marker = f"<!-- epicycle:{name} -->\n"
    return f"{marker}{text}{marker}"


def flat(text):
    return " ".join(text.split())


def git_section():
    """The conventions block's Git section, flattened."""
    text = CONVENTIONS.read_text(encoding="utf-8")
    rest = text[text.index("\n## Git\n"):]
    return flat(rest[:rest.index("\n## ", 1)])


class VerificationTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-lean-hook.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)

    def test_python3_m_epicycle_check_names_each_marked_block_that_differs_from_the_kits(self):
        work = self.dir / "work"
        (work / ".git").mkdir(parents=True)
        conventions = CONVENTIONS.read_text(encoding="utf-8")
        verify = (ROOT / "blocks" / "verify.md").read_text(encoding="utf-8")
        self.assertIn("fewest words", conventions)
        self.assertIn("golden file", verify)
        (work / "AGENTS.md").write_text(
            "# Project\n\n" + marked("conventions", conventions.replace("fewest words", "fewest possible words")))
        skill = work / VERIFY_SKILL
        skill.parent.mkdir(parents=True)
        skill.write_text("# Verify\n\n" + marked("verify", verify.replace("golden file", "golden output file")))
        result = subprocess.run([sys.executable, "-B", "-m", "epicycle.check", str(work)], cwd=ROOT / "lib", env=ENV,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        at = f"the kit's blocks/ at {ROOT}"
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 2, result.stderr)
        self.assertTrue(lines[0].startswith(
            f'verification: AGENTS.md:3: block conventions differs from {at} at word '), lines[0])
        self.assertTrue(lines[0].endswith(': "words." in the kit, "possible" here'), lines[0])
        self.assertTrue(lines[1].startswith(
            f'verification: {VERIFY_SKILL}:3: block verify differs from {at} at word '), lines[1])
        self.assertTrue(lines[1].endswith(': "file" in the kit, "output" here'), lines[1])


class ConventionsTest(unittest.TestCase):
    def test_the_conventions_block_has_pre_commit_run_check_commit_in_the_machines_check_turn_one_check_at_a_time_per_user_and_machine(self):
        self.assertIn("- `pre-commit` runs `check.commit` of `epicycle.json` in the machine's check turn, one check "
                      "at a time per user and machine;", git_section())

    def test_the_conventions_block_has_epc_sync_epc_doctor_and_epc_pr_ready_verify_the_marked_blocks(self):
        self.assertIn("`epc sync`, `epc doctor` and `epc pr ready` verify the marked blocks against the kit's;",
                      git_section())

    def test_the_conventions_block_has_a_commit_a_landing_epc_worktree_check_and_epc_check_wait_their_turn_and_one_whose_wait_can_outlast_the_commands_timeout_run_in_the_background(self):
        self.assertIn("A commit, a landing, `epc worktree check` and `epc check` take the machine's check turn where "
                      "their checkout names a check, printing a waiting line while another check holds it;",
                      git_section())
        self.assertIn("and one whose wait can outlast the command's timeout in the background, waited on through its "
                      "completion notice.", git_section())

    def test_the_conventions_block_runs_check_commit_or_check_merge_alone_through_epc_check(self):
        self.assertIn("run `check.commit` or `check.merge` alone through `epc check` or `epc check --merge`,",
                      git_section())

    def test_the_conventions_block_has_agents_stage_by_path_commit_with_a_plain_git_commit_and_run_nothing_in_that_worktree_until_the_commit_returns(self):
        self.assertIn("Stage by path, commit with a plain `git commit`, and run nothing in that worktree until the "
                      "commit returns.", git_section())


if __name__ == "__main__":
    unittest.main()
