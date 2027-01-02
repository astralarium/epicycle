"""The kit's hooks: their entries in a clone's git config, and what they refuse."""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from base64 import b64encode
from collections.abc import Mapping
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from typing import NamedTuple
from typing import Optional
from unittest import mock

import kit
from cases import WorktreeTestCase
from hoststub import HOOKLESS
from kit import ROOT
from kit import on_terminal
from kit import restricted_path

from epicycle import config as kit_config
from epicycle import hooks as kit_hooks
from epicycle import workspace
from epicycle.git import Failure

ENV = dict(kit.ENV)

# Logs the checkout it runs in to the worktree's git dir.
# Fails under KIT_TEST_CHECK_FAIL; waits up to 20 s for the file KIT_TEST_CHECK_WAIT names,
# to hold a commit open.
CHECK = (
    'pwd -P >>"$(git rev-parse --absolute-git-dir)/check.log"; i=0; '
    'while [ -n "${KIT_TEST_CHECK_WAIT:-}" ] && [ ! -e "$KIT_TEST_CHECK_WAIT" ] && [ $i -lt 400 ]; '
    'do sleep 0.05; i=$((i + 1)); done; test -z "${KIT_TEST_CHECK_FAIL:-}"'
)
# Runs the installed epc, whose own kit is this checkout.
EPC = f"""#!/bin/sh
PYTHONPATH="{ROOT / "lib"}" exec "{sys.executable}" -B -P -c \\
    'import sys; from epicycle import launch; sys.exit(launch())' "$@"
"""


def config(**changes: object) -> dict[str, object]:
    """A change to None leaves its field out."""
    data = {"check": {"commit": CHECK}, **changes}
    return {k: v for k, v in data.items() if v is not None}


def run(
    *args: object,
    cwd: str | Path,
    env: Mapping[str, str],
    check: bool = True,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(a) for a in args], cwd=cwd, env=env, capture_output=True, text=True, input=input
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"{' '.join(map(str, args))} exited {result.returncode} in {cwd}:\n"
            f"{result.stdout}{result.stderr}"
        )
    return result


