"""The deliver skill against the kit's git rules."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
IMPLEMENTER = ROOT / "agents" / "implementer.md"
CLAUSE = re.compile(r"[.,;] ")


def flat(path):
    """The file's text with each whitespace run as one space."""
    return " ".join(path.read_text(encoding="utf-8").split())


class DeliverTest(unittest.TestCase):
    def test_the_skill_the_implementer_and_agents_md_keep_task_branches_local(self):
        for path in (DELIVER, IMPLEMENTER, ROOT / "AGENTS.md"):
            with self.subTest(path=path.name):
                self.assertRegex(flat(path), r"task branch(es)? stays? local")
        for path in (DELIVER, IMPLEMENTER):
            pushes = [c for c in CLAUSE.split(flat(path)) if "git push" in c]
            with self.subTest(path=path.name):
                self.assertTrue(pushes)
                for clause in pushes:
                    self.assertRegex(clause, r"\ba change\b")

    def test_the_skill_aborts_a_merge_the_check_fails_leaving_the_epic_branch_unchanged(self):
        text = flat(DELIVER)
        self.assertIn("then the task's check on the result.", text)
        self.assertIn("A conflict or a red check: `git merge --abort`, leaving the epic branch unchanged", text)

    def test_the_skill_points_private_notes_at_ws_plans(self):
        self.assertIn("no public item names a private repo. Private notes go in `<ws>/.plans/`, untracked.", flat(DELIVER))

    def test_the_skills_design_doc_defaults_to_plans_nn_slug_md(self):
        self.assertIn("(the plan doc the user names, else `plans/<nn>-<slug>.md`)", flat(DELIVER))


if __name__ == "__main__":
    unittest.main()
