"""The conventions block in fixture consumers, and epc doctor's demands on its files."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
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

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402

PAIR = "<!-- epicycle:conventions -->\n<!-- epicycle:conventions -->\n"
SHAPES = FIXTURES / "conventions"
KIT_PATHS = ("bin", "lib", "hooks", "blocks", "agents", "skills")
CONVENTIONS = (ROOT / "blocks" / "conventions.md").read_text()
SET_OFF = "\n" + CONVENTIONS + "\n"
SKIPPED = os.environ.get("KIT_LINT") == "skip"
CONFIG = {"version": "", "commit": "", "check": "true"}


TMP: Path
KIT: Path
RELEASES: dict[str, str]


def setUpModule() -> None:
    global TMP, KIT, RELEASES
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-conventions."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    for name in KIT_PATHS:
        if (ROOT / name).is_dir():
            shutil.copytree(
                ROOT / name, KIT / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__")
            )
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: kit", cwd=KIT)
    git("tag", "-a", "v0.1.0", "-m", "Release", cwd=KIT)
    RELEASES = served(*serve(KIT, TMP), TMP / "cache")


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class ConventionBlocksTest(unittest.TestCase):
    def consumer(self, shape: Path) -> Path:
        path = workspace(Path(tempfile.mkdtemp(dir=TMP)) / "ws", shape.name)
        shutil.copytree(shape, path, dirs_exist_ok=True)
        verify = path / ".claude" / "skills" / "verify" / "SKILL.md"
        verify.parent.mkdir(parents=True)
        verify.write_text("# Verify\n\n<!-- epicycle:verify -->\n<!-- epicycle:verify -->\n")
        (path / "epicycle.json").write_text(json.dumps(CONFIG, indent=2) + "\n")
        commit(path, "chore: start")
        self.epc(path.parent.parent, "install")
        return path

    def epc(
        self, cwd: str | Path, *args: object, ok: bool = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        result = run(EPC, *args, cwd=cwd, env=env or RELEASES, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def installed(self, shape: str = "titled") -> Path:
        path = self.consumer(SHAPES / shape)
        self.epc(path, "install", "v0.1.0")
        return path

    def test_each_consumer_shape_takes_the_conventions_block_once_in_agents_md_and_passes_doctor(
        self,
    ) -> None:
        shapes = sorted(p for p in SHAPES.iterdir() if p.is_dir())
        self.assertEqual(len(shapes), 5)
        for shape in shapes:
            with self.subTest(shape=shape.name):
                path = self.consumer(shape)
                names = sorted(p.name for p in shape.glob("*.md"))
                before = {name: (path / name).read_text() for name in names}

                self.epc(path, "install", "v0.1.0")
                self.epc(path, "doctor")

                after = {name: (path / name).read_text() for name in names}
                holders = [
                    n
                    for n, text in after.items()
                    for _ in range(text.count("<!-- epicycle:conventions -->") // 2)
                ]
                self.assertEqual(holders, ["AGENTS.md"])
                self.assertEqual(block(after["AGENTS.md"], "conventions"), SET_OFF)
                for name in names:
                    self.assertEqual(without_blocks(after[name]), before[name])

                self.epc(path, "install", "v0.1.0")
                self.assertEqual({name: (path / name).read_text() for name in names}, after)

    def test_epc_install_in_a_primary_checkout_rewrites_the_workspace_harness_and_leaves_doctor_passing(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        (path / "AGENTS.md").write_text((path / "AGENTS.md").read_text().replace(PAIR + "\n", ""))
        commit(path, "docs: drop the conventions markers")
        ws = path.parent.parent
        self.epc(ws, "install")
        self.assertIn("/blocks/conventions.md\n", (ws / "AGENTS.md").read_text())
        self.epc(path, "install", "v0.1.0")
        self.assertNotIn("conventions.md", (ws / "AGENTS.md").read_text())
        self.epc(path, "doctor")

    def test_epc_install_adds_the_conventions_block_to_an_agents_md_lacking_it_and_keeps_the_projects_text(
        self,
    ) -> None:
        for shape in sorted(p for p in SHAPES.iterdir() if p.is_dir()):
            with self.subTest(shape=shape.name):
                path = self.consumer(shape)
                before = (path / "AGENTS.md").read_text().replace(PAIR + "\n", "")
                (path / "AGENTS.md").write_text(before)
                commit(path, "docs: drop the conventions markers")

                result = self.epc(path, "install", "v0.1.0")
                self.assertIn("added the conventions block to AGENTS.md", result.stdout)
                after = (path / "AGENTS.md").read_text()
                self.assertEqual(block(after, "conventions"), SET_OFF)
                self.assertEqual(without_blocks(after).replace(PAIR + "\n", ""), before)
                self.assertNotRegex(without_blocks(after), r"\S\n" + re.escape(PAIR))
                self.epc(path, "doctor")
                self.epc(path, "install", "v0.1.0")
                self.assertEqual((path / "AGENTS.md").read_text(), after)

    def test_epc_install_creates_agents_md_holding_the_conventions_block_in_a_consumer_without_one(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        git("rm", "-q", "AGENTS.md", cwd=path)
        commit(path, "docs: drop AGENTS.md")
        result = self.epc(path, "install", "v0.1.0")
        self.assertIn("created AGENTS.md holding the conventions block", result.stdout)
        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(without_blocks(agents), PAIR)
        self.assertEqual(block(agents, "conventions"), SET_OFF)

    def test_the_conventions_block_epc_install_adds_holds_a_blank_line_after_its_opening_marker_and_before_its_closing_marker(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        (path / "AGENTS.md").write_text((path / "AGENTS.md").read_text().replace(PAIR + "\n", ""))
        commit(path, "docs: drop the conventions markers")
        self.epc(path, "install", "v0.1.0")
        inner = block((path / "AGENTS.md").read_text(), "conventions")
        self.assertTrue(inner.startswith("\n## "), inner[:30])
        self.assertTrue(inner.endswith(".\n\n"), inner[-30:])

    def test_the_conventions_block_epc_install_fills_between_markers_holds_a_blank_line_after_its_opening_marker_and_before_its_closing_marker(
        self,
    ) -> None:
        path = self.installed()
        inner = block((path / "AGENTS.md").read_text(), "conventions")
        self.assertTrue(inner.startswith("\n## "), inner[:30])
        self.assertTrue(inner.endswith(".\n\n"), inner[-30:])

    @unittest.skipIf(SKIPPED, "KIT_LINT=skip")
    def test_an_agents_md_holding_the_conventions_block_epc_install_adds_passes_mdformat_check(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        git("rm", "-q", "AGENTS.md", cwd=path)
        commit(path, "docs: drop AGENTS.md")
        self.epc(path, "install", "v0.1.0")
        shutil.copy(ROOT / ".mdformat.toml", path / ".mdformat.toml")
        result = run("mdformat", "--check", path / "AGENTS.md", cwd=path, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_epc_doctor_fails_on_an_agents_md_without_the_conventions_block(self) -> None:
        path = self.installed()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(without_blocks(agents).replace(PAIR, ""))
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: main/{path.name}: AGENTS.md holds no conventions block; run `epc install`",
            result.stderr,
        )
        self.assertIn(
            "epc doctor: the harness's AGENTS.md differs from what the harness writes",
            result.stderr,
        )
        self.assertIn("epc doctor: 2 failed", result.stderr)
        (path / "AGENTS.md").unlink()
        result = self.epc(path, "doctor", ok=False)
        self.assertIn("AGENTS.md is missing; run `epc install`", result.stderr)

    def test_epc_doctor_and_epc_install_name_a_marker_of_a_retired_block_as_any_block_the_kit_lacks(
        self,
    ) -> None:
        path = self.installed()
        agents = (path / "AGENTS.md").read_text()
        line = len(agents.splitlines()) + 2
        for name in ("prose", "unheard-of"):
            with self.subTest(block=name):
                (path / "AGENTS.md").write_text(
                    f"{agents}\n<!-- epicycle:{name} -->\n<!-- epicycle:{name} -->\n"
                )
                result = self.epc(path, "doctor", ok=False)
                self.assertIn(f"AGENTS.md:{line}: block {name} is not in ", result.stderr)
                self.assertNotIn("retired", result.stderr)
                result = self.epc(path, "install", "v0.1.0", ok=False)
                self.assertIn(
                    f"epc install: AGENTS.md: kit v0.1.0 has no block {name}\n", result.stderr
                )

    def test_epc_doctor_fails_when_claude_md_exists_without_importing_agents_md(self) -> None:
        path = self.installed()
        for text, ok in (
            ("## Models\n\nThe worker model for sweeps.\n", False),
            ("Use `@AGENTS.md` in prose.\n\n```\n@AGENTS.md\n```\n", False),
            ("## Models\n\nThe worker model for sweeps.\n\n@AGENTS.md\n", True),
            ("Conventions: @./AGENTS.md\n", True),
        ):
            with self.subTest(text=text):
                (path / "CLAUDE.md").write_text(text)
                result = self.epc(path, "doctor", ok=ok)
                if not ok:
                    self.assertIn(
                        f"epc doctor: main/{path.name}: CLAUDE.md imports no AGENTS.md; add the line @AGENTS.md",
                        result.stderr,
                    )
        (path / "CLAUDE.md").unlink()
        (path / "CLAUDE.md").symlink_to("AGENTS.md")
        self.epc(path, "doctor")

    def test_epc_install_puts_the_conventions_block_before_a_code_fence_left_open_to_the_end_of_agents_md(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        (path / "AGENTS.md").write_text("# Project\n\nIntro.\n\n```\ncode\n")
        commit(path, "docs: an open fence")
        self.epc(path, "install", "v0.1.0")
        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(without_blocks(agents), "# Project\n\nIntro.\n\n" + PAIR + "\n```\ncode\n")
        self.assertEqual(block(agents, "conventions"), SET_OFF)
        self.epc(path, "doctor")
        self.epc(path, "install", "v0.1.0")
        self.assertEqual((path / "AGENTS.md").read_text(), agents)

    def test_epc_doctor_names_a_conventions_block_outside_agents_md(self) -> None:
        path = self.installed("models-in-claude-md")
        claude = (path / "CLAUDE.md").read_text()
        (path / "CLAUDE.md").write_text(
            f"{claude}\n<!-- epicycle:conventions -->\n{CONVENTIONS}<!-- epicycle:conventions -->\n"
        )
        line = len(claude.splitlines()) + 2
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"CLAUDE.md:{line}: block conventions belongs in AGENTS.md alone, which every agent loads",
            result.stderr,
        )
        self.assertIn("epc doctor: 1 failed", result.stderr)

        (path / "CLAUDE.md").write_text((path / "AGENTS.md").read_text())
        (path / "AGENTS.md").unlink()
        (path / "AGENTS.md").symlink_to("CLAUDE.md")
        self.epc(path, "install", "v0.1.0")
        self.assertEqual((path / "CLAUDE.md").read_text().count("<!-- epicycle:conventions -->"), 2)
        self.epc(path, "doctor")

    def test_epc_install_through_an_agents_md_linked_to_claude_md_fills_claude_mds_other_blocks_and_adds_the_conventions_block_in_one_run(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        claude = (path / "AGENTS.md").read_text().replace(PAIR + "\n", "")
        (path / "CLAUDE.md").write_text(
            f"{claude}\n<!-- epicycle:verify -->\nstale text\n<!-- epicycle:verify -->\n"
        )
        (path / "AGENTS.md").unlink()
        (path / "AGENTS.md").symlink_to("CLAUDE.md")
        commit(path, "docs: link AGENTS.md to CLAUDE.md")

        result = self.epc(path, "install", "v0.1.0")
        self.assertIn("added the conventions block to AGENTS.md", result.stdout)
        self.assertTrue((path / "AGENTS.md").is_symlink())
        after = (path / "CLAUDE.md").read_text()
        self.assertEqual(
            block(after, "verify"), "\n" + (ROOT / "blocks" / "verify.md").read_text() + "\n"
        )
        self.assertEqual(block(after, "conventions"), SET_OFF)
        self.epc(path, "doctor")

    def test_epc_update_refused_for_a_block_the_kit_lacks_prints_the_release_notes_since_the_pin(
        self,
    ) -> None:
        folder = Path(tempfile.mkdtemp(dir=TMP))
        kit = folder / "kit"
        run("git", "clone", "-q", KIT, kit, cwd=folder)
        git("commit", "-q", "--allow-empty", "-m", "feat(blocks)!: retire the prose block", cwd=kit)
        notes = "BREAKING CHANGE:\nreplace the prose block's markers with the conventions block's"
        git("tag", "-a", "v0.2.0", "-m", notes, cwd=kit)
        env = served(*serve(kit, folder), folder / "cache")
        path = self.consumer(SHAPES / "titled")
        self.epc(path, "install", "v0.1.0", env=env)
        with open(path / "AGENTS.md", "a") as f:
            f.write("\n<!-- epicycle:prose -->\n<!-- epicycle:prose -->\n")
        commit(path, "chore: take epicycle")

        result = self.epc(path, "update", ok=False, env=env)
        self.assertIn("AGENTS.md: kit v0.2.0 has no block prose\n", result.stderr)
        self.assertEqual(
            result.stdout,
            "epc: release notes since v0.1.0; make the edits they name:\nv0.2.0:\n"
            "  BREAKING CHANGE:\n  replace the prose block's markers with the conventions block's\n",
        )
        self.assertEqual(json.loads((path / "epicycle.json").read_text())["version"], "v0.1.0")

    def test_epc_install_in_a_workspace_checkout_writes_the_pin_the_conventions_block_and_the_shims(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        result = self.epc(path, "install", "v0.1.0")
        self.assertIn("installed v0.1.0", result.stdout)
        config = json.loads((path / "epicycle.json").read_text())
        self.assertEqual(
            (config["version"], config["commit"]),
            ("v0.1.0", git("rev-parse", "v0.1.0^{commit}", cwd=KIT)),
        )
        self.assertEqual(block((path / "AGENTS.md").read_text(), "conventions"), SET_OFF)
        for name in hooks.NAMES:
            shim = path / ".git" / "hooks" / name
            self.assertEqual(shim.read_text(), hooks.shim(name))
            self.assertTrue(os.access(shim, os.X_OK))
        self.assertEqual(hooks.shim_problems(path), [])


if __name__ == "__main__":
    unittest.main()
