"""The kit's skills, agents and blocks against the removed ## Workflow section of AGENTS.md."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KIT_TEXT = ("agents", "skills", "blocks", "docs/skills")
# A citation (Workflow: Key), or the section itself.
WORKFLOW = re.compile(r"\(\s*Workflow\s*:|## Workflow\b")


class NoWorkflowTest(unittest.TestCase):
    def test_no_kit_skill_agent_or_block_cites_a_workflow_key(self):
        paths = sorted(p for d in KIT_TEXT for p in (ROOT / d).rglob("*.md"))
        self.assertTrue(any(p.parent.name == "agents" for p in paths))
        for path in paths:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertIsNone(WORKFLOW.search(path.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
