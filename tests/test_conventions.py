"""The kit's conventions block installed into fixture consumers shaped like the projects taking it,
and epicycle check's demands on AGENTS.md and CLAUDE.md.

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

from test_epicycle import EPICYCLE, ENV, FIXTURES, ROOT, block, git, run, without_blocks

RETIRED = ("subagents", "prose", "comments", "reviews")
PAIR = "<!-- epicycle:conventions -->\n<!-- epicycle:conventions -->\n"
SHAPES = FIXTURES / "conventions"
KIT_PATHS = ("bin", "lib", "hooks", "blocks", "agents", "skills")
CONVENTIONS = (ROOT / "blocks" / "conventions.md").read_text()
CONFIG = {"version": "", "commit": "", "skills": [], "agents": [], "gate": {"command": "true"},
          "scopes": {"list": ["docs"]}, "lfs": False}


def setUpModule():
    global TMP, KIT
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-conventions."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    for name in KIT_PATHS:
        if (ROOT / name).is_dir():
            shutil.copytree(ROOT / name, KIT / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: kit", cwd=KIT)
    git("tag", "-a", "v0.1.0", "-m", "Release", cwd=KIT)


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
        (path / "epicycle.json").write_text(json.dumps(CONFIG, indent=2) + "\n")
        git("add", "-A", cwd=path)
        git("commit", "-qm", "chore: start", cwd=path)
        return path

    def epicycle(self, cwd, *args, ok=True):
        result = run(EPICYCLE, *args, cwd=cwd, env=ENV, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def installed(self, shape="titled"):
        """A consumer of the shape with the kit installed and core.hooksPath set."""
        path = self.consumer(SHAPES / shape)
        self.epicycle(path, "install", "--from", KIT, "v0.1.0")
        git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
        return path

    def test_each_consumer_shape_takes_the_conventions_block_once_in_agents_md_and_passes_check(self):
        shapes = sorted(p for p in SHAPES.iterdir() if p.is_dir())
        self.assertEqual(len(shapes), 5)
        for shape in shapes:
            with self.subTest(shape=shape.name):
                path = self.consumer(shape)
                names = sorted(p.name for p in shape.glob("*.md"))
                before = {name: (path / name).read_text() for name in names}

                self.epicycle(path, "install", "--from", KIT, "v0.1.0")
                git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
                self.epicycle(path, "check", "--from", KIT)

                after = {name: (path / name).read_text() for name in names}
                holders = [n for n, text in after.items() for _ in range(text.count("<!-- epicycle:conventions -->") // 2)]
                self.assertEqual(holders, ["AGENTS.md"])
                self.assertEqual(block(after["AGENTS.md"], "conventions"), CONVENTIONS)
                for name in names:
                    self.assertEqual(without_blocks(after[name]), before[name])

                self.epicycle(path, "install", "--from", KIT, "v0.1.0")
                self.assertEqual({name: (path / name).read_text() for name in names}, after)

    def test_epicycle_install_adds_the_conventions_block_to_an_agents_md_lacking_it_and_keeps_the_projects_text(self):
        for shape in sorted(p for p in SHAPES.iterdir() if p.is_dir()):
            with self.subTest(shape=shape.name):
                path = self.consumer(shape)
                before = (path / "AGENTS.md").read_text().replace(PAIR + "\n", "")
                (path / "AGENTS.md").write_text(before)
                git("commit", "-qam", "docs: drop the conventions markers", cwd=path)

                result = self.epicycle(path, "install", "--from", KIT, "v0.1.0")
                self.assertIn("added the conventions block to AGENTS.md", result.stdout)
                after = (path / "AGENTS.md").read_text()
                self.assertEqual(block(after, "conventions"), CONVENTIONS)
                self.assertEqual(without_blocks(after).replace(PAIR + "\n", ""), before)
                self.assertNotRegex(without_blocks(after), r"\S\n" + re.escape(PAIR))
                git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
                self.epicycle(path, "check", "--from", KIT)
                self.epicycle(path, "install", "--from", KIT, "v0.1.0")
                self.assertEqual((path / "AGENTS.md").read_text(), after)

    def test_epicycle_install_creates_agents_md_holding_the_conventions_block_in_a_consumer_without_one(self):
        path = self.consumer(SHAPES / "titled")
        git("rm", "-q", "AGENTS.md", cwd=path)
        git("commit", "-qm", "docs: drop AGENTS.md", cwd=path)
        result = self.epicycle(path, "install", "--from", KIT, "v0.1.0")
        self.assertIn("created AGENTS.md holding the conventions block", result.stdout)
        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(without_blocks(agents), PAIR)
        self.assertEqual(block(agents, "conventions"), CONVENTIONS)

    def test_epicycle_check_fails_on_an_agents_md_without_the_conventions_block(self):
        path = self.installed()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(without_blocks(agents).replace(PAIR, ""))
        result = self.epicycle(path, "check", "--from", KIT, ok=False)
        self.assertIn("epicycle check: AGENTS.md holds no conventions block; epicycle install adds it", result.stderr)
        self.assertIn("epicycle check: 1 failed", result.stderr)
        (path / "AGENTS.md").unlink()
        result = self.epicycle(path, "check", "--from", KIT, ok=False)
        self.assertIn("AGENTS.md is missing; epicycle install creates it holding the conventions block", result.stderr)

    def test_epicycle_check_names_a_retired_block_marker_and_the_conventions_block_replacing_it(self):
        path = self.installed()
        agents = (path / "AGENTS.md").read_text()
        line = len(agents.splitlines()) + 2
        for name in RETIRED:
            with self.subTest(block=name):
                (path / "AGENTS.md").write_text(f"{agents}\n<!-- epicycle:{name} -->\n<!-- epicycle:{name} -->\n")
                result = self.epicycle(path, "check", "--from", KIT, ok=False)
                self.assertIn(f"AGENTS.md:{line}: block {name} is retired; the conventions block replaces it",
                              result.stderr)
                result = self.epicycle(path, "install", "--from", KIT, "v0.1.0", ok=False)
                self.assertIn(f"AGENTS.md: kit v0.1.0 has no block {name} (retired; the conventions block replaces it)",
                              result.stderr)

    def test_epicycle_check_fails_when_claude_md_exists_without_importing_agents_md(self):
        path = self.installed()
        for text, ok in (("## Models\n\nThe worker model for sweeps.\n", False),
                         ("Use `@AGENTS.md` in prose.\n\n```\n@AGENTS.md\n```\n", False),
                         ("## Models\n\nThe worker model for sweeps.\n\n@AGENTS.md\n", True),
                         ("Conventions: @./AGENTS.md\n", True)):
            with self.subTest(text=text):
                (path / "CLAUDE.md").write_text(text)
                result = self.epicycle(path, "check", "--from", KIT, ok=ok)
                if not ok:
                    self.assertIn("epicycle check: CLAUDE.md imports no AGENTS.md; add the line @AGENTS.md", result.stderr)
        (path / "CLAUDE.md").unlink()
        (path / "CLAUDE.md").symlink_to("AGENTS.md")
        self.epicycle(path, "check", "--from", KIT)

    def test_epicycle_install_puts_the_conventions_block_before_a_code_fence_left_open_to_the_end_of_agents_md(self):
        path = self.consumer(SHAPES / "titled")
        (path / "AGENTS.md").write_text("# Project\n\nIntro.\n\n```\ncode\n")
        git("commit", "-qam", "docs: an open fence", cwd=path)
        self.epicycle(path, "install", "--from", KIT, "v0.1.0")
        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(without_blocks(agents), "# Project\n\nIntro.\n\n" + PAIR + "\n```\ncode\n")
        self.assertEqual(block(agents, "conventions"), CONVENTIONS)
        git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
        result = self.epicycle(path, "check", "--from", KIT, ok=False)
        self.assertEqual(result.stderr, "epicycle check: AGENTS.md has no ## Workflow section\n"
                                        "epicycle check: 1 failed\n")
        self.epicycle(path, "install", "--from", KIT, "v0.1.0")
        self.assertEqual((path / "AGENTS.md").read_text(), agents)

    def test_epicycle_check_names_a_conventions_block_outside_agents_md(self):
        path = self.installed("models-in-claude-md")
        claude = (path / "CLAUDE.md").read_text()
        (path / "CLAUDE.md").write_text(f"{claude}\n<!-- epicycle:conventions -->\n{CONVENTIONS}<!-- epicycle:conventions -->\n")
        line = len(claude.splitlines()) + 2
        result = self.epicycle(path, "check", "--from", KIT, ok=False)
        self.assertIn(f"CLAUDE.md:{line}: block conventions belongs in AGENTS.md alone, which every agent loads",
                      result.stderr)
        self.assertIn("epicycle check: 1 failed", result.stderr)

        (path / "CLAUDE.md").write_text((path / "AGENTS.md").read_text())
        (path / "AGENTS.md").unlink()
        (path / "AGENTS.md").symlink_to("CLAUDE.md")
        self.epicycle(path, "install", "--from", KIT, "v0.1.0")
        self.assertEqual((path / "CLAUDE.md").read_text().count("<!-- epicycle:conventions -->"), 2)
        self.epicycle(path, "check", "--from", KIT)

    def test_epicycle_install_through_an_agents_md_linked_to_claude_md_fills_claude_mds_other_blocks_and_adds_the_conventions_block_in_one_run(self):
        path = self.consumer(SHAPES / "titled")
        claude = (path / "AGENTS.md").read_text().replace(PAIR + "\n", "")
        (path / "CLAUDE.md").write_text(f"{claude}\n<!-- epicycle:verify -->\nstale text\n<!-- epicycle:verify -->\n")
        (path / "AGENTS.md").unlink()
        (path / "AGENTS.md").symlink_to("CLAUDE.md")
        git("add", "-A", cwd=path)
        git("commit", "-qm", "docs: link AGENTS.md to CLAUDE.md", cwd=path)

        result = self.epicycle(path, "install", "--from", KIT, "v0.1.0")
        self.assertIn("added the conventions block to AGENTS.md", result.stdout)
        self.assertTrue((path / "AGENTS.md").is_symlink())
        after = (path / "CLAUDE.md").read_text()
        self.assertEqual(block(after, "verify"), (ROOT / "blocks" / "verify.md").read_text())
        self.assertEqual(block(after, "conventions"), CONVENTIONS)
        git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
        self.epicycle(path, "check", "--from", KIT)

    def test_epicycle_update_refused_for_a_retired_block_prints_the_release_notes_since_the_pin(self):
        kit = Path(tempfile.mkdtemp(dir=TMP)) / "kit"
        run("git", "clone", "-q", KIT, kit, cwd=TMP)
        git("commit", "-q", "--allow-empty", "-m", "feat(blocks)!: retire the prose block", cwd=kit)
        notes = "BREAKING CHANGE:\nreplace the prose block's markers with the conventions block's"
        git("tag", "-a", "v0.2.0", "-m", notes, cwd=kit)
        path = self.consumer(SHAPES / "titled")
        self.epicycle(path, "install", "--from", kit, "v0.1.0")
        with open(path / "AGENTS.md", "a") as f:
            f.write("\n<!-- epicycle:prose -->\n<!-- epicycle:prose -->\n")
        git("add", "-A", cwd=path)
        git("commit", "-qm", "chore: take epicycle", cwd=path)

        result = self.epicycle(path, "update", "--from", kit, ok=False)
        self.assertIn("AGENTS.md: kit v0.2.0 has no block prose (retired; the conventions block replaces it)", result.stderr)
        self.assertEqual(result.stdout, "epicycle: release notes since v0.1.0; make the edits they name:\nv0.2.0:\n"
                                        "  BREAKING CHANGE:\n  replace the prose block's markers with the conventions block's\n")
        self.assertEqual(json.loads((path / "epicycle.json").read_text())["version"], "v0.1.0")


if __name__ == "__main__":
    unittest.main()
