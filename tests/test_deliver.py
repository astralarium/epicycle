"""The deliver skill's PR template matches `epc`."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DELIVER = ROOT / "skills" / "deliver"
TEMPLATES = DELIVER / "templates"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import body  # noqa: E402


class PrTemplateTest(unittest.TestCase):
    def test_the_pr_templates_headings_are_the_sections_epc_pr_body_orders_and_its_needs_attention_line_is_the_one_epc_writes(
        self,
    ) -> None:
        text = (TEMPLATES / "pr.md.tmpl").read_text(encoding="utf-8")
        self.assertEqual(tuple(re.findall(r"(?m)^#+ (.+)$", text)), body.PR_SECTIONS)
        lines = text.splitlines()
        span = body.section(lines, body.NEEDS_ATTENTION)
        assert span is not None
        self.assertEqual(
            [line for line in lines[span[0] + 1 : span[1]] if line], [body.EMPTY_NEEDS]
        )


if __name__ == "__main__":
    unittest.main()
