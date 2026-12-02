"""The deliver skill's defaults against the README's Workflow keys table, and the verify contract
block against its fixture copy (tests/fixtures/verify/contract.md)."""

import re
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
CITATION = re.compile(r"\(Workflow:\s*([^)]*)\)")
ABSENT = "absent"


def agent_kit():
    """bin/agent-kit as a module, for its Markdown word comparison."""
    loader = SourceFileLoader("agent_kit_command", str(ROOT / "bin" / "agent-kit"))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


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


class VerifyContractTest(unittest.TestCase):
    def test_the_verify_block_has_the_words_of_the_contract(self):
        words = agent_kit().words
        block = (ROOT / "blocks" / "verify.md").read_text(encoding="utf-8")
        contract = (ROOT / "tests" / "fixtures" / "verify" / "contract.md").read_text(encoding="utf-8")
        self.assertEqual(words(block), words(contract))


if __name__ == "__main__":
    unittest.main()
