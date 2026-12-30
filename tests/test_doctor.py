"""epc doctor (bin/epc): one scope, the workspace, from anywhere in it."""

from __future__ import annotations

import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import unittest
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

import hoststub
import test_epicycle
from hoststub import HostStub
from test_epicycle import EPC
from test_epicycle import ROOT
from test_epicycle import KitTest
from test_epicycle import git
from test_epicycle import git_reporting
from test_epicycle import release_epc
from test_epicycle import run
from test_provider import REPO
from test_provider import TOKEN
from test_provider import holds

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config as kit_config  # noqa: E402
from epicycle import doctor  # noqa: E402
from epicycle import harness  # noqa: E402
from epicycle import hooks  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import workspace  # noqa: E402

ORG = "owner"
OTHER = f"{ORG}/other"
AGENT = "octo-agent"


def setUpModule() -> None:
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    test_epicycle.tearDownModule()


class HostCase(KitTest):
    def setUp(self) -> None:
        super().setUp()
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo(REPO)
        self.host.settings(REPO)
        self.ws = self.dir / "ws"
        for folder in ("ws", "cache"):
            test_epicycle.copy_tree(test_epicycle.template() / folder, self.dir / folder)
        self.harness(self.ws / "main" / "consumer")
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["consumer"]["remotes"]["origin"] = f"https://github.com/{REPO}.git"
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.env = dict(self.env, **self.host.env())

    def doctor(self) -> list[str]:
        run = self.epc(self.ws, "doctor")
        self.assertEqual(self.host.writes, [])
        self.assertEqual(run.stderr, "")
        return [line for line in run.stdout.splitlines() if REPO in line]


def workspace_of(root: Path, entry: Mapping[str, object]) -> layout.Workspace:
    """A workspace at root whose one repo, consumer, has entry."""
    return layout.Workspace(root, {"consumer": dict(entry)})


def on_terminal(
    command: list[str],
    cwd: str | Path,
    env: Mapping[str, str],
    answer: str | Sequence[str] | None = None,
    merged: bool = False,
) -> tuple[int, str, str]:
    """Returns (exit status, what the terminal shows, stderr).
    answer is typed at each question, one ending "[y/N] " or "): ";
    a sequence answers one question each, in order.
    merged puts stderr on the terminal too, and returns none."""
    main, terminal = pty.openpty()
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=terminal,
            stdout=terminal,
            stderr=terminal if merged else subprocess.PIPE,
        )
    finally:
        os.close(terminal)
    shown = b""
    typed = [answer] if isinstance(answer, str) else list(answer or ())
    try:
        while True:
            ready, _, _ = select.select([main], [], [], 60)
            if not ready:
                process.kill()
                raise AssertionError(f"the terminal showed nothing new within 60s: {shown!r}")
            try:
                chunk = os.read(main, 4096)
            except OSError:  # the terminal closed with the command's exit
                break
            if not chunk:
                break
            shown += chunk
            if typed and shown.endswith((b"[y/N] ", b"): ")):
                os.write(main, typed.pop(0).encode())
    finally:
        os.close(main)
    stderr = ""
    if process.stderr is not None:
        stderr = process.stderr.read().decode()
        process.stderr.close()
    return process.wait(60), shown.decode().replace("\r\n", "\n"), stderr


