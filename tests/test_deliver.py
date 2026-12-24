"""The deliver skill's `epc` commands and PR template match `epc`."""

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
from epicycle import cli  # noqa: E402

SPAN = re.compile(r"`([^`]*)`")


def epc_command(*words: str) -> cli.Parser | None:
    """The parser of the `epc` command or group of commands `words` name, else None."""
    found = cli.parser()
    for word in words:
        found = (found.children or {}).get(word)
        if found is None:
            return None
    return found


def epc_options(command: cli.Parser) -> set[str]:
    return {option for action in command._actions for option in action.option_strings}


class DeliverTest(unittest.TestCase):
    def test_each_epc_command_and_option_the_skill_names_is_one_epc_accepts(self) -> None:
        raw = "\n".join(p.read_text(encoding="utf-8") for p in sorted(DELIVER.glob("*.md")))
        spans = [s for s in SPAN.findall(raw) if s.startswith("epc ")]
        self.assertTrue(spans)
        outside = [
            s for s in SPAN.findall(raw) if "--" in s and not s.startswith(("epc ", "gh ", "git "))
        ]
        self.assertEqual(outside, [])
        for span in spans:
            words = [w.strip("[]") for w in span.split()[1:]]
            command = []
            for word in words:
                if not re.fullmatch(r"[a-z]+", word):
                    break
                command.append(word)
            with self.subTest(span=span):
                parser = epc_command(*command)
                self.assertIsNotNone(parser)
                assert parser is not None
                for option in (o for w in words for o in w.split("|") if o.startswith("-")):
                    self.assertIn(option, epc_options(parser))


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
