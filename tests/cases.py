"""The cases that test classes build on, and the functions that build or take one."""

from __future__ import annotations

import base64
import contextlib
import functools
import io
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import IO
from typing import Any
from unittest import mock

import hoststub
from hoststub import HOOKLESS
from hoststub import NAME
from hoststub import HostStub
from hoststub import land
from hoststub import orchestrator
from kit import COMMIT
from kit import ENV
from kit import EPC
from kit import ISSUE
from kit import KIT_BIN
from kit import LIB
from kit import PROVIDER_REPO
from kit import REPO
from kit import ROOT
from kit import SETUP
from kit import T0
from kit import TIMEOUT
from kit import TOKEN
from kit import WAITING
from kit import agent_cache
from kit import at
from kit import commit
from kit import contents
from kit import copy_tree
from kit import epc_env
from kit import follow
from kit import git
from kit import records
from kit import release_epc
from kit import run
from kit import tmp
from kit import workspace
from kit import write_harness

from epicycle import agent
from epicycle import autopilot
from epicycle import body
from epicycle import config
from epicycle import history
from epicycle import layout
from epicycle import provider
from epicycle import review
from epicycle import send
from epicycle import steps
from epicycle import tracking
from epicycle.git import Failure

TEMPLATE: Path | None = None


def template() -> Path:
    """The folder holding ws/ and cache/ that a test copies,
    built at the first call under tmp(), and again once that is gone.
    Its workspace root holds no harness: a harness names the lock folder of its cache.
    """
    global TEMPLATE
    if TEMPLATE is None or not TEMPLATE.is_dir():
        builder = KitTest()
        builder.dir = tmp() / "template"
        builder.dir.mkdir()
        builder.env = dict(ENV, EPICYCLE_CACHE=str(builder.dir / "cache"))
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


class KitTest(unittest.TestCase):
    # The release whose epc runs the tests' commands.
    release = "v0.9.0"

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=tmp()))
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"))

    def epc(
        self, cwd: str | Path, *args: object, ok: bool | None = True
    ) -> subprocess.CompletedProcess[str]:
        command = release_epc(tmp(), self.release)
        result = run(command, *args, cwd=cwd, env=self.env, check=False)
        if ok is not None:
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def consumer(self) -> Path:
        """The primary checkout of a workspace of one repo, with its harness."""
        path = workspace(self.dir / "ws", "consumer")
        config = {"check": {"commit": "true", "task": "true"}}
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        commit(path, "chore: start")
        self.harness(path)
        return path

    def harness(self, path: Path) -> str:
        """Writes the harness of the workspace of the primary checkout path from the release's kit;
        returns the output."""
        return write_harness(path.parent.parent, release_epc(tmp(), self.release), self.env)

    def edit_config(self, path: Path, **fields: object) -> None:
        config = json.loads((path / "epicycle.json").read_text())
        config.update(fields)
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")


TRACKING_ISSUE = f"/repos/{REPO}/issues/18"


class HostCase(unittest.TestCase):
    def setUp(self) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.ws = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.ws)])
        for repo in (REPO, LIB):
            self.host.repo(repo)
            self.host.permission(repo, "alice", "write")

    def workspace(self, *names: str) -> None:
        (self.ws / "epicycle.json").write_text(
            json.dumps(
                {
                    "repos": {
                        name: {
                            "remotes": {"origin": f"https://github.com/owner/{name}.git"},
                            "check": "true",
                        }
                        for name in names
                    },
                    "user": "alice",
                }
            )
        )
        for name in names:
            remote, source = (
                self.ws / ".remotes" / f"{name}.git",
                self.ws / ".remotes" / f"{name}-source",
            )
            git("init", "-q", "--bare", "-b", "main", str(remote), cwd=self.ws)
            git("init", "-q", "-b", "main", str(source), cwd=self.ws)
            git("commit", "-q", "--allow-empty", "-m", "chore: start", cwd=source)
            git("push", "-q", str(remote), "main", cwd=source)
            git("clone", "-q", str(remote), str(self.ws / "main" / name), cwd=self.ws)

    def epc(
        self, *args: str, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), *args],
            cwd=self.ws,
            env=epc_env({**ENV, **self.host.env(), **(env or {})}),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if ok:
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run

    def line_of(self, run: subprocess.CompletedProcess[str]) -> str:
        """The one line on stderr of a run that refused."""
        output = run.stdout + run.stderr
        self.assertEqual((run.returncode, len(run.stderr.splitlines())), (1, 1), output)
        self.assertNotIn("Traceback", run.stderr)
        return run.stderr.rstrip("\n")

    def refused(self, *args: str) -> str:
        return self.line_of(self.epc(*args, ok=False))

    def feature_issue(
        self,
        body: str = "## Tasks\n\n- [ ] `#18.1` First: Planned",
        number: int = 18,
        branch: str = "feat/x",
        repo: str = REPO,
        author: str = "alice",
    ) -> None:
        self.host.issue(repo, number, author, title=f"`{branch}`: a feature", body=body)

    def start_unissued(self, branch: str, *args: str) -> None:
        """Starts branch, then drops from the host each feature issue the start opened:
        a branch without one."""
        held = {repo: set(issues) for repo, issues in self.host.issues.items()}
        writes = len(self.host.writes)
        self.epc("feature", "start", branch, "--title", "a feature", *args)
        for repo, issues in self.host.issues.items():
            for number in set(issues) - held.get(repo, set()):
                del issues[number], self.host.answers[f"/repos/{repo}/issues/{number}"]
        del self.host.writes[writes:]

    def branch_at(self, branch: str, sha: str) -> None:
        """The host still holds branch, at sha."""
        path = f"/repos/{REPO}/branches/{branch.replace('/', '%2F')}"
        self.host.answers[path] = {"commit": {"sha": sha}}

    def ended(self, number: int, time: str) -> None:
        self.host.pulls[REPO][number]["closed_at"] = time

    def body(self, path: str = TRACKING_ISSUE) -> str:
        return self.host.answers[path]["body"]

    def commit(self, checkout: Path, message: str, name: str = "work.txt") -> str:
        (checkout / name).write_text(f"{message}\n")
        git("add", "-A", cwd=checkout)
        git("commit", "-q", "-m", message, cwd=checkout)
        return git("rev-parse", "HEAD", cwd=checkout)

    def task(
        self,
        k: int | str = "1",
        repo: str = "repo",
        branch: str = "feat/x",
        *args: str,
        number: int = 18,
    ) -> Path:
        task = f"{repo}#{number}.{k}"
        if not (self.ws / branch / repo).exists():
            self.epc("feature", "start", branch, "--repo", repo)
        self.epc("task", "start", task, branch, *args)
        checkout = self.ws / ".tasks" / branch / task.replace("#", "-") / repo
        self.commit(checkout, f"wip {task}", name=f"{task}.txt")
        return checkout

    def second_workspace(self) -> Path:
        """Makes self.ws a workspace holding the origin of repo in the folder kit;
        returns the first workspace."""
        first, self.ws = self.ws, Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.ws)])
        kit = {"remotes": {"origin": f"https://github.com/{REPO}.git"}, "check": "true"}
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": {"kit": kit}}))
        remote = first / ".remotes" / "repo.git"
        git("clone", "-q", str(remote), str(self.ws / "main" / "kit"), cwd=self.ws)
        return first

    def task_commit(self, repo: str = "repo") -> str:
        return git("rev-parse", "refs/heads/feat/x", cwd=self.ws / "main" / repo)[:12]

    def unchecked(
        self,
        task: str,
        commit: str,
        branch: str = "feat/x",
        issue: str = f"{REPO}#18",
        missing: str = "",
    ) -> str:
        missing = f", and {branch} of {missing} has no PR" if missing else ""
        return (
            f"{issue}: task {task} is on {branch} as {commit} but its line does not name a commit{missing}; run "
            f"`epc task finish {task} {branch}`\n"
        )

    def based(self, base_line: str, base_task: str = "#18.9") -> str:
        self.workspace("repo")
        self.feature_issue(number=17)
        self.feature_issue(
            body=f"- {base_line}\n\n## Tasks\n\n- [ ] `#18.2` Second: Planned", branch="feat/y"
        )
        self.epc("feature", "start", "feat/x")
        work = f"feat: base work\n\nTask: {base_task}"
        self.commit(self.ws / "feat/x" / "repo", work, name="base.txt")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        self.epc("feature", "start", "feat/y", "--base", "feat/x")
        return self.commit(self.ws / "feat/y" / "repo", "feat: second\n\nTask: #18.2")[:12]

    def drop_feature(self, branch: str) -> None:
        primary = self.ws / "main" / "repo"
        git("worktree", "remove", str(self.ws / branch / "repo"), cwd=primary)
        git("branch", "-q", "-D", branch, cwd=primary)

    def stacked_pulls(self, base_state: str = "merged") -> None:
        """PR 42 into feat/x, whose PR 40 goes into feat/w, which PR 41 merged."""
        self.host.issue(REPO, 16, "alice", title="`feat/w`: a base", state="closed")
        self.feature_issue(number=17)
        self.host.pull(REPO, 41, "alice", head="feat/w", merged=True)
        merged = base_state == "merged"
        self.host.pull(REPO, 40, "alice", base="feat/w", head="feat/x", merged=merged)
        self.host.pull(REPO, 42, "alice", base="feat/x", head="feat/y")

    def chain_hosted(
        self,
        w_state: str = "closed",
        w_pull: Mapping[str, Any] | tuple[()] = (),
        draft_w: bool = False,
        v_author: str = "alice",
        v_pull: Mapping[str, Any] | tuple[()] = (),
    ) -> None:
        """Issue 18 on the base feat/w, whose PR merged into feat/v, whose PR merged into main."""
        self.host.issue(REPO, 16, "alice", title="`feat/v`: an old fix", state="closed")
        self.host.issue(
            REPO, 17, "alice", title="`feat/w`: a base", body="- Base: #16", state=w_state
        )
        v_fields: dict[str, Any] = {"body": "- Closes #16", **dict(v_pull)}
        self.host.pull(
            REPO,
            20,
            v_author,
            head="feat/v",
            merged=True,
            **v_fields,
        )
        w_fields: dict[str, Any] = {"base": "feat/v", "body": "- Closes #17", **dict(w_pull)}
        self.host.pull(
            REPO,
            21,
            "alice",
            head="feat/w",
            merged=True,
            **w_fields,
        )
        if draft_w:
            self.host.pull(REPO, 22, "alice", head="feat/w", body="- Closes #17", draft=True)
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] `#18.1` First: Planned")

    @contextlib.contextmanager
    def issues(self, env: Mapping[str, str] | None = None) -> Generator[tracking.Issues]:
        """The repo's issues read in this process, as `epc` run in the workspace reads them."""
        cwd = os.getcwd()
        with mock.patch.dict(os.environ, {**ENV, **self.host.env(), **(env or {})}, clear=True):
            os.chdir(self.ws)
            try:
                host, _ = provider.provider(f"https://github.com/{REPO}.git")
                assert host is not None
                yield tracking.Issues(provider.session_of(host), [REPO])
            finally:
                os.chdir(cwd)

    def printed(self, check: Callable[[tracking.Issues], list[str]]) -> str:
        with self.issues() as issues, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(check(issues), [])
        return out.getvalue()