class DoctorCase(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.answers[f"/users/{AGENT}"] = {"login": AGENT, "type": "User"}
        self.primary = self.ws / "main" / "consumer"

    def app(self, installed: tuple[str, ...] = (REPO,)) -> None:
        folder = Path(self.env["XDG_CONFIG_HOME"]) / "epicycle"
        folder.mkdir(mode=0o700, exist_ok=True)
        key = folder / "agents.pem"
        key.write_text(hoststub.app_key())
        key.chmod(0o600)
        (folder / "agent.json").write_text(json.dumps({"app": 1, "key": str(key)}))
        self.host.app(installed=list(installed))

    def organization(self) -> None:
        """REPO in an organization, AGENT named; its rules ask the team captains."""
        self.host.settings(REPO)
        self.host.organization(ORG)
        self.host.permission(REPO, AGENT, "write")
        self.host.team(REPO, 1, "captains")
        self.host.team_approval(REPO, 1)
        self.name_account(AGENT)

    def name_account(self, login: object) -> None:
        self.edit_config(self.ws, agent={"account": login})

    def no_account(self) -> None:
        """The workspace names no identity, so the machine's agent.json holds it."""
        path = self.ws / "epicycle.json"
        data = json.loads(path.read_text())
        del data["agent"]
        path.write_text(json.dumps(data))

    def second_repo(self) -> None:
        """Adds the repo other to the workspace, which names AGENT."""
        other = self.ws / "main" / "other"
        test_epicycle.copy_tree(self.primary, other)
        workspace = json.loads((self.ws / "epicycle.json").read_text())
        workspace["repos"]["other"] = {"remotes": {"origin": f"https://github.com/{ORG}/other"}}
        (self.ws / "epicycle.json").write_text(json.dumps(workspace))
        self.harness(self.primary)
        self.host.repo(OTHER)
        self.host.settings(OTHER)
        self.host.permission(OTHER, AGENT, "write")
        self.name_account(AGENT)

    def found(self, *args: str, ok: bool = True) -> list[str]:
        """doctor's lines naming the organization, the app or one of its repos.
        ok: whether doctor finds no problem."""
        run = self.epc(self.ws, "doctor", *args, ok=ok)
        self.assertEqual(self.host.writes, [])
        self.assertEqual(run.stderr == "", ok, run.stderr)
        return [
            line
            for line in (run.stdout + run.stderr).splitlines()
            if (ORG in line or "agents' app" in line) and "no agents' app" not in line
        ]


class DoctorTest(KitTest):
    def task(self, path: Path, branch: str = "feat/x", task: str = "1.1") -> Path:
        folder = path.parent.parent / ".tasks" / branch / task / path.name
        git(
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
        (ws / ".gitignore").unlink()
        (ws / ".gitignore").symlink_to("main/consumer/.gitignore")
        data = json.loads((path / "epicycle.json").read_text())
        del data["check"]
        (path / "epicycle.json").write_text(json.dumps(data))
        (ws / ".claude" / "skills" / "skill-two").unlink()
        command = [str(release_epc(test_epicycle.TMP, self.release)), "doctor"]
        env = dict(self.env, TERM="xterm", NO_COLOR="")

        status, shown, _ = on_terminal(command, ws, env, merged=True)
        self.assertEqual(status, 1, shown)
        self.assertRegex(shown, "\033\\[31m✗\033\\[0m .*skill-two is missing")
        self.assertIn("\n  the harness: .gitignore is a link", shown)
        self.assertIn("\033[33m!\033[0m main/consumer: consumer has no check", shown)
        _, uncolored, _ = on_terminal(command, ws, dict(env, NO_COLOR="1"), merged=True)
        self.assertNotIn("\033", uncolored)
        self.assertRegex(uncolored, "  ✗ .*skill-two is missing")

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

    def test_epc_doctor_passes_in_a_workspace_epc_clone_just_built(self) -> None:
        path = self.consumer()
        remote = self.dir / "consumer.git"
        run("git", "clone", "-q", "--bare", path, remote, cwd=self.dir)
        outside = self.dir / "outside"
        outside.mkdir()
        self.epc(outside, "clone", remote, "--dir", "cloned")
        result = self.epc(outside / "cloned", "doctor")
        self.assertEqual(result.stderr, "")
        self.assertIn("epc doctor: ok: kit v0.9.0", result.stdout)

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
            "epc doctor: failed: the harness's .claude/settings.json differs from what epc writes in "
            "hooks.PreToolUse; run `epc sync`",
            result.stderr,
        )
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 2)

    def test_epc_doctor_names_the_settings_file_whose_disableallhooks_counts(self) -> None:
        path = self.consumer()
        ws = path.parent.parent.resolve()
        user = ws.parent / "claude" / "settings.json"
        user.parent.mkdir()
        shared, local = ws / harness.CLAUDE_SETTINGS, ws / harness.LOCAL_SETTINGS
        kits = json.loads(shared.read_text())
        self.env["CLAUDE_CONFIG_DIR"] = str(user.parent)
        for states, named in (
            ({}, None),
            ({shared: True}, shared),
            ({shared: False, user: True}, user),
            ({shared: True, user: False}, None),
            ({user: True, local: False}, None),
            ({user: False, local: True}, local),
        ):
            with self.subTest([(file.name, state) for file, state in states.items()]):
                for file in (shared, user, local):
                    data = dict(kits) if file == shared else {}
                    if file in states:
                        data["disableAllHooks"] = states[file]
                    file.write_text(json.dumps(data))
                result = self.epc(ws, "doctor", ok=named is None)
                expected = (
                    f"epc doctor: failed: {named} sets disableAllHooks to true; "
                    "delete the key there\n"
                )
                self.assertEqual(result.stderr, expected if named else "")

    def test_epc_doctor_in_a_session_whose_start_hook_did_not_run_says_what_to_check(self) -> None:
        ws = self.consumer().parent.parent.resolve()
        # The folder itself, not a path inside it.
        folder = re.escape(str(ws)) + r"(?![\w/])"
        usual = run(EPC, "doctor", cwd=ws, env=self.env, check=False)
        env = dict(self.env, CLAUDECODE="1")
        found = run(EPC, "doctor", cwd=ws, env=env, check=False)
        self.assertEqual(found.returncode, usual.returncode, found.stdout + found.stderr)
        (line,) = [line for line in found.stdout.splitlines() if "start hook" in line]
        self.assertIn("needs user: ", line)
        self.assertIn("`PATH`", line)
        self.assertRegex(line, folder)
        checked_out = run(EPC, "doctor", cwd=ws / "main" / "consumer", env=env, check=False)
        (line,) = [line for line in checked_out.stdout.splitlines() if "start hook" in line]
        self.assertRegex(line, folder)
        hooked = run(EPC, "doctor", cwd=ws, env=dict(env, EPICYCLE_AGENT="1"), check=False)
        self.assertNotIn("start hook", hooked.stdout)
        cloud = dict(env, CLAUDE_CODE_REMOTE_SESSION_ID="cse_first")
        found = run(EPC, "doctor", cwd=ws, env=cloud, check=False)
        (line,) = [line for line in found.stdout.splitlines() if "hooks do not run" in line]
        self.assertIn("`epc agent settings > ~/.claude/settings.json`", line)
        self.assertNotIn("`PATH`", line)
        settings = ws / ".claude" / "settings.local.json"
        settings.write_text('{"disableAllHooks": true}\n')
        found = run(EPC, "doctor", cwd=ws, env=env, check=False)
        (line,) = [line for line in found.stdout.splitlines() if "start hook" in line]
        self.assertIn(str(settings), line)
        self.assertRegex(line, folder)
        self.assertNotIn("`PATH`", line)

    def test_epc_doctor_names_a_repo_the_workspace_config_repeats(self) -> None:
        path = self.consumer()
        config = path.parent.parent / "epicycle.json"
        text = config.read_text()
        config.write_text(
            text.replace('"repos": {', '"repos": {"consumer": {"remotes": {"origin": "u"}}, ', 1)
        )
        result = self.epc(path.parent.parent, "doctor", ok=False)
        self.assertIn(
            f"{config} is not valid JSON: it has the key `consumer` twice",
            result.stderr,
        )

    def test_epc_doctor_fix_writes_a_missing_harness_file_and_then_prints_doctors_report(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        link = ws / ".claude" / "skills" / "skill-one"
        link.unlink()
        result = self.epc(ws, "doctor", "--fix")
        self.assertTrue(link.is_symlink())
        self.assertEqual(result.stderr, "")
        lines = result.stdout.splitlines()
        self.assertEqual(lines[-1], "epc doctor: ok: kit v0.9.0")
        self.assertIn(".claude/skills", "\n".join(lines[:-1]))

    @unittest.skipIf(os.geteuid() == 0, "root writes any file")
    def test_epc_doctor_fix_reports_a_failed_local_fix_and_exits_1(self) -> None:
        ws = self.consumer().parent.parent
        agents = ws / "AGENTS.md"
        agents.write_text("mine\n")
        agents.chmod(0o444)
        result = self.epc(ws, "doctor", "--fix", ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"`chmod u+w {agents.resolve()}`", result.stderr)

    def test_epc_doctor_fix_of_a_config_epc_sync_refuses_changes_nothing_and_names_the_field(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        config = ws / "epicycle.json"
        held = json.loads(config.read_text())
        (ws / ".claude" / "skills" / "skill-one").unlink()
        entry = dict(held["repos"]["consumer"], check=3)
        for case, data, field, command in (
            ("check", dict(held, repos={"consumer": entry}), "check", ("doctor", "--fix")),
            ("entry", dict(held, repos={"consumer": 3}), "consumer", ("doctor", "--fix")),
            ("unknown field", dict(held, future=1), "'future'.*delete the field", ("doctor",)),
        ):
            with self.subTest(case=case):
                config.write_text(json.dumps(data))
                result = self.epc(ws, *command, ok=False)
                self.assertNotIn("Traceback", result.stderr)
                self.assertRegex(result.stderr, rf"(?m)^epc doctor: failed: .*{field}")
                self.assertFalse((ws / ".claude" / "skills" / "skill-one").is_symlink())

    def test_epc_doctor_fix_refuses_a_git_below_the_floor(self) -> None:
        path = self.consumer()
        env = git_reporting(self.dir / "old-git", self.env)
        result = run(EPC, "doctor", "--fix", cwd=path.parent.parent, env=env, check=False)
        self.assertEqual(
            (result.returncode, result.stderr),
            (1, "epc doctor: failed: needs git 2.54 or later; found git 2.53.0\n"),
        )

    def test_epc_doctor_names_a_checkout_whose_gh_resolved_is_another_remote_s_with_its_fix(
        self,
    ) -> None:
        path = self.consumer()
        git("remote", "add", "upstream", "https://example.invalid/upstream.git", cwd=path)
        git("config", "remote.upstream.gh-resolved", "base", cwd=path)
        result = self.epc(path.parent.parent, "doctor", ok=False)
        at = f"git -C {path.resolve()} config"
        self.assertIn(
            f"; run `{at} --unset-all remote.upstream.gh-resolved`, then "
            f"`{at} remote.origin.gh-resolved base`\n",
            result.stderr,
        )
        self.assertIn("epc doctor: failed: main/consumer: ", result.stderr)

    def test_epc_doctor_names_a_clone_without_the_kits_hooks(self) -> None:
        path = self.consumer()
        git("config", "--remove-section", "hook.epc-pre-push", cwd=path)
        result = self.epc(path.parent.parent, "doctor", ok=False)
        (line,) = result.stderr.splitlines()
        self.assertIn("main/consumer: ", line)
        self.assertIn("hook.epc-pre-push", line)
        self.assertIn("run `epc sync`", line)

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
        repos = {
            name: {"remotes": {"origin": f"https://example.invalid/{name}.git"}}
            for name in ("app", "lib")
        }
        ws.mkdir()
        (ws / "epicycle.json").write_text(json.dumps({"repos": repos}, indent=2) + "\n")
        app, lib = ws / "main" / "app", ws / "main" / "lib"
        for repo in (app, lib):
            run("git", "init", "-q", "-b", "main", repo, cwd=self.dir)
            hooks.write_entries(repo)
        (app / "epicycle.json").write_text(json.dumps({"check": "true"}))
        test_epicycle.commit(app, "chore: start")
        (lib / "README.md").write_text("# lib\n")
        test_epicycle.commit(lib, "chore: start")
        git("config", "core.hooksPath", ".husky", cwd=lib)
        self.harness(app)
        result = self.epc(ws, "doctor")
        self.assertEqual(result.stderr, "")

    def test_epc_doctor_names_a_repo_without_epicycle_json_that_lacks_its_conventions_note(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        git("rm", "-q", "epicycle.json", cwd=path)
        git("commit", "-qm", "chore: leave epicycle", cwd=path)
        note = ws / ".notes" / "conventions" / "consumer.md"
        self.assertRegex(
            self.epc(ws, "doctor", ok=None).stdout,
            r"epc doctor: note: main/consumer: .* \.notes/conventions/consumer\.md is missing;",
        )
        note.parent.mkdir(parents=True)
        note.write_text("# consumer\n")
        self.assertNotIn("conventions note", self.epc(ws, "doctor", ok=None).stdout)

    def test_epc_doctor_of_a_repo_without_epicycle_json_whose_primary_checkout_is_missing_names_the_missing_checkout(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        git("rm", "-q", "epicycle.json", cwd=path)
        git("commit", "-qm", "chore: leave epicycle", cwd=path)
        shutil.rmtree(path)
        result = self.epc(ws, "doctor", ok=False)
        self.assertIn(
            "epc doctor: failed: main/consumer: the primary checkout of the repo consumer is missing",
            result.stderr,
        )

    def test_epc_doctor_names_no_conventions_note_for_a_repo_holding_epicycle_json(self) -> None:
        result = self.epc(self.consumer().parent.parent, "doctor")
        self.assertNotIn("conventions note", result.stdout + result.stderr)

    def test_epc_doctor_names_a_repo_without_a_check(self) -> None:
        path = self.consumer()
        config = json.loads((path / "epicycle.json").read_text())
        del config["check"]
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        result = self.epc(path.parent.parent, "doctor")
        self.assertRegex(
            result.stdout,
            r"epc doctor: needs user: main/consumer: consumer has no check; .*its epicycle\.json\n",
        )
        config["check"] = {"commit": "true"}
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.assertNotIn("has no check", self.epc(path.parent.parent, "doctor").stdout)
        (path / "epicycle.json").unlink()
        out = self.epc(path.parent.parent, "doctor", ok=None).stdout
        self.assertRegex(
            out,
            "epc doctor: needs user: main/consumer: consumer has no check; "
            ".*the workspace's entry for consumer\\b.*\n",
        )

    def test_epc_doctor_called_in_a_task_worktree_reports_what_it_reports_at_the_workspace_root(
        self,
    ) -> None:
        path = self.consumer()
        task = self.task(path)
        self.edit_config(path, extra=True)
        (path.parent.parent / ".claude" / "skills" / "skill-two").unlink()
        at_root = self.epc(path.parent.parent, "doctor", ok=False)
        self.assertIn("epc doctor: failed: main/consumer: epicycle.json", at_root.stderr)
        for cwd in (task, path, path.parent.parent / ".tasks"):
            with self.subTest(cwd=cwd):
                result = self.epc(cwd, "doctor", ok=False)
                self.assertEqual((result.stdout, result.stderr), (at_root.stdout, at_root.stderr))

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
                    ("", "epc doctor: failed: not in a workspace; run `epc setup`\n"),
                )


class UserTest(HostCase):
    def test_epc_doctor_names_a_missing_user_and_one_who_cannot_write_to_a_repo(self) -> None:
        path = self.ws / "epicycle.json"
        data = json.loads(path.read_text())
        self.host.permission(REPO, "alice", "write")
        self.host.permission(REPO, "erin", "triage")
        # The user's own token gives no trust beside the agents' app.
        self.host.login = "erin"
        self.host.app(installed=True)
        self.env.update(self.host.app_env())
        for user, words in (
            (None, ('"user": ', "epicycle.json")),
            ("erin", ("main/consumer: ", "erin", REPO, "`user`", "epicycle.json")),
            ("alice", ()),
        ):
            with self.subTest(user=user):
                path.write_text(json.dumps({**data, **({"user": user} if user else {})}))
                out = self.epc(self.ws, "doctor").stdout
                lines = [line for line in out.splitlines() if 'user"' in line or "`user`" in line]
                self.assertEqual(len(lines), 1 if words else 0, out)
                for word in words:
                    self.assertIn(word, lines[0])
                    self.assertIn("needs user: ", lines[0])


class AppTest(HostCase):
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
        self.host.settings(REPO, limits=None)
        run = self.epc(self.ws, "doctor")
        holds(
            [line for line in run.stdout.splitlines() if "`epc agent setup`" in line],
            "needs user: ",
        )
        self.assertEqual(run.stderr, "")

    def test_epc_doctor_in_a_cloud_session_reads_the_limits_as_its_account_and_exits_0(
        self,
    ) -> None:
        tools = self.dir / "tools"
        tools.mkdir()
        self.host.cli(tools)
        self.env["PATH"] = f"{tools}{os.pathsep}{self.env['PATH']}"
        self.env.update(self.host.cloud_env("cse_first"))
        self.host.answers[f"/repos/{REPO}"]["permissions"]["admin"] = False
        self.host.permission(REPO, "octo-agent", "write")

        def notes() -> list[str]:
            run = self.epc(self.ws, "doctor")
            self.assertNotRegex(run.stdout, "gh auth|agent setup")
            return [line for line in run.stdout.splitlines() if "note: main/consumer: " in line]

        [actions] = notes()
        holds([actions], REPO, "`epc doctor`")
        with self.subTest("a path the session's proxy refuses"):
            self.host.organization(ORG)
            self.host.team_approval(REPO, 1)
            _, team = notes()
            self.assertIn("`epc doctor`", team)
            run = self.epc(self.ws, "doctor", "--account", "octo-agent", ok=False)
            self.assertIn("ask the user to run the command on their machine", run.stderr)
        with self.subTest("another login than the account's"):
            self.env["GH_TOKEN"] = "gho_other"
            run = self.epc(self.ws, "doctor", ok=False)
            self.assertIn(provider.CLOUD_SESSIONS, run.stdout)
            self.assertNotRegex(run.stdout + run.stderr, "gh auth|agent setup")

    def test_epc_doctor_names_a_missing_key_and_fails(self) -> None:
        key = self.configure()
        key.unlink()
        run = self.epc(self.ws, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: the app's key {key} is missing; restore the key, or ask the user to run `epc agent setup` for a new app\n",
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


class DoctorLimitsTest(DoctorCase):
    def test_epc_doctor_exits_1_only_where_a_limit_is_missing(self) -> None:
        self.organization()
        self.assertEqual(self.found(), [])
        self.host.permission(REPO, AGENT, "admin")
        holds(self.found(ok=False), "failed: main/consumer: ", AGENT, "admin")

    def test_epc_doctor_names_a_repo_it_cannot_read_and_a_login_that_fails_once(self) -> None:
        self.app()
        self.host.deny(f"/repos/{REPO}", 404)
        run = self.epc(self.ws, "doctor", ok=False)
        holds([line for line in run.stderr.splitlines() if "failed" in line], REPO, "404")
        self.assertNotIn("cannot read", run.stdout.replace("cannot read whether", ""))
        self.name_account([AGENT])
        run = self.epc(self.ws, "doctor", ok=False)
        self.assertNotIn(REPO, run.stderr)
        self.assertIn("agent.account", run.stderr)


class DoctorAccountTest(DoctorCase):
    def test_epc_doctor_account_refuses_a_login_of_no_user(self) -> None:
        """Also where the workspace has no repo whose roles doctor checks."""
        self.host.answers[f"/repos/{REPO}"]["fork"] = True
        for args in ((), ("--fix",)):
            with self.subTest(args):
                run = self.epc(self.ws, "doctor", *args, "--account", "octo-gone", ok=False)
                holds(run.stderr.splitlines(), "--account octo-gone")
                self.assertEqual(run.stdout, "")

    def test_epc_doctor_names_the_apps_and_an_installations_permissions_each_with_its_page(
        self,
    ) -> None:
        self.second_repo()
        self.app(installed=(REPO, OTHER))
        self.no_account()
        self.host.answers["/app"]["permissions"]["administration"] = "write"
        del self.host.answers["/app"]["permissions"]["statuses"]
        for name in ("checks", "statuses"):
            del self.host.installations[ORG]["permissions"][name]
        app, installation = [line for line in self.found() if "agents' app" in line]
        self.assertIn("administration: write", app)
        self.assertIn("https://github.com/settings/apps/agents/permissions", app)
        self.assertIn("checks: read", installation)
        for name in ("administration", "statuses"):
            self.assertNotIn(name, installation)
        self.assertIn("https://github.com/settings/installations/100", installation)


class SettingLinesTest(unittest.TestCase):
    def test_the_command_has_the_flags_of_the_settings_that_differ(self) -> None:
        delete, auto = "--delete-branch-on-merge", "--enable-auto-merge"
        squash, no_merge = "--enable-squash-merge", "--enable-merge-commit=false"
        no_rebase = "--enable-rebase-merge=false"

        def methods(squash: bool, merge: bool, rebase: bool) -> dict[str, bool]:
            return {
                "allow_squash_merge": squash,
                "allow_merge_commit": merge,
                "allow_rebase_merge": rebase,
            }

        for data, flags in (
            ({"delete_branch_on_merge": False, "allow_auto_merge": False}, f"{delete} {auto}"),
            ({"delete_branch_on_merge": False, "allow_auto_merge": True}, delete),
            ({"delete_branch_on_merge": True, "allow_auto_merge": False}, auto),
            ({"delete_branch_on_merge": True, "allow_auto_merge": True}, ""),
            (methods(True, True, True), f"{no_merge} {no_rebase}"),
            (methods(True, False, True), no_rebase),
            (methods(False, True, False), f"{squash} {no_merge}"),
            (methods(True, False, False), ""),
            ({}, ""),
        ):
            with self.subTest(data=data):
                lines = doctor.setting_lines(REPO, doctor.missing_settings(data))
                commands = re.findall("`(.*)`", "\n".join(lines))
                self.assertEqual(commands, [f"gh repo edit {REPO} {flags}"] if flags else [])


class RecommendedTest(DoctorCase):
    def test_epc_doctor_recommended_prints_one_command_for_each_repo_that_lacks_a_setting(
        self,
    ) -> None:
        self.second_repo()
        third, fork = f"{ORG}/third", f"{ORG}/fork"
        config = json.loads((self.ws / "epicycle.json").read_text())
        for name in ("third", "fork"):
            test_epicycle.copy_tree(self.primary, self.ws / "main" / name)
            remotes = {"origin": f"https://github.com/{ORG}/{name}"}
            config["repos"][name] = {"remotes": remotes}
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        self.host.repo(third)
        self.host.repo(fork, fork=True)
        self.host.settings(REPO, delete_branch_on_merge=False, allow_auto_merge=False)
        self.host.settings(OTHER, delete_branch_on_merge=True, allow_auto_merge=False)
        self.host.settings(third, delete_branch_on_merge=True, allow_auto_merge=True)
        self.host.settings(fork, delete_branch_on_merge=False, allow_auto_merge=False)

        run = self.epc(self.ws, "doctor", "--recommended")

        self.assertEqual(
            re.findall("`(.*)`", run.stdout),
            [
                f"gh repo edit {REPO} --delete-branch-on-merge --enable-auto-merge",
                f"gh repo edit {OTHER} --enable-auto-merge",
            ],
        )
        self.assertNotIn(third, run.stdout)
        self.assertEqual((run.stderr, self.host.writes), ("", []))

        self.host.settings(REPO, delete_branch_on_merge=True, allow_auto_merge=True)
        self.host.settings(OTHER, delete_branch_on_merge=True, allow_auto_merge=True)
        run = self.epc(self.ws, "doctor", "--recommended")
        self.assertEqual(len(run.stdout.splitlines()), 1, run.stdout)

        self.host.deny(f"/repos/{OTHER}", 404)
        run = self.epc(self.ws, "doctor", "--recommended", ok=False)
        self.assertEqual(run.returncode, 1)
        holds(run.stderr.splitlines(), OTHER, "404")
        self.assertEqual(run.stdout, "")


class CheckLinesTest(KitTest):
    def test_a_line_names_a_full_check_that_is_missing_unrequired_or_probably_repeated(
        self,
    ) -> None:
        primary = self.consumer()
        ws = primary.parent.parent
        entry: dict[str, dict[str, str]] = {"remotes": {"origin": f"https://github.com/{REPO}.git"}}
        fork = dict(entry["remotes"], upstream="https://github.com/upstream/consumer.git")
        listed = workspace_of(ws, entry)
        upstream = workspace_of(ws, {"remotes": fork})
        task, feature = {"task": "true"}, {"task": "true", "feature": "true"}
        checked, unchecked = (7, True), (7, False)
        for workflow in (False, True):
            if workflow:
                (primary / ".github" / "workflows").mkdir(parents=True)
                (primary / ".github" / "workflows" / "ci.yml").write_text("on: pull_request\n")
                git("add", ".github", cwd=primary)
                git("commit", "-qm", "ci: add a workflow", cwd=primary)
            for place, check, last, warns, repeats in (
                (listed, task, unchecked, workflow, False),
                (listed, task, checked, False, False),
                (listed, task, None, False, False),
                (listed, feature, unchecked, False, False),
                (listed, feature, checked, False, workflow),
                (listed, feature, None, False, False),
                (upstream, task, unchecked, False, False),
                (upstream, feature, checked, False, False),
            ):
                with self.subTest(workflow=workflow, check=check, last=last, ws=place.repos):
                    self.edit_config(primary, check=check)
                    requires = mock.Mock(return_value=False)
                    with mock.patch.dict(os.environ, test_epicycle.ENV):
                        unrequired = doctor.unrequired_line(
                            place, "consumer", "main", "https://page", requires
                        )
                        warning = doctor.unchecked_line(place, "consumer", lambda: last)
                        repeated = doctor.repeated_line(place, "consumer", lambda: last)
                    self.assertEqual((bool(warning), bool(repeated)), (warns, repeats))
                    hosted = workflow and place is listed and check is task
                    self.assertEqual((bool(unrequired), requires.called), (hosted, hosted))
                    for line in filter(None, (warning, repeated)):
                        self.assertIn("#7", line)
                        self.assertIn("check.feature", line)


class MergedChecksTest(DoctorCase):
    def merge(self) -> None:
        """REPO's primary checkout with a workflow, and its merged PR 7."""
        workflows = self.primary / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("on: pull_request\n")
        git("add", ".github", cwd=self.primary)
        git("commit", "-qm", "ci: add a workflow", cwd=self.primary)
        self.host.pull(REPO, 7, "alice", merged=True)

    def test_epc_doctor_warns_where_github_ran_no_check_on_the_last_merged_pr(self) -> None:
        self.merge()
        warning = "epc doctor: needs user: main/consumer: GitHub ran no check"
        (line,) = [line for line in self.doctor_lines() if warning in line]
        self.assertIn("#7", line)

        self.host.deny(f"/repos/{REPO}/pulls", 404)
        holds([line for line in self.doctor_lines() if "last merged PR" in line], REPO, "404")

    def test_epc_doctor_warns_where_the_default_branch_requires_no_check(self) -> None:
        self.merge()
        self.host.status(REPO, f"{7:040x}", "ci", "success")
        rules, branch = f"/repos/{REPO}/rules/branches/main", f"/repos/{REPO}/branches/main"
        protection = {"required_status_checks": {"contexts": []}}
        self.host.answers.update({rules: [], branch: {"protection": protection}})
        warning = "epc doctor: needs user: main/consumer: main requires no check"
        (line,) = [line for line in self.doctor_lines() if warning in line]
        self.assertIn(f"https://github.com/{REPO}/settings/rules", line)

        protection["required_status_checks"]["contexts"] = ["ci"]
        self.assertNotIn("requires no check", "\n".join(self.doctor_lines()))

        self.host.deny(branch, 403)
        self.host.answers[rules] = []
        holds([line for line in self.doctor_lines() if "required checks" in line], REPO, "403")

        self.host.deny(rules, 403, "Upgrade to GitHub Pro or make this repository public")
        (line,) = [line for line in self.doctor_lines() if "checks run or after they fail" in line]
        self.assertIn("note: main/consumer: ", line)
        self.assertNotIn("403", line)

    def test_a_check_that_can_be_required_is_a_recommendation_of_an_admin(self) -> None:
        self.merge()
        sha = f"{7:040x}"
        self.host.check_run(REPO, sha, "test")
        rules, branch = f"/repos/{REPO}/rules/branches/main", f"/repos/{REPO}/branches/main"
        protection = {"required_status_checks": {"contexts": []}}
        self.host.answers.update({rules: [], branch: {"protection": protection}})
        page = f"https://github.com/{REPO}/settings/rules"

        lines = self.doctor_lines()
        (line,) = [line for line in lines if "--recommended" in line]
        self.assertIn("1 recommendation;", line)
        self.assertNotIn("requires no check", "\n".join(lines))
        run = self.epc(self.ws, "doctor", "--recommended")
        for value in (REPO, "`test`", "`epc doctor --fix --recommended`", page):
            self.assertIn(value, run.stdout)

        self.host.deny(f"/repos/{REPO}/commits/{sha}/check-runs", 500, "the reason")
        run = self.epc(self.ws, "doctor", "--recommended", ok=False)
        self.assertEqual(run.returncode, 1)
        holds(run.stderr.splitlines(), REPO, "the reason")
        self.host.deny(f"/repos/{REPO}/commits/{sha}/check-runs", None)

        # A failed read of the offer alone, on a PR merged before the last.
        self.host.pull(REPO, 6, "alice", merged=True)
        self.host.answers[f"/repos/{REPO}/pulls/6"]["merged_at"] = "2026-01-01T00:00:00Z"
        older = f"/repos/{REPO}/commits/{6:040x}/check-runs"
        self.host.deny(older, 500, "the reason")
        lines = self.doctor_lines()
        (line,) = [line for line in lines if "requires no check" in line]
        self.assertIn("needs user: ", line)
        self.assertIn(page, line)
        holds([line for line in lines if "required checks" in line], REPO, "the reason")
        self.host.deny(older, None)
        self.host.check_run(REPO, f"{6:040x}", "test")

        for name, conclusion, admin in (
            ("no check qualifies", "failure", True),
            ("not an admin", "success", False),
        ):
            with self.subTest(name):
                self.host.check_run(REPO, sha, "test", conclusion=conclusion)
                self.host.answers[f"/repos/{REPO}"]["permissions"]["admin"] = admin
                (line,) = [line for line in self.doctor_lines() if "requires no check" in line]
                self.assertIn(page, line)
                self.assertNotIn(page, self.epc(self.ws, "doctor", "--recommended").stdout)

    def test_epc_doctor_counts_the_recommendations_of_all_repos(self) -> None:
        self.second_repo()
        self.host.permission(REPO, AGENT, "write")
        self.merge()
        self.host.status(REPO, f"{7:040x}", "ci", "success")
        self.edit_config(self.primary, check={"task": "true", "feature": "true"})
        self.host.settings(OTHER, delete_branch_on_merge=False, allow_auto_merge=False)
        (line,) = [line for line in self.doctor_lines() if "--recommended" in line]
        self.assertIn("note: 3 recommendations; run `epc doctor --recommended`", line)

        self.host.settings(REPO, delete_branch_on_merge=False, allow_auto_merge=True)
        self.host.deny(f"/repos/{REPO}/pulls", 404)
        lines = self.doctor_lines()
        (line,) = [line for line in lines if "--recommended" in line]
        self.assertIn("3 recommendations", line)
        self.assertNotIn("404", "\n".join(lines))

        self.host.deny(f"/repos/{REPO}/pulls", None)
        self.host.settings(REPO, delete_branch_on_merge=True, allow_auto_merge=True)
        self.host.settings(OTHER, delete_branch_on_merge=True, allow_auto_merge=True)
        (line,) = [line for line in self.doctor_lines() if "--recommended" in line]
        self.assertIn("1 recommendation;", line)

        self.edit_config(self.primary, check={"task": "true"})
        self.assertNotIn("recommendation", "\n".join(self.doctor_lines()))

        self.host.settings(
            REPO, allow_squash_merge=False, allow_merge_commit=True, allow_rebase_merge=True
        )
        (line,) = [line for line in self.doctor_lines() if "--recommended" in line]
        self.assertIn("1 recommendation;", line)

    def doctor_lines(self) -> list[str]:
        """The lines of a doctor that finds no failure."""
        run = self.epc(self.ws, "doctor")
        self.assertEqual((run.stderr, self.host.writes), ("", []))
        return run.stdout.splitlines()

    def test_epc_doctor_recommended_prints_the_check_line_beside_a_repos_settings(self) -> None:
        self.merge()
        self.host.status(REPO, f"{7:040x}", "ci", "success")
        self.edit_config(self.primary, check={"task": "true", "feature": "true"})
        self.host.settings(REPO, delete_branch_on_merge=False, allow_auto_merge=True)

        run = self.epc(self.ws, "doctor", "--recommended")

        self.assertIn(f"gh repo edit {REPO} --delete-branch-on-merge", run.stdout)
        (line,) = [line for line in run.stdout.splitlines() if "check.feature" in line]
        self.assertIn(REPO, line)
        self.assertIn("#7", line)
        self.assertEqual((run.stderr, self.host.writes), ("", []))

        self.host.deny(f"/repos/{REPO}/pulls", 404)
        run = self.epc(self.ws, "doctor", "--recommended", ok=False)
        self.assertEqual(run.returncode, 1)
        holds(run.stderr.splitlines(), REPO, "404")
        self.assertIn("--delete-branch-on-merge", run.stdout)


class UnrequiredChecksTest(DoctorCase):
    def test_a_change_is_made_only_where_no_check_is_required_and_one_qualifies(self) -> None:
        workflows = self.primary / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("on: pull_request\n")
        git("add", ".github", cwd=self.primary)
        git("commit", "-qm", "ci: add a workflow", cwd=self.primary)
        self.host.pull(REPO, 7, "alice", merged=True)
        rules, branch = f"/repos/{REPO}/rules/branches/main", f"/repos/{REPO}/branches/main"
        rulesets = f"/repos/{REPO}/rulesets"
        required = {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": [{"context": "ci"}]},
        }
        off = [{"id": 3, "name": "required checks", "enforcement": "disabled"}]

        def answer(path: str, data: object) -> Callable[[], None]:
            return lambda: self.host.answers.update({path: data})

        def protected(*contexts: str) -> dict[str, object]:
            return {"protection": {"required_status_checks": {"contexts": list(contexts)}}}

        def planless() -> None:
            self.host.deny(rules, 403, "Upgrade to GitHub Pro or make this repository public")

        def failed() -> None:
            self.host.check_run(REPO, f"{7:040x}", "test", conclusion="failure")

        def named() -> None:
            self.edit_config(self.primary, check={"task": "true", "feature": "true"})

        # (what holds, what sets it up, whether there is a change, whether the PRs are read)
        rows: tuple[tuple[str, Callable[[], None], bool, bool], ...] = (
            ("nothing in the way", lambda: None, True, True),
            ("a required check in a ruleset", answer(rules, [required]), False, False),
            ("the classic protection", answer(branch, protected("ci")), False, False),
            ("a merge queue", answer(rules, [{"type": "merge_queue"}]), False, True),
            ("a disabled ruleset of the name", answer(rulesets, off), False, True),
            ("a plan without rulesets", planless, False, False),
            ("no check that qualifies", failed, False, True),
            ("a check.feature", named, False, False),
        )
        for name, arrange, change, read in rows:
            self.host.answers.update({rules: [], branch: protected(), rulesets: []})
            self.host.deny(rules, None)
            self.host.check_run(REPO, f"{7:040x}", "test")
            arrange()
            self.host.requests.clear()
            agents = mock.patch.dict(os.environ, self.env)
            with self.subTest(name), agents:
                session = provider.Session(provider.GitHub(), TOKEN)
                place = kit_config.load_workspace(self.ws)
                held = doctor.unrequired_checks(place, "consumer", session, REPO, "main")
                self.assertEqual(bool(held and held.change), change)
                self.assertEqual(any("/pulls" in path for path in self.host.requests), read)


class ForkTest(HostCase):
    def setUp(self) -> None:
        super().setUp()
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["consumer"]["remotes"]["upstream"] = (
            "https://github.com/upstream/consumer.git"
        )
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")

    def test_epc_doctor_names_a_repo_whose_origin_is_no_fork_of_its_upstream(self) -> None:
        for parent, fix in (
            ("other/consumer", "list other/consumer as remotes.upstream"),
            (None, "rename remotes.upstream"),
        ):
            with self.subTest(parent=parent):
                self.host.repo(REPO, parent=parent)
                run = self.epc(self.ws, "doctor", ok=False)
                self.assertIn(
                    f"epc doctor: failed: main/consumer: origin {REPO} is not a fork of upstream upstream/consumer: ",
                    run.stderr,
                )
                self.assertIn(fix, run.stderr)
        self.host.repo(REPO, parent="upstream/consumer")
        run = self.epc(self.ws, "doctor")
        self.assertNotIn("not a fork", run.stdout + run.stderr)

    def test_epc_doctor_escapes_the_hosts_name_of_the_parent(self) -> None:
        self.host.repo(REPO, parent="other/c\nx\u202e")
        run = self.epc(self.ws, "doctor", ok=False)
        (line,) = [line for line in run.stderr.splitlines() if "not a fork" in line]
        self.assertIn(r"list other/c\nx\u202e as remotes.upstream", line)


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
        said = self.problem(path)
        assert said
        self.assertIn("acme/proj, from remote.origin.gh-resolved", said)
        self.assertTrue(
            said.endswith(f"; run `git -C {path} config remote.origin.gh-resolved base`"), said
        )

    def test_the_remote_gh_picks_among_several_holding_gh_resolved_is_named(self) -> None:
        path = self.checkout("fork", "github")
        for remote in ("fork", "github", "origin"):
            git("config", f"remote.{remote}.gh-resolved", "base", cwd=path)
        at = f"git -C {path} config"
        said = self.problem(path)
        assert said
        self.assertIn("the remote github", said)
        self.assertTrue(
            said.endswith(
                f"; run `{at} --unset-all remote.github.gh-resolved`, then `{at} --unset-all "
                f"remote.fork.gh-resolved`, then `{at} remote.origin.gh-resolved base`"
            ),
            said,
        )

    def test_a_remote_named_upstream_ranks_as_gh_ranks_it(self) -> None:
        path = self.checkout("Upstream")
        for remote in ("Upstream", "origin"):
            git("config", f"remote.{remote}.gh-resolved", "base", cwd=path)
        at = f"git -C {path} config"
        said = self.problem(path)
        assert said
        self.assertIn("the remote Upstream", said)
        self.assertTrue(
            said.endswith(
                f"; run `{at} --unset-all remote.Upstream.gh-resolved`, then "
                f"`{at} remote.origin.gh-resolved base`"
            ),
            said,
        )


if __name__ == "__main__":
    unittest.main()
