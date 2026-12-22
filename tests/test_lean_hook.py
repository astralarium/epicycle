# ty: ignore
# ruff: noqa: ANN001, ANN201
"""Marked-block verification by `python3 -m epicycle.check`."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONVENTIONS = ROOT / "blocks" / "conventions.md"
VERIFY_SKILL = ".claude/skills/verify/SKILL.md"

ENV = {
    k: v
    for k, v in os.environ.items()
    if not k.startswith(("GIT_", "EPICYCLE_", "KIT_"))
    and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")
}


def reword(text, index):
    """The file content with its word at index changed, and that word."""
    words = list(re.finditer(r"\S+", text))
    word = words[index]
    return text[: word.start()] + "changed" + text[word.end() :], word.group()


def marked(name, text) -> str:
    marker = f"<!-- epicycle:{name} -->\n"
    return f"{marker}{text}{marker}"


class VerificationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-lean-hook.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)

    def test_python3_m_epicycle_check_names_each_marked_block_that_differs_from_the_kits(
        self,
    ) -> None:
        work = self.dir / "work"
        (work / ".git").mkdir(parents=True)
        conventions = CONVENTIONS.read_text(encoding="utf-8")
        verify = (ROOT / "blocks" / "verify.md").read_text(encoding="utf-8")
        conventions_here, kit_word = reword(conventions, 40)
        verify_here, verify_word = reword(verify, 20)
        (work / "AGENTS.md").write_text("# Project\n\n" + marked("conventions", conventions_here))
        skill = work / VERIFY_SKILL
        skill.parent.mkdir(parents=True)
        skill.write_text("# Verify\n\n" + marked("verify", verify_here))
        result = subprocess.run(
            [sys.executable, "-B", "-m", "epicycle.check", str(work)],
            cwd=ROOT / "lib",
            env=ENV,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        at = f"the kit's blocks/ at {ROOT}"
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 2, result.stderr)
        self.assertTrue(
            lines[0].startswith(
                f"verification: AGENTS.md:3: block conventions differs from {at} at word "
            ),
            lines[0],
        )
        self.assertTrue(lines[0].endswith(f': "{kit_word}" in the kit, "changed" here'), lines[0])
        self.assertTrue(
            lines[1].startswith(
                f"verification: {VERIFY_SKILL}:3: block verify differs from {at} at word "
            ),
            lines[1],
        )
        self.assertTrue(
            lines[1].endswith(f': "{verify_word}" in the kit, "changed" here'), lines[1]
        )


if __name__ == "__main__":
    unittest.main()
