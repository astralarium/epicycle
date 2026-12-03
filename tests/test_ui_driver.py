"""The kit's UI-driver blocks installed into fixture consumers shaped like a simulator and a browser
project: a workflow skill and a Markdown driver agent each, and the browser one's Codex `.toml`
driver holding the block inside its developer_instructions.

Each directory under tests/fixtures/ui-driver holds a consumer's files with empty block markers;
the consumer's settings come from the subset fixture consumer. The kit is the working tree's bin/,
lib/, hooks/ and blocks/ committed to a throwaway repository.
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from test_epicycle import EPICYCLE, ENV, FIXTURES, ROOT, block, git, run, without_blocks

try:
    import tomllib
except ImportError:  # Python before 3.11
    tomllib = None

SHAPES = FIXTURES / "ui-driver"
KIT_PATHS = ("bin", "lib", "hooks", "blocks")
CONFIG = {"version": "", "commit": "", "skills": [], "agents": [], "gate": {"command": "true"},
          "scopes": {"list": ["docs"]}, "lfs": False}
# Path within a shape -> the block it holds.
HOLDERS = {
    "simulator": {"docs/skills/simulator-workflow/SKILL.md": "ui-workflow",
                  "docs/agents/simulator-driver.md": "ui-driver"},
    "browser": {"docs/skills/browser-workflow/SKILL.md": "ui-workflow",
                "docs/agents/browser-driver.md": "ui-driver",
                "docs/agents/browser-driver.toml": "ui-driver"},
}


def setUpModule():
    global TMP, KIT
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-ui-driver."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    for name in KIT_PATHS:
        shutil.copytree(ROOT / name, KIT / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: kit", cwd=KIT)
    git("tag", "-a", "v0.1.0", "-m", "Release", cwd=KIT)


def tearDownModule():
    shutil.rmtree(TMP)


def kit_block(name):
    return (ROOT / "blocks" / f"{name}.md").read_text(encoding="utf-8")


class UiDriverBlocksTest(unittest.TestCase):
    def consumer(self, shape):
        """A committed consumer of the shape's files, the agent settings and an unpinned config."""
        path = Path(tempfile.mkdtemp(dir=TMP)) / shape.name
        run("git", "init", "-q", "-b", "main", path, cwd=TMP)
        shutil.copytree(shape, path, dirs_exist_ok=True)
        for settings in (".claude", ".codex"):
            shutil.copytree(FIXTURES / "consumers" / "consumer-subset" / settings, path / settings)
        (path / "epicycle.json").write_text(json.dumps(CONFIG, indent=2) + "\n")
        git("add", "-A", cwd=path)
        git("commit", "-qm", "chore: start", cwd=path)
        return path

    def epicycle(self, cwd, *args):
        result = run(EPICYCLE, *args, cwd=cwd, env=ENV, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_each_shape_takes_the_workflow_and_driver_blocks_keeps_its_own_text_and_passes_check(self):
        self.assertEqual(sorted(p.name for p in SHAPES.iterdir() if p.is_dir()), sorted(HOLDERS))
        for shape, holders in HOLDERS.items():
            with self.subTest(shape=shape):
                path = self.consumer(SHAPES / shape)
                before = {rel: (path / rel).read_text() for rel in holders}

                self.epicycle(path, "install", "--from", KIT, "v0.1.0")
                git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
                self.epicycle(path, "check", "--from", KIT)

                after = {rel: (path / rel).read_text() for rel in holders}
                for rel, name in holders.items():
                    self.assertEqual(block(after[rel], name), kit_block(name), rel)
                    self.assertEqual(without_blocks(after[rel]), before[rel], rel)

                self.epicycle(path, "install", "--from", KIT, "v0.1.0")
                self.assertEqual({rel: (path / rel).read_text() for rel in holders}, after)

    @unittest.skipIf(tomllib is None, "tomllib needs Python 3.11")
    def test_the_codex_driver_stays_valid_toml_with_the_block_in_its_developer_instructions(self):
        path = self.consumer(SHAPES / "browser")
        self.epicycle(path, "install", "--from", KIT, "v0.1.0")
        with open(path / "docs" / "agents" / "browser-driver.toml", "rb") as f:
            agent = tomllib.load(f)
        self.assertIn(kit_block("ui-driver"), agent["developer_instructions"])


if __name__ == "__main__":
    unittest.main()
