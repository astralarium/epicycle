"""epc setup: its questions and its plan, outside a workspace and in one."""

from __future__ import annotations

import contextlib
import io
import json
import os
import pty
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import cast
from unittest import mock

import test_epicycle
from hoststub import HostStub
from hoststub import Json
from test_clone import snapshot
from test_epicycle import ENV
from test_epicycle import EPC
from test_epicycle import ROOT
from test_epicycle import KitTest
from test_epicycle import commit
from test_epicycle import git
from test_epicycle import git_reporting
from test_epicycle import run

from epicycle import launcher  # noqa: E402  (test_epicycle puts lib on sys.path)

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import agent  # noqa: E402
from epicycle import config  # noqa: E402
from epicycle import doctor  # noqa: E402
from epicycle import harness  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import setup  # noqa: E402
from epicycle import worktree  # noqa: E402

GITHUB_URL = "https://github.com/alice/app.git"
CLOSING = "Ask the user all of them in one message, then run `epc setup --plan` with the answers as JSON on stdin."
PLAN_CLOSING = "Show the user this plan; once they confirm, run:"
READY = "nothing to do"
AGAIN = "`epc setup --apply` with the same JSON on stdin"
SEVERAL = (
    "epc setup: alice/lib#5 and alice/lib#6 are each titled for chore/epicycle; ask the user which adoption "
    "stays, close the others, then run `epc setup` again\n"
)
# The stop at lib, whose adoption issue alice/lib#5 is open while the run converts lib or adds it
# by URL.
ELSEWHERE = (
    "epc setup: lib's adoption issue https://github.com/alice/lib/issues/5 is open, begun in another "
    "workspace; continue the adoption there, or on the user's word close the issue, then run `epc setup` again\n"
)
# The stop at lib, whose adoption issues GitHub leaves unread.
UNREAD = r"\Aepc setup: lib's adoption issues are unread on GitHub: 500 [^\n]*; run `epc setup` again once GitHub answers\n\Z"
NEEDS = "## Needs attention\n\nNothing: agents are working.\n\n"
MINT = re.compile(r"/app/installations/[0-9]+/access_tokens")


def no_answers(mode: str) -> str:
    source = "the JSON `epc setup --plan` prints" if mode == "apply" else "the JSON"
    return (
        f"epc setup: --{mode} reads the answers as JSON on stdin; pass {source} in a heredoc: `epc setup "
        f"--{mode} <<'EOF'`, the JSON, then `EOF`\n"
    )


