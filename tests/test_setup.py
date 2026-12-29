"""epc setup: the state and the next step it prints, in a folder and in a workspace."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import sys
import unittest
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

import test_epicycle
from hoststub import HostStub
from test_bootstrap import INSTALLED
from test_clone import snapshot
from test_epicycle import ENV
from test_epicycle import KitTest
from test_epicycle import commit
from test_epicycle import git
from test_epicycle import release_epc
from test_epicycle import run
from test_worktree import follow

from epicycle import agent  # noqa: E402
from epicycle import config  # noqa: E402  (test_epicycle puts lib on sys.path)
from epicycle import doctor  # noqa: E402
from epicycle import harness  # noqa: E402
from epicycle import hooks  # noqa: E402
from epicycle import launcher  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import setup  # noqa: E402

FEATURE = setup.FEATURE
MINT = re.compile(r"/app/installations/[0-9]+/access_tokens")


# release_epc's epc.
EPC: Path


def setUpModule() -> None:
    global EPC
    test_epicycle.setUpModule()
    EPC = release_epc(test_epicycle.TMP, "v0.9.0")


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
        # setup.main in this process runs the release too.
        for module in (launcher, doctor, harness):
            running = mock.patch.object(module, "KIT", EPC.parent.parent)
            running.start()
            self.addCleanup(running.stop)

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

    def is_set_up(self, lines: list[str]) -> None:
        (line,) = lines
        self.assertTrue(line.startswith("user: the folder is set up"), line)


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
            ("no app", {**self.env, **self.host.env()}, "`epc agent setup`"),
        ]
        for row, env, named in rows:
            with self.subTest(row=row):
                line = self.step(self.outside, env)
                self.assertTrue(line.startswith("user: "), line)
                self.assertIn(named, line)
        # An agent session reads the gh login alone, so GH_TOKEN would change nothing there.
        for name in ("EPICYCLE_AGENT", "CLAUDECODE"):
            with self.subTest(name):
                line = self.step(self.outside, dict(self.env, **{name: "1"}))
                self.assertIn("`gh auth login`", line)
                self.assertNotIn("GH_TOKEN", line)
        self.host.revoked.add(self.env["GH_TOKEN"])
        self.assertIn("`gh auth login`", self.step(self.outside))

    def test_a_cloud_session_gets_past_the_login_as_its_account_alone(self) -> None:
        env = {**self.env, **self.host.cloud_env("cse_first")}
        self.assertIn("`epc init`", self.step(self.outside, env))
        for name, changed in (
            ("no identity", {"XDG_CONFIG_HOME": str(self.dir / "none")}),
            ("another login", {"GH_TOKEN": "gho_other"}),
        ):
            with self.subTest(name):
                agent.ACCOUNT_USERS.clear()
                line = self.step(self.outside, {**env, **changed})
                self.assertTrue(line.startswith("user: "), line)
                self.assertIn(provider.CLOUD_SESSIONS, line)
                self.assertNotRegex(line, "gh auth|agent setup")

    def test_a_cloud_session_with_a_broken_identity_config_names_that_files_cause(self) -> None:
        env = {**self.env, **self.host.cloud_env("cse_first")}
        path = Path(env["XDG_CONFIG_HOME"]) / "epicycle" / "agent.json"
        for text, cause in (
            ('{"account": "<account>"}', "account must be a GitHub login"),
            ('{"acount": "octo-agent"}', "unknown field 'acount'"),
            ("{nope", "is not valid JSON"),
        ):
            with self.subTest(text):
                path.write_text(text)
                line = self.step(self.outside, env)
                self.assertTrue(line.startswith("user: "), line)
                self.assertIn(str(path), line)
                self.assertIn(cause, line)
                self.assertNotRegex(line, "gh auth|agent setup")

    def test_an_app_without_its_key_names_that_keys_fix(self) -> None:
        folder = self.dir / "config" / "epicycle"
        folder.mkdir(parents=True, mode=0o700)
        key = folder / "app.pem"
        (folder / "agent.json").write_text(json.dumps({"app": 1, "key": str(key)}))
        env = dict(self.env, XDG_CONFIG_HOME=str(folder.parent))
        line = self.step(self.outside, env)
        self.assertIn(f"the app's key {key} is missing; restore the key", line)

    def test_an_unreachable_host_is_unread_with_a_token_and_logged_out_without(self) -> None:
        env = dict(self.env, EPICYCLE_GITHUB_API="http://127.0.0.1:9")
        out = self.printed(self.outside, env, status=1)
        self.assertEqual(steps(out), [])
        self.assertIn("cannot read GitHub", out)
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
            (lone, "`epc convert`"),
            (several, "`epc convert`"),
        ]
        for folder, command in rows:
            with self.subTest(folder=folder.name):
                line = self.step(folder)
                self.assertTrue(line.startswith("agent: once the user agrees"), line)
                self.assertIn(command, line)

    def test_the_commands_epc_names_lead_from_a_clone_to_a_workspace(self) -> None:
        clone = self.clone(self.source("app"), self.outside / "app")
        env = dict(self.env, PYTHONPATH=str(test_epicycle.ROOT / "lib"))
        command, ran = "epc setup", []
        while not (clone / "epicycle.json").exists() or (clone / ".git").exists():
            self.assertNotIn(command, ran)
            ran.append(command)
            args = shlex.split(command)[1:]
            result = run(sys.executable, "-B", *INSTALLED, *args, cwd=clone, env=env, check=False)
            found = re.findall(r"run `(epc [^`]+)`", result.stdout + result.stderr)
            if found:
                command = found[0]
        self.assertEqual(ran, ["epc setup", "epc convert"])
        self.assertEqual(list(config.load_workspace(clone).repos), ["app"])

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
        self.host.settings("alice/consumer")
        self.host.permission("alice/consumer", "alice", "admin")
        self.list("consumer")

    def list(self, name: str, url: str | None = None) -> None:
        path = self.ws / "epicycle.json"
        data = json.loads(path.read_text())
        origin = url or f"https://github.com/alice/{name}.git"
        data["repos"][name] = {"remotes": {"origin": origin}}
        data["user"] = "alice"
        path.write_text(json.dumps(data, indent=2) + "\n")

    def add(self, name: str, url: str | None = None, **repo: object) -> None:
        """Lists a cloned repo lacking epicycle.json; GitHub serves it unless repo is missing."""
        hooks.write_entries(self.clone(self.source(name), self.ws / "main" / name))
        self.list(name, url)
        if url is None and not repo.pop("missing", False):
            self.host.repo(f"alice/{name}", **repo)  # ty: ignore[invalid-argument-type]
            self.host.settings(f"alice/{name}")

    def laid_out(self) -> Path:
        self.harness(self.ws / "main" / "consumer")
        return self.ws

    def test_a_workspace_without_repos_asks_the_agent_for_urls(self) -> None:
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": {}, "user": "alice"}))
        line = self.step(self.ws)
        self.assertTrue(line.startswith("agent: "), line)
        self.assertIn("`epc repo add <url>...`", line)

    def test_a_workspace_without_a_user_gets_the_login_of_a_person_proposed(self) -> None:
        path = self.ws / "epicycle.json"
        data = json.loads(path.read_text())
        del data["user"]
        # The environment's app counts for nothing beside an account.
        for login, held, proposed in (
            ("dana", None, True),
            ("ci[bot]", None, False),
            ("dana", {"account": "Dana"}, False),
        ):
            with self.subTest(login=login, held=held):
                self.host.login = login
                path.write_text(json.dumps({**data, **({"agent": held} if held else {})}))
                line = self.step(self.ws)
                self.assertTrue(line.startswith("user: "), line)
                self.assertIn(str(path), line)
                self.assertIn('"user": ', line)
                self.assertEqual(f'"{login}"' in line, proposed, line)

    def test_github_decides_each_adoption_step(self) -> None:
        def pull(name: str, **fields: object) -> None:
            self.host.pull(f"alice/{name}", 4, "alice", head=FEATURE, **fields)  # ty: ignore[invalid-argument-type]

        link = "https://github.com/alice/{}/pull/4"
        rows = [
            ("begun", lambda name: None, "agent: ", "`adopt.md`"),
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
                self.add(name)
                hosted(name)
                if name in ("begun", "closed"):
                    git("branch", FEATURE, cwd=self.ws / "main" / name)
                held = config.load_workspace(self.ws)
                out = io.StringIO()
                with inside(self.ws, self.env), contextlib.redirect_stdout(out):
                    session = setup.login(self.ws)
                    assert session is not None
                    self.assertTrue(setup.adoption(session, held, name))
                (line,) = steps(out.getvalue())
                self.assertTrue(line.startswith(f"{who}{name}: "), line)
                self.assertIn(named, line)
                self.assertEqual(line.endswith("run `epc setup` again"), named != "`adopt.md`")

    def test_a_repo_takes_no_adoption_for_the_reason_github_gives(self) -> None:
        self.host.repo("alice/fork", fork=True)
        self.host.repo("alice/read", push=False)
        self.host.repo("alice/app")
        rows = [
            ("https://example.invalid/app.git", "its origin is not on GitHub"),
            ("https://github.com/alice/gone.git", "not found on GitHub"),
            ("https://github.com/alice/read.git", "no write access"),
            ("https://github.com/alice/fork.git", "a fork"),
            ("https://github.com/alice/app.git", None),
        ]
        with inside(self.ws, self.env), contextlib.redirect_stdout(io.StringIO()):
            session = setup.login(self.ws)
            assert session is not None
            for url, reason in rows:
                with self.subTest(url=url):
                    self.assertEqual(setup.unfit(session, url), reason)

    def test_repos_without_the_kit_are_offered_and_leave_the_workspace_set_up(self) -> None:
        self.add("app")
        self.add("forked", fork=True)
        self.add("read", push=False)
        for name in ("forked", "read"):
            self.host.pull(f"alice/{name}", 4, "alice", head=FEATURE)
            git("branch", FEATURE, cwd=self.ws / "main" / name)
        self.add("closed")
        self.host.pull("alice/closed", 4, "alice", head=FEATURE, state="closed")
        ws = self.laid_out()
        doctor = run(EPC, "doctor", cwd=ws, env=self.env, check=False)
        self.assertIn("main/app: ", doctor.stdout)
        out = self.printed(ws)
        for name, reason in (("forked", "a fork"), ("read", "no write access")):
            self.assertIn(f"{name}: without the kit: {reason}\n", out)
        (offer,) = [line for line in out.splitlines() if "`adopt.md`" in line]
        self.assertTrue(offer.startswith("without the kit: app, closed; "), offer)
        self.is_set_up(steps(out))

    def test_a_merged_adoption_of_a_repo_the_login_cannot_push_to_gets_its_step(self) -> None:
        self.add("read", push=False)
        self.host.file("alice/read", "epicycle.json", "{}")
        self.assertIn("agent: read: the adoption is merged", self.step(self.ws))

    def test_a_repo_github_does_not_find_names_the_way_out_beside_the_others_step(self) -> None:
        self.add("gone", missing=True)
        self.add("app")
        self.host.pull("alice/app", 4, "alice", head=FEATURE)
        gone, app = steps(self.printed(self.ws))
        self.assertTrue(gone.startswith("user: gone: not found on GitHub"), gone)
        self.assertIn(str(self.ws / "epicycle.json"), gone)
        self.assertIn("app: read and merge", app)

    def test_an_adopted_repo_github_leaves_unread_is_never_set_up(self) -> None:
        ws = self.laid_out()
        self.host.deny("/repos/alice/consumer", 500)
        out = self.printed(ws, status=1)
        self.assertEqual(steps(out), [])
        self.assertIn("cannot read GitHub", out)
        self.assertIn("run `epc setup` again", out)
        self.host.deny("/repos/alice/consumer", 404)
        line = self.step(ws)
        self.assertTrue(line.startswith("user: consumer: not found on GitHub"), line)

    def test_doctors_failure_of_a_repo_without_the_kit_is_the_last_step(self) -> None:
        self.add("app")
        self.laid_out()
        gone = self.ws / "feat/x" / "app"
        git("worktree", "add", "-q", "-b", "feat/x", gone, cwd=self.ws / "main" / "app")
        shutil.rmtree(gone.parent)
        self.assertIn("`epc doctor`", self.step(self.ws))

    def test_a_failing_doctor_is_the_last_step(self) -> None:
        self.edit_config(self.laid_out() / "main" / "consumer", extra=True)
        line = self.step(self.ws)
        self.assertTrue(line.startswith("agent: "), line)
        self.assertIn("`epc doctor`", line)

    def test_what_doctor_needs_of_the_user_is_the_users_step_and_the_folder_is_set_up(
        self,
    ) -> None:
        primary = self.laid_out() / "main" / "consumer"
        workflows = primary / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("on: pull_request\n")
        commit(primary, "ci: add a workflow")
        self.host.answers["/repos/alice/consumer/branches/main"] = {
            "protection": {"required_status_checks": {"contexts": []}}
        }
        user, last = steps(self.printed(self.ws))
        self.assertTrue(user.startswith("user: consumer: main requires no check"), user)
        self.assertIn("https://github.com/alice/consumer/settings/rules", user)
        self.is_set_up([last])

    def test_a_finding_that_setup_gives_the_user_speaks_to_the_user(self) -> None:
        ws = self.laid_out()
        account = {**self.env, **self.host.account_env()}
        session = {"GH_TOKEN": "", "CLAUDECODE": "1", "EPICYCLE_AGENT": "1"}
        self.host.gh_users["alice"] = "gho_stored"
        no_check = ws / "main" / "consumer" / "epicycle.json"

        def switched() -> None:
            self.host.stored = self.host.account()

        def unchecked() -> None:
            self.host.stored = None
            no_check.write_text("{}\n")
            commit(no_check.parent, "ci: drop the check")

        # (the finding, what sets it up, its environment, what its line names)
        rows: tuple[tuple[str, Callable[[], None] | None, dict[str, str], str], ...] = (
            ("no login of the account", None, account, "run `gh auth login`"),
            ("the active login", switched, {**account, **session}, "`gh auth switch --user alice`"),
            ("no app", None, {**self.env, **self.host.env(), **session}, "`epc agent setup`"),
            ("no check", unchecked, self.env, "add check.task to its epicycle.json"),
            ("a cloud session's login", None, {}, provider.CLOUD_SESSIONS),
        )
        for name, arrange, env, named in rows:
            with self.subTest(name):
                agent.ACCOUNT_USERS.clear()
                if arrange:
                    arrange()
                env = env or {**self.env, **self.host.cloud_env("cse_first"), "GH_TOKEN": "gho_x"}
                out = self.printed(ws, env)
                users = [line for line in steps(out) if line.startswith("user: ")]
                # A login that is not in order is the one step.
                if "login" in name and name != "a cloud session's login":
                    self.assertEqual(len(steps(out)), 1, out)
                self.assertTrue(any(named in line for line in users), out)
                for line in users:
                    self.assertNotIn("ask the user", line)

    def test_a_missing_limit_is_the_users_step_until_the_four_hold(self) -> None:
        ws = self.laid_out()
        self.host.settings("alice/consumer", limits=None, actions_approve=True)
        line = self.step(ws)
        self.assertTrue(line.startswith("user: "), line)
        for value in ("consumer", "`epc doctor --fix`", "`epc setup` again"):
            self.assertIn(value, line)
        self.host.settings("alice/consumer")
        line = self.step(ws)
        self.is_set_up([line])
        self.assertNotIn("--recommended", line)
        self.host.answers["/repos/alice/consumer"]["delete_branch_on_merge"] = False
        line = self.step(ws)
        self.is_set_up([line])
        self.assertIn("`epc doctor --recommended`", line)

    def test_a_limit_epc_cannot_set_gives_its_page_as_the_users_step(self) -> None:
        ws = self.laid_out()
        self.host.settings("alice/consumer", approval=None)
        self.host.answers["/repos/alice/consumer/rulesets/0"]["enforcement"] = "disabled"
        line = self.step(ws)
        self.assertTrue(line.startswith("user: consumer: "), line)
        self.assertIn("https://github.com/alice/consumer/", line)
        self.assertNotIn("doctor", line)

    def test_limits_that_only_an_admin_can_set_or_read_are_notes(self) -> None:
        ws = self.laid_out()
        self.host.settings("alice/consumer", limits=None)
        self.host.answers["/repos/alice/consumer"]["permissions"]["admin"] = False
        out = self.printed(ws)
        *notes, last = out.splitlines()
        self.is_set_up([last])
        self.assertEqual(steps(out), [last])
        asked = [line for line in notes if "alice/consumer" in line and "`epc doctor" in line]
        self.assertEqual(len(asked), 2, out)

    def test_the_permissions_of_the_agents_app_are_the_users_step_without_admin_access(
        self,
    ) -> None:
        ws = self.laid_out()
        self.host.installations["alice"]["permissions"]["administration"] = "write"
        self.host.answers["/repos/alice/consumer"]["permissions"]["admin"] = False
        line = self.step(ws)
        self.assertTrue(line.startswith("user: consumer: "), line)
        self.assertIn("https://github.com/settings/apps/agents/permissions", line)
        with self.subTest("a failed read"):
            self.host.deny("/repos/alice/consumer/installation", 500, "the reason")
            line = self.step(ws)
            self.assertTrue(line.startswith("user: consumer: "), line)
            self.assertIn("the reason", line)
            self.assertNotIn("an admin", line)

    def test_a_missing_limit_and_another_failure_give_the_user_and_the_agent_a_step(self) -> None:
        self.edit_config(self.laid_out() / "main" / "consumer", extra=True)
        self.host.settings("alice/consumer", actions_approve=True)
        user, agents = steps(self.printed(self.ws))
        self.assertTrue(user.startswith("user: "), user)
        self.assertIn("`epc doctor --fix`", user)
        self.assertTrue(agents.startswith("agent: "), agents)
        self.assertIn("`epc doctor`", agents)

    def test_each_adoption_under_way_gets_its_step(self) -> None:
        self.add("app")
        self.add("lib")
        self.host.pull("alice/app", 4, "alice", head=FEATURE)
        git("branch", FEATURE, cwd=self.ws / "main" / "lib")
        app, lib = steps(self.printed(self.ws))
        self.assertIn("user: app: read and merge", app)
        self.assertIn("agent: lib: go on with its adoption", lib)

    def test_an_agent_session_without_epicycle_agent_reads_of_a_new_session_first(self) -> None:
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": {}, "user": "alice"}))
        self.host.stored = "token"
        out = self.printed(self.ws, dict(self.env, CLAUDECODE="1"))
        new, add = f"new session in {self.ws}", "`epc repo add"
        self.assertIn(add, out[out.index(new) :])
        for env in (self.env, dict(self.env, CLAUDECODE="1", EPICYCLE_AGENT="1")):
            out = self.printed(self.ws, env)
            self.assertNotIn(new, out)
            self.assertIn(add, out)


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
        self.host.settings("alice/app")
        self.host.permission("alice/app", "alice", "admin")
        self.ws = self.clone(self.bare, self.outside / "app")

    def setup_steps(self) -> list[str]:
        """What epc setup prints, the folder and the host left as they were."""
        folder, writes = snapshot(self.ws), len(self.host.writes)
        result = run(EPC, "setup", cwd=self.ws, env=self.hosted_env())
        self.assertEqual(result.stderr, "")
        self.assertEqual(snapshot(self.ws), folder)
        self.assertEqual(
            [path for path, _ in self.host.writes[writes:] if not MINT.fullmatch(path)], []
        )
        return steps(result.stdout)

    def hosted_env(self) -> dict[str, str]:
        """self.env, with git reading the origin as the host's: epc takes the host from that URL."""
        return {key: value for key, value in self.env.items() if key != "GIT_CONFIG_COUNT"}

    def command(self, *args: str, cwd: Path | None = None) -> None:
        run(EPC, *args, cwd=cwd or self.ws, env=self.env)

    def on_github(self) -> None:
        """Lists the repo at its URL on GitHub, and names the user."""
        url = "https://github.com/alice/app.git"
        git("remote", "set-url", "origin", url, cwd=self.ws / "main" / "app")
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = url
        data["user"] = "alice"
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")

    def adopt(self, number: int = 1) -> None:
        """adopt.md's steps through the finish; number: that of the issue it opens."""
        task = f"app#{number}.1"
        checkout = self.ws / ".tasks" / FEATURE / f"app-{number}.1" / "app"
        self.command("feature", "start", FEATURE, "--title", "Adopt it", "--repo", "app")
        self.command("task", "start", task)
        config = {"check": {"task": "true"}, "checkout": {"setup": "true"}}
        (checkout / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        commit(checkout, "chore: adopt the epicycle workflow")
        # A push as the app's bot passes the insteadOf by.
        env = {**self.env, **self.host.env()}
        message = "chore: adopt the epicycle workflow"
        finish = ("task", "finish", task, "-m", message)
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
        self.command("convert")
        self.on_github()
        self.host.issue("alice/app", 1, "alice", title="`fix/x`: a fix")
        self.adopt(2)
        self.merge()

        (line,) = self.setup_steps()
        self.assertTrue(line.startswith("user: app: "), line)
        self.assertTrue(line.endswith("`epc setup` again"), line)
        self.assertNotIn("the user", line)
        follow([EPC], line, self.outside, self.env, " feature start ", title="a fix")

        (line,) = self.setup_steps()
        self.assertIn("`epc sync`", line)
        self.command("sync")
        self.is_set_up(self.setup_steps())

    def test_the_steps_for_a_primary_on_a_work_branch_make_it_a_feature_whatever_its_name(
        self,
    ) -> None:
        self.command("convert")
        self.on_github()
        main = self.ws / "main" / "app"
        for held, branch in (("feat/x", "feat/x"), ("dev", "feat/dev")):
            with self.subTest(branch=held):
                git("switch", "-q", "-c", held, cwd=main)
                (main / f"{held.replace('/', '-')}.txt").write_text("work\n")
                commit(main, "feat: work")
                run("git", "push", "-q", "-u", "origin", held, cwd=main, env=self.env)
                head = git("rev-parse", "HEAD", cwd=main)
                line, last = self.setup_steps()
                self.assertTrue(line.startswith("user: app: "), line)
                self.is_set_up([last])
                values = dict(type="feat", slug="dev", title="Brought")
                follow([EPC], line, self.outside, self.env, " feature start ", **values)
                feature = self.ws / branch / "app"
                self.assertEqual(git("branch", "--show-current", cwd=feature), branch)
                self.assertEqual(git("rev-parse", "HEAD", cwd=feature), head)
                key = f"branch.{branch}.epicycleStart"
                start = git("rev-parse", "origin/main", cwd=main)
                self.assertEqual(git("config", key, cwd=main), start)
                self.assertEqual(self.setup_steps(), [last])
                tracked = run("git", "config", f"branch.{branch}.merge", cwd=main, check=False)
                self.assertEqual(
                    tracked.stdout.strip(), "refs/heads/feat/x" if held == branch else ""
                )

    def test_the_steps_for_a_worktree_open_a_feature_issue_only_where_it_has_none(self) -> None:
        self.command("convert")
        self.on_github()
        self.command("feature", "start", "feat/x", "--title", "First")
        main, places = self.ws / "main" / "app", [self.ws / b / "app" for b in ("feat/x", "feat/y")]
        git("worktree", "move", places[0], self.outside / "x", cwd=main)
        git("worktree", "add", "-q", "-b", "feat/y", self.outside / "y", cwd=main)
        out = run(EPC, "convert", "--dry-run", cwd=self.ws, env=self.hosted_env()).stdout
        follow([EPC], out, self.outside, self.env, title="Second")
        for place in places:
            self.assertTrue((place / ".git").is_file(), place)
        titles = [data["title"] for path, data in self.host.writes if path.endswith("/issues")]
        self.assertEqual(titles, ["`feat/x`: First", "`feat/y`: Second"])

    def test_the_printed_steps_lead_from_a_lone_clone_to_set_up(self) -> None:
        (line,) = self.setup_steps()
        self.assertIn("`epc convert`", line)
        self.command("convert")
        self.on_github()

        self.is_set_up(self.setup_steps())
        self.adopt()
        (line,) = self.setup_steps()
        self.assertIn("agent: app: go on with its adoption, as `adopt.md`", line)
        self.merge()

        (line,) = self.setup_steps()
        self.assertIn("`epc sync`", line)
        self.command("sync")

        self.is_set_up(self.setup_steps())

    def test_an_adoption_ended_as_adopt_md_says_leaves_the_folder_set_up(self) -> None:
        self.command("convert")
        self.on_github()
        self.adopt()
        (number,) = self.host.pulls["alice/app"]
        # The stub gives a PR opened through its API a head of its own.
        head = git("rev-parse", f"refs/heads/{FEATURE}", cwd=self.bare)
        self.host.push("alice/app", number, head, "alice", "2026-01-02T00:00:00Z")
        self.host.edit("alice/app", number, state="closed")
        self.command("plan", "cancel", "1", "--reason", "declined")
        self.assertFalse((self.ws / FEATURE / "app").exists())
        main = self.ws / "main" / "app"
        self.assertEqual(git("branch", "--list", FEATURE, cwd=main), "")
        self.is_set_up(self.setup_steps())


if __name__ == "__main__":
    unittest.main()
