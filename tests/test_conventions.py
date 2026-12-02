"""The kit's convention blocks installed into fixture consumers shaped like the projects taking them.

Each directory under tests/fixtures/conventions holds a consumer's Markdown files with empty
block markers; the consumer's settings come from the subset fixture consumer. The kit is the
working tree's bin/, lib/, blocks/ and agents/ committed to a throwaway repository.
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from test_agent_kit import AGENT_KIT, ENV, FIXTURES, ROOT, block, git, run, without_blocks

BLOCKS = ("subagents", "prose", "comments", "reviews")
SHAPES = FIXTURES / "conventions"
KIT_PATHS = ("bin", "lib", "hooks", "blocks", "agents", "skills")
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

    def agent_kit(self, cwd, *args):
        result = run(AGENT_KIT, *args, cwd=cwd, env=ENV, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_each_consumer_shape_takes_each_block_once_and_passes_check(self):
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
                for name in BLOCKS:
                    holders = [n for n, text in after.items() for _ in range(text.count(f"<!-- agent-kit:{name} -->") // 2)]
                    self.assertEqual(len(holders), 1, f"block {name} in {holders}")
                    self.assertEqual(block(after[holders[0]], name), (ROOT / "blocks" / f"{name}.md").read_text())
                for name in names:
                    self.assertEqual(without_blocks(after[name]), before[name])

                self.agent_kit(path, "install", "--from", KIT, "v1")
                self.assertEqual({name: (path / name).read_text() for name in names}, after)


if __name__ == "__main__":
    unittest.main()
