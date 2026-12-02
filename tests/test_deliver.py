"""The deliver skill against the README's Workflow keys table and the kit's git rules."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
IMPLEMENTER = ROOT / "agents" / "implementer.md"
CITATION = re.compile(r"\(Workflow:\s*([^)]*)\)")
CLAUSE = re.compile(r"[.,;] ")
ABSENT = "absent"


def flat(path):
    """The file's text with each whitespace run as one space."""
    return " ".join(path.read_text(encoding="utf-8").split())


def table(lines, header):
    """{first cell: last cell} of the Markdown table whose header row starts with header."""
    rows, inside = {}, False
    for line in lines:
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.startswith("|") else None
        if cells and cells[0] == header:
            inside = True
        elif inside and not cells:
            break
        elif inside and not set(cells[0]) <= set("-: "):
            rows[cells[0]] = cells[-1]
    return rows


def readme_defaults():
    lines = (ROOT / "README.md").read_text(encoding="utf-8").split("## Workflow keys", 1)[1].splitlines()
    return table(lines, "Key")


class DeliverTest(unittest.TestCase):
    def test_deliver_gives_each_cited_key_with_a_default_the_readme_default(self):
        text = DELIVER.read_text(encoding="utf-8")
        cited = {" ".join(m.group(1).split()) for m in CITATION.finditer(text)}
        readme, listed = readme_defaults(), table(text.splitlines(), "Key")
        self.assertEqual(set(listed), {key for key in cited if readme[key] != ABSENT})
        for key, default in listed.items():
            with self.subTest(key=key):
                self.assertEqual(default, readme[key])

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

    def test_the_skill_aborts_a_merge_the_gate_fails_leaving_the_epic_branch_unchanged(self):
        self.assertIn("`git merge --abort`, leaving the epic branch unchanged", flat(DELIVER))


if __name__ == "__main__":
    unittest.main()
