"""The core block in fixture consumers, and epc doctor's demands on its files."""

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
from functools import partial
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
from test_epicycle import update_worktree
from test_epicycle import without_blocks
from test_epicycle import workspace

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import check  # noqa: E402
from epicycle import doctor  # noqa: E402

PAIR = "<!-- epicycle:core -->\n<!-- epicycle:core -->\n"
SHAPES = FIXTURES / "core-block"
KIT_PATHS = ("bin", "lib", "hooks", "blocks", "agents", "skills")
CORE = (ROOT / "blocks" / "core.md").read_text()
SET_OFF = "\n" + CORE + "\n"
STYLE = (ROOT / "blocks" / "style.md").read_text()
SKIPPED = os.environ.get("KIT_LINT") == "skip"
CONFIG = {"version": "", "check": "true"}


TMP: Path
KIT: Path
RELEASES: dict[str, str]


def setUpModule() -> None:
    global TMP, KIT, RELEASES
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-core-block."))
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
    RELEASES = served(serve(KIT, TMP), TMP / "cache")


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class CoreBlockPlacementTest(unittest.TestCase):
    def added(self, text: str) -> str:
        lines = check.with_block(text.splitlines(keepends=True), "core", CORE)
        return "".join(lines)

    def test_the_block_goes_before_the_first_section_of_each_consumer_shape(self) -> None:
        follows = {
            "leading-tool-block": "<!-- other-tool:start -->",
            "models-in-claude-md": "## Design",
            "titled": "## Design",
            "titled-with-skills": "## Skills",
            "untitled": "## Design",
        }
        self.assertEqual(sorted(p.name for p in SHAPES.iterdir() if p.is_dir()), sorted(follows))
        marker = "<!-- epicycle:core -->\n"
        for shape, line in follows.items():
            with self.subTest(shape=shape):
                before = (SHAPES / shape / "AGENTS.md").read_text().replace(PAIR + "\n", "")
                self.assertEqual(
                    self.added(before),
                    before.replace(line, f"{marker}{SET_OFF}{marker}\n{line}", 1),
                )

    def test_the_block_goes_before_a_code_fence_left_open(self) -> None:
        agents = self.added("# Project\n\nIntro.\n\n```\ncode\n")
        self.assertEqual(without_blocks(agents), "# Project\n\nIntro.\n\n" + PAIR + "\n```\ncode\n")
        self.assertEqual(block(agents, "core"), SET_OFF)
        found = check.find_blocks("AGENTS.md", agents.splitlines(keepends=True))
        self.assertEqual([b.name for b in found], ["core"])


class ClaudeImportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(dir=TMP))
        (self.root / "AGENTS.md").write_text("# Project\n")

    def test_a_claude_md_is_named_until_a_line_outside_code_imports_agents_md(self) -> None:
        missing = ["CLAUDE.md imports no AGENTS.md; add the line @AGENTS.md"]
        for text, problems in (
            ("## Models\n\nThe worker model for sweeps.\n", missing),
            ("Use `@AGENTS.md` in prose.\n\n```\n@AGENTS.md\n```\n", missing),
            ("## Models\n\nThe worker model for sweeps.\n\n@AGENTS.md\n", []),
            ("Conventions: @./AGENTS.md\n", []),
        ):
            with self.subTest(text=text):
                (self.root / "CLAUDE.md").write_text(text)
                self.assertEqual(doctor.check_claude_import(self.root), problems)

    def test_a_claude_md_linked_to_agents_md_needs_no_import(self) -> None:
        (self.root / "CLAUDE.md").symlink_to("AGENTS.md")
        self.assertEqual(doctor.check_claude_import(self.root), [])