def feed(
    *args: object, cwd: str | Path, env: Mapping[str, str], answers: Json | str | None = None
) -> subprocess.CompletedProcess[str]:
    """answers: a dict goes as its JSON, a str as it is; None sends no stdin."""
    text = json.dumps(answers) if isinstance(answers, dict) else answers
    return subprocess.run(
        [str(arg) for arg in args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        input=text,
        stdin=None if text is not None else subprocess.DEVNULL,
    )


def command(answers: Json) -> str:
    return f"epc setup --apply <<'EOF'\n{json.dumps(answers)}\nEOF"


def closed_with(out: str) -> Json:
    lines = out.splitlines()
    assert lines[-3].endswith("epc setup --apply <<'EOF'") and lines[-1] == "EOF", lines[-3:]
    return json.loads(lines[-2])


def adopting(names: str, **checks: str) -> Json:
    return {
        "repos": {
            name: {"adopt": {"check": checks[name]} if name in checks else {}}
            for name in names.split(",")
        }
    }


def changes(host: HostStub, start: int = 0) -> list[tuple[str, Json]]:
    return [(path, data) for path, data in host.writes[start:] if not MINT.fullmatch(path)]


def app_reads_no_permissions(host: HostStub, repo: str) -> None:
    """GET /repos/<repo> answers every permission false for a token the agents' app minted,
    as GitHub does."""
    held = host.answers[f"/repos/{repo}"]

    def answer(params: dict[str, str]) -> Json:
        token = (host.authorizations[-1][2] or "").removeprefix("Bearer ")
        return (
            dict(held, permissions={key: False for key in held["permissions"]})
            if token in host.minted
            else held
        )

    host.answers[f"/repos/{repo}"] = answer


def url_answers(url: str, adopt: bool | Json = False, name: str = "app") -> Json:
    return {"repos": {name: {"url": url, "adopt": adopt}}}


ADMIN_READ = {
    "allow_merge_commit": True,
    "allow_squash_merge": False,
    "allow_rebase_merge": False,
    "allow_auto_merge": False,
    "delete_branch_on_merge": True,
    "has_issues": True,
}


TMP: Path
TEMPLATE: Path | None = None


def setUpModule() -> None:
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-setup-test.")).resolve()
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    shutil.rmtree(TMP)
    test_epicycle.tearDownModule()


def template() -> Path:
    """The folder holding ws/ and cache/ that each WorkspaceTestCase copies,
    built at the first call under test_epicycle's temporary folder, and again once that is gone.
    Its workspace root holds no harness: a harness names the lock folder of its cache.
    """
    global TEMPLATE
    if TEMPLATE is None or not TEMPLATE.is_dir():
        builder = KitTest()
        builder.dir = test_epicycle.TMP.resolve() / "template"
        builder.dir.mkdir()
        builder.env = test_epicycle.served(
            test_epicycle.REMOTE, test_epicycle.ARCHIVES, builder.dir / "cache"
        )
        ws = builder.consumer().parent.parent
        for item in ws.iterdir():
            if item.name in ("epicycle.json", "main", ".epicycle"):
                continue
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink()
        TEMPLATE = builder.dir
    return TEMPLATE


class EndedBodyTest(unittest.TestCase):
    def test_ending_an_adoption_leaves_a_cancelled_fix_tasks_struck_line_and_names_no_such_fix(
        self,
    ) -> None:
        text = (
            "## Tasks\n\n- [ ] web#1.1 Adopt the epicycle workflow: In progress\n"
            "- ~~web#1.2 Fix web's checks~~: Cancelled: covered\n- [ ] web#1.3 Fix the docs: Planned\n"
        )
        self.assertEqual(
            setup.ended_body(text, "web"),
            "## Tasks\n\n- ~~web#1.1 Adopt the epicycle workflow~~: Cancelled: adoption ended\n"
            "- ~~web#1.2 Fix web's checks~~: Cancelled: covered\n"
            "- ~~web#1.3 Fix the docs~~: Cancelled: adoption ended\n",
        )
        self.assertEqual(setup.ended_fixes(text, "web", "web#1.1"), ["web#1.3"])


class FolderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        tools = self.dir / "tools"
        tools.mkdir()
        self.host.cli(tools)
        self.host.app(installed=True)
        self.env = dict(
            ENV,
            **self.host.env(),
            **self.host.app_env(),
            PATH=f"{tools}:{ENV['PATH']}",
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_REMOTE=str(self.dir / "absent.git"),
        )
        self.outside = self.dir / "outside"
        self.outside.mkdir()

    def remote(self, name: str = "app") -> Path:
        source = Path(tempfile.mkdtemp(dir=self.dir)) / name
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        (source / "README.md").write_text(f"# {name}\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = source.parent / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        return remote

    def checkout(self, path: Path, name: str = "app", origin: str | None = None) -> Path:
        run("git", "clone", "-q", self.remote(name), path, cwd=self.dir)
        if origin:
            git("remote", "set-url", "origin", origin, cwd=path)
        return path

    def folder(self, name: str, **files: str) -> Path:
        path = self.outside / name
        path.mkdir()
        for file, text in files.items():
            (path / file).write_text(text)
        return path

    def run_setup(
        self,
        *args: str,
        cwd: str | Path,
        env: Mapping[str, str] | None = None,
        answers: Json | str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return feed(EPC, "setup", *args, cwd=cwd, env=env or self.env, answers=answers)

    def setup(self, *args: str, cwd: str | Path, answers: Json | str | None = None) -> str:
        result = self.run_setup(*args, cwd=cwd, answers=answers)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def plan(self, answers: Json | str | None = None, *, cwd: str | Path) -> str:
        return self.setup("--plan", cwd=cwd, answers={} if answers is None else answers)

    def refused(self, *args: str, cwd: str | Path, answers: Json | str | None = None) -> str:
        result = self.run_setup(*args, cwd=cwd, answers=answers)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def questions(self, out: str) -> list[str]:
        return [line.strip() for line in out.splitlines() if line[:3].strip().rstrip(".").isdigit()]


class SetupTest(FolderTest):
    def test_epc_setup_names_a_broken_app_key_not_a_gh_login(self) -> None:
        self.host.repo("alice/app")
        folder = self.folder("project")
        self.checkout(folder / "app", origin=GITHUB_URL)
        self.env = {
            key: value for key, value in self.env.items() if not key.startswith("EPICYCLE_APP")
        }
        config = Path(self.env["XDG_CONFIG_HOME"]) / "epicycle"
        config.mkdir(mode=0o700)
        key = config / "app.pem"
        (config / "agent.json").write_text(json.dumps({"app": 1, "key": str(key)}))
        line = f"the app's key {key} is missing; restore the key, or run `epc agent setup` for a new app"
        self.assertEqual(self.setup(cwd=folder), f"{line}\nThen run `epc setup`.\n")
        self.assertEqual(self.refused("--apply", cwd=folder, answers={}), f"epc setup: {line}\n")

    def test_epc_setup_names_a_broken_app_key_and_a_revoked_gh_login_together(self) -> None:
        self.host.repo("alice/app")
        folder = self.folder("project")
        self.checkout(folder / "app", origin=GITHUB_URL)
        self.env = {
            key: value for key, value in self.env.items() if not key.startswith("EPICYCLE_APP")
        }
        config = Path(self.env["XDG_CONFIG_HOME"]) / "epicycle"
        config.mkdir(mode=0o700)
        key = config / "app.pem"
        (config / "agent.json").write_text(json.dumps({"app": 1, "key": str(key)}))
        self.host.revoked.add(self.env["GH_TOKEN"])
        self.assertEqual(
            self.setup(cwd=folder),
            "gh: logged out; run `gh auth login`\n"
            f"the app's key {key} is missing; restore the key, or run `epc agent setup` for a new app\n"
            "Then run `epc setup`.\n",
        )

    def test_epc_setup_with_no_app_configured_names_epc_agent_setup_and_stops_before_the_plan(
        self,
    ) -> None:
        self.host.repo("alice/app")
        folder = self.folder("project")
        self.checkout(folder / "app", origin=GITHUB_URL)
        before = snapshot(folder)
        self.env = {
            key: value for key, value in self.env.items() if not key.startswith("EPICYCLE_APP")
        }
        no_app = (
            "no agents' app; run `epc agent setup`, or in a cloud environment set the secrets EPICYCLE_APP and "
            "EPICYCLE_APP_KEY"
        )
        for mode, answers, rerun in (
            ([], None, "`epc setup`"),
            (["--plan"], {}, "`epc setup --plan` with the same answers"),
        ):
            with self.subTest(mode=mode):
                self.assertEqual(
                    self.setup(*mode, cwd=folder, answers=answers), f"{no_app}\nThen run {rerun}.\n"
                )
        self.assertEqual(self.refused("--apply", cwd=folder, answers={}), f"epc setup: {no_app}\n")
        self.assertEqual(snapshot(folder), before)
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_with_a_git_older_than_the_kit_supports_names_the_version_it_needs(
        self,
    ) -> None:
        env = git_reporting(self.dir / "old-git", self.env)
        for mode, answers in (([], None), (["--plan"], {}), (["--apply"], {})):
            with self.subTest(mode=mode):
                result = self.run_setup(*mode, cwd=self.outside, env=env, answers=answers)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(
                    result.stderr, "epc setup: needs git 2.39 or later; found git 2.38.1\n"
                )

    def test_epc_doctor_and_the_guard_run_with_a_git_below_the_floor(self) -> None:
        env = git_reporting(self.dir / "old-git", self.env)
        ws = self.folder("ws")
        (ws / "epicycle.json").write_text(json.dumps({"repos": {}}))
        result = run(EPC, "doctor", cwd=ws, env=env, check=False)
        self.assertIn("epc doctor: needs git 2.39 or later; found git 2.38.1\n", result.stderr)
        self.assertRegex(result.stderr, r"epc doctor: [0-9]+ failed\n$")
        result = run(EPC, "guard", "--cwd", ws, "--", "git status", cwd=ws, env=env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_epc_setup_prints_each_question_with_its_default_and_json_key_then_the_default_answers_as_json_and_asks_for_one_message(
        self,
    ) -> None:
        self.host.repo("alice/app")
        folder = self.folder("project", **{"notes.txt": "x\n"})
        self.checkout(folder / "app", origin=GITHUB_URL)
        lines = self.setup(cwd=folder).splitlines()
        start = lines.index("Questions:")
        block = lines[start + 1 : -2]
        self.assertEqual(lines[-1], CLOSING)
        self.assertEqual(
            [line.strip().split(".")[0] for line in block],
            [str(n) for n in range(1, len(block) + 1)],
        )
        for line in block:
            with self.subTest(line=line):
                self.assertRegex(line, r"^  [0-9]+\. .+\. Default: .+\. Key: [a-z]")
        self.assertEqual(
            [line.rpartition("Key: ")[2] for line in block],
            [
                "repos.<name>.url",
                "repos.<name>.adopt",
                "repos.app.adopt",
                "repos.app.adopt.check.feature",
                "repos.app.adopt.checkout.setup",
                "move.notes.txt",
                "dir",
            ],
        )
        self.assertEqual(lines[-2], 'Default answers: {"repos": {"app": {"adopt": {}}}}')

    def test_epc_setup_plan_and_apply_with_a_terminal_stdin_refuse_naming_the_heredoc(self) -> None:
        folder = self.folder("empty")
        before = snapshot(self.outside)
        for mode in ("plan", "apply"):
            with self.subTest(mode=mode):
                main, terminal = pty.openpty()
                try:
                    result = subprocess.run(
                        [str(EPC), "setup", f"--{mode}"],
                        cwd=folder,
                        env=self.env,
                        stdin=terminal,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                finally:
                    os.close(main)
                    os.close(terminal)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, no_answers(mode))
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_setup_plan_with_an_empty_object_plans_every_default_and_prints_the_full_json_back(
        self,
    ) -> None:
        self.host.repo("alice/app")
        folder = self.folder("project", **{"notes.txt": "x\n"})
        self.checkout(folder / "app", origin=GITHUB_URL)
        self.checkout(folder / "lib", "lib", origin="https://example.invalid/lib.git")
        out = self.plan(cwd=folder)
        self.assertIn("  convert in place: epc convert --worktrees\n", out)
        self.assertIn(
            "  app: task worktree, epc install; committed; no check: the agent proposes one on its PR\n",
            out,
        )
        self.assertEqual(
            closed_with(out), {"repos": {"app": {"adopt": {}}, "lib": {"adopt": False}}}
        )

    def test_epc_setup_plan_closes_with_show_the_user_this_plan_and_the_epc_setup_apply_command_whose_heredoc_holds_the_json(
        self,
    ) -> None:
        self.host.repo("alice/app")
        app = self.checkout(self.outside / "app", origin=GITHUB_URL)
        answers = {"repos": {"app": {"adopt": {"check": "make test"}}}}
        lines = self.plan(answers, cwd=app).splitlines()
        self.assertEqual(lines[-4:], [PLAN_CLOSING, *command(answers).splitlines()])
        self.assertIn("  app: task worktree, epc install, check `make test`; committed", lines)

    def test_epc_setup_plan_refuses_in_one_line_each_answer_that_fits_no_part_of_the_state(
        self,
    ) -> None:
        self.host.repo("alice/app")
        self.host.repo("alice/fork", fork=True)
        clone = self.checkout(self.outside / "app", origin=GITHUB_URL)
        fork = self.checkout(
            self.outside / "fork", "fork", origin="https://github.com/alice/fork.git"
        )
        empty = self.folder("empty")
        cases = [
            (
                clone,
                {"repos": {}, "plans": 1},
                "unknown key plans; the answers hold dir, move and repos",
            ),
            (
                clone,
                {"repos": {"app": {"adopt": {}, "check": "x"}}},
                "unknown key repos.app.check; a repo's answers hold url, adopt, skip_setup",
            ),
            (
                clone,
                {"repos": {"web": {"adopt": {}}}},
                "repos.web: no repo web here; name one of app, or give its url",
            ),
            (
                fork,
                {"repos": {"fork": {"adopt": {}}}},
                "repos.fork.adopt: fork is a fork; set repos.fork.adopt false",
            ),
            (
                clone,
                {"repos": {"app": {"adopt": {"tests": "make"}}}},
                "repos.app.adopt: unknown field 'tests'; epicycle.json holds version, commit, check, checkout",
            ),
            (
                clone,
                {"repos": {"app": {"adopt": {"check": {"skip": "make"}}}}},
                "repos.app.adopt: unknown field 'check.skip'; check holds commit, feature, pr",
            ),
            (
                clone,
                {"repos": {"app": {"adopt": True}}},
                "repos.app.adopt is neither false nor an object; set it false or to epicycle.json's keys",
            ),
            (clone, {"dir": "ws"}, f"dir: {clone} is a lone clone, which takes no dir; drop dir"),
            (
                empty,
                {"repos": {"app": {"url": GITHUB_URL, "adopt": {"check": "make test"}}}},
                "repos.app.adopt: app is yet to clone and takes no keys now; adopt it with {}; the agent proposes "
                "its check on its PR",
            ),
        ]
        for folder, answers, refusal in cases:
            with self.subTest(answers=answers):
                self.assertEqual(
                    self.refused("--plan", cwd=folder, answers=answers), f"epc setup: {refusal}\n"
                )

    def test_epc_setup_plan_refuses_stdin_that_is_no_json_object_in_one_line(self) -> None:
        folder = self.folder("empty")
        for text, refusal in (
            (
                "[1]",
                "the answers on stdin are no JSON object; pass one object, as `epc setup` prints the answers",
            ),
            ("{", "the answers on stdin are no JSON: "),
        ):
            with self.subTest(text=text):
                stderr = self.refused("--plan", cwd=folder, answers=text)
                self.assertTrue(stderr.startswith(f"epc setup: {refusal}"), stderr)
                self.assertEqual(len(stderr.splitlines()), 1, stderr)

    def test_epc_setup_plan_and_apply_without_json_on_stdin_refuse_naming_their_fix(self) -> None:
        folder = self.folder("empty")
        self.assertEqual(self.refused("--plan", cwd=folder), no_answers("plan"))
        self.assertEqual(self.refused("--apply", cwd=folder), no_answers("apply"))

    def test_epc_setup_in_a_folder_with_no_entry_asks_for_the_urls_and_epc_setup_plan_names_epc_init_there_and_epc_repo_add_per_url(
        self,
    ) -> None:
        folder = self.folder("empty")
        questions = self.questions(self.setup(cwd=folder))
        self.assertEqual(
            questions[0],
            "1. The URL of each repo to clone into the workspace, by its name. "
            "Default: none. Key: repos.<name>.url",
        )
        lib = "https://github.com/alice/lib.git"
        out = self.plan({"repos": {"app": {"url": GITHUB_URL}, "lib": {"url": lib}}}, cwd=folder)
        self.assertIn(f"  {folder} becomes the workspace: epc init\n", out)
        for name, url in (("app", GITHUB_URL), ("lib", lib)):
            self.assertIn(f"  epc repo add {url}\n", out)
        self.assertIn(f"  {folder} becomes the workspace: epc init\n", self.plan({}, cwd=folder))

    def test_epc_setup_plan_names_the_repo_to_clone_as_its_json_name_where_it_differs_from_the_urls(
        self,
    ) -> None:
        folder = self.folder("empty")
        out = self.plan(url_answers(GITHUB_URL, name="site"), cwd=folder)
        self.assertIn(f"  epc repo add site={GITHUB_URL}\n", out)

    def test_epc_setup_plan_reads_a_url_not_yet_cloned_on_the_host_and_offers_no_adoption_for_a_fork_a_repo_whose_default_branch_holds_epicycle_json_or_a_repo_the_user_cannot_write_to(
        self,
    ) -> None:
        self.host.repo("alice/app")
        self.host.repo("alice/fork", fork=True)
        self.host.repo("alice/done")
        self.host.file("alice/done", "epicycle.json", "{}")
        self.host.repo("bob/theirs", push=False)
        cases = {
            "app": None,
            "fork": "unmanaged: a fork",
            "done": "epicycle workflow set up",
            "theirs": "unmanaged: no write access",
        }
        refusals = {
            "fork": "fork is a fork",
            "done": "done has the epicycle workflow set up",
            "theirs": "the gh login holds no write access to theirs",
        }
        for name, reason in cases.items():
            with self.subTest(name=name):
                folder = self.folder(name)
                url = f"https://github.com/{'bob' if name == 'theirs' else 'alice'}/{name}.git"
                out = self.plan({"repos": {name: {"url": url}}}, cwd=folder)
                self.assertIn(
                    f"  {name} ({url}): {reason or 'epicycle workflow not set up'}\n", out
                )
                self.assertEqual(
                    closed_with(out)["repos"][name]["adopt"], {} if reason is None else False
                )
                if reason:
                    self.assertIn(
                        f"repos.{name}.adopt: {refusals[name]}; set repos.{name}.adopt false",
                        self.refused("--plan", cwd=folder, answers=url_answers(url, {}, name)),
                    )
        self.assertIn("/repos/alice/done/contents/epicycle.json?ref=main", self.host.requests)

    def test_epc_setup_plan_and_apply_outside_a_workspace_with_a_url_whose_repo_holds_two_open_adoption_issues_stop_in_that_line_and_run_nothing(
        self,
    ) -> None:
        self.host.repo("alice/lib")
        for number in (5, 6):
            self.host.issue("alice/lib", number, "alice", title=setup.ISSUE_TITLE, body="")
        folder = self.folder("empty")
        before = snapshot(folder)
        for args in (["--plan"], ["--apply"]):
            with self.subTest(args=args):
                result = self.run_setup(
                    *args,
                    cwd=folder,
                    answers=url_answers("https://github.com/alice/lib.git", {}, "lib"),
                )
                self.assertEqual((result.returncode, result.stderr), (1, SEVERAL), result.stdout)
                self.assertIn(
                    "  lib (https://github.com/alice/lib.git): open adoption issues alice/lib#5 and "
                    "alice/lib#6\n",
                    result.stdout,
                )
                self.assertNotIn("the plan:", result.stdout)
                self.assertEqual(snapshot(folder), before)
                self.assertEqual(changes(self.host), [])

    def test_epc_setup_asks_no_check_for_a_repo_not_yet_cloned(self) -> None:
        self.host.repo("alice/app")
        folder = self.folder("empty")
        self.assertNotIn("check", self.setup(cwd=folder))
        self.assertNotIn("check", self.plan(url_answers(GITHUB_URL), cwd=folder))

    def test_epc_setup_in_a_folder_of_files_without_a_checkout_asks_for_the_url_and_offers_no_new_repo(
        self,
    ) -> None:
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        out = self.setup(cwd=folder)
        questions = self.questions(out)
        self.assertEqual(
            [line.rpartition("Key: ")[2] for line in questions],
            ["repos.<name>.url", "repos.<name>.adopt", "move.README.md", "dir"],
        )
        self.assertIn("Default: none.", questions[0])
        self.assertIn("Default: adopt ({}) where it can.", questions[1])
        self.assertNotIn("create", out)
        self.assertIn(f"  {folder} becomes the workspace: epc init\n", self.plan({}, cwd=folder))

    def test_epc_setup_lists_each_entry_beside_the_checkouts_dotfiles_left_out_and_asks_its_move_with_the_default_that_it_stays(
        self,
    ) -> None:
        folder = self.folder("project", **{"notes.txt": "x\n", ".env": "x\n", "AGENTS.md": "x\n"})
        (folder / "docs").mkdir()
        self.checkout(folder / "app")
        out = self.setup(cwd=folder)
        self.assertNotIn("AGENTS.md", out)
        self.assertIn("  entries beside the checkouts: docs, notes.txt\n", out)
        moves = [line for line in self.questions(out) if "Key: move." in line]
        self.assertEqual(
            [line.partition(". ")[2] for line in moves],
            [
                f"Where to move {entry}, a path in the workspace, or leave it where it is. Default: it stays. "
                f"Key: move.{entry}"
                for entry in ("docs", "notes.txt")
            ],
        )
        self.assertNotIn(".env", out)
        self.assertNotIn("move", closed_with(self.plan(cwd=folder)))

    def test_epc_setup_plan_refuses_a_move_whose_entry_is_missing_or_whose_target_exists_in_one_line(
        self,
    ) -> None:
        folder = self.folder(
            "project",
            **{
                "notes.txt": "x\n",
                "todo.txt": "x\n",
                "AGENTS.md": "x\n",
                "CLAUDE.md": "@AGENTS.md\n",
            },
        )
        self.checkout(folder / "app")
        (folder / "docs").mkdir()
        held = "that setup moves; name one of docs, notes.txt, todo.txt"
        cases = [
            (
                {"gone.txt": "docs/gone.txt"},
                f"move.gone.txt: {folder} holds no entry gone.txt {held}",
            ),
            ({"gone.txt": "todo.txt"}, f"move.gone.txt: {folder} holds no entry gone.txt {held}"),
            (
                {"AGENTS.md": "docs/AGENTS.md", "CLAUDE.md": "docs/CLAUDE.md"},
                f"move.AGENTS.md: {folder} holds no entry AGENTS.md {held}",
            ),
            (
                {"notes.txt": "todo.txt"},
                f"move.notes.txt: {folder / 'todo.txt'} exists; name a free path",
            ),
            (
                {"notes.txt": "main/notes.txt"},
                f"move.notes.txt: {folder / 'main' / 'notes.txt'} lies in the workspace's own; name a free path",
            ),
            (
                {"notes.txt": "AGENTS.md"},
                f"move.notes.txt: {folder / 'AGENTS.md'} lies in the workspace's own; name a free path",
            ),
            (
                {"docs": "docs/old"},
                f"move.docs: {folder / 'docs' / 'old'} lies in the moved entry docs; name a "
                "free path",
            ),
            (
                {"notes.txt": "todo.txt/notes.txt"},
                f"move.notes.txt: {folder / 'todo.txt'} is no folder; name a free path",
            ),
            (
                {"notes.txt": "."},
                "move.notes.txt: . names the workspace's folder; name a path inside the workspace's folder",
            ),
            (
                {"notes.txt": "x", "todo.txt": "x"},
                "move.notes.txt and move.todo.txt name one path; name a free path for each",
            ),
            (
                {"notes.txt": "x", "todo.txt": "x/todo.txt"},
                "move.notes.txt and move.todo.txt name one path; name a free path for each",
            ),
        ]
        for move, refusal in cases:
            with self.subTest(move=move):
                self.assertEqual(
                    self.refused("--plan", cwd=folder, answers={"move": move}),
                    f"epc setup: {refusal}\n",
                )
        out = self.plan({"move": {"notes.txt": "docs/notes.txt"}}, cwd=folder)
        self.assertIn(f"  move {folder / 'notes.txt'} to {folder / 'docs' / 'notes.txt'}\n", out)

    def test_epc_setup_refuses_create_visibility_and_commit_as_unknown_options(self) -> None:
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        for option in (
            ["--create", "alice/proj"],
            ["--visibility", "private"],
            ["--commit", "README.md"],
        ):
            for mode in ([], ["--plan"], ["--apply"]):
                with self.subTest(option=option, mode=mode):
                    result = self.run_setup(*mode, *option, cwd=folder)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(
                        result.stderr,
                        f"epc: unrecognized arguments: {' '.join(option)}; epc -h prints "
                        "its usage\n",
                    )
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_refuses_the_answer_flags_as_unknown_options(self) -> None:
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        for option in (
            ["--url", GITHUB_URL],
            ["--dir", "ws"],
            ["--adopt", "none"],
            ["--check", "app=true"],
            ["--checkout-setup", "app=true"],
        ):
            with self.subTest(option=option):
                result = self.run_setup("--plan", *option, cwd=folder, answers={})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    result.stderr,
                    f"epc: unrecognized arguments: {' '.join(option)}; epc -h prints its usage\n",
                )

    def test_epc_setup_plan_in_a_folder_of_checkouts_and_dotfiles_alone_prints_the_plan_of_epc_convert_worktrees_dry_run_in_place(
        self,
    ) -> None:
        folder = self.folder("project", **{".env": "x\n"})
        self.checkout(folder / "app")
        self.checkout(folder / "lib", "lib")
        dry = run(
            EPC, "convert", "--worktrees", "--dry-run", cwd=folder, env=self.env
        ).stdout.splitlines()
        out = self.plan(cwd=folder)
        self.assertIn(f"found: {folder}, a folder of checkouts\n", out)
        self.assertIn("  convert in place: epc convert --worktrees\n", out)
        for line in dry[:-1]:
            with self.subTest(line=line):
                self.assertIn(f"  {line.removeprefix('epc: ')}\n", out)

    def test_epc_setup_in_a_folder_of_checkouts_asks_for_the_workspaces_folder_defaulting_to_it_and_epc_setup_plan_names_dir(
        self,
    ) -> None:
        folder = self.folder("project", **{"notes.txt": "x\n"})
        self.checkout(folder / "app")
        questions = self.questions(self.setup(cwd=folder))
        self.assertTrue(
            questions[-1].endswith(f"Default: this folder, {folder}. Key: dir"), questions
        )
        out = self.plan({"dir": "ws"}, cwd=folder)
        self.assertIn("  convert: epc convert --worktrees app --dir ws\n", out)
        self.assertIn(f"  move {folder / 'app'} to {folder / 'ws' / 'main' / 'app'}\n", out)
        self.assertIn(
            f"  open a new agent session in {folder / 'ws'} and run the command below\n", out
        )
        self.assertEqual(closed_with(out), {"dir": "ws", "repos": {"app": {"adopt": False}}})

    def test_epc_setup_plan_in_a_lone_clone_prints_the_convert_plan_its_linked_worktrees_moves_included(
        self,
    ) -> None:
        app = self.checkout(self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        out = self.plan(cwd=app)
        self.assertIn(f"found: {app}, a lone clone\n", out)
        self.assertIn(f"  move {app} to {app / 'main' / 'app'}\n", out)
        self.assertIn(
            f"  move the linked worktree {beside} to {app / 'feat-beside' / 'app'}\n", out
        )

    def test_epc_setup_in_a_linked_worktree_outside_a_workspace_prints_epc_setup_in_its_primary_checkout(
        self,
    ) -> None:
        app = self.checkout(self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        for mode, answers in (([], None), (["--plan"], {})):
            with self.subTest(mode=mode):
                self.assertEqual(
                    self.setup(*mode, cwd=beside, answers=answers),
                    f"found: {beside}, a linked worktree outside a workspace\n"
                    f"Run `cd {app} && epc setup`\n",
                )

    def test_epc_setup_in_a_checkout_without_origin_prints_converts_refusal_the_users_fix_adding_its_origin_and_asks_no_question(
        self,
    ) -> None:
        app = self.checkout(self.outside / "app")
        git("remote", "remove", "origin", cwd=app)
        sub = app / "sub"
        sub.mkdir()
        for folder in (app, sub):
            for mode, answers in (([], None), (["--plan"], {})):
                with self.subTest(folder=folder.name, mode=mode):
                    out = self.setup(*mode, cwd=folder, answers=answers)
                    self.assertIn(
                        f"refused: {app} has no origin; run `git -C {app} remote add origin <url>` (the "
                        "user's fix)\n",
                        out,
                    )
                    self.assertIn("  app: no origin\n", out)
                    self.assertNotIn("Questions:", out)
                    self.assertNotIn(PLAN_CLOSING, out)
                    self.assertTrue(out.endswith(" again.\n"), out)

    def test_epc_setup_lists_a_checkout_without_origin_among_the_repos_as_no_origin(self) -> None:
        folder = self.folder("project")
        self.checkout(folder / "app", origin=GITHUB_URL)
        lib = self.checkout(folder / "lib")
        git("remote", "remove", "origin", cwd=lib)
        self.host.repo("alice/app")
        for mode, answers in (([], None), (["--plan"], {})):
            with self.subTest(mode=mode):
                out = self.setup(*mode, cwd=folder, answers=answers)
                self.assertIn(f"  app ({GITHUB_URL}): epicycle workflow not set up\n", out)
                self.assertIn("  lib: no origin\n", out)

    def test_epc_setup_prints_each_convert_refusal_with_its_fix_and_whose_fix_it_is(self) -> None:
        app = self.checkout(self.outside / "app")
        locked, merging = self.outside / "app-locked", self.outside / "app-merging"
        git("worktree", "add", "-q", "--lock", "-b", "feat/locked", locked, cwd=app)
        git("worktree", "add", "-q", "-b", "feat/merging", merging, cwd=app)
        head = git("rev-parse", "HEAD", cwd=app)
        (Path(git("rev-parse", "--absolute-git-dir", cwd=merging)) / "MERGE_HEAD").write_text(
            f"{head}\n"
        )
        for mode, answers in (([], None), (["--plan"], {})):
            with self.subTest(mode=mode):
                out = self.setup(*mode, cwd=app, answers=answers)
                self.assertIn(
                    f"refused: the worktree {locked} is locked (added with --lock); run `git -C {app} "
                    f"worktree unlock {locked}`; then convert (the agent's fix)\n",
                    out,
                )
                self.assertIn(
                    f"refused: the worktree {merging} is in the middle of a merge; finish or abort the merge, then "
                    "convert (the user's fix)\n",
                    out,
                )
                self.assertNotIn("Questions:", out)
                self.assertNotIn(PLAN_CLOSING, out)

    def test_epc_setup_prints_the_convert_refusal_of_a_bare_repo_in_a_folder_with_its_fix_and_whose_fix_it_is(
        self,
    ) -> None:
        dotted = self.folder("dotted", **{".env": "x\n"})
        mixed = self.folder("mixed")
        self.checkout(mixed / "app")
        for folder in (dotted, mixed):
            bare = folder / "core.git"
            run("git", "clone", "-q", "--bare", self.remote("core"), bare, cwd=self.dir)
            for mode, answers in (([], None), (["--plan"], {})):
                with self.subTest(folder=folder.name, mode=mode):
                    out = self.setup(*mode, cwd=folder, answers=answers)
                    self.assertIn(
                        f"refused: {bare} is a bare repo; run `epc convert --worktrees {bare}` "
                        "(the agent's fix)\n",
                        out,
                    )
                    self.assertNotIn(PLAN_CLOSING, out)

    def test_epc_setup_and_epc_setup_plan_leave_every_file_and_ref_unchanged(self) -> None:
        self.host.repo("alice/app")
        empty = self.folder("empty")
        files = self.folder("files", **{"README.md": "# files\n", ".gitignore": "*.log\n"})
        clones = self.folder("clones", **{".env": "x\n"})
        self.checkout(clones / "app", origin=GITHUB_URL)
        mixed = self.folder("mixed", **{"notes.txt": "x\n"})
        self.checkout(mixed / "lib", "lib")
        app = self.checkout(self.outside / "app")
        git("worktree", "add", "-q", "-b", "feat/beside", self.outside / "app-feature", cwd=app)
        bare = self.dir / "outside" / "bare.git"
        run("git", "clone", "-q", "--bare", self.remote("core"), bare, cwd=self.dir)
        unnamed = self.checkout(self.outside / "unnamed", "web")
        git("remote", "remove", "origin", cwd=unnamed)
        before = snapshot(self.outside)
        for folder, answers in (
            (empty, url_answers(GITHUB_URL)),
            (files, url_answers(GITHUB_URL)),
            (clones, {}),
            (mixed, {}),
            (app, {}),
            (bare, {}),
            (unnamed, {}),
        ):
            for mode, given in (([], None), (["--plan"], answers)):
                with self.subTest(folder=folder.name, mode=mode):
                    self.setup(*mode, cwd=folder, answers=given)
                    self.assertEqual(snapshot(self.outside), before)
        cache = self.dir / "cache"
        self.assertEqual(
            [f.name for f in cache.iterdir() if f.name != "agent"] if cache.exists() else [], []
        )
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_and_epc_agent_env_read_the_harness_through_one_function(self) -> None:
        for env, name in (
            ({"CLAUDECODE": "1"}, "claude"),
            ({"CODEX_SESSION_ID": "s"}, "codex"),
            ({"CODEX_THREAD_ID": "t"}, "codex"),
            ({"CLAUDECODE": "0"}, None),
            ({}, None),
        ):
            with self.subTest(env=env):
                self.assertEqual(harness.session_harness(env), name)
                self.assertEqual(setup.front_end(env)[0], name)

    def test_epc_setup_names_the_resume_step_of_the_agent_and_front_end_running_it(self) -> None:
        cases = {
            (("CLAUDECODE", "1"),): "exit and run `claude --continue` in /ws",
            (
                ("CLAUDECODE", "1"),
                ("CLAUDE_CODE_ENTRYPOINT", "claude-vscode"),
            ): "reload the window and reopen this conversation from the Claude Code panel's Session history",
            (
                ("CLAUDECODE", "1"),
                ("CLAUDE_CODE_ENTRYPOINT", "claude-desktop"),
            ): "reopen this conversation in the Code tab",
            (
                ("CLAUDECODE", "1"),
                ("CLAUDE_CODE_ENTRYPOINT", "sdk-py"),
            ): "exit and run `claude --continue` in /ws",
            (("CODEX_THREAD_ID", "t"),): "exit and run `codex resume --last` in /ws",
            (): None,
        }
        for env, step in cases.items():
            with self.subTest(env=env):
                resume = setup.resume_step(dict(env), Path("/ws"))
                self.assertEqual(resume and resume[0], step)

    def test_epc_setup_plan_in_a_folder_converted_in_place_closes_its_building_with_the_resume_step(
        self,
    ) -> None:
        app = self.checkout(self.outside / "app")
        env = {
            key: value for key, value in self.env.items() if not key.startswith(("CLAUDE", "CODEX"))
        }
        result = self.run_setup("--plan", cwd=app, env=dict(env, CODEX_SESSION_ID="s"), answers={})
        self.assertIn(
            f'  exit and run `codex resume --last` in {app}, then say "continue setup"; or open a new session there '
            "and run the command below\n",
            result.stdout,
        )


class RefusalTest(unittest.TestCase):
    def test_each_refusal_of_epc_setup_is_one_line_naming_its_fix(self) -> None:
        cases = [
            ("{", "pass one object, as `epc setup` prints the answers"),
            ("[1]", "pass one object, as `epc setup` prints the answers"),
            ({"plans": 1}, "the answers hold dir, move and repos"),
            ({"dir": ""}, "set dir to the workspace's folder"),
            ({"move": []}, "map each entry's name to its path in the workspace"),
            ({"move": {"a/b": "x"}}, "name an entry of the folder"),
            ({"move": {"a": "/x"}}, "give a path relative to its folder"),
            ({"repos": []}, "map each repo's name to its answers"),
            ({"repos": {"-x": {}}}, f"a name takes {config.REPO_NAME_RULE}"),
            ({"repos": {"a": 1}}, "make repos.a an object of url, adopt, skip_setup"),
            ({"repos": {"a": {"settings": 1}}}, "a repo's answers hold url, adopt, skip_setup"),
            ({"repos": {"a": {"url": ""}}}, "give the repo's URL"),
            ({"repos": {"a": {"adopt": 1}}}, "set it false or to epicycle.json's keys"),
            ({"repos": {"a": {"adopt": {"version": "1.0.0"}}}}, "drop version"),
            (
                {"repos": {"a": {"adopt": {"tests": "make"}}}},
                "epicycle.json holds version, commit, check, checkout",
            ),
            ({"repos": {"a": {"skip_setup": False}}}, "set skip_setup true or drop the key"),
        ]
        for answers, fix in cases:
            with self.subTest(answers=answers):
                text = answers if isinstance(answers, str) else json.dumps(answers)
                with self.assertRaises(setup.Failure) as raised:
                    setup.answers_of(text)
                message = str(raised.exception)
                self.assertEqual(len(message.splitlines()), 1, message)
                self.assertTrue(message.endswith(f"; {fix}"), message)


class FrontEndTest(unittest.TestCase):
    def test_front_end_names_claude_codes_cli_from_claudecode_with_claude_code_entrypoint_cli_or_unset(
        self,
    ) -> None:
        self.assertEqual(
            setup.front_end({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}), ("claude", "cli")
        )
        self.assertEqual(setup.front_end({"CLAUDECODE": "1"}), ("claude", "cli"))

    def test_front_end_names_claude_code_in_vs_code_from_claude_code_entrypoint_claude_vscode(
        self,
    ) -> None:
        self.assertEqual(
            setup.front_end({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "claude-vscode"}),
            ("claude", "vscode"),
        )

    def test_front_end_names_the_claude_desktop_app_from_claude_code_entrypoint_claude_desktop(
        self,
    ) -> None:
        self.assertEqual(
            setup.front_end({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}),
            ("claude", "desktop"),
        )

    def test_front_end_gives_another_claude_code_entrypoint_the_clis_line(self) -> None:
        env = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "sdk-py"}
        self.assertEqual(setup.front_end(env), ("claude", "cli"))
        self.assertEqual(
            setup.resume_step(env, Path("/ws")), setup.resume_step({"CLAUDECODE": "1"}, Path("/ws"))
        )

    def test_front_end_names_codex_from_codex_session_id_or_codex_thread_id(self) -> None:
        self.assertEqual(setup.front_end({"CODEX_SESSION_ID": "s"}), ("codex", None))
        self.assertEqual(setup.front_end({"CODEX_THREAD_ID": "t"}), ("codex", None))

    def test_front_end_names_an_unknown_agent_where_no_marker_is_set(self) -> None:
        self.assertEqual(setup.front_end({}), (None, None))
        self.assertEqual(setup.front_end({"CLAUDECODE": "0"}), (None, None))


class ApplyTest(FolderTest):
    def setUp(self) -> None:
        super().setUp()
        env = {
            key: value for key, value in self.env.items() if not key.startswith(("CLAUDE", "CODEX"))
        }
        self.env = dict(
            env,
            EPICYCLE_REMOTE=str(test_epicycle.REMOTE),
            EPICYCLE_ARCHIVE=f"file://{test_epicycle.ARCHIVES}/{{commit}}.tar.gz",
            GIT_ALLOW_PROTOCOL="file",
        )
        self.cli = dict(self.env, CLAUDECODE="1")

    def apply(self, answers: Json, cwd: str | Path, env: Mapping[str, str] | None = None) -> str:
        result = self.run_setup("--apply", cwd=cwd, env=env, answers=answers)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def last(self, out: str) -> str:
        return out.splitlines()[-1]

    def resume(self, out: str) -> str:
        return out.splitlines()[-4]

    def ran(self, out: str) -> list[str]:
        return [line for line in out.splitlines() if line.startswith("run: ")]

    def assertWorkspace(self, root: Path, *repos: str) -> None:
        listed = json.loads((root / "epicycle.json").read_text())["repos"]
        self.assertEqual(sorted(listed), sorted(repos))
        for name in repos:
            self.assertTrue((root / "main" / name / ".git").is_dir(), name)

    def doctor_passes(self, root: Path) -> None:
        result = run(EPC, "doctor", cwd=root, env=self.env, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_epc_setup_apply_in_a_folder_with_no_entry_and_no_url_builds_an_empty_workspace_there(
        self,
    ) -> None:
        folder = self.folder("empty")
        out = self.apply({}, folder)
        self.assertEqual(self.ran(out), ["run: epc init"])
        self.assertWorkspace(folder)

    def test_epc_setup_apply_in_a_folder_with_no_entry_adds_each_of_two_urls_to_the_workspace_built_there(
        self,
    ) -> None:
        folder = self.folder("empty")
        app, lib = str(self.remote()), str(self.remote("lib"))
        answers = {"repos": {"app": {"url": app}, "lib": {"url": lib}}}
        out = self.apply(answers, folder, env=self.cli)
        self.assertEqual(
            self.ran(out), ["run: epc init", f"run: epc repo add {app}", f"run: epc repo add {lib}"]
        )
        self.assertWorkspace(folder, "app", "lib")
        self.assertEqual(
            out.splitlines()[-4:],
            [
                f'Next, exit and run `claude --continue` in {folder}, then say "continue setup"; or open a new session there '
                "and run:",
                *command(answers).splitlines(),
            ],
        )

    def test_epc_setup_apply_in_a_folder_of_files_builds_the_workspace_there_the_files_staying(
        self,
    ) -> None:
        folder = self.folder("proj", **{"README.md": "# proj\n", ".env": "x\n"})
        self.apply({}, folder)
        self.assertWorkspace(folder)
        self.assertEqual((folder / "README.md").read_text(), "# proj\n")
        self.assertTrue((folder / ".env").is_file())

    def test_epc_setup_apply_converts_a_folder_of_checkouts_and_other_files_in_place_the_other_entries_staying(
        self,
    ) -> None:
        folder = self.folder("project", **{"notes.txt": "x\n", ".env": "x\n"})
        (folder / "docs").mkdir()
        self.checkout(folder / "app")
        self.checkout(folder / "lib", "lib")
        out = self.apply({}, folder)
        self.assertEqual(self.ran(out), ["run: epc convert --worktrees"])
        self.assertWorkspace(folder, "app", "lib")
        for entry in ("notes.txt", ".env", "docs"):
            self.assertTrue((folder / entry).exists(), entry)
        self.assertEqual(self.resume(out), f"Next, open a new agent session in {folder} and run:")

    def test_epc_doctor_passes_in_the_workspace_built_around_an_entry_that_stayed(self) -> None:
        files = self.folder("proj", **{"README.md": "# proj\n"})
        self.apply({}, files)
        checkouts = self.folder("project", **{"notes.txt": "x\n"})
        self.checkout(checkouts / "app")
        self.apply({}, checkouts)
        for root in (files, checkouts):
            with self.subTest(root=root.name):
                self.doctor_passes(root)

    def test_epc_setup_apply_moves_an_entry_move_names_to_its_path_once_the_checkouts_are_in_place(
        self,
    ) -> None:
        folder = self.folder("project", **{"notes.txt": "x\n", "todo.txt": "y\n"})
        self.checkout(folder / "app")
        answers = {"move": {"notes.txt": "docs/notes.txt"}}
        out = self.apply(answers, folder)
        self.assertLess(out.index("run: epc convert --worktrees"), out.index("moved "))
        self.assertIn(f"moved {folder / 'notes.txt'} to {folder / 'docs' / 'notes.txt'}\n", out)
        self.assertEqual((folder / "docs" / "notes.txt").read_text(), "x\n")
        self.assertFalse((folder / "notes.txt").exists())
        self.assertTrue((folder / "todo.txt").is_file())

    def test_epc_setup_apply_with_dir_builds_the_workspace_there_and_closes_with_the_fresh_session_line_naming_it_and_the_full_command(
        self,
    ) -> None:
        files = self.folder("proj", **{"README.md": "# proj\n"})
        url = str(self.remote())
        answers = {"dir": "ws", "move": {"README.md": "README.md"}, "repos": {"app": {"url": url}}}
        out = self.apply(answers, files, env=self.cli)
        self.assertEqual(self.ran(out), ["run: epc init ws", f"run: epc repo add {url}"])
        self.assertWorkspace(files / "ws", "app")
        self.assertTrue((files / "ws" / "README.md").is_file())
        self.assertTrue(
            out.endswith(
                f"Next, open a new agent session in {files / 'ws'} and run:\n{command(answers)}\n"
            ),
            out,
        )
        self.assertNotIn("claude --continue", out)
        out = self.apply(answers, files / "ws")
        self.assertEqual(out.splitlines()[0], f"found: {files / 'ws'}, a workspace")
        self.assertEqual(self.ran(out), [])

    def test_epc_setup_apply_rerun_after_building_in_dir_skips_the_building_and_names_the_fresh_session(
        self,
    ) -> None:
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        answers = {"dir": "ws", "repos": {"app": {"url": str(self.remote())}}}
        first = self.apply(answers, folder)
        before = snapshot(folder)
        out = self.apply(answers, folder)
        self.assertEqual(self.ran(out), [])
        self.assertEqual(out.splitlines()[0], f"found: {folder / 'ws'}, a workspace")
        self.assertEqual(out.splitlines()[-4:], first.splitlines()[-4:])
        self.assertEqual(snapshot(folder), before)

    def test_epc_setup_plan_refuses_dir_for_a_lone_clone_and_inside_a_workspace_in_one_line(
        self,
    ) -> None:
        clone = self.checkout(self.outside / "app")
        ws = self.folder("ws")
        run(EPC, "init", cwd=ws, env=self.env)
        for folder, kind in ((clone, "a lone clone"), (ws, "a workspace")):
            with self.subTest(kind=kind):
                self.assertEqual(
                    self.refused("--plan", cwd=folder, answers={"dir": "elsewhere"}),
                    f"epc setup: dir: {folder} is {kind}, which takes no dir; drop dir\n",
                )

    def test_epc_setup_plan_and_apply_in_a_workspace_refuse_moving_its_own_entries_and_branch_folders_in_one_line(
        self,
    ) -> None:
        ws = self.folder("ws")
        run(EPC, "init", cwd=ws, env=self.env)
        self.apply(url_answers(str(self.remote())), ws)
        (ws / "feat-x" / "app" / ".git").mkdir(parents=True)
        (ws / "notes.txt").write_text("x\n")
        before = snapshot(ws)
        for entry in ("main", "feat-x", "AGENTS.md", ".epicycle"):
            for mode in ("--plan", "--apply"):
                with self.subTest(entry=entry, mode=mode):
                    fix = "name one of notes.txt" if mode == "--plan" else "run `epc setup --plan`"
                    self.assertEqual(
                        self.refused(mode, cwd=ws, answers={"move": {entry: "old"}}),
                        f"epc setup: move.{entry}: {ws} holds no entry {entry} that setup moves; {fix}\n",
                    )
        self.assertEqual(snapshot(ws), before)
        out = self.apply({"move": {"notes.txt": "docs/notes.txt", "gone.txt": "docs/gone.txt"}}, ws)
        self.assertTrue((ws / "docs" / "notes.txt").is_file())
        self.assertIn(f"move.gone.txt: {ws} holds no gone.txt; skipped\n", out)

    def test_epc_setup_apply_converts_a_folder_of_checkouts_in_place_and_adds_a_url_beside_them(
        self,
    ) -> None:
        folder = self.folder("project")
        self.checkout(folder / "app")
        url = str(self.remote("lib"))
        out = self.apply({"repos": {"lib": {"url": url}}}, folder)
        self.assertEqual(
            self.ran(out), ["run: epc convert --worktrees", f"run: epc repo add {url}"]
        )
        self.assertWorkspace(folder, "app", "lib")

    def resumed(self, env: Mapping[str, str]) -> tuple[str, Path]:
        app = self.checkout(self.outside / "app")
        return self.resume(self.apply({}, app, env=env)), app

    def test_epc_setup_apply_in_vs_code_closes_with_reloading_the_window_and_session_history(
        self,
    ) -> None:
        line, _ = self.resumed(dict(self.cli, CLAUDE_CODE_ENTRYPOINT="claude-vscode"))
        self.assertIn(
            "reload the window and reopen this conversation from the Claude Code panel's Session history",
            line,
        )

    def test_epc_setup_apply_in_codex_closes_with_codex_resume_last_in_the_workspace(self) -> None:
        line, app = self.resumed(dict(self.env, CODEX_THREAD_ID="t"))
        self.assertIn(
            f'exit and run `codex resume --last` in {app}, then say "continue setup"', line
        )

    def test_epc_setup_prints_the_restart_step_once_and_names_the_workspace_once_in_it(
        self,
    ) -> None:
        folder = self.folder("project")
        self.checkout(folder / "app")
        self.checkout(folder / "lib", "lib")
        out = self.apply({}, folder, env=self.cli)
        line = self.resume(out)
        self.assertEqual(
            line,
            f'Next, exit and run `claude --continue` in {folder}, then say "continue setup"; or open a '
            "new session there and run:",
        )
        self.assertEqual(out.count("claude --continue"), 1, out)
        self.assertEqual(out.count("continue setup"), 1, out)
        self.assertNotIn("restart", out)
        self.assertNotIn("open sessions", out)

    def test_epc_setup_apply_under_an_unknown_agent_closes_with_the_fresh_session_line_alone(
        self,
    ) -> None:
        line, app = self.resumed(self.env)
        self.assertEqual(line, f"Next, open a new agent session in {app} and run:")

    def test_each_resume_line_of_epc_setup_apply_also_prints_the_full_epc_setup_apply_command(
        self,
    ) -> None:
        self.host.repo("alice/app")
        envs = {
            "cli": self.cli,
            "vscode": dict(self.cli, CLAUDE_CODE_ENTRYPOINT="claude-vscode"),
            "desktop": dict(self.cli, CLAUDE_CODE_ENTRYPOINT="claude-desktop"),
            "codex": dict(self.env, CODEX_SESSION_ID="s"),
        }
        answers = {"repos": {"app": {"adopt": {"check": "make test"}}}}
        for name, env in envs.items():
            with self.subTest(front_end=name):
                app = self.checkout(self.outside / name, origin=GITHUB_URL)
                out = self.apply(answers, app, env=env)
                self.assertTrue(self.resume(out).startswith("Next, "), out)
                self.assertIn(
                    ', then say "continue setup"; or open a new session ', self.resume(out)
                )
                self.assertEqual(self.resume(out).count(str(app)), 1, out)
                self.assertTrue(out.endswith(f" and run:\n{command(answers)}\n"), out)

    def test_epc_setup_plan_and_apply_on_a_lone_clone_whose_repo_holds_two_open_adoption_issues_stop_in_that_line_asking_no_question_and_converting_nothing(
        self,
    ) -> None:
        self.host.repo("alice/lib")
        for number in (5, 6):
            self.host.issue("alice/lib", number, "alice", title=setup.ISSUE_TITLE, body="")
        lib = self.checkout(self.outside / "lib", "lib", origin="https://github.com/alice/lib.git")
        before = snapshot(lib)
        for args, answers in (([], None), (["--plan"], {}), (["--apply"], {})):
            with self.subTest(args=args):
                result = self.run_setup(*args, cwd=lib, answers=answers)
                self.assertEqual((result.returncode, result.stderr), (1, SEVERAL), result.stdout)
                self.assertIn(
                    "  lib (https://github.com/alice/lib.git): open adoption issues alice/lib#5 and "
                    "alice/lib#6\n",
                    result.stdout,
                )
                self.assertEqual((self.questions(result.stdout), self.ran(result.stdout)), ([], []))
                self.assertEqual(snapshot(lib), before)
                self.assertEqual(changes(self.host), [])

    def test_epc_setup_in_a_lone_clone_of_a_set_up_repo_whose_adoption_issue_an_unchecked_item_holds_open_names_the_issue_and_asks_its_questions_without_stopping(
        self,
    ) -> None:
        self.host.repo("alice/lib")
        self.host.file("alice/lib", "epicycle.json", "{}")
        self.host.issue(
            "alice/lib",
            5,
            "alice",
            title=setup.ISSUE_TITLE,
            body=f"## Needs attention\n\n- [ ] Propose lib's check.feature\n\n## Tasks\n\n"
            f"- [x] lib#5.1 {setup.TASK_TITLE}: 0123456789ab\n",
        )
        lib = self.checkout(self.outside / "lib", "lib", origin="https://github.com/alice/lib.git")
        out = self.setup(cwd=lib)
        self.assertIn(
            "  lib (https://github.com/alice/lib.git): epicycle workflow set up; adoption issue "
            "https://github.com/alice/lib/issues/5\n",
            out,
        )
        self.assertIn("Questions:", out)

    def test_epc_setup_apply_rerun_outside_the_workspace_dir_built_with_its_repos_adoption_issue_open_resumes_there(
        self,
    ) -> None:
        github = self.dir / "github"
        run(
            "git",
            "clone",
            "-q",
            "--bare",
            self.remote("lib"),
            github / "alice" / "lib.git",
            cwd=self.dir,
        )
        env = dict(
            self.env,
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.{github}/.insteadOf",
            GIT_CONFIG_VALUE_0="https://github.com/",
        )
        self.host.repo("alice/lib")
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        answers = {
            "dir": "ws",
            "repos": {"lib": {"url": "https://github.com/alice/lib.git", "adopt": {}}},
        }
        first = self.apply(answers, folder, env=env)
        self.host.issue("alice/lib", 5, "alice", title=setup.ISSUE_TITLE, body="")
        out = self.apply(answers, folder, env=env)
        self.assertEqual(self.ran(out), [])
        self.assertEqual(out.splitlines()[0], f"found: {folder / 'ws'}, a workspace")
        self.assertEqual(out.splitlines()[-4:], first.splitlines()[-4:])

    def test_epc_setup_plan_and_apply_on_a_lone_clone_whose_repo_holds_one_open_adoption_issue_stop_naming_it_asking_no_question_and_converting_nothing(
        self,
    ) -> None:
        self.host.repo("alice/lib")
        self.host.issue("alice/lib", 5, "alice", title=setup.ISSUE_TITLE, body="")
        lib = self.checkout(self.outside / "lib", "lib", origin="https://github.com/alice/lib.git")
        before = snapshot(lib)
        for args, answers in (([], None), (["--plan"], {}), (["--apply"], {})):
            with self.subTest(args=args):
                result = self.run_setup(*args, cwd=lib, answers=answers)
                self.assertEqual((result.returncode, result.stderr), (1, ELSEWHERE), result.stdout)
                self.assertEqual((self.questions(result.stdout), self.ran(result.stdout)), ([], []))
                self.assertEqual(snapshot(lib), before)
                self.assertEqual(changes(self.host), [])

    def test_epc_setup_apply_converts_a_lone_clone_in_place_moving_its_linked_worktrees_into_the_layout(
        self,
    ) -> None:
        app = self.checkout(self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        self.apply({}, app)
        self.assertWorkspace(app, "app")
        self.assertFalse(beside.exists())
        self.assertEqual(
            git("branch", "--show-current", cwd=app / "feat-beside" / "app"), "feat/beside"
        )

    def test_epc_setup_apply_converts_a_bare_repo_in_place_into_a_primary_checkout(self) -> None:
        bare = self.outside / "core.git"
        run("git", "clone", "-q", "--bare", self.remote("core"), bare, cwd=self.dir)
        out = self.apply({}, bare)
        self.assertWorkspace(bare, "core")
        self.assertEqual(self.resume(out), f"Next, open a new agent session in {bare} and run:")
        primary = bare / "main" / "core"
        self.assertEqual(git("rev-parse", "--is-bare-repository", cwd=primary), "false")
        self.assertTrue((primary / "README.md").is_file())

    def test_epc_setup_apply_without_json_on_stdin_refuses_naming_epc_setup_plan(self) -> None:
        app = self.checkout(self.outside / "app")
        before = snapshot(self.outside)
        for text in (None, "", "  \n"):
            with self.subTest(text=text):
                stderr = self.refused("--apply", cwd=app, answers=text)
                self.assertEqual(stderr, no_answers("apply"))
                self.assertIn("epc setup --plan", stderr)
        self.assertEqual(snapshot(self.outside), before)
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_apply_in_a_checkout_without_origin_changes_nothing(self) -> None:
        app = self.checkout(self.outside / "app")
        git("remote", "remove", "origin", cwd=app)
        unborn = self.folder("unborn", **{"README.md": "# unborn\n"})
        run("git", "init", "-q", unborn, cwd=self.dir)
        before = snapshot(self.outside)
        for folder in (app, unborn):
            with self.subTest(folder=folder.name):
                out = self.apply({}, folder)
                self.assertIn(
                    f"refused: {folder} has no origin; run `git -C {folder} remote add origin <url>` "
                    "(the user's fix)\n",
                    out,
                )
                self.assertEqual(self.ran(out), [])
                self.assertEqual(snapshot(self.outside), before)
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_apply_runs_neither_git_init_nor_gh(self) -> None:
        self.host.repo("alice/app")
        dots = self.folder("dots", **{".env": "x\n"})
        url = str(self.remote())
        app = self.checkout(self.outside / "app", origin=GITHUB_URL)
        for folder, answers in ((dots, url_answers(url)), (app, {"repos": {"app": {"adopt": {}}}})):
            with self.subTest(folder=folder.name):
                out = self.apply(answers, folder)
                self.assertTrue(self.ran(out), out)
                for line in self.ran(out):
                    self.assertFalse(line.startswith(("run: git init", "run: gh ")), line)
        self.assertEqual([path for path, _ in self.host.writes if path == "/stub/gh"], [])

    def test_epc_setup_apply_fed_the_json_plan_printed_runs_the_plan_and_its_rerun_resumes(
        self,
    ) -> None:
        folder = self.folder("project", **{"notes.txt": "x\n"})
        self.checkout(folder / "app")
        answers = closed_with(self.plan({"dir": "ws"}, cwd=folder))
        out = self.apply(answers, folder)
        self.assertEqual(self.ran(out), ["run: epc convert --worktrees app --dir ws"])
        self.assertWorkspace(folder / "ws", "app")
        out = self.apply(answers, folder)
        self.assertEqual(self.ran(out), [])
        self.assertEqual(out.splitlines()[0], f"found: {folder / 'ws'}, a workspace")
        out = self.apply(answers, folder / "ws")
        self.assertEqual(out.splitlines()[0], f"found: {folder / 'ws'}, a workspace")
        self.assertIn(f"\n{READY}\n", out)

    def test_epc_setup_apply_converts_a_folder_of_checkouts_and_other_files_into_dir_and_closes_with_the_fresh_session_line_alone_naming_dir_and_the_full_epc_setup_apply_command(
        self,
    ) -> None:
        folder = self.folder("project", **{"notes.txt": "x\n"})
        self.checkout(folder / "app")
        answers = {"dir": "ws", "repos": {}}
        out = self.apply(answers, folder, env=self.cli)
        self.assertWorkspace(folder / "ws", "app")
        self.assertTrue((folder / "notes.txt").is_file())
        self.assertTrue(
            out.endswith(
                f"Next, open a new agent session in {folder / 'ws'} and run:\n{command(answers)}\n"
            ),
            out,
        )
        self.assertNotIn("claude --continue", out)

    def test_epc_setup_apply_converts_nothing_where_a_refusal_stands_and_prints_each_with_its_fix(
        self,
    ) -> None:
        app = self.checkout(self.outside / "app")
        locked = self.outside / "app-locked"
        git("worktree", "add", "-q", "--lock", "-b", "feat/locked", locked, cwd=app)
        before = snapshot(self.outside)
        out = self.apply({}, app)
        self.assertIn(
            f"refused: the worktree {locked} is locked (added with --lock); run `git -C {app} worktree "
            f"unlock {locked}`; then convert (the agent's fix)\n",
            out,
        )
        self.assertEqual(self.last(out), f"Fix each refusal, then run {AGAIN}")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_setup_apply_rerun_after_the_building_skips_it_and_continues_in_the_workspace(
        self,
    ) -> None:
        clone = self.checkout(self.outside / "app")
        files = self.folder("proj", **{"notes.txt": "x\n"})
        answers = {
            "move": {"notes.txt": "docs/notes.txt"},
            "repos": {"lib": {"url": str(self.remote("lib"))}},
        }
        for folder, given in ((clone, {}), (files, answers)):
            with self.subTest(folder=folder.name):
                self.apply(given, folder)
                before = snapshot(folder)
                out = self.apply(given, folder)
                self.assertEqual(out.splitlines()[0], f"found: {folder}, a workspace")
                self.assertEqual(self.ran(out), [])
                self.assertIn(f"\n{READY}\n", out)
                self.assertNotIn(PLAN_CLOSING, out)
                self.assertEqual(snapshot(folder), before)

    def test_epc_setup_apply_in_a_workspace_adds_each_repos_entry_with_a_url_the_workspace_lacks(
        self,
    ) -> None:
        ws = self.folder("ws")
        run(EPC, "init", cwd=ws, env=self.env)
        app = str(self.remote())
        self.apply(url_answers(app), ws)
        lib, web = str(self.remote("lib")), str(self.remote("web"))
        answers = {"repos": {"app": {"url": app}, "lib": {"url": lib}, "web": {"url": web}}}
        out = self.apply(answers, ws)
        self.assertEqual(self.ran(out), [f"run: epc repo add {lib}", f"run: epc repo add {web}"])
        self.assertWorkspace(ws, "app", "lib", "web")
        self.assertIn(f"found: {ws}, a workspace\n", out)
        self.assertEqual(self.last(out), READY)


class WorkspaceTestCase(KitTest):
    def setUp(self) -> None:
        super().setUp()
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        tools = self.dir / "tools"
        tools.mkdir()
        self.host.cli(tools)
        self.env = dict(self.env, **self.host.env(), PATH=f"{tools}:{self.env['PATH']}")
        self.host.repo("alice/consumer")
        self.host.answers["/repos/alice/consumer"].update(ADMIN_READ)
        self.host.app(installed=True)
        self.env.update(self.host.app_env())
        for folder in ("ws", "cache"):
            test_epicycle.copy_tree(template() / folder, self.dir / folder)
        self.primary = self.dir / "ws" / "main" / "consumer"
        self.harness(self.primary)
        self.ws = self.primary.parent.parent.resolve()
        self.origin("consumer", "https://github.com/alice/consumer.git")

    def config(self) -> Json:
        return json.loads((self.ws / "epicycle.json").read_text())

    def write_config(self, data: Json) -> None:
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")

    def origin(self, name: str, url: str) -> None:
        data = self.config()
        data["repos"][name]["remotes"]["origin"] = url
        self.write_config(data)

    def unmanaged(self, *names: str, url: str | None = None, **repo: Any) -> Path:
        """The last name's checkout; writes the harness once, after the last."""
        for name in names:
            path = self.clone_unmanaged(name, url, **repo)
        self.harness(self.primary)
        return path

    def clone_unmanaged(self, name: str, url: str | None, **repo: Any) -> Path:
        url = url or f"https://github.com/alice/{name}.git"
        if "github.com" in url:
            self.host.repo(f"alice/{name}", **repo)
        source = self.dir / "sources" / name
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        (source / "README.md").write_text(f"# {name}\n")
        commit(source, "chore: start")
        run("git", "clone", "-q", source, self.ws / "main" / name, cwd=self.dir)
        git("remote", "set-url", "origin", url, cwd=self.ws / "main" / name)
        data = self.config()
        data["repos"][name] = {"remotes": {"origin": url}}
        self.write_config(data)
        return self.ws / "main" / name

    def run_setup(
        self,
        *args: str,
        cwd: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        answers: Json | str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return feed(EPC, "setup", *args, cwd=cwd or self.ws, env=env or self.env, answers=answers)

    def setup(
        self,
        *args: str,
        cwd: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        answers: Json | str | None = None,
    ) -> str:
        result = self.run_setup(*args, cwd=cwd, env=env, answers=answers)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def stopped(
        self, *args: str, answers: Json | str | None = None
    ) -> subprocess.CompletedProcess[str]:
        writes = len(self.host.writes)
        result = self.run_setup(*args, answers=answers)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(changes(self.host, writes), [])
        return result

    def plan(self, answers: Json | str | None = None, env: Mapping[str, str] | None = None) -> str:
        return self.setup("--plan", env=env, answers={} if answers is None else answers)

    def questions(self, out: str) -> list[str]:
        return [line.strip() for line in out.splitlines() if line[:3].strip().rstrip(".").isdigit()]

    def adoption(self, name: str, number: int = 5, status: str = "In progress") -> None:
        self.host.issue(
            f"alice/{name}",
            number,
            "alice",
            title=setup.ISSUE_TITLE,
            body=f"## Needs attention\n\n## Tasks\n\n- [ ] {name}#{number}.1 {setup.TASK_TITLE}: {status}\n",
        )

    def feature_pull(self, repo: str, number: int, **fields: Any) -> None:
        primary = self.ws / "main" / repo.partition("/")[2]
        if not git("branch", "--list", setup.FEATURE, cwd=primary):
            git("branch", setup.FEATURE, cwd=primary)
        sha = git("rev-parse", f"refs/heads/{setup.FEATURE}", cwd=primary)
        self.host.pull(repo, number, "alice", head=setup.FEATURE, title="adopt", sha=sha, **fields)

    def task_branch(self, repo: str, task: str, installed: bool = True) -> Path:
        path = self.ws / ".tasks" / "chore-epicycle" / f"{repo}-{task}" / repo
        git(
            "worktree",
            "add",
            "-q",
            "-b",
            f"task/chore/epicycle/{repo}-{task}",
            path,
            cwd=self.ws / "main" / repo,
        )
        if installed:
            (path / "epicycle.json").write_text(json.dumps({"version": "v0.9.0"}) + "\n")
            commit(path, "chore: adopt the epicycle workflow")
        return path

    def logged_out(self) -> dict[str, str]:
        return {key: value for key, value in self.env.items() if key != "GH_TOKEN"}

    def without_gh(self) -> dict[str, str]:
        tools = self.dir / "no-gh"
        if not tools.exists():
            tools.mkdir()
            for name in ("git", "python3"):
                found = shutil.which(name, path=ENV["PATH"])
                assert found is not None
                (tools / name).symlink_to(found)
        env = {key: value for key, value in self.env.items() if key != "GH_TOKEN"}
        return dict(env, PATH=f"{test_epicycle.KIT_BIN}:{tools}")


class WorkspaceTemplateTest(WorkspaceTestCase):
    def test_a_copied_workspaces_harness_names_the_tests_own_lock_folder(self) -> None:
        lock = os.path.realpath(self.dir / "cache" / "lock")
        settings = json.loads((self.ws / ".claude" / "settings.json").read_text())
        self.assertEqual(settings["sandbox"]["filesystem"]["allowWrite"], [lock])
        codex = (self.ws / ".codex" / "config.toml").read_text()
        self.assertIn(f"writable_roots = [{json.dumps(lock)}]", codex)

    def test_no_file_or_link_of_a_copied_workspace_names_the_templates_path(self) -> None:
        names = {str(template()).encode(), os.path.realpath(template()).encode()}
        for item, content in test_epicycle.contents(self.ws, self.dir / "cache"):
            for name in names:
                self.assertNotIn(name, content, item)


class WorkspaceSetupTest(WorkspaceTestCase):
    def test_epc_setup_refuses_reviewed_as_an_unknown_option(self) -> None:
        for mode in ([], ["--plan"], ["--apply"]):
            with self.subTest(mode=mode):
                result = self.run_setup(*mode, "--reviewed", "task")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    result.stderr,
                    "epc: unrecognized arguments: --reviewed task; epc -h prints its usage\n",
                )
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_in_a_task_worktree_examines_the_whole_workspace_and_names_its_folder(
        self,
    ) -> None:
        lib = self.unmanaged("lib")
        task = self.ws / ".tasks" / "feat-docs" / "1" / "lib"
        git("worktree", "add", "-q", "-b", "task/feat/docs/1", task, cwd=lib)
        out = self.setup(cwd=task).splitlines()
        self.assertEqual(out[0], f"found: {self.ws}, a workspace")
        self.assertIn("  lib (https://github.com/alice/lib.git): epicycle workflow not set up", out)

    def test_epc_setup_with_the_agents_app_configured_offers_a_repo_the_user_can_write_as_adoptable(
        self,
    ) -> None:
        self.unmanaged("lib")
        app_reads_no_permissions(self.host, "alice/lib")
        out = self.setup()
        self.assertIn(
            "  lib (https://github.com/alice/lib.git): epicycle workflow not set up\n", out
        )
        self.assertIn(
            "Adopt the epicycle workflow in lib, or leave it unmanaged. Default: adopt ({}). "
            "Key: repos.lib.adopt",
            out,
        )
        self.assertNotIn("no write access", out)
        self.assertEqual(closed_with(self.plan())["repos"]["lib"], {"adopt": {}})

    def test_epc_setup_lists_a_repo_holding_epicycle_json_as_epicycle_workflow_set_up(self) -> None:
        self.assertIn(
            "  consumer (https://github.com/alice/consumer.git): epicycle workflow set up\n",
            self.setup(),
        )

    def test_epc_setup_lists_a_repo_that_can_adopt_as_epicycle_workflow_not_set_up_and_hides_doctors_no_check_line_for_it(
        self,
    ) -> None:
        self.unmanaged("lib")
        doctor = run(EPC, "doctor", cwd=self.ws, env=self.env, check=False)
        self.assertIn("main/lib: lib holds no check", doctor.stdout + doctor.stderr)
        for out in (self.setup(), self.plan()):
            self.assertIn(
                "  lib (https://github.com/alice/lib.git): epicycle workflow not set up\n", out
            )
            self.assertNotIn("lib holds no check", out)

    def test_epc_setup_with_a_repo_holding_two_open_adoption_issues_prints_the_status_and_stops_in_one_line_naming_both_exit_1_asking_no_question(
        self,
    ) -> None:
        self.unmanaged("lib", "web")
        self.adoption("lib")
        self.adoption("lib", 6)
        result = self.stopped()
        self.assertIn(
            "  lib (https://github.com/alice/lib.git): open adoption issues alice/lib#5 and alice/lib#6\n",
            result.stdout,
        )
        self.assertIn(
            "  web (https://github.com/alice/web.git): epicycle workflow not set up\n",
            result.stdout,
        )
        self.assertEqual(self.questions(result.stdout), [])
        self.assertNotIn("Default answers", result.stdout)
        self.assertEqual(result.stderr, SEVERAL)

    def test_epc_setup_lists_a_set_up_repo_whose_adoption_issue_an_unchecked_item_holds_open_with_the_issues_url(
        self,
    ) -> None:
        self.host.issue(
            "alice/consumer",
            3,
            "alice",
            title=setup.ISSUE_TITLE,
            body="## Needs attention\n\n- [ ] Propose consumer's check.feature\n\n## Tasks\n\n"
            f"- [x] consumer#3.1 {setup.TASK_TITLE}: 0123456789ab\n",
        )
        out = self.setup()
        self.assertIn(
            "  consumer (https://github.com/alice/consumer.git): epicycle workflow set up; adoption issue "
            "https://github.com/alice/consumer/issues/3\n",
            out,
        )

    def test_epc_setup_names_each_of_three_open_adoption_issues_of_a_repo(self) -> None:
        self.unmanaged("lib")
        for number in (5, 6, 7):
            self.adoption("lib", number)
        result = self.stopped()
        self.assertIn(
            "  lib (https://github.com/alice/lib.git): open adoption issues alice/lib#5, alice/lib#6 and "
            "alice/lib#7\n",
            result.stdout,
        )
        self.assertTrue(
            result.stderr.startswith(
                "epc setup: alice/lib#5, alice/lib#6 and alice/lib#7 are each "
            )
        )

    def test_epc_setup_names_every_repo_holding_several_open_adoption_issues_in_its_stop(
        self,
    ) -> None:
        self.unmanaged("lib", "web")
        for name, number in (("lib", 5), ("lib", 6), ("web", 3), ("web", 4)):
            self.adoption(name, number)
        result = self.stopped()
        self.assertTrue(
            result.stderr.startswith(
                "epc setup: alice/lib#5, alice/lib#6, alice/web#3 and alice/web#4 are "
                "each titled for chore/epicycle; "
            ),
            result.stderr,
        )

    def test_epc_setup_plan_with_a_workspace_repo_and_a_url_repo_each_holding_two_open_adoption_issues_names_all_four_in_one_stop(
        self,
    ) -> None:
        self.unmanaged("lib")
        self.host.repo("alice/web")
        for name, number in (("lib", 5), ("lib", 6), ("web", 3), ("web", 4)):
            self.adoption(name, number)
        result = self.stopped(
            "--plan", answers=url_answers("https://github.com/alice/web.git", {}, "web")
        )
        self.assertEqual(
            result.stderr,
            "epc setup: alice/lib#5, alice/lib#6, alice/web#3 and alice/web#4 are each "
            "titled for chore/epicycle; ask the user which adoption stays, close the "
            "others, then run `epc setup` again\n",
        )
        self.assertNotIn("the plan:", result.stdout)

    def test_epc_setup_stops_at_a_set_up_repo_holding_two_open_adoption_issues(self) -> None:
        for number in (3, 4):
            self.adoption("consumer", number, status="0123456789ab")
        result = self.stopped()
        self.assertIn(
            "  consumer (https://github.com/alice/consumer.git): epicycle workflow set up; open adoption "
            "issues alice/consumer#3 and alice/consumer#4\n",
            result.stdout,
        )
        self.assertEqual(
            result.stderr, SEVERAL.replace("lib#5", "consumer#3").replace("lib#6", "consumer#4")
        )

    def test_epc_setup_lists_a_repo_with_its_open_adoption_issues_url(self) -> None:
        self.unmanaged("lib", "web")
        self.adoption("lib")
        self.adoption("web", 6)
        self.task_branch("lib", "5.1")
        self.feature_pull("alice/web", 7, draft=True)
        out = self.setup()
        self.assertIn(
            "  lib (https://github.com/alice/lib.git): task branch task/chore/epicycle/lib-5.1; adoption issue "
            "https://github.com/alice/lib/issues/5\n",
            out,
        )
        self.assertIn(
            "  web (https://github.com/alice/web.git): PR https://github.com/alice/web/pull/7 open; adoption "
            "issue https://github.com/alice/web/issues/6\n",
            out,
        )

    def test_epc_setup_with_each_adoption_task_committed_asks_no_question_and_names_the_deliver_skills_step(
        self,
    ) -> None:
        self.unmanaged("lib", "web")
        self.adoption("lib")
        self.adoption("web")
        self.task_branch("lib", "5.1")
        self.task_branch("web", "5.1")
        out = self.setup()
        self.assertNotIn("Questions:", out)
        self.assertEqual(self.questions(out), [])
        self.assertIn(
            "  lib (https://github.com/alice/lib.git): task branch task/chore/epicycle/lib-5.1; adoption issue "
            "https://github.com/alice/lib/issues/5\n",
            out,
        )
        self.assertEqual(out.splitlines()[-1], f"Next, {setup.REVIEW_DELIVER}")
        self.assertIn("run the deliver skill on chore/epicycle", setup.REVIEW_DELIVER)

    def test_epc_setup_at_a_task_branch_without_the_installs_commit_names_the_step_left_and_no_review(
        self,
    ) -> None:
        self.unmanaged("lib")
        self.adoption("lib")
        self.task_branch("lib", "5.1", installed=False)
        out = self.setup()
        self.assertIn(
            "  lib (https://github.com/alice/lib.git): task branch task/chore/epicycle/lib-5.1, epc install "
            "pending; adoption issue https://github.com/alice/lib/issues/5\n",
            out,
        )
        self.assertNotIn("pending:", out)
        self.assertIn("  lib: epc install; committed; no check: ", self.plan())

    def test_epc_setup_plan_in_a_workspace_refuses_a_url_differing_from_the_repos_origin(
        self,
    ) -> None:
        self.unmanaged("lib")
        answers = {"repos": {"lib": {"url": "https://github.com/alice/other.git", "adopt": {}}}}
        self.assertEqual(
            self.run_setup("--plan", answers=answers).stderr,
            "epc setup: repos.lib.url: lib's origin here is https://github.com/alice/lib.git; drop the "
            "url\n",
        )
        for url in (
            "https://github.com/alice/lib.git",
            "git@github.com:alice/lib.git",
            "https://github.com/Alice/lib",
        ):
            with self.subTest(url=url):
                answers["repos"]["lib"]["url"] = url
                self.assertIn("  adopt lib on chore/epicycle", self.plan(answers))
        data = self.config()
        data["repos"]["lib"]["remotes"] = {}
        self.write_config(data)
        self.assertEqual(
            self.run_setup("--plan", answers=answers).stderr,
            "epc setup: repos.lib.url: lib here has no origin; drop the url\n",
        )

    def test_epc_setup_in_a_workspace_without_repos_asks_for_the_url(self) -> None:
        ws = self.dir.resolve() / "bare-ws"
        ws.mkdir()
        (ws / "epicycle.json").write_text(json.dumps({"repos": {}}) + "\n")
        out = self.setup(cwd=ws)
        self.assertIn(f"found: {ws}, a workspace\n", out)
        questions = self.questions(out)
        self.assertEqual(
            questions[0],
            "1. The URL of each repo to clone into the workspace, by its name. "
            "Default: none. Key: repos.<name>.url",
        )
        self.assertNotIn("adopt.check", out)
        self.host.repo("alice/app")
        out = self.setup("--plan", cwd=ws, answers=url_answers("https://github.com/alice/app.git"))
        self.assertIn("  epc repo add https://github.com/alice/app.git\n", out)

    def test_epc_setup_without_gh_on_path_names_installing_gh_and_reads_nothing_else(self) -> None:
        self.unmanaged("lib")
        install = "gh: not found; install gh from https://cli.github.com, then run `gh auth login`"
        for mode, answers, rerun in (
            ([], None, "`epc setup`"),
            (["--plan"], {}, "`epc setup --plan` with the same answers"),
        ):
            with self.subTest(mode=mode):
                self.host.requests.clear()
                out = self.setup(*mode, env=self.without_gh(), answers=answers)
                self.assertEqual(out, f"{install}\nThen run {rerun}.\n")
                self.assertEqual(self.host.requests, [])

    def test_epc_setup_in_an_agent_session_names_gh_not_found_where_gh_is_missing(self) -> None:
        self.unmanaged("lib")
        shims = self.ws / ".claude" / "shims"
        self.assertTrue(os.access(shims / "gh", os.X_OK))
        env = self.without_gh()
        env.update(PATH=f"{shims}:{env['PATH']}", EPICYCLE_AGENT="1")
        self.assertEqual(
            self.setup(env=env).splitlines()[0],
            "gh: not found; install gh from https://cli.github.com, then run `gh auth login`",
        )

    def test_epc_setup_with_gh_logged_out_names_gh_auth_login_and_stops_before_the_plan(
        self,
    ) -> None:
        self.unmanaged("lib")
        for mode, answers, rerun in (
            ([], None, "`epc setup`"),
            (["--plan"], {}, "`epc setup --plan` with the same answers"),
        ):
            with self.subTest(mode=mode):
                out = self.setup(*mode, env=self.logged_out(), answers=answers)
                self.assertEqual(out, f"gh: logged out; run `gh auth login`\nThen run {rerun}.\n")

    def test_epc_setup_with_a_token_github_rejects_names_gh_auth_login_and_stops_before_the_plan(
        self,
    ) -> None:
        self.unmanaged("lib")
        self.host.deny("/user", 401, "Bad credentials")
        self.assertEqual(
            self.setup(), "gh: logged out; run `gh auth login`\nThen run `epc setup`.\n"
        )

    def test_epc_setup_apply_with_a_missing_prerequisite_refuses_in_one_line_changing_nothing(
        self,
    ) -> None:
        self.unmanaged("lib")
        before = snapshot(self.ws)
        for env, line in (
            (
                self.without_gh(),
                "gh: not found; install gh from https://cli.github.com, then run `gh auth login`",
            ),
            (self.logged_out(), "gh: logged out; run `gh auth login`"),
        ):
            for mode, answers in ((["--apply"], adopting("lib")), (["--end", "lib"], None)):
                with self.subTest(line=line, mode=mode):
                    result = self.run_setup(*mode, env=env, answers=answers)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(result.stderr, f"epc setup: {line}\n")
                    self.assertEqual(snapshot(self.ws), before)
        self.assertEqual([path for path, _ in changes(self.host) if path != "/stub/gh"], [])

    def test_setup_lists_a_python_below_its_floor_and_gh_missing_each_on_its_line(self) -> None:
        host = cast("setup.Host", types.SimpleNamespace(gh=False, session=None))
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(
                setup.prerequisite_lines(host, self.ws, (3, 8)),
                [
                    "python3: 3.8, below 3.9; install Python 3.9 or later",
                    "gh: not found; install gh from https://cli.github.com, then run `gh auth login`",
                ],
            )
            session = types.SimpleNamespace(token_user={})
            self.assertEqual(
                setup.prerequisite_lines(
                    cast("setup.Host", types.SimpleNamespace(gh=True, session=session)),
                    self.ws,
                    (3, 9),
                ),
                [],
            )

    def test_epc_setup_asks_per_adoptable_repo_whether_to_adopt_it_defaulting_to_adopt(
        self,
    ) -> None:
        self.unmanaged("lib", "web")
        self.unmanaged("fork", fork=True)
        asked = [line for line in self.questions(self.setup()) if line.endswith(".adopt")]
        self.assertEqual(
            asked,
            [
                "1. Adopt the epicycle workflow in lib, or leave it unmanaged. Default: adopt ({}). "
                "Key: repos.lib.adopt",
                "4. Adopt the epicycle workflow in web, or leave it unmanaged. Default: adopt ({}). "
                "Key: repos.web.adopt",
            ],
        )
        self.assertEqual(
            closed_with(self.plan()),
            {
                "repos": {
                    "consumer": {"adopt": False},
                    "lib": {"adopt": {}},
                    "web": {"adopt": {}},
                    "fork": {"adopt": False},
                }
            },
        )

    def test_epc_setup_asks_each_adopted_repos_check_and_checkout_setup_defaulting_to_none(
        self,
    ) -> None:
        self.unmanaged("lib", "web")
        keys = [
            line.rpartition(". Key: ")[0].rpartition("Default: ")[2]
            + " "
            + line.rpartition("Key: ")[2]
            for line in self.questions(self.setup())
        ]
        self.assertEqual(
            keys,
            [
                "adopt ({}) repos.lib.adopt",
                "none repos.lib.adopt.check.feature",
                "none repos.lib.adopt.checkout.setup",
                "adopt ({}) repos.web.adopt",
                "none repos.web.adopt.check.feature",
                "none repos.web.adopt.checkout.setup",
            ],
        )
        answers = {
            "repos": {
                "lib": {"adopt": {"check": "make test", "checkout": {"setup": "make deps"}}},
                "web": {"adopt": False},
            }
        }
        out = self.plan(answers)
        self.assertIn(
            "lib: task worktree, epc install, checkout setup `make deps`, check `make test`; committed\n",
            out,
        )
        self.assertEqual(
            closed_with(out), {"repos": {"consumer": {"adopt": False}, **answers["repos"]}}
        )

    def test_epc_setup_lists_a_fork_a_repo_without_write_access_a_repo_off_github_and_a_repo_github_does_not_find_as_unmanaged_with_its_reason(
        self,
    ) -> None:
        self.unmanaged("fork", fork=True)
        self.unmanaged("theirs", push=False)
        self.unmanaged("off", url="https://example.invalid/off.git")
        self.unmanaged("gone", url="https://github.com/bob/gone.git")
        reasons = {
            "fork": "unmanaged: a fork",
            "theirs": "unmanaged: no write access",
            "off": "unmanaged: origin off GitHub",
            "gone": "unmanaged: not found on GitHub",
        }
        refusals = {
            "fork": "fork is a fork",
            "theirs": "the gh login holds no write access to theirs",
            "off": "off's origin is off GitHub",
            "gone": "gone is not found on GitHub",
        }
        out = self.setup()
        self.assertNotIn("Key: repos.", out)
        plan = self.plan()
        self.assertIn("  adopt no repo\n", plan)
        for name, reason in reasons.items():
            with self.subTest(name=name):
                self.assertRegex(out, rf"\n  {name} \(\S+\): {reason}\n")
                self.assertIn(f"  {name}: {reason.removeprefix('unmanaged: ')}; skipped\n", plan)
                result = self.run_setup("--plan", answers={"repos": {name: {"adopt": {}}}})
                self.assertEqual(
                    result.stderr,
                    f"epc setup: repos.{name}.adopt: {refusals[name]}; set repos.{name}.adopt false\n",
                )

    def test_epc_setup_names_a_skipped_repo_in_one_line_with_its_reason(self) -> None:
        self.unmanaged("lib", url="https://github.com/bob/lib.git")
        self.assertIn("\n  lib: not found on GitHub; skipped\n", self.plan())

    def test_epc_setup_plan_holds_epc_update_at_the_root_where_the_workspaces_pin_predates_setups_release(
        self,
    ) -> None:
        releases = launcher.Releases(
            self.env["EPICYCLE_REMOTE"], self.env["EPICYCLE_ARCHIVE"], self.dir / "cache"
        )
        newer = launcher.cached_release("v0.10.0", releases)
        pinned = self.ws / ".epicycle" / "v0.9.0"
        for tree, update in ((newer, True), (pinned, False), (ROOT, False)):
            with self.subTest(tree=tree):
                result = feed(
                    tree / "bin" / "epc", "setup", "--plan", cwd=self.ws, env=self.env, answers={}
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    "  epc update: pin v0.10.0, from v0.9.0\n" in result.stdout,
                    update,
                    result.stdout,
                )

    def test_epc_setup_plan_names_the_issue_the_adoption_opens_each_repos_steps_and_the_doctor_fixes_apply_runs(
        self,
    ) -> None:
        self.unmanaged("lib")
        (self.ws / ".epicycle" / "v0.8.0").mkdir()
        (self.ws / "AGENTS.md").write_text("# Workspace\n")
        out = self.plan()
        self.assertIn("  epc sync (doctor's fix)\n", out)
        self.assertIn("  epc install (doctor's fix)\n", out)
        self.assertIn(
            "  open lib's adoption issue in alice/lib\n  adopt lib on chore/epicycle\n", out
        )
        self.assertIn(
            "  lib: task worktree, epc install; committed; no check: the agent proposes one on its PR\n",
            out,
        )

    def test_epc_setup_plan_names_each_repos_remaining_adoption_steps_where_one_repos_pr_merged_and_anothers_is_open(
        self,
    ) -> None:
        self.unmanaged("lib", "web")
        self.adoption("lib")
        self.adoption("web")
        self.feature_pull("alice/lib", 6, merged=True)
        self.host.file("alice/lib", "epicycle.json", "{}")
        self.feature_pull("alice/web", 7, draft=True)
        out = self.plan()
        self.assertIn("  lib: merged; epc sync\n", out)
        self.assertIn(
            "  web: PR https://github.com/alice/web/pull/7 open; next: the deliver skill\n", out
        )
        self.assertEqual(
            closed_with(out),
            {"repos": {"consumer": {"adopt": False}, "lib": {"adopt": {}}, "web": {"adopt": {}}}},
        )
        answers = {"repos": {"lib": {"adopt": {"check": "make test"}}, "web": {"adopt": {}}}}
        again = self.plan(answers)
        self.assertEqual(again.splitlines()[:-3], out.splitlines()[:-3])
        self.assertEqual(out.splitlines()[-4], PLAN_CLOSING)
        self.assertNotIn("\nNext, ", out)
        self.assertEqual(
            closed_with(again), {"repos": {"consumer": {"adopt": False}, **answers["repos"]}}
        )

    def test_epc_setup_plan_takes_a_merged_or_adopted_repo_adopted_with_no_step_left_once_the_issue_closed(
        self,
    ) -> None:
        self.unmanaged("lib")
        self.adoption("lib")
        self.feature_pull("alice/lib", 6, merged=True)
        self.host.file("alice/lib", "epicycle.json", "{}")
        self.host.edit("alice/lib", 5, state="closed")
        answers = {"repos": {"lib": {"adopt": {"check": "make test"}}, "consumer": {"adopt": {}}}}
        out = self.plan(answers)
        self.assertIn("  lib: merged; epc sync\n", out)
        self.assertIn("  consumer: epicycle workflow set up; no step\n", out)
        self.assertNotIn("adoption issue in", out)
        self.assertEqual(closed_with(out), answers)

    def test_epc_setup_names_a_pr_closed_unmerged_and_gh_pr_reopen_with_its_url_as_the_users_item(
        self,
    ) -> None:
        self.unmanaged("lib")
        self.adoption("lib")
        self.feature_pull("alice/lib", 6, state="closed")
        url = "https://github.com/alice/lib/pull/6"
        self.assertIn(
            f"  lib (https://github.com/alice/lib.git): PR {url} closed unmerged; adoption issue "
            "https://github.com/alice/lib/issues/5\n",
            self.setup(),
        )
        self.assertIn(
            f"  lib: PR {url} closed unmerged; the user runs `gh pr reopen {url}`, or "
            "`epc setup --end lib`\n",
            self.plan(),
        )

    def test_epc_setup_in_a_workspace_with_no_step_and_no_question_prints_nothing_to_do(
        self,
    ) -> None:
        out = self.setup()
        self.assertNotIn("Questions:", out)
        self.assertNotIn("Default answers:", out)
        self.assertEqual(out.splitlines()[-1], READY)
        self.assertEqual(self.setup("--apply", answers={}).splitlines()[-1], READY)
        self.unmanaged("lib")
        out = self.setup()
        self.assertIn("Key: repos.lib.adopt", out)
        self.assertNotIn(READY, out)

    def test_epc_setup_relays_a_doctor_run_that_fails_as_one_problem_with_its_last_line(
        self,
    ) -> None:
        folder = self.ws / ".epicycle" / "v0.9.0"
        (folder / "lib" / "epicycle" / "added.py").write_text("")  # another kit: doctor is spawned
        (folder / "blocks" / "workspace.md").unlink()
        out = self.setup()
        self.assertRegex(
            out, r"\n  epc doctor: epc doctor exited 1: FileNotFoundError: .*workspace\.md'\n"
        )
        self.assertNotIn("Traceback", out)
        self.assertNotIn(READY, out)

    def test_epc_setup_relays_an_in_process_doctor_that_fails_as_one_problem_with_its_last_line(
        self,
    ) -> None:
        (self.ws / ".epicycle" / "v0.9.0" / "blocks" / "workspace.md").write_bytes(b"\xff")
        out = self.setup()
        self.assertRegex(out, r"\n  epc doctor: epc doctor exited 1: UnicodeDecodeError: .*\n")
        self.assertNotIn("Traceback", out)
        self.assertNotIn(READY, out)

    def test_epc_setup_drops_a_doctor_runs_stray_stderr_line_where_it_exits_zero(self) -> None:
        doctor = self.ws / ".epicycle" / "v0.9.0" / "bin" / "epc"
        doctor.write_text("#!/bin/sh\necho 'a stray warning' >&2\necho 'epc doctor: v0.9.0 ok'\n")
        out = self.setup()
        self.assertIn("  epc doctor: passes\n", out)
        self.assertNotIn("stray", out)
        self.assertNotIn("exited", out)

    def test_epc_setup_plan_names_epc_sync_and_epc_install_as_steps_where_doctor_names_them_and_each_other_doctor_line_as_the_agents_item(
        self,
    ) -> None:
        (self.ws / ".epicycle" / "v0.8.0").mkdir()
        (self.ws / "AGENTS.md").write_text("# Workspace\n")
        data = json.loads((self.primary / "epicycle.json").read_text())
        del data["check"]
        (self.primary / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        line = "main/consumer: consumer holds no check; declare check.feature in its epicycle.json"
        plan = self.plan()
        self.assertIn("  epc sync (doctor's fix)\n", plan)
        self.assertIn("  epc install (doctor's fix)\n", plan)
        self.assertIn(f"  the agent's item from epc doctor: {line}\n", plan)
        self.assertNotIn("the agent's item from epc doctor: the harness", plan)
        out = self.setup()
        self.assertIn(f"  epc doctor: {line}\n", out)
        self.assertNotIn(READY, out)

    def test_epc_setup_names_apply_the_repos_repository_settings_epc_doctor_fix_as_the_users_item_for_a_repo_whose_settings_differ_and_no_settings_step_among_the_agents_items(
        self,
    ) -> None:
        self.host.settings("alice/consumer", reported=["test"], allow_squash_merge=True)
        item = "apply consumer's repository settings: run `epc doctor --fix`"
        out = self.setup()
        self.assertIn("  epc doctor: main/consumer: ", out)
        self.assertNotIn(READY, out)
        plan = self.plan()
        self.assertIn(f"  the user's item: {item}\n", plan)
        self.assertNotIn("the agent's item", plan)
        out = self.setup("--apply", answers={})
        self.assertIn(f"  the user: {item}\n", out)
        self.assertNotIn("  the agent: ", out)

    def test_epc_setup_s_next_step_the_settings_step_alone_left_waits_for_the_users_items(
        self,
    ) -> None:
        self.host.settings("alice/consumer", reported=["test"], allow_squash_merge=True)
        out = self.setup()
        self.assertIn(
            "  the user: apply consumer's repository settings: run `epc doctor --fix`\n", out
        )
        self.assertNotIn("  the agent: ", out)
        self.assertNotIn("Questions:", out)
        self.assertNotIn("epc doctor: passes", out)
        self.assertEqual(
            out.splitlines()[-1],
            "Next, once the user acts on their items, run `epc setup --plan` with the default answers as "
            "JSON on stdin",
        )
        out = self.setup("--apply", answers={})
        self.assertEqual(
            out.splitlines()[-1], f"Next, once the user acts on their items, run {AGAIN}"
        )

    def test_epc_setup_names_an_admins_epc_doctor_fix_as_the_users_item_for_a_repo_whose_settings_are_unread_without_admin_access(
        self,
    ) -> None:
        for setting in ADMIN_READ:
            del self.host.answers["/repos/alice/consumer"][setting]
        item = "consumer's settings unread without admin access: an admin runs `epc doctor --fix`"
        out = self.setup()
        self.assertIn(
            "  epc doctor: main/consumer: alice/consumer's settings unread: merge commits", out
        )
        self.assertNotIn(READY, out)
        self.assertIn(f"  the user's item: {item}\n", self.plan())
        out = self.setup("--apply", answers={})
        self.assertIn(f"  the user: {item}\n", out)
        self.assertNotIn("  the agent: ", out)
        self.assertEqual(
            out.splitlines()[-1], f"Next, once the user acts on their items, run {AGAIN}"
        )

    def test_epc_setup_names_an_actions_secret_a_workflow_on_another_branch_reads_as_the_users_item(
        self,
    ) -> None:
        self.host.secret("alice/consumer", "TOKEN")
        item = (
            "main/consumer: alice/consumer's Actions secret TOKEN is readable by a workflow on any branch; move the "
            "secret to an environment deploying from main alone"
        )
        self.assertIn(f"  the user's item: {item}\n", self.plan())
        out = self.setup("--apply", answers={})
        self.assertIn(f"  the user: {item}\n", out)
        self.assertNotIn("  the agent: ", out)
        self.assertEqual(
            out.splitlines()[-1], f"Next, once the user acts on their items, run {AGAIN}"
        )

    def test_epc_setup_apply_runs_no_epc_doctor_fix(self) -> None:
        self.host.settings("alice/consumer", reported=["test"], allow_squash_merge=True)
        result = self.run_setup("--apply", answers={})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("run: epc doctor --fix", result.stdout)
        self.assertNotIn("epc doctor: applied", result.stdout)
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_plan_refuses_a_settings_key_as_unknown(self) -> None:
        for answers, line in (
            ({"settings": True}, "unknown key settings; the answers hold dir, move and repos"),
            (
                {"repos": {"consumer": {"settings": True}}},
                "unknown key repos.consumer.settings; a repo's answers hold url, adopt, skip_setup",
            ),
        ):
            with self.subTest(answers=answers):
                result = self.run_setup("--plan", answers=answers)
                self.assertEqual(result.returncode, 1)
                self.assertIn(line, result.stderr)
                self.assertEqual(len(result.stderr.strip().splitlines()), 1)

    def test_epc_setup_offers_a_declined_adoption_again_on_its_next_run(self) -> None:
        self.unmanaged("lib")
        asked = "1. Adopt the epicycle workflow in lib, or leave it unmanaged. Default: adopt ({}). Key: repos.lib.adopt"
        self.assertIn(asked, self.questions(self.setup()))
        self.assertIn("  adopt no repo\n", self.plan({"repos": {"lib": {"adopt": False}}}))
        self.assertIn(asked, self.questions(self.setup()))

    def test_epc_setup_and_epc_setup_plan_in_a_workspace_leave_every_file_and_ref_unchanged(
        self,
    ) -> None:
        self.unmanaged("lib")
        self.adoption("lib")
        before = snapshot(self.ws)
        for mode, answers in (([], None), (["--plan"], {})):
            with self.subTest(mode=mode):
                self.setup(*mode, answers=answers)
                self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_with_a_repos_pr_open_or_closed_unmerged_asks_no_question_and_closes_with_the_next_step(
        self,
    ) -> None:
        self.unmanaged("lib")
        self.adoption("lib")
        for fields, last in (
            ({"draft": True}, f"Next, {setup.DELIVER}"),
            ({}, f"Next, {setup.DELIVER}"),
            (
                {"state": "closed"},
                "Next, once the user reopens lib's PR or asks to end lib's adoption, "
                "run `epc setup --plan` with the default answers as JSON on stdin",
            ),
        ):
            with self.subTest(fields=fields):
                self.feature_pull("alice/lib", 6, **fields)
                out = self.setup()
                self.assertNotIn("Questions:", out)
                self.assertEqual(self.questions(out), [])
                self.assertEqual(out.splitlines()[-1], last)

    def test_epc_setup_asks_to_adopt_a_repo_without_an_adoption_issue_defaulting_to_adopt_beside_a_repo_whose_adoption_is_under_way(
        self,
    ) -> None:
        self.unmanaged("lib", "web")
        self.adoption("lib")
        self.feature_pull("alice/lib", 6, draft=True)
        out = self.setup()
        self.assertEqual(
            self.questions(out),
            [
                "1. Adopt the epicycle workflow in web, or leave it unmanaged. Default: adopt ({}). Key: repos.web.adopt",
                "2. web's check: a command run from its root at each task's finish; propose one from its CI, scripts and docs. "
                "Default: none. Key: repos.web.adopt.check.feature",
                "3. web's checkout setup: a command run in each new checkout; propose one from its docs. Default: none. "
                "Key: repos.web.adopt.checkout.setup",
            ],
        )
        self.assertEqual(out.splitlines()[-1], CLOSING)
        self.assertEqual(
            out.splitlines()[-2],
            'Default answers: {"repos": {"consumer": {"adopt": false}, "lib": '
            '{"adopt": {}}, "web": {"adopt": {}}}}',
        )
        lines = self.plan({"repos": {"lib": {"adopt": {}}, "web": {"adopt": {}}}}).splitlines()
        self.assertIn("  open web's adoption issue in alice/web", lines)
        self.assertEqual(lines[-4], PLAN_CLOSING)
        self.adoption("web", 6)
        self.feature_pull("alice/web", 7, draft=True)
        out = self.setup()
        self.assertEqual(self.questions(out), [])
        self.assertEqual(out.splitlines()[-1], f"Next, {setup.DELIVER}")

    def test_epc_setup_apply_in_a_workspace_holding_an_unmanaged_repo_without_its_conventions_note_prints_nothing_to_do(
        self,
    ) -> None:
        self.unmanaged("lib")
        self.assertFalse((self.ws / ".notes" / "unmanaged" / "lib.md").exists())
        self.assertIn(
            "lacks its conventions note",
            run(EPC, "doctor", cwd=self.ws, env=self.env, check=False).stdout,
        )
        out = self.setup("--apply", answers={"repos": {"lib": {"adopt": False}}})
        self.assertIn(f"\n{READY}\n", out)
        self.assertNotIn("conventions note", out)
        self.assertNotIn("Next,", out)

    def test_epc_setup_apply_adopting_no_repo_in_a_workspace_with_nothing_left_prints_nothing_to_do_and_in_a_workspace_with_doctors_items_closes_with_the_next_steps_command(
        self,
    ) -> None:
        self.unmanaged("lib")
        answers = {"repos": {"lib": {"adopt": False}}}
        out = self.setup("--apply", answers=answers)
        self.assertIn(f"\n{READY}\n", out)
        self.assertNotIn(PLAN_CLOSING, out)
        self.assertNotIn("Next,", out)
        data = json.loads((self.primary / "epicycle.json").read_text())
        del data["check"]
        (self.primary / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        out = self.setup("--apply", answers=answers)
        self.assertIn(
            "  the agent: from epc doctor: main/consumer: consumer holds no check; declare check.feature in "
            "its epicycle.json\n",
            out,
        )
        self.assertEqual(out.splitlines()[-1], f"Next, act on the agent's items, then run {AGAIN}")
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_plan_refuses_adopt_false_for_a_repo_with_an_open_adoption_issue_naming_end(
        self,
    ) -> None:
        self.unmanaged("lib", "web")
        self.adoption("lib")
        self.adoption("web")
        before = snapshot(self.ws)
        refusal = (
            "epc setup: repos.web.adopt is false, yet web's adoption is open: "
            "https://github.com/alice/web/issues/5; "
        )
        answers = {"repos": {"lib": {"adopt": {}}, "web": {"adopt": False}}}
        for mode, fix in (
            ("--plan", "adopt the repo, or on the user's word run `epc setup --end web`"),
            ("--apply", "run `epc setup --plan`"),
        ):
            with self.subTest(mode=mode):
                result = self.run_setup(mode, answers=answers)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, f"{refusal}{fix}\n")
        self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_plan_in_a_workspace_with_an_open_adoption_defaults_to_its_repo_and_names_the_check_committed_on_a_task_branch(
        self,
    ) -> None:
        self.unmanaged("lib")
        self.adoption("lib")
        path = self.task_branch("lib", "5.1")
        committed = {"check": "make test", "checkout": {"setup": "make deps"}}
        (path / "epicycle.json").write_text(json.dumps({"version": "v0.9.0", **committed}) + "\n")
        commit(path, "chore: set the repo's check")
        same = {"check": {"feature": "make test"}, "checkout": {"setup": "make deps"}}
        for answers in (
            {},
            {"repos": {"lib": {"adopt": committed}}},
            {"repos": {"lib": {"adopt": same}}},
        ):
            with self.subTest(answers=answers):
                out = self.plan(answers)
                self.assertIn(
                    "  lib: checkout setup `make deps`, check `make test`; committed\n", out
                )
                self.assertEqual(out.splitlines()[-1], f"Next, {setup.REVIEW_DELIVER}")

    def test_epc_setup_plan_names_a_check_commit_held_alone(self) -> None:
        self.unmanaged("lib", "web")
        self.adoption("lib")
        self.adoption("web")
        path = self.task_branch("lib", "5.1")
        (path / "epicycle.json").write_text(
            json.dumps({"version": "v0.9.0", "check": {"commit": "make lint"}}) + "\n"
        )
        commit(path, "chore: set the repo's check")
        answered = {"repos": {"web": {"adopt": {"check": {"commit": "make fmt"}}}}}
        out = self.plan(answered)
        self.assertIn("  lib: check `make lint`; committed\n", out)
        self.assertRegex(out, r"(?m)^  web: .*check `make fmt`; committed$")
        answers = {"repos": {"lib": {"adopt": {"check": "other"}}}}
        self.assertIn(
            "committed check make lint in epicycle.json",
            self.run_setup("--plan", answers=answers).stderr,
        )

    def test_epc_setup_plan_refuses_in_one_line_naming_the_committed_check_adopt_keys_the_task_branchs_commit_overrides(
        self,
    ) -> None:
        web = self.unmanaged("lib", "web")
        self.adoption("lib")
        self.adoption("web")
        git("branch", "chore/epicycle", cwd=web)
        path = self.task_branch("lib", "5.1")
        (path / "epicycle.json").write_text(
            json.dumps({"version": "v0.9.0", "check": "make test"}) + "\n"
        )
        commit(path, "chore: set the repo's check")
        path = self.task_branch("web", "5.1")
        (path / "epicycle.json").write_text(
            json.dumps({"version": "v0.9.0", "checkout": {"setup": "make deps"}}) + "\n"
        )
        commit(path, "chore: set the repo's checkout setup")
        cases = (
            ("lib", {"checkout": {"setup": "other"}}, "check make test"),
            ("lib", {"check": "other"}, "check make test"),
            ("lib", {"check": {"feature": "make test", "pr": "make all"}}, "check make test"),
            ("lib", {"checkout": {"teardown": "make clean"}}, "check make test"),
            ("web", {"check": "make test"}, "checkout setup make deps; no check"),
        )
        for name, adopt, held in cases:
            with self.subTest(name=name, adopt=adopt):
                answers = {
                    "repos": {"lib": {"adopt": {}}, "web": {"adopt": {}}, name: {"adopt": adopt}}
                }
                self.assertEqual(
                    self.run_setup("--plan", answers=answers).stderr,
                    f"epc setup: repos.{name}.adopt: its task branch task/chore/epicycle/"
                    f"{'lib-5.1' if name == 'lib' else 'web-5.1'} committed {held} in epicycle.json, which "
                    "stands; adopt it with {}\n",
                )

    def test_epc_setup_asks_the_check_of_an_adoption_repo_before_the_installs_commit_and_closes_with_plan(
        self,
    ) -> None:
        self.unmanaged("lib")
        self.adoption("lib")
        self.task_branch("lib", "5.1", installed=False)
        out = self.setup()
        self.assertEqual(
            self.questions(out),
            [
                "1. lib's check: a command run from its root at each task's finish; propose one from its CI, scripts and docs. "
                "Default: none. Key: repos.lib.adopt.check.feature",
                "2. lib's checkout setup: a command run in each new checkout; propose one from its docs. Default: none. "
                "Key: repos.lib.adopt.checkout.setup",
            ],
        )
        self.assertEqual(out.splitlines()[-1], CLOSING)


class AdoptTestCase(WorkspaceTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.github = self.dir / "github"
        self.env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.{self.github}/.insteadOf",
            GIT_CONFIG_VALUE_0="https://github.com/",
            GIT_ALLOW_PROTOCOL="file",
        )
        bare = self.github / "alice" / "consumer.git"
        run("git", "clone", "-q", "--bare", self.primary, bare, cwd=self.dir)
        run(
            "git",
            "remote",
            "add",
            "origin",
            "https://github.com/alice/consumer.git",
            cwd=self.primary,
            env=self.env,
        )
        run("git", "fetch", "-q", "origin", cwd=self.primary, env=self.env)
        run("git", "remote", "set-head", "origin", "main", cwd=self.primary, env=self.env)
        run("git", "branch", "--set-upstream-to", "origin/main", cwd=self.primary, env=self.env)

    def adoptable(self, *names: str, default: str = "main") -> Path:
        """The last name's checkout; writes the harness once, after the last."""
        for name in names:
            path = self.clone_adoptable(name, default)
        self.harness(self.primary)
        return path

    def clone_adoptable(self, name: str, default: str) -> Path:
        source = self.dir / "sources" / name
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        (source / "README.md").write_text(f"# {name}\n")
        commit(source, "chore: start")
        if default != "main":
            git("switch", "-q", "-c", default, cwd=source)
            (source / f"{default}.txt").write_text(f"{default}\n")
            commit(source, f"chore: start {default}")
        bare = self.github / "alice" / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, bare, cwd=self.dir)
        git("symbolic-ref", "HEAD", f"refs/heads/{default}", cwd=bare)
        url = f"https://github.com/alice/{name}.git"
        run("git", "clone", "-q", url, self.ws / "main" / name, cwd=self.dir, env=self.env)
        self.host.repo(f"alice/{name}", default=default)
        data = self.config()
        data["repos"][name] = {"remotes": {"origin": url}}
        self.write_config(data)
        return self.ws / "main" / name

    def apply(
        self,
        answers: Json,
        cwd: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        ok: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        result = self.run_setup("--apply", cwd=cwd, env=env, answers=answers)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def end(self, name: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = self.run_setup("--end", name)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def ran(self, result: subprocess.CompletedProcess[str]) -> list[str]:
        return [line for line in result.stdout.splitlines() if line.startswith("run: ")]

    def last(self, result: subprocess.CompletedProcess[str]) -> str:
        return result.stdout.splitlines()[-1]

    def items(self, result: subprocess.CompletedProcess[str], whose: str) -> list[str]:
        prefix = f"  the {whose}: "
        return [
            line[len(prefix) :] for line in result.stdout.splitlines() if line.startswith(prefix)
        ]

    def finish(self, task: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        """The task's push reaches the bare repo under github/,
        which a push as the app's bot passes by."""
        env = {key: value for key, value in self.env.items() if not key.startswith("EPICYCLE_APP")}
        return run(
            EPC,
            "task",
            "finish",
            task,
            setup.FEATURE,
            "-m",
            setup.INSTALLED,
            cwd=self.ws,
            env=env,
            check=check,
        )

    def start_fix(self, name: str, title: str) -> subprocess.CompletedProcess[str]:
        run(EPC, "task", "add", f"alice/{name}#1", "--title", title, cwd=self.ws, env=self.env)
        return run(EPC, "task", "start", f"{name}#1.2", setup.FEATURE, cwd=self.ws, env=self.env)

    def task(self, name: str, task: str) -> Path:
        folder = task if task == worktree.MERGE_TASK else f"{name}-{task}"
        return self.ws / ".tasks" / "chore-epicycle" / folder / name

    def issue(self, repo: str = "alice/lib", number: int = 1) -> Json:
        return self.host.issues[repo][number]

    def created(self, repo: str = "alice/lib", number: int = 1) -> str:
        return next(
            data["body"]
            for path, data in self.host.writes
            if path == f"/repos/{repo}/issues/{number}" and "body" in data
        )

    def subject(self, ref: str, checkout: Path) -> str:
        return git("log", "-1", "--format=%s", ref, cwd=checkout)

    def pulls(self, repo: str) -> list[Json]:
        return list(self.host.pulls.get(repo, {}).values())

    def close(self, name: str, number: int) -> None:
        repo = f"alice/{name}"
        sha = git(
            "rev-parse", f"refs/heads/{setup.FEATURE}", cwd=self.github / "alice" / f"{name}.git"
        )
        self.host.pulls[repo][number]["head"]["sha"] = sha
        self.host.commit(repo, sha, "2026-01-01T00:00:00Z")
        self.host.edit(repo, number, state="closed")


class AdoptTest(AdoptTestCase):
    def traced_apply(self) -> list[list[str]]:
        """The argv of each Python process of epc setup --apply adopting lib."""
        self.adoptable("lib")
        trace = self.dir / "trace"
        trace.mkdir()
        log = trace / "argv"
        (trace / "sitecustomize.py").write_text(
            "import atexit, json, sys\n"
            f"atexit.register(lambda: open({str(log)!r}, 'a').write(json.dumps(sys.argv) + '\\n'))\n"
        )
        self.apply(adopting("lib"), env=dict(self.env, PYTHONPATH=str(trace)))
        return [json.loads(line) for line in log.read_text().splitlines()]

    def test_epc_setup_in_a_workspace_pinning_the_running_kit_starts_no_install_or_doctor_process(
        self,
    ) -> None:
        commands = [argv[1:] for argv in self.traced_apply()]
        self.assertIn(["setup", "--apply"], commands)
        self.assertEqual([c for c in commands if c[:1] in (["install"], ["doctor"])], [])

    def test_epc_setup_in_a_workspace_pinning_main_starts_an_install_and_a_doctor_process(
        self,
    ) -> None:
        kit = self.clone_adoptable("kit", "main")
        shutil.copytree(self.ws / ".epicycle" / "v0.9.0", kit, dirs_exist_ok=True)
        commit(kit, "feat: hold the kit")
        run("git", "push", "-q", "origin", "main", cwd=kit, env=self.env)
        data = self.config()
        del data["commit"]
        self.write_config(dict(data, version="main"))
        commands = [argv[1:] for argv in self.traced_apply()]
        for command in ("doctor", "install"):
            self.assertIn([command], commands)

    def test_epc_setup_in_a_workspace_pinning_another_release_runs_that_releases_install_and_doctor(
        self,
    ) -> None:
        folder = self.ws / ".epicycle" / "v0.9.0"
        (folder / "lib" / "epicycle" / "added.py").write_text("")
        ran = self.traced_apply()
        release = str(folder / "bin" / "epc")
        self.assertIn([release, "doctor"], ran)
        self.assertIn([release, "install", "v0.9.0"], ran)

    def test_epc_setup_plan_names_the_install_page_for_each_repo_the_apps_installation_leaves_out(
        self,
    ) -> None:
        self.adoptable("lib", "web", "api")
        self.host.app(installed=["alice/consumer", "alice/api"])
        out = self.setup("--plan", answers=adopting("lib,web,api"))
        lines = out.splitlines()
        start = lines.index("the plan:") + 1
        self.assertEqual(
            lines[start : start + 2],
            [
                f"  first, the user installs the agents' app agents on alice/{name}: "
                "https://github.com/apps/agents/installations/new"
                for name in ("lib", "web")
            ],
        )
        self.assertNotIn("alice/api:", out)
        self.assertEqual(out.count("is not installed on"), 0)
        self.assertEqual(
            out.splitlines()[-4],
            "Show the user this plan; once they install the agents' app and confirm, run:",
        )

    def test_epc_setup_apply_refuses_in_one_line_while_an_adopted_repo_is_outside_the_installation(
        self,
    ) -> None:
        self.adoptable("lib")
        self.host.app(installed=["alice/consumer"])
        before = snapshot(self.ws)
        self.assertEqual(
            self.stopped("--apply", answers=adopting("lib,gone")).stderr,
            "epc setup: repos.gone: no repo gone here; run `epc setup --plan`\n",
        )
        result = self.stopped("--apply", answers=adopting("lib"))
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            result.stderr,
            "epc setup: the agents' app agents is not installed on alice/lib; install the app at "
            f"https://github.com/apps/agents/installations/new, then run {AGAIN}\n",
        )
        self.assertEqual(snapshot(self.ws), before)
        self.host.install("alice/lib")
        self.assertEqual(self.items(self.apply(adopting("lib")), "user"), [])

    def test_epc_setup_with_the_agents_app_configured_adopts_a_repo_the_user_can_write(
        self,
    ) -> None:
        self.adoptable("lib")
        app_reads_no_permissions(self.host, "alice/lib")
        result = self.apply(adopting("lib"))
        self.assertIn(
            "opened lib's adoption issue https://github.com/alice/lib/issues/1\n", result.stdout
        )
        self.assertEqual(self.issue()["title"], "`chore/epicycle`: adopt the epicycle workflow")
        opened = [
            auth
            for method, path, auth in self.host.authorizations
            if (method, path) == ("POST", "/repos/alice/lib/issues")
        ]
        self.assertEqual(
            [auth.removeprefix("Bearer ") in self.host.minted for auth in opened], [True]
        )

    def test_epc_setup_apply_opens_each_adoption_issue_with_needs_attention_reading_nothing_agents_are_working(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        self.apply(adopting("web,lib"))
        for name in ("lib", "web"):
            with self.subTest(name=name):
                opened = next(
                    data["body"]
                    for path, data in self.host.writes
                    if path == f"/repos/alice/{name}/issues"
                )
                self.assertEqual(
                    opened,
                    "## Needs attention\n\nNothing: agents are working.\n\n## Tasks\n\nNothing yet.\n",
                )

    def test_epc_setup_apply_opens_an_adoption_issue_in_each_adopted_repo_titled_for_chore_epicycle_holding_needs_attention_and_one_task_line_adopt_the_epicycle_workflow_in_progress_and_naming_no_other_repo(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        result = self.apply(adopting("web,lib"))
        for name, other in (("lib", "web"), ("web", "lib")):
            with self.subTest(name=name):
                issue = self.issue(f"alice/{name}")
                self.assertEqual(issue["title"], "`chore/epicycle`: adopt the epicycle workflow")
                self.assertEqual(
                    self.created(f"alice/{name}"),
                    f"{NEEDS}## Tasks\n\n- [ ] {name}#1.1 Adopt the epicycle workflow: Planned\n",
                )
                self.assertEqual(
                    issue["body"],
                    f"- Owner: `agents[bot]`\n\n{NEEDS}## Tasks\n\n- [ ] "
                    f"{name}#1.1 Adopt the epicycle workflow: In progress "
                    f"(`task/chore/epicycle/{name}-1.1`)\n",
                )
                self.assertNotIn(other, issue["body"])
                self.assertIn(
                    f"opened {name}'s adoption issue https://github.com/alice/{name}/issues/1\n",
                    result.stdout,
                )

    def test_epc_setup_apply_starts_each_adoption_task_through_epc_task_start_its_line_in_progress(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        result = self.apply(adopting("lib,web"))
        for name in ("lib", "web"):
            with self.subTest(name=name):
                self.assertIn(f"run: epc task start '{name}#1.1' chore/epicycle", self.ran(result))
                self.assertIn(
                    f"- [ ] {name}#1.1 Adopt the epicycle workflow: In progress "
                    f"(`task/chore/epicycle/{name}-1.1`)",
                    self.issue(f"alice/{name}")["body"],
                )

    def test_epc_setup_apply_adopting_two_repos_whose_issues_are_each_1_adds_the_task_folders_lib_1_1_and_web_1_1(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        self.apply(adopting("lib,web"))
        self.assertEqual(
            sorted(path.name for path in (self.ws / ".tasks" / "chore-epicycle").iterdir()),
            ["lib-1.1", "web-1.1"],
        )
        for name in ("lib", "web"):
            self.assertTrue((self.task(name, "1.1") / ".git").exists())

    def test_epc_setup_counts_a_trusted_issue_titled_for_chore_epicycle_with_another_summary_beside_the_adoption_issue_as_two(
        self,
    ) -> None:
        self.adoptable("lib")
        self.adoption("lib")
        self.host.issue("alice/lib", 6, "alice", title="`chore/epicycle`: another summary", body="")
        result = self.stopped()
        self.assertIn(
            "  lib (https://github.com/alice/lib.git): open adoption issues alice/lib#5 and alice/lib#6\n",
            result.stdout,
        )
        self.assertEqual(result.stderr, SEVERAL)
        result = self.stopped("--apply", answers={})
        self.assertEqual((result.stderr, self.ran(result)), (SEVERAL, []))

    def test_epc_setup_plan_and_apply_with_a_url_whose_repo_holds_two_open_adoption_issues_stop_in_that_line_and_clone_nothing(
        self,
    ) -> None:
        self.host.repo("alice/lib")
        self.adoption("lib")
        self.adoption("lib", 6)
        answers = url_answers("https://github.com/alice/lib.git", adopt={}, name="lib")
        for args in (["--plan"], ["--apply"]):
            with self.subTest(args=args):
                result = self.stopped(*args, answers=answers)
                self.assertEqual((result.stderr, self.ran(result)), (SEVERAL, []))
                self.assertIn(
                    "  lib (https://github.com/alice/lib.git): open adoption issues alice/lib#5 and "
                    "alice/lib#6\n",
                    result.stdout,
                )
                self.assertFalse((self.ws / "main" / "lib").exists())

    def test_epc_setup_plan_and_apply_with_a_url_repo_holding_one_open_adoption_issue_stop_naming_it_and_running_nothing(
        self,
    ) -> None:
        self.host.repo("alice/lib")
        self.adoption("lib")
        for args in (["--plan"], ["--apply"]):
            for adopt in (False, {}):
                with self.subTest(args=args, adopt=adopt):
                    result = self.stopped(
                        *args, answers=url_answers("https://github.com/alice/lib.git", adopt, "lib")
                    )
                    self.assertEqual((result.stderr, self.ran(result)), (ELSEWHERE, []))
                    self.assertNotIn("the plan:", result.stdout)
                    self.assertFalse((self.ws / "main" / "lib").exists())

    def test_epc_setup_plan_with_two_url_repos_each_holding_an_open_adoption_issue_names_both_in_one_stop(
        self,
    ) -> None:
        for name in ("lib", "web"):
            self.host.repo(f"alice/{name}")
            self.adoption(name)
        answers = {
            "repos": {
                name: {"url": f"https://github.com/alice/{name}.git", "adopt": {}}
                for name in ("lib", "web")
            }
        }
        result = self.stopped("--plan", answers=answers)
        self.assertEqual(
            result.stderr,
            "epc setup: lib's adoption issue https://github.com/alice/lib/issues/5 and web's "
            "adoption issue https://github.com/alice/web/issues/5 are open, begun in another "
            "workspace; continue each adoption there, or on the user's word close its issue, then "
            "run `epc setup` again\n",
        )

    def test_epc_setup_plain_plan_and_apply_with_a_repo_whose_adoption_issues_github_leaves_unread_stop_naming_it_and_the_reason_running_nothing(
        self,
    ) -> None:
        self.adoptable("lib")
        self.host.deny("/repos/alice/lib/issues", 500, "down")
        before = snapshot(self.ws)
        for args, answers in (
            ([], None),
            (["--plan"], adopting("lib")),
            (["--apply"], adopting("lib")),
        ):
            with self.subTest(args=args):
                result = self.stopped(*args, answers=answers)
                self.assertRegex(result.stderr, UNREAD)
                self.assertRegex(
                    result.stdout,
                    r"\n  lib \(\S+\): its adoption issues are unread on GitHub: 500 ",
                )
                self.assertEqual((self.questions(result.stdout), self.ran(result)), ([], []))
                self.assertEqual(snapshot(self.ws), before)

    def test_epc_setup_apply_with_a_url_repo_whose_issues_went_unread_clones_nothing(self) -> None:
        self.host.repo("alice/lib")
        self.host.deny("/repos/alice/lib/issues", 500, "down")
        result = self.stopped(
            "--apply", answers=url_answers("https://github.com/alice/lib.git", {}, "lib")
        )
        self.assertRegex(result.stderr, UNREAD)
        self.assertEqual(self.ran(result), [])
        self.assertFalse((self.ws / "main" / "lib").exists())

    def test_epc_setup_plan_and_apply_with_a_set_up_url_repo_holding_two_open_adoption_issues_stop_before_epc_repo_add(
        self,
    ) -> None:
        self.host.repo("alice/lib")
        self.host.file("alice/lib", "epicycle.json", "{}")
        self.adoption("lib")
        self.adoption("lib", 6)
        for args in (["--plan"], ["--apply"]):
            with self.subTest(args=args):
                result = self.stopped(
                    *args, answers=url_answers("https://github.com/alice/lib.git", name="lib")
                )
                self.assertEqual((result.stderr, self.ran(result)), (SEVERAL, []))
                self.assertFalse((self.ws / "main" / "lib").exists())

    def test_epc_setup_apply_reuses_a_lone_trusted_issue_titled_for_chore_epicycle_with_another_summary(
        self,
    ) -> None:
        self.adoptable("lib")
        self.host.issue(
            "alice/lib",
            5,
            "alice",
            title="`chore/epicycle`: another summary",
            body=f"## Needs attention\n\n## Tasks\n\n- [ ] lib#5.1 {setup.TASK_TITLE}: In progress\n",
        )
        result = self.apply(adopting("lib"))
        self.assertEqual(self.last(result), f"Next, {setup.REVIEW_DELIVER}")
        self.assertEqual(list(self.host.issues["alice/lib"]), [5])
        self.assertEqual(
            self.subject("task/chore/epicycle/lib-5.1", self.ws / "main" / "lib"), setup.INSTALLED
        )

    def test_epc_setup_apply_refuses_a_retitled_adoption_task_line_and_goes_on_once_restored(
        self,
    ) -> None:
        self.adoptable("lib")
        held = f"## Needs attention\n\n## Tasks\n\n- [ ] lib#5.1 {setup.TASK_TITLE}: In progress\n"
        self.host.issue(
            "alice/lib",
            5,
            "alice",
            title=setup.ISSUE_TITLE,
            body=held.replace(setup.TASK_TITLE, "Set up the workflow"),
        )
        result = self.apply(adopting("lib"), ok=False)
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        for value in ("alice/lib/issues/5", "lib#5.1", setup.TASK_TITLE, setup.AGAIN):
            self.assertIn(value, result.stderr)
        self.assertNotIn("epc install", self.ran(result))
        self.host.edit("alice/lib", 5, body=held)
        self.apply(adopting("lib"))
        self.assertEqual(
            self.subject("task/chore/epicycle/lib-5.1", self.ws / "main" / "lib"), setup.INSTALLED
        )

    def test_epc_setup_apply_stops_before_the_commit_where_its_install_fails(self) -> None:
        lib = self.adoptable("lib")
        (lib / "CLAUDE.md").write_bytes(b"\xff")
        commit(lib, "docs: add a CLAUDE.md that is not UTF-8")
        run("git", "push", "-q", "origin", "main", cwd=lib, env=self.env)
        head = git("rev-parse", "main", cwd=lib)
        result = self.apply(adopting("lib"), ok=False)
        self.assertEqual(self.ran(result)[-1], "run: epc install")
        for value in ("CLAUDE.md", "`epc install` exited 1", setup.AGAIN):
            self.assertIn(value, result.stderr)
        self.assertEqual(git("rev-parse", "task/chore/epicycle/lib-1.1", cwd=lib), head)

    def test_epc_setup_apply_rerun_reuses_each_repos_open_adoption_issue(self) -> None:
        self.adoptable("lib", "web")
        self.apply(adopting("lib"))
        self.apply(adopting("lib,web"))
        self.apply(adopting("lib,web"))
        self.assertEqual(list(self.host.issues["alice/lib"]), [1])
        self.assertEqual(list(self.host.issues["alice/web"]), [1])
        self.assertEqual(len([path for path, _ in self.host.writes if path.endswith("/issues")]), 2)

    def test_epc_setup_apply_adopting_a_repo_beside_one_whose_adoption_is_under_way_opens_the_new_repos_issue_alone_and_leaves_the_other_as_it_was(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        self.apply(adopting("lib"))
        before = dict(self.issue())
        writes = len(self.host.writes)
        result = self.apply(adopting("lib,web"))
        self.assertEqual(self.issue(), before)
        self.assertEqual(
            [path for path, _ in self.host.writes[writes:] if "/alice/lib/" in path], []
        )
        self.assertIn(
            "opened web's adoption issue https://github.com/alice/web/issues/1\n", result.stdout
        )
        self.assertNotIn("opened lib's", result.stdout)

    def test_epc_setup_apply_sets_the_feature_issue_type_where_the_host_offers_it_and_opens_the_issue_without_one_where_it_offers_none(
        self,
    ) -> None:
        self.adoptable("lib")
        self.host.issue_types("alice/lib", "Bug", "Feature", enabled=False)
        self.apply(adopting("lib"))
        self.assertIsNone(self.issue()["type"])
        posted = [data for path, data in self.host.writes if path == "/repos/alice/lib/issues"]
        self.assertNotIn("type", posted[0])
        self.host.edit("alice/lib", 1, state="closed")
        self.host.issue_types("alice/lib", "Bug", "Feature")
        self.apply(adopting("lib"))
        self.assertNotIn("/orgs/alice/issue-types", self.host.requests)
        self.assertEqual(self.host.issues["alice/lib"][2]["type"], {"name": "Feature"})

    def test_epc_setup_apply_adopts_a_repo_on_main_and_a_repo_whose_default_branch_is_develop_and_which_holds_a_main_each_feature_branch_from_its_own_default_branch(
        self,
    ) -> None:
        lib = self.adoptable("lib")
        web = self.adoptable("web", default="develop")
        self.apply(adopting("lib,web"))
        self.assertTrue((self.ws / "chore-epicycle" / "web" / "develop.txt").is_file())
        self.assertFalse((self.ws / "chore-epicycle" / "lib" / "develop.txt").exists())
        self.assertEqual(git("config", "branch.chore/epicycle.epicycleBase", cwd=web), "develop")
        self.assertEqual(
            git("rev-parse", "chore/epicycle", cwd=lib), git("rev-parse", "main", cwd=lib)
        )

    def test_epc_setup_apply_rerun_names_the_missing_repos_alone_in_the_feature_worktree_add_and_starts_each_feature_branch_from_its_own_default_branch(
        self,
    ) -> None:
        self.adoptable("lib")
        web = self.adoptable("web", default="develop")
        self.assertIn(
            "run: epc worktree add chore/epicycle --repo lib", self.ran(self.apply(adopting("lib")))
        )
        ran = self.ran(self.apply(adopting("lib,web")))
        self.assertEqual(
            [line for line in ran if "worktree add chore" in line],
            ["run: epc worktree add chore/epicycle --repo web"],
        )
        self.assertEqual(git("config", "branch.chore/epicycle.epicycleBase", cwd=web), "develop")
        self.assertEqual(
            self.subject("task/chore/epicycle/web-1.1", web), "chore: adopt the epicycle workflow"
        )

    def test_epc_setup_apply_rerun_with_each_adoption_task_committed_changes_nothing_and_closes_with_the_same_step(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        first = self.apply(adopting("lib,web", lib="true"))
        before, writes = snapshot(self.ws), len(self.host.writes)
        result = self.apply(adopting("lib,web", lib="true"))
        self.assertEqual(self.ran(result), [])
        self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(changes(self.host, writes), [])
        self.assertEqual(list(self.host.issues["alice/lib"]), [1])
        self.assertEqual(list(self.host.issues["alice/web"]), [1])
        self.assertEqual(self.last(result), self.last(first))
        self.assertEqual(self.last(result), f"Next, {setup.REVIEW_DELIVER}")

    def test_epc_setup_apply_with_adoption_tasks_committed_names_epc_setup_after_the_merges(
        self,
    ) -> None:
        self.adoptable("lib")
        result = self.apply(adopting("lib", lib="true"))
        self.assertEqual(
            self.subject("task/chore/epicycle/lib-1.1", self.ws / "main" / "lib"),
            "chore: set the repo's check",
        )
        self.assertTrue(
            self.last(result).endswith("; after the merges, run `epc setup`"), self.last(result)
        )

    def test_epc_setup_apply_takes_no_step_for_a_repo_the_json_leaves_out_or_whose_adopt_is_false(
        self,
    ) -> None:
        doc = self.adoptable("lib", "web", "doc")
        web = self.ws / "main" / "web"
        self.apply({"repos": {"lib": {"adopt": {}}, "web": {"adopt": False}}})
        self.assertIn("lib#1.1 Adopt the epicycle workflow", self.issue()["body"])
        for name, primary in (("web", web), ("doc", doc)):
            with self.subTest(name=name):
                self.assertNotIn(f"alice/{name}", self.host.issues)
                self.assertEqual(
                    git("branch", "--list", "chore/epicycle", "task/*", cwd=primary), ""
                )
                self.assertEqual(self.pulls(f"alice/{name}"), [])

    def test_epc_setup_apply_takes_no_step_for_a_repo_with_an_open_adoption_issue_the_answers_leave_out(
        self,
    ) -> None:
        web = self.adoptable("lib", "web")
        self.adoption("web", 1, status="Planned")
        writes = len(self.host.writes)
        result = self.apply(adopting("lib"))
        self.assertEqual([line for line in self.ran(result) if "web" in line], [])
        self.assertNotIn(
            "branch refs/heads/",
            git("worktree", "list", "--porcelain", cwd=web).split("\n\n", 1)[1],
        )
        self.assertEqual(
            [path for path, _ in self.host.writes[writes:] if "/alice/web/" in path], []
        )
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")

    def test_epc_setup_apply_without_json_on_stdin_refuses_naming_epc_setup_plan(self) -> None:
        self.adoptable("lib")
        before = snapshot(self.ws)
        result = self.run_setup("--apply")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, no_answers("apply"))
        self.assertIn("epc setup --plan", result.stderr)
        self.assertEqual(changes(self.host), [])
        self.assertEqual(snapshot(self.ws), before)

    def test_epc_setup_apply_refuses_in_one_line_naming_epc_setup_plan_where_a_repo_the_json_adopts_can_adopt_no_longer(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        self.adoption("lib")
        self.adoption("web")
        self.host.answers["/repos/alice/web"]["fork"] = True
        before = snapshot(self.ws)
        result = self.apply(adopting("lib,web", web="true"), ok=False)
        self.assertEqual(
            result.stderr, "epc setup: repos.web.adopt: web is a fork; run `epc setup --plan`\n"
        )
        self.assertEqual(self.ran(result), [])
        self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_apply_counts_a_repo_whose_default_branch_now_holds_epicycle_json_as_progress(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        self.adoption("lib")
        self.adoption("web")
        self.host.file("alice/web", "epicycle.json", "{}")
        result = self.apply(adopting("lib,web"))
        self.assertIn("run: epc worktree add chore/epicycle --repo lib", self.ran(result))
        self.assertFalse(self.task("web", "5.1").exists())
        self.assertEqual(
            self.subject("task/chore/epicycle/lib-5.1", self.ws / "main" / "lib"),
            "chore: adopt the epicycle workflow",
        )

    def test_epc_setup_apply_installs_in_every_repos_task_worktree_before_any_repos_check_runs(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        log = self.dir / "check.log"
        installed = " && ".join(
            f"test -f {self.task(name, task)}/CLAUDE.md"
            for name, task in (("lib", "1.1"), ("web", "1.1"))
        )
        check = f"{{ {installed} && echo installed || echo missing; }} >>{log}"
        self.apply(adopting("lib,web", lib=check, web=check))
        self.assertEqual(log.read_text().splitlines(), ["installed", "installed"])

    def test_epc_setup_apply_commits_the_installs_files_on_each_task_branch(self) -> None:
        self.adoptable("lib", "web")
        self.apply(adopting("lib,web"))
        for name, task in (("lib", "1.1"), ("web", "1.1")):
            with self.subTest(name=name):
                primary = self.ws / "main" / name
                branch = f"task/chore/epicycle/{name}-{task}"
                self.assertEqual(
                    self.subject(branch, primary), "chore: adopt the epicycle workflow"
                )
                files = git("show", "--name-only", "--format=", branch, cwd=primary).splitlines()
                self.assertIn("epicycle.json", files)
                self.assertIn("CLAUDE.md", files)
                self.assertEqual(git("status", "--porcelain", cwd=self.task(name, task)), "")

    def test_epc_setup_apply_adopts_a_repo_beside_a_repo_github_does_not_find(self) -> None:
        self.adoptable("lib")
        gone = self.unmanaged("gone", url="https://github.com/bob/gone.git")
        run("git", "clone", "-q", "--bare", gone, self.github / "bob" / "gone.git", cwd=self.dir)
        result = self.apply({"repos": {"lib": {"adopt": {}}, "gone": {"adopt": False}}})
        self.assertNotIn("adoption issue: unread", result.stdout)
        self.assertEqual(
            self.subject("task/chore/epicycle/lib-1.1", self.ws / "main" / "lib"), setup.INSTALLED
        )
        self.assertEqual(self.issue()["title"], setup.ISSUE_TITLE)

    def test_epc_setup_apply_runs_each_adopted_repos_check_once_in_its_task_worktree_before_the_commit(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        log = self.dir / "check.log"
        check = f'echo "$(pwd -P) $(git status --porcelain)" >>{log}'
        self.apply(adopting("lib,web", lib=check, web=check))
        self.assertEqual(
            log.read_text().splitlines(),
            [
                f"{self.task('lib', '1.1')}  M epicycle.json",
                f"{self.task('web', '1.1')}  M epicycle.json",
            ],
        )
        for name, task in (("lib", "1.1"), ("web", "1.1")):
            with self.subTest(name=name):
                self.assertEqual(
                    self.subject(f"task/chore/epicycle/{name}-{task}", self.ws / "main" / name),
                    setup.CHECKED,
                )

    def test_epc_setup_apply_runs_the_checkout_setup_in_the_task_worktree_then_the_check_then_commits_epicycle_json(
        self,
    ) -> None:
        self.adoptable("lib")
        log = self.dir / "steps.log"
        setup_command = f"echo setup $(pwd -P) >>{log}"
        check = f'echo "check $(pwd -P) $(git status --porcelain)" >>{log}'
        self.apply(
            {"repos": {"lib": {"adopt": {"check": check, "checkout": {"setup": setup_command}}}}}
        )
        task = self.task("lib", "1.1")
        self.assertEqual(
            log.read_text().splitlines(), [f"setup {task}", f"check {task}  M epicycle.json"]
        )
        primary = self.ws / "main" / "lib"
        self.assertEqual(self.subject("task/chore/epicycle/lib-1.1", primary), setup.CHECKED)
        data = json.loads(git("show", "task/chore/epicycle/lib-1.1:epicycle.json", cwd=primary))
        self.assertEqual((data["check"], data["checkout"]["setup"]), (check, setup_command))
        self.assertEqual(git("status", "--porcelain", cwd=task), "")

    def failed_check(self) -> subprocess.CompletedProcess[str]:
        self.adoptable("lib")
        return self.apply(adopting("lib", lib="false"))

    def test_epc_setup_apply_stops_at_a_failing_checkout_setup_with_the_one_line_naming_the_command_its_exit_status_and_skip_setup_the_task_worktree_clean(
        self,
    ) -> None:
        self.adoptable("lib")
        log = self.dir / "check.log"
        result = self.apply(
            {
                "repos": {
                    "lib": {
                        "adopt": {"check": f"echo check >>{log}", "checkout": {"setup": "exit 3"}}
                    }
                }
            }
        )
        task, primary = self.task("lib", "1.1"), self.ws / "main" / "lib"
        self.assertEqual(
            self.last(result),
            "lib's checkout setup failed: `exit 3` exited 3. Fix the error or continue "
            'with "skip_setup": true',
        )
        self.assertNotIn("epc setup:", result.stderr)
        self.assertFalse(log.exists())
        self.assertEqual(
            self.subject("task/chore/epicycle/lib-1.1", primary),
            "chore: adopt the epicycle workflow",
        )
        self.assertEqual(git("status", "--porcelain", cwd=task), "")

    def test_epc_setup_apply_with_skip_setup_commits_the_checkout_setup_unrun_and_runs_the_check(
        self,
    ) -> None:
        self.adoptable("lib")
        log = self.dir / "check.log"
        check = f"echo check >>{log}"
        result = self.apply(
            {
                "repos": {
                    "lib": {
                        "adopt": {"check": check, "checkout": {"setup": "exit 3"}},
                        "skip_setup": True,
                    }
                }
            }
        )
        self.assertNotIn("run: exit 3", result.stdout)
        self.assertEqual(log.read_text().splitlines(), ["check"])
        primary = self.ws / "main" / "lib"
        self.assertEqual(
            self.subject("task/chore/epicycle/lib-1.1", primary), "chore: set the repo's check"
        )
        data = json.loads(git("show", "task/chore/epicycle/lib-1.1:epicycle.json", cwd=primary))
        self.assertEqual((data["check"], data["checkout"]["setup"]), (check, "exit 3"))

    def test_a_projects_check_run_under_epc_setup_apply_sees_no_epicycle_setup(
        self,
    ) -> None:
        self.adoptable("lib")
        log = self.dir / "check.log"
        self.apply(adopting("lib", lib=f'echo "${{{config.IN_SETUP}-unset}}" >>{log}'))
        self.assertEqual(log.read_text().splitlines(), ["unset"])

    def test_epc_setup_plan_names_a_checkout_setup_skip_setup_commits_unrun(self) -> None:
        self.adoptable("lib")
        plan = self.run_setup(
            "--plan",
            answers={
                "repos": {
                    "lib": {
                        "adopt": {"check": "true", "checkout": {"setup": "make deps"}},
                        "skip_setup": True,
                    }
                }
            },
        ).stdout
        self.assertIn(
            "lib: task worktree, epc install, checkout setup `make deps` saved unrun, check `true`; committed\n",
            plan,
        )

    def test_epc_setup_apply_stops_at_a_failing_check_with_one_line_naming_the_task_worktree_and_dropping_check_from_the_repos_adopt(
        self,
    ) -> None:
        result = self.failed_check()
        task, primary = self.task("lib", "1.1"), self.ws / "main" / "lib"
        self.assertIn(f"the task worktree {task}", self.last(result))
        self.assertIn("`epc setup --apply`", self.last(result))
        self.assertIn("repos.lib.adopt", self.last(result))
        self.assertIn("the check `false` failed (exit 1)", result.stderr)
        self.assertNotIn("epc setup:", result.stderr)
        self.assertEqual(git("diff", "--cached", "--name-only", cwd=task), "")
        self.assertEqual(
            self.subject("task/chore/epicycle/lib-1.1", primary),
            "chore: adopt the epicycle workflow",
        )
        self.assertEqual(git("status", "--porcelain", cwd=task), "")
        self.assertNotIn("check", json.loads((task / "epicycle.json").read_text()))

    def test_epc_setup_apply_rerun_counts_the_check_step_done_where_the_agent_committed_to_epicycle_json_after_a_failed_check(
        self,
    ) -> None:
        self.failed_check()
        task = self.task("lib", "1.1")
        data = json.loads((task / "epicycle.json").read_text())
        data["checkout"] = {"teardown": "true"}
        (task / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        commit(task, "chore: tear down each checkout")
        kept = (task / "epicycle.json").read_text()
        result = self.apply(adopting("lib", lib="false"))
        primary = self.ws / "main" / "lib"
        self.assertEqual(
            git(
                "log", "--format=%s", "chore/epicycle..task/chore/epicycle/lib-1.1", cwd=primary
            ).splitlines(),
            ["chore: tear down each checkout", setup.INSTALLED],
        )
        self.assertEqual(self.last(result), f"Next, {setup.REVIEW_DELIVER}")
        self.assertEqual((task / "epicycle.json").read_text(), kept)
        self.assertNotIn("check", json.loads(kept))

    def test_epc_setups_no_check_item_is_named_check_and_proposes_the_repos_check_feature_to_raise_once_its_draft_pr_opens(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        result = self.apply(adopting("lib,web", lib="true"))
        item = "Propose web's check.feature, run at each task's finish"
        self.assertEqual((setup.NO_CHECK_NAME, setup.no_check_item("web")), ("check", item))
        self.assertIn(
            f"web: no check; on its draft PR, raise the item check: {item}",
            result.stdout.splitlines(),
        )
        self.assertNotIn("lib: no check", result.stdout)
        self.assertNotIn("epc pr needs", result.stdout)
        self.assertFalse(any(item in json.dumps(data) for _, data in self.host.writes))

    def test_epc_setup_apply_commits_each_adopted_repos_install_and_check_on_its_task_branch_and_closes_with_the_deliver_skills_step(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        result = self.apply(adopting("lib,web", lib="true", web="true"))
        for name, task in (("lib", "1.1"), ("web", "1.1")):
            with self.subTest(name=name):
                primary = self.ws / "main" / name
                branch = f"task/chore/epicycle/{name}-{task}"
                self.assertEqual(
                    git(
                        "log", "--format=%s", f"chore/epicycle..{branch}", cwd=primary
                    ).splitlines(),
                    ["chore: set the repo's check", "chore: adopt the epicycle workflow"],
                )
                self.assertEqual(
                    json.loads(git("show", f"{branch}:epicycle.json", cwd=primary))["check"], "true"
                )
        self.assertEqual(self.last(result), f"Next, {setup.REVIEW_DELIVER}")

    def test_epc_setup_apply_lands_no_task_pushes_no_branch_and_opens_no_pr(self) -> None:
        self.adoptable("lib", "web")
        for run_number in (1, 2):
            with self.subTest(run=run_number):
                result = self.apply(adopting("lib,web", lib="true"))
                self.assertFalse(
                    any("finish" in line or "push" in line for line in self.ran(result))
                )
        for name in ("lib", "web"):
            with self.subTest(name=name):
                primary = self.ws / "main" / name
                self.assertEqual(
                    git(
                        "branch",
                        "--list",
                        "chore/epicycle",
                        cwd=self.github / "alice" / f"{name}.git",
                    ),
                    "",
                )
                self.assertEqual(self.pulls(f"alice/{name}"), [])
                self.assertEqual(
                    git("rev-parse", "chore/epicycle", cwd=primary),
                    git("rev-parse", "main", cwd=primary),
                )

    def test_epc_setup_apply_runs_epc_sync_and_the_workspaces_epc_install_where_doctor_names_them(
        self,
    ) -> None:
        (self.ws / ".epicycle" / "v0.8.0").mkdir()
        (self.ws / "AGENTS.md").write_text("# Workspace\n")
        ran = self.ran(self.apply({}))
        self.assertEqual(ran, ["run: epc sync", "run: epc install"])
        self.assertFalse((self.ws / ".epicycle" / "v0.8.0").exists())
        self.assertIn("<!-- epicycle:workspace -->", (self.ws / "AGENTS.md").read_text())
        self.assertNotIn("doctor's fix", self.plan())

    def test_epc_setup_apply_runs_the_plans_epc_update_at_the_root(self) -> None:
        releases = launcher.Releases(
            self.env["EPICYCLE_REMOTE"], self.env["EPICYCLE_ARCHIVE"], self.dir / "cache"
        )
        newer = launcher.cached_release("v0.10.0", releases)
        result = feed(
            newer / "bin" / "epc", "setup", "--apply", cwd=self.ws, env=self.env, answers={}
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.ran(result)[0], "run: epc update")
        self.assertEqual(self.config()["version"], "v0.10.0")

    def test_epc_setup_apply_commits_each_key_of_the_adopt_object_in_the_repos_epicycle_json(
        self,
    ) -> None:
        self.adoptable("lib")
        adopt = {
            "check": {"feature": "true", "pr": "true && true"},
            "checkout": {"setup": "true", "teardown": "true"},
        }
        self.apply({"repos": {"lib": {"adopt": adopt}}})
        data = json.loads(
            git("show", "task/chore/epicycle/lib-1.1:epicycle.json", cwd=self.ws / "main" / "lib")
        )
        self.assertEqual({key: data[key] for key in adopt}, adopt)
        self.assertIn("version", data)

    def test_epc_setup_apply_adopts_a_repo_whose_adopt_is_an_empty_object_with_no_check(
        self,
    ) -> None:
        lib = self.adoptable("lib")
        result = self.apply(adopting("lib"))
        self.assertEqual(
            self.subject("task/chore/epicycle/lib-1.1", lib), "chore: adopt the epicycle workflow"
        )
        self.assertNotIn(
            "check", json.loads(git("show", "task/chore/epicycle/lib-1.1:epicycle.json", cwd=lib))
        )
        self.assertIn(
            "lib: no check; on its draft PR, raise the item check: Propose lib's check.feature, run at each task's finish",
            result.stdout.splitlines(),
        )

    def test_epc_setup_apply_adopting_a_repo_prints_no_no_check_warning(self) -> None:
        self.adoptable("lib")
        result = self.apply(adopting("lib"))
        self.assertIn("run: epc install", result.stdout)
        self.assertNotIn("holds no check", result.stdout + result.stderr)

    def test_epc_task_start_in_a_repo_without_a_check_still_warns(self) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib"))
        self.finish("lib#1.1")
        result = self.start_fix("lib", "Two")
        self.assertIn(
            f"epc: warning: {config.no_check('lib', self.task('lib', '1.2'))}\n", result.stderr
        )

    def test_epc_setup_names_each_adopted_repo_without_its_check(self) -> None:
        self.adoptable("lib", "web")
        self.apply(adopting("lib,web", lib="true"))
        out = self.setup().splitlines()
        self.assertIn(
            "web: no check; on its draft PR, raise the item check: Propose web's check.feature, run at each task's finish",
            out,
        )
        self.assertFalse(any(line.startswith("lib: no check") for line in out), out)

    def test_epc_setup_closes_an_adoption_with_the_deliver_skills_step_from_the_review_of_each_adoption_task(
        self,
    ) -> None:
        self.adoptable("lib")
        result = self.apply(adopting("lib", lib="true"))
        deliver = (
            "Next, run the deliver skill on chore/epicycle from the review of each adoption task; after the "
            "merges, run `epc setup`"
        )
        self.assertEqual(self.last(result), deliver)
        self.assertEqual(self.setup().splitlines()[-1], deliver)
        self.finish("lib#1.1")
        self.assertEqual(
            self.setup().splitlines()[-1],
            "Next, run the deliver skill on chore/epicycle; after the merges, run `epc setup`",
        )

    def test_epc_setup_apply_names_each_commit_by_its_message(self) -> None:
        self.adoptable("lib")
        out = self.apply(adopting("lib", lib="true")).stdout.splitlines()
        self.assertIn("committed: chore: adopt the epicycle workflow", out)
        self.assertIn("committed: chore: set the repo's check", out)
        self.assertFalse(any(line.startswith("run: git ") for line in out), out)

    def test_epc_setup_plan_adopt_step_names_only_the_repos_with_setup_steps_left(self) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib", lib="true"))
        self.assertNotIn("  adopt ", self.plan(adopting("lib")))
        self.adoptable("web")
        plan = self.plan(adopting("lib,web"))
        self.assertIn("  adopt web on chore/epicycle\n", plan)
        self.assertIn("  lib: check `true`; committed\n", plan)


class FinishTest(AdoptTestCase):
    LIB = "https://github.com/alice/lib/pull/2"
    WEB = "https://github.com/alice/web/pull/2"

    def landed(self, *names: str, checks: bool = True) -> None:
        self.adoptable(*names)
        self.apply(
            adopting(",".join(names), **({name: "true" for name in names} if checks else {}))
        )
        for name in names:
            self.finish(f"{name}#1.1")

    def check_run(
        self,
        repo: str,
        number: int,
        conclusion: str = "failure",
        status: str = "completed",
        ref: str | None = None,
    ) -> None:
        sha = ref or self.host.pulls[repo][number]["head"]["sha"]
        if ref is not None:
            self.host.commit(repo, ref, "2026-01-01T00:00:00Z")
        self.host.check_run(
            repo, sha, "ci", status=status, conclusion=conclusion, time="2026-01-01T00:00:00Z"
        )

    def merge(self, name: str, number: int) -> None:
        bare = self.github / "alice" / f"{name}.git"
        git(
            "update-ref",
            "refs/heads/main",
            git("rev-parse", "refs/heads/chore/epicycle", cwd=bare),
            cwd=bare,
        )
        self.host.edit(f"alice/{name}", number, merged=True)
        self.host.edit(f"alice/{name}", 1, state="closed", state_reason="completed")
        self.host.file(f"alice/{name}", "epicycle.json", "{}")

    def test_epc_setup_apply_takes_no_adoption_step_for_a_repo_whose_task_landed_or_whose_pr_is_open_marks_no_pr_ready_and_reads_no_check(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        self.apply(adopting("lib,web"))
        self.finish("lib#1.1")
        self.host.refuse("/repos/alice/web/pulls", 500)
        self.finish("web#1.1", check=False)
        self.host.refuse("/repos/alice/web/pulls", None)
        self.check_run("alice/lib", 2, status="in_progress")
        out = self.setup()
        self.assertIn(
            f"  lib (https://github.com/alice/lib.git): PR {self.LIB} open; adoption issue "
            "https://github.com/alice/lib/issues/1\n",
            out,
        )
        self.assertIn(
            "  web (https://github.com/alice/web.git): task landed on chore/epicycle, PR pending; adoption "
            "issue https://github.com/alice/web/issues/1\n",
            out,
        )
        before, requests, writes = snapshot(self.ws), len(self.host.requests), len(self.host.writes)
        result = self.apply(adopting("lib,web"))
        self.assertEqual(self.ran(result), [])
        self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(changes(self.host, writes), [])
        self.assertFalse(
            any("check-runs" in path or "/status" in path for path in self.host.requests[requests:])
        )
        self.assertTrue(self.pulls("alice/lib")[0]["draft"])
        self.assertEqual(self.pulls("alice/web"), [])
        self.assertEqual(self.last(result), f"Next, {setup.DELIVER}")

    def test_epc_setup_apply_ends_with_the_users_items_alone_a_closed_prs_reopen(self) -> None:
        self.ended()
        self.close("lib", 2)
        result = self.apply(adopting("lib", lib="true"))
        self.assertEqual(
            self.items(result, "user"),
            [f"run `gh pr reopen {self.LIB}`, or tell the agent to end lib's adoption"],
        )
        self.assertEqual(self.items(result, "agent"), [])
        lines = result.stdout.splitlines()
        self.assertEqual(
            lines[lines.index("action items:") : -1],
            ["action items:", *[f"  the user: {item}" for item in self.items(result, "user")]],
        )

    def test_epc_setup_apply_rerun_after_a_failed_step_commits_the_adoption_task_with_the_one_open_issue(
        self,
    ) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib", lib="false"))
        result = self.apply(adopting("lib", lib="true"))
        self.assertEqual(
            self.subject("task/chore/epicycle/lib-1.1", self.ws / "main" / "lib"),
            "chore: set the repo's check",
        )
        self.assertEqual(self.last(result), f"Next, {setup.REVIEW_DELIVER}")
        issues = [
            entry
            for entry in self.host.issues["alice/lib"].values()
            if entry["title"] == setup.ISSUE_TITLE
        ]
        self.assertEqual(len(issues), 1)

    def test_epc_setup_with_a_pr_closed_unmerged_lists_the_users_reopen_item(self) -> None:
        self.landed("lib")
        self.close("lib", 2)
        out = self.setup()
        self.assertIn(
            f"  the user: run `gh pr reopen {self.LIB}`, or tell the agent to end lib's adoption\n",
            out,
        )

    def test_epc_setups_closing_for_a_closed_adoption_pr_names_the_repo(self) -> None:
        self.landed("lib")
        self.close("lib", 2)
        out = self.setup()
        self.assertTrue(
            out.endswith(
                "Next, once the user reopens lib's PR or asks to end lib's adoption, run `epc setup "
                "--plan` with the default answers as JSON on stdin\n"
            ),
            out,
        )

    def test_epc_setups_closing_for_two_closed_adoption_prs_names_each_repos_pr(self) -> None:
        self.landed("lib", "web")
        self.close("lib", 2)
        self.close("web", 2)
        self.assertTrue(
            self.setup().endswith(
                "Next, once the user reopens or asks to end each of lib's and web's "
                "adoption PRs, run `epc setup --plan` with the default answers as JSON on "
                "stdin\n"
            )
        )

    def test_epc_setup_apply_names_the_reopen_of_a_pr_the_user_closed_and_hands_the_reopened_pr_to_the_deliver_skill(
        self,
    ) -> None:
        self.landed("lib")
        self.close("lib", 2)
        result = self.apply(adopting("lib"))
        self.assertIn(
            f"run `gh pr reopen {self.LIB}`, or tell the agent to end lib's adoption",
            self.items(result, "user"),
        )
        self.assertEqual(
            self.last(result),
            f"Next, once the user reopens lib's PR or asks to end lib's adoption, run {AGAIN}",
        )
        self.host.edit("alice/lib", 2, state="open")
        result = self.apply(adopting("lib"))
        self.assertEqual(self.items(result, "user"), [])
        self.assertEqual(self.last(result), f"Next, {setup.DELIVER}")
        self.assertTrue(self.pulls("alice/lib")[0]["draft"])

    def test_epc_setup_apply_with_a_pr_the_user_closed_unmerged_and_its_remote_branch_deleted_names_the_reopen_item_and_pushes_nothing(
        self,
    ) -> None:
        self.landed("lib")
        self.close("lib", 2)
        bare = self.github / "alice" / "lib.git"
        git("update-ref", "-d", "refs/heads/chore/epicycle", cwd=bare)
        result = self.apply(adopting("lib"))
        self.assertIn(
            f"  lib (https://github.com/alice/lib.git): PR {self.LIB} closed unmerged; adoption issue "
            "https://github.com/alice/lib/issues/1\n",
            result.stdout,
        )
        self.assertIn(
            f"run `gh pr reopen {self.LIB}`, or tell the agent to end lib's adoption",
            self.items(result, "user"),
        )
        self.assertNotIn("push", result.stdout)
        self.assertEqual(git("branch", "--list", "chore/epicycle", cwd=bare), "")
        self.assertEqual([pull["number"] for pull in self.pulls("alice/lib")], [2])

    def test_epc_setup_apply_in_a_workspace_holding_origins_chore_epicycle_alone_reads_a_pr_the_user_closed_with_its_reopen_item_and_asks_for_no_deletion(
        self,
    ) -> None:
        self.landed("lib")
        self.close("lib", 2)
        lib = self.ws / "main" / "lib"
        git("worktree", "remove", "--force", self.ws / "chore-epicycle" / "lib", cwd=lib)
        git("branch", "-q", "-D", "chore/epicycle", cwd=lib)
        self.assertNotEqual(
            git("rev-parse", "--verify", "-q", "refs/remotes/origin/chore/epicycle", cwd=lib), ""
        )
        result = self.apply(adopting("lib"))
        self.assertIn(
            f"  lib (https://github.com/alice/lib.git): PR {self.LIB} closed unmerged; adoption issue "
            "https://github.com/alice/lib/issues/1\n",
            result.stdout,
        )
        self.assertIn(
            f"run `gh pr reopen {self.LIB}`, or tell the agent to end lib's adoption",
            self.items(result, "user"),
        )
        self.assertNotIn("delete lib's remote branch", result.stdout)

    def ended(self) -> subprocess.CompletedProcess[str]:
        self.landed("lib", "web")
        self.close("web", 2)
        return self.end("web")

    def test_epc_setup_end_closes_the_repos_adoption_issue_as_not_planned_and_strikes_its_task_lines_leaves_the_other_repos_issues_open_and_closes_with_next_run_epc_setup(
        self,
    ) -> None:
        result = self.ended()
        web = self.ws / "main" / "web"
        self.assertIn(
            "- ~~web#1.1 Adopt the epicycle workflow~~: Cancelled: adoption ended\n",
            self.issue("alice/web")["body"],
        )
        self.assertEqual(
            (self.issue("alice/web")["state"], self.issue("alice/web")["state_reason"]),
            ("closed", "not_planned"),
        )
        self.assertIn(
            "closed web's adoption issue https://github.com/alice/web/issues/1 as not planned\n",
            result.stdout,
        )
        self.assertIn("- [x] lib#1.1 Adopt the epicycle workflow: ", self.issue()["body"])
        self.assertEqual(self.issue()["state"], "open")
        self.assertFalse((self.ws / "chore-epicycle" / "web").exists())
        self.assertTrue((self.ws / "chore-epicycle" / "lib").exists())
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")
        self.assertEqual(
            self.items(result, "user"),
            [f"run `git -C {web} push --no-verify origin --delete chore/epicycle`"],
        )
        self.assertEqual(self.last(result), "Next, run `epc setup`")

    def test_epc_setup_plan_apply_and_end_with_a_repo_holding_two_open_adoption_issues_stop_in_that_line_and_run_no_step(
        self,
    ) -> None:
        self.adoptable("lib")
        self.adoption("lib")
        self.adoption("lib", 6)
        before = snapshot(self.ws)
        for args, answers in (
            (["--plan"], adopting("lib")),
            (["--apply"], adopting("lib")),
            (["--end", "lib"], None),
        ):
            with self.subTest(args=args):
                result = self.stopped(*args, answers=answers)
                self.assertEqual(result.stderr, SEVERAL)
                self.assertIn(
                    "  lib (https://github.com/alice/lib.git): open adoption issues alice/lib#5 and "
                    "alice/lib#6\n",
                    result.stdout,
                )
                self.assertNotIn("the plan:", result.stdout)
                self.assertEqual(self.ran(result), [])
                self.assertEqual(snapshot(self.ws), before)

    def test_epc_setup_stops_at_a_repo_whose_pr_is_open_and_that_holds_a_second_adoption_issue_asking_no_question(
        self,
    ) -> None:
        self.landed("lib")
        self.adoption("lib", 3)
        result = self.stopped()
        self.assertEqual(result.stderr, SEVERAL.replace("lib#5", "lib#1").replace("lib#6", "lib#3"))
        self.assertNotIn("Questions:", result.stdout)

    def test_epc_setup_end_refuses_a_repo_without_an_open_adoption_issue_in_one_line(self) -> None:
        self.adoptable("lib")
        result = self.end("lib", ok=False)
        self.assertEqual(
            result.stderr, "epc setup: --end lib: lib holds no open adoption issue; drop --end\n"
        )
        self.assertEqual(changes(self.host), [])

    def test_epc_setup_with_an_open_adoption_issue_whose_task_line_is_struck_names_the_rerun_of_epc_setup_end(
        self,
    ) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib"))
        body = re.sub(
            r"- \[ \] (lib#1\.1 Adopt the epicycle workflow): .*",
            r"- ~~\1~~: Cancelled: adoption ended",
            self.issue()["body"],
        )
        self.host.edit("alice/lib", 1, body=body)
        out = self.setup()
        self.assertIn(
            "  lib (https://github.com/alice/lib.git): ending; run `epc setup --end lib` again; adoption "
            "issue https://github.com/alice/lib/issues/1\n",
            out,
        )
        self.assertEqual(out.splitlines()[-1], "Next, run `epc setup --end lib` again")
        result = self.run_setup("--plan", answers=adopting("lib"))
        self.assertEqual(
            result.stderr,
            "epc setup: repos.lib.adopt: lib's adoption is ending; set it false, then run "
            "`epc setup --end lib`\n",
        )
        result = self.end("lib")
        self.assertEqual(self.issue()["state"], "closed")
        self.assertEqual(self.last(result), "Next, run `epc setup`")

    def test_epc_setup_end_runs_the_checkouts_teardown_and_removes_the_feature_folders_peers(
        self,
    ) -> None:
        self.adoptable("lib")
        log = self.dir / "teardown.log"
        data = self.config()
        data["repos"]["lib"]["checkout"] = {"teardown": f"pwd >> {log}"}
        self.write_config(data)
        self.apply(adopting("lib"))
        feature = self.ws / "chore-epicycle"
        (feature / "lib" / "scratch.txt").write_text("uncommitted\n")
        self.assertTrue((feature / "consumer" / ".git").exists())
        self.assertTrue((self.task("lib", "1.1").parent / "consumer" / ".git").exists())
        self.end("lib")
        self.assertEqual(
            [Path(line).resolve() for line in log.read_text().splitlines()],
            [self.task("lib", "1.1"), feature / "lib"],
        )
        self.assertFalse(feature.exists())
        self.assertFalse((self.ws / ".tasks" / "chore-epicycle").exists())
        listed = git("worktree", "list", "--porcelain", cwd=self.primary)
        self.assertNotIn("chore-epicycle", listed)
        self.assertEqual(
            git("branch", "--list", "chore/epicycle", "task/*", cwd=self.ws / "main" / "lib"), ""
        )

    def test_epc_setup_end_refuses_a_task_folder_holding_another_branch_and_keeps_that_branch(
        self,
    ) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib"))
        task = self.task("lib", "1.1")
        git("switch", "-q", "-c", "feat/precious", cwd=task)
        (task / "precious.txt").write_text("precious\n")
        git("add", "precious.txt", cwd=task)
        git("commit", "-q", "--no-verify", "-m", "feat: keep it", cwd=task)
        head = git("rev-parse", "HEAD", cwd=task)
        result = self.end("lib", ok=False)
        self.assertEqual(
            result.stderr,
            f"epc setup: {task} has feat/precious checked out in place of "
            f"task/chore/epicycle/lib-1.1; run `git -C {task} switch "
            "task/chore/epicycle/lib-1.1`, then `epc setup --end lib`\n",
        )
        self.assertEqual(
            git("rev-parse", "refs/heads/feat/precious", cwd=self.ws / "main" / "lib"), head
        )
        self.assertTrue(task.exists())
        self.assertNotIn("adoption ended", self.issue()["body"])

    def test_epc_setup_end_refuses_a_feature_worktree_holding_another_branch_naming_the_users_switch_back(
        self,
    ) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib"))
        feature = self.ws / "chore-epicycle" / "lib"
        git("switch", "-q", "-c", "feat/precious", cwd=feature)
        result = self.end("lib", ok=False)
        self.assertIn(
            f"epc setup: {feature} has feat/precious checked out in place of chore/epicycle; the user "
            f"runs `git -C {feature} switch chore/epicycle`; then run `epc setup --end lib`\n",
            result.stderr,
        )
        self.assertTrue(feature.exists())

    def test_epc_setup_end_closes_the_repos_open_adoption_pr_and_strikes_its_task_line(
        self,
    ) -> None:
        self.landed("lib", "web")
        writes = len(self.host.writes)
        result = self.end("web")
        self.assertEqual(self.pulls("alice/web")[0]["state"], "closed")
        self.assertIsNone(self.pulls("alice/web")[0]["merged_at"])
        self.assertIn(
            "- ~~web#1.1 Adopt the epicycle workflow~~: Cancelled: adoption ended\n",
            self.issue("alice/web")["body"],
        )
        paths = [path for path, _ in self.host.writes[writes:]]
        self.assertLess(
            paths.index("/repos/alice/web/pulls/2"), paths.index("/repos/alice/web/issues/1")
        )
        self.assertIn(f"closed web's PR {self.WEB}\n", result.stdout)
        self.assertEqual(self.pulls("alice/lib")[0]["state"], "open")

    def test_epc_setup_end_of_a_repo_whose_pr_is_closed_or_absent_closes_none(self) -> None:
        self.adoptable("lib", "web", "app")
        self.apply(adopting("lib,web,app"))
        self.finish("lib#1.1")
        self.finish("web#1.1")
        self.close("web", 2)
        writes = len(self.host.writes)
        for name in ("web", "app"):
            with self.subTest(repo=name):
                result = self.end(name)
                self.assertIn(f"ended {name}'s adoption; {name} stays unmanaged\n", result.stdout)
                self.assertNotIn(f"closed {name}'s PR", result.stdout)
        self.assertEqual([path for path, _ in self.host.writes[writes:] if "/pulls" in path], [])

    def test_epc_setup_end_of_a_repo_at_its_task_commit_removes_its_worktrees_and_branches_and_names_no_branch_deletion(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        self.apply(adopting("lib,web"))
        web = self.ws / "main" / "web"
        self.assertNotEqual(git("branch", "--list", "task/*", cwd=web), "")
        result = self.end("web")
        self.assertFalse(self.task("web", "1.1").exists())
        self.assertFalse((self.ws / "chore-epicycle" / "web").exists())
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")
        self.assertNotIn("delete", result.stdout)
        self.assertNotIn("action items:", result.stdout)
        self.assertEqual(self.pulls("alice/web"), [])

    def test_epc_setup_end_prints_the_users_command_deleting_the_remote_branch_where_origin_holds_it(
        self,
    ) -> None:
        self.landed("lib", "web")
        result = self.end("web")
        web = self.ws / "main" / "web"
        self.assertEqual(
            self.items(result, "user"),
            [f"run `git -C {web} push --no-verify origin --delete chore/epicycle`"],
        )

    def test_epc_setup_end_strikes_each_adoption_tasks_line_as_cancelled_adoption_ended(
        self,
    ) -> None:
        self.landed("lib", "web")
        self.start_fix("web", "Fix web's checks")
        self.close("web", 2)
        self.end("web")
        lines = [line for line in self.issue("alice/web")["body"].splitlines() if "web#1." in line]
        self.assertEqual(
            lines,
            [
                "- ~~web#1.1 Adopt the epicycle workflow~~: Cancelled: adoption ended",
                "- ~~web#1.2 Fix web's checks~~: Cancelled: adoption ended",
            ],
        )

    def test_epc_setup_end_removes_the_ended_repos_fix_task_worktree_its_peers_and_its_branch_and_epc_sync_then_removes_the_merged_feature_folder(
        self,
    ) -> None:
        self.landed("lib", "web")
        self.start_fix("web", "Fix web's checks")
        fix = self.task("web", "1.2").parent
        self.assertTrue((fix / "lib" / ".git").exists())
        self.close("web", 2)
        result = self.end("web")
        web, lib = self.ws / "main" / "web", self.ws / "main" / "lib"
        self.assertIn(
            "struck web's task line and that of its fix task web#1.2 on "
            "https://github.com/alice/web/issues/1: Cancelled: adoption ended\n",
            result.stdout,
        )
        self.assertIn(
            "- ~~web#1.2 Fix web's checks~~: Cancelled: adoption ended",
            self.issue("alice/web")["body"],
        )
        self.assertFalse(fix.exists())
        for checkout in (web, lib):
            self.assertNotIn(str(fix), git("worktree", "list", "--porcelain", cwd=checkout))
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")
        git("update-ref", "-d", "refs/heads/chore/epicycle", cwd=self.github / "alice" / "web.git")
        self.merge("lib", 2)
        result = self.apply(adopting("lib", lib="true"))
        self.assertIn("run: epc sync", self.ran(result))
        self.assertFalse((self.ws / "chore-epicycle").exists())
        self.assertFalse((self.ws / ".tasks" / "chore-epicycle").exists())
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=lib), "")

    def test_epc_setup_end_rerun_after_a_fix_task_peers_teardown_failed_removes_that_folder(
        self,
    ) -> None:
        self.landed("lib", "web")
        self.start_fix("web", "Fix web's checks")
        fix = self.task("web", "1.2").parent
        flag = self.dir / "teardown-fails"
        flag.write_text("")
        peer = fix / "lib" / "epicycle.json"
        data = json.loads(peer.read_text())
        data["checkout"] = {"teardown": f"test ! -e {flag}"}
        peer.write_text(json.dumps(data))
        self.close("web", 2)
        result = self.end("web", ok=False)
        self.assertIn("then run `epc setup --end web` again", result.stderr)
        self.assertTrue((fix / "web").exists())
        self.assertTrue((fix / "lib").exists())
        flag.unlink()
        result = self.end("web")
        self.assertIn("ended web's adoption; web stays unmanaged", result.stdout)
        self.assertFalse(fix.exists())
        for name in ("web", "lib"):
            self.assertNotIn(
                str(fix), git("worktree", "list", "--porcelain", cwd=self.ws / "main" / name)
            )
        self.assertEqual(
            git("branch", "--list", "chore/epicycle", "task/*", cwd=self.ws / "main" / "web"), ""
        )

    def test_epc_setup_end_rerun_after_a_fix_task_branchs_deletion_failed_deletes_that_branch(
        self,
    ) -> None:
        self.landed("lib", "web")
        self.start_fix("web", "Fix web's checks")
        web = self.ws / "main" / "web"
        lock = web / ".git" / "refs" / "heads" / "task" / "chore" / "epicycle" / "web-1.2.lock"
        lock.write_text("")
        self.close("web", 2)
        self.end("web", ok=False)
        self.assertFalse(self.task("web", "1.2").parent.exists())
        self.assertEqual(git("branch", "--list", "task/*", cwd=web), "task/chore/epicycle/web-1.2")
        lock.unlink()
        result = self.end("web")
        self.assertIn("ended web's adoption; web stays unmanaged", result.stdout)
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")

    def test_epc_setup_end_names_only_the_fix_task_lines_it_struck(self) -> None:
        self.landed("lib", "web")
        self.start_fix("web", "Fix web's checks")
        web = self.ws / "main" / "web"
        for task in (worktree.MERGE_TASK, "1.4"):
            git(
                "worktree",
                "add",
                "-q",
                "-b",
                f"task/chore/epicycle/{self.task('web', task).parent.name}",
                str(self.task("web", task)),
                "chore/epicycle",
                cwd=web,
            )
        self.close("web", 2)
        result = self.end("web")
        self.assertIn(
            "struck web's task line and that of its fix task web#1.2 on "
            "https://github.com/alice/web/issues/1: Cancelled: adoption ended\n",
            result.stdout,
        )
        self.assertNotIn("1.4", self.issue("alice/web")["body"])
        for task in (worktree.MERGE_TASK, "1.4"):
            self.assertFalse(self.task("web", task).parent.exists())
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")

    def test_epc_setup_end_refuses_a_fix_task_worktree_of_the_ended_repo_holding_another_branch(
        self,
    ) -> None:
        self.landed("lib", "web")
        self.start_fix("web", "Fix web's checks")
        fix = self.task("web", "1.2")
        git("switch", "-q", "-c", "feat/precious", cwd=fix)
        self.close("web", 2)
        result = self.end("web", ok=False)
        self.assertEqual(
            result.stderr,
            f"epc setup: {fix} has feat/precious checked out in place of "
            f"task/chore/epicycle/web-1.2; run `git -C {fix} switch "
            "task/chore/epicycle/web-1.2`, then `epc setup --end web`\n",
        )
        self.assertTrue(fix.exists())
        self.assertNotIn("adoption ended", self.issue("alice/web")["body"])
        self.assertNotEqual(
            git("branch", "--list", "task/chore/epicycle/web-1.2", cwd=self.ws / "main" / "web"), ""
        )

    def test_epc_setup_apply_rerun_after_end_keeps_the_other_repos_adoption(self) -> None:
        self.ended()
        result = self.apply(adopting("lib", lib="true"))
        self.assertIn("- [x] lib#1.1 Adopt the epicycle workflow: ", self.issue()["body"])
        self.assertEqual(self.issue()["state"], "open")
        self.assertEqual(self.items(result, "user"), [])
        self.assertNotIn(self.WEB, result.stdout)
        self.assertEqual(self.last(result), f"Next, {setup.DELIVER}")

    def test_epc_setup_end_reads_no_stdin(self) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib"))
        result = feed(EPC, "setup", "--end", "lib", cwd=self.ws, env=self.env, answers="no JSON")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ended lib's adoption; lib stays unmanaged\n", result.stdout)

    def test_epc_setup_end_reports_that_the_repo_stays_unmanaged(self) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib"))
        result = self.end("lib")
        self.assertIn("ended lib's adoption; lib stays unmanaged", result.stdout.splitlines())

    def test_epc_setup_end_refuses_plan_and_apply_beside_it(self) -> None:
        for mode in ("--plan", "--apply"):
            with self.subTest(mode=mode):
                result = self.run_setup(mode, "--end", "lib", answers={})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("not allowed with argument", result.stderr)

    def test_epc_setup_apply_adopting_an_ended_repo_opens_a_new_issue(self) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib"))
        result = self.end("lib")
        self.assertEqual(
            (self.issue()["state"], self.issue()["state_reason"]), ("closed", "not_planned")
        )
        self.assertEqual(self.last(result), "Next, run `epc setup`")
        self.assertFalse(self.task("lib", "1.1").exists())
        self.assertEqual(
            git("branch", "--list", "chore/epicycle", "task/*", cwd=self.ws / "main" / "lib"), ""
        )
        result = self.apply(adopting("lib"))
        self.assertIn(
            "opened lib's adoption issue https://github.com/alice/lib/issues/2\n", result.stdout
        )
        self.assertEqual(self.issue(number=2)["state"], "open")
        self.assertTrue((self.task("lib", "2.1") / ".git").exists())

    def test_epc_setup_apply_adopting_an_ended_repo_stops_at_the_deletion_item_while_origin_holds_chore_epicycle_and_opens_a_new_issue_once_the_branch_is_gone(
        self,
    ) -> None:
        self.landed("lib")
        self.close("lib", 2)
        self.end("lib")
        lib = self.ws / "main" / "lib"
        self.assertEqual(git("branch", "--list", "-r", "origin/chore/epicycle", cwd=lib), "")
        item = f"run `git -C {lib} push --no-verify origin --delete chore/epicycle`"
        deletion = "the user deletes the remote branch chore/epicycle of lib"
        out = self.plan(adopting("lib")).splitlines()
        self.assertEqual(
            out[out.index("the plan:") + 1], f"  first, the user runs{item.removeprefix('run')}"
        )
        self.assertEqual(
            out[-4], f"Show the user this plan; once they confirm and {deletion}, run:"
        )
        self.assertIn(
            "  lib: task worktree, epc install; committed; no check: the agent proposes one on its PR",
            out,
        )
        self.assertNotIn("alice/lib#2", "\n".join(out))
        before = snapshot(self.ws)
        result = self.apply(adopting("lib"))
        self.assertIn(
            "lib: origin holds chore/epicycle from an earlier adoption; stopped before opening its adoption issue\n",
            result.stdout,
        )
        self.assertEqual(self.items(result, "user"), [item])
        self.assertEqual(self.last(result), f"Next, once {deletion}, run {AGAIN}")
        self.assertEqual(self.ran(result), [])
        self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(
            [
                entry["state"]
                for entry in self.host.issues["alice/lib"].values()
                if entry["title"] == setup.ISSUE_TITLE
            ],
            ["closed"],
        )
        run(
            "git",
            "push",
            "-q",
            "--no-verify",
            "origin",
            "--delete",
            "chore/epicycle",
            cwd=lib,
            env=self.env,
        )
        result = self.apply(adopting("lib"))
        self.assertIn(
            "opened lib's adoption issue https://github.com/alice/lib/issues/3\n", result.stdout
        )
        self.assertEqual(self.last(result), f"Next, {setup.REVIEW_DELIVER}")
        self.finish("lib#3.1")
        result = self.apply(adopting("lib"))
        self.assertIn(
            "  lib (https://github.com/alice/lib.git): PR https://github.com/alice/lib/pull/4 open; adoption "
            "issue https://github.com/alice/lib/issues/3\n",
            result.stdout,
        )
        self.assertEqual(
            [(pull["number"], pull["state"], pull["draft"]) for pull in self.pulls("alice/lib")],
            [(2, "closed", True), (4, "open", True)],
        )

    def without_feature_branch(self, name: str) -> None:
        primary = self.ws / "main" / name
        git("worktree", "remove", "--force", self.ws / "chore-epicycle" / name, cwd=primary)
        git("branch", "-q", "-D", "chore/epicycle", cwd=primary)

    def test_epc_setup_plan_and_apply_for_an_open_adoptions_repo_with_no_pr_whose_origin_holds_chore_epicycle_name_the_deletion_item(
        self,
    ) -> None:
        self.landed("lib")
        self.without_feature_branch("lib")
        del self.host.pulls["alice/lib"][2]
        lib = self.ws / "main" / "lib"
        item = f"run `git -C {lib} push --no-verify origin --delete chore/epicycle`"
        out = self.plan(adopting("lib")).splitlines()
        self.assertEqual(
            out[out.index("the plan:") + 1], f"  first, the user runs{item.removeprefix('run')}"
        )
        result = self.apply(adopting("lib"))
        self.assertIn(
            "lib: origin holds chore/epicycle from an earlier adoption; stopped before its first step\n",
            result.stdout,
        )
        self.assertEqual(self.items(result, "user"), [item])
        self.assertEqual(self.ran(result), [])

    def test_epc_setup_plain_plan_and_apply_with_a_landed_repo_whose_prs_github_leaves_unread_stop_naming_it_running_nothing(
        self,
    ) -> None:
        self.landed("lib")
        self.host.deny("/repos/alice/lib/pulls", 500, "down")
        for args, answers in (
            ([], None),
            (["--plan"], adopting("lib")),
            (["--apply"], adopting("lib")),
        ):
            with self.subTest(args=args):
                result = self.stopped(*args, answers=answers)
                self.assertRegex(
                    result.stderr,
                    r"\Aepc setup: lib's PRs are unread on GitHub: 500 [^\n]*; run `epc "
                    r"setup` again once GitHub answers\n\Z",
                )
                self.assertIn("its PRs are unread on GitHub: 500 ", result.stdout)
                self.assertEqual(self.ran(result), [])

    def test_epc_setup_apply_stops_where_a_repos_adoption_issues_go_unread_after_doctors_fix_opening_no_second_issue(
        self,
    ) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib"))
        (self.ws / "AGENTS.md").write_text("# Workspace\n")
        self.host.deny("/repos/alice/lib/issues", 500, "down", after=1)
        result = self.apply(adopting("lib"), ok=False)
        self.assertIn("run: epc install", self.ran(result))
        self.assertRegex(result.stderr, UNREAD)
        self.assertEqual(list(self.host.issues["alice/lib"]), [1])
        self.assertEqual(
            git(
                "branch",
                "--list",
                "--format=%(refname:short)",
                "task/*",
                cwd=self.ws / "main" / "lib",
            ),
            "task/chore/epicycle/lib-1.1",
        )

    def test_epc_setup_apply_after_a_repos_pr_merged_runs_epc_sync_and_finds_the_merge_closed_its_adoption_issue(
        self,
    ) -> None:
        self.landed("lib", "web")
        self.merge("lib", 2)
        result = self.apply(adopting("lib,web"))
        self.assertEqual(self.ran(result), ["run: epc sync"])
        self.assertTrue((self.ws / "main" / "lib" / "epicycle.json").is_file())
        self.assertEqual(
            (self.issue()["state"], self.issue()["state_reason"]), ("closed", "completed")
        )
        self.assertEqual(self.issue("alice/web")["state"], "open")
        self.assertEqual(self.last(result), f"Next, {setup.DELIVER}")

    def test_epc_setup_apply_with_a_merged_repo_stops_before_epc_sync_while_a_set_up_repo_holds_two_adoption_issues(
        self,
    ) -> None:
        self.landed("lib", "web")
        self.merge("lib", 2)
        self.apply(adopting("lib,web"))
        self.host.answers["/repos/alice/lib"].update(ADMIN_READ)
        for number in (5, 6):
            self.adoption("lib", number, status="0123456789ab")
        self.merge("web", 2)
        result = self.stopped("--apply", answers=adopting("web"))
        self.assertEqual((result.stderr, self.ran(result)), (SEVERAL, []))
        self.assertFalse((self.ws / "main" / "web" / "epicycle.json").exists())

    def test_epc_setup_end_of_a_repo_whose_adoption_pr_merged_refuses_in_one_line_changing_nothing(
        self,
    ) -> None:
        self.landed("lib", "web")
        self.merge("lib", 2)
        for synced in (False, True):
            with self.subTest(synced=synced):
                if synced:
                    self.apply(adopting("lib,web"))
                before, body, writes = (
                    snapshot(self.ws),
                    self.issue()["body"],
                    len(self.host.writes),
                )
                result = self.end("lib", ok=False)
                self.assertEqual(
                    result.stderr,
                    "epc setup: --end lib: lib's adoption PR merged; nothing to end\n",
                )
                self.assertEqual(result.stdout, "")
                self.assertEqual(snapshot(self.ws), before)
                self.assertEqual((self.issue()["body"], changes(self.host, writes)), (body, []))

    def test_epc_setup_after_one_repo_merged_and_the_other_ended_prints_nothing_to_do(self) -> None:
        self.landed("lib", "web")
        self.merge("lib", 2)
        self.apply(adopting("lib,web"))
        self.end("web")
        self.host.answers["/repos/alice/lib"].update(ADMIN_READ)
        out = self.setup()
        self.assertNotIn("adoption issue", out)
        self.assertEqual(
            self.questions(out)[0][3:],
            "Adopt the epicycle workflow in web, or leave it unmanaged. "
            "Default: adopt ({}). Key: repos.web.adopt",
        )
        self.assertEqual(self.last(self.apply({"repos": {"web": {"adopt": False}}})), READY)

    def test_epc_setup_plan_names_a_committed_task_without_a_check_and_the_agents_proposal(
        self,
    ) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib"))
        self.assertIn(
            "\n  lib: task committed; no check: the agent proposes one on its PR\n",
            self.plan(adopting("lib")),
        )

    def test_epc_setup_closes_a_plan_with_nothing_yet_run_with_the_confirm_line_and_once_each_task_is_committed_with_the_deliver_skills_step_alone(
        self,
    ) -> None:
        self.adoptable("lib")
        self.assertEqual(self.plan(adopting("lib")).splitlines()[-4], PLAN_CLOSING)
        self.apply(adopting("lib", lib="true"))
        for args, answers in ((["--plan"], {}), ([], None)):
            with self.subTest(args=args):
                out = self.setup(*args, answers=answers)
                self.assertEqual(self.questions(out), [])
                self.assertEqual(out.splitlines()[-1], f"Next, {setup.REVIEW_DELIVER}")
                self.assertNotIn(PLAN_CLOSING, out)


class RefusedWriteTest(AdoptTestCase):
    def test_epc_setup_apply_with_the_issues_creation_refused_prints_one_line_naming_the_rerun_and_a_410_names_turning_on_issues(
        self,
    ) -> None:
        self.adoptable("lib")
        self.host.refuse("/repos/alice/lib/issues", 500)
        result = self.apply(adopting("lib"), ok=False)
        self.assertRegex(
            result.stderr,
            r"\Aepc setup: the adoption issue of alice/lib went unwritten: 500 [^\n]*; "
            r"run `epc setup --apply` with the same JSON on stdin\n\Z",
        )
        self.host.refuse("/repos/alice/lib/issues", 410)
        result = self.apply(adopting("lib"), ok=False)
        self.assertRegex(
            result.stderr,
            r"\Aepc setup: the adoption issue of alice/lib went unwritten: 410 [^\n]*; "
            r"turn on Issues in alice/lib's settings, then run `epc setup --apply` with "
            r"the same JSON on stdin\n\Z",
        )
        self.assertNotIn("alice/lib", self.host.issues)
        self.host.refuse("/repos/alice/lib/issues", None)
        self.apply(adopting("lib"))
        self.assertEqual(self.issue()["title"], setup.ISSUE_TITLE)

    def test_epc_setup_apply_with_a_host_read_failing_prints_one_line_naming_the_rerun(
        self,
    ) -> None:
        self.adoptable("lib")
        self.apply(adopting("lib"))
        self.host.after_read(
            "/repos/alice/lib/issues/1", lambda: self.host.deny("/repos/alice/lib/issues/1", 500)
        )
        result = self.apply(adopting("lib"), ok=False)
        self.assertRegex(
            result.stderr,
            r"\Aepc setup: 500 [^\n]*/repos/alice/lib/issues/1; "
            r"run `epc setup --apply` with the same JSON on stdin\n\Z",
        )

    def test_epc_setup_end_with_the_issues_edit_refused_prints_one_line_naming_the_rerun(
        self,
    ) -> None:
        self.adoptable("lib", "web")
        self.apply(adopting("lib,web"))
        self.host.refuse("/repos/alice/web/issues/1", 500)
        result = self.end("web", ok=False)
        self.assertRegex(
            result.stderr,
            r"\Aepc setup: the striking of web's task line on https://github.com/alice/web/issues/1 "
            r"went unwritten: 500 [^\n]*; run `epc setup --end web` again\n\Z",
        )
        self.assertTrue(self.task("web", "1.1").exists())
        self.host.refuse("/repos/alice/web/issues/1", None)
        self.end("web")
        self.assertIn(
            "- ~~web#1.1 Adopt the epicycle workflow~~: Cancelled: adoption ended\n",
            self.issue("alice/web")["body"],
        )

    def test_epc_setup_end_with_the_prs_closing_refused_prints_one_line_naming_the_rerun_the_lines_unstruck(
        self,
    ) -> None:
        self.landed_pair()
        self.host.refuse("/repos/alice/web/pulls/2", 500)
        result = self.end("web", ok=False)
        self.assertRegex(
            result.stderr,
            r"\Aepc setup: the closing of web's PR https://github.com/alice/web/pull/2 "
            r"went unwritten: 500 [^\n]*; run `epc setup --end web` again\n\Z",
        )
        self.assertNotIn("adoption ended", self.issue("alice/web")["body"])
        self.assertEqual(self.host.pulls["alice/web"][2]["state"], "open")
        self.assertTrue((self.ws / "chore-epicycle" / "web").exists())

    def test_epc_setup_end_of_a_repo_whose_prs_went_unread_prints_one_line_naming_the_reason_and_the_rerun_and_writes_nothing(
        self,
    ) -> None:
        self.landed_pair()
        self.host.deny("/repos/alice/web/pulls", 500)
        writes, before = len(self.host.writes), snapshot(self.ws)
        result = self.end("web", ok=False)
        self.assertRegex(
            result.stderr,
            r"\Aepc setup: web's PRs are unread on GitHub: 500 [^\n]*; "
            r"run `epc setup` again once GitHub answers\n\Z",
        )
        self.assertEqual(changes(self.host, writes), [])
        self.assertEqual(snapshot(self.ws), before)

    def landed_pair(self) -> None:
        self.adoptable("lib", "web")
        self.apply(adopting("lib,web"))
        self.finish("lib#1.1")
        self.finish("web#1.1")

    def test_epc_setup_end_rerun_after_a_refused_step_completes_it(self) -> None:
        self.landed_pair()
        for path in ("/repos/alice/web/pulls/2", "/repos/alice/web/issues/1"):
            with self.subTest(refused=path):
                self.host.refuse(path, 500)
                self.end("web", ok=False)
                self.host.refuse(path, None)
        self.assertEqual(self.host.pulls["alice/web"][2]["state"], "closed")
        self.assertNotIn("adoption ended", self.issue("alice/web")["body"])
        result = self.end("web")
        self.assertIn("ended web's adoption; web stays unmanaged\n", result.stdout)
        self.assertIn(
            "- ~~web#1.1 Adopt the epicycle workflow~~: Cancelled: adoption ended\n",
            self.issue("alice/web")["body"],
        )
        self.assertFalse((self.ws / "chore-epicycle" / "web").exists())
        self.assertEqual(
            git("branch", "--list", "chore/epicycle", "task/*", cwd=self.ws / "main" / "web"), ""
        )


class DoctorLineTest(unittest.TestCase):
    def test_each_doctor_line_setup_reads_matches_its_pattern(self) -> None:
        github = provider.PROVIDERS[0]
        root = Path(tempfile.mkdtemp(dir=TMP))
        (root / "epicycle.json").write_text(json.dumps({"repos": {}}))
        (root / ".epicycle" / "v0.1.0").mkdir(parents=True)
        differs, unread, _ = github.repo_fields(
            "alice/app",
            {"allow_merge_commit": False, "allow_squash_merge": 1},
            github.REPO_SETTINGS[:2],
        )
        found = types.SimpleNamespace(differs=tuple(differs), unread=tuple(unread))
        ws = layout.Workspace(root, {"app": {"remotes": {"origin": GITHUB_URL}}}, "v0.9.0", None)
        with mock.patch.object(doctor, "repo_settings", return_value=(None, "alice/app", found)):
            settings = doctor.settings_lines(ws, "app", "main/app", {})
        with mock.patch.object(
            layout, "moved_worktrees", return_value=[(root / "feat-x" / "app", "/elsewhere")]
        ):
            moved = doctor.moved_worktrees(ws, "app", "main/app")
        stale = types.SimpleNamespace(stale=("CLAUDE.md, which differs",), notes=())
        with (
            mock.patch.object(doctor, "workspace_pin_problems", return_value=([], root)),
            mock.patch.object(
                doctor.harness, "Harness", return_value=mock.Mock(write=lambda: stale)
            ),
        ):
            harness = [
                line
                for line in doctor.workspace_doctor(layout.Workspace(root, {}, "v0.9.0", None))[0]
                if line.startswith("the harness's")
            ]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            doctor.report(["a problem"], ["a notice"], "v0.9.0")
            doctor.report([], [], "v0.9.0")
        lines = {
            "prefix": out.getvalue().splitlines() + err.getvalue().splitlines(),
            "failed": [err.getvalue().splitlines()[-1].removeprefix("epc doctor: ")],
            "ok": [out.getvalue().splitlines()[-1]],
            "sync": doctor.unused_versions(layout.Workspace(root, {}, "v0.9.0", None)) + moved,
            "install": doctor.workspace_pin_problems(layout.Workspace(root, {}, None, None))[0]
            + harness,
            "differs": settings[:1],
            "unread": settings[1:]
            + doctor.settings_lines(ws, "app", "main/app", {github.name: "no token"}),
            "admin": settings[1:],
            "no check": [f"main/app: {config.no_check('app', Path('main/app'))}"],
            "no note": [f"main/app: {doctor.no_note(ws, 'app')}"],
            "not installed": [f"main/app: {agent.not_installed('agents', 'alice/app')}"],
            "secret": [
                f"main/app: {line}"
                for line in (
                    github.secret_line("alice/app", "main", "TOKEN"),
                    github.secret_line("alice/app", "main", "TOKEN", "staging"),
                )
            ],
        }
        self.assertEqual(set(lines), set(setup.DOCTOR))
        self.assertEqual((len(lines["sync"]), len(lines["install"])), (2, 2))
        for name, found in lines.items():
            with self.subTest(pattern=name):
                self.assertTrue(found)
                for line in found:
                    self.assertTrue(setup.DOCTOR[name].search(line), line)


if __name__ == "__main__":
    unittest.main()
