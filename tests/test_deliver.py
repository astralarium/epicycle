"""The deliver skill's defaults against the README's Workflow keys table."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
CITATION = re.compile(r"\(Workflow:\s*([^)]*)\)")
ABSENT = "absent"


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


if __name__ == "__main__":
    unittest.main()
