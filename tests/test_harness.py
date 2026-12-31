"""The workspace as the agent harness (lib/epicycle/harness.py) and `epc guard`."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from kit import ENV
from kit import ROOT
from kit import git
from kit import guard_input
from kit import release_epc
from kit import run
from kit import snapshot
from kit import tree
from kit import workspace
from kit import write_harness

from epicycle import config
from epicycle import harness
from epicycle import launcher
from epicycle import layout

LAUNCHER = f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); from epicycle import launch; sys.exit(launch())"


TMP: Path
EPC: Path


def setUpModule() -> None:
    global TMP, EPC
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-harness-test.")).resolve()
    EPC = release_epc(TMP, "v0.9.0")


def tearDownModule() -> None:
    shutil.rmtree(TMP)


MARKER = "<!-- epicycle:workspace -->"
RULES = (ROOT / harness.RULES).read_text()
OWN_SKILL = {".claude/skills/own-skill/SKILL.md": "# Own skill\n"}
OWN_AGENT = {".claude/agents/own.md": "# Own agent\n"}


class HarnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = dict(
            ENV,
            EPICYCLE_CACHE=str(self.dir / "cache"),
        )
        # A harness made in this process is the release's too.
        kit = mock.patch.object(launcher, "KIT", EPC.parent.parent)
        kit.start()
        self.addCleanup(kit.stop)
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
        config = config or {"check": "true"}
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

    def guard(self, ws: Path, command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        return self.piped(["epc", "guard"], ws, guard_input(command, cwd))

    def test_the_guards_hook_has_a_time_limit_and_blocks_when_it_fails(self) -> None:
        settings = json.loads((self.workspace() / harness.CLAUDE_SETTINGS).read_text())
        (entry,) = settings["hooks"]["PreToolUse"]
        self.assertEqual(entry["matcher"], "Bash")
        self.assertEqual(
            entry["hooks"],
            [{"type": "command", "command": harness.GUARD, "timeout": 60, "onFailure": "block"}],
        )

    def hook(self, ws: Path, command: str, cwd: str | Path) -> subprocess.CompletedProcess[str]:
        settings = json.loads((ws / harness.CLAUDE_SETTINGS).read_text())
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
        blocked = self.hook(ws, "cd feat/x/app && git stash", ws)
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        self.assertIn("Blocked by epc guard: git stash ", blocked.stderr)
        self.assertEqual(
            self.hook(ws, "cd .tasks/feat/x/1/app && git rebase main", ws).returncode, 0
        )
        self.assertEqual(self.hook(ws, "cd feat/x/app && git rebase main", ws).returncode, 2)
        self.assertEqual(self.hook(ws, "git -C main/app rebase main", ws).returncode, 2)

    def launched_guard(self, ws: Path, command: str) -> subprocess.CompletedProcess[str]:
        return self.piped(
            [sys.executable, "-B", "-c", LAUNCHER, "guard"],
            ws,
            guard_input(command, ws / "main" / "app"),
        )

    def test_the_guards_rules_hold_where_the_workspaces_config_cannot_be_read_or_has_an_unknown_field(
        self,
    ) -> None:
        ws = self.workspace()
        config = json.loads((ws / "epicycle.json").read_text())
        for text, warns in (
            ("{", True),
            ("", True),
            (json.dumps(dict(config, future=True)), False),
        ):
            with self.subTest(text):
                (ws / "epicycle.json").unlink()
                if text:
                    (ws / "epicycle.json").write_text(text)
                else:
                    (ws / "epicycle.json").symlink_to("absent.json")
                for command in ("git stash", "git commit -m x", "git switch -c y"):
                    blocked = self.launched_guard(ws, command)
                    self.assertEqual(blocked.returncode, 2, blocked.stderr)
                passed = self.launched_guard(ws, "git status")
                self.assertEqual(passed.returncode, 0, passed.stderr)
                self.assertEqual(str(ws / "epicycle.json") in passed.stderr, warns)
                self.assertEqual(len(passed.stderr.splitlines()), int(warns))

    def test_the_guard_judges_a_target_in_another_workspace_whose_config_cannot_be_read(
        self,
    ) -> None:
        ws = self.workspace()
        other = self.outside / "other"
        (other / "main" / "app").mkdir(parents=True)
        (other / "epicycle.json").write_text("{")
        command = f"cd {other} && {{}} && cd {other / 'main' / 'app'} && {{}}"
        passed = self.launched_guard(ws, command.replace("{}", "git status"))
        self.assertEqual(passed.returncode, 0, passed.stderr)
        self.assertEqual(len(passed.stderr.splitlines()), 1)
        blocked = self.launched_guard(ws, command.format("git status", "git stash"))
        self.assertEqual(blocked.returncode, 2, blocked.stderr)

    def test_epc_guard_blocks_a_command_when_its_kits_guard_module_raises_at_import(self) -> None:
        ws = self.workspace()
        kit = release_epc(self.dir).parent.parent
        (kit / "lib" / "epicycle" / "guard.py").write_text('raise RuntimeError("a broken guard")\n')
        code = LAUNCHER.replace(str(ROOT / "lib"), str(kit / "lib"))
        result = self.piped(
            [sys.executable, "-B", "-c", code, "guard"], ws, guard_input("git status", ws)
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("RuntimeError: a broken guard", result.stderr)

    def test_a_fresh_workspace_links_the_kits_and_the_repos_skills_and_agents(self) -> None:
        taken = {".claude/agents/agent-one.md": "# Own agent-one\n"}
        ws = self.workspace(files={**OWN_SKILL, **OWN_AGENT, **taken})
        with self.subTest("the kit's skills"):
            self.assertEqual(
                sorted(p.name for p in (ws / ".claude/skills").iterdir()),
                ["own-skill", "skill-one", "skill-three", "skill-two"],
            )
            self.assertEqual(
                self.link(ws / ".claude/skills/skill-one"),
                "../../.epicycle/kit/skills/skill-one",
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
        with self.subTest("the repo's own agent"):
            self.assertEqual(
                self.link(ws / ".claude/agents/own.md"), "../../main/app/.claude/agents/own.md"
            )
        with self.subTest("a repo's agent of a kit agent's name is left out"):
            self.assertIn(
                "epc: left out .claude/agents/agent-one.md of the repo app", self.write(ws)
            )
            self.assertEqual(
                self.link(ws / ".claude/agents/agent-one.md"),
                "../../.epicycle/kit/agents/agent-one.md",
            )

    def test_epc_sync_fills_the_kits_copy_leads_every_link_there_and_writes_nothing_again(
        self,
    ) -> None:
        ws = self.workspace()
        copy = ws / ".epicycle/kit"
        shutil.rmtree(copy)
        self.epc("sync", cwd=ws)
        kit = tree(EPC.parent.parent)
        wanted = {
            path: held
            for path, held in kit.items()
            if path.startswith(("skills/", "agents/", "lib/"))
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
        # Each sync writes its own number in its lock file.
        before = snapshot(ws / ".epicycle")
        self.assertNotIn("wrote the harness", self.epc("sync", cwd=ws).stdout)
        after = snapshot(ws / ".epicycle")
        del before["sync.lock"], after["sync.lock"]
        self.assertEqual(after, before)

    def test_the_harness_removes_a_link_to_an_entry_its_copy_lacks_and_keeps_the_users_links(
        self,
    ) -> None:
        ws = self.workspace()
        skills, trial = ws / ".claude/skills", ws / "feat/x/kit"
        for path in ("skills/trial/SKILL.md", "skills/skill-one/SKILL.md"):
            (trial / path).parent.mkdir(parents=True, exist_ok=True)
            (trial / path).write_text("")
        (skills / "gone").symlink_to("../../.epicycle/kit/skills/gone")
        own = {
            "mine": "../../.epicycle/mine/skills/mine",
            "trial": "../../feat/x/kit/skills/trial",
            "skill-one": "../../feat/x/kit/skills/skill-one",
            "skill-two": "../../.notes/missing",
        }
        for name, target in own.items():
            (skills / name).unlink(missing_ok=True)
            (skills / name).symlink_to(target)
        out = self.write(ws)
        self.assertFalse((skills / "gone").is_symlink())
        self.assertEqual({name: os.readlink(skills / name) for name in own}, own)
        for name in ("skill-one", "skill-two"):
            self.assertIn(f"epc: .claude/skills/{name} ", out)

    def write(self, ws: Path) -> str:
        """Writes the harness of ws; returns the output."""
        return write_harness(ws, launcher.KIT / "bin/epc", self.env)

    def written(self, ws: Path, dry: bool = False) -> harness.Harness:
        """The harness of ws, written in this process."""
        workspace = config.load_workspace(ws)
        with mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]):
            return harness.Harness(workspace, dry=dry).write()

    def test_a_file_of_the_users_that_cannot_be_read_leaves_the_guards_hook_and_the_shim_written(
        self,
    ) -> None:
        ws = self.workspace()
        settings, shim = ws / harness.CLAUDE_SETTINGS, ws / harness.GH_SHIM
        held = settings.read_text(), shim.read_text()
        settings.unlink()
        shim.unlink()
        (ws / ".ignore").write_bytes(b"\xff\n")
        result = run(sys.executable, "-B", EPC, "sync", cwd=ws, env=self.env, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertRegex(result.stderr, r"\Aepc sync: .*\.ignore .*\n\Z")
        self.assertEqual((settings.read_text(), shim.read_text()), held)

    def test_epc_sync_removes_the_links_to_the_skills_of_a_repo_that_left_the_config(self) -> None:
        ws = self.workspace(files={**OWN_SKILL, **OWN_AGENT})
        config = json.loads((ws / "epicycle.json").read_text())
        (ws / "epicycle.json").write_text(json.dumps({**config, "repos": {}}))
        self.epc("sync", cwd=ws)
        self.assertTrue((ws / "main/app").is_dir())
        self.assertFalse((ws / ".claude/skills/own-skill").is_symlink())
        self.assertFalse((ws / ".claude/agents/own.md").is_symlink())
        self.link(ws / ".claude/skills/skill-one")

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
        source = EPC.parent.parent / rel
        self.addCleanup(source.chmod, source.stat().st_mode)
        source.chmod(0o755)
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
        self.assertEqual(sorted(p.name for p in (ws / ".epicycle").iterdir()), ["kit", "shims"])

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

    def test_what_keeps_the_gh_shim_from_its_place_fails_sync_and_doctor(self) -> None:
        ws = self.workspace()
        elsewhere = self.dir / "elsewhere"
        for name, linked in (
            (".epicycle", True),
            (".epicycle/shims", True),
            (".epicycle/shims", False),
            (harness.GH_SHIM, True),
        ):
            with self.subTest(name, linked=linked):
                path = ws / name
                path.rename(elsewhere)
                if linked:
                    path.symlink_to(elsewhere)
                else:
                    path.write_text("")
                for command in ("sync", "doctor"):
                    result = run(
                        sys.executable, "-B", EPC, command, cwd=ws, env=self.env, check=False
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(
                        f"{name} is a {'link' if linked else 'file'}", result.stdout + result.stderr
                    )
                path.unlink()
                elsewhere.rename(path)
        self.epc("sync", cwd=ws)

    def shim(self, ws: Path) -> subprocess.CompletedProcess[str]:
        """Runs the gh shim of ws ahead of a gh that prints its arguments and exits 7,
        with another package epicycle on Python's path and a module pathlib beside the shim."""
        tools, other = self.dir / "tools", self.dir / "other"
        tools.mkdir(exist_ok=True)
        (tools / "gh").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 7\n')
        (tools / "gh").chmod(0o755)
        (other / "epicycle").mkdir(parents=True, exist_ok=True)
        (other / "epicycle/__init__.py").write_text("def python_refusal(): return None\n")
        (other / "epicycle/shim.py").write_text("def gh(args, shim): print('other')\n")
        path = f"{tools}{os.pathsep}{self.env['PATH']}"
        env = dict(self.env, PATH=path, PYTHONPATH=str(other))
        (ws / harness.GH_SHIM).with_name("pathlib.py").write_text("raise SystemExit(3)\n")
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
        copy = ws / ".epicycle/kit"

        def assert_passed() -> None:
            result = self.shim(ws)
            self.assertEqual(
                (result.returncode, result.stdout), (7, "pr\nlist\n--search\ntwo words\n")
            )

        assert_passed()
        with self.subTest("a sync cut short leaves the former copy whole"):
            (copy / "release").write_text("v0.1.0\n")
            before = tree(copy)
            workspace = config.load_workspace(ws)
            with (
                mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]),
                mock.patch.object(harness, "compile_library", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                harness.Harness(workspace).write()
            self.assertEqual(tree(copy), before)
            assert_passed()
        for name in ("shim.py", "__init__.py"):
            with self.subTest(f"a copy without {name}"):
                (copy / "lib/epicycle" / name).rename(self.dir / name)
                self.assert_no_gh(ws)
                (self.dir / name).rename(copy / "lib/epicycle" / name)
        shutil.rmtree(copy)
        self.assert_no_gh(ws)
        self.epc("sync", cwd=ws)
        assert_passed()

    def test_a_first_write_that_fails_in_epicycles_folder_leaves_the_guards_hook(self) -> None:
        for mode in (0o555, 0o000):
            with self.subTest(oct(mode)):
                folder = self.outside / f"ws-{mode}"
                (folder / ".epicycle").mkdir(parents=True)
                (folder / "epicycle.json").write_text('{"repos": {}}')
                (folder / ".epicycle").chmod(mode)
                self.addCleanup((folder / ".epicycle").chmod, 0o755)
                result = run(
                    sys.executable, "-B", EPC, "sync", cwd=folder, env=self.env, check=False
                )
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(".epicycle", result.stderr)
                settings = json.loads((folder / harness.CLAUDE_SETTINGS).read_text())
                self.assertIn("PreToolUse", settings["hooks"])

    def test_a_copy_of_the_kit_that_fails_leaves_the_gh_shim_and_the_guards_hook(self) -> None:
        ws = self.workspace()
        written = [ws / harness.GH_SHIM, ws / harness.CLAUDE_SETTINGS, ws / "AGENTS.md"]
        held = [path.read_text() for path in written]
        for path in written:
            path.unlink()
        (ws / ".epicycle/kit/release").write_text("v0.1.0\n")
        with mock.patch.object(harness, "compile_library", side_effect=OSError("full")):
            (refusal,) = self.written(ws).refused
        self.assertIn("cannot replace", refusal)
        self.assertEqual([path.read_text() for path in written], held)

    def test_a_skill_name_two_repos_share_is_left_out_of_the_workspaces_links(self) -> None:
        folder = self.outside / "ws"
        folder.mkdir()
        shared = {
            ".claude/skills/shared/SKILL.md": "# Shared\n",
            ".claude/skills/verify/SKILL.md": "# Verify\n",
        }
        for name, files in (("app", dict(shared, **OWN_SKILL)), ("lib", shared)):
            run("git", "clone", "-q", self.remote(name, files), folder / name, cwd=self.dir)
        out = self.epc("convert", cwd=folder).stdout
        self.assertRegex(out, r"(?m)^epc: left out \.claude/skills/shared, .*: app, lib$")
        self.assertFalse((folder / ".claude/skills/shared").exists())
        self.assertNotIn(".claude/skills/verify", out)
        self.assertFalse((folder / ".claude/skills/verify").is_symlink())
        self.assertEqual(
            self.link(folder / ".claude/skills/own-skill"),
            "../../main/app/.claude/skills/own-skill",
        )
        self.assertIn("skill-one", os.listdir(folder / ".claude/skills"))

    def test_epc_sync_of_a_newer_epc_replaces_the_kits_copy_updates_the_links_and_leaves_each_repos_config(
        self,
    ) -> None:
        ws = self.workspace(files=OWN_SKILL)
        repo_config = (ws / "main" / "app" / "epicycle.json").read_bytes()
        newer = release_epc(self.dir)
        shutil.rmtree(newer.parent.parent / "skills" / "skill-three")
        run(newer, "sync", cwd=ws, env=self.env)
        self.assertEqual((ws / ".epicycle/kit/release").read_text(), "v0.10.0\n")
        self.assertEqual(
            sorted(p.name for p in (ws / ".claude/skills").iterdir()),
            ["own-skill", "skill-one", "skill-two"],
        )
        self.assertEqual((ws / "main" / "app" / "epicycle.json").read_bytes(), repo_config)

    def test_the_harness_leads_to_a_link_to_a_kit_that_is_a_checkout_and_to_a_copy_of_a_release(
        self,
    ) -> None:
        files = {
            "skills/kit-skill/SKILL.md": "# Kit skill\n",
            "agents/kit-agent.md": "---\nname: kit-agent\ndescription: The kit's agent.\n---\n\nWork.\n",
            harness.RULES: "The kit's rules.\n",
            "docs/verify/SKILL.md": "# Verify\n",
            ".claude/skills/verify": "->../../docs/verify",
        }
        self.epc("clone", self.remote("kit", files), "--dir", "ws", cwd=self.outside)
        ws, release = self.outside / "ws", launcher.KIT
        copy, elsewhere = ws / ".epicycle/kit", self.dir / "kit-source"
        skill, agent = ws / ".claude/skills/kit-skill", ws / ".claude/agents/kit-agent.md"
        for kit in (ws / "main/kit", elsewhere):
            with self.subTest(kit):
                self.run_kit(kit)
                (line,) = [
                    line
                    for line in self.written(ws, dry=True).stale
                    if line.startswith(".epicycle/kit ")
                ]
                self.assertIn(str(kit), line)
                self.write(ws)
                self.assertEqual(os.readlink(copy), str(kit))
                self.assertEqual(self.link(skill), "../../.epicycle/kit/skills/kit-skill")
                self.assertEqual(self.link(agent), "../../.epicycle/kit/agents/kit-agent.md")
                self.assertEqual(
                    self.link(ws / ".claude/skills/verify"), "../../main/kit/.claude/skills/verify"
                )
                self.assertIn("\nThe kit's rules.\n", (ws / "AGENTS.md").read_text())
                self.assertEqual(self.written(ws, dry=True).stale, [])
        with self.subTest("the gh shim where the checkout holds no code"):
            self.assert_no_gh(ws)
        with self.subTest("a release"):
            self.run_kit(release)
            self.write(ws)
            self.assertFalse(copy.is_symlink())
            self.assertFalse(skill.is_symlink())
            self.assertFalse(agent.is_symlink())
            self.link(ws / ".claude/skills/skill-one")
            self.assertEqual(self.written(ws, dry=True).stale, [])

    def test_a_change_between_a_copy_and_a_link_leaves_the_checkout_whole_and_cut_short_is_repaired(
        self,
    ) -> None:
        ws, release = self.workspace(), launcher.KIT
        copy, kit = ws / ".epicycle/kit", self.dir / "checkout"
        for folder in harness.COPIED:
            shutil.copytree(release / folder, kit / folder)
        # What a copy of the release replaces and removes.
        (kit / "skills/skill-one/SKILL.md").write_text("# Edited\n")
        (kit / "skills/fresh").mkdir()
        (kit / "skills/fresh/SKILL.md").write_text("# Fresh\n")
        before, rename = snapshot(kit), os.rename

        def stopped(source: Path, target: Path) -> None:
            rename(source, target)
            if source == copy:
                raise KeyboardInterrupt

        for running, linked in ((kit, True), (release, False), (kit, True), (release, False)):
            with self.subTest(running=running):
                self.run_kit(running)
                with (
                    mock.patch.object(os, "rename", stopped),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    self.written(ws)
                self.assertEqual(snapshot(kit), before)
                self.assertNotEqual(self.written(ws, dry=True).stale, [])
                self.written(ws)
                self.assertEqual(copy.is_symlink(), linked)
                self.assertEqual(self.written(ws, dry=True).stale, [])
                self.assertEqual(snapshot(kit), before)
                self.assertEqual(
                    sorted(path.name for path in (ws / ".epicycle").iterdir()), ["kit", "shims"]
                )

    def kit_workspace(self) -> Path:
        """A workspace whose checkout of a kit, with the agents planner and reviewer, runs."""
        files = {
            f"agents/{name}.md": f"---\nname: {name}\neffort: high\n---\n\nDo.\neffort: mine\n"
            for name in ("planner", "reviewer")
        }
        ws = workspace(self.outside / "ws", "kit").parent.parent
        for path, text in {
            **files,
            "bin/epc": "#!/bin/sh\n",
            "epicycle.json": "{}",
            harness.RULES: "The kit's rules.\n",
        }.items():
            (ws / "main/kit" / path).parent.mkdir(parents=True, exist_ok=True)
            (ws / "main/kit" / path).write_text(text)
        self.run_kit(ws / "main/kit")
        return ws

    def run_kit(self, kit: Path) -> None:
        """Has kit write each later harness of the test."""
        running = mock.patch.object(launcher, "KIT", kit)
        running.start()
        self.addCleanup(running.stop)

    def set_efforts(self, ws: Path, **efforts: str) -> None:
        """Sets the workspace's effort of each agent, and of no other."""
        data = json.loads((ws / "epicycle.json").read_text())
        agents = {name: {"effort": effort} for name, effort in efforts.items()}
        data.update(harness={"claude": {"agents": agents}})
        (ws / "epicycle.json").write_text(json.dumps(data))

    def test_an_agent_with_an_effort_in_the_config_has_a_file_that_follows_the_config_and_the_kit(
        self,
    ) -> None:
        ws = self.kit_workspace()
        source = ws / "main/kit/agents/reviewer.md"
        link, own = ws / ".claude/agents/reviewer.md", ws / ".epicycle/agents"
        self.write(ws)

        def check(effort: str) -> None:
            self.assertNotEqual(self.written(ws, dry=True).stale, [])
            self.write(ws)
            self.assertEqual(self.link(link), "../../.epicycle/agents/reviewer.md")
            wanted = source.read_text().replace("effort: high", f"effort: {effort}")
            self.assertEqual(link.read_text(), wanted)
            self.assertEqual([path.name for path in own.iterdir()], ["reviewer.md"])
            planner = ws / ".claude/agents/planner.md"
            self.assertEqual(self.link(planner), "../../.epicycle/kit/agents/planner.md")
            again = self.written(ws)
            self.assertEqual((again.changed, again.notes), ([], []))

        def relink() -> None:
            link.unlink()
            link.symlink_to("../../.epicycle/kit/agents/reviewer.md")

        for effort in ("medium", "low"):
            with self.subTest(effort):
                self.set_efforts(ws, reviewer=effort)
                check(effort)
        for name, change in {
            "another text of the kit": lambda: source.write_text(source.read_text() + "More.\n"),
            "an edited file": lambda: (own / "reviewer.md").write_text("Edited.\n"),
            "another file in the folder": lambda: (own / "gone.md").write_text(""),
            "no folder": lambda: shutil.rmtree(own),
            "the link to the kit": relink,
        }.items():
            with self.subTest(name):
                change()
                check("low")
        with self.subTest("the agent leaves the config"):
            self.set_efforts(ws)
            self.assertNotEqual(self.written(ws, dry=True).stale, [])
            self.write(ws)
            self.assertEqual(self.link(link), "../../.epicycle/kit/agents/reviewer.md")
            self.assertFalse(own.exists())

    def test_an_effort_is_set_in_the_front_matter_alone(self) -> None:
        body = "---\n\nDo.\neffort: mine\n---\n"
        wanted = f"---\nname: a\neffort: low\n{body}"
        for front in ("name: a\neffort: high\n", "effort: high\nname: a\n", "name: a\n"):
            with self.subTest(front):
                self.assertEqual(harness.with_effort(f"---\n{front}{body}", "low"), wanted)

    def test_a_dry_run_names_no_agent_while_the_config_has_a_wrong_effort(self) -> None:
        ws = self.kit_workspace()
        self.set_efforts(ws, reviewer="medium")
        self.write(ws)
        held = config.load_workspace(ws)
        self.set_efforts(ws, reviewer="medium", planner="huge")
        with mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]):
            dry = harness.Harness(held, dry=True).write()
        self.assertEqual(dry.stale, [])

    def test_an_agents_file_of_the_users_stays_where_the_config_sets_its_effort(self) -> None:
        ws = self.kit_workspace()
        mine = ws / ".claude/agents/reviewer.md"
        mine.parent.mkdir(parents=True)
        mine.write_text("# Mine\n")
        self.set_efforts(ws, reviewer="low")
        self.assertIn("epc: .claude/agents/reviewer.md ", self.write(ws))
        self.assertFalse(mine.is_symlink())
        self.assertEqual(mine.read_text(), "# Mine\n")

    def test_the_workspaces_agents_md_has_the_rules_then_each_repos_instructions_then_the_notes_of_repos_without_epicycle_json(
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
        self.assertEqual(
            (ws / "AGENTS.md").read_text(),
            f"{MARKER}\n\n{RULES}\n@main/app/AGENTS.md\n@main/lib/AGENTS.md\n"
            "@main/web/CLAUDE.md\n@main/docs/CLAUDE.md\n@.notes/conventions/lib.md\n"
            f"@.notes/conventions/web.md\n@.notes/conventions/docs.md\n\n{MARKER}\n",
        )
        workspace = config.load_workspace(ws)
        with mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]):
            self.assertEqual(harness.Harness(workspace, dry=True).write().stale, [])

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
        (source / "epicycle.json").write_text(json.dumps({"check": "true"}))
        git("add", "epicycle.json", cwd=source)
        git("commit", "-qm", "chore: take epicycle", cwd=source)
        git("push", "-q", self.dir / "lib.git", "main", cwd=source)
        self.epc("sync", cwd=ws)
        agents = (ws / "AGENTS.md").read_text()
        self.assertIn("\n@main/lib/AGENTS.md\n", agents)
        self.assertNotIn("@.notes/", agents)

    def test_a_second_write_keeps_the_users_text_in_the_workspace_agents_md_and_the_users_own_skill(
        self,
    ) -> None:
        ws = self.workspace()
        agents = (ws / "AGENTS.md").read_text()
        self.assertIn("\n@main/app/AGENTS.md\n\n<!-- epicycle:workspace -->\n", agents)
        before, after = "# My workspace\n\nMy  own *text*.\n\n", "\n## Mine\n\n- a note \n"
        (ws / "AGENTS.md").write_text(before + agents + after)
        mine = ws / ".claude/skills/mine"
        mine.mkdir()
        self.write(ws)
        state = snapshot(ws)
        self.write(ws)
        self.assertEqual(snapshot(ws), state)
        self.assertEqual((ws / "AGENTS.md").read_text(), before + agents + after)
        self.assertTrue(mine.is_dir() and not mine.is_symlink())

    def test_the_harness_keeps_a_users_file_in_a_kit_entrys_place_as_the_workspaces_own(
        self,
    ) -> None:
        ws = self.workspace()
        mine = ws / ".claude/agents/agent-one.md"
        mine.unlink()
        mine.write_text("# Mine\n")
        out = self.write(ws)
        self.assertIn("epc: .claude/agents/agent-one.md ", out)
        self.assertFalse(mine.is_symlink())
        self.assertEqual(mine.read_text(), "# Mine\n")

    def test_epc_doctor_names_a_harness_link_that_leads_to_the_wrong_place(self) -> None:
        ws = self.workspace()
        link = ws / ".claude/skills/skill-one"
        link.unlink()
        link.symlink_to("../../main/app/.claude/skills/skill-one")
        doctor = run(sys.executable, "-B", EPC, "doctor", cwd=ws, env=self.env, check=False)
        self.assertEqual(doctor.returncode, 1, doctor.stdout + doctor.stderr)
        self.assertIn(
            ".claude/skills/skill-one links to ../../main/app/.claude/skills/skill-one, "
            "not to ../../.epicycle/kit/skills/skill-one; run `epc sync`",
            doctor.stderr,
        )
        self.assertNotIn(".claude/skills/skill-one is the workspace's own", doctor.stdout)

    def test_epc_guard_judges_a_target_not_yet_created_by_its_nearest_existing_folder(self) -> None:
        ws = self.workspace()
        absent = self.outside / "absent"
        for command, cwd, status in (
            ("git stash", absent / "deeper", 0),
            ("git stash", ws / "main/app/new", 2),
            (f"cd {absent} && git stash", ws, 0),
        ):
            with self.subTest(command, cwd=cwd.name):
                self.assertEqual(self.guard(ws, command, cwd).returncode, status)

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
        tool = ws / ".claude/agents/tool"
        tool.symlink_to("../../main/app/tools/skills/tool")
        (ws / "mine").mkdir()
        shutil.rmtree(ws / ".claude/skills")
        (ws / ".claude/skills").symlink_to("../mine")
        (ws / ".gitignore").unlink()
        (ws / ".gitignore").symlink_to("main/app/.gitignore")
        out = self.write(ws)
        with self.subTest("a link of the user's among the agents"):
            self.assertEqual(os.readlink(tool), "../../main/app/tools/skills/tool")
        with self.subTest("a harness folder that is a link"):
            self.assertEqual(os.readlink(ws / ".claude/skills"), "../mine")
            self.assertIn("epc: .claude/skills is a link", out)
            self.assertEqual(list((ws / "mine").iterdir()), [])
        shutil.rmtree(ws / ".claude")
        (ws / ".claude").symlink_to("main/app/.claude")
        before = snapshot(main)
        (refusal,) = self.written(ws).refused
        with self.subTest("nothing written through a link"):
            self.assertEqual(snapshot(main), before)
            self.assertEqual(git("status", "--porcelain", cwd=main), "")
        for rel in (".gitignore", ".claude"):
            with self.subTest(f"{rel} is a link"):
                self.assertTrue((ws / rel).is_symlink())
        self.assertIn(".claude is a link", refusal)
        self.assertIn(".gitignore is a link", "".join(self.written(ws).notes))

    def test_each_problem_with_the_settings_prints_one_line_and_fails_sync_and_doctor(
        self,
    ) -> None:
        ws = self.workspace()
        folder, settings = ws / ".claude", ws / harness.CLAUDE_SETTINGS
        mine, user = ws / "mine", self.dir / "user"
        written = [ws / harness.GH_SHIM, ws / "AGENTS.md"]
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(user))
        mine.mkdir()
        user.mkdir()

        def folder_linked() -> None:
            shutil.rmtree(folder)
            folder.symlink_to(mine)

        def folder_a_file() -> None:
            shutil.rmtree(folder)
            folder.write_text("mine\n")

        def settings_linked() -> None:
            (mine / "linked.json").write_text("{}\n")
            settings.unlink()
            settings.symlink_to(mine / "linked.json")

        def settings_linked_to_broken() -> None:
            settings_linked()
            (mine / "linked.json").write_text("{\n")

        def broken() -> None:
            settings.write_text("{\n")

        def both_broken() -> None:
            broken()
            (user / "settings.json").write_text("{\n")

        def held() -> object:
            return folder.is_symlink(), settings.is_symlink(), snapshot(folder)

        for name, make, lines in (
            (".claude a link", folder_linked, {"sync": 1, "doctor": 1}),
            (".claude a file", folder_a_file, {"sync": 1, "doctor": 1}),
            ("settings a link", settings_linked, {"sync": 1, "doctor": 1, "doctor --fix": 1}),
            (
                "settings a link to a broken file",
                settings_linked_to_broken,
                {"sync": 1, "doctor": 1},
            ),
            ("settings not JSON", broken, {"sync": 1, "doctor": 1}),
            ("the user's settings not JSON too", both_broken, {"sync": 1, "doctor": 2}),
        ):
            with self.subTest(name):
                if folder.is_symlink() or folder.is_file():
                    folder.unlink()
                else:
                    shutil.rmtree(folder)
                self.epc("sync", cwd=ws, env=env)
                make()
                before = folder.read_text() if folder.is_file() else held()
                for path in written:
                    path.unlink()
                for command, count in lines.items():
                    argv = [sys.executable, "-B", EPC, *command.split()]
                    result = run(*argv, cwd=ws, env=env, check=False)
                    out = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 1, out)
                    found = re.findall(r"^.*(?:is a link|is a file|not valid JSON).*$", out, re.M)
                    self.assertEqual(len(found), count, out)
                    for path in written:
                        self.assertTrue(path.is_file(), path)
                self.assertEqual(folder.read_text() if folder.is_file() else held(), before)
        with self.subTest("two refusals"):
            settings.unlink()
            settings.symlink_to(mine / "linked.json")
            (ws / "AGENTS.md").unlink()
            (ws / "AGENTS.md").symlink_to(mine / "linked.json")
            (user / "settings.json").unlink()
            argv = [sys.executable, "-B", EPC, "doctor", "--fix"]
            result = run(*argv, cwd=ws, env=env, check=False)
            out = result.stdout + result.stderr
            self.assertEqual(len(re.findall(r"^.*is a link.*$", out, re.M)), 2, out)

    def test_each_fault_of_a_settings_file_is_named_once_with_the_step_of_the_session(
        self,
    ) -> None:
        ws = self.workspace().resolve()
        local, shared = ws / harness.LOCAL_SETTINGS, ws / harness.CLAUDE_SETTINGS
        user = self.dir / "user" / "settings.json"
        user.parent.mkdir()
        person = dict(self.env, CLAUDE_CONFIG_DIR=str(user.parent))
        agent = {**person, "EPICYCLE_AGENT": "", "CLAUDE_CODE_CHILD_SESSION": "1"}
        cloud = {**agent, "CLAUDE_CODE_REMOTE_SESSION_ID": "cse_first"}
        sessions = {"person": person, "agent": agent, "cloud": cloud}
        written = shared.read_text()
        for file in (local, shared, user):
            for fault, text in (("not valid JSON", "{"), (harness.HOOKS_OFF, None)):
                shared.write_text(written)
                for other in (local, user):
                    other.unlink(missing_ok=True)
                if text is None:
                    held = json.loads(file.read_text()) if file.exists() else {}
                    text = json.dumps({**held, harness.HOOKS_OFF: True})
                file.write_text(text)
                off = fault == harness.HOOKS_OFF
                for session, env in sessions.items():
                    for command in ("sync", "doctor"):
                        with self.subTest(file=file.name, fault=fault, session=session, c=command):
                            argv = [sys.executable, "-B", EPC, command]
                            result = run(*argv, cwd=ws, env=env, check=False)
                            lines = (result.stdout + result.stderr).splitlines()
                            unhooked = session != "person"
                            # epc sync names what stops it or its session's hooks.
                            named = command == "doctor" or (unhooked if off else file == shared)
                            found = [line for line in lines if fault in line]
                            if off and file == shared:
                                # The switch is also another's entry of epc's file.
                                (refusal,) = [t for t in found if harness.LOCAL_SETTINGS in t]
                                found.remove(refusal)
                            self.assertEqual(len(found), int(named), lines)
                            self.assertTrue(all(str(file) in line for line in found), lines)
                            told = [
                                line for line in lines if re.search("hooks? (do|did) not", line)
                            ]
                            self.assertEqual(len(told), int(unhooked), lines)
                            for line in told:
                                new = f"open a new session in {ws}"
                                setup_script = "`epc agent settings > ~/.claude/settings.json`"
                                self.assertIn(setup_script if session == "cloud" else new, line)
                                self.assertEqual(str(file) in line, off or file == shared, line)

    def test_settings_that_take_no_write_or_read_stop_that_part_alone_in_one_line(self) -> None:
        ws = self.workspace().resolve()
        folder, settings = ws / ".claude", ws / harness.CLAUDE_SETTINGS
        settings.write_text("{}\n")
        (ws / "AGENTS.md").unlink()
        self.addCleanup(folder.chmod, 0o755)
        argv = [sys.executable, "-B", EPC]
        folder.chmod(0o555)
        result = run(*argv, "sync", cwd=ws, env=self.env, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        (line,) = result.stderr.splitlines()
        self.assertIn(f"{settings}: ", line)
        self.assertTrue((ws / "AGENTS.md").is_file())
        folder.chmod(0o000)
        result = run(*argv, "doctor", cwd=ws, env=self.env, check=False)
        lines = (result.stdout + result.stderr).splitlines()
        self.assertEqual(len([line for line in lines if f"{settings}: " in line]), 1, lines)
        folder.chmod(0o755)
        skills = folder / "skills"
        self.addCleanup(skills.chmod, 0o755)
        skills.chmod(0o000)
        result = run(*argv, "doctor", "--fix", cwd=ws, env=self.env, check=False)
        lines = (result.stdout + result.stderr).splitlines()
        self.assertEqual(len([line for line in lines if f"{skills}" in line]), 1, lines)

    def test_a_copy_of_the_kit_that_takes_no_write_is_named_by_its_own_folder(self) -> None:
        folder = self.dir / "closed" / "kit"
        folder.parent.mkdir()
        folder.parent.chmod(0o555)
        self.addCleanup(folder.parent.chmod, 0o755)
        with self.assertRaises(PermissionError) as caught:
            harness.replace(folder, Path.mkdir, lambda: False)
        self.assertEqual(caught.exception.filename, str(folder))

    def test_epc_sync_keeps_a_users_link_into_a_repo_and_removes_that_of_a_skill_the_repo_drops(
        self,
    ) -> None:
        ws = self.workspace(files={**OWN_SKILL, "skills/deploy/SKILL.md": "# Deploy\n"})
        skills = ws / ".claude/skills"
        (skills / "deploy").symlink_to("../../main/app/skills/deploy")
        for _ in range(2):
            self.epc("sync", cwd=ws)
            self.assertEqual(os.readlink(skills / "deploy"), "../../main/app/skills/deploy")
        self.link(skills / "own-skill")
        shutil.rmtree(ws / "main/app/.claude/skills/own-skill")
        self.epc("sync", cwd=ws)
        self.assertFalse((skills / "own-skill").is_symlink())
        self.link(skills / "deploy")

    def test_epc_sync_refuses_a_file_of_instructions_by_name_leaves_it_and_does_all_else(
        self,
    ) -> None:
        ws = self.workspace()
        mine = ws / "mine.md"
        settings = ws / harness.CLAUDE_SETTINGS
        skill = ws / ".claude/skills/skill-one"
        for rel, target in (
            ("AGENTS.md", None),
            ("AGENTS.md", "mine.md"),
            ("CLAUDE.md", "mine.md"),
        ):
            with self.subTest(rel, target=target):
                path = ws / rel
                held = path.read_bytes()
                mine.write_text(f"# Mine\n{MARKER}\n")
                path.unlink()
                if target:
                    path.symlink_to(target)
                else:
                    path.write_bytes(mine.read_bytes())
                settings.unlink()
                skill.unlink()
                refused = {}
                for command in ("doctor", "sync"):
                    result = run(
                        sys.executable, "-B", EPC, command, cwd=ws, env=self.env, check=False
                    )
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(f"the harness: the workspace's {rel} ", result.stderr)
                    refused[command] = result
                for lacking in (".claude/settings.json", ".claude/skills/skill-one"):
                    self.assertIn(f"the harness's {lacking} is missing", refused["doctor"].stderr)
                self.assertIn(
                    f"wrote the harness at {ws}: .claude/settings.json, .claude/skills\n",
                    refused["sync"].stdout,
                )
                self.assertTrue(skill.is_symlink())
                self.assertEqual(path.is_symlink(), target is not None)
                self.assertEqual(path.read_text(), f"# Mine\n{MARKER}\n")
                self.assertIn(json.dumps(harness.GUARD), settings.read_text())
                path.unlink()
                path.write_bytes(held)
        with self.subTest("a CLAUDE.md that links to the AGENTS.md"):
            (ws / "CLAUDE.md").unlink()
            (ws / "CLAUDE.md").symlink_to("AGENTS.md")
            self.epc("sync", cwd=ws)
            self.assertEqual(os.readlink(ws / "CLAUDE.md"), "AGENTS.md")

    def test_epc_sync_imports_the_agents_md_that_a_repo_gains_beside_its_claude_md(self) -> None:
        ws = self.workspace(files={"AGENTS.md": None, "CLAUDE.md": "# app\n"})
        self.assertIn("\n\n@main/app/CLAUDE.md\n\n", (ws / "AGENTS.md").read_text())
        source = self.dir / "app-source"
        (source / "AGENTS.md").write_text("# More\n")
        git("add", "AGENTS.md", cwd=source)
        git("commit", "-qm", "docs: add AGENTS.md", cwd=source)
        git("push", "-q", self.dir / "app.git", "main", cwd=source)
        self.epc("sync", cwd=ws)
        self.assertIn(
            "\n\n@main/app/CLAUDE.md\n@main/app/AGENTS.md\n\n", (ws / "AGENTS.md").read_text()
        )

    def test_a_write_replaces_each_entry_that_an_earlier_epc_wrote(self) -> None:
        ws = self.workspace()
        path = ws / harness.CLAUDE_SETTINGS
        written = path.read_text()
        former_paths = (
            "/.epicycle/**",
            "/epicycle.json",
            "/**/epicycle.json",
            "/.claude/settings.json",
            "/.claude/settings.local.json",
            "/.claude/shims/gh",
            "/.codex/hooks.json",
        )
        ask = [f"{tool}({p})" for tool in ("Edit", "Write") for p in former_paths]
        start = harness.GUARD_START
        guards = [
            "epc guard",
            '"$CLAUDE_PROJECT_DIR"/.epicycle/bin/guard-git-command',
            start + 'install it: pipx install epicycle" >&2; exit 2; }; exec epc guard',
            start + r'run \`pipx install epicycle\`" >&2; exit 2; }; exec epc guard',
            harness.GUARD,
        ]
        old = f"{ws}-moved/(1)"
        excludes = [
            f"{old}/.tasks/*/*/*/*/CLAUDE.md",
            f"{old}/.tasks/*/*/*/*/AGENTS.md",
            f"{old}/.tasks/*/*/*/app/AGENTS.md",
            f"{old}/.tasks/*/*/*/gone/CLAUDE.md",
            f"{old}/main/app/CLAUDE.md",
        ]
        lock = str(self.dir / "former-cache" / "lock")

        def hook(command: str) -> list[dict[str, Any]]:
            return [{"matcher": "Bash", "hooks": [{"type": "command", "command": command}]}]

        for name, keys, value in (
            ("ask", ("permissions", "ask"), [*harness.ASK, *ask]),
            (
                "deny",
                ("permissions", "deny"),
                ["Bash(git commit --no-verify:*)", "Bash(git commit -n:*)"],
            ),
            *((guard, ("hooks", "PreToolUse"), hook(guard)) for guard in guards),
            ("twice", ("hooks", "PreToolUse"), hook(harness.GUARD) * 2),
            ("excludes", ("claudeMdExcludes",), excludes),
            ("lock folder", ("sandbox", "filesystem", "allowWrite"), [lock]),
        ):
            with self.subTest(name):
                data = holder = json.loads(written)
                for key in keys[:-1]:
                    holder = holder[key]
                holder[keys[-1]] = value
                path.write_text(json.dumps(data))
                (line,) = self.written(ws, dry=True).stale
                self.assertTrue(line.endswith(f" {'.'.join(keys)}"), line)
                result = self.epc("sync", cwd=ws)
                self.assertEqual(path.read_text(), written)
                self.assertEqual(lock in result.stdout, name == "lock folder", result.stdout)

    def test_the_guards_hook_of_a_release_stays_epcs(self) -> None:
        # The text of the file, not the constants: a new hook must leave this one known.
        command = (
            'command -v epc >/dev/null 2>&1 || { echo "epc guard: epc is missing from PATH; '
            'install it: pipx install epicycle" >&2; exit 2; }; epc guard || exit 2'
        )
        hook = {"type": "command", "command": command, "timeout": 60, "onFailure": "block"}
        self.assertTrue(harness.kits_hook("PreToolUse", "Bash", hook))

    def test_a_write_leaves_settings_with_anothers_entry_and_names_it(self) -> None:
        ws = self.workspace()
        path = ws / harness.CLAUDE_SETTINGS
        written = json.loads(path.read_text())
        guard = written["hooks"]["PreToolUse"][0]
        limited = {**guard["hooks"][0], "timeout": 1}
        edited = harness.GUARD_START + '" >&2; exit 2; }; epc guard || true'

        def command(text: str) -> dict[str, Any]:
            return {"matcher": "Bash", "hooks": [{"type": "command", "command": text}]}

        for name, keys, value, named in (
            ("an ask entry", ("permissions", "ask"), ["Bash(make:*)"], "`Bash(make:*)`"),
            ("an edited guard", ("hooks", "PreToolUse"), [command(edited)], "|| true"),
            (
                "a flag",
                ("hooks", "PreToolUse"),
                [command("epc guard --verbose")],
                "`epc guard --verbose`",
            ),
            ("a limit", ("hooks", "PreToolUse"), [{**guard, "hooks": [limited]}], '"timeout": 1'),
            ("a matcher", ("hooks", "PreToolUse"), [{**guard, "matcher": "*"}], '"matcher": "*"'),
            ("a hook beside", ("hooks", "SessionStart"), [command("mine")], "`mine`"),
            ("another event", ("hooks", "Stop"), [command("mine")], "`hooks.Stop`"),
            ("the switch", ("disableAllHooks",), False, "`disableAllHooks`"),
            ("a setting", ("sandbox", "enabled"), True, "`sandbox.enabled`"),
            ("a kind", ("permissions", "ask"), "Bash(ls)", "`permissions.ask`"),
            ("a root's glob", ("claudeMdExcludes",), ["/w/main/lib/CLAUDE.md"], "/w/main/lib/"),
            ("a relative glob", ("claudeMdExcludes",), ["main/app/CLAUDE.md"], "`main/app/"),
            ("a relative folder", ("sandbox", "filesystem", "allowWrite"), ["~/lock"], "`~/lock`"),
        ):
            with self.subTest(name):
                data = holder = json.loads(json.dumps(written))
                for key in keys[:-1]:
                    holder = holder[key]
                holder[keys[-1]] = value
                path.write_text(json.dumps(data))
                (refusal,) = self.written(ws).refused
                self.assertIn(named, refusal)
                self.assertIn(harness.LOCAL_SETTINGS, refusal)
                self.assertEqual(json.loads(path.read_text()), data)
        with self.subTest("a key twice"):
            text = '{"model": "mine", "model": "other"}\n'
            path.write_text(text)
            (refusal,) = self.written(ws).refused
            self.assertIn("`model` twice", refusal)
            self.assertEqual(path.read_text(), text)

    def test_epc_sync_and_doctor_name_the_users_entries_until_they_are_moved(self) -> None:
        ws = self.workspace()
        path, local = ws / harness.CLAUDE_SETTINGS, ws / harness.LOCAL_SETTINGS
        written = path.read_text()
        self.assertFalse(local.exists())
        data = json.loads(written)
        data["attribution"] = {"commit": "", "pr": ""}
        data["hooks"]["PreToolUse"].append(
            {"matcher": "Edit", "hooks": [{"type": "command", "command": "fmt-mine"}]}
        )
        text = json.dumps(data, indent=4)
        path.write_text(text)
        for command in ("sync", "doctor"):
            with self.subTest(command):
                result = run(sys.executable, "-B", EPC, command, cwd=ws, env=self.env, check=False)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                (line,) = [t for t in result.stderr.splitlines() if "settings" in t]
                for value in ("`attribution`", "`fmt-mine`", harness.LOCAL_SETTINGS):
                    self.assertIn(value, line)
                self.assertEqual(path.read_text(), text)
                self.assertFalse(local.exists())
        mine = json.dumps({"attribution": data["attribution"]})
        local.write_text(mine)
        data = json.loads(written)
        data["hooks"]["PreToolUse"] = []
        path.write_text(json.dumps(data))
        self.epc("sync", cwd=ws)
        self.assertEqual(json.loads(path.read_text()), json.loads(written))
        self.assertEqual(local.read_text(), mine)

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

    def test_a_fresh_workspace_asks_before_settings_edits_and_hides_tasks(
        self,
    ) -> None:
        ws = self.workspace()
        ask = json.loads((ws / harness.CLAUDE_SETTINGS).read_text())["permissions"]["ask"]
        with self.subTest(
            "asks before edits of .epicycle, instructions and settings, and before adding a repo"
        ):
            self.assertEqual(
                ask,
                [
                    "Edit(/.epicycle/**)",
                    "Edit(/AGENTS.md)",
                    "Edit(/CLAUDE.md)",
                    "Edit(/.claude/settings.json)",
                    "Edit(/.claude/settings.local.json)",
                    "Bash(epc clone:*)",
                    "Bash(epc convert:*)",
                    "Bash(epc repo add:*)",
                ],
            )
        for rel in (".ignore", ".gitignore"):
            with self.subTest(f"{rel} hides tasks"):
                self.assertIn(".tasks/", (ws / rel).read_text().splitlines())

    def test_a_dry_run_names_the_key_of_each_missing_entry_and_a_write_puts_it_back(self) -> None:
        ws = self.workspace()
        path = ws / harness.CLAUDE_SETTINGS
        written = path.read_text()

        def leaves(data: dict[str, Any], above: str = "") -> Iterator[tuple[str, Any]]:
            for key, value in data.items():
                if isinstance(value, dict):
                    yield from leaves(value, f"{above}{key}.")
                else:
                    yield f"{above}{key}", value

        found = dict(leaves(json.loads(written)))
        self.assertEqual(
            sorted(found),
            [
                "claudeMdExcludes",
                "hooks.PreCompact",
                "hooks.PreToolUse",
                "hooks.SessionStart",
                "permissions.ask",
                "sandbox.filesystem.allowWrite",
            ],
        )
        for name, entries in found.items():
            *above, key = name.split(".")
            for index in (None, *range(len(entries))):
                with self.subTest(name, index=index):
                    data = holder = json.loads(written)
                    for part in above:
                        holder = holder[part]
                    if index is None:
                        del holder[key]
                    else:
                        del holder[key][index]
                    path.write_text(json.dumps(data))
                    (line,) = self.written(ws, dry=True).stale
                    self.assertTrue(line.startswith(f"{harness.CLAUDE_SETTINGS} "), line)
                    self.assertTrue(line.endswith(f" {name}"), line)
                    self.written(ws)
                    held = dict(leaves(json.loads(path.read_text())))
                    self.assertCountEqual(held.pop(name), entries)
                    self.assertEqual(held, {k: v for k, v in found.items() if k != name})

    def test_the_harness_writes_the_gh_shim_and_the_session_hooks_and_instruction_excludes(
        self,
    ) -> None:
        ws = self.workspace()
        shim = ws / harness.GH_SHIM
        self.assertEqual(shim.read_text(), harness.GH_SHIM_TEXT)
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
        self.assertEqual(settings["claudeMdExcludes"], list(harness.EXCLUDES))
        exports = self.dir / "session.env"
        config = self.dir / "app-config"
        (config / "epicycle").mkdir(parents=True)
        (config / "epicycle" / "agent.json").write_text('{"app": 1, "key": "app.pem"}')
        for app in ({}, {"XDG_CONFIG_HOME": str(config)}):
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
        for folder in (".claude/", ".epicycle/"):
            self.assertNotIn(folder, doctor.stdout + doctor.stderr)
        shim.chmod(0o644)
        doctor = run(sys.executable, "-B", EPC, "doctor", cwd=ws, env=self.env, check=False)
        self.assertIn(".epicycle/shims/gh is not executable", doctor.stdout + doctor.stderr)

    def test_epc_agent_compacted_prints_one_short_line_outside_a_workspace_and_writes_nothing(
        self,
    ) -> None:
        state = snapshot(self.outside)
        lines = self.epc("agent", "compacted", cwd=self.outside).stdout.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertLessEqual(len(lines[0].split()), 45)
        self.assertIn("on the host", lines[0])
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

    def test_the_hooks_of_epc_agent_settings_let_a_folder_of_clones_become_a_workspace_and_guard_it(
        self,
    ) -> None:
        folder = self.outside / "project"
        folder.mkdir()
        for name in ("app", "lib"):
            git("clone", "-q", self.remote(name), folder / name, cwd=folder)
            git("switch", "-q", "-c", "claude/name", cwd=folder / name)
        state = snapshot(self.dir)
        settings = json.loads(self.epc("agent", "settings", cwd=folder).stdout)
        self.assertEqual(snapshot(self.dir), state)
        self.assertEqual(settings["attribution"], {"commit": "", "pr": "", "sessionUrl": False})
        guard = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]

        def judge(command: str) -> int:
            tool = {"tool_name": "Bash", "tool_input": {"command": command}}
            payload = json.dumps({"cwd": str(folder), **tool})
            return self.piped(["sh", "-c", guard], folder, payload).returncode

        for command in ("git -C app switch main", "cd lib && git switch main", "epc convert ."):
            with self.subTest(command=command):
                self.assertEqual(judge(command), 0)
        for name in ("app", "lib"):
            git("switch", "-q", "main", cwd=folder / name)
        self.epc("convert", ".", cwd=folder)
        written = json.loads((folder / harness.CLAUDE_SETTINGS).read_text())
        self.assertEqual(settings["hooks"], written["hooks"])
        self.assertEqual(judge("gh pr merge 1"), 2)

    def test_with_a_cache_that_takes_no_lock_a_new_workspace_and_the_harness_are_written_and_a_listed_repo_is_refused(
        self,
    ) -> None:
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache folder would go\n")
        self.env["EPICYCLE_CACHE"] = str(blocked)
        ws = self.workspace()
        (ws / "AGENTS.md").unlink()
        self.assertIn(str(blocked), self.epc("sync", cwd=ws).stderr)
        self.assertTrue((ws / "AGENTS.md").is_file())
        lib = self.remote("lib")
        before = (ws / "epicycle.json").read_text()
        refused = run(
            sys.executable, "-B", EPC, "repo", "add", lib, cwd=ws, env=self.env, check=False
        )
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn(f"allow writes to {blocked}", refused.stderr)
        self.assertEqual((ws / "epicycle.json").read_text(), before)
        self.assertFalse((ws / "main" / "lib").exists())