class BlockFixTest(unittest.TestCase):
    def test_each_line_for_a_block_or_claude_md_names_a_fix_its_checkout_takes(self) -> None:
        rel = ".claude/skills/verify/SKILL.md"
        task = "run `epc install` in a task worktree of repo"
        hand = "from the kit's blocks/"
        core, claude = "blocks/core.md", "add CLAUDE.md with the line @AGENTS.md"
        rows = (
            # checkout, its kit version or None for a consumer, git-ignored, then the commands of a
            # differing block, a lacked one, a missing AGENTS.md and a missing CLAUDE.md
            ("consumer", None, False, (task, "delete its markers in a task worktree", task, task)),
            ("kit", "", False, (hand, "delete its markers", core, claude)),
            ("kit with a version", "v0.1.0", False, (hand, "delete its markers", core, claude)),
            (
                "ignored skill",
                None,
                True,
                (hand, "delete its markers in a task worktree", task, task),
            ),
        )
        for checkout, version, ignored, commands in rows:
            with self.subTest(checkout=checkout):
                root = Path(tempfile.mkdtemp(dir=TMP)) / "repo"
                git("init", "-q", root, cwd=TMP)
                if ignored:
                    (root / ".gitignore").write_text(".claude/\n")
                if version is not None:
                    (root / "bin").mkdir()
                    (root / "bin" / "epc").write_text("")
                    (root / "lib" / "epicycle").mkdir(parents=True)
                    (root / "epicycle.json").write_text(json.dumps({"version": version}))
                lines = [
                    "<!-- epicycle:verify -->\n",
                    "old\n",
                    "<!-- epicycle:verify -->\n",
                    "<!-- epicycle:gone -->\n",
                    "<!-- epicycle:gone -->\n",
                ]
                differs, lacked = check.block_problems(
                    rel,
                    lines,
                    check.find_blocks(rel, lines),
                    {"verify": "new"},
                    "the kit",
                    partial(check.block_fix, root),
                )
                (missing,) = doctor.check_core(root, {"core": CORE})
                (unimported,) = doctor.check_claude_file(root)
                named = (
                    (differs, rel, "verify"),
                    (lacked, rel, "gone"),
                    (missing, "AGENTS.md", "AGENTS.md"),
                    (unimported, "CLAUDE.md", "CLAUDE.md"),
                )
                for (line, file, name), command in zip(named, commands):
                    for value in (file, name, command):
                        self.assertIn(value, line)
                    if version is not None or command == hand:
                        self.assertNotIn("epc install", line)


