"""epc doctor (bin/epc): one scope, the workspace, from anywhere in it."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import hoststub
import test_epicycle
from test_clone import snapshot
from test_epicycle import EPC
from test_epicycle import ROOT
from test_epicycle import KitTest
from test_epicycle import block
from test_epicycle import git
from test_epicycle import git_reporting
from test_epicycle import merge_update
from test_epicycle import run
from test_epicycle import update_worktree
from test_epicycle import with_block
from test_settings import REPO
from test_settings import HostCase
from test_settings import on_terminal

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import harness  # noqa: E402
from epicycle import hooks  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import sync  # noqa: E402
from epicycle import workspace  # noqa: E402


def setUpModule() -> None:
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    test_epicycle.tearDownModule()


class DoctorTest(KitTest):
    def task(self, path: Path, branch: str = "feat/x", task: str = "1.1") -> Path:
        folder = path.parent.parent / ".tasks" / branch / task / path.name
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            f"task/{branch}/{task}",
            folder,
            cwd=path,
        )
        return folder

    def test_epc_doctor_marks_its_lines_at_a_terminal_alone_and_elsewhere_names_each_kind_in_a_word(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        self.epc(update_worktree(path), "update", "v0.10.0")
        merge_update(path)
        (path / "CLAUDE.md").unlink()
        data = json.loads((path / "epicycle.json").read_text())
        del data["check"]
        (path / "epicycle.json").write_text(json.dumps(data))
        command = [str(EPC), "doctor"]
        env = dict(self.env, TERM="xterm", NO_COLOR="")

        status, shown, _ = on_terminal(command, ws, env, merged=True)
        self.assertEqual(status, 1, shown)
        self.assertIn("\033[31m✗\033[0m CLAUDE.md is missing", shown)
        self.assertIn("\n  pins v0.10.0", shown)
        self.assertIn("\033[33m!\033[0m main/consumer: consumer holds no check", shown)
        _, uncolored, _ = on_terminal(command, ws, dict(env, NO_COLOR="1"), merged=True)
        self.assertNotIn("\033", uncolored)
        self.assertIn("  ✗ CLAUDE.md is missing", uncolored)

        piped = subprocess.run(command, cwd=ws, env=env, capture_output=True, text=True)
        _, agent, _ = on_terminal(command, ws, dict(env, EPICYCLE_AGENT="1"), merged=True)
        for name, lines in (("a pipe", piped.stdout + piped.stderr), ("an agent", agent)):
            with self.subTest(name):
                self.assertNotIn("\033", lines)
                words = [
                    re.match(r"epc doctor: (failed|needs user|note|ok): ", line)
                    for line in lines.splitlines()
                ]
                self.assertTrue(all(words), lines)
                self.assertEqual(
                    {word[1] for word in words if word}, {"failed", "needs user", "note"}
                )

    def test_epc_doctor_passes_in_a_workspace_just_cloned_whose_repo_is_managed(self) -> None:
        path = self.consumer()
        remote = self.dir / "consumer.git"
        run("git", "clone", "-q", "--bare", path, remote, cwd=self.dir)
        outside = self.dir / "outside"
        outside.mkdir()
        self.epc(outside, "clone", remote, "--dir", "cloned")
        self.epc(outside / "cloned", "repo", "manage", "consumer")
        result = self.epc(outside / "cloned", "doctor")
        self.assertEqual(result.stderr, "")
        self.assertIn(f"epc doctor: ok: v0.9.0 ({test_epicycle.KIT_FIRST[:12]})", result.stdout)

    def test_epc_doctor_names_the_epc_repo_add_that_restores_a_missing_primary_checkout(
        self,
    ) -> None:
        path = self.consumer()
        remote = self.dir / "consumer.git"
        run("git", "clone", "-q", "--bare", path, remote, cwd=self.dir)
        outside = self.dir / "outside"
        outside.mkdir()
        self.epc(outside, "clone", remote, "--dir", "cloned")
        ws = outside / "cloned"
        self.epc(ws, "repo", "manage", "consumer")
        shutil.rmtree(ws / "main" / "consumer")
        result = self.epc(ws, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: main/consumer: the primary checkout of the repo consumer is missing; "
            f"run `epc repo add consumer={remote}`",
            result.stderr,
        )
        self.epc(ws, "repo", "add", f"consumer={remote}")
        self.assertEqual(self.epc(ws, "doctor").stderr, "")

    def test_epc_doctor_reports_a_missing_primary_checkout_whose_entry_breaks_the_schema(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        config = json.loads((ws / "epicycle.json").read_text())
        config["repos"]["app"] = {"check": "true"}
        config["repos"]["lib"] = "x"
        (ws / "epicycle.json").write_text(json.dumps(config))
        result = self.epc(ws, "doctor", ok=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(
            "epc doctor: failed: main/app: the primary checkout of the repo app is missing\n",
            result.stderr,
        )
        self.assertIn(
            "epc doctor: failed: main/lib: the primary checkout of the repo lib is missing\n",
            result.stderr,
        )

    def test_epc_doctor_in_a_workspace_names_a_missing_link_and_an_edited_settings_entry(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        (ws / ".claude" / "skills" / "skill-one").unlink()
        settings = ws / harness.CLAUDE_SETTINGS
        settings.write_text(
            settings.read_text().replace(json.dumps(harness.GUARD), '"epc guard --verbose"')
        )
        result = self.epc(ws, "doctor", ok=False)
        self.assertIn(
            "epc doctor: failed: the harness's .claude/skills/skill-one is missing", result.stderr
        )
        self.assertIn(
            "epc doctor: failed: the harness's .claude/settings.json lacks the guard hook `epc guard`",
            result.stderr,
        )
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 2)

    def test_epc_doctor_names_a_repo_the_workspace_config_repeats(self) -> None:
        path = self.consumer()
        config = path.parent.parent / "epicycle.json"
        text = config.read_text()
        config.write_text(
            text.replace('"repos": {', '"repos": {"consumer": {"remotes": {"origin": "u"}}, ', 1)
        )
        result = self.epc(path.parent.parent, "doctor", ok=False)
        self.assertIn(
            "epc doctor: failed: the workspace's epicycle.json: repos holds consumer more than once",
            result.stderr,
        )

    def test_epc_doctor_names_a_repo_pinned_at_another_release_than_the_workspace_and_where_to_update(
        self,
    ) -> None:
        ahead = self.consumer(ws="ahead")
        self.epc(update_worktree(ahead), "update", "v0.10.0")
        merge_update(ahead)
        behind = self.consumer(ws="behind", workspace_pin=("v0.10.0", None))
        for path, pins, where in (
            (ahead, ("v0.10.0", "v0.9.0"), str(ahead.parent.parent.resolve())),
            (behind, ("v0.9.0", "v0.10.0"), "a task worktree of consumer"),
        ):
            with self.subTest(ws=path.parent.parent.name):
                out = self.epc(path.parent.parent, "doctor").stdout
                (line,) = [line for line in out.splitlines() if "note: main/consumer: pins" in line]
                self.assertRegex(line, rf"{pins[0]}\b.*{pins[1]}\b")
                self.assertTrue(line.endswith(f"`epc update` in {where}"), line)

    def test_epc_doctor_names_no_version_folder_that_a_linked_worktree_off_the_layouts_places_alone_pins(
        self,
    ) -> None:
        path = self.consumer()
        for rel in ("odd/place", ".wts/dot"):
            worktree = path.parent.parent / rel
            git(
                "-c",
                "core.hooksPath=/dev/null",
                "worktree",
                "add",
                "-q",
                "-b",
                f"feat/{worktree.name}",
                worktree,
                cwd=path,
            )
        self.epc(path.parent.parent / "odd" / "place", "update", "v0.10.0")
        self.assertEqual(self.versions(path), ["v0.10.0", "v0.9.0"])
        self.assertNotIn(".epicycle/", self.epc(path.parent.parent, "doctor").stdout)

    def test_epc_doctor_names_a_version_folder_no_checkout_and_not_the_workspace_pins_and_none_that_a_task_worktree_alone_pins(
        self,
    ) -> None:
        path = self.consumer()
        task = self.task(path)
        self.epc(task, "update", "v0.10.0")
        self.assertEqual(self.versions(path), ["v0.10.0", "v0.9.0"])
        self.assertNotIn(".epicycle/", self.epc(path.parent.parent, "doctor").stdout)
        git("worktree", "remove", "--force", task, cwd=path)
        result = self.epc(path.parent.parent, "doctor")
        self.assertIn(
            "epc doctor: note: .epicycle/v0.10.0 is a version folder no checkout and not the workspace pins",
            result.stdout,
        )
        self.assertNotIn(".epicycle/v0.9.0", result.stdout)

    def test_epc_doctor_fix_deletes_an_unpinned_version_folder_and_keeps_a_task_worktrees(
        self,
    ) -> None:
        path = self.consumer()
        self.epc(self.task(path), "update", "v0.10.0")
        (path.parent.parent / ".epicycle" / "v0.8.0").mkdir()
        self.epc(path.parent.parent, "doctor", "--fix", ok=None)
        self.assertEqual(self.versions(path), ["v0.10.0", "v0.9.0"])

    def test_epc_doctor_fix_writes_a_missing_harness_file_and_shim_and_then_prints_doctors_report(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        link = ws / ".claude" / "skills" / "skill-one"
        shim = path / ".git" / "hooks" / "pre-commit"
        link.unlink()
        shim.unlink()
        result = self.epc(ws, "doctor", "--fix")
        self.assertTrue(link.is_symlink())
        self.assertEqual(shim.read_text(), hooks.shim("pre-commit"))
        self.assertEqual(result.stderr, "")
        lines = result.stdout.splitlines()
        self.assertEqual(lines[-1], f"epc doctor: ok: v0.9.0 ({test_epicycle.KIT_FIRST[:12]})")
        self.assertIn(".claude/skills", "\n".join(lines[:-1]))

    def test_epc_doctor_fix_reports_a_failed_local_fix_and_exits_1(self) -> None:
        path = self.consumer()
        ws = path.parent.parent
        feature = ws / "feat/x" / "consumer"
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/x",
            feature,
            cwd=path,
        )
        (feature / "epicycle.json").write_text("{ broken")
        (ws / ".epicycle" / "v0.8.0").mkdir()
        result = self.epc(ws, "doctor", "--fix", ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn(str(feature / "epicycle.json"), result.stderr)
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 1)

    def test_epc_doctor_fix_of_a_config_epc_sync_refuses_changes_nothing_and_names_the_field(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        config = ws / "epicycle.json"
        held = json.loads(config.read_text())
        (ws / ".epicycle" / "v0.8.0").mkdir()
        (ws / ".claude" / "skills" / "skill-one").unlink()
        entry = dict(held["repos"]["consumer"], check=3)
        for case, data, field, command in (
            ("check", dict(held, repos={"consumer": entry}), "check", ("doctor", "--fix")),
            ("version --fix", dict(held, version=7), "version", ("doctor", "--fix")),
            ("entry", dict(held, repos={"consumer": 3}), "consumer", ("doctor", "--fix")),
            ("version list", dict(held, version=["v0.9.0"]), "version", ("doctor",)),
        ):
            with self.subTest(case=case):
                config.write_text(json.dumps(data))
                result = self.epc(ws, *command, ok=False)
                self.assertNotIn("Traceback", result.stderr)
                self.assertRegex(result.stderr, rf"(?m)^epc doctor: failed: .*{field}")
                self.assertTrue((ws / ".epicycle" / "v0.8.0").is_dir())
                self.assertFalse((ws / ".claude" / "skills" / "skill-one").is_symlink())

    def test_epc_doctor_fix_refuses_a_git_below_the_floor(self) -> None:
        path = self.consumer()
        env = git_reporting(self.dir / "old-git", self.env)
        result = run(EPC, "doctor", "--fix", cwd=path.parent.parent, env=env, check=False)
        self.assertEqual(
            (result.returncode, result.stderr),
            (1, "epc doctor: failed: needs git 2.39 or later; found git 2.38.1\n"),
        )

    def test_a_version_folder_naming_no_release_a_link_or_holding_git_is_not_unused(
        self,
    ) -> None:
        ws = self.dir / "versions"
        folder = ws / ".epicycle"
        for name in ("v0.9.0", "v0.10.0", "notes", "v0.11.0/.git", "v0.12.0"):
            (folder / name).mkdir(parents=True)
        (folder / "v0.12.0" / ".git").write_text("gitdir: elsewhere\n")
        (self.dir / "kept").mkdir()
        (folder / "v0.13.0").symlink_to(self.dir / "kept")
        found = sync.unused_versions(layout.Workspace(ws, {}, "v0.9.0"))
        self.assertEqual(found, ([folder / "v0.10.0"], []))

    def test_epc_doctor_names_a_checkout_whose_gh_resolved_is_another_remote_s_with_its_fix(
        self,
    ) -> None:
        path = self.consumer()
        git("remote", "add", "upstream", "https://example.invalid/upstream.git", cwd=path)
        git("config", "remote.upstream.gh-resolved", "base", cwd=path)
        result = self.epc(path.parent.parent, "doctor", ok=False)
        at = f"git -C {path.resolve()} config"
        self.assertIn(
            "epc doctor: failed: main/consumer: gh's default repo is the remote upstream, and agents work in "
            f"origin; make it origin: {at} --unset-all remote.upstream.gh-resolved && "
            f"{at} remote.origin.gh-resolved base\n",
            result.stderr,
        )

    def test_epc_doctor_names_a_missing_shim_in_a_repo_holding_epicycle_json(self) -> None:
        path = self.consumer()
        (path / ".git" / "hooks" / "pre-commit").unlink()
        result = self.epc(path.parent.parent, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: main/consumer: the shim {(path / '.git' / 'hooks' / 'pre-commit').resolve()} is missing; "
            "run `epc sync`",
            result.stderr,
        )

    def test_epc_doctor_names_core_hooks_path_set_in_a_managed_primary_checkout_with_its_fix(
        self,
    ) -> None:
        path = self.consumer()
        git("config", "core.hooksPath", ".githooks", cwd=path)
        result = self.epc(path.parent.parent, "doctor", ok=False)
        self.assertEqual(
            result.stderr,
            "epc doctor: failed: main/consumer: core.hooksPath is .githooks, which turns the shims "
            "aside; run `epc sync`\n",
        )

    def test_epc_doctor_passes_on_a_primary_checkout_holding_its_own_epicycle_folder_a_skill_link_into_it_and_a_hook_in_its_own_agent_settings(
        self,
    ) -> None:
        path = self.consumer()
        (path / ".epicycle" / "skills" / "own-skill").mkdir(parents=True)
        (path / ".epicycle" / "skills" / "own-skill" / "SKILL.md").write_text("# Own skill\n")
        (path / ".claude" / "skills").mkdir(parents=True)
        os.symlink("../../.epicycle/skills/own-skill", path / ".claude" / "skills" / "own-skill")
        hooks = [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": command}]}
            for command in ("fmt", "epc guard")
        ]
        (path / harness.CLAUDE_SETTINGS).write_text(json.dumps({"hooks": {"PreToolUse": hooks}}))
        test_epicycle.commit(path, "chore: own skill and settings")
        self.harness(path)
        result = self.epc(path.parent.parent, "doctor")
        self.assertEqual(result.stderr, "")

    def test_epc_doctor_names_nothing_for_workspace_agent_settings_holding_the_guard_hook_beside_a_hook_whose_command_is_epc_guard(
        self,
    ) -> None:
        ws = self.consumer().parent.parent
        settings = ws / harness.CLAUDE_SETTINGS
        data = json.loads(settings.read_text())
        data["hooks"]["PreToolUse"].append(
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "epc guard"}]}
        )
        settings.write_text(json.dumps(data, indent=2) + "\n")
        result = self.epc(ws, "doctor")
        self.assertEqual(result.stderr, "")
        self.assertNotIn("settings.json", result.stdout)

    def test_epc_doctor_passes_in_a_several_repo_workspace_holding_a_repo_without_epicycle_json_whose_own_core_hookspath_is_set(
        self,
    ) -> None:
        ws = self.dir / "ws"
        repos: dict[str, dict[str, object]] = {
            name: {"remotes": {"origin": f"https://example.invalid/{name}.git"}}
            for name in ("app", "lib")
        }
        repos["app"]["managed"] = True
        ws.mkdir()
        (ws / "epicycle.json").write_text(
            json.dumps(
                {"repos": repos, "version": "v0.9.0", "commit": test_epicycle.KIT_FIRST}, indent=2
            )
            + "\n"
        )
        app, lib = ws / "main" / "app", ws / "main" / "lib"
        for repo in (app, lib):
            run("git", "init", "-q", "-b", "main", repo, cwd=self.dir)
        shutil.copytree(test_epicycle.FIXTURES / "consumers" / "consumer", app, dirs_exist_ok=True)
        test_epicycle.commit(app, "chore: start")
        self.epc(app, "install", "v0.9.0")
        (lib / "README.md").write_text("# lib\n")
        test_epicycle.commit(lib, "chore: start")
        git("config", "core.hooksPath", ".husky", cwd=lib)
        self.epc(ws, "install")
        result = self.epc(ws, "doctor")
        self.assertEqual(result.stderr, "")

    def test_epc_doctor_names_no_claude_md_of_a_repo_without_epicycle_json(self) -> None:
        path = self.consumer()
        (path / "epicycle.json").unlink()
        (path / "CLAUDE.md").write_text("# Notes\n")
        result = self.epc(path.parent.parent, "doctor")
        self.assertNotIn("CLAUDE.md", result.stdout + result.stderr)

    def unmanage(self, ws: Path) -> None:
        config = json.loads((ws / "epicycle.json").read_text())
        del config["repos"]["consumer"]["managed"]
        (ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")

    def test_epc_doctor_names_epc_repo_manage_for_an_unmanaged_repo_holding_epicycle_json(
        self,
    ) -> None:
        ws = self.consumer().parent.parent
        self.unmanage(ws)
        self.epc(ws, "install")
        result = self.epc(ws, "doctor")
        self.assertEqual(result.stderr, "")
        (named,) = [line for line in result.stdout.splitlines() if "main/consumer" in line]
        self.assertTrue(named.startswith("epc doctor: needs user: "), named)
        self.assertIn("`epc repo manage consumer`", named)
        self.assertNotIn("conventions note", result.stdout)

    def test_the_version_an_unmanaged_repos_epicycle_json_pins_is_unused(self) -> None:
        ws = self.dir / "versions"
        (ws / ".epicycle" / "v0.10.0").mkdir(parents=True)
        for name in ("app", "lib"):
            git("init", "-q", "-b", "main", ws / "main" / name, cwd=self.dir)
        (ws / "main" / "lib" / "epicycle.json").write_text('{"version": "v0.10.0"}')
        for managed, unused in ((False, [ws / ".epicycle" / "v0.10.0"]), (True, [])):
            with self.subTest(managed=managed):
                workspace = layout.Workspace(ws, {"app": {}, "lib": {"managed": managed}}, "v0.9.0")
                self.assertEqual(sync.unused_versions(workspace), (unused, []))

    def test_epc_doctor_names_an_unmanaged_repo_without_its_conventions_note(self) -> None:
        path = self.consumer()
        ws = path.parent.parent
        git("rm", "-q", "epicycle.json", cwd=path)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: leave epicycle", cwd=path)
        self.unmanage(ws)
        named = (
            "epc doctor: note: main/consumer: the unmanaged repo consumer lacks its conventions note "
            ".notes/unmanaged/consumer.md; the deliver skill writes it before the repo's first feature\n"
        )
        self.assertIn(named, self.epc(ws, "doctor", ok=None).stdout)
        (ws / ".notes" / "unmanaged").mkdir(parents=True)
        (ws / ".notes" / "unmanaged" / "consumer.md").write_text("# consumer\n")
        self.assertNotIn("conventions note", self.epc(ws, "doctor", ok=None).stdout)

    def test_epc_doctor_of_an_unmanaged_repo_whose_primary_checkout_is_missing_names_the_missing_checkout_and_no_stale_harness(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        git("rm", "-q", "epicycle.json", cwd=path)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: leave epicycle", cwd=path)
        self.unmanage(ws)
        self.harness(path)
        self.assertIn("\n@.notes/unmanaged/consumer.md\n", (ws / "AGENTS.md").read_text())
        shutil.rmtree(path)
        result = self.epc(ws, "doctor", ok=False)
        self.assertIn(
            "epc doctor: failed: main/consumer: the primary checkout of the repo consumer is missing",
            result.stderr,
        )
        self.assertNotIn("the harness", result.stdout + result.stderr)

    def test_epc_doctor_names_no_conventions_note_for_a_repo_holding_epicycle_json(self) -> None:
        result = self.epc(self.consumer().parent.parent, "doctor")
        self.assertNotIn("conventions note", result.stdout + result.stderr)

    def test_epc_doctor_names_a_claude_md_importing_no_agents_md_in_a_repo_holding_epicycle_json(
        self,
    ) -> None:
        path = self.consumer()
        (path / "CLAUDE.md").write_text("# Notes\n")
        result = self.epc(path.parent.parent, "doctor", ok=False)
        self.assertIn(
            "epc doctor: failed: main/consumer: CLAUDE.md imports no AGENTS.md; add the line @AGENTS.md\n",
            result.stderr,
        )

    def test_epc_doctor_names_a_repo_without_a_check(self) -> None:
        path = self.consumer()
        config = json.loads((path / "epicycle.json").read_text())
        del config["check"]
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        result = self.epc(path.parent.parent, "doctor")
        self.assertIn(
            "epc doctor: needs user: main/consumer: consumer holds no check; declare check.feature in its "
            "epicycle.json\n",
            result.stdout,
        )
        config["check"] = {"commit": "true"}
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.assertNotIn("holds no check", self.epc(path.parent.parent, "doctor").stdout)
        (path / "epicycle.json").unlink()
        out = self.epc(path.parent.parent, "doctor", ok=None).stdout
        said = [line for line in out.splitlines() if "consumer holds no check" in line]
        self.assertEqual(said, [])
        self.assertIn(
            "epc doctor: note: main/consumer: its default branch holds no epicycle.json; "
            "its check applies once a branch adding it merges\n",
            out,
        )
        self.assertNotIn("workspace's entry", out)

    def test_epc_doctor_names_a_repo_without_claude_md(self) -> None:
        path = self.consumer()
        (path / "CLAUDE.md").unlink()
        result = self.epc(path.parent.parent, "doctor", ok=False)
        self.assertIn(
            "epc doctor: failed: main/consumer: CLAUDE.md is missing; run `epc install` in a task "
            "worktree of consumer\n",
            result.stderr,
        )

    def test_epc_doctor_names_a_claude_md_that_is_a_directory(self) -> None:
        path = self.consumer()
        (path / "CLAUDE.md").unlink()
        (path / "CLAUDE.md").mkdir()
        result = self.epc(path.parent.parent, "doctor", ok=False)
        self.assertIn(
            "epc doctor: failed: main/consumer: CLAUDE.md is no file; in a task worktree of consumer, "
            "delete CLAUDE.md, then run `epc install`\n",
            result.stderr,
        )

    def test_epc_doctor_names_a_claude_md_link_pointing_at_nothing(self) -> None:
        path = self.consumer()
        (path / "CLAUDE.md").unlink()
        (path / "CLAUDE.md").symlink_to("GONE.md")
        result = self.epc(path.parent.parent, "doctor", ok=False)
        self.assertIn(
            "epc doctor: failed: main/consumer: link CLAUDE.md is broken, pointing at GONE.md; in a task worktree of consumer, "
            "delete the link, then run `epc install`\n",
            result.stderr,
        )
        self.assertNotIn("CLAUDE.md is missing", result.stderr)

    def test_epc_doctor_names_a_workspace_entrys_check_that_the_repos_epicycle_json_also_holds(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        config = json.loads((ws / "epicycle.json").read_text())
        config["repos"]["consumer"]["check"] = "true"
        (ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        result = self.epc(ws, "doctor")
        self.assertIn(
            "epc doctor: note: main/consumer: the workspace's entry for consumer holds check, which its "
            "epicycle.json holds too; delete it from the entry\n",
            result.stdout,
        )

    def test_epc_doctor_takes_the_repos_epicycle_json_from_its_default_branch_for_the_workspace_entrys_check(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        config = json.loads((ws / "epicycle.json").read_text())
        config["repos"]["consumer"]["checkout"] = {"setup": "true"}
        (ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        own = json.loads((path / "epicycle.json").read_text())
        own["checkout"] = {"setup": "true"}
        (path / "epicycle.json").write_text(json.dumps(own, indent=2) + "\n")
        self.assertNotIn("holds checkout", self.epc(ws, "doctor").stdout)
        git("rm", "-q", "--cached", "epicycle.json", cwd=path)
        git(
            "-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: untrack the config", cwd=path
        )
        config["repos"]["consumer"]["check"] = "true"
        (ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.assertNotIn("delete it from the entry", self.epc(ws, "doctor", ok=None).stdout)

    def test_epc_doctor_names_each_missing_version_folder_and_its_fix_alone_fetches_them(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        shutil.rmtree(ws / ".epicycle")
        before = snapshot(ws)
        result = self.epc(path, "doctor", ok=False)
        folder = (ws / ".epicycle" / "v0.9.0").resolve()
        named = [line for line in result.stderr.splitlines() if str(folder) in line]
        self.assertEqual(len(named), 2, result.stderr)
        self.assertIn("main/consumer: ", named[1])
        for line in named:
            self.assertIn("`epc sync`", line)
        self.assertEqual(snapshot(ws), before)
        self.epc(path, "doctor", "--fix")
        self.assertEqual(self.versions(path), ["v0.9.0"])

    def test_epc_doctor_called_in_a_task_worktree_reports_what_it_reports_at_the_workspace_root(
        self,
    ) -> None:
        path = self.consumer()
        task = self.task(path)
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(agents.replace("second bullet", "third bullet"))
        (path.parent.parent / ".claude" / "skills" / "skill-two").unlink()
        at_root = self.epc(path.parent.parent, "doctor", ok=False)
        self.assertIn("epc doctor: failed: main/consumer: AGENTS.md", at_root.stderr)
        for cwd in (task, path, path.parent.parent / ".tasks"):
            with self.subTest(cwd=cwd):
                result = self.epc(cwd, "doctor", ok=False)
                self.assertEqual((result.stdout, result.stderr), (at_root.stdout, at_root.stderr))

    def test_epc_doctor_passes_while_a_task_worktrees_marked_block_differs_from_its_pinned_versions(
        self,
    ) -> None:
        path = self.consumer()
        task = self.task(path)
        agents = (task / "AGENTS.md").read_text()
        (task / "AGENTS.md").write_text(
            with_block(agents, "block-one", "Text of the task's own.\n")
        )
        self.assertEqual(
            block((task / "AGENTS.md").read_text(), "block-one"), "Text of the task's own.\n"
        )
        self.epc(task, "doctor")

    def test_epc_doctor_outside_a_workspace_refuses_naming_epc_setup(self) -> None:
        plain = self.dir / "plain"
        plain.mkdir()
        kit = self.dir / "kit"
        shutil.copytree(ROOT / "bin", kit / "bin")
        shutil.copytree(ROOT / "lib", kit / "lib", ignore=shutil.ignore_patterns("__pycache__"))
        (kit / "epicycle.json").write_text(json.dumps({"check": "true"}))
        run("git", "init", "-q", "-b", "main", kit, cwd=self.dir)
        for cwd in (plain, kit):
            with self.subTest(cwd=cwd.name):
                result = self.epc(cwd, "doctor", ok=False)
                self.assertEqual(
                    (result.stdout, result.stderr),
                    ("", "epc doctor: failed: runs inside a workspace; run `epc setup`\n"),
                )


class AppTest(HostCase):
    NO_APP = (
        "epc doctor: needs user: no agents' app; the user runs `epc agent setup` in a terminal, "
        "or sets EPICYCLE_APP and EPICYCLE_APP_KEY\n"
    )

    def configure(self) -> Path:
        """The key's path."""
        folder = Path(self.env["XDG_CONFIG_HOME"]) / "epicycle"
        folder.mkdir(mode=0o700)
        key = folder / "agents.pem"
        key.write_text(hoststub.app_key())
        key.chmod(0o600)
        (folder / "agent.json").write_text(json.dumps({"app": 1, "key": str(key)}))
        return key

    def app_lines(self, run: subprocess.CompletedProcess[str]) -> list[str]:
        return [
            line
            for line in (run.stdout + run.stderr).splitlines()
            if any(word in line for word in ("agents'", "app's key", "openssl"))
        ]

    def test_epc_doctor_names_a_workspace_whose_agents_have_no_app_naming_epc_agent_setup_and_exits_0(
        self,
    ) -> None:
        run = self.epc(self.ws, "doctor")
        self.assertIn(self.NO_APP, run.stdout)
        self.assertEqual(run.stderr, "")

    def test_epc_doctor_names_a_missing_key_and_fails(self) -> None:
        key = self.configure()
        key.unlink()
        run = self.epc(self.ws, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: the app's key {key} is missing; restore the key, or the user runs `epc agent setup` for a new app\n",
            run.stderr,
        )

    def test_epc_doctor_names_a_key_wider_than_600_and_a_config_folder_wider_than_700_each_with_its_chmod_and_fails(
        self,
    ) -> None:
        key = self.configure()
        key.chmod(0o644)
        key.parent.chmod(0o755)
        run = self.epc(self.ws, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: the app's key {key} has mode 644, wider than 600; run `chmod 600 {key}`\n",
            run.stderr,
        )
        self.assertIn(
            f"epc doctor: failed: the agents' config folder {key.parent} has mode 755, wider than 700; run "
            f"`chmod 700 {key.parent}`\n",
            run.stderr,
        )
        self.assertEqual(run.stderr.count("epc doctor: failed: "), 2)

    def test_epc_doctor_names_a_key_openssl_cannot_sign_with_and_fails(self) -> None:
        key = self.configure()
        key.write_text("no key\n")
        run = self.epc(self.ws, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: openssl cannot sign with the app's key {key}: ", run.stderr
        )
        self.env = dict(self.env, EPICYCLE_APP="1", EPICYCLE_APP_KEY="no key\n")
        run = self.epc(self.ws, "doctor", ok=False)
        self.assertIn(
            "epc doctor: failed: openssl cannot sign with the app's key EPICYCLE_APP_KEY: ",
            run.stderr,
        )

    def test_epc_doctor_names_openssl_missing_from_path_where_an_app_is_configured_and_leaves_it_unnamed_without_one(
        self,
    ) -> None:
        tools = self.dir / "tools"
        tools.mkdir()
        for name, path in (
            ("git", shutil.which("git")),
            ("python3", sys.executable),
            ("dirname", shutil.which("dirname")),
            ("true", shutil.which("true")),
        ):
            assert path is not None
            (tools / name).symlink_to(path)
        # The tests' epc, which finds its lib through dirname, serves doctor's `epc lock -- true`.
        (tools / "epc").write_text(f'#!/bin/sh\nexec "{test_epicycle.KIT_BIN / "epc"}" "$@"\n')
        (tools / "epc").chmod(0o755)
        self.env = dict(self.env, PATH=str(tools))
        self.assertNotIn("openssl", self.epc(self.ws, "doctor").stdout)
        self.configure()
        run = self.epc(self.ws, "doctor", ok=False)
        self.assertIn(
            "epc doctor: failed: signing the app's token needs openssl; install openssl on PATH\n",
            run.stderr,
        )

    def test_epc_doctor_names_a_repo_the_installation_leaves_out_with_the_install_page(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=["owner/other"])
        run = self.epc(self.ws, "doctor")
        self.assertEqual(
            self.app_lines(run),
            [
                f"epc doctor: needs user: main/consumer: the agents' app agents is not installed on {REPO}; install the app at "
                "https://github.com/apps/agents/installations/new"
            ],
        )

    def test_epc_doctor_names_no_app_problem_where_the_app_is_installed_on_every_repo(self) -> None:
        self.configure()
        self.host.app(installed=[REPO])
        run = self.epc(self.ws, "doctor")
        self.assertEqual(self.app_lines(run), [])
        self.assertIn(f"/repos/{REPO}/installation", self.host.requests)


