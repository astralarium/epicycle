"""`harness.codex_agent` turns each kit agent file into a Codex agent."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

try:
    import tomllib  # ty: ignore[import-not-found]
except ImportError:
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import harness  # noqa: E402

FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)


def body(path: Path) -> str:
    return FRONT_MATTER.sub("", path.read_text(encoding="utf-8"))


class AgentsTest(unittest.TestCase):
    def test_the_codex_converter_turns_each_kit_agent_into_a_codex_agent(self) -> None:
        agents = sorted((ROOT / "agents").glob("*.md"))
        self.assertTrue(agents)
        for path in agents:
            with self.subTest(agent=path.name):
                text = harness.codex_agent(
                    f"agents/{path.name}", path.read_text(), f"agents/{path.name}"
                )
                if tomllib is None:
                    self.assertIn("developer_instructions = ", text)
                    continue
                agent = tomllib.loads(text)
                self.assertEqual(agent["name"], path.stem)
                self.assertEqual(agent["developer_instructions"], body(path).strip("\n") + "\n")


if __name__ == "__main__":
    unittest.main()
