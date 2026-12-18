"""The deliver skill's `epc` commands and PR template match `epc`."""

import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
TEMPLATES = ROOT / "skills" / "deliver" / "templates"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import body  # noqa: E402

SPAN = re.compile(r"`([^`]*)`")


def epc_help(*words):
    """(exit status, output) of `epc <words> --help`."""
    run = subprocess.run([sys.executable, "-B", str(ROOT / "bin" / "epc"), *words, "--help"], cwd=ROOT,
                         capture_output=True, text=True, timeout=60)
    return run.returncode, run.stdout


class DeliverTest(unittest.TestCase):
    def test_each_epc_command_and_option_the_skill_names_is_one_epc_accepts(self):
        raw = DELIVER.read_text(encoding="utf-8")
        spans = [s for s in SPAN.findall(raw) if s.startswith("epc ")]
        self.assertTrue(spans)
        outside = [s for s in SPAN.findall(raw) if "--" in s and not s.startswith(("epc ", "gh ", "git "))]
        self.assertEqual(outside, [])
        for span in spans:
            words = [w.strip("[]") for w in span.split()[1:]]
            command = []
            for word in words:
                if not re.fullmatch(r"[a-z]+", word):
                    break
                command.append(word)
            with self.subTest(span=span):
                status, usage = epc_help(*command)
                self.assertEqual(status, 0)
                self.assertRegex(usage, r"(?m)^%s( |$)" % re.escape(" ".join(("epc", *command))))
                for option in (o for w in words for o in w.split("|") if o.startswith("-")):
                    self.assertRegex(usage, r"(?<![\w-])%s(?![\w-])" % re.escape(option))


class PrTemplateTest(unittest.TestCase):
    def test_the_pr_templates_headings_are_the_sections_epc_pr_body_orders_and_its_needs_attention_line_is_the_one_epc_writes(self):
        text = (TEMPLATES / "pr.md").read_text(encoding="utf-8")
        self.assertEqual(tuple(re.findall(r"(?m)^#+ (.+)$", text)), body.PR_SECTIONS)
        lines = text.splitlines()
        span = body.section(lines, body.NEEDS_ATTENTION)
        self.assertEqual([line for line in lines[span[0] + 1:span[1]] if line], [body.EMPTY_NEEDS])


if __name__ == "__main__":
    unittest.main()
