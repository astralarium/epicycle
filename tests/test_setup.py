"""epc setup: the state and the next step it prints, in a folder and in a workspace."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import unittest
from collections.abc import Generator
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

import test_epicycle
from hoststub import HostStub
from hoststub import Json
from test_clone import snapshot
from test_epicycle import ENV
from test_epicycle import EPC
from test_epicycle import KitTest
from test_epicycle import commit
from test_epicycle import git
from test_epicycle import run

from epicycle import config  # noqa: E402  (test_epicycle puts lib on sys.path)
from epicycle import setup  # noqa: E402

FEATURE = setup.FEATURE
MINT = re.compile(r"/app/installations/[0-9]+/access_tokens")
# A repository's settings as epc doctor wants them.
SETTINGS = {
    "allow_merge_commit": False,
    "allow_squash_merge": True,
    "squash_merge_commit_title": "PR_TITLE",
    "squash_merge_commit_message": "PR_BODY",
    "allow_rebase_merge": False,
    "delete_branch_on_merge": True,
    "has_issues": True,
}


def setUpModule() -> None:
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    test_epicycle.tearDownModule()


@contextlib.contextmanager
def inside(cwd: Path, env: Mapping[str, str]) -> Generator[None]:
    before = os.getcwd()
    with mock.patch.dict(os.environ, env, clear=True):
        os.chdir(cwd)
        try:
            yield
        finally:
            os.chdir(before)


def steps(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith(("user: ", "agent: "))]


class SetupTest(KitTest):
    def setUp(self) -> None:
        super().setUp()
        self.dir = self.dir.resolve()
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        tools = self.dir / "tools"
        tools.mkdir()
        self.host.cli(tools)
        self.host.app(installed=True)
        self.env.update(self.host.env(), **self.host.app_env())
        self.env["PATH"] = f"{tools}{os.pathsep}{self.env['PATH']}"
        self.outside = self.dir / "outside"
        self.outside.mkdir()

    def printed(self, cwd: Path, env: Mapping[str, str] | None = None, status: int = 0) -> str:
        out, err = io.StringIO(), io.StringIO()
        with inside(cwd, env or self.env):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(setup.main(), status, out.getvalue() + err.getvalue())
        return out.getvalue() + err.getvalue()

    def step(self, cwd: Path, env: Mapping[str, str] | None = None) -> str:
        """The one step printed."""
        out = self.printed(cwd, env)
        self.assertEqual(len(steps(out)), 1, out)
        return steps(out)[0]

    def without(self, *prefixes: str) -> dict[str, str]:
        return {key: value for key, value in self.env.items() if not key.startswith(prefixes)}

    def source(self, name: str) -> Path:
        """A new repo of one commit."""
        source = self.dir / "sources" / name
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        (source / "README.md").write_text(f"# {name}\n")
        commit(source, "chore: start")
        return source

    def clone(self, source: Path, target: Path) -> Path:
        run("git", "clone", "-q", source, target, cwd=self.dir)
        return target


class LoginTest(SetupTest):
    def test_the_first_missing_prerequisite_is_the_one_step(self) -> None:
        bare = self.dir / "no-gh"
        bare.mkdir()
        git_path = shutil.which("git", path=ENV["PATH"])
        assert git_path is not None
        (bare / "git").symlink_to(git_path)
        rows = [
            ("no gh", dict(self.env, PATH=str(bare)), "install gh from https://cli.github.com"),
            ("no token", self.without("GH_TOKEN"), "set GH_TOKEN or run `gh auth login`"),
            ("no app", self.without("EPICYCLE_APP"), "`epc agent setup`"),
        ]
        for row, env, named in rows:
            with self.subTest(row=row):
                line = self.step(self.outside, env)
                self.assertTrue(line.startswith("user: "), line)
                self.assertIn(named, line)
        # An agent session reads the gh login alone, so GH_TOKEN would change nothing there.
        line = self.step(self.outside, dict(self.env, EPICYCLE_AGENT="1"))
        self.assertIn("`gh auth login`", line)
        self.assertNotIn("GH_TOKEN", line)
        self.host.revoked.add(self.env["GH_TOKEN"])
        self.assertIn("`gh auth login`", self.step(self.outside))

    def test_an_app_without_its_key_names_that_keys_fix(self) -> None:
        folder = self.dir / "config" / "epicycle"
        folder.mkdir(parents=True, mode=0o700)
        key = folder / "app.pem"
        (folder / "agent.json").write_text(json.dumps({"app": 1, "key": str(key)}))
        env = dict(self.without("EPICYCLE_APP"), XDG_CONFIG_HOME=str(folder.parent))
        line = self.step(self.outside, env)
        self.assertIn(f"the app's key {key} is missing; restore the key", line)

    def test_an_unreachable_host_is_unread_with_a_token_and_logged_out_without(self) -> None:
        env = dict(self.env, EPICYCLE_GITHUB_API="http://127.0.0.1:9")
        out = self.printed(self.outside, env, status=1)
        self.assertEqual(steps(out), [])
        self.assertIn("GitHub went unread", out)
        self.assertIn("run `epc setup` again", out)
        del env["GH_TOKEN"]
        self.assertIn("`gh auth login`", self.step(self.outside, env))


class FolderTest(SetupTest):
    def test_the_folder_decides_the_step_to_a_workspace(self) -> None:
        empty, files, lone, several = (
            self.outside / name for name in ("empty", "files", "lone", "several")
        )
        for folder in (empty, files, several):
            folder.mkdir()
        (files / "notes.txt").write_text("x\n")
        self.clone(self.source("app"), lone)
        self.clone(self.source("lib"), several / "lib")
        self.clone(self.source("web"), several / "web")
        rows = [
            (empty, "`epc init`"),
            (files, "`epc init`"),
            (lone, "`epc convert --worktrees`"),
            (several, "`epc convert --worktrees`"),
        ]
        for folder, command in rows:
            with self.subTest(folder=folder.name):
                line = self.step(folder)
                self.assertTrue(line.startswith("agent: once the user agrees"), line)
                self.assertIn(command, line)

    def test_a_folder_convert_refuses_prints_the_refusal_with_its_fix_and_exits_0(self) -> None:
        clone = self.clone(self.source("app"), self.outside / "app")
        git("remote", "remove", "origin", cwd=clone)
        before = snapshot(clone)
        result = run(EPC, "setup", cwd=clone, env=self.env)
        self.assertIn(f"refused: {clone} has no origin; run `git -C {clone} remote", result.stdout)
        (line,) = steps(result.stdout)
        self.assertTrue(line.startswith("agent: once the user agrees"), line)
        self.assertEqual(snapshot(clone), before)


class WorkspaceTest(SetupTest):
    """A workspace of the adopted repo consumer."""

    def setUp(self) -> None:
        super().setUp()
        for folder in ("ws", "cache"):
            test_epicycle.copy_tree(test_epicycle.template() / folder, self.dir / folder)
        self.ws = self.dir / "ws"
        self.host.repo("alice/consumer")
        self.host.answers["/repos/alice/consumer"].update(SETTINGS)
        self.list("consumer", managed=True)

    def list(self, name: str, managed: bool | None = None, url: str | None = None) -> None:
        path = self.ws / "epicycle.json"
        data = json.loads(path.read_text())
        entry: Json = {"remotes": {"origin": url or f"https://github.com/alice/{name}.git"}}
        if managed is not None:
            entry["managed"] = managed
        data["repos"][name] = entry
        path.write_text(json.dumps(data, indent=2) + "\n")

    def add(
        self, name: str, managed: bool | None = None, url: str | None = None, **repo: object
    ) -> None:
        """Lists a cloned repo lacking epicycle.json; GitHub serves it unless repo is missing."""
        self.clone(self.source(name), self.ws / "main" / name)
        self.list(name, managed, url)
        if url is None and not repo.pop("missing", False):
            self.host.repo(f"alice/{name}", **repo)  # ty: ignore[invalid-argument-type]

    def laid_out(self) -> Path:
        self.harness(self.ws / "main" / "consumer")
        return self.ws

    def test_a_workspace_without_repos_asks_the_agent_for_urls(self) -> None:
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": {}}))
        line = self.step(self.ws)
        self.assertTrue(line.startswith("agent: "), line)
        self.assertIn("`epc repo add <url>...`", line)

    def test_github_decides_each_adoption_step(self) -> None:
        def pull(name: str, **fields: object) -> None:
            self.host.pull(f"alice/{name}", 4, "alice", head=FEATURE, **fields)  # ty: ignore[invalid-argument-type]

        link = "https://github.com/alice/{}/pull/4"
        rows = [
            ("none", lambda name: None, "agent: ", "`adopt.md`"),
            ("draft", lambda name: pull(name, draft=True), "agent: ", "`adopt.md`"),
            ("ready", pull, "user: ", f"merge {link.format('ready')}"),
            ("closed", lambda name: pull(name, state="closed"), "user: ", "reopen it"),
            (
                "merged",
                lambda name: self.host.file(f"alice/{name}", "epicycle.json", "{}"),
                "agent: ",
                "`epc sync`",
            ),
        ]
        for name, hosted, who, named in rows:
            with self.subTest(row=name):
                self.host.repo(f"alice/{name}")
                hosted(name)
                self.list(name, managed=True)
                held = config.load_workspace(self.ws)
                out = io.StringIO()
                with inside(self.ws, self.env), contextlib.redirect_stdout(out):
                    session = setup.login(self.ws)
                    assert session is not None
                    setup.adoption(session, held, name)
                (line,) = steps(out.getvalue())
                self.assertTrue(line.startswith(f"{who}{name}: "), line)
                self.assertIn(named, line)
                self.assertEqual(line.endswith("run `epc setup` again"), named != "`adopt.md`")

    def test_a_repo_takes_no_adoption_for_the_reason_github_gives(self) -> None:
        self.host.repo("alice/fork", fork=True)
        self.host.repo("alice/read", push=False)
        self.host.repo("alice/app")
        rows = [
            ("https://example.invalid/app.git", False, "its origin is off GitHub"),
            ("https://github.com/alice/gone.git", True, "not found on GitHub"),
            ("https://github.com/alice/read.git", True, "no write access"),
            ("https://github.com/alice/fork.git", False, "a fork"),
            ("https://github.com/alice/fork.git", True, None),
            ("https://github.com/alice/app.git", False, None),
        ]
        with inside(self.ws, self.env), contextlib.redirect_stdout(io.StringIO()):
            session = setup.login(self.ws)
            assert session is not None
            for url, managed, reason in rows:
                with self.subTest(url=url, managed=managed):
                    self.assertEqual(setup.unfit(session, url, managed), reason)

    def test_the_offer_names_the_repos_the_user_has_not_answered_for_that_can_adopt(self) -> None:
        self.add("app")
        self.add("lib", managed=False)
        self.add("forked", fork=True)
        self.add("read", push=False)
        self.add("web")
        out = self.printed(self.laid_out())
        self.assertIn("forked: unmanaged: a fork\n", out)
        self.assertIn("read: unmanaged: no write access\n", out)
        self.assertIn("lib: unmanaged, left alone\n", out)
        offer, last = steps(out)
        self.assertIn(f"`epc repo manage app web` in a terminal, in {self.ws}", offer)
        self.assertTrue(offer.startswith("user: "), offer)
        self.assertIn("set up", last)

    def test_a_workspace_of_repos_left_alone_is_set_up(self) -> None:
        self.add("app", managed=False)
        data = json.loads((self.ws / "epicycle.json").read_text())
        del data["repos"]["consumer"]
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        shutil.rmtree(self.ws / "main" / "consumer")
        run(EPC, "install", cwd=self.ws, env=self.env)
        self.assertEqual(self.step(self.ws), "user: the folder is set up: give an agent work")

    def test_an_adopted_repo_beside_one_left_alone_is_set_up_though_doctor_asks_its_check(
        self,
    ) -> None:
        self.add("app")
        ws = self.laid_out()
        doctor = run(EPC, "doctor", cwd=ws, env=self.env, check=False)
        self.assertIn("main/app: ", doctor.stdout)
        self.assertIn("set up", steps(self.printed(ws))[-1])

    def test_a_failing_doctor_is_the_last_step(self) -> None:
        (self.laid_out() / "main" / "consumer" / "CLAUDE.md").unlink()
        line = self.step(self.ws)
        self.assertTrue(line.startswith("agent: "), line)
        self.assertIn("`epc doctor`", line)

    def test_a_repo_github_does_not_find_names_the_way_out_beside_the_others_step(self) -> None:
        self.add("gone", managed=True, missing=True)
        self.add("app", managed=True)
        gone, app = steps(self.printed(self.ws))
        self.assertTrue(gone.startswith("user: gone: not found on GitHub"), gone)
        self.assertIn(f"`epc repo unmanage gone` in a terminal, in {self.ws}", gone)
        self.assertIn("app: adopt it", app)

    def test_an_adopted_repo_github_leaves_unread_is_never_set_up(self) -> None:
        ws = self.laid_out()
        self.host.deny("/repos/alice/consumer", 500)
        out = self.printed(ws, status=1)
        self.assertEqual(steps(out), [])
        self.assertIn("GitHub went unread", out)
        self.host.deny("/repos/alice/consumer", 404)
        line = self.step(ws)
        self.assertTrue(line.startswith("user: consumer: not found on GitHub"), line)
        self.assertIn("`epc repo unmanage consumer`", line)

    def test_a_setting_doctor_needs_changed_is_the_last_step(self) -> None:
        self.host.answers["/repos/alice/consumer"]["allow_merge_commit"] = True
        self.assertIn("`epc doctor`", self.step(self.laid_out()))

    def test_each_adoption_under_way_gets_its_step(self) -> None:
        self.add("app", managed=True)
        self.add("lib", managed=True)
        self.host.pull("alice/app", 4, "alice", head=FEATURE)
        app, lib = steps(self.printed(self.ws))
        self.assertIn("user: app: read and merge", app)
        self.assertIn("agent: lib: adopt it", lib)

    def test_an_agent_session_without_epicycle_agent_reads_of_a_new_session_first(self) -> None:
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": {}}))
        self.host.stored = "token"
        first, then = self.printed(self.ws, dict(self.env, CLAUDECODE="1")).splitlines()
        self.assertIn(f"new session in {self.ws}", first)
        self.assertIn("`epc repo add", then)
        for env in (self.env, dict(self.env, CLAUDECODE="1", EPICYCLE_AGENT="1")):
            (line,) = self.printed(self.ws, env).splitlines()
            self.assertIn("`epc repo add", line)


class AdoptionTest(SetupTest):
    """A lone clone of alice/app, which git reads from a local folder and the stub serves."""

    def setUp(self) -> None:
        super().setUp()
        github = self.dir / "github"
        self.env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.{github}/.insteadOf",
            GIT_CONFIG_VALUE_0="https://github.com/",
            GIT_ALLOW_PROTOCOL="file",
        )
        self.bare = github / "alice" / "app.git"
        run("git", "clone", "-q", "--bare", self.source("app"), self.bare, cwd=self.dir)
        self.host.repo("alice/app")
        self.host.answers["/repos/alice/app"].update(SETTINGS)
        self.ws = self.clone(self.bare, self.outside / "app")
        self.task = self.ws / ".tasks" / FEATURE / "app-0.1" / "app"

    def setup_steps(self) -> list[str]:
        """What epc setup prints, the folder and the host left as they were."""
        folder, writes = snapshot(self.ws), len(self.host.writes)
        result = run(EPC, "setup", cwd=self.ws, env=self.env)
        self.assertEqual(result.stderr, "")
        self.assertEqual(snapshot(self.ws), folder)
        self.assertEqual(
            [path for path, _ in self.host.writes[writes:] if not MINT.fullmatch(path)], []
        )
        return steps(result.stdout)

    def command(self, *args: str, cwd: Path | None = None) -> None:
        run(EPC, *args, cwd=cwd or self.ws, env=self.env)

    def on_github(self) -> None:
        url = "https://github.com/alice/app.git"
        git("remote", "set-url", "origin", url, cwd=self.ws / "main" / "app")
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = url
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")

    def adopt(self) -> None:
        """adopt.md's steps through the finish."""
        self.command("worktree", "add", FEATURE, "--repo", "app")
        self.command("task", "start", "app#0.1", FEATURE)
        self.command("install", cwd=self.task)
        config = json.loads((self.task / "epicycle.json").read_text())
        config.update(check={"feature": "true"}, checkout={"setup": "true"})
        (self.task / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        commit(self.task, "chore: adopt the epicycle workflow")
        # A push as the app's bot passes the insteadOf by.
        env = {key: value for key, value in self.env.items() if not key.startswith("EPICYCLE_APP")}
        message = "chore: adopt the epicycle workflow"
        sections = self.dir / "sections.md"
        sections.write_text("## Delivers\n\n- The epicycle workflow.\n")
        finish = ("task", "finish", "app#0.1", FEATURE, "-m", message, "--file", sections)
        run(EPC, *finish, cwd=self.ws, env=env)

    def merge(self) -> None:
        """The user merges the adoption's PR."""
        (number,) = self.host.pulls["alice/app"]
        git("update-ref", "refs/heads/main", f"refs/heads/{FEATURE}", cwd=self.bare)
        self.host.edit("alice/app", number, merged=True)
        config = git("show", "main:epicycle.json", cwd=self.bare)
        self.host.file("alice/app", "epicycle.json", config)

    def test_a_merged_adoption_of_a_primary_on_a_work_branch_leads_to_set_up(self) -> None:
        git("switch", "-q", "-c", "fix/x", cwd=self.ws)
        self.command("convert", "--worktrees")
        self.on_github()
        self.command("repo", "manage", "app")
        self.adopt()
        self.merge()

        (line,) = self.setup_steps()
        self.assertTrue(line.startswith("user: app: "), line)
        commands = re.findall(r"`([^`]+)`", line)
        self.assertEqual(commands[-1], "epc setup")
        for printed in commands[:-1]:
            program, *args = shlex.split(printed)
            run(EPC if program == "epc" else program, *args, cwd=self.ws, env=self.env)

        (line,) = self.setup_steps()
        self.assertIn("`epc sync`", line)
        self.command("sync")
        self.assertEqual(self.setup_steps(), ["user: the folder is set up: give an agent work"])

    def test_the_printed_steps_lead_from_a_lone_clone_to_set_up(self) -> None:
        (line,) = self.setup_steps()
        self.assertIn("`epc convert --worktrees`", line)
        self.command("convert", "--worktrees")
        self.on_github()

        offer, last = self.setup_steps()
        self.assertIn("`epc repo manage app`", offer)
        self.assertIn("set up", last)
        self.command("repo", "manage", "app")

        (line,) = self.setup_steps()
        self.assertIn("agent: app: adopt it, as `adopt.md`", line)
        self.adopt()

        self.merge()

        (line,) = self.setup_steps()
        self.assertIn("`epc sync`", line)
        self.command("sync")

        self.assertEqual(self.setup_steps(), ["user: the folder is set up: give an agent work"])

    def test_an_adoption_ended_as_adopt_md_says_leaves_the_repo_alone(self) -> None:
        self.command("convert", "--worktrees")
        self.on_github()
        self.command("repo", "manage", "app")
        self.adopt()
        (number,) = self.host.pulls["alice/app"]
        # The stub gives a PR opened through its API a head of its own.
        head = git("rev-parse", f"refs/heads/{FEATURE}", cwd=self.bare)
        self.host.push("alice/app", number, head, "alice", "2026-01-02T00:00:00Z")
        self.host.edit("alice/app", number, state="closed")
        self.command("task", "cancel", "app#0.1", FEATURE, "--reason", "declined")
        self.assertFalse((self.ws / FEATURE / "app").exists())
        self.assertEqual(git("branch", "--list", FEATURE, cwd=self.ws / "main" / "app"), "")
        self.command("repo", "unmanage", "app")
        result = run(EPC, "setup", cwd=self.ws, env=self.env)
        self.assertIn("app: unmanaged, left alone\n", result.stdout)
        self.assertEqual(steps(result.stdout), ["user: the folder is set up: give an agent work"])


if __name__ == "__main__":
    unittest.main()
