"""The workspace as the agent harness (lib/epicycle/harness.py) and `epc guard`."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from test_clone import STUB
from test_clone import snapshot
from test_epicycle import ENV
from test_epicycle import FIXTURES
from test_epicycle import ROOT
from test_epicycle import git
from test_epicycle import release_epc
from test_epicycle import run
from test_epicycle import serve
from test_epicycle import tree
from test_epicycle import update_worktree
from test_tracking import overtaken

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config  # noqa: E402
from epicycle import harness  # noqa: E402
from epicycle import install  # noqa: E402
from epicycle import launcher  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle.git import Failure  # noqa: E402

LAUNCHER = f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); from epicycle.launcher import main; sys.exit(main())"


TMP: Path
INDEX: Path
EPC: Path


def setUpModule() -> None:
    global TMP, INDEX, EPC
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-harness-test.")).resolve()
    kit = TMP / "kit"
    run("git", "init", "-q", "-b", "main", kit, cwd=TMP)
    shutil.copytree(FIXTURES / "kit", kit, dirs_exist_ok=True, symlinks=True)
    (kit / "bin").mkdir()
    shutil.copy2(ROOT / "bin" / "epc", kit / "bin" / "epc")
    shutil.copytree(
        ROOT / "lib" / "epicycle",
        kit / "lib" / "epicycle",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    for block in ("core.md", "workspace.md"):
        shutil.copy2(ROOT / "blocks" / block, kit / "blocks" / block)
    (kit / "lib" / "release").write_text("v0.9.0\n")
    for version in ("v0.9.0", "v0.10.0"):
        if version == "v0.10.0":
            git("rm", "-rq", "skills/skill-three", cwd=kit)
            (kit / "lib" / "release").write_text("v0.10.0\n")
        git("add", "-A", cwd=kit)
        git("commit", "-qm", f"feat: kit {version}", cwd=kit)
        git("tag", "-a", version, "-m", f"Release {version}", cwd=kit)
    INDEX = serve(kit, TMP)
    EPC = release_epc(kit)


def tearDownModule() -> None:
    shutil.rmtree(TMP)


CORE_IMPORT = "@.epicycle/kit/blocks/core.md"
HOLDS_CORE = (
    "# app\n\n<!-- epicycle:core -->\n"
    + (ROOT / "blocks" / "core.md").read_text(encoding="utf-8")
    + "<!-- epicycle:core -->\n"
)
HOLDS_VERIFY = "# app\n\n<!-- epicycle:verify -->\n<!-- epicycle:verify -->\n"
OWN_SKILL = {".claude/skills/own-skill/SKILL.md": "# Own skill\n"}
OWN_AGENT = {".codex/agents/own.toml": 'name = "own"\n'}


class HarnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = dict(
            ENV,
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_INDEX=INDEX.as_uri(),
        )
        self.outside = self.dir / "outside"
        self.outside.mkdir()

    def remote(
        self,
        name: str = "app",
        files: Mapping[str, str | None] | None = None,
        config: Mapping[str, object] | None = None,
    ) -> Path:
        """files map path -> text, None leaving the path out."""
        source = self.dir / f"{name}-source"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        config = config or {"version": "v0.9.0", "check": "true"}
        files = dict(
            {"epicycle.json": json.dumps(config), "AGENTS.md": f"# {name}\n"}, **(files or {})
        )
        for path, text in files.items():
            if text is None:
                continue
            (source / path).parent.mkdir(parents=True, exist_ok=True)
            if text.startswith("->"):
                os.symlink(text[2:], source / path)
            else:
                (source / path).write_text(text)
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = self.dir / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        return remote

    def epc(
        self, *args: object, cwd: str | Path, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        result = run(sys.executable, "-B", EPC, *args, cwd=cwd, env=env or self.env, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def piped(
        self,
        argv: Sequence[object],
        cwd: str | Path,
        input: str,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(a) for a in argv],
            cwd=cwd,
            env=env or self.env,
            input=input,
            capture_output=True,
            text=True,
        )

    def workspace(
        self, files: Mapping[str, str | None] | None = None, env: Mapping[str, str] | None = None
    ) -> Path:
        self.epc("clone", self.remote(files=files), "--dir", "ws", cwd=self.outside, env=env)
        return self.outside / "ws"

    def guard(
        self, cwd: str | Path, *args: object, input: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return self.piped(["epc", "guard", *args], cwd, input)

    def hook(
        self, ws: Path, rel: str, command: str, cwd: str | Path
    ) -> subprocess.CompletedProcess[str]:
        settings = json.loads((ws / rel).read_text())
        hooks = [
            h["command"]
            for e in settings["hooks"]["PreToolUse"]
            if e["matcher"] == "Bash"
            for h in e["hooks"]
        ]
        self.assertEqual(hooks, [harness.GUARD])
        payload = json.dumps(
            {"cwd": str(cwd), "tool_name": "Bash", "tool_input": {"command": command}}
        )
        return self.piped(["sh", "-c", hooks[0]], cwd, payload)

    def link(self, path: Path) -> str:
        self.assertTrue(path.is_symlink(), path)
        self.assertTrue(path.exists(), path)
        return os.readlink(path)

    def test_the_workspaces_guard_hook_judges_a_command_targeting_a_feature_or_task_worktree_from_a_session_in_the_workspace(
        self,
    ) -> None:
        ws = self.workspace()
        git(
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/x",
            ws / "feat/x" / "app",
            cwd=ws / "main" / "app",
        )
        git(
            "worktree",
            "add",
            "-q",
            "-b",
            "task/feat/x/1",
            ws / ".tasks" / "feat/x" / "1" / "app",
            "feat/x",
            cwd=ws / "main" / "app",
        )
        for rel in (harness.CLAUDE_SETTINGS, harness.CODEX_HOOKS):
            with self.subTest(rel):
                blocked = self.hook(ws, rel, "cd feat/x/app && git stash", ws)
                self.assertEqual(blocked.returncode, 2, blocked.stderr)
                self.assertIn(
                    "Blocked by epc guard: git stash uses the one stash list", blocked.stderr
                )
                self.assertEqual(
                    self.hook(ws, rel, "cd .tasks/feat/x/1/app && git rebase main", ws).returncode,
                    0,
                )
                self.assertEqual(
                    self.hook(ws, rel, "cd feat/x/app && git rebase main", ws).returncode, 2
                )
                self.assertEqual(
                    self.hook(ws, rel, "git -C main/app rebase main", ws).returncode, 2
                )

    def launched_guard(self, ws: Path, command: str) -> subprocess.CompletedProcess[str]:
        return self.piped(
            [
                sys.executable,
                "-B",
                "-c",
                LAUNCHER,
                "guard",
                "--cwd",
                ws / "main" / "app",
                "--",
                command,
            ],
            ws,
            "",
        )

    def assert_warned_once(self, result: subprocess.CompletedProcess[str], error: str) -> None:
        self.assertEqual(result.returncode, 0, result.stderr)
        (line,) = result.stderr.splitlines()
        self.assertRegex(
            line, rf"^epc guard: .*{error}.*; the guard passes until the error is fixed$"
        )

    def test_epc_guard_passes_git_stash_with_one_warning_line_where_the_workspace_pins_a_version_whose_folder_is_missing(
        self,
    ) -> None:
        ws = self.workspace()
        config = json.loads((ws / "epicycle.json").read_text())
        config["version"] = "v9.9.9"
        (ws / "epicycle.json").write_text(json.dumps(config))
        self.assert_warned_once(self.launched_guard(ws, "git stash"), "v9.9.9 is missing")

    def test_epc_guard_passes_git_stash_with_one_warning_line_where_the_workspace_pins_main_and_no_primary_checkout_holds_the_kit(
        self,
    ) -> None:
        ws = self.workspace()
        config = json.loads((ws / "epicycle.json").read_text())
        config["version"] = "main"
        (ws / "epicycle.json").write_text(json.dumps(config))
        self.assert_warned_once(
            self.launched_guard(ws, "git stash"), "no primary checkout holds bin/epc"
        )

    def test_epc_guard_passes_git_stash_with_one_warning_line_where_the_workspaces_epicycle_json_is_not_valid_json(
        self,
    ) -> None:
        ws = self.workspace()
        (ws / "epicycle.json").write_text("{")
        self.assert_warned_once(self.launched_guard(ws, "git stash"), "is not valid JSON")

    def test_epc_guard_passes_a_command_whose_cd_target_lies_in_another_workspace_with_an_invalid_epicycle_json_warning_once(
        self,
    ) -> None:
        ws = self.workspace()
        other = self.outside / "other"
        (other / "main" / "app").mkdir(parents=True)
        (other / "epicycle.json").write_text("{")
        target = other / "main" / "app"
        command = (
            f"cd {target} && git stash && cd {other} && git rebase main && cd {target} && git stash"
        )
        self.assert_warned_once(self.launched_guard(ws, command), "is not valid JSON")
        self.assertEqual(self.launched_guard(ws, "git stash").returncode, 2)

    def test_epc_guard_blocks_a_command_when_its_kits_guard_module_raises_at_import(self) -> None:
        ws = self.workspace()
        folder = ws / ".epicycle" / "v0.9.0"
        (folder / "lib" / "epicycle" / "guard.py").write_text(
            'raise RuntimeError("a broken guard")\n'
        )
        result = self.piped(
            [sys.executable, "-B", "-c", LAUNCHER, "guard", "--cwd", ws, "--", "git status"], ws, ""
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("RuntimeError: a broken guard", result.stderr)
        self.assertIn("the guard exited 1 and fails closed", result.stderr)

    def test_a_fresh_workspace_links_the_kits_and_the_repos_skills_and_agents(self) -> None:
        ws = self.workspace(files={**OWN_SKILL, **OWN_AGENT})
        for rel, own in ((".claude/skills", ["own-skill"]), (".agents/skills", [])):
            with self.subTest(f"the kit's skills in {rel}"):
                self.assertEqual(
                    sorted(p.name for p in (ws / rel).iterdir()),
                    own + ["skill-one", "skill-three", "skill-two"],
                )
                self.assertEqual(
                    self.link(ws / rel / "skill-one"), "../../.epicycle/kit/skills/skill-one"
                )
        with self.subTest("the repo's own skill"):
            self.assertEqual(
                self.link(ws / ".claude/skills/own-skill"),
                "../../main/app/.claude/skills/own-skill",
            )
            self.assertEqual(
                (ws / ".claude/skills/own-skill/SKILL.md").read_text(), "# Own skill\n"
            )
        with self.subTest("the kit's Claude agents"):
            self.assertEqual(
                self.link(ws / ".claude/agents/agent-one.md"),
                "../../.epicycle/kit/agents/agent-one.md",
            )
        folder = ws / ".codex/agents"
        with self.subTest("the Codex agents' names"):
            self.assertEqual(
                sorted(p.name for p in folder.iterdir()),
                ["agent-one.toml", "agent-two.toml", "own.toml"],
            )
        for name in ("agent-one", "agent-two"):
            with self.subTest(f"the Codex agent {name}"):
                kit = ws / ".epicycle/kit/agents" / f"{name}.md"
                self.assertEqual(
                    (folder / f"{name}.toml").read_text(),
                    harness.codex_agent(
                        f"agents/{name}.md", kit.read_text(), f".epicycle/kit/agents/{name}.md"
                    ),
                )
        with self.subTest("the repo's own Codex agent"):
            self.assertEqual(
                self.link(folder / "own.toml"), "../../main/app/.codex/agents/own.toml"
            )

    def test_epc_sync_fills_the_kits_copy_leads_every_link_there_and_writes_nothing_again(
        self,
    ) -> None:
        ws = self.workspace()
        copy = ws / ".epicycle/kit"
        shutil.rmtree(copy)
        self.epc("sync", cwd=ws)
        kit = tree(ws / ".epicycle/v0.9.0")
        wanted = {
            path: held
            for path, held in kit.items()
            if path.startswith(("skills/", "agents/", "lib/")) or path == "blocks/core.md"
        }
        wanted["release"] = (False, False, b"v0.9.0\n")
        self.assertEqual(tree(copy), wanted)
        self.assertEqual(
            {path.stem for path in (copy / "lib/epicycle").glob("*.py")},
            {path.name.split(".")[0] for path in (copy / "lib/epicycle/__pycache__").iterdir()},
        )
        for rel in harness.LINKS:
            for entry in (ws / rel).iterdir():
                with self.subTest(entry=f"{rel}/{entry.name}"):
                    self.assertTrue(self.link(entry).startswith("../../.epicycle/kit/"))
        before = snapshot(ws / ".epicycle")
        self.assertNotIn("wrote the harness", self.epc("sync", cwd=ws).stdout)
        self.assertEqual(snapshot(ws / ".epicycle"), before)

    def written(self, ws: Path, dry: bool = False) -> harness.Harness:
        """The harness of ws, written in this process."""
        workspace = config.load_workspace(ws)
        with mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]):
            return harness.Harness(workspace, harness.kit_tree(workspace), dry=dry).write()

    def test_the_kits_copy_needs_the_kits_executable_bits_and_may_have_others(self) -> None:
        ws = self.workspace()
        copy, rel = ws / ".epicycle/kit", "skills/skill-one/SKILL.md"
        for path in copy.rglob("*"):
            if path.is_file():
                path.chmod(0o755)
        before = snapshot(copy)
        self.assertEqual(self.written(ws, dry=True).stale, [])
        self.assertEqual(self.written(ws).changed, [])
        self.assertEqual(snapshot(copy), before)
        (ws / ".epicycle/v0.9.0" / rel).chmod(0o755)
        (copy / rel).chmod(0o644)
        (line,) = self.written(ws, dry=True).stale
        self.assertIn(rel, line)
        self.written(ws)
        self.assertTrue(os.access(copy / rel, os.X_OK))
        self.assertEqual(self.written(ws, dry=True).stale, [])

    def test_a_kits_copy_that_another_sync_puts_in_place_meanwhile_stays(self) -> None:
        ws = self.workspace()
        copy, theirs = ws / ".epicycle/kit", self.dir / "theirs"
        shutil.copytree(copy, theirs)
        before = snapshot(theirs)
        (copy / "release").write_text("v0.1.0\n")
        link = ws / ".claude/skills/skill-one"
        link.unlink()
        rename = os.rename

        def renamed(source: Path, target: Path) -> None:
            rename(source, target)
            if source == copy:
                rename(theirs, copy)

        with mock.patch.object(os, "rename", renamed):
            self.written(ws)
        self.assertEqual(snapshot(copy), before)
        self.link(link)

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_an_unreadable_file_of_the_kits_copy_is_one_line_and_is_replaced(self) -> None:
        ws = self.workspace()
        copy, rel = ws / ".epicycle/kit", "skills/skill-one/SKILL.md"
        before = tree(copy)
        (copy / rel).chmod(0)
        (line,) = self.written(ws, dry=True).stale
        self.assertIn(rel, line)
        self.written(ws)
        self.assertEqual(tree(copy), before)

    def test_each_change_of_the_kits_copy_is_one_line_and_is_undone(self) -> None:
        ws = self.workspace()
        copy = ws / ".epicycle/kit"
        skill, own = copy / "skills/skill-one/SKILL.md", self.dir / "own"
        own.mkdir()
        (own / "own.md").write_text("# Own\n")
        before = tree(copy)

        def linked(path: Path) -> None:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
            path.symlink_to(own if path.suffix != ".md" else own / "own.md")

        def filed() -> None:
            shutil.rmtree(copy)
            copy.write_text("")

        cases: dict[str, tuple[str, Callable[[], object]]] = {
            "an edited file": ("skills/skill-one/SKILL.md", lambda: skill.write_text("# Edited\n")),
            "a missing file": ("skills/skill-one/SKILL.md", skill.unlink),
            "a file the kit lacks": (
                "lib/epicycle/gone.py",
                lambda: (copy / "lib/epicycle/gone.py").write_text(""),
            ),
            "an empty folder": ("skills/gone", (copy / "skills/gone").mkdir),
            "another release": ("release", lambda: (copy / "release").write_text("v0.1.0\n")),
            "a linked file": ("skills/skill-one/SKILL.md", lambda: linked(skill)),
            "a linked folder": ("lib", lambda: linked(copy / "lib")),
            "a linked copy": (".epicycle/kit", lambda: linked(copy)),
            "a file in its place": (".epicycle/kit", filed),
            "no copy": (".epicycle/kit", lambda: shutil.rmtree(copy)),
        }
        for name, (named, change) in cases.items():
            with self.subTest(name):
                change()
                (line,) = self.written(ws, dry=True).stale
                self.assertTrue(line.startswith(".epicycle/kit "), line)
                self.assertIn(named, line)
                self.written(ws)
                self.assertFalse(copy.is_symlink())
                self.assertEqual(tree(copy), before)
                self.assertEqual(self.written(ws, dry=True).stale, [])
        self.assertEqual(tree(own), {"own.md": (False, False, b"# Own\n")})
        self.assertEqual(sorted(p.name for p in (ws / ".epicycle").iterdir()), ["kit", "v0.9.0"])

    def test_epc_doctor_names_a_changed_copy_in_one_line_and_epc_sync_restores_it(self) -> None:
        ws = self.workspace()
        copy = ws / ".epicycle/kit"
        before = tree(copy)
        (copy / "skills/skill-one/SKILL.md").write_text("# Edited\n")
        (copy / "agents/gone.md").write_text("# Gone\n")
        doctor = run(sys.executable, "-B", EPC, "doctor", cwd=ws, env=self.env, check=False)
        self.assertEqual(doctor.returncode, 1)
        (line,) = [
            line for line in (doctor.stdout + doctor.stderr).splitlines() if ".epicycle/kit" in line
        ]
        self.assertIn("agents/gone.md", line)
        self.assertIn("skills/skill-one/SKILL.md", line)
        self.epc("sync", cwd=ws)
        self.assertEqual(tree(copy), before)

    def test_epc_sync_writes_the_kits_copy_through_a_linked_epicycle_folder(self) -> None:
        ws = self.workspace()
        (ws / ".epicycle").rename(self.dir / "elsewhere")
        (ws / ".epicycle").symlink_to(self.dir / "elsewhere")
        shutil.rmtree(self.dir / "elsewhere/kit")
        self.epc("sync", cwd=ws)
        self.assertTrue((ws / ".epicycle").is_symlink())
        self.link(ws / ".claude/skills/skill-one")
        self.assertTrue((self.dir / "elsewhere/kit/release").is_file())

    def shim(self, ws: Path) -> subprocess.CompletedProcess[str]:
        """Runs the gh shim of ws ahead of a gh that prints its arguments and exits 7,
        with another package epicycle on Python's path."""
        tools, other = self.dir / "tools", self.dir / "other"
        tools.mkdir(exist_ok=True)
        (tools / "gh").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 7\n')
        (tools / "gh").chmod(0o755)
        (other / "epicycle").mkdir(parents=True, exist_ok=True)
        (other / "epicycle/__init__.py").write_text("def python_refusal(): return None\n")
        (other / "epicycle/agent.py").write_text("def gh(args, shim): print('other')\n")
        path = f"{tools}{os.pathsep}{self.env['PATH']}"
        env = dict(self.env, PATH=path, PYTHONPATH=str(other))
        args = (ws / harness.GH_SHIM, "pr", "list", "--search", "two words")
        return run(*args, cwd=ws, env=env, check=False)

    def assert_no_gh(self, ws: Path) -> None:
        result = self.shim(ws)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        (line,) = result.stderr.splitlines()
        self.assertTrue(line.startswith("epc: "), line)
        self.assertIn("run `epc sync`", line)

    def test_the_gh_shim_runs_from_the_kits_copy_and_without_its_code_runs_no_gh(self) -> None:
        ws = self.workspace()
        copy, kept = ws / ".epicycle/kit", ws / ".epicycle/v0.9.0"

        def assert_passed() -> None:
            result = self.shim(ws)
            self.assertEqual(
                (result.returncode, result.stdout), (7, "pr\nlist\n--search\ntwo words\n")
            )

        kept.rename(self.dir / "kept")
        assert_passed()
        (self.dir / "kept").rename(kept)
        with self.subTest("a sync cut short leaves the former copy whole"):
            (copy / "release").write_text("v0.1.0\n")
            before = tree(copy)
            workspace = config.load_workspace(ws)
            with (
                mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]),
                mock.patch.object(launcher, "compile_library", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                harness.Harness(workspace, harness.kit_tree(workspace)).write()
            self.assertEqual(tree(copy), before)
            assert_passed()
        (copy / "lib/epicycle/__init__.py").unlink()
        self.assert_no_gh(ws)
        shutil.rmtree(copy)
        self.assert_no_gh(ws)
        self.epc("sync", cwd=ws)
        assert_passed()

    def test_a_skill_name_two_repos_share_is_left_out_of_the_workspaces_links(self) -> None:
        folder = self.outside / "ws"
        folder.mkdir()
        shared = {".claude/skills/shared/SKILL.md": "# Shared\n"}
        for name, files in (("app", dict(shared, **OWN_SKILL)), ("lib", shared)):
            run("git", "clone", "-q", self.remote(name, files), folder / name, cwd=self.dir)
        out = self.epc("convert", cwd=folder).stdout
        self.assertIn(
            "epc: .claude/skills/shared is left out: the repos app, lib each hold one\n", out
        )
        self.assertFalse((folder / ".claude/skills/shared").exists())
        self.assertEqual(
            self.link(folder / ".claude/skills/own-skill"),
            "../../main/app/.claude/skills/own-skill",
        )
        self.assertIn("skill-one", os.listdir(folder / ".claude/skills"))

    def test_epc_install_with_a_version_at_the_workspace_root_moves_the_workspaces_pin_updates_the_links_and_leaves_each_repos_pin(
        self,
    ) -> None:
        ws = self.workspace(files=OWN_SKILL)
        repo_config = (ws / "main" / "app" / "epicycle.json").read_bytes()
        out = self.epc("install", "v0.10.0", cwd=ws).stdout
        self.assertIn("epc: the workspace moved from v0.9.0 to v0.10.0", out)
        config = json.loads((ws / "epicycle.json").read_text())
        self.assertEqual(config["version"], "v0.10.0")
        self.assertEqual((ws / ".epicycle/v0.10.0/lib/release").read_text(), "v0.10.0\n")
        self.assertEqual((ws / ".epicycle/kit/release").read_text(), "v0.10.0\n")
        self.assertEqual(
            sorted(p.name for p in (ws / ".claude/skills").iterdir()),
            ["own-skill", "skill-one", "skill-two"],
        )
        self.assertEqual((ws / "main" / "app" / "epicycle.json").read_bytes(), repo_config)

    def test_the_links_of_a_workspace_pinned_to_main_point_into_its_primary_checkout(self) -> None:
        files = {
            "bin/epc": STUB.read_text(),
            "skills/kit-skill/SKILL.md": "# Kit skill\n",
            "agents/kit-agent.md": "---\nname: kit-agent\ndescription: The kit's agent.\n---\n\nWork.\n",
            "docs/verify/SKILL.md": "# Verify\n",
            ".claude/skills/verify": "->../../docs/verify",
        }
        remote = self.remote("kit", files, config={"check": "true"})
        self.epc("clone", remote, "--dir", "ws", cwd=self.outside)
        ws = self.outside / "ws"
        pinned = json.loads((ws / "epicycle.json").read_text())
        (ws / "epicycle.json").write_text(json.dumps({"repos": pinned["repos"], "version": "main"}))
        workspace = config.load_workspace(ws)
        harness.Harness(workspace, harness.kit_tree(workspace)).write()
        self.assertEqual(
            self.link(ws / ".claude/skills/kit-skill"), "../../main/kit/skills/kit-skill"
        )
        self.assertEqual(
            self.link(ws / ".claude/skills/verify"), "../../main/kit/.claude/skills/verify"
        )
        self.assertEqual(
            self.link(ws / ".claude/agents/kit-agent.md"), "../../main/kit/agents/kit-agent.md"
        )
        self.assertTrue((ws / ".codex/agents/kit-agent.toml").is_file())
        self.assertEqual(
            (ws / harness.GH_SHIM).read_text(), harness.GH_SHIM_TEXT.format(lib="main/kit/lib")
        )
        self.assertFalse((ws / ".epicycle/kit").exists())
        with self.subTest("the gh shim where the checkout holds no code"):
            self.assert_no_gh(ws)

    def test_the_workspace_agents_md_imports_each_repos_agents_md_whether_its_primary_holds_one_or_not(
        self,
    ) -> None:
        ws = self.workspace()
        main = ws / "main" / "app"
        git("rm", "-q", "AGENTS.md", cwd=main)
        git("commit", "-qm", "chore: drop AGENTS.md", cwd=main)
        self.epc("install", cwd=ws)
        self.assertIn("\n@main/app/AGENTS.md\n", (ws / "AGENTS.md").read_text())
        git("revert", "--no-edit", "HEAD", cwd=main)
        workspace = config.load_workspace(ws)
        with mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]):
            stale = harness.Harness(workspace, harness.kit_tree(workspace), dry=True).write().stale
        # The settings gain the returned file's exclude; AGENTS.md stays as it is.
        self.assertEqual([line for line in stale if "claudeMdExcludes" not in line], [])

    def test_the_workspaces_agents_md_imports_no_core_block_beside_a_repo_whose_agents_md_holds_it(
        self,
    ) -> None:
        ws = self.workspace()
        self.epc("repo", "add", self.remote("lib", files={"AGENTS.md": HOLDS_CORE}), cwd=ws)
        agents = (ws / "AGENTS.md").read_text()
        self.assertIn("\n@main/app/AGENTS.md\n@main/lib/AGENTS.md\n", agents)
        self.assertNotIn("core.md", agents)

    def test_the_workspace_keeps_its_core_block(self) -> None:
        ws = self.workspace()
        files = {"AGENTS.md": HOLDS_CORE, "epicycle.json": None}
        self.epc("repo", "add", self.remote("lib", files=files), cwd=ws)
        self.assertIn(CORE_IMPORT, (ws / "AGENTS.md").read_text())

    def test_the_workspaces_agents_md_imports_the_guide_and_note_of_a_repo_without_epicycle_json(
        self,
    ) -> None:
        ws = self.workspace()
        for name, files in (
            ("lib", {}),
            ("web", {"AGENTS.md": None, "CLAUDE.md": "# web\n"}),
            ("docs", {"AGENTS.md": None, "CLAUDE.md": "@AGENTS.md\n"}),
        ):
            files = {"epicycle.json": None, **files}
            self.epc("repo", "add", self.remote(name, files=files), cwd=ws)
        self.assertIn(
            "\n@main/app/AGENTS.md\n"
            "@main/lib/AGENTS.md\n@.notes/conventions/lib.md\n"
            "@main/web/CLAUDE.md\n@.notes/conventions/web.md\n"
            "@main/docs/AGENTS.md\n@.notes/conventions/docs.md\n",
            (ws / "AGENTS.md").read_text(),
        )
        workspace = config.load_workspace(ws)
        with mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]):
            self.assertEqual(
                harness.Harness(workspace, harness.kit_tree(workspace), dry=True).write().stale, []
            )

    def test_the_workspaces_agents_md_imports_no_note_for_a_repo_holding_epicycle_json(
        self,
    ) -> None:
        ws = self.workspace()
        self.epc("repo", "add", self.remote("lib"), cwd=ws)
        added = (ws / "AGENTS.md").read_text()
        shutil.rmtree(ws / "main" / "lib")
        self.epc("install", cwd=ws)
        installed = (ws / "AGENTS.md").read_text()
        for state, agents in (("added", added), ("its primary checkout missing", installed)):
            with self.subTest(state):
                self.assertIn("\n@main/app/AGENTS.md\n@main/lib/AGENTS.md\n", agents)
                self.assertNotIn("@.notes/", agents)

    def test_epc_sync_puts_a_repo_to_use_once_its_default_branch_holds_epicycle_json(
        self,
    ) -> None:
        ws = self.workspace()
        files = {"epicycle.json": None, **OWN_SKILL}
        self.epc("repo", "add", self.remote("lib", files=files), cwd=ws)
        skill = ws / ".claude/skills/own-skill"
        self.assertEqual(self.link(skill), "../../main/lib/.claude/skills/own-skill")
        self.assertIn(
            "\n@main/lib/AGENTS.md\n@.notes/conventions/lib.md\n", (ws / "AGENTS.md").read_text()
        )
        source = self.dir / "lib-source"
        (source / "epicycle.json").write_text(json.dumps({"version": "v0.9.0", "check": "true"}))
        git("add", "epicycle.json", cwd=source)
        git("commit", "-qm", "chore: take epicycle", cwd=source)
        git("push", "-q", self.dir / "lib.git", "main", cwd=source)
        self.epc("sync", cwd=ws)
        agents = (ws / "AGENTS.md").read_text()
        self.assertIn("\n@main/lib/AGENTS.md\n", agents)
        self.assertNotIn("@.notes/", agents)

    def test_epc_sync_drops_the_import_once_an_adopted_repos_primary_holds_the_block(self) -> None:
        ws = self.workspace()
        self.assertIn(CORE_IMPORT, (ws / "AGENTS.md").read_text())
        source = self.dir / "app-source"
        (source / "AGENTS.md").write_text(HOLDS_CORE)
        git(
            "commit",
            "-qam",
            "docs: take the core block",
            cwd=source,
        )
        git("push", "-q", self.dir / "app.git", "main", cwd=source)
        self.epc("sync", cwd=ws)
        self.assertEqual((ws / "main/app/AGENTS.md").read_text(), HOLDS_CORE)
        self.assertNotIn("core.md", (ws / "AGENTS.md").read_text())

    def test_a_second_install_keeps_the_users_text_in_the_workspace_agents_md_and_the_users_entries_in_its_settings(
        self,
    ) -> None:
        ws = self.workspace()
        agents = (ws / "AGENTS.md").read_text()
        self.assertIn("\n@main/app/AGENTS.md\n\n<!-- epicycle:workspace -->\n", agents)
        before, after = "# My workspace\n\nMy  own *text*.\n\n", "\n## Mine\n\n- a note \n"
        (ws / "AGENTS.md").write_text(before + agents + after)
        settings = json.loads((ws / harness.CLAUDE_SETTINGS).read_text())
        settings["permissions"]["allow"] = ["Bash(make test)"]
        settings["hooks"]["PreToolUse"].append(
            {"matcher": "Edit", "hooks": [{"type": "command", "command": "fmt"}]}
        )
        settings["hooks"]["SessionStart"].append(
            {"matcher": "compact", "hooks": [{"type": "command", "command": "my-reminder"}]}
        )
        settings["hooks"]["PreCompact"].append(
            {"matcher": "manual", "hooks": [{"type": "command", "command": "my-notes"}]}
        )
        settings["claudeMdExcludes"].insert(0, "/elsewhere/CLAUDE.md")
        settings["model"] = "my-model"
        (ws / harness.CLAUDE_SETTINGS).write_text(json.dumps(settings, indent=4) + "\n")
        mine = ws / ".claude/skills/mine"
        mine.mkdir()
        editor = ws / ".vscode/settings.json"
        deeper = dict(json.loads(editor.read_text()), **{"git.repositoryScanMaxDepth": 5})
        editor.write_text(json.dumps(deeper))
        self.epc("install", cwd=ws)
        state = snapshot(ws)
        out = self.epc("install", cwd=ws).stdout
        self.assertEqual(snapshot(ws), state)
        self.assertNotIn("settings.json", out)
        self.assertNotIn("config.toml", out)
        for rel in (harness.CLAUDE_SETTINGS, harness.CODEX_HOOKS):
            with self.subTest(rel):
                self.assertEqual(
                    [
                        h["command"]
                        for e in json.loads((ws / rel).read_text())["hooks"]["PreToolUse"]
                        if e["matcher"] == "Bash"
                        for h in e["hooks"]
                    ],
                    [harness.GUARD],
                )
        self.assertEqual((ws / "AGENTS.md").read_text(), before + agents + after)
        self.assertEqual(json.loads((ws / harness.CLAUDE_SETTINGS).read_text()), settings)
        self.assertEqual(
            (ws / harness.CLAUDE_SETTINGS).read_text(), json.dumps(settings, indent=4) + "\n"
        )
        self.assertTrue(mine.is_dir() and not mine.is_symlink())
        self.assertEqual(json.loads(editor.read_text())["git.repositoryScanMaxDepth"], 5)

    def test_the_harness_links_a_primary_checkouts_own_codex_agent_holding_the_kits_header_as_it_links_any_entry(
        self,
    ) -> None:
        header = harness.CODEX_HEADER.format(source="agents/own.md") + 'name = "own"\n'
        ws = self.workspace(
            files={".codex/agents/own.toml": header, ".codex/agents/agent-one.toml": header}
        )
        folder = ws / ".codex/agents"
        self.assertEqual(self.link(folder / "own.toml"), "../../main/app/.codex/agents/own.toml")
        self.assertEqual((folder / "own.toml").read_text(), header)
        self.assertFalse((folder / "agent-one.toml").is_symlink())
        self.assertNotEqual((folder / "agent-one.toml").read_text(), header)
        out = self.epc("install", cwd=ws).stdout
        self.assertIn(
            "epc: .codex/agents/agent-one.toml of the repo app is left out: the kit's takes the name\n",
            out,
        )
        self.assertEqual(self.link(folder / "own.toml"), "../../main/app/.codex/agents/own.toml")

    def test_the_harness_replaces_the_kits_codex_agent_of_a_name_the_kit_dropped_with_the_link_to_a_repos_own(
        self,
    ) -> None:
        ws = self.workspace()
        folder = ws / ".codex/agents"
        (folder / "gone.toml").write_text(
            harness.CODEX_HEADER.format(source="agents/gone.md") + 'name = "gone"\n'
        )
        own = ws / "main/app/.codex/agents/gone.toml"
        own.parent.mkdir(parents=True)
        own.write_text('name = "gone"\n')
        out = self.epc("install", cwd=ws).stdout
        self.assertNotIn("gone.toml", out)
        self.assertEqual(self.link(folder / "gone.toml"), "../../main/app/.codex/agents/gone.toml")

    def test_a_dry_run_names_a_kit_codex_agent_a_repos_own_replaces_in_one_line(self) -> None:
        ws = self.workspace()
        (ws / ".codex/agents/gone.toml").write_text(
            harness.CODEX_HEADER.format(source="agents/gone.md") + 'name = "gone"\n'
        )
        own = ws / "main/app/.codex/agents/gone.toml"
        own.parent.mkdir(parents=True)
        own.write_text('name = "gone"\n')
        workspace = config.load_workspace(ws)
        stale = harness.Harness(workspace, harness.kit_tree(workspace), dry=True).write().stale
        self.assertEqual(
            [line for line in stale if "gone.toml" in line],
            [
                ".codex/agents/gone.toml is a file; the harness replaces it with its link to "
                "../../main/app/.codex/agents/gone.toml"
            ],
        )

    def test_the_harness_keeps_a_file_of_a_link_folder_holding_the_codex_agent_header_as_the_workspaces_own(
        self,
    ) -> None:
        ws = self.workspace()
        mine = ws / ".claude/agents/agent-one.md"
        mine.unlink()
        mine.write_text(harness.CODEX_HEADER.format(source="x"))
        out = self.epc("install", cwd=ws).stdout
        self.assertIn("epc: .claude/agents/agent-one.md ", out)
        self.assertFalse(mine.is_symlink())
        self.assertEqual(mine.read_text(), harness.CODEX_HEADER.format(source="x"))

    def test_epc_guard_judges_a_target_not_yet_created_by_its_nearest_existing_folder(self) -> None:
        ws = self.workspace()
        self.assertEqual(
            self.guard(
                ws, "--cwd", self.outside / "absent" / "deeper", "--", "git stash"
            ).returncode,
            0,
        )
        self.assertEqual(
            self.guard(ws, "--cwd", ws / "main/app/new", "--", "git stash").returncode, 2
        )
        self.assertEqual(
            self.guard(
                ws, "--cwd", ws, "--", f"cd {self.outside / 'absent'} && git stash"
            ).returncode,
            0,
        )

    def test_the_harness_keeps_a_users_link_and_writes_through_no_link(self) -> None:
        ws = self.workspace(
            files=dict(
                OWN_SKILL,
                **{
                    ".claude/settings.json": '{"model": "repo"}\n',
                    "tools/skills/tool/SKILL.md": "# Tool\n",
                    ".gitignore": "*.log\n",
                },
            )
        )
        main = ws / "main" / "app"
        tool = ws / ".agents/skills/tool"
        tool.symlink_to("../../main/app/tools/skills/tool")
        (ws / "mine").mkdir()
        shutil.rmtree(ws / ".claude/skills")
        (ws / ".claude/skills").symlink_to("../mine")
        (ws / "AGENTS.md").unlink()
        (ws / "AGENTS.md").symlink_to("main/app/AGENTS.md")
        (ws / ".gitignore").unlink()
        (ws / ".gitignore").symlink_to("main/app/.gitignore")
        out = self.epc("install", cwd=ws).stdout
        with self.subTest("a link of the user's among the skills"):
            self.assertEqual(os.readlink(tool), "../../main/app/tools/skills/tool")
        with self.subTest("a harness folder that is a link"):
            self.assertEqual(os.readlink(ws / ".claude/skills"), "../mine")
            self.assertIn(
                "epc: .claude/skills is a link; the harness writes nothing under .claude/skills\n",
                out,
            )
            self.assertEqual(list((ws / "mine").iterdir()), [])
        shutil.rmtree(ws / ".claude")
        (ws / ".claude").symlink_to("main/app/.claude")
        before = snapshot(main)
        out = self.epc("install", cwd=ws).stdout
        with self.subTest("nothing written through a link"):
            self.assertEqual(snapshot(main), before)
            self.assertEqual(git("status", "--porcelain", cwd=main), "")
        for rel in ("AGENTS.md", ".gitignore", ".claude"):
            with self.subTest(f"{rel} is a link"):
                self.assertTrue((ws / rel).is_symlink())
                self.assertIn(f"epc: {rel} is a link", out)

    def test_epc_sync_replaces_the_kits_guard_hook_of_another_form_and_asks_to_approve_it(
        self,
    ) -> None:
        other = (
            'command -v epc >/dev/null 2>&1 || { echo "epc guard: epc is missing from PATH; '
            'install it: pipx install epicycle" >&2; exit 2; }; exec epc guard'
        )

        def entry(*commands: str, matcher: str = "Bash") -> dict[str, object]:
            hooks = [{"type": "command", "command": command} for command in commands]
            return {"matcher": matcher, "hooks": hooks}

        mine = [entry("epc guard"), entry("fmt", matcher="Edit")]
        ws = self.workspace()
        paths = [ws / rel for rel in (harness.CLAUDE_SETTINGS, harness.CODEX_HOOKS)]
        written = [path.read_text() for path in paths]
        for name, before, after in (
            ("in its place", [entry("fmt", other), *mine], [entry("fmt", harness.GUARD), *mine]),
            (
                "beside the current one",
                [entry(other), *mine, entry(harness.GUARD), entry("fmt", other)],
                [*mine, entry(harness.GUARD), entry("fmt")],
            ),
        ):
            with self.subTest(name):
                for path, text in zip(paths, written):
                    data = json.loads(text)
                    data["hooks"]["PreToolUse"] = before
                    path.write_text(json.dumps(data, indent=2) + "\n")
                out = self.epc("sync", cwd=ws).stdout
                self.assertIn("`/hooks`", out)
                for path, text in zip(paths, written):
                    data = json.loads(text)
                    data["hooks"]["PreToolUse"] = after
                    self.assertEqual(json.loads(path.read_text()), data)
                state = [(path.read_text(), path.stat().st_mtime_ns) for path in paths]
                out = self.epc("sync", cwd=ws).stdout
                self.assertNotIn("`/hooks`", out)
                self.assertEqual(
                    [(path.read_text(), path.stat().st_mtime_ns) for path in paths], state
                )

    def test_epc_sync_sets_the_workspace_block_off_from_its_markers_by_blank_lines(self) -> None:
        ws = self.workspace()
        marker = "<!-- epicycle:workspace -->"
        agents = (ws / "AGENTS.md").read_text()
        head, _, rest = agents.partition(marker + "\n\n")
        body, _, tail = rest.rpartition("\n\n" + marker)
        self.assertTrue(body)
        (ws / "AGENTS.md").write_text(f"{head}{marker}\n{body}\n{marker}{tail}")
        self.epc("sync", cwd=ws)
        self.assertEqual((ws / "AGENTS.md").read_text(), agents)

    def test_the_workspace_block_leaves_out_an_import_the_users_text_holds(self) -> None:
        ws = self.workspace()
        agents = (ws / "AGENTS.md").read_text()
        (ws / "AGENTS.md").write_text("# Mine\n\n@main/app/AGENTS.md\n\n" + agents)
        self.epc("install", cwd=ws)
        text = (ws / "AGENTS.md").read_text()
        self.assertEqual(text.count("@main/app/AGENTS.md"), 1)
        self.assertTrue(
            text.startswith("# Mine\n\n@main/app/AGENTS.md\n\n<!-- epicycle:workspace -->")
        )

    def test_a_fresh_workspace_asks_before_config_edits_hides_tasks_and_imports_the_core_block(
        self,
    ) -> None:
        ws = self.workspace(files={"AGENTS.md": HOLDS_VERIFY})
        ask = json.loads((ws / harness.CLAUDE_SETTINGS).read_text())["permissions"]["ask"]
        with self.subTest(
            "asks before an edit of the kit's files and the agent settings, and before the command that adds a repo"
        ):
            self.assertEqual(
                ask,
                [
                    "Edit(/.epicycle/**)",
                    "Edit(/epicycle.json)",
                    "Edit(/**/epicycle.json)",
                    "Edit(/.claude/settings.json)",
                    "Edit(/.claude/settings.local.json)",
                    "Edit(/.codex/hooks.json)",
                    "Edit(/.claude/shims/gh)",
                    "Bash(epc repo add:*)",
                ],
            )
        for rel in (".ignore", ".gitignore"):
            with self.subTest(f"{rel} hides tasks"):
                self.assertIn(".tasks/", (ws / rel).read_text().splitlines())
        with self.subTest("the editor's settings hide tasks"):
            vscode = json.loads((ws / ".vscode/settings.json").read_text())
            self.assertIn(".tasks", vscode["git.repositoryScanIgnoredFolders"])
            self.assertEqual(vscode["git.repositoryScanMaxDepth"], 3)
        with self.subTest("AGENTS.md imports the core block"):
            self.assertIn(f"\n{CORE_IMPORT}\n@main/app/AGENTS.md\n", (ws / "AGENTS.md").read_text())
            self.assertTrue((ws / CORE_IMPORT[1:]).is_file())

    def test_epc_doctor_names_a_removed_ask_entry_and_a_stale_exclude_which_epc_install_repairs(
        self,
    ) -> None:
        ws = self.workspace()
        path = ws / harness.CLAUDE_SETTINGS
        settings = json.loads(path.read_text())
        entry = "Edit(/**/epicycle.json)"
        settings["permissions"]["ask"].remove(entry)
        excludes = settings["claudeMdExcludes"]
        stale = f"{ws}/main/gone/CLAUDE.md"
        # The kit writes neither form.
        mine = [f"{ws}/main/*/CLAUDE.md", f"{ws}/main/app/AGENTS.md"]
        settings["claudeMdExcludes"] = [stale, *mine, *excludes]
        path.write_text(json.dumps(settings))
        doctor = run(sys.executable, "-B", EPC, "doctor", cwd=ws, env=self.env, check=False)
        self.assertIn(
            f".claude/settings.json lacks the permissions.ask entry {entry}; "
            "run `epc install` at the workspace root",
            doctor.stderr,
        )
        self.assertIn(f"claudeMdExcludes entry {stale}; ", doctor.stderr)
        for path_kept in mine:
            self.assertNotIn(f"{path_kept}; ", doctor.stderr)
        self.epc("install", cwd=ws)
        settings = json.loads(path.read_text())
        self.assertIn(entry, settings["permissions"]["ask"])
        self.assertEqual(settings["claudeMdExcludes"], [*mine, *excludes])

    def test_the_harness_writes_the_gh_shim_and_the_session_hooks_and_instruction_excludes(
        self,
    ) -> None:
        ws = self.workspace()
        shim = ws / harness.GH_SHIM
        self.assertEqual(shim.read_text(), harness.GH_SHIM_TEXT.format(lib=".epicycle/kit/lib"))
        self.assertTrue(os.access(shim, os.X_OK))
        settings = json.loads((ws / harness.CLAUDE_SETTINGS).read_text())
        hooks = [
            (event, entry.get("matcher"), hook["command"])
            for event in ("SessionStart", "PreCompact")
            for entry in settings["hooks"][event]
            for hook in entry["hooks"]
        ]
        self.assertEqual(
            hooks,
            [
                ("SessionStart", None, harness.ENV_HOOK),
                ("SessionStart", "compact", harness.COMPACT_HOOK),
                ("PreCompact", None, harness.COMPACTING_HOOK),
            ],
        )
        self.assertEqual(
            settings["claudeMdExcludes"],
            harness.instruction_excludes(layout.read_workspace(ws))[0],
        )
        exports = self.dir / "session.env"
        for app in ({}, {"EPICYCLE_APP": "1", "EPICYCLE_APP_KEY": "key"}):
            with self.subTest(app=bool(app)):
                exports.write_text("")
                env = dict(self.env, CLAUDE_ENV_FILE=str(exports), **app)
                run("sh", "-c", hooks[0][2], cwd=ws, env=env)
                read = run(
                    "sh",
                    "-c",
                    '. "$CLAUDE_ENV_FILE"; printf "%s\\n%s\\n" "$EPICYCLE_AGENT" "$PATH"',
                    cwd=ws,
                    env=env,
                ).stdout.splitlines()
                self.assertEqual(read[0], "1")
                self.assertEqual(read[1].split(os.pathsep)[0], str(shim.parent))
        with self.subTest("a failing epc does not stop a compaction"):
            failing = self.dir / "failing"
            failing.mkdir()
            (failing / "epc").write_text("#!/bin/sh\nexit 2\n")
            (failing / "epc").chmod(0o755)
            path = f"{failing}{os.pathsep}{self.env['PATH']}"
            run("sh", "-c", hooks[2][2], cwd=ws, env=dict(self.env, PATH=path))
        doctor = run(sys.executable, "-B", EPC, "doctor", cwd=ws, env=self.env, check=False)
        self.assertNotIn(".claude/", doctor.stdout + doctor.stderr)
        shim.chmod(0o644)
        doctor = run(sys.executable, "-B", EPC, "doctor", cwd=ws, env=self.env, check=False)
        self.assertIn(".claude/shims/gh lacks its executable mode", doctor.stdout + doctor.stderr)

    def test_epc_agent_compacted_prints_one_short_line_outside_a_workspace_and_writes_nothing(
        self,
    ) -> None:
        state = snapshot(self.outside)
        lines = self.epc("agent", "compacted", cwd=self.outside).stdout.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertLessEqual(len(lines[0].split()), 30)
        self.assertIn("`epc next`", lines[0])
        self.assertEqual(snapshot(self.outside), state)

    def test_epc_agent_compacting_prints_one_short_line_outside_a_workspace_and_writes_nothing(
        self,
    ) -> None:
        state = snapshot(self.outside)
        lines = self.epc("agent", "compacting", cwd=self.outside).stdout.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertLessEqual(len(lines[0].split()), 60)
        self.assertEqual(snapshot(self.outside), state)

    def test_epc_install_downloads_while_another_command_holds_the_workspace_then_waits_to_pin(
        self,
    ) -> None:
        ws = self.workspace()
        folder = ws / ".epicycle" / "v0.10.0"
        for where in (ws, update_worktree(ws / "main" / "app")):

            def pin(where: Path = where) -> str:
                return json.loads((where / "epicycle.json").read_text())["version"]

            def holder() -> None:
                self.assertTrue((folder / "bin" / "epc").is_file())
                self.assertEqual(pin(), "v0.9.0")
                # As a sync deletes a version folder that nothing pins yet.
                shutil.rmtree(folder)

            with self.subTest(where=where.name):
                installed = overtaken(
                    ("install", "v0.10.0"), self.env, where, "workspace", str(ws), holder
                )
                self.assertEqual(installed.returncode, 0, installed.stderr)
                self.assertEqual(pin(), "v0.10.0")
                self.assertTrue((folder / "bin" / "epc").is_file())
            shutil.rmtree(folder)

    def test_epc_install_at_the_pin_refuses_where_another_command_moved_it_meanwhile(self) -> None:
        app = self.workspace() / "main" / "app"
        ws, path = app.parent.parent, app / "epicycle.json"
        pinned = path.read_text()
        moved = dict(json.loads(pinned), version="v0.10.0")

        def move() -> None:
            path.write_text(json.dumps(moved))

        with self.subTest("a version given equal to the pin"):
            refused = overtaken(("install", "v0.9.0"), self.env, app, "workspace", str(ws), move)
            self.assertEqual(refused.returncode, 1, refused.stdout)
            self.assertIn("from v0.9.0 to v0.10.0", refused.stderr)
            self.assertEqual(json.loads(path.read_text()), moved)
        path.write_text(pinned)
        with self.subTest("ahead of the hand-over to the other version's epc"):
            (ws / ".epicycle" / "v0.9.0" / "lib" / "epicycle" / "other.py").write_text("")
            placed = launcher.workspace_release

            def moving(*args: Any) -> Path:
                move()
                return placed(*args)

            with (
                mock.patch.dict(os.environ, self.env, clear=True),
                mock.patch.object(launcher, "workspace_release", moving),
                self.assertRaisesRegex(Failure, "from v0.9.0 to v0.10.0"),
            ):
                install.install(app)
            self.assertEqual(json.loads(path.read_text()), moved)

    def test_epc_install_in_a_checkout_pins_beside_a_change_made_while_it_waited(self) -> None:
        ws = self.workspace()
        app = update_worktree(ws / "main" / "app")
        path = app / "epicycle.json"
        changed = dict(json.loads(path.read_text()), check="make check")
        installed = overtaken(
            ("install", "v0.10.0"),
            self.env,
            app,
            "workspace",
            str(ws),
            lambda: path.write_text(json.dumps(changed)),
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(
            json.loads(path.read_text()),
            dict(changed, version="v0.10.0"),
        )

    def test_with_a_cache_that_takes_no_lock_a_new_workspace_and_the_harness_are_written_and_a_listed_repo_or_pin_is_refused(
        self,
    ) -> None:
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache folder would go\n")
        self.env["EPICYCLE_CACHE"] = str(blocked)
        pinned = json.dumps({"version": "v0.10.0", "check": "true"})
        ws = self.workspace({"epicycle.json": pinned})
        (ws / "AGENTS.md").unlink()
        self.assertIn(str(blocked), self.epc("install", cwd=ws).stderr)
        self.assertTrue((ws / "AGENTS.md").is_file())
        # Nothing to delete needs no lock.
        self.epc("sync", cwd=ws)
        unused = ws / ".epicycle" / "v0.8.0"
        unused.mkdir()
        lib = self.remote("lib")
        for where, *args in (
            (ws, "repo", "add", lib),
            (ws, "install", "v0.9.0"),
            (update_worktree(ws / "main" / "app"), "install", "v0.9.0"),
            (ws, "sync"),
        ):
            before = (where / "epicycle.json").read_text()
            with self.subTest(args=args, where=where.name):
                refused = run(
                    sys.executable, "-B", EPC, *args, cwd=where, env=self.env, check=False
                )
                self.assertEqual(refused.returncode, 1, refused.stdout)
                self.assertIn(f"allow writes to {blocked}", refused.stderr)
                self.assertEqual((where / "epicycle.json").read_text(), before)
        self.assertFalse((ws / "main" / "lib").exists())
        self.assertTrue(unused.is_dir())


def agent_parts(text: str) -> tuple[str, str, str]:
    _, front, body = text.split("---\n", 2)
    fields = dict(line.split(": ", 1) for line in front.splitlines())
    return fields["name"], fields["description"], body.strip("\n") + "\n"


def matches(pattern: str, path: str) -> bool:
    """Whether the glob pattern names path: `*` stays within a folder name, `\\x` is literal."""
    tokens = re.findall(r"\\.|.", pattern)
    regex = "".join(
        "[^/]*" if token == "*" else re.escape(token.removeprefix("\\")) for token in tokens
    )
    return re.fullmatch(regex, path) is not None


class InstructionExcludesTest(unittest.TestCase):
    def test_the_excludes_name_each_second_copy_of_an_imported_repos_instructions(self) -> None:
        # A root holding a glob's characters.
        root = Path(tempfile.mkdtemp(dir=TMP, prefix="ws (1) [a]*."))
        primaries = {
            "app": {"AGENTS.md": "# app\n", "CLAUDE.md": "@AGENTS.md\n"},
            "lone": {"AGENTS.md": "# lone\n"},
            "old": {"CLAUDE.md": "# old\n"},
            "own": {"AGENTS.md": "# own\n", "CLAUDE.md": "@AGENTS.md\nMore.\n"},
        }
        for repo, files in primaries.items():
            (root / "main" / repo).mkdir(parents=True)
            for name, text in files.items():
                (root / "main" / repo / name).write_text(text)
        (root / "main/linked").mkdir()
        (root / "main/linked/AGENTS.md").write_text("# linked\n")
        (root / "main/linked/CLAUDE.md").symlink_to("AGENTS.md")
        workspace = layout.Workspace(root, dict.fromkeys([*primaries, "linked", "absent"], {}))
        excludes, _ = harness.instruction_excludes(workspace)
        cases = {
            "main/app/CLAUDE.md": True,
            ".tasks/feat/topic/app-7.2/app/CLAUDE.md": True,
            ".tasks/fix/later-branch/app-7.2/app/CLAUDE.md": True,
            ".tasks/feat/topic/lone-7.2/app/CLAUDE.md": True,  # a peer beside another repo's task
            ".tasks/feat/topic/lone-7.2/lone/AGENTS.md": True,
            ".tasks/feat/topic/old-7.2/old/CLAUDE.md": True,
            # A link to AGENTS.md is a copy, but in the primary it leads to the import.
            ".tasks/feat/topic/linked-7.2/linked/CLAUDE.md": True,
            "main/linked/CLAUDE.md": False,
            # The workspace's AGENTS.md imports these.
            "main/app/AGENTS.md": False,
            "main/lone/AGENTS.md": False,
            "main/old/CLAUDE.md": False,
            # A CLAUDE.md with text of its own is no copy.
            "main/own/CLAUDE.md": False,
            ".tasks/feat/topic/own-7.2/own/CLAUDE.md": False,
            "feat/topic/app/CLAUDE.md": False,
            ".tasks/feat/topic/app-7.2/app/AGENTS.md": False,
            "CLAUDE.md": False,
            "AGENTS.md": False,
            "main/app/packages/x/CLAUDE.md": False,
            "main/app/app/CLAUDE.md": False,
            "main/app/packages/app/CLAUDE.md": False,
            ".tasks/feat/topic/app-7.2/app/app/CLAUDE.md": False,
            ".tasks/feat/topic/app-7.2/app/packages/app/CLAUDE.md": False,
            "main/other/CLAUDE.md": False,
            "main/absent/CLAUDE.md": False,
        }
        for rel, excluded in cases.items():
            with self.subTest(rel):
                path = f"{root.as_posix()}/{rel}"
                self.assertEqual(any(matches(p, path) for p in excludes), excluded)

    def test_no_exclude_is_wanted_where_a_link_keeps_the_imports_out_of_the_workspaces_files(
        self,
    ) -> None:
        for name, target, wanted in (
            ("AGENTS.md", "mine.md", False),
            ("CLAUDE.md", "mine.md", False),
            ("CLAUDE.md", "AGENTS.md", True),
        ):
            with self.subTest(f"{name} -> {target}"):
                root = Path(tempfile.mkdtemp(dir=TMP))
                (root / "main/app").mkdir(parents=True)
                (root / "main/app/AGENTS.md").write_text("# app\n")
                (root / name).symlink_to(target)
                excludes, _ = harness.instruction_excludes(layout.Workspace(root, {"app": {}}))
                self.assertEqual(bool(excludes), wanted)


class CodexAgentTest(unittest.TestCase):
    def test_a_kit_agents_codex_agent_holds_its_name_description_and_body_as_developer_instructions(
        self,
    ) -> None:
        for agent in (
            FIXTURES / "kit/agents/agent-one.md",
            FIXTURES / "kit/agents/agent-two.md",
            FIXTURES / "kit-update/agents/agent-one.md",
        ):
            with self.subTest(agent=agent.relative_to(FIXTURES)):
                text = harness.codex_agent(
                    f"agents/{agent.name}",
                    agent.read_text(),
                    f".epicycle/v0.9.0/agents/{agent.name}",
                )
                self.assertTrue(
                    text.startswith(f"# Written by epc from .epicycle/v0.9.0/agents/{agent.name};"),
                    text,
                )
                name, description, body = agent_parts(agent.read_text())
                self.assertEqual(
                    tomllib.loads(text),
                    {"name": name, "description": description, "developer_instructions": body},
                )

    def test_a_kit_agent_whose_name_or_description_is_quoted_or_a_block_scalar_is_refused(
        self,
    ) -> None:
        plain = (FIXTURES / "kit/agents/agent-two.md").read_text()
        for edited, named in (
            (plain.replace("name: agent-two", "name: 'agent-two'"), "name"),
            (plain.replace("description: Fixture", 'description: "Fixture'), "description"),
            (
                plain.replace("description: Fixture agent agent-two.", "description: >\n  Folded."),
                "description",
            ),
            (
                plain.replace("description: Fixture agent agent-two.", "description: |"),
                "description",
            ),
        ):
            with self.subTest(edited=edited):
                with self.assertRaises(harness.Failure) as raised:
                    harness.codex_agent("agents/agent-two.md", edited, "agents/agent-two.md")
                self.assertIn(
                    f"agents/agent-two.md: its front matter's {named} must be a plain value",
                    str(raised.exception),
                )


if __name__ == "__main__":
    unittest.main()
