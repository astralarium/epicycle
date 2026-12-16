"""The kit's model sizes: its skills, agents, blocks and docs name sizes, never a model."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL = re.compile(r"\b(opus|sonnet|haiku|fable|gemini|llama|mistral|codestral|deepseek|qwen)\b"
                   r"|\b(claude|gpt|o[134]|codex)-[\w.]", re.IGNORECASE)
OLD_WORDS = re.compile(r"\b(worker|senior|blocking|advisory|declined|upheld|overruled)\b|`the user's`", re.IGNORECASE)
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
ROLES = ("Plan an epic", "Review a plan", "Implement a task", "Review a task", "Feature review",
         "Review a feature-review fix", "Epic review", "Rule a dispute", "Stuck check")


def kit_texts():
    """Each kit skill, agent, block and doc file."""
    files = [ROOT / "README.md", ROOT / "DEVELOPMENT.md", ROOT / "AGENTS.md"]
    for folder in ("skills", "agents", "blocks", "docs"):
        files += sorted(p for p in (ROOT / folder).rglob("*") if p.is_file())
    return files


def role_table(text):
    """The rows of the table whose header is Role | Agent | Tier, as lists of cells."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells == ["Role", "Agent", "Tier"]:
            rows = []
            for row in lines[i + 2:]:
                if not row.startswith("|"):
                    break
                rows.append([c.strip() for c in row.strip().strip("|").split("|")])
            return rows
    return []


class ModelTiersTest(unittest.TestCase):
    def test_no_kit_skill_agent_block_or_doc_names_a_model(self):
        files = kit_texts()
        self.assertIn(ROOT / "agents" / "implementer.md", files)
        self.assertIn(ROOT / "skills" / "plan" / "SKILL.md", files)
        for path in files:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertIsNone(MODEL.search(path.read_text(encoding="utf-8")))

    def test_no_kit_block_agent_doc_or_skill_besides_deliver_names_a_worker_or_senior_model_a_blocking_or_advisory_finding_or_the_rulings_declined_upheld_overruled_or_the_users(self):
        files = [path for path in kit_texts() if path != DELIVER]
        self.assertIn(ROOT / "blocks" / "conventions.md", files)
        self.assertIn(ROOT / "agents" / "reviewer.md", files)
        for path in files:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertIsNone(OLD_WORDS.search(path.read_text(encoding="utf-8")))

    def test_no_kit_agent_names_a_model(self):
        agents = sorted((ROOT / "agents").glob("*.md"))
        self.assertIn(ROOT / "agents" / "planner.md", agents)
        for path in agents:
            text = path.read_text(encoding="utf-8")
            with self.subTest(agent=path.name):
                front = FRONT_MATTER.match(text)
                self.assertIsNotNone(front)
                self.assertNotRegex(front.group(1), r"(?m)^model\s*:")

    def test_the_skills_role_table_gives_each_role_a_tier(self):
        rows = role_table(DELIVER.read_text(encoding="utf-8"))
        self.assertEqual([r[0] for r in rows], list(ROLES))
        for role, _agent, tier in rows:
            with self.subTest(role=role):
                self.assertIn(tier, ("worker", "senior", "senior and worker"))

    def test_the_role_table_gives_the_feature_review_and_the_epic_review_each_to_a_senior_tier_and_a_worker_tier_reviewer(self):
        rows = {r[0]: r[1:] for r in role_table(DELIVER.read_text(encoding="utf-8"))}
        for role in ("Feature review", "Epic review"):
            with self.subTest(role=role):
                self.assertEqual(rows[role], ["`reviewer`, one of each tier", "senior and worker"])

    def test_the_role_table_gives_planning_to_the_senior_tier_planner(self):
        rows = role_table(DELIVER.read_text(encoding="utf-8"))
        self.assertEqual(rows[0], ["Plan an epic", "`planner`", "senior"])


if __name__ == "__main__":
    unittest.main()