def git(
    *args: object, cwd: str | Path, env: Mapping[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return run("git", *args, cwd=cwd, env=env or ENV, check=check)


def app(base: Path, data: Mapping[str, object] | None, branch: str = "main", *init: str) -> Path:
    """The primary checkout app of a workspace at base/ws, holding the kit's hooks and one commit;
    None for data leaves epicycle.json out."""
    ws = base / "ws"
    checkout = ws / "main" / "app"
    checkout.mkdir(parents=True)
    (ws / "epicycle.json").write_text(json.dumps({"repos": {"app": {}}}))
    git("init", "-q", "-b", branch, *init, checkout, cwd=ws)
    if data is not None:
        (checkout / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        git("add", "-A", cwd=checkout)
    git("commit", "-q", "--allow-empty", "-m", "chore: start", cwd=checkout)
    kit_hooks.write_entries(checkout)
    return checkout


# Runs argv[1:] with its stdin, a terminal, as its controlling terminal.
ON_ITS_TERMINAL = """import fcntl, os, sys, termios
os.setsid()
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
os.execvp(sys.argv[1], sys.argv[1:])"""


def password_server(case: unittest.TestCase, remote: Path) -> str:
    """The URL of remote served over HTTP to user with password secret, until case ends."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            if self.headers["Authorization"] != f"Basic {b64encode(b'user:secret').decode()}":
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="git"')
                self.end_headers()
                return
            path, _, query = self.path.partition("?")
            body = self.rfile.read(int(self.headers["Content-Length"] or 0))
            cgi = dict(
                ENV,
                GIT_PROJECT_ROOT=str(remote.parent),
                GIT_HTTP_EXPORT_ALL="1",
                REMOTE_USER="user",
                REQUEST_METHOD=self.command,
                PATH_INFO=path,
                QUERY_STRING=query,
                CONTENT_TYPE=self.headers["Content-Type"] or "",
                CONTENT_LENGTH=str(len(body)),
                HTTP_CONTENT_ENCODING=self.headers["Content-Encoding"] or "",
                HTTP_GIT_PROTOCOL=self.headers["Git-Protocol"] or "",
            )
            out = subprocess.run(
                ["git", "http-backend"], env=cgi, input=body, capture_output=True, check=True
            ).stdout
            head, _, answer = out.partition(b"\r\n\r\n")
            headers = dict(line.split(": ", 1) for line in head.decode().splitlines())
            self.send_response(int(headers.pop("Status", "200").split()[0]))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(answer)

        do_POST = do_GET

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    case.addCleanup(server.server_close)
    case.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}/{remote.name}"


# setUpModule's folder.
TMP: Path


def setUpModule() -> None:
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-hooks.")).resolve()
    (TMP / "bin").mkdir()
    (TMP / "bin" / "epc").write_text(EPC)
    (TMP / "bin" / "epc").chmod(0o755)
    ENV["PATH"] = f"{TMP / 'bin'}{os.pathsep}{ENV.get('PATH', os.defpath)}"


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class HookCase(NamedTuple):
    """The sentence's first word names the hook it exercises."""

    sentence: str
    # Steps from a checkout on main holding the kit commit: git arguments.
    state: Sequence[list[str]]
    args: list[str]
    # The refusal's stderr text up to a `:`, opening with the hook's name; None for success.
    refusal: Optional[str]
    # The bare remote's default branch.
    remote_head: str = "main"
    # Variables for the command.
    env: tuple[tuple[str, str], ...] = ()


COMMIT = ["commit", "-q", "--allow-empty", "-m", "chore: x"]
BASE = [["commit", "-q", "--allow-empty", "-m", "chore: base"]]
# BASE with main on the remote, pushed past the hooks.
MAIN_PUSHED = [*BASE, [*HOOKLESS, "push", "-q", "origin", "main"]]
MAIN_AHEAD = [*MAIN_PUSHED, COMMIT]
FEATURE = [
    *MAIN_PUSHED,
    ["switch", "-q", "-c", "epic/01-data"],
    ["commit", "-q", "--allow-empty", "-m", "feat: y"],
]
PUSHED = [*FEATURE, ["push", "-q", "-u", "origin", "epic/01-data"]]
REWRITTEN = [*PUSHED, ["commit", "-q", "--amend", "--allow-empty", "-m", "feat: y2"]]
TAGGED = [*FEATURE, ["tag", "v1"], ["push", "-q", "origin", "v1"]]
ON_FEATURE = [["switch", "-q", "-c", "epic/01-data"]]
FEATURE_PUSH = ["push", "-q", "-u", "origin", "epic/01-data"]
CHECK_FAILS = (("KIT_TEST_CHECK_FAIL", "1"),)
DEFAULT_MAIN = "pre-push: refusing an update of main on origin"
# The local remote HEAD names trunk while the remote's own HEAD names main.
TRUNK_AHEAD = [
    *MAIN_PUSHED,
    ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"],
    ["switch", "-q", "-c", "trunk"],
    COMMIT,
]
# master on a remote whose HEAD names master, pushed past the hooks, with no local remote HEAD.
MASTER_AHEAD = [
    ["switch", "-q", "-c", "master"],
    *BASE,
    [*HOOKLESS, "push", "-q", "origin", "master"],
    COMMIT,
]
# main on the remote; feat/x with a commit, and its task branch checked out with one more.
TASK_BRANCH = "task/feat/x/epicycle-1.1"
ON_TASK = [
    *MAIN_PUSHED,
    ["switch", "-q", "-c", "feat/x"],
    ["commit", "-q", "--allow-empty", "-m", "feat: x"],
    ["switch", "-q", "-c", TASK_BRANCH],
    ["commit", "-q", "--allow-empty", "-m", "feat: task"],
]
TASK_REFUSAL = f"pre-push: refusing refs/heads/{TASK_BRANCH} on origin"
HOOK_CASES = [
    HookCase("pre-commit takes a commit on a feature branch", ON_FEATURE, COMMIT, None),
    HookCase(
        "pre-commit refuses a commit whose check fails",
        ON_FEATURE,
        COMMIT,
        "pre-commit",
        env=CHECK_FAILS,
    ),
    HookCase(
        "pre-push refuses an update of the remote's default branch named by its remote HEAD",
        TRUNK_AHEAD,
        ["push", "-q", "origin", "trunk"],
        "pre-push: refusing an update of trunk on origin",
    ),
    HookCase(
        "pre-push refuses an update of a default branch named master on a remote without a local remote HEAD",
        MASTER_AHEAD,
        ["push", "-q", "origin", "master"],
        "pre-push: refusing an update of master on origin",
        remote_head="master",
    ),
    HookCase(
        "pre-push refuses an update of the remote's default branch",
        MAIN_AHEAD,
        ["push", "-q", "origin", "main"],
        DEFAULT_MAIN,
    ),
    HookCase(
        "pre-push refuses a deletion of the remote's default branch",
        MAIN_PUSHED,
        ["push", "-q", "origin", "--delete", "main"],
        "pre-push",
    ),
    HookCase(
        "pre-push refuses an update of the remote's default branch",
        FEATURE,
        ["push", "-q", "origin", "epic/01-data:main"],
        DEFAULT_MAIN,
    ),
    HookCase(
        "pre-push refuses a push whose remote ref is refs/heads/task/feat/x/epicycle-1.1, from HEAD",
        ON_TASK,
        ["push", "-q", "-u", "origin", "HEAD"],
        TASK_REFUSAL,
    ),
    HookCase(
        "pre-push refuses a push whose remote ref is refs/heads/task/feat/x/epicycle-1.1, from a refspec",
        ON_TASK,
        ["push", "-q", "origin", f"feat/x:refs/heads/{TASK_BRANCH}"],
        TASK_REFUSAL,
    ),
    HookCase(
        "pre-push refuses a push whose remote ref is refs/heads/task/feat/x/epicycle-1.1, from --all",
        ON_TASK,
        ["push", "-q", "--all", "origin"],
        TASK_REFUSAL,
    ),
    HookCase(
        "pre-push passes a push of feat/x beside a local task branch it leaves out",
        ON_TASK,
        ["push", "-q", "-u", "origin", "feat/x"],
        None,
    ),
    HookCase(
        "pre-push passes an update of a feature branch", [*PUSHED, COMMIT], FEATURE_PUSH, None
    ),
    HookCase("pre-push takes a new feature branch", FEATURE, FEATURE_PUSH, None),
    HookCase(
        "pre-push takes a push of main into an empty remote",
        BASE,
        ["push", "-q", "origin", "main"],
        None,
    ),
    HookCase("pre-push takes a fast-forward update", [*PUSHED, COMMIT], ["push", "-q"], None),
    HookCase(
        "pre-push refuses a non-fast-forward update",
        REWRITTEN,
        ["push", "-q", "--force"],
        "pre-push",
    ),
    HookCase(
        "pre-push refuses a non-fast-forward update",
        REWRITTEN,
        ["push", "-q", "origin", "+epic/01-data"],
        "pre-push",
    ),
    HookCase(
        "pre-push refuses a remote branch deletion",
        PUSHED,
        ["push", "-q", "origin", "--delete", "epic/01-data"],
        "pre-push",
    ),
    HookCase(
        "pre-push refuses a remote branch deletion",
        PUSHED,
        ["push", "-q", "origin", ":epic/01-data"],
        "pre-push",
    ),
    HookCase(
        "pre-push refuses the deletion of a tag",
        TAGGED,
        ["push", "-q", "origin", "--delete", "v1"],
        "pre-push",
    ),
    HookCase(
        "pre-push refuses a tag's move to a commit that lacks the tagged one",
        [*TAGGED, ["tag", "-f", "v1", "main"]],
        ["push", "-q", "--force", "origin", "v1"],
        "pre-push",
    ),
]


def wait_for(path: Path, seconds: float = 20) -> bool:
    deadline = time.monotonic() + seconds
    while not path.exists():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def hook_outcome(base: Path, case: HookCase, linked: bool) -> str | None:
    """The failure message of one hook case, or None when it holds.

    linked: the case runs in linked worktree work/ while linked worktree other/ of the repository
    commits, its check held open until the case's command ends.
    """
    base.mkdir()
    env = ENV
    git("init", "-q", "--bare", "-b", case.remote_head, "remote.git", cwd=base)
    try:
        work = app(base, config(), branch="park" if linked else "main")
        if linked:
            primary, work = work, base / "work"
            git("worktree", "add", "-q", "-b", "main", work, cwd=primary)
            git("worktree", "add", "-q", "-b", "other", base / "other", cwd=primary)
        git("remote", "add", "origin", base / "remote.git", cwd=work)
        for step in case.state:
            git(*step, cwd=work, env=env)
    except AssertionError as error:
        return f"FAIL {case.sentence}: state: {error}"

    other = None
    if linked:
        (base / "other" / "other.txt").write_text("other\n")
        git("add", "other.txt", cwd=base / "other")
        other = subprocess.Popen(
            ["git", "commit", "-q", "-m", "feat: commit beside the case"],
            cwd=base / "other",
            env=dict(env, KIT_TEST_CHECK_WAIT=str(base / "go")),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        other_log = (
            Path(git("rev-parse", "--absolute-git-dir", cwd=base / "other").stdout.strip())
            / "check.log"
        )
        if not wait_for(other_log):
            (base / "go").touch()
            return f"FAIL {case.sentence}: the other worktree's check never started:\n{other.communicate()[0]}"

    result = run("git", *case.args, cwd=work, env=dict(env, **dict(case.env)), check=False)
    stderr, command = result.stderr.strip(), f"git {' '.join(case.args)}"
    failure = None
    if case.refusal is None and result.returncode != 0:
        failure = f"FAIL {case.sentence}: expected success, exit {result.returncode}: {command}\n     {stderr}"
    elif case.refusal is not None and (result.returncode == 0 or f"{case.refusal}:" not in stderr):
        failure = (
            f"FAIL {case.sentence}: expected a {case.refusal} refusal, exit {result.returncode}: "
            f"{command}\n     {stderr}"
        )

    if other is not None:
        (base / "go").touch()
        output = other.communicate(timeout=60)[0]
        ran_in = other_log.read_text().split()
        if other.returncode != 0 or ran_in != [str((base / "other").resolve())]:
            failure = (
                (failure + "\n" if failure else "")
                + f"FAIL {case.sentence}: the other worktree's commit exited {other.returncode}, "
                f"its check ran in {ran_in}:\n{output}"
            )
    return failure


class HookCaseTest(unittest.TestCase):
    def outcomes(self, cases: Sequence[HookCase], linked: bool) -> None:
        base = Path(tempfile.mkdtemp(dir=TMP))
        with ThreadPoolExecutor() as pool:
            results = list(
                pool.map(
                    lambda indexed: hook_outcome(base / f"case-{indexed[0]}", indexed[1], linked),
                    enumerate(cases),
                )
            )
        failures = [r for r in results if r]
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_hook_case_holds_in_a_main_checkout(self) -> None:
        self.outcomes(HOOK_CASES, linked=False)

    def test_hook_cases_hold_in_two_linked_worktrees_committing_at_the_same_time(self) -> None:
        sentences = (
            "pre-commit takes a commit on a feature branch",
            "pre-commit refuses a commit whose check fails",
            "pre-push takes a new feature branch",
        )
        cases = [case for case in HOOK_CASES if case.sentence in sentences]
        self.assertEqual(len(cases), len(sentences))
        self.outcomes(cases, linked=True)


class PushRefusalTest(unittest.TestCase):
    def test_a_push_is_refused_naming_the_ref_and_the_way_on(self) -> None:
        new, none = "1" * 40, "0" * 40
        for refs, named in (
            (
                f"refs/heads/{TASK_BRANCH} {new} refs/heads/{TASK_BRANCH} {none}",
                (f"refs/heads/{TASK_BRANCH} on origin", "`epc task finish <task> -m <message>`"),
            ),
            (
                f"refs/heads/main {new} refs/heads/main {none}",
                ("main on origin", "the user", "`--no-verify`"),
            ),
            (
                "refs/heads/feature garbage",
                ("refs/heads/feature garbage",),
            ),
        ):
            with self.subTest(refs=refs):
                refusals = kit_hooks.push_refusals("origin", f"{refs}\n", lambda: "main")
                self.assertEqual(len(refusals), 1, refusals)
                for value in named:
                    self.assertIn(value, refusals[0])

    def test_a_refused_push_names_a_person_the_override_and_an_agent_its_next_step(self) -> None:
        checkout = app(Path(tempfile.mkdtemp(dir=TMP)), None)
        git("commit", "-q", "--allow-empty", "-m", "feat: more", cwd=checkout)
        old, new = git("rev-parse", "HEAD", "HEAD~", cwd=checkout).stdout.split()
        lacked, none = "1" * 40, "0" * 40
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(checkout)

        def unread() -> str:
            raise Failure("git ls-remote: broken")

        def main() -> str:
            return "main"

        override, ask, delete = "`--no-verify`", "ask the user", "ask the user to delete it"
        fetch = "`git fetch origin refs/heads/feat/x`"
        # (the default branch, the line of the push, a person's step, an agent's step)
        for default, refs, persons, agents in (
            (main, f"refs/heads/main {new} refs/heads/main {none}", override, "`epc next`"),
            (unread, f"refs/heads/feat/x {new} refs/heads/feat/x {none}", override, ask),
            (main, f"(delete) {none} refs/heads/main {old}", override, delete),
            (main, f"(delete) {none} refs/heads/feat/x {old}", override, delete),
            (main, f"(delete) {none} refs/heads/task/x {old}", override, delete),
            (main, f"(delete) {none} refs/heads/send/x {old}", override, delete),
            (main, f"refs/heads/feat/x {new} refs/heads/feat/x {old}", override, ask),
            (main, f"refs/heads/feat/x {new} refs/heads/feat/x {lacked}", fetch, fetch),
        ):
            for upstream, named, other in (
                (None, persons, agents),
                (lambda: False, agents, persons),
            ):
                with self.subTest(refs=refs, agent=upstream is not None):
                    (refusal,) = kit_hooks.push_refusals("origin", f"{refs}\n", default, upstream)
                    self.assertIn(named, refusal)
                    for unnamed in {override, ask, fetch, other}:
                        if unnamed not in named:
                            self.assertNotIn(unnamed, refusal)

    def test_a_refused_push_to_a_url_prints_it_without_its_user_part(self) -> None:
        none, sha = "0" * 40, "1" * 40
        for refs in (f"(delete) {none} refs/heads/x {sha}", f"a {sha} refs/heads/task/x {none}"):
            for upstream in (None, lambda: False, lambda: True):
                (refusal,) = kit_hooks.push_refusals(
                    "https://alice:s3cret@example.invalid/a.git", refs, lambda: "main", upstream
                )
                self.assertIn("https://example.invalid/a.git", refusal)
                self.assertNotIn("s3cret", refusal)

    def test_an_agents_push_is_refused_where_the_upstream_cannot_be_read(self) -> None:
        line = f"refs/heads/feat/x {'1' * 40} refs/heads/feat/x {'0' * 40}\n"
        unread = mock.Mock(side_effect=Failure("git remote: broken"))
        refusals = kit_hooks.push_refusals("origin", line, lambda: "main", unread)
        self.assertEqual(len(refusals), 1, refusals)
        for value in ("origin", "git remote: broken", "ask the user"):
            self.assertIn(value, refusals[0])


class ConfigTest(unittest.TestCase):
    def refusal(self, **changes: object) -> str:
        with self.assertRaises(kit_config.ConfigError) as raised:
            kit_config.Config(config(**changes))
        return str(raised.exception)

    def test_each_form_of_a_config_names_its_checks(self) -> None:
        forms: tuple[tuple[str, object, tuple[str | None, str | None, str | None]], ...] = (
            ("a command", "make test", (None, "make test", "make test")),
            ("task alone", {"task": "make test"}, (None, "make test", "make test")),
            ("commit alone", {"commit": "make lint"}, ("make lint", None, None)),
            ("feature alone", {"feature": "make all"}, (None, None, "make all")),
            (
                "all three",
                {"commit": "make lint", "task": "make test", "feature": "make all"},
                ("make lint", "make test", "make all"),
            ),
            ("no check", None, (None, None, None)),
        )
        for form, check, held in forms:
            with self.subTest(form):
                loaded = kit_config.Config(config(check=check))
                self.assertEqual(
                    (loaded.check_commit, loaded.check_task, loaded.check_feature), held
                )
                self.assertEqual(loaded.holds_check, check is not None)

    def test_a_check_object_holding_no_command_is_refused(self) -> None:
        for check in ({}, {"task": None}):
            with self.subTest(check=check):
                self.assertIn(
                    "check has no command; add commit, task or feature",
                    self.refusal(check=check),
                )

    def test_a_config_with_an_unknown_check_or_checkout_key_is_refused_naming_the_key_and_its_groups_known_ones(
        self,
    ) -> None:
        self.assertIn(
            "unknown field 'check.skip'; check has commit, task, feature",
            self.refusal(check={"commit": "true", "skip": "*.md"}),
        )
        self.assertIn(
            "unknown field 'checkout.clean'; checkout has setup, teardown, prune",
            self.refusal(checkout={"setup": "true", "clean": "true"}),
        )
        loaded = kit_config.Config(config(checkout={"setup": "a", "teardown": "b", "prune": "c"}))
        self.assertEqual(loaded.checkout, {"setup": "a", "teardown": "b", "prune": "c"})

    def test_a_config_with_an_unknown_top_level_field_is_refused_naming_it(self) -> None:
        self.assertIn(
            "unknown field 'gates'; epicycle.json has minimum_version, check, checkout",
            self.refusal(gates="true"),
        )
        kit_config.Config(config(checkout={"setup": "true"}))


class HookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))

    def remote(self, checkout: Path) -> Path:
        remote = self.dir / "remote.git"
        git("init", "-q", "--bare", "-b", "main", remote, cwd=self.dir)
        git("remote", "add", "origin", remote, cwd=checkout)
        return remote

    def commit(
        self, cwd: Path, ok: bool = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        result = git(*COMMIT, cwd=cwd, env=env, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def test_a_failing_check_refuses_the_commit_in_each_checkout_beside_the_repos_own_hook(
        self,
    ) -> None:
        primary, linked = app(self.dir, config()), self.dir / "ws" / "feat/x" / "app"
        git("worktree", "add", "-q", "-b", "feat/x", linked, cwd=primary)
        own = self.dir / "own" / "pre-commit"
        own.parent.mkdir()
        own.write_text(f"#!/bin/sh\necho own >>'{self.dir}/own.log'\n")
        own.chmod(0o755)
        git("config", "core.hooksPath", own.parent, cwd=primary)
        (primary / "docs").mkdir()
        failing = dict(ENV, KIT_TEST_CHECK_FAIL="1")
        for cwd, checkout in ((primary, primary), (primary / "docs", primary), (linked, linked)):
            with self.subTest(cwd=cwd):
                log = Path(git("rev-parse", "--absolute-git-dir", cwd=cwd).stdout.strip())
                refused = self.commit(cwd, ok=False, env=failing)
                self.assertIn(f"pre-commit: the check `{CHECK}` failed (exit 1)", refused.stderr)
                self.commit(cwd)
                self.assertEqual((log / "check.log").read_text().split(), [str(checkout)] * 2)
                (log / "check.log").unlink()
                self.assertEqual((self.dir / "own.log").read_text(), "own\nown\n")
                (self.dir / "own.log").unlink()

    def test_without_epc_an_adopted_checkouts_commit_and_each_push_fail_naming_the_fix(
        self,
    ) -> None:
        primary, linked = app(self.dir, None), self.dir / "ws" / "feat/x" / "app"
        self.remote(primary)
        git("worktree", "add", "-q", "-b", "feat/x", linked, cwd=primary)
        (linked / "epicycle.json").write_text(json.dumps(config()))
        env = dict(ENV, PATH=restricted_path(self.dir / "tools"))
        self.assertEqual(self.commit(primary, env=env).stderr, "")
        self.assertIn(kit_hooks.INSTALL, self.commit(linked, ok=False, env=env).stderr)
        for checkout in (primary, linked):
            with self.subTest(checkout=checkout):
                refused = git("push", "-q", "origin", "HEAD", cwd=checkout, env=env, check=False)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(kit_hooks.INSTALL, refused.stderr)

    def test_a_linked_worktree_outside_the_workspace_runs_the_hooks_in_each_ref_format(
        self,
    ) -> None:
        for form in ("files", "reftable"):
            with self.subTest(form):
                self.setUp()
                primary = app(self.dir, config(), "main", f"--ref-format={form}")
                outside = self.dir / "outside"
                self.remote(primary)
                git(*HOOKLESS, "push", "-q", "origin", "main", cwd=primary)
                git("worktree", "add", "-q", "-b", "fix/b", outside, cwd=primary)
                self.commit(outside, ok=False, env=dict(ENV, KIT_TEST_CHECK_FAIL="1"))
                self.commit(outside)
                pushed = git("push", "-q", "origin", "HEAD:main", cwd=outside, check=False)
                self.assertNotEqual(pushed.returncode, 0)
                self.assertIn(DEFAULT_MAIN, pushed.stderr)

    def test_a_commit_is_refused_naming_an_unknown_field_with_the_upgrade_and_a_minimum_versions_form(
        self,
    ) -> None:
        checkout = app(self.dir, config())
        for field, value, named in (
            ("gates", "true", ("'gates'", "`pipx install --force epicycle`")),
            ("minimum_version", "0.3.0", ("'0.3.0'", "vMAJOR.MINOR.PATCH")),
        ):
            with self.subTest(field):
                (checkout / "epicycle.json").write_text(json.dumps(config(**{field: value})))
                refused = self.commit(checkout, ok=False).stderr
                for text in (field, *named):
                    self.assertIn(text, refused)

    def test_epc_hook_passes_a_name_that_the_kit_lacks(self) -> None:
        checkout = app(self.dir, config())
        run("epc", "hook", "post-merge", "0", cwd=checkout, env=ENV)

    def list_terms(self, terms: str) -> None:
        (self.dir / "ws" / ".epicycle").mkdir(exist_ok=True)
        (self.dir / "ws" / ".epicycle" / "private-terms").write_text(terms)

    def test_a_checkout_without_epicycle_json_holds_a_push_to_the_private_terms_alone(self) -> None:
        for name, data in (("a repo without it", None), ("a branch without it", config())):
            with self.subTest(name):
                self.setUp()
                checkout = app(self.dir, data)
                self.remote(checkout)
                self.list_terms("acme\n")
                if data is not None:
                    git("switch", "-q", "--orphan", "bare", cwd=checkout)
                    self.commit(checkout)
                git("push", "-q", "origin", "HEAD:main", "HEAD:task/x", cwd=checkout)
                self.commit(checkout)
                git("push", "-q", "origin", "HEAD:main", cwd=checkout)
                git("push", "-q", "origin", "--delete", "task/x", cwd=checkout)
                git("commit", "-q", "--allow-empty", "-m", "feat: for Acme", cwd=checkout)
                refused = git("push", "-q", "origin", "HEAD:feat/x", cwd=checkout, check=False)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn("'acme'", refused.stderr)

    def test_a_push_leaves_out_what_the_repo_at_its_url_holds(self) -> None:
        checkout = app(self.dir, config())
        origin, public = self.remote(checkout), self.dir / "public.git"
        git("init", "-q", "--bare", public, cwd=self.dir)
        git("remote", "add", "public", public, cwd=checkout)
        git("remote", "add", "mirror", origin, cwd=checkout)
        git("commit", "-q", "--allow-empty", "-m", "feat: for Acme", cwd=checkout)
        git("push", "-q", "origin", "main:feat/x", cwd=checkout)
        self.list_terms("acme\n")

        def push(remote: object, branch: str, ok: bool) -> None:
            with self.subTest(remote=remote, branch=branch):
                pushed = git("push", "-q", remote, f"main:{branch}", cwd=checkout, check=False)
                self.assertEqual(pushed.returncode, 0 if ok else 1, pushed.stderr)
                if not ok:
                    self.assertIn("'acme'", pushed.stderr)

        for branch, remote in enumerate(("origin", origin, "mirror")):
            push(remote, f"feat/{branch}", ok=True)
        for remote in ("public", public):
            push(remote, "feat/z", ok=False)
        for pushed in (origin, public):
            git("config", "--add", "remote.origin.pushurl", pushed, cwd=checkout)
        push("origin", "feat/z", ok=False)
        # public has the commit, and this clone has not fetched it.
        git("fetch", "-q", checkout, "main:feat/held", cwd=public)
        git("commit", "-q", "--allow-empty", "-m", "feat: clean", cwd=checkout)
        for remote in ("public", public):
            push(remote, "feat/held", ok=True)

    def test_a_push_to_a_remote_that_cannot_be_read_is_refused_and_one_to_an_empty_remote_passes(
        self,
    ) -> None:
        checkout, remote = app(self.dir, config()), self.dir / "remote.git"
        git("init", "-q", "--bare", "-b", "main", remote, cwd=self.dir)
        git("remote", "add", "origin", "git.example.invalid:app.git", cwd=checkout)
        ssh = self.dir / "ssh"
        # A transport that takes a push, and answers a read only once the file readable is there.
        ssh.write_text(
            f"#!/bin/sh\ncase $* in *receive-pack*) exec git receive-pack '{remote}';; esac\n"
            f"test -e '{self.dir}/readable' && exec git upload-pack '{remote}'\n"
        )
        ssh.chmod(0o755)
        env = dict(ENV, GIT_SSH_COMMAND=f"'{ssh}'", GIT_SSH_VARIANT="ssh")
        refused = git("push", "-q", "origin", "main", cwd=checkout, env=env, check=False)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("origin", refused.stderr)
        self.assertEqual(git("for-each-ref", cwd=remote).stdout, "")
        (self.dir / "readable").touch()
        git("push", "-q", "origin", "main", cwd=checkout, env=env)

    def test_a_persons_push_is_asked_for_the_password_and_an_agents_hook_never_asks(
        self,
    ) -> None:
        checkout, remote = app(self.dir, config()), self.dir / "remote.git"
        git("init", "-q", "--bare", "-b", "main", remote, cwd=self.dir)
        git("remote", "add", "origin", password_server(self, remote), cwd=checkout)
        git("config", "http.proxy", "", cwd=checkout)
        # git asks on the controlling terminal, which the push gets here.
        push = [sys.executable, "-c", ON_ITS_TERMINAL, "git", "push", "origin", "main"]
        asked = ["user\n", "secret\n"]

        agent = dict(ENV, EPICYCLE_AGENT="1", GIT_TERMINAL_PROMPT="1")
        # git's own push asks, run by a person for the agent.
        status, shown, _ = on_terminal(push, checkout, agent, asked * 2, merged=True)
        self.assertEqual(status, 1, shown)
        self.assertEqual(shown.count("Password for"), 1, shown)
        self.assertIn("origin", shown)
        self.assertIn("ask the user", shown)

        status, shown, _ = on_terminal(push, checkout, ENV, asked * 2, merged=True)
        self.assertEqual(status, 0, shown)
        self.assertEqual(shown.count("Password for"), 2, shown)

    def test_a_push_in_a_partial_clone_names_the_fetch_of_what_the_remote_has(self) -> None:
        work = app(self.dir, config())
        remote = self.remote(work)
        git("config", "uploadpack.allowFilter", "true", cwd=remote)
        git(*HOOKLESS, "push", "-q", "origin", "main", "main:feat/x", cwd=work)
        partial = self.dir / "ws" / "partial"
        git("clone", "-q", "--filter=blob:none", remote.as_uri(), partial, cwd=self.dir)
        kit_hooks.write_entries(partial)
        git("commit", "-q", "--allow-empty", "-m", "feat: theirs", cwd=work)
        git(*HOOKLESS, "push", "-q", "origin", "main:feat/x", cwd=work)
        git("commit", "-q", "--allow-empty", "-m", "feat: mine", cwd=partial)
        refused = git("push", "-q", "origin", "HEAD:feat/x", cwd=partial, check=False)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("`git fetch origin refs/heads/feat/x`", refused.stderr)
        theirs = git("rev-parse", "HEAD", cwd=work).stdout.strip()
        self.assertEqual(kit_hooks.object_types(partial, [theirs]), {})

    def test_an_agents_push_passes_where_the_global_config_alone_names_the_upstream(
        self,
    ) -> None:
        checkout = app(self.dir, config())
        self.remote(checkout)
        personal = self.dir / "gitconfig"
        personal.write_text('[remote "upstream"]\n\tprune = true\n')
        env = dict(ENV, EPICYCLE_AGENT="1", GIT_CONFIG_GLOBAL=str(personal))
        git("push", "-q", "origin", "main:feat/x", cwd=checkout, env=env)

    def test_pre_push_reads_a_renamed_default_branch_after_epc_sync(
        self,
    ) -> None:
        checkout = app(self.dir, config())
        remote = self.remote(checkout)
        git(*HOOKLESS, "push", "-q", "origin", "main", cwd=checkout)
        git("fetch", "-q", "origin", cwd=checkout)
        listed = {"repos": {"app": {"remotes": {"origin": str(remote)}}}}
        (self.dir / "ws" / "epicycle.json").write_text(json.dumps(listed))
        for branch in ("main", "trunk"):
            with self.subTest(branch):
                if branch != "main":
                    git("branch", "-m", "main", branch, cwd=remote)
                    run("epc", "sync", cwd=checkout, env=ENV, check=False)
                git("commit", "-q", "--allow-empty", "-m", "feat: more", cwd=checkout)
                refused = git("push", "-q", "origin", f"HEAD:{branch}", cwd=checkout, check=False)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn(branch, refused.stderr)
                self.assertIn("origin", refused.stderr)

    def test_a_refusal_names_the_fetch_that_shows_what_the_remote_has(self) -> None:
        checkout, fork = app(self.dir, None), self.dir / "fork.git"
        git("commit", "-q", "--allow-empty", "-m", "feat: for Acme", cwd=checkout)
        git("clone", "-q", "--bare", checkout, fork, cwd=self.dir)
        git("commit", "-q", "--allow-empty", "-m", "feat: clean", cwd=checkout)
        self.list_terms("acme\n")

        def push(remote: object, ref: str = "main:feat/new") -> subprocess.CompletedProcess[str]:
            return git("push", "-q", remote, ref, cwd=checkout, check=False)

        self.assertIn(f"run `git remote add <name> {fork}`", push(fork).stderr)
        git("remote", "add", "fork", fork, cwd=checkout)
        for remote in ("fork", fork):
            self.assertIn("run `git fetch fork`", push(remote).stderr)
        git("fetch", "-q", "fork", cwd=checkout)
        for branch, remote in enumerate(("fork", fork)):
            passed = push(remote, f"main:feat/{branch}")
            self.assertEqual(passed.returncode, 0, passed.stderr)
        git("commit", "-q", "--allow-empty", "-m", "feat: Acme", cwd=checkout)
        refused = push("fork")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertNotIn("git fetch", refused.stderr)
        (self.dir / "ws" / ".epicycle" / "private-terms").write_bytes(b"\xff\n")
        refused = push(self.dir / "fork.git")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertNotIn("git fetch", refused.stderr)

    def test_a_push_from_a_checkout_whose_config_is_broken_is_judged(self) -> None:
        checkout = app(self.dir, config())
        self.remote(checkout)
        git(*HOOKLESS, "push", "-q", "origin", "main", cwd=checkout)
        (checkout / "epicycle.json").write_text("{")
        git(*HOOKLESS, *COMMIT, cwd=checkout)
        refused = git("push", "-q", "origin", "main", cwd=checkout, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(DEFAULT_MAIN, refused.stderr)
        git("push", "-q", "origin", "main:feat/x", cwd=checkout)

    @unittest.skipIf(os.geteuid() == 0, "root reads any file")
    def test_a_hook_that_cannot_read_a_file_refuses_in_one_line_with_its_path(self) -> None:
        checkout = app(self.dir, {"check": "true"})
        (checkout / "epicycle.json").chmod(0)
        refused = git(*COMMIT, cwd=checkout, check=False)
        self.assertNotEqual(refused.returncode, 0)
        path = checkout / "epicycle.json"
        self.assertEqual(refused.stderr, f"epc hook: Permission denied: {path}\n")

    def test_a_clone_outside_a_workspace_commits_once_the_commands_named_have_run(self) -> None:
        checkout = app(self.dir, config()).rename(self.dir / "moved")
        refused = self.commit(checkout, ok=False)
        found = re.findall("`([^`]+)`", refused.stderr)
        self.assertEqual(found[0], "epc setup")
        for command in found[1:]:
            run("sh", "-c", command, cwd=checkout, env=ENV)
        self.commit(checkout)
        self.assertNotIn("hook", (checkout / ".git" / "config").read_text())

    def test_a_commits_check_reads_the_kits_kind_and_base_over_its_callers(self) -> None:
        read = 'echo "$EPICYCLE_CHECK_KIND ${EPICYCLE_CHECK_BASE-unset}" >"$(git rev-parse --git-dir)/read"'
        checkout = app(self.dir, config(check={"commit": read}))
        self.commit(
            checkout, env=dict(ENV, EPICYCLE_CHECK_KIND="feature", EPICYCLE_CHECK_BASE="inherited")
        )
        self.assertEqual((checkout / ".git" / "read").read_text(), "commit unset\n")

    def test_a_commit_in_a_checkout_holding_check_task_alone_runs_no_check(self) -> None:
        checkout = app(self.dir, config(check={"task": "false"}))
        self.assertEqual(self.commit(checkout).stderr, "")

    def test_pre_commit_hands_check_commit_the_commits_index_in_place_of_the_hooks_git_variables(
        self,
    ) -> None:
        check = (
            'printf "%s %s\\n" "${GIT_DIR-unset}" "${GIT_INDEX_FILE-unset}" >check.env; '
            "case $EPICYCLE_CHECK_INDEX in /*) "
            'GIT_INDEX_FILE="$EPICYCLE_CHECK_INDEX" git diff --cached --name-only >listed;; esac'
        )
        primary = app(self.dir, config(check={"commit": check}), branch="park")
        git("worktree", "add", "-q", "-b", "feature", self.dir / "work", cwd=primary)

        for checkout in (primary, self.dir / "work"):

            def committed(*args: str) -> list[str]:
                (checkout / "listed").unlink(missing_ok=True)
                git("commit", "-q", "-m", "feat: x", *args, cwd=checkout)
                return (checkout / "listed").read_text().split()

            def change(text: str, *staged: str) -> None:
                for name in ("a.txt", "b.txt"):
                    (checkout / name).write_text(text)
                git("add", *staged, cwd=checkout)

            with self.subTest(checkout=checkout.name):
                change("one\n", "a.txt", "b.txt")
                self.assertEqual(committed(), ["a.txt", "b.txt"])
                self.assertEqual((checkout / "check.env").read_text(), "unset unset\n")
                change("two\n", "a.txt")
                self.assertEqual(committed(), ["a.txt"])
                self.assertEqual(committed("-a"), ["b.txt"])
                change("three\n", "b.txt")
                self.assertEqual(committed("a.txt"), ["a.txt"])

    def test_pre_push_refuses_a_private_term_in_what_origin_lacks_from_a_worktree_outside_the_workspace(
        self,
    ) -> None:
        work, outside = app(self.dir, config()), self.dir / "outside"
        ws, remote = self.dir / "ws", self.remote(work)
        git("commit", "-q", "--allow-empty", "-m", "feat: for Acme", cwd=work)
        git(*HOOKLESS, "push", "-q", "origin", "main", cwd=work)
        (ws / ".epicycle").mkdir()
        (ws / ".epicycle" / "private-terms").write_text("acme\n")
        git("worktree", "add", "-q", "-b", "feat/x", outside, cwd=work)

        def push() -> subprocess.CompletedProcess[str]:
            return git("push", "-q", "origin", "feat/x", cwd=outside, check=False)

        def held() -> str:
            return git("for-each-ref", "--format=%(refname) %(objectname)", cwd=remote).stdout

        passed = push()
        self.assertEqual(passed.returncode, 0, passed.stderr)
        git("commit", "-q", "--allow-empty", "-m", "feat: add Acme-portal", cwd=outside)
        before = held()
        refused = push()
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("pre-push: the message of ", refused.stderr)
        self.assertIn("'acme'", refused.stderr)
        self.assertEqual(held(), before)
        self.assertIn("rewrite that commit", refused.stderr)
        git("commit", "-q", "--amend", "--allow-empty", "-m", "feat: add", cwd=outside)
        passed = push()
        self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_pre_push_refuses_a_private_term_in_a_new_branch_or_a_tags_name_or_message(
        self,
    ) -> None:
        work = app(self.dir, config())
        remote = self.remote(work)
        git("push", "-q", "origin", "main:refs/heads/feat/acme-old", cwd=work)
        (self.dir / "ws" / ".epicycle").mkdir()
        listed = self.dir / "ws" / ".epicycle" / "private-terms"
        listed.write_text("acme\nheads\nz\u00f6rblatt\n", encoding="utf-8")
        for name, message in (("v1", "One"), ("v2", "For\n\nAcme."), ("acme-3", "Three")):
            git("tag", "-a", "-m", message, name, cwd=work)
        git("tag", "acme-4", cwd=work)
        (work / "latin").write_bytes(b"Caf\xe9 acme\n")
        git("tag", "-a", "-F", "latin", "v6", cwd=work)
        (work / "latin").write_bytes(b"Z\xf6rblatt\n")
        git("tag", "-a", "-F", "latin", "v10", cwd=work)
        (work / "latin").write_bytes(b"One\0\nfor acme\n")
        git("tag", "-a", "-F", "latin", "v11", cwd=work)
        git("tag", "-a", "-m", "Z\u00f6rblatt", "v12", cwd=work)
        tagger = dict(ENV, GIT_COMMITTER_EMAIL="jo@acme.example")
        git("tag", "-a", "-m", "Seven", "v7", cwd=work, env=tagger)

        git("tag", "-a", "-m", "Nine", "v9", "v2", cwd=work)

        def push(*refs: str) -> subprocess.CompletedProcess[str]:
            return git("push", "-q", "origin", *refs, cwd=work, check=False)

        before = git("for-each-ref", cwd=remote).stdout
        for ref, place in (
            ("main:refs/heads/feat/acme", "refs/heads/feat/acme"),
            ("v2", "refs/tags/v2"),
            ("acme-3", "refs/tags/acme-3"),
            ("acme-4", "refs/tags/acme-4"),
            ("v6", "refs/tags/v6"),
            ("v11", "refs/tags/v11"),
            ("v7", "the tagger of refs/tags/v7"),
            ("acme-3^{tag}:refs/tags/v8", "refs/tags/v8"),
            ("v9", "refs/tags/v9"),
            ("v2:refs/kept/v2", "refs/kept/v2"),
        ):
            with self.subTest(ref):
                refused = push(ref)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn(place, refused.stderr)
                self.assertEqual(refused.stderr.count("'acme'"), 1, refused.stderr)
        latin = dict(ENV, LC_ALL="en_US.ISO8859-1", PYTHONIOENCODING="utf-8")
        for env in (ENV, latin):
            stderr = git("push", "-q", "origin", "v12", cwd=work, env=env, check=False).stderr
            self.assertIn("refs/tags/v12 has the private term", stderr)
        self.assertIn("refs/tags/v10 has the private term 'z\u00f6rblatt'", push("v10").stderr)
        self.assertEqual(git("for-each-ref", cwd=remote).stdout, before)
        git("commit", "-q", "--allow-empty", "-m", "feat: more", cwd=work)
        for ref in ("v1", "main:refs/heads/feat/acme-old", "main:refs/heads/feat/new"):
            with self.subTest(ref):
                passed = push(ref)
                self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_a_tag_of_a_file_or_a_folder_is_searched_for_private_terms(self) -> None:
        work = app(self.dir, config())
        remote = self.remote(work)

        def blob(data: str) -> str:
            (work / ".git" / "made").write_text(data)
            return git("hash-object", "-w", ".git/made", cwd=work).stdout.strip()

        def folder(name: str, data: str) -> str:
            """A tree holding the file name in the folder docs."""
            entry = f"100644 blob {blob(data)}\t{name}\n"
            sub = run("git", "mktree", cwd=work, env=ENV, input=entry).stdout.strip()
            entry = f"040000 tree {sub}\tdocs\n"
            return run("git", "mktree", cwd=work, env=ENV, input=entry).stdout.strip()

        def tags(name: str, made: str) -> list[str]:
            git("tag", name, made, cwd=work)
            git("tag", "-a", "-m", "One", f"{name}-noted", made, cwd=work)
            git("tag", "-a", "-m", "Two", f"{name}-twice", f"{name}-noted", cwd=work)
            return [name, f"{name}-noted", f"{name}-twice"]

        def push(*names: str) -> subprocess.CompletedProcess[str]:
            return git("push", "-q", "origin", *names, cwd=work, check=False)

        held = [
            (name, "line 2 of refs/tags/{}") for name in tags("held", blob("ok\nfor Acme Co\n"))
        ]
        held += [
            (name, "docs/{{id}}.txt:1 in refs/tags/{}")
            for name in tags("inside", folder("{id}.txt", "for Acme Co\n"))
        ]
        held += [
            (name, "the file name 'docs/acme co' in refs/tags/{}")
            for name in tags("named", folder("acme co", ""))
        ]
        held.append((tags("split", blob("for acme\nco\n"))[0], "line 1 of refs/tags/{}"))
        clean = tags("clean", blob("fine\n")) + tags("tidy", folder("a.txt", "fine\n"))
        clean += tags("binary", blob("acme co\0\n"))
        self.list_terms("acme co\n")

        for name, place in held:
            with self.subTest(name):
                refused = push(name)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn(f"{place.format(name)} has the private term", refused.stderr)
                self.assertNotIn("git fetch", refused.stderr)
        git("tag", "commit", cwd=work)
        refused = push("commit", "held")
        self.assertIn("line 2 of refs/tags/held has", refused.stderr)
        self.assertEqual(git("for-each-ref", "refs/tags", cwd=remote).stdout, "")
        passed = push("commit", *clean)
        self.assertEqual(passed.returncode, 0, passed.stderr)
        (work / "new.txt").write_text("for Acme Co\n")
        git("add", "new.txt", cwd=work)
        git("commit", "-qm", "feat: one", cwd=work)
        git("tag", "beside", cwd=work)
        self.assertIn("new.txt:1 in ", push("beside", *tags("fresh", "clean")).stderr)

    def test_a_push_of_an_object_the_clone_lacks_is_refused_and_tags_of_commits_are_read_at_once(
        self,
    ) -> None:
        work = app(self.dir, config())
        remote = self.remote(work)
        self.list_terms("acme\n")
        started = []
        for number in (1, 20):
            names = [f"v{number}.{at}" for at in range(number)]
            for name in names:
                git("tag", name, cwd=work)
            trace = self.dir / f"trace-{number}"
            env = {**ENV, "GIT_TRACE": str(trace)}
            passed = git("push", "-q", "origin", *names, cwd=work, env=env, check=False)
            self.assertEqual(passed.returncode, 0, passed.stderr)
            started.append(trace.read_text().count("built-in: git cat-file"))
        self.assertGreater(started[0], 0)
        self.assertEqual(*started)
        lost = f"refs/tags/lost {'1' * 40} refs/tags/lost {'0' * 40}\n"
        hook = [
            sys.executable,
            "-B",
            str(ROOT / "bin" / "epc"),
            "hook",
            "pre-push",
            "origin",
            remote,
        ]
        refused = subprocess.run(
            hook, cwd=work, env=ENV, input=lost, capture_output=True, text=True
        )
        self.assertIn("cannot read refs/tags/lost", refused.stderr)


class PushRulesTest(unittest.TestCase):
    def test_the_push_rules_bind_an_agent_in_every_repo_and_a_person_in_an_adopted_one(
        self,
    ) -> None:
        for adopted in (True, False):
            with self.subTest(adopted=adopted):
                self.push_rows(Path(tempfile.mkdtemp(dir=TMP)), adopted)

    def push_rows(self, base: Path, adopted: bool) -> None:
        checkout = app(base, config() if adopted else None)
        origin, project = base / "origin.git", base / "project.git"
        for remote in (origin, project, base / "project-push.git"):
            git("init", "-q", "--bare", "-b", "main", remote, cwd=base)
        git("remote", "add", "origin", origin, cwd=checkout)
        git("remote", "add", "upstream", project, cwd=checkout)
        git("config", "remote.upstream.pushurl", base / "project-push.git", cwd=checkout)
        git("commit", "-q", "--allow-empty", "-m", "feat: other", cwd=checkout)
        seeded = ("main~:refs/heads/main", "main:refs/heads/feat/old", "main:refs/heads/feat/back")
        seeded += ("main~:refs/tags/v2",)
        git(*HOOKLESS, "push", "-q", "origin", *seeded, cwd=checkout)
        # HEAD goes past main on origin, beside feat/back, and holds the term.
        git("reset", "-q", "--hard", "HEAD~", cwd=checkout)
        git("commit", "-q", "--allow-empty", "-m", "feat: for Acme", cwd=checkout)
        # --follow-tags adds an annotated tag alone.
        git("tag", "-a", "-m", "One", "v1", cwd=checkout)
        git("tag", "v2", cwd=checkout)
        terms = base / "ws" / ".epicycle" / "private-terms"
        terms.parent.mkdir()

        default = ("update of main", "`epc next`")
        persons = ("update of main", "`--no-verify`")
        delete = ("delete refs/heads/feat/old",)
        force = ("non-fast-forward", "refs/heads/feat/back")
        task = ("refs/heads/task/x", "`epc task finish <task> -m <message>`")
        ready = "`epc feature ready <branch>`"
        upstream = ("only the user pushes there", ready)
        send = ("refs/heads/send/x", ready)
        record = ("refs/epicycle/sent/0123abc", ready)
        tag = (
            "ask the user to push the tag `v1`",
            "`git push --no-follow-tags <remote> <branch>`",
        )
        moved = ("ask the user to push the tag `v2`",)
        # (the push, what refuses an agent, what refuses a person in an adopted repo)
        rows: tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
            (("origin", "HEAD:feat/new"), (), ()),
            ((str(origin), "HEAD:feat/new"), (), ()),
            (("origin", "HEAD:feat/send/x"), (), ()),
            (("origin", "HEAD:main"), default, persons),
            (("origin", ":feat/old"), delete, delete),
            (("origin", "+HEAD:feat/back"), force, force),
            (("origin", "HEAD:task/x"), task, task),
            (("upstream", "HEAD:feat/new"), upstream, ()),
            ((str(project), "HEAD:feat/new"), upstream, ()),
            ((os.path.relpath(project, checkout), "HEAD:feat/new"), upstream, ()),
            (("origin", "HEAD:send/x"), send, ()),
            (("origin", "HEAD:refs/epicycle/sent/0123abc"), record, ()),
            (("origin", "v1"), tag, ()),
            (("--follow-tags", "origin", "HEAD:feat/new"), tag, ()),
            (("origin", "+v2"), moved, ()),
        )
        before = git("for-each-ref", cwd=origin).stdout
        for (args, agent, person), who in itertools.product(rows, ("agent", "person")):
            with self.subTest(who=who, push=args):
                env = dict(ENV, EPICYCLE_AGENT="1") if who == "agent" else ENV
                refusal = agent if who == "agent" else person if adopted else ()
                if refusal:
                    refused = git("push", "-q", *args, cwd=checkout, env=env, check=False)
                    self.assertEqual(refused.returncode, 1, refused.stderr)
                    for value in refusal:
                        self.assertIn(value, refused.stderr)
                    continue
                # A dry run runs the hook and leaves the remote for the next row.
                dry = ("push", "-q", "--dry-run", *args)
                git(*dry, cwd=checkout, env=env)
                if args[-1].startswith(":"):
                    continue  # A deletion sends nothing to scan.
                terms.write_text("acme\n")
                held = git(*dry, cwd=checkout, env=env, check=False)
                terms.unlink()
                self.assertEqual(held.returncode, 1, held.stderr)
                self.assertIn("'acme'", held.stderr)
        self.assertEqual(git("for-each-ref", cwd=origin).stdout, before)
        for remote in (project, base / "project-push.git"):
            self.assertEqual(git("for-each-ref", cwd=remote).stdout, "")


class AdoptionFinishTest(WorktreeTestCase):
    def test_epc_task_finish_pushes_an_agents_feature_in_a_repo_without_epicycle_json(
        self,
    ) -> None:
        ws, _, _ = self.plain_task(check="true")
        self.env["EPICYCLE_AGENT"] = "1"
        primary = ws / "main" / "plain"
        git("tag", "-a", "-m", "One", "v1", cwd=primary)
        git("config", "push.followTags", "true", cwd=primary)
        self.epc("task", "finish", "plain#1.1", "feat/x", "-m", "feat: land", cwd=ws)
        landed = git("log", "-1", "--format=%s", "feat/x", cwd=self.dir / "plain.git")
        self.assertEqual(landed.stdout.strip(), "feat: land")


class EntryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.checkout = app(self.dir, None)
        self.config = self.checkout / ".git" / "config"
        self.personal = self.dir / "gitconfig"
        self.personal.touch()
        patched = mock.patch.dict(
            os.environ, dict(ENV, GIT_CONFIG_GLOBAL=str(self.personal)), clear=True
        )
        patched.start()
        self.addCleanup(patched.stop)

    def test_each_hooks_entry_says_how_to_reach_an_epc_off_the_path_and_runs_the_one_on_it(
        self,
    ) -> None:
        bare, found = self.dir / "bare", self.dir / "found"
        bare.mkdir()
        found.mkdir()
        (found / "epc").write_text('#!/bin/sh\necho "$@"\n')
        (found / "epc").chmod(0o755)
        (self.checkout / "epicycle.json").write_text("{}")
        for event in kit_hooks.EVENTS:
            command = dict(kit_hooks.entry(event))[f"hook.epc-{event}.command"]

            def ran(path: Path) -> subprocess.CompletedProcess[str]:
                return run(
                    "/bin/sh",
                    "-c",
                    command,
                    cwd=self.checkout,
                    env=dict(ENV, PATH=str(path)),
                    check=False,
                )

            with self.subTest(event):
                missing = ran(bare)
                self.assertEqual(missing.returncode, 1, missing.stderr)
                (line,) = missing.stderr.splitlines()
                for value in (f"{event}: ", "`epc`", f"`{kit_hooks.INSTALL}`"):
                    self.assertIn(value, line)
                held = ran(found)
                self.assertEqual((held.returncode, held.stdout), (0, f"hook {event}\n"))

    def test_the_holders_of_a_url_are_the_remotes_that_fetch_or_first_push_there(self) -> None:
        https, ssh = "https://git.example.invalid/o/r.git", "git@git.example.invalid:o/r.git"
        other, alias = "https://git.example.invalid/o/other.git", "git@work:o/r.git"
        for remote, url in (("origin", https), ("fork", other), ("moved", other)):
            git("remote", "add", remote, url, cwd=self.checkout)
        for url in (alias, "git@work:o/second.git"):
            git("config", "--add", "remote.moved.pushurl", url, cwd=self.checkout)
        pair = ["origin", "upstream"]
        rewritten = "url.git@git.example.invalid:.pushInsteadOf"
        git("config", rewritten, "https://git.example.invalid/", cwd=self.checkout)
        for name, url, held in (
            ("a fetch URL", https, pair),
            ("a push URL that pushInsteadOf gives", ssh, pair),
            ("a fetch URL of two remotes", other, ["fork", "moved"]),
            ("a first push URL", alias, ["moved"]),
            ("a second push URL", "git@work:o/second.git", []),
            ("an unknown URL", "https://git.example.invalid/o/new.git", []),
        ):
            with self.subTest(name):
                self.assertEqual(kit_hooks.holders(self.checkout, url), held)

    def test_the_upstream_is_at_each_url_its_remote_fetches_or_pushes_at(self) -> None:
        held = [f"https://git.example.invalid/o/{name}.git" for name in ("a", "b", "c", "d")]
        git("remote", "add", "upstream", held[0], cwd=self.checkout)
        git("config", "--add", "remote.upstream.url", held[1], cwd=self.checkout)
        for url in held[2:]:
            git("config", "--add", "remote.upstream.pushurl", url, cwd=self.checkout)
        for url in held:
            with self.subTest(url):
                self.assertTrue(kit_hooks.to_upstream(self.checkout, url))
        other = "https://git.example.invalid/o/other.git"
        self.assertFalse(kit_hooks.to_upstream(self.checkout, other))
        with self.assertRaises(Failure):
            kit_hooks.to_upstream(self.dir, other)

    def test_the_upstream_is_the_one_that_the_workspace_lists_too(self) -> None:
        url, listing = "https://git.example.invalid/o/a.git", self.dir / "ws" / "epicycle.json"
        for remotes, upstream in (({"upstream": url}, True), ({"origin": url}, False), ({}, False)):
            with self.subTest(remotes):
                listing.write_text(json.dumps({"repos": {"app": {"remotes": remotes}}}))
                self.assertIs(kit_hooks.to_upstream(self.checkout, url), upstream)
        listing.write_text(json.dumps({"repos": {"app": {"remotes": {"upstream": url}}}}))
        for rewrite in ("insteadOf", "pushInsteadOf"):
            with self.subTest(rewrite):
                args = (f"url.git@host.invalid:o/.{rewrite}", "https://git.example.invalid/o/")
                git("config", *args, cwd=self.checkout)
                self.assertTrue(kit_hooks.to_upstream(self.checkout, "git@host.invalid:o/a.git"))
                git("config", "--unset", args[0], cwd=self.checkout)
        for entry in (1, {"remotes": [url]}, {"remotes": {"upstream": 5}}):
            with self.subTest(entry=entry):
                listing.write_text(json.dumps({"repos": {"app": entry}}))
                with self.assertRaises(Failure):
                    kit_hooks.to_upstream(self.checkout, url)

    def test_a_push_without_a_list_of_terms_asks_nothing_about_the_remote(self) -> None:
        head = git("rev-parse", "HEAD", cwd=self.checkout).stdout.strip()
        unasked = mock.Mock(side_effect=AssertionError("asked"))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.checkout)
        with mock.patch.multiple(kit_hooks, holders=unasked, object_types=unasked):
            line = f"refs/heads/main {head} refs/heads/main {'0' * 40}\n"
            self.assertEqual(kit_hooks.pre_push(["origin", "url"], line), 0)

    def test_a_missing_or_changed_entry_is_named_and_written_again_and_an_equal_one_kept(
        self,
    ) -> None:
        whole = self.config.read_bytes()
        section = "hook.epc-pre-commit"
        for name, changes in (
            ("missing", [["--remove-section", section]]),
            ("another command", [[f"{section}.command", "true"]]),
            ("another event", [[f"{section}.event", "pre-push"]]),
            ("a second event", [["--add", f"{section}.event", ""]]),
            ("switched off", [[f"{section}.enabled", "false"]]),
            ("no command", [["--unset", f"{section}.command"]]),
        ):
            with self.subTest(name):
                for change in changes:
                    git("config", *change, cwd=self.checkout)
                (named,) = kit_hooks.problems(self.checkout)
                self.assertIn(section, named)
                self.assertIn("run `epc sync`", named)
                kit_hooks.write_entries(self.checkout)
                self.assertEqual(kit_hooks.problems(self.checkout), [])
                self.assertEqual(
                    sorted(self.config.read_bytes().splitlines()), sorted(whole.splitlines())
                )
        before = self.config.read_bytes(), self.config.stat().st_mtime_ns
        kit_hooks.write_entries(self.checkout)
        self.assertEqual((self.config.read_bytes(), self.config.stat().st_mtime_ns), before)

    def test_a_clone_has_both_hooks_at_every_moment_of_a_change_to_its_entries(self) -> None:
        for event in kit_hooks.EVENTS:
            git("config", f"hook.epc-{event}.command", "true", cwd=self.checkout)
            git("config", f"hook.epc-{event}.enabled", "true", cwd=self.checkout)
        run_real, writes = kit_hooks.git, []

        def watched(*args: str, **options: Any) -> str:
            out = run_real(*args, **options)
            writes.append(args)
            for event in kit_hooks.EVENTS:
                for key in ("command", "event"):
                    git("config", f"hook.epc-{event}.{key}", cwd=self.checkout)
            return out

        with mock.patch.object(kit_hooks, "git", watched):
            kit_hooks.write_entries(self.checkout)
        self.assertGreater(len(writes), 2)
        self.assertEqual(kit_hooks.problems(self.checkout), [])

    def test_a_setting_outside_the_clones_config_is_named_with_the_file_that_holds_it(self) -> None:
        included, worktree = self.dir / "included", self.checkout / ".git" / "config.worktree"
        git("config", "include.path", included, cwd=self.checkout)
        git("config", "extensions.worktreeConfig", "true", cwd=self.checkout)
        off, reset = "hook.epc-pre-commit.enabled", "hook.epc-pre-push.event"
        for file, key, value in (
            (self.personal, off, "false"),
            (included, reset, ""),
            (worktree, off, "false"),
            (self.personal, "hook.pre-push.enabled", "no"),
        ):
            with self.subTest(file=file.name, key=key):
                git("config", "--file", file, key, value, cwd=self.dir)
                kit_hooks.write_entries(self.checkout)
                (named,) = kit_hooks.problems(self.checkout)
                self.assertIn(f"{file} sets {key}", named)
                self.assertNotIn("epc sync", named)
                file.write_text("")
        with self.subTest("a variable"):
            found = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": off, "GIT_CONFIG_VALUE_0": "no"}
            with mock.patch.dict(os.environ, found):
                (named,) = kit_hooks.problems(self.checkout)
            self.assertIn(f"GIT_CONFIG variable sets {off}", named)

    def test_a_setting_that_changes_nothing_is_not_named(self) -> None:
        for event in kit_hooks.EVENTS:
            for key, value in kit_hooks.entry(event):
                git("config", "--file", self.personal, key, value, cwd=self.dir)
        with self.personal.open("a") as personal:
            personal.write('[hook "pre-commit"]\n\tenabled\n')
        self.assertEqual(kit_hooks.problems(self.checkout), [])

    def test_a_setting_of_a_linked_worktree_is_named_with_the_file_that_holds_it(self) -> None:
        linked, gone = self.dir / "linked", self.dir / "gone"
        for worktree in (linked, gone):
            git("worktree", "add", "-q", "-b", worktree.name, worktree, cwd=self.checkout)
        shutil.rmtree(gone)
        off = "hook.epc-pre-commit.enabled"
        git("config", "extensions.worktreeConfig", "true", cwd=self.checkout)
        git("config", "--worktree", off, "false", cwd=linked)
        (named,) = kit_hooks.problems(self.checkout)
        file = self.checkout / ".git" / "worktrees" / "linked" / "config.worktree"
        self.assertIn(f"{file} sets {off}", named)
        git("config", "extensions.worktreeConfig", "false", cwd=self.checkout)
        self.assertEqual(kit_hooks.problems(self.checkout), [])

    def test_the_entries_of_a_config_that_is_a_symbolic_link_are_read_as_the_clones_own(
        self,
    ) -> None:
        self.config.rename(self.config.with_name("shared"))
        self.config.symlink_to("shared")
        kit_hooks.write_entries(self.checkout)
        self.assertEqual(kit_hooks.problems(self.checkout), [])
        self.assertTrue(self.config.is_symlink())

    def test_a_clone_whose_config_is_locked_is_named_with_the_fix_and_the_next_gets_its_entries(
        self,
    ) -> None:
        ws = self.dir / "ws"
        repos = {
            name: {"remotes": {"origin": f"https://example.invalid/{name}.git"}}
            for name in ("app", "lib")
        }
        (ws / "epicycle.json").write_text(json.dumps({"repos": repos}))
        free = ws / "main" / "lib"
        git("init", "-q", free, cwd=ws)
        git("config", "--remove-section", "hook.epc-pre-push", cwd=self.checkout)
        self.config.with_name("config.lock").touch()
        (failed,) = workspace.write_hooks(kit_config.load_workspace(ws))
        self.assertIn(str(self.checkout), failed)
        self.assertIn("run `epc sync`", failed)
        self.assertEqual(kit_hooks.problems(free), [])

    def test_an_entry_switched_off_in_any_scope_skips_the_hook(self) -> None:
        """What HOOKLESS and the problems of an override rest on."""
        (self.checkout / "epicycle.json").write_text(json.dumps(config(check={"commit": "false"})))
        env = dict(ENV, GIT_CONFIG_GLOBAL=str(self.personal), GIT_AUTHOR_NAME="test")
        self.assertNotEqual(git(*COMMIT, cwd=self.checkout, env=env, check=False).returncode, 0)
        git(*HOOKLESS, *COMMIT, cwd=self.checkout, env=env)
        git("config", "--file", self.personal, "hook.epc-pre-commit.enabled", "false", cwd=self.dir)
        git(*COMMIT, cwd=self.checkout, env=env)
