"""The kit's conventions block installed into fixture consumers shaped like the projects taking it,
and agent-kit check's demands on AGENTS.md and CLAUDE.md.

Each directory under tests/fixtures/conventions holds a consumer's Markdown files with an empty
conventions marker pair; the consumer's settings come from the subset fixture consumer. The kit is
the working tree's bin/, lib/, hooks/, blocks/, agents/ and skills/ committed to a throwaway
repository.
"""

import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from test_agent_kit import AGENT_KIT, ENV, FIXTURES, ROOT, block, git, run, without_blocks

RETIRED = ("subagents", "prose", "comments", "reviews")
PAIR = "<!-- agent-kit:conventions -->\n<!-- agent-kit:conventions -->\n"
SHAPES = FIXTURES / "conventions"
KIT_PATHS = ("bin", "lib", "hooks", "blocks", "agents", "skills")
CONVENTIONS = (ROOT / "blocks" / "conventions.md").read_text()
CONFIG = {"version": "", "commit": "", "skills": [], "agents": [], "gate": {"command": "true"},
          "scopes": {"list": ["docs"]}, "lfs": False}


def setUpModule():
    global TMP, KIT
    TMP = Path(tempfile.mkdtemp(prefix="agent-kit-conventions."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    for name in KIT_PATHS:
        if (ROOT / name).is_dir():
            shutil.copytree(ROOT / name, KIT / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: kit", cwd=KIT)
    git("tag", "-a", "v1", "-m", "Release", cwd=KIT)


def tearDownModule():
    shutil.rmtree(TMP)


class ConventionBlocksTest(unittest.TestCase):
    def consumer(self, shape):
        """A committed consumer of the shape's Markdown files, the agent settings and an unpinned config."""
        path = Path(tempfile.mkdtemp(dir=TMP)) / shape.name
        run("git", "init", "-q", "-b", "main", path, cwd=TMP)
        shutil.copytree(shape, path, dirs_exist_ok=True)
        for settings in (".claude", ".codex"):
            shutil.copytree(FIXTURES / "consumers" / "consumer-subset" / settings, path / settings)
        (path / "agent-kit.json").write_text(json.dumps(CONFIG, indent=2) + "\n")
        git("add", "-A", cwd=path)
        git("commit", "-qm", "chore: start", cwd=path)
        return path

    def agent_kit(self, cwd, *args, ok=True):
        result = run(AGENT_KIT, *args, cwd=cwd, env=ENV, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def installed(self, shape="titled"):
        """A consumer of the shape with the kit installed and core.hooksPath set."""
        path = self.consumer(SHAPES / shape)
        self.agent_kit(path, "install", "--from", KIT, "v1")
        git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
        return path

    def test_each_consumer_shape_takes_the_conventions_block_once_in_agents_md_and_passes_check(self):
        shapes = sorted(p for p in SHAPES.iterdir() if p.is_dir())
        self.assertEqual(len(shapes), 5)
        for shape in shapes:
            with self.subTest(shape=shape.name):
                path = self.consumer(shape)
                names = sorted(p.name for p in shape.glob("*.md"))
                before = {name: (path / name).read_text() for name in names}

                self.agent_kit(path, "install", "--from", KIT, "v1")
                git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
                self.agent_kit(path, "check", "--from", KIT)

                after = {name: (path / name).read_text() for name in names}
                holders = [n for n, text in after.items() for _ in range(text.count("<!-- agent-kit:conventions -->") // 2)]
                self.assertEqual(holders, ["AGENTS.md"])
                self.assertEqual(block(after["AGENTS.md"], "conventions"), CONVENTIONS)
                for name in names:
                    self.assertEqual(without_blocks(after[name]), before[name])

                self.agent_kit(path, "install", "--from", KIT, "v1")
                self.assertEqual({name: (path / name).read_text() for name in names}, after)

    def test_agent_kit_install_adds_the_conventions_block_to_an_agents_md_lacking_it_and_keeps_the_projects_text(self):
        for shape in sorted(p for p in SHAPES.iterdir() if p.is_dir()):
            with self.subTest(shape=shape.name):
                path = self.consumer(shape)
                before = (path / "AGENTS.md").read_text().replace(PAIR + "\n", "")
                (path / "AGENTS.md").write_text(before)
                git("commit", "-qam", "docs: drop the conventions markers", cwd=path)

                result = self.agent_kit(path, "install", "--from", KIT, "v1")
                self.assertIn("added the conventions block to AGENTS.md", result.stdout)
                after = (path / "AGENTS.md").read_text()
                self.assertEqual(block(after, "conventions"), CONVENTIONS)
                self.assertEqual(without_blocks(after).replace(PAIR + "\n", ""), before)
                self.assertNotRegex(without_blocks(after), r"\S\n" + re.escape(PAIR))
                git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
                self.agent_kit(path, "check", "--from", KIT)
                self.agent_kit(path, "install", "--from", KIT, "v1")
                self.assertEqual((path / "AGENTS.md").read_text(), after)

    def test_agent_kit_install_creates_agents_md_holding_the_conventions_block_in_a_consumer_without_one(self):
        path = self.consumer(SHAPES / "titled")
        git("rm", "-q", "AGENTS.md", cwd=path)
        git("commit", "-qm", "docs: drop AGENTS.md", cwd=path)
        result = self.agent_kit(path, "install", "--from", KIT, "v1")
        self.assertIn("created AGENTS.md holding the conventions block", result.stdout)
        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(without_blocks(agents), PAIR)
        self.assertEqual(block(agents, "conventions"), CONVENTIONS)

    def test_agent_kit_check_fails_on_an_agents_md_without_the_conventions_block(self):
        path = self.installed()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(without_blocks(agents).replace(PAIR, ""))
        result = self.agent_kit(path, "check", "--from", KIT, ok=False)
        self.assertIn("agent-kit check: AGENTS.md holds no conventions block; agent-kit install adds it", result.stderr)
        self.assertIn("agent-kit check: 1 failed", result.stderr)
        (path / "AGENTS.md").unlink()
        result = self.agent_kit(path, "check", "--from", KIT, ok=False)
        self.assertIn("AGENTS.md is missing; agent-kit install creates it holding the conventions block", result.stderr)

    def test_agent_kit_check_names_a_retired_block_marker_and_the_conventions_block_replacing_it(self):
        path = self.installed()
        agents = (path / "AGENTS.md").read_text()
        line = len(agents.splitlines()) + 2
        for name in RETIRED:
            with self.subTest(block=name):
                (path / "AGENTS.md").write_text(f"{agents}\n<!-- agent-kit:{name} -->\n<!-- agent-kit:{name} -->\n")
                result = self.agent_kit(path, "check", "--from", KIT, ok=False)
                self.assertIn(f"AGENTS.md:{line}: block {name} is retired; the conventions block replaces it",
                              result.stderr)
                result = self.agent_kit(path, "install", "--from", KIT, "v1", ok=False)
                self.assertIn(f"AGENTS.md: kit v1 has no block {name} (retired; the conventions block replaces it)",
                              result.stderr)

    def test_agent_kit_check_fails_when_claude_md_exists_without_importing_agents_md(self):
        path = self.installed()
        for text, ok in (("## Models\n\nThe worker model for sweeps.\n", False),
                         ("Use `@AGENTS.md` in prose.\n\n```\n@AGENTS.md\n```\n", False),
                         ("## Models\n\nThe worker model for sweeps.\n\n@AGENTS.md\n", True),
                         ("Conventions: @./AGENTS.md\n", True)):
            with self.subTest(text=text):
                (path / "CLAUDE.md").write_text(text)
                result = self.agent_kit(path, "check", "--from", KIT, ok=ok)
                if not ok:
                    self.assertIn("agent-kit check: CLAUDE.md imports no AGENTS.md; add the line @AGENTS.md", result.stderr)
        (path / "CLAUDE.md").unlink()
        (path / "CLAUDE.md").symlink_to("AGENTS.md")
        self.agent_kit(path, "check", "--from", KIT)

    def test_agent_kit_install_puts_the_conventions_block_before_a_code_fence_left_open_to_the_end_of_agents_md(self):
        path = self.consumer(SHAPES / "titled")
        (path / "AGENTS.md").write_text("# Project\n\nIntro.\n\n```\ncode\n")
        git("commit", "-qam", "docs: an open fence", cwd=path)
        self.agent_kit(path, "install", "--from", KIT, "v1")
        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(without_blocks(agents), "# Project\n\nIntro.\n\n" + PAIR + "\n```\ncode\n")
        self.assertEqual(block(agents, "conventions"), CONVENTIONS)
        git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
        result = self.agent_kit(path, "check", "--from", KIT, ok=False)
        self.assertEqual(result.stderr, "agent-kit check: AGENTS.md has no ## Workflow section\n"
                                        "agent-kit check: 1 failed\n")
        self.agent_kit(path, "install", "--from", KIT, "v1")
        self.assertEqual((path / "AGENTS.md").read_text(), agents)

    def test_agent_kit_check_names_a_conventions_block_outside_agents_md(self):
        path = self.installed("models-in-claude-md")
        claude = (path / "CLAUDE.md").read_text()
        (path / "CLAUDE.md").write_text(f"{claude}\n<!-- agent-kit:conventions -->\n{CONVENTIONS}<!-- agent-kit:conventions -->\n")
        line = len(claude.splitlines()) + 2
        result = self.agent_kit(path, "check", "--from", KIT, ok=False)
        self.assertIn(f"CLAUDE.md:{line}: block conventions belongs in AGENTS.md alone, which every agent loads",
                      result.stderr)
        self.assertIn("agent-kit check: 1 failed", result.stderr)

        (path / "CLAUDE.md").write_text((path / "AGENTS.md").read_text())
        (path / "AGENTS.md").unlink()
        (path / "AGENTS.md").symlink_to("CLAUDE.md")
        self.agent_kit(path, "install", "--from", KIT, "v1")
        self.assertEqual((path / "CLAUDE.md").read_text().count("<!-- agent-kit:conventions -->"), 2)
        self.agent_kit(path, "check", "--from", KIT)


if __name__ == "__main__":
    unittest.main()