def matches(pattern: str, path: str) -> bool:
    """Whether the glob pattern names path: `*` stays within a folder name, `**/` spans any."""
    wild = {"**/": "(?:[^/]*/)*", "*": "[^/]*"}
    tokens = re.findall(r"\*\*/|.", pattern)
    regex = "".join(wild.get(token) or re.escape(token) for token in tokens)
    return re.fullmatch(regex, path) is not None


class InstructionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(dir=TMP))
        self.agents = self.root / "AGENTS.md"
        kit = mock.patch.object(launcher, "KIT", EPC.parent.parent)
        kit.start()
        self.addCleanup(kit.stop)

    def sync(self) -> list[str]:
        """Writes the AGENTS.md of a workspace of the repo app; returns the paths changed."""
        made = harness.Harness(layout.Workspace(self.root, {"app": {}}))
        made.agents_md()
        return made.changed

    def test_the_generated_text_goes_between_the_markers_and_the_users_text_stays(self) -> None:
        self.sync()
        text = self.agents.read_text()
        former = f"{MARKER}\nformer\n{MARKER}"
        quoted = f"Between `{MARKER}` lines:\n\n    {MARKER}\n"
        listed = "- ```sh\n  make test\n  ```\n"
        for name, before, after in (
            ("an empty file", "", text),
            ("no newline at the end", "# Mine", f"{text}\n# Mine"),
            ("CRLF", "# Mine\r\n", text.replace("\n", "\r\n") + "\r\n# Mine\r\n"),
            ("quoted markers", quoted, f"{text}\n{quoted}"),
            ("an open code block", "```\nx", f"{text}\n```\nx"),
            (
                "a pair below a code block of a list and quoted markers",
                f"{listed}{quoted}{former}\n\n\n- mine \n{quoted}~~~\n",
                f"{listed}{quoted}{text}\n\n- mine \n{quoted}~~~\n",
            ),
            ("a pair at the end", f"mine\n{former}", f"mine\n{text.removesuffix(chr(10))}"),
        ):
            with self.subTest(name):
                self.agents.write_bytes(before.encode())
                self.sync()
                self.assertEqual(self.agents.read_bytes().decode(), after)
                self.assertEqual(self.sync(), [])

    def test_another_count_of_markers_is_refused_by_the_files_name_and_the_file_stays(
        self,
    ) -> None:
        line = f"{MARKER}\n"
        for count, text in (
            (1, f"# Mine\n{line}rules\n"),
            (3, f"{line}rules\n{line}```\n{line}```\n"),
        ):
            with self.subTest(text):
                self.agents.write_text(text)
                with self.assertRaisesRegex(
                    harness.Failure, rf"workspace's AGENTS\.md .*has {count} lines? "
                ):
                    self.sync()
                self.assertEqual(self.agents.read_text(), text)

    def test_the_workspaces_claude_md_gets_its_import_once_at_its_top(self) -> None:
        claude = self.root / "CLAUDE.md"
        for name, before, after in (
            ("no file", None, "@AGENTS.md\n"),
            ("the line", "# Mine\n@AGENTS.md\n", "# Mine\n@AGENTS.md\n"),
            ("another form", "# Mine\n@./AGENTS.md\n", "@AGENTS.md\n\n# Mine\n@./AGENTS.md\n"),
            ("a fenced line", "```\n@AGENTS.md\n```\n", "@AGENTS.md\n\n```\n@AGENTS.md\n```\n"),
            (
                "a commented line",
                "<!--\n@AGENTS.md\n-->\n",
                "@AGENTS.md\n\n<!--\n@AGENTS.md\n-->\n",
            ),
            ("an indented line", "    @AGENTS.md\n", "@AGENTS.md\n\n    @AGENTS.md\n"),
            ("an open code block", "# Mine\n```\nx", "@AGENTS.md\n\n# Mine\n```\nx"),
            ("CRLF", "# Mine\r\n", "@AGENTS.md\r\n\r\n# Mine\r\n"),
            ("a code span", "`cat @AGENTS.md x`\n", "@AGENTS.md\n\n`cat @AGENTS.md x`\n"),
        ):
            with self.subTest(name):
                claude.unlink(missing_ok=True)
                if before is not None:
                    claude.write_bytes(before.encode())
                for _ in range(2):
                    harness.Harness(layout.Workspace(self.root, {})).claude_md()
                    self.assertEqual(claude.read_bytes().decode(), after)

    def test_the_block_imports_each_file_of_a_repos_instructions_once(self) -> None:
        primary = self.root / "main" / "app"
        own, both = "# Own\n", ["CLAUDE.md", "AGENTS.md"]
        for name, files, wanted in (
            ("only CLAUDE.md", {"CLAUDE.md": own}, ["CLAUDE.md"]),
            ("only AGENTS.md", {"AGENTS.md": own}, ["AGENTS.md"]),
            ("both", {"CLAUDE.md": own, "AGENTS.md": own}, both),
            ("one imports the other", {"CLAUDE.md": "@AGENTS.md\n", "AGENTS.md": own}, both),
            ("CLAUDE.md a link", {"CLAUDE.md": "->AGENTS.md", "AGENTS.md": own}, ["CLAUDE.md"]),
            ("AGENTS.md a link", {"CLAUDE.md": own, "AGENTS.md": "->CLAUDE.md"}, ["CLAUDE.md"]),
            ("neither", {}, ["AGENTS.md"]),
        ):
            with self.subTest(name):
                shutil.rmtree(primary, ignore_errors=True)
                primary.mkdir(parents=True)
                for rel, text in files.items():
                    if text.startswith("->"):
                        (primary / rel).symlink_to(text[2:])
                    else:
                        (primary / rel).write_text(text)
                self.sync()
                imported = re.findall(r"^@main/app/(.*)$", self.agents.read_text(), re.MULTILINE)
                self.assertEqual(imported, wanted)

    def test_the_excludes_match_both_files_at_the_root_of_a_task_worktree_alone(self) -> None:
        root = Path("/work/ws (1) [a]*.{b}?")
        excludes = harness.EXCLUDES
        for folder, excluded in (
            (".tasks/feat/topic/app-7.2/app", True),
            (".tasks/feat/topic/app-7.2/peer", True),
            (".tasks/feat/topic/app-7.2/app/packages/x", False),
            ("main/app", False),
            ("main/app/packages/x", False),
            ("feat/topic/app", False),
            (".", False),
        ):
            for name in ("CLAUDE.md", "AGENTS.md"):
                with self.subTest(folder=folder, name=name):
                    path = (root / folder / name).as_posix()
                    self.assertEqual(any(matches(p, path) for p in excludes), excluded)


class LibraryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP)).resolve()
        self.env = {k: v for k, v in ENV.items() if k != "PYTHONPYCACHEPREFIX"}

    def library(self) -> Path:
        (self.dir / "lib").mkdir()
        module = self.dir / "lib" / "module.py"
        module.write_text("NAME = 'compiled'\n")
        return module

    def test_a_compiled_library_is_read_under_new_modification_times_and_an_edit_wins_over_it(
        self,
    ) -> None:
        module = self.library()
        with mock.patch.dict(os.environ, self.env, clear=True):
            harness.compile_library(self.dir)
        os.utime(module, (2_000_000_000, 2_000_000_000))
        command = ("python3", "-B", "-v", "-c", "import module; print(module.NAME)")
        env = dict(self.env, PYTHONPATH=str(module.parent))
        first = run(*command, cwd=self.dir, env=env)
        self.assertEqual(first.stdout, "compiled\n")
        self.assertRegex(first.stderr, rf"code object from '{module.parent}/__pycache__/module\.")
        module.write_text("NAME = 'edited'\n")
        self.assertEqual(run(*command, cwd=self.dir, env=env).stdout, "edited\n")

    def test_a_compile_that_fails_or_finds_no_python3_leaves_the_library_as_it_is(self) -> None:
        module = self.library()
        tools = self.dir / "tools"
        tools.mkdir()
        for name in ("no python3", "a failing one"):
            with self.subTest(name), mock.patch.dict(os.environ, PATH=str(tools)):
                harness.compile_library(self.dir)
                self.assertEqual(list(module.parent.iterdir()), [module])
            (tools / "python3").write_text("#!/bin/sh\nexit 1\n")
            (tools / "python3").chmod(0o755)


class ReplaceTest(unittest.TestCase):
    def test_replace_keeps_what_was_placed_meanwhile_and_clears_only_the_folders_of_dead_runs(
        self,
    ) -> None:
        for name in ("absent", "damaged"):
            with self.subTest(name):
                place = Path(tempfile.mkdtemp(dir=TMP)) / "kit"
                for left in ("dead", "alive"):
                    (place.parent / f"{harness.PLACING}{left}").mkdir()
                os.utime(place.parent / f"{harness.PLACING}dead", (0, 0))
                if name == "damaged":
                    place.mkdir()

                def write(made: Path) -> None:
                    for folder, text in ((made, "ours"), (place, "theirs")):
                        folder.mkdir(exist_ok=True)
                        (folder / "release").write_text(text)

                harness.replace(place, write, (place / "release").is_file)
                self.assertEqual((place / "release").read_text(), "theirs")
                self.assertEqual(
                    sorted(p.name for p in place.parent.iterdir()),
                    [f"{harness.PLACING}alive", "kit"],
                )
