# ty: ignore
# ruff: noqa: ANN001, ANN201
"""The sizes of the deliver skill's role table are the sizes epc maps to models."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config  # noqa: E402

DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"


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