class ForkTest(HostCase):
    def setUp(self) -> None:
        super().setUp()
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["consumer"]["remotes"]["upstream"] = (
            "https://github.com/upstream/consumer.git"
        )
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")

    def test_epc_doctor_names_a_repo_whose_origin_is_no_fork_of_its_upstream(self) -> None:
        fix = "list the repo origin forks as remotes.upstream in the workspace's epicycle.json, or rename that remote"
        for parent, held in (
            ("other/consumer", "it forks other/consumer"),
            (None, "it forks none"),
        ):
            with self.subTest(parent=parent):
                self.host.repo(REPO, parent=parent)
                run = self.epc(self.ws, "doctor", ok=False)
                self.assertIn(
                    f"epc doctor: failed: main/consumer: origin {REPO} is no fork of upstream upstream/consumer, "
                    f"{held}; {fix}\n",
                    run.stderr,
                )
        self.host.repo(REPO, parent="upstream/consumer")
        run = self.epc(self.ws, "doctor")
        self.assertNotIn("no fork", run.stdout + run.stderr)


class GhDefaultProblemTest(KitTest):
    def checkout(self, *remotes: str) -> Path:
        """A repository holding origin and remotes."""
        path = self.dir / "repo"
        git("init", "-q", path, cwd=self.dir)
        for remote in ("origin", *remotes):
            git("remote", "add", remote, f"https://example.invalid/{remote}.git", cwd=path)
        return path

    def problem(self, path: Path) -> str | None:
        with mock.patch.dict(os.environ, test_epicycle.ENV):
            return workspace.gh_default_problem(path)

    def test_origins_gh_resolved_naming_another_repo_is_named_with_its_fix(self) -> None:
        path = self.checkout()
        git("config", "remote.origin.gh-resolved", "acme/proj", cwd=path)
        self.assertEqual(
            self.problem(path),
            "gh's default repo is acme/proj, from remote.origin.gh-resolved, and agents work in "
            f"origin; make it origin: git -C {path} config remote.origin.gh-resolved base",
        )

    def test_the_remote_gh_picks_among_several_holding_gh_resolved_is_named(self) -> None:
        path = self.checkout("fork", "github")
        for remote in ("fork", "github", "origin"):
            git("config", f"remote.{remote}.gh-resolved", "base", cwd=path)
        at = f"git -C {path} config"
        self.assertEqual(
            self.problem(path),
            "gh's default repo is the remote github, and agents work in origin; make it origin: "
            f"{at} --unset-all remote.github.gh-resolved && {at} --unset-all "
            f"remote.fork.gh-resolved && {at} remote.origin.gh-resolved base",
        )

    def test_a_remote_named_upstream_ranks_as_gh_ranks_it(self) -> None:
        path = self.checkout("Upstream")
        for remote in ("Upstream", "origin"):
            git("config", f"remote.{remote}.gh-resolved", "base", cwd=path)
        at = f"git -C {path} config"
        self.assertEqual(
            self.problem(path),
            "gh's default repo is the remote Upstream, and agents work in origin; make it origin: "
            f"{at} --unset-all remote.Upstream.gh-resolved && {at} remote.origin.gh-resolved base",
        )


if __name__ == "__main__":
    unittest.main()
