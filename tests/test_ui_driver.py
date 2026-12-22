"""The kit's UI-driver blocks installed into a fixture simulator project and a browser project."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_epicycle import EPC
from test_epicycle import FIXTURES
from test_epicycle import ROOT
from test_epicycle import block
from test_epicycle import commit
from test_epicycle import git
from test_epicycle import run
from test_epicycle import serve
from test_epicycle import served
from test_epicycle import without_blocks
from test_epicycle import workspace

try:
    import tomllib  # ty: ignore[import-not-found]
except ImportError:  # Python before 3.11
    tomllib = None

SHAPES = FIXTURES / "ui-driver"
KIT_PATHS = ("bin", "lib", "hooks", "blocks")
CONFIG = {"version": "", "commit": "", "check": "true"}
HOLDERS = {
    "simulator": {
        "docs/skills/simulator-workflow/SKILL.md": "ui-workflow",
        "docs/agents/simulator-driver.md": "ui-driver",
    },
    "browser": {
        "docs/skills/browser-workflow/SKILL.md": "ui-workflow",
        "docs/agents/browser-driver.md": "ui-driver",
        "docs/agents/browser-driver.toml": "ui-driver",
    },
}


# setUpModule's folder, fixture kit and the environment serving its release.
TMP: Path
KIT: Path
RELEASES: dict[str, str]


def setUpModule() -> None:
    global TMP, KIT, RELEASES
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-ui-driver."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    for name in KIT_PATHS:
        shutil.copytree(
            ROOT / name, KIT / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__")
        )
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: kit", cwd=KIT)
    git("tag", "-a", "v0.1.0", "-m", "Release", cwd=KIT)
    RELEASES = served(*serve(KIT, TMP), TMP / "cache")


def tearDownModule() -> None:
    shutil.rmtree(TMP)


def kit_block(name: str) -> str:
    return (ROOT / "blocks" / f"{name}.md").read_text(encoding="utf-8")


class UiDriverBlocksTest(unittest.TestCase):
    def consumer(self, shape: Path) -> Path:
        path = workspace(Path(tempfile.mkdtemp(dir=TMP)) / "ws", shape.name)
        shutil.copytree(shape, path, dirs_exist_ok=True)
        (path / "epicycle.json").write_text(json.dumps(CONFIG, indent=2) + "\n")
        commit(path, "chore: start")
        self.epc(path.parent.parent, "install")
        return path

    def epc(self, cwd: Path, *args: object) -> subprocess.CompletedProcess[str]:
        result = run(EPC, *args, cwd=cwd, env=RELEASES, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_each_shape_takes_the_workflow_and_driver_blocks_keeps_its_own_text_and_passes_doctor(
        self,
    ) -> None:
        self.assertEqual(sorted(p.name for p in SHAPES.iterdir() if p.is_dir()), sorted(HOLDERS))
        for shape, holders in HOLDERS.items():
            with self.subTest(shape=shape):
                path = self.consumer(SHAPES / shape)
                before = {rel: (path / rel).read_text() for rel in holders}

                self.epc(path, "install", "v0.1.0")
                self.epc(path, "doctor")

                after = {rel: (path / rel).read_text() for rel in holders}
                for rel, name in holders.items():
                    self.assertEqual(block(after[rel], name), "\n" + kit_block(name) + "\n", rel)
                    self.assertEqual(without_blocks(after[rel]), before[rel], rel)

                self.epc(path, "install", "v0.1.0")
                self.assertEqual({rel: (path / rel).read_text() for rel in holders}, after)

    @unittest.skipIf(tomllib is None, "tomllib needs Python 3.11")
    def test_the_codex_driver_stays_valid_toml_with_the_block_in_its_developer_instructions(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "browser")
        self.epc(path, "install", "v0.1.0")
        assert tomllib is not None
        with open(path / "docs" / "agents" / "browser-driver.toml", "rb") as f:
            agent = tomllib.load(f)
        self.assertIn(kit_block("ui-driver"), agent["developer_instructions"])


if __name__ == "__main__":
    unittest.main()