class CoreBlockTest(unittest.TestCase):
    def consumer(self, shape: Path) -> Path:
        path = workspace(Path(tempfile.mkdtemp(dir=TMP)) / "ws", shape.name)
        shutil.copytree(shape, path, dirs_exist_ok=True)
        verify = path / ".claude" / "skills" / "verify" / "SKILL.md"
        verify.parent.mkdir(parents=True)
        verify.write_text("# Verify\n\n<!-- epicycle:verify -->\n<!-- epicycle:verify -->\n")
        (path / "epicycle.json").write_text(json.dumps(CONFIG, indent=2) + "\n")
        commit(path, "chore: start")
        self.epc(path.parent.parent, "install", "v0.1.0")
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

    def test_each_consumer_shape_takes_the_core_block_once_in_agents_md_and_passes_doctor(
        self,
    ) -> None:
        for shape in (SHAPES / "titled", SHAPES / "models-in-claude-md"):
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
                    for _ in range(text.count("<!-- epicycle:core -->") // 2)
                ]
                self.assertEqual(holders, ["AGENTS.md"])
                self.assertEqual(block(after["AGENTS.md"], "core"), SET_OFF)
                for name in names:
                    self.assertEqual(without_blocks(after[name]), before[name])

                self.epc(path, "install", "v0.1.0")
                self.assertEqual({name: (path / name).read_text() for name in names}, after)

    def test_epc_install_in_a_primary_checkout_rewrites_the_workspace_harness_and_leaves_doctor_passing(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        (path / "AGENTS.md").write_text((path / "AGENTS.md").read_text().replace(PAIR + "\n", ""))
        commit(path, "docs: drop the core markers")
        ws = path.parent.parent
        self.epc(ws, "install", "v0.1.0")
        self.assertIn("/blocks/core.md\n", (ws / "AGENTS.md").read_text())
        self.epc(path, "install", "v0.1.0")
        self.assertNotIn("core.md", (ws / "AGENTS.md").read_text())
        self.epc(path, "doctor")

    def test_epc_install_adds_the_core_block_to_an_agents_md_lacking_it_and_keeps_the_projects_text(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        before = (path / "AGENTS.md").read_text().replace(PAIR + "\n", "")
        (path / "AGENTS.md").write_text(before)
        commit(path, "docs: drop the core markers")

        result = self.epc(path, "install", "v0.1.0")
        self.assertIn("added the core block to AGENTS.md", result.stdout)
        after = (path / "AGENTS.md").read_text()
        self.assertEqual(block(after, "core"), SET_OFF)
        self.assertEqual(without_blocks(after).replace(PAIR + "\n", ""), before)
        self.assertNotRegex(without_blocks(after), r"\S\n" + re.escape(PAIR))
        self.epc(path, "doctor")
        self.epc(path, "install", "v0.1.0")
        self.assertEqual((path / "AGENTS.md").read_text(), after)

    def test_epc_install_creates_agents_md_holding_the_core_block_in_a_consumer_without_one(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        git("rm", "-q", "AGENTS.md", cwd=path)
        commit(path, "docs: drop AGENTS.md")
        result = self.epc(path, "install", "v0.1.0")
        self.assertIn("created AGENTS.md holding the core block", result.stdout)
        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(without_blocks(agents), PAIR)
        self.assertEqual(block(agents, "core"), SET_OFF)

    @unittest.skipIf(SKIPPED, "KIT_LINT=skip")
    def test_an_agents_md_holding_the_core_block_epc_install_adds_passes_mdformat_check(
        self,
    ) -> None:
        path = self.consumer(SHAPES / "titled")
        git("rm", "-q", "AGENTS.md", cwd=path)
        commit(path, "docs: drop AGENTS.md")
        self.epc(path, "install", "v0.1.0")
        shutil.copy(ROOT / ".mdformat.toml", path / ".mdformat.toml")
        result = run("mdformat", "--check", path / "AGENTS.md", cwd=path, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_epc_update_on_the_newest_release_fills_a_style_block_placed_since_the_last_update(
        self,
    ) -> None:
        path = self.installed()
        with open(path / "AGENTS.md", "a") as f:
            f.write("\n<!-- epicycle:style -->\n<!-- epicycle:style -->\n")
        result = self.epc(path, "update")
        self.assertIn("already on the newest release v0.1.0\n", result.stdout)
        self.assertEqual(block((path / "AGENTS.md").read_text(), "style"), "\n" + STYLE + "\n")

    def test_epc_doctor_fails_on_an_agents_md_without_the_core_block(self) -> None:
        path = self.installed()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(without_blocks(agents).replace(PAIR, ""))
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: main/{path.name}: AGENTS.md holds no core block; "
            f"run `epc install` in a task worktree of {path.name}",
            result.stderr,
        )
        self.assertIn(
            "epc doctor: failed: the harness's AGENTS.md differs from what the harness writes",
            result.stderr,
        )
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 2)
        (path / "AGENTS.md").unlink()
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"AGENTS.md is missing; run `epc install` in a task worktree of {path.name}",
            result.stderr,
        )

    def test_epc_doctor_and_epc_install_name_a_marker_of_a_block_the_kit_lacks(self) -> None:
        path = self.installed()
        agents = (path / "AGENTS.md").read_text()
        line = len(agents.splitlines()) + 2
        (path / "AGENTS.md").write_text(
            f"{agents}\n<!-- epicycle:unheard-of -->\n<!-- epicycle:unheard-of -->\n"
        )
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(f"AGENTS.md:{line}: block unheard-of is not in ", result.stderr)
        self.assertIn(f"delete its markers in a task worktree of {path.name}\n", result.stderr)
        result = self.epc(path, "install", "v0.1.0", ok=False)
        self.assertIn("epc install: AGENTS.md: kit v0.1.0 has no block unheard-of\n", result.stderr)

    def test_epc_doctor_fails_when_claude_md_exists_without_importing_agents_md(self) -> None:
        path = self.installed()
        (path / "CLAUDE.md").write_text("## Models\n\nThe worker model for sweeps.\n")
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: main/{path.name}: CLAUDE.md imports no AGENTS.md; add the line @AGENTS.md",
            result.stderr,
        )

    def test_epc_doctor_names_a_core_block_and_a_style_block_outside_agents_md(self) -> None:
        path = self.installed("models-in-claude-md")
        claude = (path / "CLAUDE.md").read_text()
        (path / "CLAUDE.md").write_text(
            f"{claude}\n<!-- epicycle:core -->\n{CORE}<!-- epicycle:core -->\n"
            f"<!-- epicycle:style -->\n{STYLE}<!-- epicycle:style -->\n"
        )
        core = len(claude.splitlines()) + 2
        style = core + len(CORE.splitlines()) + 2
        result = self.epc(path, "doctor", ok=False)
        for line, name in ((core, "core"), (style, "style")):
            self.assertIn(
                f"CLAUDE.md:{line}: block {name} belongs only in AGENTS.md, which every agent loads",
                result.stderr,
            )
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 2)

        (path / "CLAUDE.md").write_text((path / "AGENTS.md").read_text())
        (path / "AGENTS.md").unlink()
        (path / "AGENTS.md").symlink_to("CLAUDE.md")
        self.epc(path, "install", "v0.1.0")
        self.assertEqual((path / "CLAUDE.md").read_text().count("<!-- epicycle:core -->"), 2)
        self.epc(path, "doctor")

    def test_epc_install_through_an_agents_md_linked_to_claude_md_fills_claude_mds_other_blocks_and_adds_the_core_block_in_one_run(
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
        self.assertIn("added the core block to AGENTS.md", result.stdout)
        self.assertTrue((path / "AGENTS.md").is_symlink())
        after = (path / "CLAUDE.md").read_text()
        self.assertEqual(
            block(after, "verify"), "\n" + (ROOT / "blocks" / "verify.md").read_text() + "\n"
        )
        self.assertEqual(block(after, "core"), SET_OFF)
        self.epc(path, "doctor")

    def test_epc_update_refused_for_a_block_the_kit_lacks_prints_the_release_notes_since_the_pin(
        self,
    ) -> None:
        folder = Path(tempfile.mkdtemp(dir=TMP))
        kit = folder / "kit"
        run("git", "clone", "-q", KIT, kit, cwd=folder)
        git("commit", "-q", "--allow-empty", "-m", "feat(blocks)!: retire the prose block", cwd=kit)
        notes = "BREAKING CHANGE:\nreplace the prose block's markers with the core block's"
        git("tag", "-a", "v0.2.0", "-m", notes, cwd=kit)
        env = served(serve(kit, folder), folder / "cache")
        path = self.consumer(SHAPES / "titled")
        self.epc(path, "install", "v0.1.0", env=env)
        with open(path / "AGENTS.md", "a") as f:
            f.write("\n<!-- epicycle:prose -->\n<!-- epicycle:prose -->\n")
        commit(path, "chore: take epicycle")

        path = update_worktree(path)
        result = self.epc(path, "update", ok=False, env=env)
        self.assertIn("AGENTS.md: kit v0.2.0 has no block prose\n", result.stderr)
        self.assertEqual(
            result.stdout,
            "epc: release notes since v0.1.0; make the edits they name:\nv0.2.0:\n"
            "  BREAKING CHANGE:\n  replace the prose block's markers with the core block's\n",
        )
        self.assertEqual(json.loads((path / "epicycle.json").read_text())["version"], "v0.1.0")


if __name__ == "__main__":
    unittest.main()
