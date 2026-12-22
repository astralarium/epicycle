# ty: ignore
# ruff: noqa: ANN001, ANN201
"""The kit names sizes, never a model; epc maps each size in the role table to a model."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config  # noqa: E402

MODEL = re.compile(
    r"\b(opus|sonnet|haiku|fable|gemini|llama|mistral|codestral|deepseek|qwen)\b"
    r"|\b(claude|gpt|o[134]|codex)-[\w.]",
    re.IGNORECASE,
)
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"


def kit_texts():
    files = [ROOT / "README.md", ROOT / "DEVELOPMENT.md", ROOT / "AGENTS.md"]
    for folder in ("skills", "agents", "blocks", "docs"):
        files += sorted(p for p in (ROOT / folder).rglob("*") if p.is_file())
    return files


def role_table(text):
    lines = text.splitlines()
    for i, line in enumerate(lines):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells == ["Role", "Agent", "Size", "Effort"]:
            rows = []
            for row in lines[i + 2 :]:
                if not row.startswith("|"):
                    break
                rows.append([c.strip() for c in row.strip().strip("|").split("|")])
            return rows
    return []


class ModelSizesTest(unittest.TestCase):
    def test_no_kit_skill_agent_block_or_doc_names_a_model(self) -> None:
        files = kit_texts()
        self.assertIn(ROOT / "agents" / "implementer.md", files)
        self.assertIn(ROOT / "skills" / "plan" / "SKILL.md", files)
        for path in files:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertIsNone(MODEL.search(path.read_text(encoding="utf-8")))

    def test_no_kit_agent_fixes_its_model_in_its_front_matter(self) -> None:
        agents = sorted((ROOT / "agents").glob("*.md"))
        self.assertIn(ROOT / "agents" / "planner.md", agents)
        for path in agents:
            front = FRONT_MATTER.match(path.read_text(encoding="utf-8"))
            with self.subTest(agent=path.name):
                self.assertIsNotNone(front)
                self.assertNotRegex(front.group(1), r"(?m)^model\s*:")

    def test_each_size_the_deliver_skills_role_table_names_is_one_of_the_sizes_epc_maps_to_models(
        self,
    ) -> None:
        rows = role_table(DELIVER.read_text(encoding="utf-8"))
        named = set()
        for role, _agent, size, _effort in rows:
            head = re.split(r"[;,]|\bfor a\b", size)[0]
            words = set(re.findall(r"\b[a-z]{2}\b", head)) - {"or", "an"}
            with self.subTest(role=role):
                self.assertLessEqual(words, set(config.SIZES))
            named |= words
        self.assertEqual(named, set(config.SIZES))


if __name__ == "__main__":
    unittest.main()
