"""The workspace as the agent harness (lib/epicycle/harness.py) and `epc guard`."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

from test_clone import STUB
from test_clone import snapshot
from test_epicycle import ENV
from test_epicycle import EPC
from test_epicycle import FIXTURES
from test_epicycle import ROOT
from test_epicycle import git
from test_epicycle import run

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config  # noqa: E402
from epicycle import harness  # noqa: E402
from epicycle import launcher  # noqa: E402

LAUNCHER = f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); from epicycle.launcher import main; sys.exit(main())"


TMP: Path
KIT_REMOTE: Path
ARCHIVES: Path
COMMITS: dict[str, str]


def setUpModule() -> None:
    global TMP, KIT_REMOTE, ARCHIVES, COMMITS
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-harness-test.")).resolve()
    kit = TMP / "kit"
    run("git", "init", "-q", "-b", "main", kit, cwd=TMP)
    shutil.copytree(FIXTURES / "kit", kit, dirs_exist_ok=True, symlinks=True)
    (kit / "bin").mkdir()
    shutil.copy2(EPC, kit / "bin" / "epc")
    shutil.copytree(
        ROOT / "lib" / "epicycle",
        kit / "lib" / "epicycle",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copy2(ROOT / "blocks" / "conventions.md", kit / "blocks" / "conventions.md")
    (kit / "lib" / "release").write_text("v0.9.0\n")
    ARCHIVES = TMP / "archives"
    ARCHIVES.mkdir()
    COMMITS = {}
    for version in ("v0.9.0", "v0.10.0"):
        if version == "v0.10.0":
            git("rm", "-rq", "skills/skill-three", cwd=kit)
            (kit / "lib" / "release").write_text("v0.10.0\n")
        git("add", "-A", cwd=kit)
        git("commit", "-qm", f"feat: kit {version}", cwd=kit)
        git("tag", "-a", version, "-m", f"Release {version}", cwd=kit)
        commit = COMMITS[version] = git("rev-parse", "HEAD", cwd=kit)
        git(
            "archive",
            "--format=tar.gz",
            f"--prefix=epicycle-{commit}/",
            "-o",
            ARCHIVES / f"{commit}.tar.gz",
            commit,
            cwd=kit,
        )
    KIT_REMOTE = TMP / "kit.git"
    run("git", "clone", "-q", "--bare", kit, KIT_REMOTE, cwd=TMP)


def tearDownModule() -> None:
    shutil.rmtree(TMP)


CONVENTIONS_IMPORT = "@.epicycle/v0.9.0/blocks/conventions.md"
HOLDS_CONVENTIONS = (
    "# app\n\n<!-- epicycle:conventions -->\n"
    + (ROOT / "blocks" / "conventions.md").read_text(encoding="utf-8")
    + "<!-- epicycle:conventions -->\n"
)
OWN_SKILL = {".claude/skills/own-skill/SKILL.md": "# Own skill\n"}
OWN_AGENT = {".codex/agents/own.toml": 'name = "own"\n'}


class HarnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = dict(
            ENV,
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_REMOTE=str(KIT_REMOTE),
            EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz",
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
        config = config or {"version": "v0.9.0", "commit": COMMITS["v0.9.0"], "check": "true"}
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
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/x",
            ws / "feat-x" / "app",
            cwd=ws / "main" / "app",
        )
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            "task/feat/x/1",
            ws / ".tasks" / "feat-x" / "1" / "app",
            "feat/x",
            cwd=ws / "main" / "app",
        )
        for rel in (harness.CLAUDE_SETTINGS, harness.CODEX_HOOKS):
            with self.subTest(rel):
                blocked = self.hook(ws, rel, "cd feat-x/app && git stash", ws)
                self.assertEqual(blocked.returncode, 2, blocked.stderr)
                self.assertIn(
                    "Blocked by epc guard: git stash uses the one stash list", blocked.stderr
                )
                self.assertEqual(
                    self.hook(ws, rel, "cd .tasks/feat-x/1/app && git reset --hard", ws).returncode,
                    0,
                )
                self.assertEqual(
                    self.hook(ws, rel, "cd feat-x/app && git reset --hard", ws).returncode, 2
                )
                self.assertEqual(
                    self.hook(ws, rel, "git -C main/app reset --hard", ws).returncode, 2
                )

    def test_epc_guard_given_cwd_and_a_command_judges_it_as_it_judges_the_same_hook_payload(
        self,
    ) -> None:
        ws = self.workspace()
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/x",
            ws / "feat-x" / "app",
            cwd=ws / "main" / "app",
        )
        for cwd, command in (
            (ws, "cd feat-x/app && git commit -n -m x"),
            (ws / "feat-x" / "app", "git reset --hard"),
            (ws / "main" / "app", "git reset --hard"),
            (ws / "main" / "app", "git status"),
            (ws, "gh pr merge 1"),
        ):
            with self.subTest(cwd=cwd, command=command):
                payload = json.dumps({"cwd": str(cwd), "tool_input": {"command": command}})
                hooked = self.guard(ws, input=payload)
                given = self.guard(ws, "--cwd", cwd, "--", command)
                self.assertEqual(
                    (given.returncode, given.stderr), (hooked.returncode, hooked.stderr)
                )
                self.assertIn(hooked.returncode, (0, 2))

    def test_epc_guard_passes_every_command_whose_target_sits_outside_a_workspace(self) -> None:
        ws = self.workspace()
        plain = self.outside / "plain"
        git("init", "-q", "-b", "main", plain, cwd=self.outside)
        (plain / ".epicycle").mkdir()
        for command in (
            "git stash",
            "git reset --hard",
            "git commit -n -m x",
            "git push --no-verify",
            "gh pr merge 1",
        ):
            with self.subTest(command):
                self.assertEqual(self.guard(ws, "--cwd", plain, "--", command).returncode, 0)
                self.assertEqual(
                    self.guard(ws, "--cwd", ws, "--", f"cd {plain} && {command}").returncode, 0
                )
                self.assertEqual(
                    self.guard(ws, "--cwd", ws / "main" / "app", "--", command).returncode, 2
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
        config.pop("commit", None)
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
        command = f"cd {target} && git stash && cd {other} && git reset --hard && cd {target} && git stash"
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

    def test_the_workspace_links_the_kits_skills_and_agents_from_its_pinned_version_folder_and_a_repos_own_skill_from_its_primary_checkout(
        self,
    ) -> None:
        ws = self.workspace(files=OWN_SKILL)
        for rel, own in ((".claude/skills", ["own-skill"]), (".agents/skills", [])):
            with self.subTest(rel):
                self.assertEqual(
                    sorted(p.name for p in (ws / rel).iterdir()),
                    own + ["skill-one", "skill-three", "skill-two"],
                )
                self.assertEqual(
                    self.link(ws / rel / "skill-one"), "../../.epicycle/v0.9.0/skills/skill-one"
                )
        self.assertEqual(
            self.link(ws / ".claude/skills/own-skill"), "../../main/app/.claude/skills/own-skill"
        )
        self.assertEqual(
            self.link(ws / ".claude/agents/agent-one.md"),
            "../../.epicycle/v0.9.0/agents/agent-one.md",
        )
        self.assertEqual((ws / ".claude/skills/own-skill/SKILL.md").read_text(), "# Own skill\n")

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

    def test_epc_update_at_the_workspace_root_moves_the_workspaces_pin_repoints_the_links_and_leaves_each_repos_pin(
        self,
    ) -> None:
        ws = self.workspace(files=OWN_SKILL)
        repo_config = (ws / "main" / "app" / "epicycle.json").read_bytes()
        out = self.epc("update", cwd=ws).stdout
        self.assertIn("epc: the workspace moved from v0.9.0 to v0.10.0", out)
        config = json.loads((ws / "epicycle.json").read_text())
        self.assertEqual((config["version"], config["commit"]), ("v0.10.0", COMMITS["v0.10.0"]))
        self.assertEqual((ws / ".epicycle/v0.10.0/lib/release").read_text(), "v0.10.0\n")
        self.assertEqual(
            self.link(ws / ".claude/skills/skill-one"), "../../.epicycle/v0.10.0/skills/skill-one"
        )
        self.assertEqual(
            self.link(ws / ".claude/agents/agent-two.md"),
            "../../.epicycle/v0.10.0/agents/agent-two.md",
        )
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
        env = dict(
            self.env,
            EPICYCLE_REMOTE=str(self.dir / "absent.git"),
            EPICYCLE_ARCHIVE=f"file://{self.dir}/absent/{{commit}}.tar.gz",
        )
        self.epc("clone", remote, "--dir", "ws", cwd=self.outside, env=env)
        ws = self.outside / "ws"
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
        self.assertFalse((ws / ".epicycle").exists())

    def test_the_workspace_agents_md_imports_each_repos_agents_md_whether_its_primary_holds_one_or_not(
        self,
    ) -> None:
        ws = self.workspace()
        main = ws / "main" / "app"
        git("rm", "-q", "AGENTS.md", cwd=main)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: drop AGENTS.md", cwd=main)
        self.epc("install", cwd=ws)
        self.assertIn("\n@main/app/AGENTS.md\n", (ws / "AGENTS.md").read_text())
        git("-c", "core.hooksPath=/dev/null", "revert", "--no-edit", "HEAD", cwd=main)
        workspace = config.load_workspace(ws)
        with mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]):
            self.assertEqual(
                harness.Harness(workspace, harness.kit_tree(workspace), dry=True).write().stale, []
            )

    def test_the_workspace_agents_md_imports_each_repo_s_agents_md_under_main(self) -> None:
        ws = self.workspace()
        self.assertIn("\n@main/app/AGENTS.md\n", (ws / "AGENTS.md").read_text())
        self.epc("repo", "add", self.remote("lib"), cwd=ws)
        self.assertIn(
            "\n@main/app/AGENTS.md\n@main/lib/AGENTS.md\n", (ws / "AGENTS.md").read_text()
        )

    def test_the_workspaces_agents_md_imports_the_kits_conventions_block_when_no_repos_agents_md_holds_it(
        self,
    ) -> None:
        ws = self.workspace()
        self.assertIn(
            f"\n{CONVENTIONS_IMPORT}\n@main/app/AGENTS.md\n", (ws / "AGENTS.md").read_text()
        )
        self.assertTrue((ws / CONVENTIONS_IMPORT[1:]).is_file())

    def test_the_workspaces_agents_md_imports_no_conventions_block_beside_a_repo_whose_agents_md_holds_it(
        self,
    ) -> None:
        ws = self.workspace()
        self.epc("repo", "add", self.remote("lib", files={"AGENTS.md": HOLDS_CONVENTIONS}), cwd=ws)
        agents = (ws / "AGENTS.md").read_text()
        self.assertIn("\n@main/app/AGENTS.md\n@main/lib/AGENTS.md\n", agents)
        self.assertNotIn("conventions.md", agents)

    def test_the_workspaces_agents_md_imports_each_unmanaged_repos_conventions_note_after_its_agents_md(
        self,
    ) -> None:
        ws = self.workspace()
        for name in ("lib", "web"):
            self.epc("repo", "add", self.remote(name, files={"epicycle.json": None}), cwd=ws)
        self.assertIn(
            "\n@main/app/AGENTS.md\n@main/lib/AGENTS.md\n@.notes/unmanaged/lib.md\n"
            "@main/web/AGENTS.md\n@.notes/unmanaged/web.md\n",
            (ws / "AGENTS.md").read_text(),
        )
        workspace = config.load_workspace(ws)
        with mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]):
            self.assertEqual(
                harness.Harness(workspace, harness.kit_tree(workspace), dry=True).write().stale, []
            )

    def test_the_workspaces_agents_md_imports_no_conventions_note_for_a_repo_holding_epicycle_json(
        self,
    ) -> None:
        ws = self.workspace()
        self.epc("repo", "add", self.remote("lib"), cwd=ws)
        agents = (ws / "AGENTS.md").read_text()
        self.assertIn("\n@main/app/AGENTS.md\n@main/lib/AGENTS.md\n", agents)
        self.assertNotIn("@.notes/", agents)

    def test_epc_install_adds_no_note_import_for_a_repo_holding_epicycle_json_whose_primary_checkout_is_missing(
        self,
    ) -> None:
        ws = self.workspace()
        self.epc("repo", "add", self.remote("lib"), cwd=ws)
        shutil.rmtree(ws / "main" / "lib")
        self.epc("install", cwd=ws)
        agents = (ws / "AGENTS.md").read_text()
        self.assertIn("\n@main/app/AGENTS.md\n@main/lib/AGENTS.md\n", agents)
        self.assertNotIn("@.notes/", agents)

    def test_epc_sync_drops_the_note_import_once_the_repos_default_branch_holds_epicycle_json(
        self,
    ) -> None:
        ws = self.workspace()
        self.epc("repo", "add", self.remote("lib", files={"epicycle.json": None}), cwd=ws)
        self.assertIn(
            "\n@main/lib/AGENTS.md\n@.notes/unmanaged/lib.md\n", (ws / "AGENTS.md").read_text()
        )
        source = self.dir / "lib-source"
        (source / "epicycle.json").write_text(
            json.dumps({"version": "v0.9.0", "commit": COMMITS["v0.9.0"], "check": "true"})
        )
        git("add", "epicycle.json", cwd=source)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: take epicycle", cwd=source)
        git("push", "-q", self.dir / "lib.git", "main", cwd=source)
        self.epc("sync", cwd=ws)
        self.assertTrue((ws / "main/lib/epicycle.json").is_file())
        agents = (ws / "AGENTS.md").read_text()
        self.assertIn("\n@main/lib/AGENTS.md\n", agents)
        self.assertNotIn("@.notes/", agents)

    def test_epc_sync_drops_the_import_once_an_adopted_repos_primary_holds_the_block(self) -> None:
        ws = self.workspace()
        self.assertIn(CONVENTIONS_IMPORT, (ws / "AGENTS.md").read_text())
        source = self.dir / "app-source"
        (source / "AGENTS.md").write_text(HOLDS_CONVENTIONS)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "docs: take the conventions",
            cwd=source,
        )
        git("push", "-q", self.dir / "app.git", "main", cwd=source)
        self.epc("sync", cwd=ws)
        self.assertEqual((ws / "main/app/AGENTS.md").read_text(), HOLDS_CONVENTIONS)
        self.assertNotIn("conventions.md", (ws / "AGENTS.md").read_text())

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
        settings["model"] = "my-model"
        (ws / harness.CLAUDE_SETTINGS).write_text(json.dumps(settings, indent=4) + "\n")
        mine = ws / ".claude/skills/mine"
        mine.mkdir()
        self.epc("install", cwd=ws)
        state = snapshot(ws)
        self.epc("install", cwd=ws)
        self.assertEqual(snapshot(ws), state)
        self.assertEqual((ws / "AGENTS.md").read_text(), before + agents + after)
        self.assertEqual(json.loads((ws / harness.CLAUDE_SETTINGS).read_text()), settings)
        self.assertEqual(
            (ws / harness.CLAUDE_SETTINGS).read_text(), json.dumps(settings, indent=4) + "\n"
        )
        self.assertTrue(mine.is_dir() and not mine.is_symlink())

    def test_the_workspace_holds_a_codex_agent_for_each_kit_agent_and_a_link_to_a_repos_own(
        self,
    ) -> None:
        ws = self.workspace(files=OWN_AGENT)
        folder = ws / ".codex/agents"
        self.assertEqual(
            sorted(p.name for p in folder.iterdir()),
            ["agent-one.toml", "agent-two.toml", "own.toml"],
        )
        for name in ("agent-one", "agent-two"):
            with self.subTest(name):
                kit = ws / ".epicycle/v0.9.0/agents" / f"{name}.md"
                self.assertEqual(
                    (folder / f"{name}.toml").read_text(),
                    harness.codex_agent(
                        f"agents/{name}.md", kit.read_text(), f".epicycle/v0.9.0/agents/{name}.md"
                    ),
                )
        self.assertEqual(self.link(folder / "own.toml"), "../../main/app/.codex/agents/own.toml")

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

    def test_the_workspaces_ignore_files_hide_tasks(self) -> None:
        ws = self.workspace()
        for rel in (".ignore", ".gitignore"):
            with self.subTest(rel):
                self.assertIn(".tasks/", (ws / rel).read_text().splitlines())
        vscode = json.loads((ws / ".vscode/settings.json").read_text())
        self.assertIn(".tasks", vscode["git.repositoryScanIgnoredFolders"])
        self.assertEqual(vscode["git.repositoryScanMaxDepth"], 2)

    def test_epc_guard_outside_a_workspace_runs_the_newest_cached_release_else_passes_without_the_network(
        self,
    ) -> None:
        env = dict(
            self.env,
            EPICYCLE_REMOTE=str(self.dir / "absent.git"),
            EPICYCLE_ARCHIVE=f"file://{self.dir}/absent/{{commit}}.tar.gz",
        )
        guard = [
            sys.executable,
            "-B",
            "-c",
            LAUNCHER,
            "guard",
            "--cwd",
            self.outside,
            "--",
            "git stash",
        ]
        passed = self.piped(guard, self.outside, "", env)
        self.assertEqual((passed.returncode, passed.stderr), (0, ""))
        releases = launcher.Releases(remote=env["EPICYCLE_REMOTE"], cache=env["EPICYCLE_CACHE"])
        for version, verdict in (("v0.9.0", 0), ("v0.10.0", 2)):
            commit = COMMITS[version]
            (releases.cache / commit / "bin").mkdir(parents=True)
            stub = releases.cache / commit / "bin" / "epc"
            stub.write_text(f'#!/bin/sh\necho "{version} $*" >&2\nexit {verdict}\n')
            stub.chmod(0o755)
            releases.store(releases.tag_entry(version), commit.encode())
        ran = self.piped(guard, self.outside, "", env)
        self.assertEqual(
            (ran.returncode, ran.stderr), (2, f"v0.10.0 guard --cwd {self.outside} -- git stash\n")
        )

    def test_epc_guard_judges_a_target_not_yet_created_by_its_nearest_existing_folder(self) -> None:
        ws = self.workspace()
        self.assertEqual(
            self.guard(
                ws, "--cwd", self.outside / "absent" / "deeper", "--", "git stash"
            ).returncode,
            0,
        )
        self.assertEqual(self.guard(ws, "--cwd", ws / "feat-new", "--", "git stash").returncode, 2)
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
                    "tools/tool/SKILL.md": "# Tool\n",
                    ".gitignore": "*.log\n",
                },
            )
        )
        main = ws / "main" / "app"
        tool = ws / ".claude/skills/tool"
        tool.symlink_to("../../main/app/tools/tool")
        (ws / "AGENTS.md").unlink()
        (ws / "AGENTS.md").symlink_to("main/app/AGENTS.md")
        (ws / ".gitignore").unlink()
        (ws / ".gitignore").symlink_to("main/app/.gitignore")
        self.epc("install", cwd=ws)
        self.assertEqual(os.readlink(tool), "../../main/app/tools/tool")
        shutil.rmtree(ws / ".claude")
        (ws / ".claude").symlink_to("main/app/.claude")
        before = snapshot(main)
        out = self.epc("install", cwd=ws).stdout
        self.assertEqual(snapshot(main), before)
        self.assertEqual(git("status", "--porcelain", cwd=main), "")
        for rel in ("AGENTS.md", ".gitignore", ".claude"):
            with self.subTest(rel):
                self.assertTrue((ws / rel).is_symlink())
                self.assertIn(f"epc: {rel} is a link", out)

    def test_the_harness_adds_the_guard_hook_to_agent_settings_holding_a_hook_whose_command_is_epc_guard_and_keeps_that_hook(
        self,
    ) -> None:
        ws = self.workspace()
        settings = ws / harness.CLAUDE_SETTINGS
        data = json.loads(settings.read_text())
        bare = {"matcher": "Bash", "hooks": [{"type": "command", "command": "epc guard"}]}
        data["hooks"]["PreToolUse"] = [bare]
        settings.write_text(json.dumps(data, indent=2) + "\n")
        self.epc("install", cwd=ws)
        data = json.loads(settings.read_text())
        self.assertIn(bare, data["hooks"]["PreToolUse"])
        self.assertTrue(harness.has_hook(data, harness.GUARD))

    def test_epc_install_over_settings_holding_the_guard_hook_leaves_one_guard_hook_of_the_bash_matcher(
        self,
    ) -> None:
        ws = self.workspace()
        self.epc("install", cwd=ws)
        for rel in (harness.CLAUDE_SETTINGS, harness.CODEX_HOOKS):
            with self.subTest(rel):
                data = json.loads((ws / rel).read_text())
                self.assertEqual(
                    [
                        h["command"]
                        for e in data["hooks"]["PreToolUse"]
                        if e["matcher"] == "Bash"
                        for h in e["hooks"]
                    ],
                    [harness.GUARD],
                )

    def test_the_guard_hook_holds_the_frozen_text_every_kit_version_writes(self) -> None:
        self.assertEqual(
            harness.GUARD,
            'command -v epc >/dev/null 2>&1 || { echo "epc guard: epc is missing from PATH; install it: '
            'pipx install epicycle" >&2; exit 2; }; exec epc guard',
        )

    def test_the_harness_links_a_primarys_own_skill_whose_link_opens_dot_dot_slash_dot_dot_slash_epicycle_as_it_links_any_entry(
        self,
    ) -> None:
        ws = self.workspace(
            files={
                ".epicycle/skills/own-skill/SKILL.md": "# Own skill\n",
                ".claude/skills/own-skill": "->../../.epicycle/skills/own-skill",
            }
        )
        self.assertEqual(
            self.link(ws / ".claude/skills/own-skill"), "../../main/app/.claude/skills/own-skill"
        )
        self.assertEqual((ws / ".claude/skills/own-skill/SKILL.md").read_text(), "# Own skill\n")

    def test_the_harness_leaves_a_workspace_link_to_epicycle_skills_name_outside_a_version_folder_as_the_workspaces_own(
        self,
    ) -> None:
        ws = self.workspace()
        (ws / ".epicycle/skills/skill-one").mkdir(parents=True)
        (ws / ".claude/skills/skill-one").unlink()
        (ws / ".claude/skills/skill-one").symlink_to("../../.epicycle/skills/skill-one")
        out = self.epc("install", cwd=ws).stdout
        self.assertEqual(
            self.link(ws / ".claude/skills/skill-one"), "../../.epicycle/skills/skill-one"
        )
        self.assertIn("epc: .claude/skills/skill-one ", out)

    def test_the_harness_leaves_a_harness_folder_linked_to_epicycle_skills_as_it_is_with_its_note_and_writes_nothing_under_it(
        self,
    ) -> None:
        ws = self.workspace()
        (ws / ".epicycle/skills").mkdir()
        shutil.rmtree(ws / ".claude/skills")
        (ws / ".claude/skills").symlink_to("../.epicycle/skills")
        out = self.epc("install", cwd=ws).stdout
        self.assertEqual(os.readlink(ws / ".claude/skills"), "../.epicycle/skills")
        self.assertIn(
            "epc: .claude/skills is a link; the harness writes nothing under .claude/skills\n", out
        )
        self.assertEqual(list((ws / ".epicycle/skills").iterdir()), [])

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

    def test_the_workspace_settings_ask_before_edits_to_each_repos_config(self) -> None:
        ws = self.workspace()
        ask = json.loads((ws / harness.CLAUDE_SETTINGS).read_text())["permissions"]["ask"]
        for entry in (
            "Edit(/epicycle.json)",
            "Edit(/**/epicycle.json)",
            "Write(/**/epicycle.json)",
        ):
            self.assertIn(entry, ask)

    def test_the_harness_writes_the_gh_shim_and_a_session_start_hook_appending_epc_agent_env_to_claude_env_file(
        self,
    ) -> None:
        ws = self.workspace()
        shim = ws / harness.GH_SHIM
        self.assertEqual(shim.read_text(), harness.GH_SHIM_TEXT.format(lib=".epicycle/v0.9.0/lib"))
        self.assertTrue(os.access(shim, os.X_OK))
        settings = json.loads((ws / harness.CLAUDE_SETTINGS).read_text())
        hooks = [
            hook["command"]
            for entry in settings["hooks"]["SessionStart"]
            for hook in entry["hooks"]
        ]
        self.assertEqual(hooks, [harness.ENV_HOOK])
        exports = self.dir / "session.env"
        for app in ({}, {"EPICYCLE_APP": "1", "EPICYCLE_APP_KEY": "key"}):
            with self.subTest(app=bool(app)):
                exports.write_text("")
                env = dict(self.env, CLAUDE_ENV_FILE=str(exports), **app)
                run("sh", "-c", hooks[0], cwd=ws, env=env)
                read = run(
                    "sh",
                    "-c",
                    '. "$CLAUDE_ENV_FILE"; printf "%s\\n%s\\n" "$EPICYCLE_AGENT" "$PATH"',
                    cwd=ws,
                    env=env,
                ).stdout.splitlines()
                self.assertEqual(read[0], "1")
                self.assertEqual(read[1].split(os.pathsep)[0], str(shim.parent))
        doctor = run(sys.executable, "-B", EPC, "doctor", cwd=ws, env=self.env, check=False)
        self.assertNotIn(".claude/", doctor.stdout + doctor.stderr)
        shim.chmod(0o644)
        doctor = run(sys.executable, "-B", EPC, "doctor", cwd=ws, env=self.env, check=False)
        self.assertIn(".claude/shims/gh lacks its executable mode", doctor.stdout + doctor.stderr)

    def test_the_harnesss_claude_settings_ask_before_an_edit_of_the_gh_shim(self) -> None:
        ws = self.workspace()
        ask = json.loads((ws / harness.CLAUDE_SETTINGS).read_text())["permissions"]["ask"]
        for entry in ("Edit(/.claude/shims/gh)", "Write(/.claude/shims/gh)"):
            self.assertIn(entry, ask)


def agent_parts(text: str) -> tuple[str, str, str]:
    _, front, body = text.split("---\n", 2)
    fields = dict(line.split(": ", 1) for line in front.splitlines())
    return fields["name"], fields["description"], body.strip("\n") + "\n"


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
                try:
                    import tomllib  # ty: ignore[import-not-found]
                except ImportError:  # Python before 3.11
                    continue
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