# Runs KIT_TEST_TEARDOWN, a shell command a test sets, after logging the teardown.
TEARDOWN = 'echo "teardown $(pwd -P)" >>"$KIT_TEST_LOG"; eval "${KIT_TEST_TEARDOWN:-}"'


# Runs KIT_TEST_STOP, a shell command a test sets, then logs the setup.
STOPPED_SETUP = f'eval "${{KIT_TEST_STOP:-}}"; {SETUP}'


# For each set of repo names built: the folder each workspace of those repos copies,
# and the files under that folder that name the folder.
TEMPLATES: dict[tuple[str, ...], tuple[Path, list[Path]]] = {}


def worktree_template(names: tuple[str, ...]) -> tuple[Path, list[Path]]:
    """TEMPLATES' entry for names, built at the first call:
    a test folder holding the sources, the remotes, the workspace, the cache and the setup log.
    copy_tree leaves its bytecode out.
    """
    if names not in TEMPLATES:
        builder = WorktreeTestCase()
        builder.setUp()
        builder.build(*names)
        path = os.fsencode(builder.dir)
        naming = [
            item.relative_to(builder.dir)
            for item, content in contents(builder.dir)
            if path in content and item.suffix != ".pyc"
        ]
        TEMPLATES[names] = builder.dir, naming
    return TEMPLATES[names]


class WorktreeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=tmp()))
        self.log = self.dir / "setup.log"
        self.env = dict(
            ENV,
            EPICYCLE_CACHE=str(self.dir / "cache"),
            KIT_TEST_LOG=str(self.log),
        )
        self.set_up_env = dict(self.env)
        self.outside = self.dir / "outside"
        self.outside.mkdir()
        self.ws = self.outside / "ws"

    def remote(
        self,
        name: str,
        own_config: bool = True,
        setup: str = STOPPED_SETUP,
        teardown: str = TEARDOWN,
        prune: str | None = None,
    ) -> Path:
        source = self.dir / f"{name}-source"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        if own_config:
            checkout = {"setup": setup, "teardown": teardown, **({"prune": prune} if prune else {})}
            (source / "epicycle.json").write_text(
                json.dumps(
                    {
                        "check": "true",
                        "checkout": checkout,
                    }
                )
            )
        (source / "README.md").write_text(f"# {name}\n")
        (source / ".gitignore").write_text("*.log\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = self.dir / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        return remote

    def admin_of(self, target: Path) -> Path:
        """The record folder the .git file of the worktree at target names."""
        named = (target / ".git").read_text().removeprefix("gitdir: ").strip()
        return (target / named).resolve()

    def epc(
        self, *args: object, cwd: str | Path, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        result = run(sys.executable, "-B", EPC, *args, cwd=cwd, env=self.env, check=False)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def follow(self, line: str, until: str = "", cwd: Path | None = None) -> None:
        """follow, by default from outside the workspace."""
        epc = (sys.executable, "-B", EPC)
        follow(epc, line, cwd or self.outside, self.env, until, type="feat", slug="x")

    def workspace(self, *names: str) -> Path:
        """A copy of the template for names.
        A test that has changed its environment builds its own workspace,
        as the build reads that environment.
        """
        if self.env != self.set_up_env:
            return self.build(*names)
        folder, naming = worktree_template(names)
        copy_tree(folder, self.dir)
        for path in naming:
            item = self.dir / path
            item.write_bytes(item.read_bytes().replace(os.fsencode(folder), os.fsencode(self.dir)))
        return self.ws

    def build(self, *names: str) -> Path:
        self.epc("clone", self.remote(names[0]), "--dir", "ws", cwd=self.outside)
        for name in names[1:]:
            self.epc("repo", "add", self.remote(name), cwd=self.ws)
        return self.ws

    def refused(
        self, *args: object, cwd: str | Path, action: str = "start", command: str | None = None
    ) -> str:
        """command: the group of action; by default `worktree` for a removal, else `feature`."""
        command = command or ("worktree" if action == "remove" else "feature")
        result = self.epc(command, action, *args, cwd=cwd, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def head(self, ref: str, cwd: str | Path) -> str:
        return git("rev-parse", ref, cwd=cwd)

    def branch_config(self, key: str, cwd: str | Path) -> str:
        return run("git", "config", "--get", key, cwd=cwd, env=self.env, check=False).stdout.strip()

    def push_commit(self, name: str, branch: str = "main", path: str = "more.txt") -> str:
        scratch = self.dir / f"{name}-scratch"
        run("git", "clone", "-q", self.dir / f"{name}.git", scratch, cwd=self.dir)
        git("checkout", "-q", "-B", branch, cwd=scratch)
        (scratch / path).write_text("more\n")
        git("add", "-A", cwd=scratch)
        git("commit", "-qm", "feat: more", cwd=scratch)
        git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=scratch)
        return self.head("HEAD", scratch)

    def take_pushed(self, ws: Path, branch: str) -> None:
        """Takes branch of app, made on origin first: the way to a name of two slashes."""
        git("branch", branch, "main", cwd=self.dir / "app.git")
        self.epc("feature", "take", branch, cwd=ws)

    def commit(self, checkout: Path, name: str = "work.txt") -> None:
        (checkout / name).write_text(f"{name}\n")
        git("add", "-A", cwd=checkout)
        git(*HOOKLESS, "commit", "-qm", f"feat: add {name}", cwd=checkout)

    def feature(self, branch: str = "feat/x", *args: str) -> tuple[Path, Path]:
        ws = self.ws if self.ws.exists() else self.workspace("app")
        self.epc("feature", "start", branch, *args, cwd=ws)
        self.log.unlink()
        return ws, ws / branch / "app"

    def task(self, task: str = "app#1.1") -> tuple[Path, Path, Path]:
        ws, feature = self.feature()
        self.epc("task", "start", task, "feat/x", cwd=ws)
        self.log.unlink()
        checkout = ws / ".tasks" / "feat/x" / task.replace("#", "-") / "app"
        self.commit(checkout)
        return ws, feature, checkout

    def plain_task(self, **entry: object) -> tuple[Path, Path, Path]:
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"].update(entry)
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("feature", "start", "feat/x", cwd=self.ws)
        self.epc("task", "start", "plain#1.1", "feat/x", cwd=self.ws)
        checkout = self.ws / ".tasks" / "feat/x" / "plain-1.1" / "plain"
        self.commit(checkout)
        return self.ws, self.ws / "feat/x" / "plain", checkout

    def branches(self, ws: Path) -> list[str]:
        return git("branch", "--format=%(refname:short)", cwd=ws / "main" / "app").splitlines()

    def publish(self, checkout: Path, branch: str = "feat/x") -> None:
        git(*HOOKLESS, "push", "-q", "origin", branch, cwd=checkout)

    def scratch(self, name: str = "app") -> Path:
        clone = Path(tempfile.mkdtemp(dir=self.dir)) / name
        run("git", "clone", "-q", self.dir / f"{name}.git", clone, cwd=self.dir)
        return clone

    def advance(self, name: str = "app", branch: str = "feat/x", path: str = "moved.txt") -> str:
        clone = self.scratch(name)
        git("checkout", "-q", branch, cwd=clone)
        self.commit(clone, path)
        git("push", "-q", "origin", branch, cwd=clone)
        return self.head("HEAD", clone)

    def mover(self, times: int, name: str = "app", branch: str = "feat/x") -> str:
        clone = self.scratch(name)
        script, count = clone.parent / "move", clone.parent / "count"
        script.write_text(f"""#!/bin/sh
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE GIT_PREFIX GIT_COMMON_DIR GIT_OBJECT_DIRECTORY
n=$(cat "{count}" 2>/dev/null || echo 0)
[ "$n" -ge {times} ] && exit 0
echo $((n + 1)) >"{count}"
cd "{clone}" && git fetch -q origin && git checkout -q -B {branch} origin/{branch} && echo "$n" >"moved-$n.txt" &&
  git add -A && git commit -qm "feat: move $n" && git push -q origin {branch}
""")
        script.chmod(0o755)
        return str(script)

    def checking(self, checkout: Path, check: object) -> None:
        data = json.loads((checkout / "epicycle.json").read_text())
        (checkout / "epicycle.json").write_text(json.dumps(dict(data, check=check)))
        git(*HOOKLESS, "commit", "-qam", "feat: set the check", cwd=checkout)

    def private_terms(self, ws: Path, *terms: str) -> None:
        (ws / ".epicycle").mkdir(exist_ok=True)
        (ws / ".epicycle" / "private-terms").write_text("".join(f"{term}\n" for term in terms))

    def rewritten(self, feature: Path) -> None:
        """The user's rewrite of feature's head commit, which adds acme.txt."""
        git("rm", "-q", "acme.txt", cwd=feature)
        (feature / "ok.txt").write_text("ok\n")
        git("add", "ok.txt", cwd=feature)
        git(
            "commit",
            "-q",
            "--amend",
            "-m",
            "feat: add ok",
            cwd=feature,
        )

    def waiting_writer(self, ws: Path) -> None:
        """Makes app a GitHub repo in an agent session without the app, whose pushes wait."""
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = "https://github.com/example/app.git"
        (ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/app")
        host.permission("example/app", "alice", "write")
        host.issue(
            "example/app",
            1,
            "alice",
            title="`feat/x`: a feature",
            body="## Tasks\n\n- [ ] `#1.1` First: In progress",
        )
        host.stored = "token"
        folder = Path(tempfile.mkdtemp(dir=self.dir))
        host.cli(folder)
        path = f"{folder}{os.pathsep}{self.env['PATH']}"
        self.env = dict(self.env, **host.env(), PATH=path, EPICYCLE_AGENT="1")

    def deny_pushes(self, remote: Path) -> None:
        hook = remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho 'the remote refuses every push' >&2\nexit 1\n")
        hook.chmod(0o755)


@functools.cache
def keys() -> Path:
    """The folder of the app's key pair, made at the first call."""
    folder = Path(tempfile.mkdtemp(prefix="epicycle-keys.", dir=tmp()))
    subprocess.run(
        ["openssl", "genrsa", "-out", str(folder / "app.pem"), "2048"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "rsa",
            "-in",
            str(folder / "app.pem"),
            "-pubout",
            "-out",
            str(folder / "app.pub"),
        ],
        check=True,
        capture_output=True,
    )
    return folder


def decoded(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class AgentCase(unittest.TestCase):
    def setUp(self) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.scratch = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(shutil.rmtree, self.scratch, True)
        self.key = self.scratch / "app.pem"
        shutil.copy(keys() / "app.pem", self.key)
        self.key.chmod(0o600)
        self.env = dict(ENV, **self.host.env())
        self.user_config = Path(self.env["XDG_CONFIG_HOME"]) / "epicycle"
        self.cache = agent_cache(self.env)

    def configure(self, app: int = 1, key: str | Path | None = None) -> None:
        self.user_config.mkdir(parents=True, exist_ok=True)
        (self.user_config / "agent.json").write_text(
            json.dumps({"app": app, "key": str(key or self.key)})
        )

    def workspace(
        self,
        *repos: str,
        agent: dict[str, object] | None = None,
        models: dict[str, str] | None = None,
        folder: str = "ws",
    ) -> Path:
        """A workspace of repos, each an owner/repo, or a name of owner's."""
        data = {
            "repos": {
                repo.split("/")[-1]: {
                    "remotes": {
                        "origin": f"https://github.com/{repo if '/' in repo else f'owner/{repo}'}.git"
                    }
                }
                for repo in repos
            }
        }
        if agent is not None:
            data["agent"] = agent
        if models is not None:
            data["harness"] = {"claude": {"models": models}}
        (self.scratch / folder).mkdir(exist_ok=True)
        (self.scratch / folder / "epicycle.json").write_text(json.dumps(data))
        return self.scratch / folder

    def token(
        self, repo: str, cwd: Path | None = None, env: Mapping[str, str] | None = None
    ) -> str:
        """agent.token of repo in cwd, else in a workspace of repo."""
        cwd = cwd or self.workspace(repo, folder="listing")
        with mock.patch.dict(os.environ, dict(self.env, **(env or {})), clear=True):
            return agent.token(repo, cwd).reveal()

    def default_repo(self, cwd: Path) -> str:
        with mock.patch.dict(os.environ, self.env, clear=True):
            return agent.default_repo(cwd, agent.workspace_config(cwd)[1])

    def refused(
        self, repo: str, cwd: Path | None = None, env: Mapping[str, str] | None = None
    ) -> str:
        """The refusal's message, one line."""
        with self.assertRaises(config.ConfigError) as caught:
            self.token(repo, cwd, env)
        message = str(caught.exception)
        self.assertEqual(len(message.splitlines()), 1, message)
        return message

    def jwts(self) -> list[str]:
        return [header.split(" ", 1)[1] for _, _, header in self.host.authorizations if header]

    def claims(self, token: str) -> dict[str, Any]:
        return json.loads(decoded(token.split(".")[1]))


def add_upstream(case: HostCase) -> Path:
    """Lists up/repo as the upstream of the workspace's repo; returns its bare repository."""
    upstream = case.ws / ".remotes" / "up.git"
    git("clone", "-q", "--bare", str(case.ws / ".remotes" / "repo.git"), str(upstream), cwd=case.ws)
    data = json.loads((case.ws / "epicycle.json").read_text())
    data["repos"]["repo"]["remotes"]["upstream"] = "https://github.com/up/repo.git"
    (case.ws / "epicycle.json").write_text(json.dumps(data))
    primary = case.ws / "main" / "repo"
    git("remote", "add", "upstream", str(upstream), cwd=primary)
    sent = "+refs/epicycle/sent/*:refs/epicycle/sent/*"
    git("config", "--add", "remote.origin.fetch", sent, cwd=primary)
    case.host.repo(REPO, parent="up/repo")
    case.host.repo("up/repo")
    case.host.fork_remotes(REPO, case.ws / ".remotes" / "repo.git", upstream)
    return upstream


class UpstreamCase(HostCase):
    """The feature feat/x of issue 12, started in a repo whose entry lists the upstream up/repo."""

    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.primary = self.ws / "main" / "repo"
        self.origin = self.ws / ".remotes" / "repo.git"
        self.upstream = add_upstream(self)
        self.host.feature(REPO, 12, "feat/x")
        self.epc("feature", "start", "feat/x")
        self.feature = self.ws / "feat/x" / "repo"

    def list_upstream(self, url: str | None) -> None:
        """Lists url as the repo's upstream; None drops the upstream from its entry."""
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["remotes"].pop("upstream")
        if url:
            data["repos"]["repo"]["remotes"]["upstream"] = url
        (self.ws / "epicycle.json").write_text(json.dumps(data))

    def head(self, ref: str = "feat/x") -> str:
        return git("rev-parse", ref, cwd=self.primary)

    def advance(self, remote: Path, name: str, message: str = "") -> str:
        """Pushes a commit of the file name to the default branch of remote; returns it."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "scratch"
        git("clone", "-q", str(remote), str(scratch), cwd=self.ws)
        sha = self.commit(scratch, message or f"feat: add {name}", name=name)
        git("push", "-q", "origin", "main", cwd=scratch)
        return sha

    def work(self, name: str = "work.txt", message: str = "feat: work") -> str:
        """Pushes a commit of the file name to the feature; returns it."""
        sha = self.commit(self.feature, message, name=name)
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.feature)
        return sha


class ReadyCase(UpstreamCase):
    """feat/x with one reviewed and checked commit on origin, its tasks done and its message set."""

    def setUp(self) -> None:
        super().setUp()
        self.host.set_status(REPO, 12, "In progress")
        self.host.end_tasks(REPO, 12)
        self.write("feat: a feature\n\nIt works, closes #7.")
        self.pass_gates(self.work())

    def pass_gates(self, sha: str) -> None:
        git("config", "branch.feat/x.epicycleChecked", sha, cwd=self.primary)
        self.host.review_record(REPO, 12, sha)

    def text(self) -> str:
        return self.host.issues[REPO][12]["body"]

    def write(self, message: str) -> None:
        """Puts message under Upstream, in place of the one there."""
        tasks = self.text()[self.text().index("## Tasks") :]
        ahead = self.text().partition("## Upstream")[0].partition("## Tasks")[0]
        section = f"## Upstream\n\n```\n{message}\n```\n\n"
        self.host.edit(REPO, 12, body=f"{ahead}{section}{tasks}")

    def assigned(self) -> list[str]:
        return [held["login"] for held in self.host.issues[REPO][12]["assignees"]]

    def ready(self, **env: str) -> str:
        """What epc feature ready prints, or its refusal, run in this process."""
        out, held = io.StringIO(), os.getcwd()
        os.chdir(self.ws)
        try:
            with mock.patch.dict(
                os.environ, epc_env({**ENV, **self.host.env(), **env}), clear=True
            ):
                provider.MERGED.clear()
                tracking.SENT.clear()
                send.ready("feat/x", cwd=self.ws, out=out)
        except Failure as error:
            return f"refused: {error}"
        finally:
            os.chdir(held)
        return out.getvalue()

    def asked(self) -> str | None:
        (item,) = [text for text in body.boxes(self.text())[0] if "**Send.**" in text] or [None]
        return item

    def assert_refused(self, *parts: str, **env: str) -> None:
        """The gate named by parts refuses, and the issue stays as it was."""
        self.host.writes.clear()
        said = self.ready(**env)
        self.assertTrue(said.startswith("refused: "), said)
        for part in parts:
            self.assertIn(part, said)
        # The mint of the app's token and a read of gh's login are no write on the issue.
        reads = ("/access_tokens", "/stub/gh")
        writes = [path for path, _ in self.host.writes if not path.endswith(reads)]
        self.assertEqual(writes, [])

    def sent_pull(self, sha: str, number: int = 5, author: str = "alice", **fields: Any) -> None:
        """A PR in up/repo from send/feat/x of the fork, at sha; the user's PR 5 by default."""
        closed = fields.pop("closed_at", None)
        fields |= {"head": "send/feat/x", "head_repo": REPO, "sha": sha}
        self.host.pull("up/repo", number, author, **fields)
        if closed:
            self.host.pulls["up/repo"][number]["closed_at"] = closed


class SendCase(ReadyCase):
    """feat/x with its item Send; the user's git and gh in a terminal."""

    def setUp(self) -> None:
        super().setUp()
        self.ready()
        self.host.writes.clear()
        self.opened: list[str] = []

    def send(
        self,
        branch: str = "feat/x",
        env: Mapping[str, str | None] | None = None,
        answer: str = "y",
        terminal: bool = True,
    ) -> str:
        """What epc feature send prints, or its refusal, run in this process.
        env: variables to set, or to drop where None. answer: what the user types.
        opened gets each page it opens, status its exit status."""
        given = {**ENV, **self.host.env(), "CLAUDE_CODE_CHILD_SESSION": None, **(env or {})}
        kept = {name: value for name, value in given.items() if value is not None}
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, epc_env(kept), clear=True),
            mock.patch("webbrowser.open", self.opened.append),
            mock.patch("sys.stdin", mock.Mock(isatty=lambda: terminal)),
            mock.patch("builtins.input", lambda: answer),
            contextlib.redirect_stdout(out),
        ):
            tracking.SENT.clear()
            try:
                self.status = send.send(branch, cwd=self.ws, out=out)
            except Failure as error:
                return f"refused: {error}"
        return out.getvalue()

    def pushed(self, branch: str = "feat/x") -> str:
        """Origin's commit of the send branch; empty for none."""
        found = git(
            "for-each-ref", "--format=%(objectname)", f"refs/heads/send/{branch}", cwd=self.origin
        )
        return found

    def assert_unsent(self, *parts: str, env: Mapping[str, str | None] | None = None) -> None:
        said = self.send(env=env)
        self.assertTrue(said.startswith("refused: "), said)
        for part in parts:
            self.assertIn(part, said)
        self.assertEqual((self.pushed(), self.opened), ("", []))

    def form(self) -> tuple[str, dict[str, str]]:
        """(the address of the one page opened, its query)."""
        (page,) = self.opened
        address, _, query = page.partition("?")
        return address, dict(urllib.parse.parse_qsl(query))

    def configured(self, *entries: tuple[str, str]) -> dict[str, str]:
        found = {"GIT_CONFIG_COUNT": str(len(entries))}
        for index, (key, value) in enumerate(entries):
            found |= {f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value}
        return found


class ReworkCase(SendCase):
    """feat/x sent once, its upstream PR 5 open and its item Send gone."""

    def setUp(self) -> None:
        super().setUp()
        self.send()
        self.first = self.pushed()
        self.sent_pull(self.first)
        self.ready()
        self.opened.clear()

    def again(self, name: str = "more.txt", message: str = "feat: rework") -> str:
        """Commits rework to the feature, and has its item Send put; returns the commit."""
        sha = self.work(name)
        self.hand(message)
        return sha

    def hand(self, message: str) -> None:
        """Has the item Send put for the feature's head, under message."""
        self.pass_gates(self.head())
        self.write(message)
        self.ready()
        self.assertIn(self.head(), self.asked() or "")

    def maintain(self, *command: str, force: bool = False) -> str:
        """Pushes what git makes of command on the send branch, by a maintainer; returns it.
        Without a command, a commit of theirs.txt."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "send"
        git("clone", "-q", "-b", "send/feat/x", str(self.origin), str(scratch), cwd=self.ws)
        git("config", "user.name", "Kim", cwd=scratch)
        git("config", "user.email", "kim@example.invalid", cwd=scratch)
        git("remote", "add", "upstream", str(self.upstream), cwd=scratch)
        git("fetch", "-q", "upstream", cwd=scratch)
        if command:
            git(*command, cwd=scratch)
        else:
            self.commit(scratch, "fix: a maintainer's", name="theirs.txt")
        git("push", "-q", *["-f"] * force, "origin", "send/feat/x", cwd=scratch)
        made = git("rev-parse", "HEAD", cwd=scratch)
        self.sent_pull(made)
        return made

    def land(self, method: str, base: str = "main", author: str = "alice") -> str:
        """Merges the upstream PR of author into base by method;
        returns the commit the host names as the merge's."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "land"
        git("clone", "-q", str(self.upstream), str(scratch), cwd=self.ws)
        git("fetch", "-q", str(self.origin), "send/feat/x", cwd=scratch)
        git("checkout", "-q", base, cwd=scratch)
        head = self.pushed()
        merge = land(git, scratch, head, method, "feat: a feature (#5)")
        git("push", "-q", "origin", base, f"{head}:refs/pull/5/head", cwd=scratch)
        closed = "2999-01-01T00:00:00Z"
        self.sent_pull(
            head, author=author, merged=True, merge_commit=merge, closed_at=closed, base=base
        )
        return merge

    def rewrite(self, *command: str) -> str:
        """Pushes with force what git makes of command on the send branch; returns it."""
        return self.maintain(*command, force=True)

    def files(self, commit: str) -> list[str]:
        return git("ls-tree", "--name-only", commit, cwd=self.origin).split()


TASKS = "## Tasks\n\n- [ ] `#12.2` Second: Planned"


FEATURE = f"{TASKS}\n\n## Decisions\n\n- **Feature rule.** The feature decides.\n"


EPIC = "## Aim\n\nAn aim.\n\n## Decisions\n\n- **Epic rule.** The epic decides.\n"


RECORD = re.compile(r"<!-- epc-review (\{.*\}) -->")


class ReviewCase(HostCase):
    repos = ("repo",)

    def setUp(self) -> None:
        super().setUp()
        self.workspace(*self.repos)
        self.primary = self.ws / "main" / "repo"

    def epc(self, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """Adds to a round without --commit the head its item's reviewers would read."""
        if args[:2] == ("review", "record") and {"--xl", "--lg", "--md"} & set(args):
            if "--commit" not in args:
                args = (*args, *(arg for sha in self.read(args[2]) for arg in ("--commit", sha)))
        return super().epc(*args, **kwargs)

    def read(self, item: str) -> list[str]:
        """The head of the task branch of item, of main for an epic, else of feat/x;
        main's where the primary lacks that branch."""
        task = re.fullmatch(r"repo#([0-9.]+)", item)
        ref = f"task/feat/x/repo-{task[1]}" if task else "main" if item.endswith("33") else "feat/x"
        found = git("for-each-ref", "--format=%(objectname)", f"refs/heads/{ref}", cwd=self.primary)
        return [found or self.head("main")]

    def rule(self, item: str, lines: str, **kwargs: Any) -> None:
        """Records the rulings of lines on item's round 1,
        and refutes each suggestion there that lines leave out and that has no ruling."""
        lines += "".join(
            f"{number}. refuted: not taken\n"
            for number in self.open_suggestions(item)
            if not re.search(rf"^{number}\.", lines, re.MULTILINE)
        )
        path = self.file("rulings", lines)
        self.epc("review", "record", item, "--round", "1", "--file", path, **kwargs)

    def open_suggestions(self, item: str) -> list[int]:
        """The numbers of the suggestions without a ruling in round 1 of item's review."""
        named = item.rsplit("#", 1)[-1]
        number, _, task = named.partition(".")
        keys = (f"#{named}",) if task else ("feature", "epic")
        comments = self.host.answers.get(f"/repos/{REPO}/issues/{number}/comments", [])
        found = [re.match(r"<!-- epc-review (\{.*\}) -->", held["body"]) for held in comments]
        records = [json.loads(match[1]) for match in found if match]
        findings = next(
            (data["rounds"][0]["findings"] for data in records if data["review"] in keys), []
        )
        return [
            at
            for at, finding in enumerate(findings, 1)
            if finding["kind"] == "suggestion" and not finding.get("ruling")
        ]

    def settle(self, item: str) -> str:
        """The last line of the record of item's round 1 with findings."""
        return (
            "next: settle the findings, then rule on each: "
            f"run `epc review record {item} --round 1 --file <rulings>`\n"
        )

    def file(self, name: str, text: str) -> str:
        path = self.ws / name
        path.write_text(text)
        return str(path)

    def shown(self, kind: str, *args: str) -> str:
        """The text of epc review view args past the rules of kind and the line that ends them."""
        rules, end, text = self.epc("review", "view", *args).stdout.partition(
            "\n".join(["", *review.rules("End"), "", ""])
        )
        self.assertTrue(end)
        self.assertEqual(rules, "\n".join([*review.rules(kind), ""]))
        return text

    def comments(self, number: int) -> list[dict[str, Any]]:
        return self.host.answers[f"/repos/{REPO}/issues/{number}/comments"]

    def record(self, number: int, key: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Returns (its comment, its data)."""
        found = [
            (comment, json.loads(match.group(1)))
            for comment in self.comments(number)
            if (match := RECORD.match(comment["body"]))
        ]
        found = [(comment, data) for comment, data in found if data["review"] == key]
        self.assertEqual(len(found), 1, self.comments(number))
        return found[0]

    def head(self, ref: str, primary: Path | None = None) -> str:
        return git("rev-parse", ref, cwd=primary or self.primary)

    def spans(self, data: dict[str, Any]) -> list[tuple[tuple[str, str], ...]]:
        return [
            tuple((span["from"], span["to"]) for span in held["ranges"]) for held in data["rounds"]
        ]

    def task_review(self) -> Path:
        self.feature_issue(body=FEATURE, number=12)
        return self.task("2", number=12)

    def feature_pull(self) -> str:
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=FEATURE)
        self.host.pull(
            REPO, 13, "alice", head="feat/x", base="main", draft=True, body="- Closes #12"
        )
        start = self.head("main")
        self.epc("feature", "start", "feat/x")
        self.commit(self.ws / "feat/x" / "repo", "feat: work", name="feature.txt")
        self.commit(self.primary, "chore: main moves", name="main.txt")
        return start

    def merged(
        self, repo: str, number: int, pull: int, branch: str, name: str = "repo"
    ) -> tuple[str, str]:
        """Returns (main's commit before the merge, the merge)."""
        primary = self.ws / "main" / name
        self.host.issue(
            repo,
            number,
            "alice",
            title=f"`{branch}`: a feature",
            body=FEATURE,
            state="closed",
        )
        git("checkout", "-q", "-b", branch, cwd=primary)
        sha = self.commit(primary, "feat: work", name="feature.txt")
        git("checkout", "-q", "main", cwd=primary)
        before = self.commit(primary, "chore: main moves", name="main.txt")
        git("merge", "-q", "--no-ff", "-m", f"Merge {branch}", branch, cwd=primary)
        git("push", "-q", "origin", "main", cwd=primary)
        self.host.pull(
            repo,
            pull,
            "alice",
            head=branch,
            base="main",
            merged=True,
            body=f"- Closes #{number}",
            sha=sha,
        )
        return before, self.head("main", primary)

    def epic(self, state: str = "open") -> tuple[str, str]:
        """Returns (main's commit before the merge, the merge)."""
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC, state=state)
        self.host.sub_issues(REPO, 33, (REPO, 12))
        return self.merged(REPO, 12, 13, "feat/x")


SECTIONS = "## `#12.1` First\n\nThe first.\n\n## `#12.2` Second\n\nThe second.\n"


LINES = f"- [x] `#12.1` First: {COMMIT}\n- [ ] `#12.2` Second: Planned"


BODY = f"- Epic: #33\n\n## Tasks\n\n{LINES}\n\n## Decisions\n\n- **one.** A Decision.\n\n{SECTIONS}"


class TaskCase(HostCase):
    def feature(self, body: str = BODY) -> None:
        self.workspace("repo")
        self.feature_issue(body=body, number=12)

    def section(self, name: str, text: str) -> str:
        path = self.ws / name
        path.write_text(text)
        return str(path)

    def unwritten(self) -> None:
        self.assertEqual([path for path, _ in self.host.writes if path == ISSUE], [])


class TaskStartCase(TaskCase):
    def started(self, body: str = BODY) -> Path:
        self.feature(body)
        self.epc("feature", "start", "feat/x")
        return self.ws / "feat/x" / "repo"

    def checkout(self, task: str = "repo#12.2", branch: str = "feat/x") -> Path:
        return self.ws / ".tasks" / branch / task.replace("#", "-") / "repo"

    def no_task(self) -> None:
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertNotIn("task/", git("branch", "--list", "task/*", cwd=self.ws / "main" / "repo"))


class SessionCase(unittest.TestCase):
    """A Session of the host stub, without a workspace."""

    def setUp(self) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo(PROVIDER_REPO)
        patched = mock.patch.dict(os.environ, self.host.env())
        patched.start()
        self.addCleanup(patched.stop)

    @property
    def session(self) -> provider.Session:
        """A Session that has read nothing."""
        return provider.Session(provider.GitHub(), TOKEN)


ORG = "owner"


OTHER = f"{ORG}/other"


AGENT = "octo-agent"


class DoctorHostCase(KitTest):
    def setUp(self) -> None:
        super().setUp()
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo(PROVIDER_REPO)
        self.host.settings(PROVIDER_REPO)
        self.ws = self.dir / "ws"
        for folder in ("ws", "cache"):
            copy_tree(template() / folder, self.dir / folder)
        self.harness(self.ws / "main" / "consumer")
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["consumer"]["remotes"]["origin"] = f"https://github.com/{PROVIDER_REPO}.git"
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.env = dict(self.env, **self.host.env())

    def doctor(self) -> list[str]:
        run = self.epc(self.ws, "doctor")
        self.assertEqual(self.host.writes, [])
        self.assertEqual(run.stderr, "")
        return [line for line in run.stdout.splitlines() if PROVIDER_REPO in line]


class DoctorCase(DoctorHostCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.answers[f"/users/{AGENT}"] = {"login": AGENT, "type": "User"}
        self.primary = self.ws / "main" / "consumer"

    def app(self, installed: tuple[str, ...] = (PROVIDER_REPO,)) -> None:
        folder = Path(self.env["XDG_CONFIG_HOME"]) / "epicycle"
        folder.mkdir(mode=0o700, exist_ok=True)
        key = folder / "agents.pem"
        key.write_text(hoststub.app_key())
        key.chmod(0o600)
        (folder / "agent.json").write_text(json.dumps({"app": 1, "key": str(key)}))
        self.host.app(installed=list(installed))

    def organization(self) -> None:
        """REPO in an organization, AGENT named; its rules ask the team captains."""
        self.host.settings(PROVIDER_REPO)
        self.host.organization(ORG)
        self.host.permission(PROVIDER_REPO, AGENT, "write")
        self.host.team(PROVIDER_REPO, 1, "captains")
        self.host.team_approval(PROVIDER_REPO, 1)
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
        copy_tree(self.primary, other)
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


# `PROBE <record> <lock/check>`: appends a JSON line to record: whether lock/check is locked,
# the marker.
PROBE = r"""
import fcntl, json, os, sys
record, check = sys.argv[1], sys.argv[2]
fd = os.open(check, os.O_RDWR)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    held = False
except OSError:
    held = True
os.close(fd)
with open(record, "a") as f:
    f.write(json.dumps({"held": held, "marker": os.environ.get("EPICYCLE_TURN")}) + "\n")
"""


# `HOLD <started> <release>`: marks started, then waits for release.
HOLD = r"""
import os, sys, time
open(sys.argv[1], "w").close()
while not os.path.exists(sys.argv[2]):
    if not os.path.isdir(os.path.dirname(sys.argv[2])):
        sys.exit(1)
    time.sleep(0.02)
"""


# `RUNNING <started> <release> [<late>]`: writes its pid to started, waits for release,
# then writes late.
RUNNING = r"""
import os, sys, time
with open(sys.argv[1] + ".part", "w") as f:
    f.write(str(os.getpid()))
os.replace(sys.argv[1] + ".part", sys.argv[1])
while not os.path.exists(sys.argv[2]):
    if not os.path.isdir(os.path.dirname(sys.argv[2])):
        sys.exit(1)
    time.sleep(0.02)
if len(sys.argv) > 3:
    open(sys.argv[3], "w").close()
"""


# `ENDED <pid>`: prints whether process pid has ended, a zombie counting as ended.
# Reads /proc where it exists, else ps.
ENDED = r"""
import os, subprocess, sys
if os.path.isdir("/proc/self"):
    try:
        with open(f"/proc/{sys.argv[1]}/stat") as stat:
            data = stat.read()
        state = data[data.rindex(")") + 2:].split()[0]
    except OSError:
        state = ""
else:
    state = subprocess.run(["ps", "-o", "stat=", "-p", sys.argv[1]], capture_output=True, text=True).stdout.strip()
print("running" if state and not state.startswith("Z") else "ended")
"""


MESSAGE = "feat: land the work"


# Longer than a short DRAIN.
PAUSE = 2


class TurnCase(WorktreeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.check = self.dir / "cache" / "lock" / "check"
        self.record = self.dir / "record"
        self.probe_script = self.dir / "probe.py"
        self.probe_script.write_text(PROBE)
        self.releases, self.processes = [], []
        self.addCleanup(self.stop_all)

    def stop_all(self) -> None:
        for release in self.releases:
            release.touch()
        for process in self.processes:
            try:
                process.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def until(self, predicate: Callable[[], object], what: str) -> None:
        deadline = time.monotonic() + TIMEOUT
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}")
            time.sleep(0.02)

    def probe(self) -> str:
        return shlex.join(
            [sys.executable, "-B", str(self.probe_script), str(self.record), str(self.check)]
        )

    def start(
        self,
        argv: Sequence[object],
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        group: bool = False,
    ) -> tuple[subprocess.Popen[bytes], Path, Path]:
        """(the process, the stdout file, the stderr file)."""
        n = len(self.processes)
        out, err = self.dir / f"started-{n}.out", self.dir / f"started-{n}.err"
        with open(out, "w") as stdout, open(err, "w") as stderr:
            process = subprocess.Popen(
                [str(a) for a in argv],
                cwd=cwd or self.dir,
                env=env or self.env,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=group,
            )
        self.processes.append(process)
        return process, out, err

    def hold(self) -> Path:
        """The release file: making it ends the turn."""
        n = len(self.releases)
        started, release = self.dir / f"held-{n}", self.dir / f"release-{n}"
        self.releases.append(release)
        self.start(
            [KIT_BIN / "epc", "lock", "--", sys.executable, "-B", "-c", HOLD, started, release]
        )
        self.until(started.exists, "the held turn")
        return release

    def piped(
        self, argv: Sequence[object], cwd: Path, merged: bool = False
    ) -> subprocess.Popen[bytes]:
        """argv with stdin and stderr pipes, in a process group of its own,
        which is killed where argv still runs at the test's end.
        merged: stdout and stderr share one pipe, process.stdout."""
        process = subprocess.Popen(
            [str(a) for a in argv],
            cwd=cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE if merged else subprocess.DEVNULL,
            stderr=subprocess.STDOUT if merged else subprocess.PIPE,
            start_new_session=True,
        )

        def stop() -> None:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()

        self.addCleanup(stop)
        return process

    def unread(
        self, argv: Sequence[object], cwd: Path, first: str, merged: bool = False
    ) -> subprocess.Popen[bytes]:
        """argv as piped runs it, the pipe of its stderr closed by the reader
        once first shows there."""
        process = self.piped(argv, cwd, merged)
        stderr, seen = process.stdout if merged else process.stderr, bytearray()
        assert stderr is not None

        def shows() -> bool:
            if select.select([stderr], [], [], 0)[0]:
                seen.extend(os.read(stderr.fileno(), 4096))
            return first.encode() in seen

        self.until(shows, f"{first!r} on stderr")
        stderr.close()
        return process

    def short_drain(self) -> Path:
        """An epc, copied from the kit, whose DRAIN is short."""
        kit = self.dir / "kit"
        if not kit.exists():
            for part in ("bin", "lib"):
                shutil.copytree(ROOT / part, kit / part)
            source = kit / "lib" / "epicycle" / "turn.py"
            text = source.read_text()
            self.assertIn("DRAIN = 1.0\n", text)
            source.write_text(text.replace("DRAIN = 1.0\n", "DRAIN = 0.05\n"))
        return kit / "bin" / "epc"

    def start_on(self, write: int, argv: Sequence[object], cwd: Path) -> subprocess.Popen[bytes]:
        """argv in a process group of its own, which is killed where argv still runs
        at the test's end. write, closed here, is its stderr."""
        process = subprocess.Popen(
            [str(a) for a in argv],
            cwd=cwd,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=write,
            start_new_session=True,
        )
        os.close(write)

        def stop() -> None:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()

        self.addCleanup(stop)
        return process

    @contextlib.contextmanager
    def paused(
        self,
        args: Sequence[object],
        cwd: Path,
        ended: Callable[[], object],
        blocking: bool = True,
    ) -> Generator[tuple[subprocess.Popen[bytes], IO[bytes]]]:
        """An epc of short_drain with args, its stderr a pipe that nothing reads.
        Yields it and the pipe's read end once ended() is true, another request has had
        the check turn, and PAUSE seconds more have passed with epc still running."""
        read, write = os.pipe()
        os.set_blocking(write, blocking)
        with open(read, "rb") as stream:
            argv = [sys.executable, "-B", self.short_drain(), *args]
            process = self.start_on(write, argv, cwd)
            self.until(ended, "the end of the check or steps")
            argv = [KIT_BIN / "epc", "lock", "--", "true"]
            subprocess.run(argv, cwd=self.dir, env=self.env, check=True, timeout=TIMEOUT)
            time.sleep(PAUSE)
            self.assertIsNone(process.poll())
            yield process, stream

    def waits(self, argv: Sequence[object], cwd: Path | None) -> tuple[int, str, str]:
        """(its exit status, its stdout, its stderr)."""
        release = self.hold()
        process, out, err = self.start(argv, cwd=cwd)
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        self.assertIsNone(process.poll())
        self.assertEqual(records(self.record), [])
        release.touch()
        status = process.wait(timeout=TIMEOUT)
        return status, out.read_text(), err.read_text()

    def in_turn(self) -> None:
        (found,) = records(self.record)
        self.assertTrue(found["held"])
        self.assertTrue(
            found["marker"].endswith(f":{os.path.realpath(self.check)}"), found["marker"]
        )

    def epc_argv(self, *args: object) -> list[object]:
        return [sys.executable, "-B", EPC, *args]

    def finish(
        self,
        task: str,
        *args: object,
        ok: bool = True,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [str(a) for a in self.epc_argv("task", "finish", task, "feat/x", "-m", MESSAGE, *args)],
            cwd=cwd or self.ws,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result

    def hooked(self, check: object) -> tuple[Path, Path]:
        """(the feature worktree, the task worktree)."""
        ws, feature = self.feature()
        self.set_check(feature, check)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.commit(checkout)
        return feature, checkout

    def set_check(self, feature: Path, check: object) -> None:
        data = json.loads((feature / "epicycle.json").read_text())
        data["check"] = check
        (feature / "epicycle.json").write_text(json.dumps(data))
        git(*HOOKLESS, "commit", "-qam", "chore: set the check", cwd=feature)

    def standalone(self, config: Mapping[str, object] | None = None) -> Path:
        """A repository outside any workspace, config its epicycle.json."""
        path = self.dir / "alone"
        run("git", "init", "-q", "-b", "main", path, cwd=self.dir)
        if config is not None:
            (path / "epicycle.json").write_text(json.dumps(config))
        (path / "README.md").write_text("# alone\n")
        git("add", "-A", cwd=path)
        git("commit", "-qm", "chore: start", cwd=path)
        return path

    def plain(self, **entry: object) -> tuple[Path, Path]:
        """(the feature worktree, the task worktree)."""
        return self.plain_task(**entry)[1:]

    def kept(self, feature: Path, checkout: Path, task: str, head: str) -> str:
        """The task worktree's branch."""
        self.assertEqual(self.head("HEAD", feature), head)
        branch = f"task/feat/x/{task.replace('#', '-')}"
        self.assertEqual(git("branch", "--show-current", cwd=checkout), branch)
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")
        return branch

    def unchanged(self, feature: Path, checkout: Path, task: str, head: str, stderr: str) -> None:
        branch = self.kept(feature, checkout, task, head)
        self.assertIn(
            f"; feat/x stays at {head[:12]}: merge feat/x into {branch} in {checkout}", stderr
        )
        self.assertIn(f"run `epc task finish {task} feat/x -m <message>` again", stderr)

    def finish_refused(
        self, feature: Path, checkout: Path, task: str, head: str, stderr: str
    ) -> None:
        self.kept(feature, checkout, task, head)
        self.assertTrue(
            stderr.endswith(
                f"; feat/x stays at {head[:12]}; run `epc task finish {task} feat/x -m "
                "<message>` again\n"
            ),
            stderr,
        )
        self.assertNotIn("fix the failure", stderr)

    def running(self, *late: object) -> tuple[str, Path]:
        """(the command, its started file)."""
        started, release = self.dir / "running-started", self.dir / "running-release"
        self.releases.append(release)
        return shlex.join(
            [sys.executable, "-B", "-c", RUNNING, str(started), str(release), *map(str, late)]
        ) + "; true", started

    def ended_while_running(
        self, argv: Sequence[object], cwd: Path, started: Path, signum: int = signal.SIGTERM
    ) -> int:
        """Asserts argv exits 128 + signum; returns the check's pid."""
        process, out, err = self.start(argv, cwd=cwd)
        self.until(started.exists, "the running check")
        process.send_signal(signum)
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signum, out.read_text() + err.read_text()
        )
        self.assertNotIn("Traceback", err.read_text())
        return int(started.read_text())

    def ended_before_the_next_request(self, pid: int) -> None:
        result = subprocess.run(
            [str(KIT_BIN / "epc"), "lock", "--", sys.executable, "-B", "-c", ENDED, str(pid)],
            cwd=self.dir,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertEqual((result.returncode, result.stdout), (0, "ended\n"), result.stderr)

    def end(self, pid: int) -> None:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        self.until(lambda: self.gone(pid), f"the process {pid} to end")

    @staticmethod
    def gone(pid: int) -> bool:
        try:
            with open(f"/proc/{pid}/stat") as stat:
                data = stat.read()
            return data[data.rindex(")") + 2 :].split()[0] == "Z"
        except FileNotFoundError:
            if os.path.isdir("/proc/self"):
                return True
        except OSError:
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def free(self) -> None:
        result = subprocess.run(
            [str(KIT_BIN / "epc"), "lock", "--", "true"],
            cwd=self.dir,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""))


class MergedCase(WorktreeTestCase):
    """A base that merged a parent: the merged PRs of a host stub, origin a bare repo."""

    LINES = "one\ntwo\nthree\nfour\nfive\n"

    def setUp(self) -> None:
        super().setUp()
        self.workspace("app")
        self.main = self.ws / "main" / "app"
        self.bare = self.dir / "app.git"
        self.other = self.scratch()
        self.write(self.other, "lines.txt", self.LINES)
        git("push", "-q", "origin", "main", cwd=self.other)
        git("pull", "-q", "origin", "main", cwd=self.main)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = "https://github.com/example/app.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo("example/app")
        self.env = dict(self.env, **self.host.env())

    def write(self, checkout: Path, name: str, text: str) -> str:
        (checkout / name).write_text(text)
        git("add", "-A", cwd=checkout)
        git("commit", "-qm", f"feat: write {name}", cwd=checkout)
        return self.head("HEAD", checkout)

    def line(self, checkout: Path, old: str, new: str) -> str:
        text = (checkout / "lines.txt").read_text()
        return self.write(checkout, "lines.txt", text.replace(f"{old}\n", f"{new}\n"))

    def branch(self, name: str, start: str = "main") -> Path:
        """A clone holding the new branch name from origin's start, pushed."""
        clone = self.scratch()
        git("checkout", "-q", "-b", name, f"origin/{start}", cwd=clone)
        git("push", "-q", "origin", name, cwd=clone)
        return clone

    def pushed(self, clone: Path) -> None:
        git("push", "-q", "origin", "HEAD", cwd=clone)

    def taken(self, name: str) -> Path:
        """The feature worktree of the branch name, origin's where it holds one."""
        on_origin = git("branch", "--list", name, cwd=self.bare)
        return self.started(name, verb="take" if on_origin else "start")

    def started(self, name: str, *args: str, verb: str = "start") -> Path:
        """The feature worktree of a branch without a feature issue: a start's issue is dropped
        from the host."""
        held = set(self.host.issues.get("example/app", {}))
        self.epc("feature", verb, name, "--title", "a feature", *args, cwd=self.ws)
        for number in set(self.host.issues.get("example/app", {})) - held:
            del self.host.issues["example/app"][number]
            del self.host.answers[f"/repos/example/app/issues/{number}"]
        return self.ws / name / "app"

    def land(
        self,
        number: int,
        clone: Path,
        method: str = "squash",
        fork: bool = False,
        base: str = "main",
    ) -> str:
        """Merges the head of clone into base as PR number, by method (hoststub.land)."""
        head, name = self.head("HEAD", clone), git("branch", "--show-current", cwd=clone)
        git("push", "-q", "origin", f"HEAD:refs/pull/{number}/head", cwd=clone)
        lander = self.scratch()
        git("checkout", "-q", base, cwd=lander)
        git("fetch", "-q", "origin", f"refs/pull/{number}/head", cwd=lander)
        landed = land(git, lander, head, method, f"feat: land (#{number})")
        git("push", "-q", "origin", base, cwd=lander)
        self.merged_pull(number, name, head, landed, "bob/app" if fork else None, base)
        return landed

    def merged_pull(
        self,
        number: int,
        name: str,
        head: str,
        commit: str,
        head_repo: str | None = None,
        base: str = "main",
    ) -> None:
        self.host.pull(
            "example/app",
            number,
            "alice",
            base=base,
            head=name,
            head_repo=head_repo,
            merged=True,
            sha=head,
            merge_commit=commit,
        )
        self.host.stamp("example/app", number, "2999-01-01T00:00:00Z")

    def on_main(self, old: str, new: str) -> str:
        clone = self.scratch()
        self.line(clone, old, new)
        self.pushed(clone)
        return self.head("HEAD", clone)

    def merge(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = self.epc("feature", "merge", *args, cwd=self.ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        self.assertEqual(git("for-each-ref", "refs/epicycle", "refs/replace", cwd=self.main), "")
        return result

    def lines(self, checkout: Path) -> list[str]:
        return (checkout / "lines.txt").read_text().split()

    def changed(self, checkout: Path) -> list[str]:
        """The files the feature's PR shows."""
        git("fetch", "-q", "origin", cwd=checkout)
        return git("diff", "--name-only", "origin/main...HEAD", cwd=checkout).split()

    def stacked(self) -> tuple[Path, Path]:
        """Returns (the parent's clone, the child's worktree): the parent changes line one,
        the child holds that change and its own file."""
        parent = self.branch("feat/parent")
        self.line(parent, "one", "parent")
        self.pushed(parent)
        child = self.branch("feat/x", "feat/parent")
        self.write(child, "child.txt", "child\n")
        self.pushed(child)
        return parent, self.taken("feat/x")

    def lacked(self, number: int, name: str, base: str = "main") -> list[str]:
        """The commits that `epc pr ready` finds the open PR number of name to lack."""
        git("fetch", "-q", "--prune", "origin", cwd=self.main)
        head = self.head(f"origin/{name}", self.main)
        self.host.pull("example/app", number, "alice", base=base, head=name, sha=head, draft=True)
        with mock.patch.dict(os.environ, self.env, clear=True):
            provider.MERGED.clear()
            ws = config.load_workspace(self.ws)
            pull = self.host_session().pull("example/app", number)
            return history.lacked_grafts(ws, "app", pull)

    def revert(self, commit: str, name: str = "main") -> Path:
        """Reverts commit of main on the branch name, new but for main. Returns the clone."""
        clone = self.scratch() if name == "main" else self.branch(name)
        merge = git("rev-list", "--no-walk", "--merges", commit, cwd=clone)
        git("revert", "--no-edit", *(("-m", "1") if merge else ()), commit, cwd=clone)
        self.pushed(clone)
        return clone

    def push_file(self, name: str) -> None:
        clone = self.scratch()
        self.write(clone, name, f"{name}\n")
        self.pushed(clone)

    def host_session(self) -> provider.Session:
        host = tracking.served(config.load_workspace(self.ws), "app")[0]
        assert host is not None
        return provider.session_of(host)

    def one_task_issue(self, branch: str) -> None:
        self.host.issue(
            "example/app",
            12,
            "alice",
            title=f"`{branch}`: a feature",
            body="## Tasks\n\n- [ ] `#12.1` One: Planned",
        )


CHECKED = "epicycleChecked"


def starts(line: str) -> bool:
    """Whether line names a task that can start."""
    return ": can start (" in line


def step_lines(lines: list[str]) -> list[str]:
    """The lines of `epc next` ahead of the work in progress and the one on the autopilot,
    those of tasks that can start and the one on issues that are not planned aside."""
    ends = (steps.IN_PROGRESS, steps.NO_AUTOPILOT)
    ahead = lines[: next((at for at, line in enumerate(lines) if line in ends), len(lines))]
    return [line for line in ahead if not starts(line) and " not planned: " not in line]


class StepsCase(HostCase):
    repos = ("repo",)

    def setUp(self) -> None:
        super().setUp()
        self.workspace(*self.repos)
        self.primary = self.ws / "main" / "repo"
        self.count = 0
        self.taking: set[tuple[str, str]] = set()

    def due(self, branch: str, number: int, repo: str = "repo") -> None:
        """Makes the draft PR of branch, of the feature issue number, one that takes its base:
        the issue waits for a PR, and takes_base holds for it in this process."""
        own = f"owner/{repo}"
        text = self.host.issues[own][number]["body"]
        waiting = "\n\n## Needs attention\n\n- Ready once #99 merges"
        self.host.edit(
            own, number, body=text + waiting, editor=self.host.issues[own][number]["user"]["login"]
        )
        if not self.taking:
            real = steps.takes_base

            def takes_base(ws: layout.Workspace, feature: steps.Feature) -> bool:
                return (feature.repo, feature.branch) in self.taking or real(ws, feature)

            patch = mock.patch.object(steps, "takes_base", takes_base)
            patch.start()
            self.addCleanup(patch.stop)
        self.taking.add((repo, branch))

    def origin(self, repo: str = "repo") -> Path:
        return self.ws / ".remotes" / f"{repo}.git"

    def make(
        self,
        branch: str,
        number: int,
        pull: int | None = None,
        draft: bool = True,
        repo: str = "repo",
        name: str | None = None,
        owner: str | None = None,
    ) -> tuple[Path, str]:
        """A feature worktree of branch with one pushed commit, its issue and, where pull is given,
        its PR.
        Returns (the feature worktree, the head commit)."""
        own = f"owner/{repo}"
        self.host.feature(own, number, branch, owner=owner)
        self.epc("feature", "start", branch, "--repo", repo, "--peers", "none")
        checkout = self.ws / branch / repo
        self.commit(checkout, f"feat: {branch}", name=name or branch.replace("/", "-") + ".txt")
        git("push", "-q", "-u", "origin", branch, cwd=checkout)
        sha = git("rev-parse", "HEAD", cwd=checkout)
        if pull is not None:
            self.pr(branch, number, pull, draft, sha, repo, owner)
        return checkout, sha

    def pr(
        self,
        branch: str,
        number: int,
        pull: int,
        draft: bool,
        sha: str,
        repo: str = "repo",
        owner: str | None = None,
    ) -> None:
        """The PR of branch; a ready one passes the gates of epc pr ready."""
        own = f"owner/{repo}"
        self.host.feature(own, number, branch, pull=pull, draft=draft, sha=sha, owner=owner)
        if not draft:
            git("config", f"branch.{branch}.{CHECKED}", sha, cwd=self.ws / "main" / repo)
            self.host.review_record(own, number, sha)

    def start_task(self, number: int, branch: str) -> None:
        """Starts task <number>.1, Planned again where the feature's ready PR has it finished.
        A ready PR of branch is a draft during the start."""
        text = self.host.issues["owner/repo"][number]["body"]
        line = f"`#{number}.1` First: "
        planned = text.replace(f"- [x] {line}{'0' * 12}", f"- [ ] {line}Planned")
        if planned != text:
            self.host.edit("owner/repo", number, body=planned)
        pulls = self.host.pulls.get("owner/repo", {}).values()
        ready = [pull for pull in pulls if pull["head"]["ref"] == branch and not pull["draft"]]
        for pull in ready:
            pull["draft"] = True
        self.epc("task", "start", f"repo#{number}.1", branch)
        for pull in ready:
            pull["draft"] = False

    def advance(
        self,
        branch: str = "main",
        name: str | None = None,
        fetch: bool = True,
        forward: bool = True,
        repo: str = "repo",
    ) -> str:
        """Pushes a commit to origin's branch and returns it; the primary fetches it,
        and for main forwards to it."""
        self.count += 1
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", str(self.origin(repo)), str(scratch), cwd=self.ws)
        git("checkout", "-q", branch, cwd=scratch)
        (scratch / (name or f"moved-{self.count}.txt")).write_text(f"moved {self.count}\n")
        git("add", "-A", cwd=scratch)
        git("commit", "-q", "-m", "chore: move", cwd=scratch)
        git("push", "-q", "origin", branch, cwd=scratch)
        sha = git("rev-parse", "HEAD", cwd=scratch)
        primary = self.ws / "main" / repo
        if fetch:
            git("fetch", "-q", "origin", cwd=primary)
            if forward and branch == "main":
                git("merge", "-q", "--ff-only", "origin/main", cwd=primary)
        return sha

    def next_env(self) -> dict[str, str]:
        """What `next` adds to the host stub's environment."""
        return {}

    def next(self) -> list[str]:
        """The lines of the steps `epc next` prints, run in this process."""
        return step_lines(self.printed_next())

    def printed_next(self) -> list[str]:
        out = io.StringIO()
        env = epc_env({**ENV, **self.host.env(), **self.next_env()})
        held = os.getcwd()
        os.chdir(self.ws)
        try:
            with mock.patch.dict(os.environ, env, clear=True):
                steps.main(self.ws, out=out)
        finally:
            os.chdir(held)
        return out.getvalue().splitlines()

    def starting(self) -> list[str]:
        """The lines of the tasks that `epc next` says can start."""
        return [line for line in self.printed_next() if starts(line)]

    def commands(self, lines: list[str] | None = None) -> list[str]:
        """The command of each step's line, as step_lines keeps them."""
        commands = []
        for line in self.next() if lines is None else step_lines(lines):
            found = re.search(r"run `(.*)`$", line)
            assert found is not None, line
            commands.append(found.group(1))
        return commands

    def merges(self) -> list[str]:
        return [command for command in self.commands() if command.startswith("epc feature")]

    def epic(self, *subs: tuple[str, int], repo: str = "repo") -> None:
        self.host.epic(f"owner/{repo}", 33, *((f"owner/{name}", number) for name, number in subs))

    def default_head(self) -> str:
        """The head the host holds for main, with no checks yet."""
        sha = git("rev-parse", "origin/main", cwd=self.primary)
        self.host.commit("owner/repo", sha, "2026-01-01T00:00:00Z")
        status = f"/repos/owner/repo/commits/{sha}/status"
        self.host.answers["/repos/owner/repo/commits/main/status"] = self.host.answers[status]
        return sha

    def merged_origin(self, branch: str = "feat/x", squash: bool = False) -> None:
        """Merges branch into origin's main without the primary fetching it."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", str(self.origin()), str(scratch), cwd=self.ws)
        if squash:
            git("merge", "-q", "--squash", f"origin/{branch}", cwd=scratch)
            git("commit", "-q", "-m", "feat: squashed (#13)", cwd=scratch)
        else:
            git("merge", "-q", "--no-ff", "-m", "Merge", f"origin/{branch}", cwd=scratch)
        git("push", "-q", "origin", "main", cwd=scratch)


BEFORE = "2026-01-01T00:00:00Z"


DUE = steps.due


class Quiet(Exception):
    """The autopilot kept waiting through every poll the test allowed; holds its stdout so far."""


class Run:
    """What one autopilot run left: its status (None while it still waited), stdout's lines
    ahead of those of `epc next`, those (None where the run printed none), stderr and the object."""

    def __init__(
        self,
        status: int | None,
        out: str,
        err: str,
        pilot: autopilot.Autopilot | None,
        waits: list[float],
        last: str | None,
    ) -> None:
        self.waits = waits
        self.next = None if last is None else last.splitlines()
        self.status, self.lines, self.err, self.pilot = status, out.splitlines(), err, pilot

    def ran(self) -> list[str]:
        return [line.split("`")[1] for line in self.lines if line.startswith("ran `")]

    def failed(self) -> list[str]:
        return [line for line in self.lines if line.startswith("failed `")]


class PilotCase(StepsCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.now = BEFORE
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.host.git_remote(REPO, self.origin())

    def pushing(self) -> dict[str, str]:
        """The environment with which the app's pushes reach origin through the host stub."""
        return {
            **self.host.app_env(),
            "EPICYCLE_GITHUB_GIT": self.host.git_url,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{self.host.url}/.proxy",
            "GIT_CONFIG_VALUE_0": "",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }

    def next_env(self) -> dict[str, str]:
        return self.pushing()

    def epc(
        self, *args: str, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return super().epc(*args, ok=ok, env={**self.pushing(), **(env or {})})

    def make(
        self,
        branch: str,
        number: int,
        pull: int | None = None,
        draft: bool = True,
        repo: str = "repo",
        name: str | None = None,
        owner: str | None = NAME,
    ) -> tuple[Path, str]:
        return super().make(branch, number, pull, draft, repo, name, owner)

    def pilot(
        self,
        *moves: Callable[[], object],
        polls: int = 2,
        since: str | None = None,
        start: str = T0,
        cwd: str | Path | None = None,
        epc: list[str] | None = None,
        patched: Sequence[object] = (),
        keep: list[autopilot.Autopilot] | None = None,
        seen: bool = True,
    ) -> Run:
        """Runs the autopilot in the workspace, calling moves[i] during its i-th wait,
        then polls more waits.
        seen: whether a first run counts the steps due at its start as shown.
        since: the time the last run kept; start: the host's time as the run begins."""
        out, err, waits = io.StringIO(), io.StringIO(), []
        self.host.now = start
        if since:
            self.since_file().write_text(since)

        def sleep(seconds: float) -> None:
            if len(waits) >= len(moves) + polls:
                raise Quiet(out.getvalue())
            self.host.now = at(len(waits) + 0.5, start)
            if len(waits) < len(moves):
                moves[len(waits)]()
            waits.append(seconds)
            self.host.now = at(len(waits), start)

        made = keep if keep is not None else []
        ahead: list[str] = []
        print_next = steps.show

        def ending(*args: Any) -> list[steps.Step]:
            ahead.append(out.getvalue())
            return print_next(*args)

        held = os.getcwd()
        os.chdir(cwd or self.ws)
        try:
            with (
                mock.patch.dict(os.environ, epc_env({**ENV, **self.host.env(), **self.pushing()})),
                mock.patch("time.sleep", lambda seconds: None),
                mock.patch.object(steps, "show", ending),
            ):
                if seen and not self.shown_file().exists():
                    self.see()
                try:
                    status = autopilot.main(
                        str(cwd or self.ws),
                        out=out,
                        err=err,
                        sleep=sleep,
                        epc=epc,
                        built=made.append,
                    )
                except Quiet as quiet:
                    status, printed = None, quiet.args[0]
                else:
                    printed = out.getvalue()
        finally:
            os.chdir(held)
        own = ahead[0] if ahead else printed
        last = printed[len(own) :] if ahead else None
        return Run(status, own, err.getvalue(), made[0] if made else None, waits, last)

    def see(self) -> None:
        """Keeps the steps due now as those the last output showed."""
        with contextlib.suppress(Failure):
            found = DUE(config.load_workspace(self.ws))
            left = {autopilot.key_of(step) for step in found if step.for_orchestrator}
            self.shown_file().write_text("".join(f"{key}\n" for key in left))

    def shown_file(self) -> Path:
        return self.ws / ".epicycle" / "autopilot.shown"

    def since_file(self) -> Path:
        return self.ws / ".epicycle" / "autopilot.since"

    def kept(self) -> str:
        """The time the autopilot's file holds, "" without the file."""
        try:
            return self.since_file().read_text().strip()
        except FileNotFoundError:
            return ""

    def said(self, run: Run) -> list[str]:
        """The run's own lines beside those of the steps it ran."""
        return [line for line in run.lines if not line.startswith("ran `")]

    def contains(self, branch: str, sha: str, repo: str = "repo") -> bool:
        run = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, f"refs/heads/{branch}"],
            cwd=self.ws / "main" / repo,
            env=ENV,
        )
        return run.returncode == 0

    def await_file(self, path: Path) -> None:
        deadline = time.monotonic() + 30
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, f"{path} is missing")
            time.sleep(0.05)

    def stub_epc(self, body: str, name: str = "stub-epc") -> list[str]:
        """The step prefix of a script running body in place of epc."""
        script = self.ws / name
        script.write_text(f"#!/bin/sh\n{body}\n")
        script.chmod(0o755)
        return [str(script)]
