"""The plan skill names `epc` commands and options that epc accepts."""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLAN = ROOT / "skills" / "plan" / "SKILL.md"
sys.path.insert(0, str(ROOT / "tests"))
from test_deliver import SPAN  # noqa: E402
from test_deliver import epc_help  # noqa: E402


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.raw = PLAN.read_text(encoding="utf-8")

    def test_each_epc_command_and_option_the_plan_skill_names_is_one_epc_accepts(self):
        spans = [s for s in SPAN.findall(self.raw) if s.startswith("epc ")]
        self.assertTrue(spans)
        for span in spans:
            words = span.split()[1:]
            command = [w for w in words[:2] if re.fullmatch(r"[a-z]+", w)]
            with self.subTest(span=span):
                status, usage = epc_help(*command)
                self.assertEqual(status, 0)
                self.assertRegex(usage, r"(?m)^%s( |$)" % re.escape(" ".join(("epc", *command))))
                for option in (o for w in words for o in w.strip("[]()").split("|") if o.startswith("--")):
                    self.assertRegex(usage, r"(?<![\w-])%s(?![\w-])" % re.escape(option))


if __name__ == "__main__":
    unittest.main()
