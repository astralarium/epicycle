"""(Workflow: Key) citations in the kit's agents, skills and blocks against the keys
bin/agent-kit knows and the README's Workflow keys table."""

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CITED_IN = ("agents", "skills", "blocks")
CITATION = re.compile(r"\(Workflow:\s*([^)]*)\)")


def known_keys():
    """WORKFLOW_KEYS of bin/agent-kit, read without running it."""
    tree = ast.parse((ROOT / "bin" / "agent-kit").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "WORKFLOW_KEYS" for t in node.targets):
            return set(ast.literal_eval(node.value))
    raise AssertionError("bin/agent-kit defines no WORKFLOW_KEYS")


def readme_keys():
    """First-column cells of the table under README.md's ## Workflow keys."""
    keys, section = set(), False
    for line in (ROOT / "README.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            section = line.strip() == "## Workflow keys"
        elif section and line.startswith("|"):
            cell = line.strip("|").split("|")[0].strip()
            if cell and cell != "Key" and not set(cell) <= set("-: "):
                keys.add(cell)
    return keys


def citations():
    """(path, cited key) for each citation in the cited-in directories."""
    for directory in CITED_IN:
        for path in sorted((ROOT / directory).rglob("*.md")):
            for match in CITATION.finditer(path.read_text(encoding="utf-8")):
                yield path.relative_to(ROOT).as_posix(), " ".join(match.group(1).split()).strip("*_ ")


class WorkflowCitationTest(unittest.TestCase):
    def test_the_agents_cite_workflow_keys(self):
        self.assertTrue(any(path.startswith("agents/") for path, _ in citations()))

    def test_each_citation_names_a_key_agent_kit_knows_and_the_readme_lists(self):
        known, listed = known_keys(), readme_keys()
        for path, key in citations():
            with self.subTest(path=path, key=key):
                self.assertIn(key, known)
                self.assertIn(key, listed)

    def test_the_readme_table_lists_exactly_the_keys_agent_kit_knows(self):
        self.assertEqual(readme_keys(), known_keys())


if __name__ == "__main__":
    unittest.main()
